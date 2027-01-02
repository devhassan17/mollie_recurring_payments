# -*- coding: utf-8 -*-
import datetime
from unittest.mock import MagicMock, patch

import psycopg2

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'mollie_step4')
class TestMollieStep4(TransactionCase):

    def setUp(self):
        super().setUp()
        self.company = self.env.company
        self.currency = self.company.currency_id

        self.pricelist = self.env['product.pricelist'].search([
            ('company_id', 'in', (False, self.company.id)),
            ('currency_id', '=', self.currency.id),
        ], limit=1)
        if not self.pricelist:
            self.pricelist = self.env['product.pricelist'].create({
                'name': 'Step4 Test Pricelist',
                'currency_id': self.currency.id,
                'company_id': self.company.id,
            })

        self.partner = self.env['res.partner'].create({
            'name': 'Step4 Test Subscriber',
            'email': 'step4_subscriber@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step4_001',
            'mollie_mandate_id': 'mdt_step4_001',
            'mollie_mandate_status': 'valid',
        })

        Account = self.env['account.account']
        if 'company_ids' in Account._fields:
            acc_domain = [('company_ids', 'in', [self.company.id])]
            acc_vals = {'company_ids': [(6, 0, [self.company.id])]}
        else:
            acc_domain = [('company_id', '=', self.company.id)]
            acc_vals = {'company_id': self.company.id}

        self.income_account = Account.search(
            [('account_type', 'in', ('income', 'income_other'))] + acc_domain,
            limit=1,
        )
        if not self.income_account:
            self.income_account = Account.create({
                'name': 'Step4 Sales Income',
                'code': 'INCS499',
                'account_type': 'income',
                **acc_vals,
            })

        self.mollie_account = Account.search(
            [('code', '=', '103001')] + acc_domain,
            limit=1,
        )
        if not self.mollie_account:
            self.mollie_account = Account.create({
                'name': 'Step4 Mollie Clearing',
                'code': '103001',
                'account_type': 'asset_current',
                'reconcile': True,
                **acc_vals,
            })

        journal_code = 'TS4M'
        idx = 1
        while self.env['account.journal'].search_count([
            ('code', '=', journal_code), ('company_id', '=', self.company.id),
        ]):
            idx += 1
            journal_code = f'T4{idx}'
        self.mollie_journal = self.env['account.journal'].create({
            'name': 'Step4 Mollie Journal',
            'type': 'bank',
            'code': journal_code,
            'sequence': 64,
            'company_id': self.company.id,
            'default_account_id': self.mollie_account.id,
        })

        self.mollie_provider = self.env['payment.provider'].search([
            ('code', '=', 'mollie'),
            ('company_id', '=', self.company.id),
        ], limit=1)
        if not self.mollie_provider:
            self.mollie_provider = self.env['payment.provider'].create({
                'name': 'Mollie',
                'code': 'mollie',
                'state': 'test',
                'company_id': self.company.id,
                'journal_id': self.mollie_journal.id,
            })
        else:
            self.mollie_provider.write({
                'state': 'test',
                'journal_id': self.mollie_journal.id,
            })
        if 'mollie_api_key' in self.mollie_provider._fields:
            self.mollie_provider.mollie_api_key = 'test_step4_mock_key'

        mollie_line = self.mollie_journal.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == self.mollie_provider
        )[:1]
        if not mollie_line:
            mollie_pm = self.env['account.payment.method'].search([
                ('payment_type', '=', 'inbound'),
                ('code', '=', 'mollie'),
            ], limit=1)
            if not mollie_pm:
                mollie_pm = self.env['account.payment.method'].create({
                    'name': 'Mollie',
                    'code': 'mollie',
                    'payment_type': 'inbound',
                })
            self.env['account.payment.method.line'].create({
                'name': 'Mollie',
                'sequence': 10,
                'payment_method_id': mollie_pm.id,
                'journal_id': self.mollie_journal.id,
                'payment_provider_id': self.mollie_provider.id,
                'payment_account_id': self.mollie_account.id,
            })
        else:
            mollie_line.write({'payment_account_id': self.mollie_account.id})

        if not self.mollie_provider.payment_method_ids:
            pm = self.env['payment.method'].sudo().search([], limit=1)
            if pm:
                self.mollie_provider.payment_method_ids = [(4, pm.id)]

        self.finance_user = self.env['res.users'].sudo().search([
            ('active', '=', True),
            ('share', '=', False),
            ('id', '!=', 1),
        ], order='id asc', limit=1) or self.env.user

        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('mollie_recurring_payments.mollie_recurring_company_id', str(self.company.id))
        ICP.set_param('mollie_recurring_payments.finance_user_id', str(self.finance_user.id))
        ICP.set_param('mollie_recurring_payments.auto_pause_on_failure', 'False')
        ICP.set_param('mollie_recurring_payments.require_test_key', 'False')
        ICP.set_param('mollie_recurring_payments.new_renewal_flow', 'True')
        ICP.set_param('mollie_recurring_payments.retry_days', '3')

        if 'base.automation' in self.env:
            self.env['base.automation'].sudo().search([
                ('model_id.model', '=', 'sale.order'),
                ('active', '=', True),
            ]).write({'active': False})

        self.plan = False
        if 'sale.subscription.plan' in self.env:
            Plan = self.env['sale.subscription.plan']
            plan_domain = [('company_id', 'in', (False, self.company.id))] if 'company_id' in Plan._fields else []
            self.plan = Plan.search(plan_domain, limit=1)
            if not self.plan:
                plan_vals = {
                    'name': 'Step4 Monthly Plan',
                    'billing_period_value': 1,
                    'billing_period_unit': 'month',
                }
                if 'company_id' in Plan._fields:
                    plan_vals['company_id'] = self.company.id
                self.plan = Plan.create(plan_vals)

        product_vals = {
            'name': 'Step4 Recurring Coffee',
            'type': 'service',
            'invoice_policy': 'order',
            'list_price': 40.0,
            'taxes_id': [(5, 0, 0)],
        }
        if 'property_account_income_id' in self.env['product.product']._fields:
            product_vals['property_account_income_id'] = self.income_account.id
        self.product = self.env['product.product'].create(product_vals)
        if 'recurring_invoice' in self.product._fields:
            self.product.recurring_invoice = True
        if 'recurring_invoice' in self.product.product_tmpl_id._fields:
            self.product.product_tmpl_id.recurring_invoice = True
        if self.plan:
            if 'plan_id' in self.product._fields:
                self.product.plan_id = self.plan.id
            if 'plan_id' in self.product.product_tmpl_id._fields:
                self.product.product_tmpl_id.plan_id = self.plan.id

        self.order = self._create_subscription_order()

        # Mock invoice email sending so tests never send customer emails
        def _default_mock_send(order_self, invoices):
            if 'is_move_sent' in invoices._fields:
                invoices.sudo().write({'is_move_sent': True})

        send_patcher = patch.object(
            type(self.order), '_process_invoices_to_send', _default_mock_send, create=True
        )
        send_patcher.start()
        self.addCleanup(send_patcher.stop)

    def _create_subscription_order(self, partner=None, price=40.0, exempt=False):
        partner = partner or self.partner
        vals = {
            'partner_id': partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
            'mollie_exempt': exempt,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1.0,
                'price_unit': price,
            })],
        }
        if self.plan and 'plan_id' in self.env['sale.order']._fields:
            vals['plan_id'] = self.plan.id
        order = self.env['sale.order'].sudo().create(vals)
        with patch.object(type(partner), 'action_fetch_mollie_mandate'):
            order.action_confirm()
        today = fields.Date.today()
        w = {}
        if 'subscription_state' in order._fields:
            w['subscription_state'] = '3_progress'
        if 'next_invoice_date' in order._fields:
            w['next_invoice_date'] = today
        if w:
            order.sudo().write(w)
        return order

    def _create_draft_invoice(self, orders, price=None, renewal_draft=True, **charge_vals):
        lines = []
        for o in orders:
            lines.append((0, 0, {
                'product_id': self.product.id,
                'name': f'Step4 Renewal {o.name}',
                'quantity': 1.0,
                'price_unit': price if price is not None else o.amount_total,
                'account_id': self.income_account.id,
                'sale_line_ids': [(4, o.order_line[:1].id)],
            }))
        inv = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': orders[:1].partner_id.id,
            'company_id': orders[:1].company_id.id,
            'invoice_line_ids': lines,
        })
        vals = {'mollie_renewal_draft': renewal_draft}
        vals.update(charge_vals)
        inv.with_context(mollie_internal_draft_op=True).sudo().write(vals)
        return inv

    def _create_user(self, login, group_xmlids):
        groups = self.env.ref('base.group_user')
        for xmlid in group_xmlids:
            grp = self.env.ref(xmlid, raise_if_not_found=False)
            if grp:
                groups |= grp
        return self.env['res.users'].with_context(no_reset_password=True).create({
            'name': f'Step4 {login}',
            'login': login,
            'email': f'{login}@example.test',
            'company_id': self.company.id,
            'company_ids': [(6, 0, [self.company.id])],
            'groups_id': [(6, 0, groups.ids)],
        })

    def _mock_http_response(self, status_code=200, payload=None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.content = b'{}' if payload is not None else b''
        resp.json.return_value = payload if payload is not None else {}
        return resp

    # -------------------------------------------------------------------------
    # 1. Same mollie_renewal_date already accepted -> HOLD blocked, also via Charge again
    # -------------------------------------------------------------------------
    def test_same_mollie_renewal_date_already_accepted_holds_blocked_and_charge_again(self):
        today = fields.Date.today()
        accepted_inv = self._create_draft_invoice(
            self.order,
            mollie_charge_state='accepted',
            mollie_renewal_date=today,
            mollie_payment_id='tr_step4_dupdate_001',
            mollie_charge_started_at=fields.Datetime.now(),
        )
        accepted_inv.with_context(mollie_internal_draft_op=True).action_post()
        # Keep next_invoice_date = today (e.g. simulate a retry or Charge again for same renewal date)
        if 'next_invoice_date' in self.order._fields:
            self.order.sudo().write({'next_invoice_date': today})

        second_draft = self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(second_draft)

        mock_api.assert_not_called()
        self.assertEqual(second_draft.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')

        # Clicking "Charge again" must also hit HOLD blocked and send ZERO POSTs
        with patch.object(type(self.order), '_mollie_api_request') as mock_api_2:
            self.order.sudo().action_mollie_charge_again()

        mock_api_2.assert_not_called()
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')

    # -------------------------------------------------------------------------
    # 2. Retry: old draft deleted, 1 new invoice, 1 new charge, next_invoice_date moves 1 period
    # -------------------------------------------------------------------------
    def test_retry_deletes_old_draft_creates_new_invoice_charges_once_and_moves_date(self):
        today = fields.Date.today()
        old_draft = self._create_draft_invoice(self.order)
        resp_422 = self._mock_http_response(422, {'status': 422, 'detail': 'Insufficient funds'})
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_422):
            self.order._process_auto_invoice(old_draft)

        self.assertEqual(self.order.mollie_hold_reason, 'refused')
        self.assertEqual(self.order.mollie_refused_count, 1)
        self.assertEqual(self.order.mollie_retry_date, today + datetime.timedelta(days=3))

        # Simulate retry day reached -> _mollie_release_holds deletes old_draft, keeps refused_count=1
        self.order.sudo().write({'mollie_retry_date': today})
        old_draft_id = old_draft.id
        self.env['sale.order']._mollie_release_holds()

        self.assertFalse(self.env['account.move'].sudo().browse(old_draft_id).exists())
        self.assertFalse(self.order.mollie_hold_reason)
        self.assertEqual(self.order.mollie_refused_count, 1)
        if 'payment_exception' in self.order._fields:
            self.assertFalse(self.order.payment_exception)
        # Internal note written with draft id & reason
        self.assertTrue(
            any(f'#{old_draft_id}' in str(m.body or '') for m in self.order.message_ids)
        )

        # Now normal renewal makes 1 fresh invoice, charges once, moves next_invoice_date forward, resets count=0
        resp_ok = self._mock_http_response(201, {
            'id': 'tr_step4_retry_ok_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_ok) as mock_api:
            self.order._create_recurring_invoice()

        mock_api.assert_called_once()
        self.order.invalidate_recordset()
        self.assertEqual(self.order.mollie_refused_count, 0)
        self.assertEqual(self.order.last_payment_id, 'tr_step4_retry_ok_001')
        posted_invs = self.order.invoice_ids.filtered(lambda m: m.state == 'posted')
        self.assertEqual(len(posted_invs), 1)
        if 'next_invoice_date' in self.order._fields:
            self.assertGreater(self.order.next_invoice_date, today)

    # -------------------------------------------------------------------------
    # 3. Held draft with a payment that is now 'paid' at Mollie -> NOT deleted, recovery finishes it
    # -------------------------------------------------------------------------
    def test_held_draft_with_paid_payment_not_deleted_and_recovery_finishes(self):
        today = fields.Date.today()
        old_dt = fields.Datetime.now() - datetime.timedelta(hours=1)
        draft = self._create_draft_invoice(
            self.order,
            mollie_charge_state='refused',
            mollie_payment_id='tr_step4_now_paid_001',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='nowpaid-1',
        )
        self.order.sudo().write({
            'mollie_hold_reason': 'refused',
            'mollie_hold_note': 'Earlier failure',
            'mollie_retry_date': today,
            'mollie_refused_count': 1,
        })

        paid_resp = self._mock_http_response(200, {
            'id': 'tr_step4_now_paid_001',
            'status': 'paid',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': draft.id},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=paid_resp):
            self.env['sale.order']._mollie_release_holds()

        # Draft MUST NOT be deleted; marked 'unknown' so Step 3 recovery finishes it
        self.assertTrue(draft.exists())
        self.assertEqual(draft.state, 'draft')
        self.assertEqual(draft.mollie_charge_state, 'unknown')
        self.assertEqual(self.order.mollie_hold_reason, 'unknown')

        # Step 3 recovery finishes and posts it with zero new POSTs
        with patch.object(type(self.order), '_mollie_api_request', return_value=paid_resp) as mock_get:
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(mock_get.call_args.kwargs['method'], 'GET')
        self.assertEqual(draft.state, 'posted')
        self.assertFalse(self.order.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 4. Late webhook for a deleted draft -> new invoice & order unchanged; paid -> 1 Finance activity
    # -------------------------------------------------------------------------
    def test_late_webhook_for_deleted_draft_does_not_change_new_invoice_or_order(self):
        from odoo.addons.mollie_recurring_payments.controllers.main import MollieRecurringController

        deleted_draft = self._create_draft_invoice(self.order)
        deleted_id = deleted_draft.id
        deleted_draft.with_context(mollie_internal_draft_op=True).sudo().unlink()

        new_inv = self._create_draft_invoice(
            self.order,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step4_good_new',
        )
        new_inv.with_context(mollie_internal_draft_op=True).action_post()
        self.order.sudo().write({
            'last_payment_id': 'tr_step4_good_new',
            'mollie_last_payment_status': 'paid',
            'mollie_last_payment_paid': True,
        })

        controller = MollieRecurringController()
        fake_req = MagicMock()
        fake_req.env = self.env

        # 4a. Late 'failed' webhook for deleted draft -> nothing changes, returns 200
        failed_payload = {
            'id': 'tr_step4_deleted_failed',
            'status': 'failed',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': deleted_id, 'order_id': self.order.id, 'charge_ref': f'{deleted_id}-1'},
        }
        with patch('odoo.addons.mollie_recurring_payments.controllers.main.request', fake_req), \
             patch('odoo.addons.mollie_recurring_payments.controllers.main.requests.get', return_value=self._mock_http_response(200, failed_payload)):
            res = controller.handle_subscription_webhook(id='tr_step4_deleted_failed')

        if hasattr(res, 'status_code'):
            self.assertEqual(res.status_code, 200)
        else:
            self.assertEqual(res, 'ok')
        self.assertEqual(self.order.last_payment_id, 'tr_step4_good_new')
        self.assertEqual(self.order.mollie_last_payment_status, 'paid')
        self.assertTrue(self.order.mollie_last_payment_paid)
        self.assertEqual(new_inv.mollie_payment_id, 'tr_step4_good_new')

        # 4b. Late 'paid' webhook for deleted draft -> 1 Finance activity, order & new invoice still unchanged
        paid_deleted_payload = {
            'id': 'tr_step4_deleted_paid',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': deleted_id, 'order_id': self.order.id},
        }
        with patch('odoo.addons.mollie_recurring_payments.controllers.main.request', fake_req), \
             patch('odoo.addons.mollie_recurring_payments.controllers.main.requests.get', return_value=self._mock_http_response(200, paid_deleted_payload)):
            controller.handle_subscription_webhook(id='tr_step4_deleted_paid')

        acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=', 'Mollie Paid Payment for Deleted Invoice: tr_step4_deleted_paid'),
        ])
        self.assertEqual(len(acts), 1)
        self.assertEqual(self.order.last_payment_id, 'tr_step4_good_new')

    # -------------------------------------------------------------------------
    # 5. Webhook for an older payment must NOT overwrite order payment fields
    # -------------------------------------------------------------------------
    def test_webhook_for_older_payment_does_not_overwrite_order_fields(self):
        self.env['ir.config_parameter'].sudo().set_param('mollie_recurring_payments.auto_pause_on_failure', 'True')
        old_inv = self._create_draft_invoice(self.order, mollie_payment_id='tr_step4_older_pay')
        old_inv.with_context(mollie_internal_draft_op=True).action_post()

        self.order.sudo().write({
            'last_payment_id': 'tr_step4_newer_pay',
            'mollie_last_payment_status': 'paid',
            'mollie_last_payment_paid': True,
        })

        self.order._mollie_sync_payment_data('tr_step4_older_pay', {
            'id': 'tr_step4_older_pay',
            'status': 'failed',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': old_inv.id, 'order_id': self.order.id},
        })

        self.assertEqual(self.order.last_payment_id, 'tr_step4_newer_pay')
        self.assertEqual(self.order.mollie_last_payment_status, 'paid')
        self.assertTrue(self.order.mollie_last_payment_paid)
        if 'subscription_state' in self.order._fields:
            self.assertEqual(self.order.subscription_state, '4_paused')

    # -------------------------------------------------------------------------
    # 6. no_mandate for 5 days -> 1 note, 1 activity, 1 draft; then good mandate -> released & charged once
    # -------------------------------------------------------------------------
    def test_no_mandate_five_days_then_good_mandate_released_and_charged_once(self):
        today = fields.Date.today()
        tomorrow = today + datetime.timedelta(days=1)
        self.partner.sudo().write({'mollie_mandate_id': False, 'mollie_mandate_status': False})

        draft = self._create_draft_invoice(self.order)
        empty_mandates = self._mock_http_response(200, {'_embedded': {'mandates': []}})
        with patch.object(type(self.partner), '_mollie_partner_api_get', return_value=empty_mandates), \
             patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(draft)
        mock_api.assert_not_called()
        self.assertEqual(self.order.mollie_hold_reason, 'no_mandate')
        orig_draft_id = draft.id

        # Simulate 5 consecutive days of retry checks with still no usable mandate
        for _day in range(5):
            self.order.sudo().write({'mollie_retry_date': today})
            with patch.object(type(self.partner), '_mollie_partner_api_get', return_value=empty_mandates):
                self.env['sale.order']._mollie_release_holds()
            self.assertEqual(self.order.mollie_retry_date, tomorrow)

        # Still the SAME 1 draft, 1 hold note, 1 hold activity!
        self.assertTrue(self.env['account.move'].sudo().browse(orig_draft_id).exists())
        hold_notes = self.order.message_ids.filtered(
            lambda m: 'Mollie renewal placed on hold (no_mandate)' in str(m.body or '')
        )
        self.assertEqual(len(hold_notes), 1)
        hold_acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=', f'Mollie Renewal Hold (no_mandate): {self.order.name}'),
        ])
        self.assertEqual(len(hold_acts), 1)

        # Day 6: good mandate appears -> released and charged ONCE
        self.order.sudo().write({'mollie_retry_date': today})
        good_mandates = self._mock_http_response(200, {
            '_embedded': {'mandates': [{
                'id': 'mdt_step4_good_new',
                'status': 'valid',
                'method': 'directdebit',
                'createdAt': '2026-12-01T10:00:00+00:00',
            }]}
        })
        with patch.object(type(self.partner), '_mollie_partner_api_get', return_value=good_mandates):
            self.env['sale.order']._mollie_release_holds()

        self.assertFalse(self.env['account.move'].sudo().browse(orig_draft_id).exists())
        self.assertFalse(self.order.mollie_hold_reason)

        resp_ok = self._mock_http_response(201, {
            'id': 'tr_step4_after_mdt_ok',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_ok) as mock_post:
            self.order._create_recurring_invoice()

        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.kwargs['json']['mandateId'], 'mdt_step4_good_new')

    # -------------------------------------------------------------------------
    # 7. Mandate error 4xx with alternate usable mandate -> 2 attempts, different keys, count 0 on success
    # -------------------------------------------------------------------------
    def test_mandate_error_with_alternate_mandate_retries_immediately_with_new_key(self):
        draft = self._create_draft_invoice(self.order)
        post_calls = []

        def _fake_post(order_self, method, url, **kwargs):
            post_calls.append(kwargs)
            if len(post_calls) == 1:
                return self._mock_http_response(422, {
                    'status': 422,
                    'detail': 'The mandate scope is not allowed for recurring payments',
                })
            return self._mock_http_response(201, {
                'id': 'tr_step4_alt_mdt_ok',
                'status': 'pending',
                'method': 'directdebit',
                'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            })

        alt_mandates = self._mock_http_response(200, {
            '_embedded': {'mandates': [{
                'id': 'mdt_step4_alternate_002',
                'status': 'valid',
                'method': 'directdebit',
                'createdAt': '2026-12-01T10:00:00+00:00',
            }]}
        })
        with patch.object(type(self.order), '_mollie_api_request', _fake_post), \
             patch.object(type(self.partner), '_mollie_partner_api_get', return_value=alt_mandates):
            self.order._process_auto_invoice(draft)

        self.assertEqual(len(post_calls), 2)
        self.assertNotEqual(post_calls[0]['idempotency_key'], post_calls[1]['idempotency_key'])
        self.assertEqual(post_calls[0]['json']['mandateId'], 'mdt_step4_001')
        self.assertEqual(post_calls[1]['json']['mandateId'], 'mdt_step4_alternate_002')
        self.assertEqual(draft.state, 'posted')
        self.assertEqual(draft.mollie_charge_attempt, 2)
        self.assertEqual(self.order.mollie_refused_count, 0)
        self.assertFalse(self.order.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 8. Two refusals across two invoices -> count 2, no retry date, paused ONLY when setting ON
    # -------------------------------------------------------------------------
    def test_two_refusals_across_two_invoices_and_auto_pause_setting(self):
        today = fields.Date.today()
        resp_422 = self._mock_http_response(422, {'status': 422, 'detail': 'Card declined'})

        for auto_pause_flag in ('True', 'False'):
            self.env['ir.config_parameter'].sudo().set_param(
                'mollie_recurring_payments.auto_pause_on_failure', auto_pause_flag
            )
            order = self._create_subscription_order()

            # 1st refusal on Invoice 1 -> count=1, retry_date set, NEVER paused on 1st refusal
            inv1 = self._create_draft_invoice(order)
            with patch.object(type(order), '_mollie_api_request', return_value=resp_422):
                order._process_auto_invoice(inv1)
            self.assertEqual(order.mollie_refused_count, 1)
            self.assertEqual(order.mollie_retry_date, today + datetime.timedelta(days=3))
            if 'subscription_state' in order._fields:
                self.assertEqual(order.subscription_state, '3_progress')

            # Release hold on retry date -> deletes inv1, keeps count=1
            order.sudo().write({'mollie_retry_date': today})
            self.env['sale.order']._mollie_release_holds()
            self.assertEqual(order.mollie_refused_count, 1)

            # 2nd refusal on new Invoice 2 -> count=2, NO retry_date, paused ONLY when flag=='True'
            inv2 = self._create_draft_invoice(order)
            with patch.object(type(order), '_mollie_api_request', return_value=resp_422):
                order._process_auto_invoice(inv2)
            self.assertEqual(order.mollie_refused_count, 2)
            self.assertFalse(order.mollie_retry_date)
            self.assertEqual(order.mollie_hold_reason, 'refused')
            if 'subscription_state' in order._fields:
                expected_state = '4_paused' if auto_pause_flag == 'True' else '3_progress'
                self.assertEqual(order.subscription_state, expected_state)
            acts = self.env['mail.activity'].sudo().search([
                ('res_model', '=', 'sale.order'),
                ('res_id', '=', order.id),
                ('summary', '=', f'Mollie Renewal 2nd Refusal: {order.name}'),
            ])
            self.assertEqual(len(acts), 1)

    # -------------------------------------------------------------------------
    # 9. "Charge again": Monta context, switch OFF / future date / locked / normal user refused
    # -------------------------------------------------------------------------
    def test_charge_again_monta_context_and_guards(self):
        today = fields.Date.today()
        salesperson = self._create_user('step4_salesperson', ['sales_team.group_sale_salesman_all_leads'])
        manager = self._create_user('step4_sales_mgr', ['sales_team.group_sale_manager'])
        self.order.sudo().write({'user_id': salesperson.id, 'mollie_hold_reason': 'amount'})

        # 9a. Normal salesperson -> AccessError
        with self.assertRaises(AccessError):
            self.order.with_user(salesperson).action_mollie_charge_again()

        # 9b. Switch OFF -> UserError
        self.env['ir.config_parameter'].sudo().set_param('mollie_recurring_payments.new_renewal_flow', 'False')
        with self.assertRaises(UserError):
            self.order.with_user(manager).action_mollie_charge_again()
        self.env['ir.config_parameter'].sudo().set_param('mollie_recurring_payments.new_renewal_flow', 'True')

        # 9c. Future next_invoice_date -> UserError
        if 'next_invoice_date' in self.order._fields:
            self.order.sudo().write({'next_invoice_date': today + datetime.timedelta(days=10)})
            with self.assertRaises(UserError):
                self.order.with_user(manager).action_mollie_charge_again()
            self.order.sudo().write({'next_invoice_date': today})

        # 9d. Open charge draft -> UserError
        open_draft = self._create_draft_invoice(self.order, mollie_charge_state='unknown')
        with self.assertRaises(UserError):
            self.order.with_user(manager).action_mollie_charge_again()
        open_draft.with_context(mollie_internal_draft_op=True).sudo().unlink()

        # 9e. Locked rows -> UserError
        self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_mollie_safe_delete_held_drafts', return_value=(False, 'LOCKED')):
            with self.assertRaises(UserError):
                self.order.with_user(manager).action_mollie_charge_again()

        # 9f. Manager succeeds with Monta context preserved through _create_recurring_invoice()
        observed_ctx = {}
        orig_action_post = type(self.env['account.move']).action_post

        def _spy_post(move_self, *args, **kwargs):
            observed_ctx['monta_renewal_run'] = move_self.env.context.get('monta_renewal_run')
            observed_ctx['monta_renewal_run_started_utc'] = move_self.env.context.get('monta_renewal_run_started_utc')
            return orig_action_post(move_self, *args, **kwargs)

        resp_ok = self._mock_http_response(201, {
            'id': 'tr_step4_charge_again_ok',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_ok), \
             patch.object(type(self.env['account.move']), 'action_post', _spy_post):
            notif = self.order.with_user(manager).action_mollie_charge_again()

        self.assertEqual(notif['params']['type'], 'success')
        self.assertTrue(observed_ctx.get('monta_renewal_run'))
        self.assertTrue(observed_ctx.get('monta_renewal_run_started_utc'))
        self.assertFalse(self.order.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 10. "Check at Mollie now" & "No payment at Mollie": found, wrong amount, not found, lookup failed
    # -------------------------------------------------------------------------
    def test_unknown_buttons_check_now_and_confirm_no_payment(self):
        sales_mgr = self._create_user('step4_sm_nou', ['sales_team.group_sale_manager'])
        acc_mgr = self._create_user(
            'step4_am_u', ['account.group_account_manager', 'sales_team.group_sale_salesman_all_leads']
        )

        # Sales manager (not Accounting manager) -> AccessError
        with self.assertRaises(AccessError):
            self.order.with_user(sales_mgr).action_mollie_check_now()
        with self.assertRaises(AccessError):
            self.order.with_user(sales_mgr).action_mollie_confirm_no_payment()

        # 10a. Check at Mollie now (fresh <10 min draft -> still checked immediately and finished!)
        inv_check = self._create_draft_invoice(
            self.order,
            mollie_charge_state='unknown',
            mollie_payment_id='tr_step4_checknow_ok',
            mollie_charge_started_at=fields.Datetime.now(),
            mollie_charge_attempt=1,
            mollie_charge_ref='cknow-1',
        )
        self.order.sudo().write({'mollie_hold_reason': 'unknown'})
        resp_match = self._mock_http_response(200, {
            'id': 'tr_step4_checknow_ok',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv_check.id},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_match):
            notif = self.order.with_user(acc_mgr).action_mollie_check_now()
        self.assertEqual(notif['params']['type'], 'success')
        self.assertEqual(inv_check.state, 'posted')

        # 10b. No payment at Mollie: lookup failed -> UserError
        order_b = self._create_subscription_order()
        inv_b = self._create_draft_invoice(
            order_b,
            mollie_charge_state='unknown',
            mollie_charge_started_at=fields.Datetime.now(),
            mollie_charge_customer_id='cst_step4_001',
            mollie_charge_attempt=1,
            mollie_charge_ref='nopay-b-1',
        )
        order_b.sudo().write({'mollie_hold_reason': 'unknown'})
        with patch.object(type(order_b), '_mollie_api_request', return_value=self._mock_http_response(500, {})):
            with self.assertRaises(UserError):
                order_b.with_user(acc_mgr).action_mollie_confirm_no_payment()

        # 10c. No payment at Mollie: found with wrong amount -> UserError
        now_iso = fields.Datetime.now().strftime('%Y-%m-%dT%H:%M:%S+00:00')
        wrong_amt_list = self._mock_http_response(200, {
            '_embedded': {'payments': [{
                'id': 'tr_step4_wrong_amt',
                'status': 'paid',
                'createdAt': now_iso,
                'amount': {'currency': self.currency.name or 'EUR', 'value': '99.00'},
                'metadata': {'charge_ref': 'nopay-b-1', 'invoice_id': inv_b.id},
            }]},
            '_links': {},
        })
        with patch.object(type(order_b), '_mollie_api_request', return_value=wrong_amt_list):
            with self.assertRaises(UserError):
                order_b.with_user(acc_mgr).action_mollie_confirm_no_payment()

        # 10d. No payment at Mollie: found & matching -> finishes it (does NOT release!)
        good_list = self._mock_http_response(200, {
            '_embedded': {'payments': [{
                'id': 'tr_step4_found_by_nopay',
                'status': 'pending',
                'method': 'directdebit',
                'createdAt': now_iso,
                'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                'metadata': {'charge_ref': 'nopay-b-1', 'invoice_id': inv_b.id},
            }]},
            '_links': {},
        })
        with patch.object(type(order_b), '_mollie_api_request', return_value=good_list):
            notif = order_b.with_user(acc_mgr).action_mollie_confirm_no_payment()
        self.assertEqual(notif['params']['type'], 'success')
        self.assertEqual(inv_b.state, 'posted')

        # 10e. No payment at Mollie: surely not found -> clears charge fields keeping attempt, HOLD blocked
        order_c = self._create_subscription_order()
        inv_c = self._create_draft_invoice(
            order_c,
            mollie_charge_state='unknown',
            mollie_charge_started_at=fields.Datetime.now(),
            mollie_charge_customer_id='cst_step4_001',
            mollie_charge_attempt=2,
            mollie_charge_ref='nopay-c-2',
        )
        order_c.sudo().write({'mollie_hold_reason': 'unknown'})
        empty_list = self._mock_http_response(200, {'_embedded': {'payments': []}, '_links': {}})
        with patch.object(type(order_c), '_mollie_api_request', return_value=empty_list):
            notif = order_c.with_user(acc_mgr).action_mollie_confirm_no_payment()
        self.assertEqual(notif['params']['type'], 'warning')
        self.assertFalse(inv_c.mollie_charge_state)
        self.assertEqual(inv_c.mollie_charge_attempt, 2)
        self.assertEqual(order_c.mollie_hold_reason, 'blocked')

    # -------------------------------------------------------------------------
    # 11. Manual invoice edits: open charge blocked; empty/refused clears hold with notes
    # -------------------------------------------------------------------------
    def test_manual_invoice_actions_block_open_charge_and_clear_hold_on_empty_state(self):
        # 11a. Open charge states block post, cancel, draft reset, delete, and protected field edits
        for st in ('started', 'accepted', 'unknown'):
            inv_open = self._create_draft_invoice(self.order, mollie_charge_state=st)
            with self.assertRaises(UserError):
                inv_open.action_post()
            with self.assertRaises(UserError):
                inv_open.button_cancel()
            with self.assertRaises(UserError):
                inv_open.button_draft()
            with self.assertRaises(UserError):
                inv_open.unlink()
            with self.assertRaises(UserError):
                inv_open.write({'partner_id': self.partner.id})
            with self.assertRaises(UserError):
                inv_open.invoice_line_ids[:1].write({'price_unit': 12.0})
            inv_open.with_context(mollie_internal_draft_op=True).sudo().unlink()

        # 11b. Manual post of held draft (empty state) -> clears hold + posts "Posted by hand" note
        order_post = self._create_subscription_order()
        inv_post = self._create_draft_invoice(order_post, mollie_charge_state=False)
        order_post._mollie_put_on_hold(inv_post, 'amount', 'Higher amount')
        inv_post.action_post()
        self.assertEqual(inv_post.state, 'posted')
        self.assertFalse(order_post.mollie_hold_reason)
        if 'payment_exception' in order_post._fields:
            self.assertFalse(order_post.payment_exception)
        self.assertTrue(any('Posted by hand, no Mollie charge was made' in str(m.body or '') for m in order_post.message_ids))

        # 11c. Manual cancel of held draft -> clears hold + posts warning note
        order_cancel = self._create_subscription_order()
        inv_cancel = self._create_draft_invoice(order_cancel, mollie_charge_state='refused')
        order_cancel._mollie_put_on_hold(inv_cancel, 'refused', 'Declined')
        inv_cancel.button_cancel()
        self.assertFalse(order_cancel.mollie_hold_reason)
        self.assertTrue(any('makes a new invoice and charges the customer' in str(m.body or '') for m in order_cancel.message_ids))

        # 11d. Manual delete of held draft -> clears hold + posts warning note
        order_del = self._create_subscription_order()
        inv_del = self._create_draft_invoice(order_del, mollie_charge_state=False)
        order_del._mollie_put_on_hold(inv_del, 'credit', 'Zero total')
        inv_del.unlink()
        self.assertFalse(order_del.mollie_hold_reason)
        self.assertTrue(any('makes a new invoice and charges the customer' in str(m.body or '') for m in order_del.message_ids))

    # -------------------------------------------------------------------------
    # 12. Subscription transitions while on hold: paused, resumed, closed, exempt
    # -------------------------------------------------------------------------
    def test_subscription_transitions_while_on_hold(self):
        today = fields.Date.today()
        future = today + datetime.timedelta(days=5)

        # 12a. Paused -> keeps hold, clears retry_date; Resumed -> retry_date = today, refused_count = 0
        if 'subscription_state' in self.order._fields:
            self.order.sudo().write({
                'mollie_hold_reason': 'refused',
                'mollie_retry_date': future,
                'mollie_refused_count': 2,
            })
            self.order.sudo().write({'subscription_state': '4_paused'})
            self.assertEqual(self.order.mollie_hold_reason, 'refused')
            self.assertFalse(self.order.mollie_retry_date)

            self.order.sudo().write({'subscription_state': '3_progress'})
            self.assertEqual(self.order.mollie_retry_date, today)
            self.assertEqual(self.order.mollie_refused_count, 0)

            # 12b. Closed with empty/refused draft -> draft deleted & hold cleared
            order_close = self._create_subscription_order()
            draft_close = self._create_draft_invoice(order_close, mollie_charge_state='refused')
            draft_close_id = draft_close.id
            order_close.sudo().write({'mollie_hold_reason': 'refused'})
            order_close.sudo().write({'subscription_state': '6_churn'})
            self.assertFalse(self.env['account.move'].sudo().browse(draft_close_id).exists())
            self.assertFalse(order_close.mollie_hold_reason)

            # 12c. Closed with open ('started') draft -> untouched (recovery finishes it)
            order_close_open = self._create_subscription_order()
            draft_open = self._create_draft_invoice(order_close_open, mollie_charge_state='started')
            order_close_open.sudo().write({'mollie_hold_reason': 'unknown'})
            order_close_open.sudo().write({'subscription_state': '6_churn'})
            self.assertTrue(draft_open.exists())
            self.assertEqual(order_close_open.mollie_hold_reason, 'unknown')

        # 12d. Order becomes exempt while on no_mandate hold -> retry_date = today, release clears hold
        order_ex = self._create_subscription_order()
        draft_ex = self._create_draft_invoice(order_ex)
        draft_ex_id = draft_ex.id
        order_ex.sudo().write({'mollie_hold_reason': 'no_mandate', 'mollie_retry_date': future})
        order_ex.sudo().write({'mollie_exempt': True})
        self.assertEqual(order_ex.mollie_retry_date, today)

        self.env['sale.order']._mollie_release_holds()
        self.assertFalse(self.env['account.move'].sudo().browse(draft_ex_id).exists())
        self.assertFalse(order_ex.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 13. Consolidated invoice with two orders -> released together (or neither if unsafe)
    # -------------------------------------------------------------------------
    def test_consolidated_invoice_two_orders_released_together(self):
        today = fields.Date.today()
        order2 = self._create_subscription_order(price=25.0)
        orders = self.order | order2
        draft = self._create_draft_invoice(orders, mollie_charge_state='refused')
        draft_id = draft.id
        orders.sudo().write({
            'mollie_hold_reason': 'refused',
            'mollie_retry_date': today,
            'mollie_refused_count': 1,
        })

        self.env['sale.order']._mollie_release_holds()

        self.assertFalse(self.env['account.move'].sudo().browse(draft_id).exists())
        self.assertFalse(self.order.mollie_hold_reason)
        self.assertFalse(order2.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 14. Release runs 3 times on one day -> at most 1 new charge; switch OFF releases nothing
    # -------------------------------------------------------------------------
    def test_release_three_times_same_day_and_switch_off_releases_nothing(self):
        today = fields.Date.today()
        resp_422 = self._mock_http_response(422, {'status': 422, 'detail': 'Declined'})

        # Order on refused hold due today
        draft = self._create_draft_invoice(self.order, mollie_charge_state='refused')
        self.order.sudo().write({
            'mollie_hold_reason': 'refused',
            'mollie_retry_date': today,
            'mollie_refused_count': 0,
        })

        post_count = {'n': 0}

        def _fake_post(order_self, method, url, **kwargs):
            if method == 'POST':
                post_count['n'] += 1
            return resp_422

        # Run release + renewal 3 times on the same day -> only 1 charge (retry_date moves to today+3)
        for _ in range(3):
            self.env['sale.order']._mollie_release_holds()
            if not self.order.mollie_hold_reason:
                with patch.object(type(self.order), '_mollie_api_request', _fake_post):
                    self.order._create_recurring_invoice()

        self.assertEqual(post_count['n'], 1)
        self.assertEqual(self.order.mollie_retry_date, today + datetime.timedelta(days=3))

        # Switch OFF -> _mollie_release_holds does nothing
        self.env['ir.config_parameter'].sudo().set_param('mollie_recurring_payments.new_renewal_flow', 'False')
        order_off = self._create_subscription_order()
        draft_off = self._create_draft_invoice(order_off, mollie_charge_state='refused')
        order_off.sudo().write({'mollie_hold_reason': 'refused', 'mollie_retry_date': today})
        res = self.env['sale.order']._mollie_release_holds()
        self.assertFalse(res)
        self.assertTrue(draft_off.exists())
        self.assertEqual(order_off.mollie_hold_reason, 'refused')

    # -------------------------------------------------------------------------
    # 15. Daily summary activity updates in place & ZERO customer emails from hold/retry/release
    # -------------------------------------------------------------------------
    def test_daily_summary_activity_and_no_customer_emails(self):
        today = fields.Date.today()
        Mail = self.env['mail.mail'].sudo()
        initial_mail_count = Mail.search_count([('email_to', 'ilike', self.partner.email)])

        draft = self._create_draft_invoice(self.order)
        self.order._mollie_put_on_hold(draft, 'refused', 'Declined', retry_date=today)
        self.env['sale.order']._mollie_update_daily_summary_activity()
        self.env['sale.order']._mollie_release_holds()
        self.env['sale.order']._mollie_update_daily_summary_activity()

        # Zero customer emails generated by hold, daily summary, or release
        final_mail_count = Mail.search_count([('email_to', 'ilike', self.partner.email)])
        self.assertEqual(final_mail_count, initial_mail_count)

        # Exactly ONE daily summary activity per day (updated in place)
        summary = f'Mollie Daily Renewal Summary ({self.company.name}, {today.isoformat()})'
        acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'res.partner'),
            ('res_id', '=', self.company.partner_id.id),
            ('summary', '=', summary),
        ])
        self.assertEqual(len(acts), 1)

    # -------------------------------------------------------------------------
    # Step 4 Fixes: Savepoint-based auto_commit helper & 12 regression tests
    # -------------------------------------------------------------------------
    def _simulate_auto_commit(self):
        """
        Context manager that runs code with auto_commit=True inside TransactionCase
        by mapping cr.commit() -> RELEASE + new SAVEPOINT and cr.rollback() -> ROLLBACK TO SAVEPOINT.
        """
        from contextlib import contextmanager
        from odoo.addons.mollie_recurring_payments.models import sale_order as so_mod

        @contextmanager
        def _cm():
            cr = self.env.cr
            self.env.flush_all()
            sp_idx = [0]
            sp_name = lambda: f"mollie_ac_sp_{sp_idx[0]}"
            cr.execute(f"SAVEPOINT {sp_name()}")

            orig_commit = cr.commit
            orig_rollback = cr.rollback
            orig_test_enable = so_mod.config['test_enable']
            orig_test_file = so_mod.config['test_file']

            def fake_commit():
                self.env.flush_all()
                cr.execute(f"RELEASE SAVEPOINT {sp_name()}")
                sp_idx[0] += 1
                cr.execute(f"SAVEPOINT {sp_name()}")

            def fake_rollback():
                cr.execute(f"ROLLBACK TO SAVEPOINT {sp_name()}")
                self.env.invalidate_all()

            def fake_sub_commit(rec, auto_commit):
                if auto_commit:
                    fake_commit()

            cr.commit = fake_commit
            cr.rollback = fake_rollback
            so_mod.config['test_enable'] = False
            so_mod.config['test_file'] = False
            try:
                with patch.object(type(self.order), '_subscription_commit_cursor', fake_sub_commit, create=True):
                    yield
            finally:
                so_mod.config['test_enable'] = orig_test_enable
                so_mod.config['test_file'] = orig_test_file
                cr.commit = orig_commit
                cr.rollback = orig_rollback
                try:
                    cr.execute(f"RELEASE SAVEPOINT {sp_name()}")
                except Exception:
                    pass

        return _cm()

    # 16. C: Close an order on hold, with and without a failed payment id: stays closed, next run no POST
    def test_close_held_order_with_and_without_failed_payment_stays_closed(self):
        for with_pid in (False, True):
            order = self._create_subscription_order()
            draft = self._create_draft_invoice(
                order,
                mollie_charge_state='refused' if with_pid else False,
                mollie_payment_id='tr_step4_failed_close' if with_pid else False,
            )
            order._mollie_put_on_hold(draft, 'refused', 'Declined', retry_date=fields.Date.today())
            with self._simulate_auto_commit(), \
                 patch.object(type(order), '_mollie_api_request') as mock_api:
                order.write({'subscription_state': '6_churn'})
                self.env.cr.commit()
            mock_api.assert_not_called()
            self.assertEqual(order.subscription_state, '6_churn')
            self.assertFalse(order.mollie_hold_reason)
            self.assertFalse(draft.exists())

            # Next run: no POST
            with patch.object(type(order), '_mollie_api_request') as mock_api2:
                self.env['sale.order']._mollie_release_holds()
            mock_api2.assert_not_called()

    # 17. C: no_mandate, then a good mandate at Mollie: released, charged once
    def test_no_mandate_released_with_auto_commit_and_charged_once(self):
        today = fields.Date.today()
        partner_nm = self.env['res.partner'].create({
            'name': 'Step4 Fix3 No Mandate',
            'email': 'step4_fix3@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step4_fix3',
            'mollie_mandate_id': False,
            'mollie_mandate_status': False,
        })
        order = self._create_subscription_order(partner=partner_nm)
        draft = self._create_draft_invoice(order)
        order._mollie_put_on_hold(draft, 'no_mandate', 'No mandate', retry_date=today)

        mandate_resp = self._mock_http_response(200, {
            '_embedded': {'mandates': [{
                'id': 'mdt_step4_fix3_ok',
                'status': 'valid',
                'method': 'directdebit',
                'createdAt': '2026-01-01T10:00:00+00:00',
            }]},
        })
        post_calls = []

        def fake_api(rec, method, url, **kwargs):
            if method == 'POST' and url.endswith('/v2/payments'):
                post_calls.append(kwargs.get('json'))
                return self._mock_http_response(201, {
                    'id': 'tr_step4_fix3_paid',
                    'status': 'paid',
                    'method': 'directdebit',
                    'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                    'metadata': (kwargs.get('json') or {}).get('metadata') or {},
                })
            return mandate_resp

        with self._simulate_auto_commit(), \
             patch('odoo.addons.mollie_recurring_payments.models.res_partner.requests.get', return_value=mandate_resp), \
             patch.object(type(order), '_mollie_api_request', fake_api):
            self.env['sale.order']._mollie_release_holds()
            self.assertEqual(partner_nm.mollie_mandate_id, 'mdt_step4_fix3_ok')
            self.assertEqual(partner_nm.mollie_mandate_status, 'valid')
            self.assertFalse(order.mollie_hold_reason)
            self.assertFalse(draft.exists())

            order._create_recurring_invoice()

        self.assertEqual(len(post_calls), 1)
        self.assertEqual(order.last_payment_id, 'tr_step4_fix3_paid')

    # 18. C: "Charge again" with an error after the release: HOLD blocked
    def test_charge_again_error_after_release_puts_hold_blocked(self):
        order = self._create_subscription_order()
        draft = self._create_draft_invoice(order)
        order._mollie_put_on_hold(draft, 'refused', 'Declined', retry_date=fields.Date.today())

        with self._simulate_auto_commit(), \
             patch.object(type(order), '_create_recurring_invoice', side_effect=RuntimeError('Simulated crash after release')):
            notif = order.action_mollie_charge_again()

        self.assertEqual(notif['params']['type'], 'warning')
        self.assertEqual(order.mollie_hold_reason, 'blocked')
        self.assertIn('Simulated crash after release', order.mollie_hold_note or '')

    # 19. Draft credit note and draft invoice of a person on a held order: never deleted
    def test_manual_draft_invoice_and_credit_note_never_deleted(self):
        today = fields.Date.today()
        order = self._create_subscription_order()
        renewal_draft = self._create_draft_invoice(order, mollie_renewal_draft=True)
        manual_draft = self._create_draft_invoice(order, mollie_renewal_draft=False)
        credit_note = self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id,
                'name': 'Manual credit note',
                'quantity': 1.0,
                'price_unit': 10.0,
                'sale_line_ids': [(6, 0, order.order_line.ids)],
            })],
        })
        order._mollie_put_on_hold(renewal_draft, 'refused', 'Declined', retry_date=today)

        # Release holds: manual drafts stay, hold stays, retry_date moves to tomorrow
        self.env['sale.order']._mollie_release_holds()
        self.assertTrue(manual_draft.exists())
        self.assertTrue(credit_note.exists())
        self.assertTrue(renewal_draft.exists())
        self.assertEqual(order.mollie_hold_reason, 'refused')
        self.assertEqual(order.mollie_retry_date, today + datetime.timedelta(days=1))

        # Charge again: UserError, manual drafts stay
        with self.assertRaises(UserError):
            order.action_mollie_charge_again()
        self.assertTrue(manual_draft.exists())
        self.assertTrue(credit_note.exists())

        # Closing: renewal_draft deleted, manual drafts NEVER deleted
        order.write({'subscription_state': '6_churn'})
        self.assertFalse(renewal_draft.exists())
        self.assertTrue(manual_draft.exists())
        self.assertTrue(credit_note.exists())

    # 20. "Charge again" with another draft: UserError, hold stays
    def test_charge_again_with_manual_draft_raises_user_error_and_keeps_hold(self):
        order = self._create_subscription_order()
        renewal_draft = self._create_draft_invoice(order, mollie_renewal_draft=True)
        manual_draft = self._create_draft_invoice(order, mollie_renewal_draft=False)
        order._mollie_put_on_hold(renewal_draft, 'refused', 'Declined', retry_date=fields.Date.today())

        with self.assertRaisesRegex(UserError, 'There is another draft invoice on this order'):
            order.action_mollie_charge_again()
        self.assertEqual(order.mollie_hold_reason, 'refused')
        self.assertTrue(renewal_draft.exists())
        self.assertTrue(manual_draft.exists())

    # 21. "Charge again" as Sales manager and as Accounting manager without Settings rights: works
    def test_charge_again_as_sales_and_account_manager_without_settings_rights(self):
        sales_mgr = self._create_user('step4_fix4_smgr', ['sales_team.group_sale_manager'])
        acc_mgr = self._create_user('step4_fix4_amgr', ['account.group_account_manager'])

        for idx, mgr in enumerate((sales_mgr, acc_mgr), start=1):
            order = self._create_subscription_order()
            draft = self._create_draft_invoice(order)
            order._mollie_put_on_hold(draft, 'refused', 'Declined', retry_date=fields.Date.today())
            resp_ok = self._mock_http_response(201, {
                'id': f'tr_step4_fix4_mgr_{idx}',
                'status': 'paid',
                'method': 'directdebit',
                'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            })
            with patch.object(type(order), '_mollie_api_request', return_value=resp_ok):
                notif = order.with_user(mgr).action_mollie_charge_again()
            self.assertEqual(notif['params']['type'], 'success')
            self.assertFalse(order.mollie_hold_reason)
            self.assertTrue(any(f'Charge again by {mgr.name}' in str(m.body or '') for m in order.message_ids))

    # 22. Posted renewal invoice: reset to draft works, recovery leaves it alone, posting again makes no charge
    def test_posted_renewal_invoice_reset_to_draft_and_repost_no_charge(self):
        order = self._create_subscription_order()
        inv = self._create_draft_invoice(order)
        resp_ok = self._mock_http_response(201, {
            'id': 'tr_step4_fix6_posted',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(order), '_mollie_api_request', return_value=resp_ok):
            order._process_auto_invoice(inv)

        self.assertEqual(inv.state, 'posted')
        self.assertTrue(inv.mollie_charge_finished)

        # Finance resets to draft -> allowed!
        inv.button_draft()
        self.assertEqual(inv.state, 'draft')

        # Recovery leaves it alone (even if >10 min old)
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)
        self.env.cr.execute(
            "UPDATE account_move SET mollie_charge_started_at = %s WHERE id = %s",
            (old_dt, inv.id),
        )
        inv.invalidate_recordset(['mollie_charge_started_at'])
        with patch.object(type(order), '_mollie_api_request') as mock_api:
            self.env['sale.order']._mollie_recover_renewals()
        mock_api.assert_not_called()
        self.assertEqual(inv.state, 'draft')

        # Reposting makes no charge
        with patch.object(type(order), '_mollie_api_request') as mock_api2:
            inv.action_post()
        mock_api2.assert_not_called()
        self.assertEqual(inv.state, 'posted')

    # 23. After such a reset, a second invoice for the same renewal date: HOLD blocked
    def test_reset_finished_invoice_still_blocks_duplicate_renewal_date(self):
        today = fields.Date.today()
        order = self._create_subscription_order()
        order.sudo().write({'next_invoice_date': today})
        inv1 = self._create_draft_invoice(order)
        resp_ok = self._mock_http_response(201, {
            'id': 'tr_step4_fix6_dup',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(order), '_mollie_api_request', return_value=resp_ok):
            order._process_auto_invoice(inv1)
        inv1.button_draft()
        self.assertEqual(inv1.state, 'draft')
        self.assertTrue(inv1.mollie_charge_finished)

        # Second invoice for the same renewal date -> HOLD blocked, no POST
        order.sudo().write({'next_invoice_date': today})
        inv2 = self._create_draft_invoice(order)
        with patch.object(type(order), '_mollie_api_request') as mock_api:
            order._process_auto_invoice(inv2)
        mock_api.assert_not_called()
        self.assertEqual(inv2.state, 'draft')
        self.assertEqual(order.mollie_hold_reason, 'blocked')

    # 24. 401 for 5 days: one draft, one note, no POST after the first. Then a good key: charged once
    def test_http_401_for_five_days_then_good_key_charged_once(self):
        today = fields.Date.today()
        order = self._create_subscription_order()
        order.sudo().write({'next_invoice_date': today})
        draft = self._create_draft_invoice(order)

        # Day 1: initial POST returns 401 -> HOLD settings, 1 note, 1 draft
        resp_401 = self._mock_http_response(401, {'status': 401, 'detail': 'Unauthorized'})
        with patch.object(type(order), '_mollie_api_request', return_value=resp_401):
            order._process_auto_invoice(draft)
        self.assertEqual(order.mollie_hold_reason, 'settings')
        notes_after_day1 = len(order.message_ids)

        # Days 2..5: GET /v2/methods returns 401 -> no POST, no new note, draft stays
        post_calls = []
        get_calls = []

        def fake_401_probe(rec, method, url, **kwargs):
            if method == 'GET' and url.endswith('/v2/methods'):
                get_calls.append(url)
                return resp_401
            if method == 'POST':
                post_calls.append(url)
            return resp_401

        for _day in range(4):
            order.sudo().write({'mollie_retry_date': today})
            with patch.object(type(order), '_mollie_api_request', fake_401_probe):
                self.env['sale.order']._mollie_release_holds()
            self.assertEqual(order.mollie_hold_reason, 'settings')
            self.assertTrue(draft.exists())

        self.assertEqual(len(post_calls), 0)
        self.assertEqual(len(get_calls), 4)
        self.assertEqual(len(order.message_ids), notes_after_day1)

        # Day 6: good key -> GET /v2/methods returns 200 -> released & charged once
        order.sudo().write({'mollie_retry_date': today})
        resp_200_methods = self._mock_http_response(200, {'_embedded': {'methods': []}})
        resp_201_paid = self._mock_http_response(201, {
            'id': 'tr_step4_fix7_ok',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })

        def fake_good_key(rec, method, url, **kwargs):
            if method == 'GET' and url.endswith('/v2/methods'):
                return resp_200_methods
            if method == 'POST' and url.endswith('/v2/payments'):
                post_calls.append(url)
                return resp_201_paid
            return resp_200_methods

        with patch.object(type(order), '_mollie_api_request', fake_good_key):
            self.env['sale.order']._mollie_release_holds()
            self.assertFalse(order.mollie_hold_reason)
            self.assertFalse(draft.exists())
            order._create_recurring_invoice()

        self.assertEqual(len(post_calls), 1)
        self.assertEqual(order.last_payment_id, 'tr_step4_fix7_ok')

    # 25. Posting through _post() with an open charge: refused. With state refused: hold cleared
    def test_direct_post_guard_and_line_create_guard(self):
        order = self._create_subscription_order()
        inv_open = self._create_draft_invoice(order, mollie_charge_state='started')
        with self.assertRaises(UserError):
            inv_open._post()
        with self.assertRaises(UserError):
            self.env['account.move.line'].create({
                'move_id': inv_open.id,
                'product_id': self.product.id,
                'name': 'Extra line',
                'quantity': 1.0,
                'price_unit': 5.0,
            })
        inv_open.with_context(mollie_internal_draft_op=True).sudo().unlink()

        inv_refused = self._create_draft_invoice(order, mollie_charge_state='refused')
        order._mollie_put_on_hold(inv_refused, 'refused', 'Declined')
        inv_refused._post()
        self.assertEqual(inv_refused.state, 'posted')
        self.assertFalse(order.mollie_hold_reason)

    # 26. Second refusal and then a good charge: no open activities
    def test_second_refusal_then_good_charge_closes_all_activities(self):
        order = self._create_subscription_order()
        draft = self._create_draft_invoice(order)
        order.sudo().write({'mollie_refused_count': 1})
        order._mollie_apply_refusal(draft, 'failed', 'Declined 2nd time')
        acts_before = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('summary', 'like', 'Mollie Renewal 2nd Refusal%'),
        ])
        self.assertTrue(acts_before)

        # Good charge via _mollie_close_open_activities (called by Charge again / finish)
        order._mollie_close_open_activities(invoice=draft)
        acts_after = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('summary', 'like', 'Mollie Renewal 2nd Refusal%'),
        ])
        self.assertFalse(acts_after)

    # 27. Chargeback of an older payment with the pause setting ON: paused, payment fields unchanged
    def test_chargeback_of_older_payment_pauses_order_without_overwriting_payment_fields(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.auto_pause_on_failure', 'True'
        )
        order = self._create_subscription_order()
        order.sudo().write({
            'last_payment_id': 'tr_step4_fix10_newest',
            'mollie_last_payment_status': 'paid',
            'mollie_last_payment_paid': True,
            'mollie_last_payment_amount': 40.0,
        })
        older_cb_payload = {
            'id': 'tr_step4_fix10_older',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'amountChargedBack': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {},
        }
        order._mollie_sync_payment_data('tr_step4_fix10_older', older_cb_payload)

        # Subscription is paused, but newest payment fields are untouched
        self.assertEqual(order.subscription_state, '4_paused')
        self.assertEqual(order.last_payment_id, 'tr_step4_fix10_newest')
        self.assertEqual(order.mollie_last_payment_status, 'paid')
        self.assertTrue(order.mollie_last_payment_paid)

    # 28. Part 1.2: Pass 6 emails posted accepted invoice even though mollie_charge_finished is True
    def test_pass6_sends_unsent_posted_finished_invoice(self):
        order = self._create_subscription_order()
        inv = self._create_draft_invoice(order)
        resp_ok = self._mock_http_response(201, {
            'id': 'tr_step4_p1_2_pass6',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(order), '_mollie_api_request', return_value=resp_ok):
            order._process_auto_invoice(inv)
        self.assertEqual(inv.state, 'posted')
        self.assertTrue(inv.mollie_charge_finished)

        # Simulate crash before invoice email was sent, >10 min ago
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=20)
        self.env.cr.execute(
            "UPDATE account_move SET mollie_charge_started_at = %s, is_move_sent = FALSE WHERE id = %s",
            (old_dt, inv.id),
        )
        inv.invalidate_recordset(['mollie_charge_started_at', 'is_move_sent'])

        sent_ids = []

        def fake_send(rec, invoices):
            sent_ids.extend(invoices.ids)
            invoices.sudo().write({'is_move_sent': True})

        with patch.object(type(order), '_process_invoices_to_send', fake_send, create=True):
            self.env['sale.order']._mollie_recover_renewals()
        self.assertIn(inv.id, sent_ids)

    # 29. Part 1.3: Status job does NOT post a renewal invoice that Finance reset to draft
    def test_status_sync_does_not_post_reset_finished_draft(self):
        order = self._create_subscription_order()
        inv = self._create_draft_invoice(order)
        resp_pending = self._mock_http_response(201, {
            'id': 'tr_step4_p1_3_pending',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(order), '_mollie_api_request', return_value=resp_pending):
            order._process_auto_invoice(inv)
        self.assertEqual(inv.state, 'posted')
        self.assertTrue(inv.mollie_charge_finished)

        # Finance resets to draft
        inv.button_draft()
        self.assertEqual(inv.state, 'draft')

        # Status job syncs pending payment -> must NOT re-post the draft!
        ok = order._mollie_sync_payment_data('tr_step4_p1_3_pending', {
            'id': 'tr_step4_p1_3_pending',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv.id},
        })
        self.assertTrue(ok)
        self.assertEqual(inv.state, 'draft')

    # 30. Part 1.4: Reset finished invoice counts as "another draft" in release_holds & Charge again
    def test_reset_finished_invoice_blocks_release_and_charge_again(self):
        today = fields.Date.today()
        order = self._create_subscription_order()
        finished_inv = self._create_draft_invoice(order)
        resp_ok = self._mock_http_response(201, {
            'id': 'tr_step4_p1_4_fin',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(order), '_mollie_api_request', return_value=resp_ok):
            order._process_auto_invoice(finished_inv)
        finished_inv.button_draft()
        self.assertEqual(finished_inv.state, 'draft')
        self.assertTrue(finished_inv.mollie_charge_finished)

        # Put order on hold with a retry_date today
        order.sudo().write({
            'next_invoice_date': today,
            'mollie_hold_reason': 'refused',
            'mollie_retry_date': today,
        })
        self.env['sale.order']._mollie_release_holds()
        self.assertEqual(order.mollie_hold_reason, 'refused')
        self.assertEqual(order.mollie_retry_date, today + datetime.timedelta(days=1))
        self.assertTrue(finished_inv.exists())

        with self.assertRaisesRegex(UserError, 'There is another draft invoice on this order'):
            order.action_mollie_charge_again()

    # 31. Part 1.5: Concurrent Charge again hitting LockNotAvailable when another process is active -> no HOLD
    def test_charge_again_concurrent_lock_error_no_hold_when_other_process_active(self):
        order = self._create_subscription_order()
        draft = self._create_draft_invoice(order)
        order._mollie_put_on_hold(draft, 'refused', 'Declined', retry_date=fields.Date.today())

        def fake_concurrent_create(rec):
            # Simulate another worker already having created an open charge draft, then lock error
            self._create_draft_invoice(rec, mollie_charge_state='started')
            raise psycopg2.errors.LockNotAvailable('could not obtain lock')

        with patch.object(type(order), '_create_recurring_invoice', fake_concurrent_create):
            notif = order.action_mollie_charge_again()

        self.assertEqual(notif['params']['type'], 'warning')
        self.assertIn('Another process is already working on this order', notif['params']['message'])
        self.assertFalse(order.mollie_hold_reason)


