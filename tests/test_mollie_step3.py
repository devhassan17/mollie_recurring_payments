# -*- coding: utf-8 -*-
import datetime
from unittest.mock import MagicMock, patch

import requests

from odoo import fields
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'mollie_step3')
class TestMollieStep3(TransactionCase):

    def setUp(self):
        super().setUp()
        self.company = self.env.company
        self.currency = self.company.currency_id

        # Pricelist
        self.pricelist = self.env['product.pricelist'].search([
            ('company_id', 'in', (False, self.company.id)),
            ('currency_id', '=', self.currency.id),
        ], limit=1)
        if not self.pricelist:
            self.pricelist = self.env['product.pricelist'].create({
                'name': 'Step3 Test Pricelist',
                'currency_id': self.currency.id,
                'company_id': self.company.id,
            })

        # Partner with usable mandate
        self.partner = self.env['res.partner'].create({
            'name': 'Step3 Test Subscriber',
            'email': 'step3_subscriber@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step3_001',
            'mollie_mandate_id': 'mdt_step3_001',
            'mollie_mandate_status': 'valid',
        })

        # Accounts (Odoo 18 company_ids M2M compatible)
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
                'name': 'Step3 Sales Income',
                'code': 'INCS399',
                'account_type': 'income',
                **acc_vals,
            })

        self.mollie_account = Account.search(
            [('code', '=', '103001')] + acc_domain,
            limit=1,
        )
        if not self.mollie_account:
            self.mollie_account = Account.create({
                'name': 'Step3 Mollie Clearing',
                'code': '103001',
                'account_type': 'asset_current',
                'reconcile': True,
                **acc_vals,
            })

        # Dedicated Mollie journal
        journal_code = 'TS3M'
        idx = 1
        while self.env['account.journal'].search_count([
            ('code', '=', journal_code), ('company_id', '=', self.company.id),
        ]):
            idx += 1
            journal_code = f'T3{idx}'
        self.mollie_journal = self.env['account.journal'].create({
            'name': 'Step3 Mollie Journal',
            'type': 'bank',
            'code': journal_code,
            'sequence': 62,
            'company_id': self.company.id,
            'default_account_id': self.mollie_account.id,
        })

        # Mollie provider in test mode with test_ key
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
            self.mollie_provider.mollie_api_key = 'test_step3_mock_key'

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
                    'name': 'Step3 Monthly Plan',
                    'billing_period_value': 1,
                    'billing_period_unit': 'month',
                }
                if 'company_id' in Plan._fields:
                    plan_vals['company_id'] = self.company.id
                self.plan = Plan.create(plan_vals)

        product_vals = {
            'name': 'Step3 Recurring Coffee',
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

        # Default mock for _process_invoices_to_send so tests never send real emails
        def _default_mock_send(order_self, invoices):
            if 'is_move_sent' in invoices._fields:
                invoices.sudo().write({'is_move_sent': True})

        send_patcher = patch.object(
            type(self.order), '_process_invoices_to_send', _default_mock_send, create=True
        )
        send_patcher.start()
        self.addCleanup(send_patcher.stop)

    def _create_subscription_order(self, partner=None, price=40.0):
        partner = partner or self.partner
        vals = {
            'partner_id': partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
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

    def _create_draft_invoice(self, order, price=40.0, renewal_draft=True, create_dt=None, **charge_vals):
        inv = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': order.partner_id.id,
            'company_id': order.company_id.id,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id,
                'name': f'Step3 Renewal {order.name}',
                'quantity': 1.0,
                'price_unit': price,
                'account_id': self.income_account.id,
                'sale_line_ids': [(4, order.order_line[:1].id)],
            })],
        })
        vals = {'mollie_renewal_draft': renewal_draft}
        vals.update(charge_vals)
        inv.sudo().write(vals)
        if create_dt is not None:
            self.env.cr.execute(
                "UPDATE account_move SET create_date = %s WHERE id = %s",
                (create_dt, inv.id),
            )
            inv.invalidate_recordset(['create_date'])
        return inv

    def _mock_http_response(self, status_code=200, payload=None, headers=None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.headers = headers or {}
        resp.content = b'{}' if payload is not None else b''
        resp.json.return_value = payload if payload is not None else {}
        return resp

    # -------------------------------------------------------------------------
    # 1. Part 1.2: Switch OFF and left-behind draft -> HOLD blocked, 1 activity, no POST
    # -------------------------------------------------------------------------
    def test_switch_off_does_not_charge_left_behind_drafts(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.new_renewal_flow', 'False'
        )
        old_dt = fields.Datetime.now() - datetime.timedelta(hours=1)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=old_dt,
            renewal_draft=True,
            mollie_charge_state=False,
        )
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.env['sale.order']._mollie_recover_renewals()
        mock_api.assert_not_called()
        self.assertEqual(inv.state, 'draft')
        self.assertFalse(inv.mollie_charge_state)
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')
        self.assertEqual(self.order.mollie_hold_note, 'New renewal flow is OFF, this draft was not charged')
        acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=', f'Mollie Renewal Hold (blocked): {self.order.name}'),
        ])
        self.assertEqual(len(acts), 1)

    # -------------------------------------------------------------------------
    # 2. Accepted draft charged yesterday -> posted with Monta context & yesterday date
    # -------------------------------------------------------------------------
    def test_accepted_draft_recovered_with_monta_context_and_yesterday_dates(self):
        yesterday_dt = (fields.Datetime.now() - datetime.timedelta(days=1)).replace(microsecond=0)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=yesterday_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_yest_001',
            mollie_charge_started_at=yesterday_dt,
            mollie_charge_customer_id='cst_step3_001',
            mollie_charge_attempt=1,
            mollie_charge_ref='yest-1',
        )
        # Also create a fresh (<10 min) accepted draft that must NOT be touched yet
        recent_dt = fields.Datetime.now() - datetime.timedelta(minutes=2)
        order_recent = self._create_subscription_order()
        inv_recent = self._create_draft_invoice(
            order_recent,
            create_dt=recent_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_recent_001',
            mollie_charge_started_at=recent_dt,
            mollie_charge_attempt=1,
        )

        get_resp = self._mock_http_response(200, {
            'id': 'tr_step3_yest_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv.id, 'charge_ref': 'yest-1'},
        })

        observed = {}
        orig_action_post = type(inv).action_post

        def _spy_action_post(move_self, *args, **kwargs):
            if inv in move_self:
                observed['monta_renewal_run'] = move_self.env.context.get('monta_renewal_run')
                observed['recurring_automatic'] = move_self.env.context.get('recurring_automatic')
                observed['monta_renewal_run_started_utc'] = move_self.env.context.get('monta_renewal_run_started_utc')
                observed['mollie_last_charged_date'] = self.order.mollie_last_charged_date
            return orig_action_post(move_self, *args, **kwargs)

        with patch.object(type(self.order), '_mollie_api_request', return_value=get_resp) as mock_api, \
             patch.object(type(inv), 'action_post', _spy_action_post):
            self.env['sale.order']._mollie_recover_renewals()

        # Only GET (never POST!) for the old accepted draft
        mock_api.assert_called_once()
        self.assertEqual(mock_api.call_args.kwargs['method'], 'GET')
        self.assertEqual(inv.state, 'posted')
        self.assertTrue(observed.get('monta_renewal_run'))
        self.assertTrue(observed.get('recurring_automatic'))
        self.assertEqual(observed.get('monta_renewal_run_started_utc'), yesterday_dt)
        self.assertEqual(observed.get('mollie_last_charged_date'), yesterday_dt.date())
        self.assertEqual(self.order.mollie_last_charged_date, yesterday_dt.date())
        if 'payment_exception' in self.order._fields:
            self.assertFalse(self.order.payment_exception)

        # Fresh accepted draft (<10 min) untouched
        self.assertEqual(inv_recent.state, 'draft')

    # -------------------------------------------------------------------------
    # 3. Accepted draft, but failed at Mollie now -> HOLD refused, not posted
    # -------------------------------------------------------------------------
    def test_accepted_draft_failed_at_mollie_holds_refused_not_posted(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_acc_fail',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='accfail-1',
        )
        get_resp = self._mock_http_response(200, {
            'id': 'tr_step3_acc_fail',
            'status': 'failed',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv.id},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=get_resp):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(inv.state, 'draft')
        self.assertEqual(inv.mollie_charge_state, 'refused')
        self.assertEqual(self.order.mollie_hold_reason, 'refused')
        self.assertEqual(self.order.mollie_refused_count, 1)

    # -------------------------------------------------------------------------
    # 4. Posting fails twice -> one activity, no POST, other invoice still recovered
    # -------------------------------------------------------------------------
    def test_accepted_posting_fails_twice_one_activity_and_does_not_stop_other(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)
        inv_broken = self._create_draft_invoice(
            self.order,
            create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_broken_001',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='brk-1',
        )
        order_ok = self._create_subscription_order()
        inv_ok = self._create_draft_invoice(
            order_ok,
            create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_ok_001',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='ok-1',
        )

        def _fake_api(order_self, method, url, **kwargs):
            if method == 'POST':
                self.fail('Recovery must NEVER send POST for accepted drafts')
            if 'tr_step3_broken_001' in url:
                return self._mock_http_response(200, {
                    'id': 'tr_step3_broken_001',
                    'status': 'pending',
                    'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                    'metadata': {'invoice_id': inv_broken.id},
                })
            return self._mock_http_response(200, {
                'id': 'tr_step3_ok_001',
                'status': 'pending',
                'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                'metadata': {'invoice_id': inv_ok.id},
            })

        orig_action_post = type(inv_broken).action_post

        def _flaky_post(move_self, *args, **kwargs):
            if inv_broken in move_self:
                raise RuntimeError('Broken invoice posting error')
            return orig_action_post(move_self, *args, **kwargs)

        with patch.object(type(self.order), '_mollie_api_request', _fake_api), \
             patch.object(type(inv_broken), 'action_post', _flaky_post):
            self.env['sale.order']._mollie_recover_renewals()
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(inv_broken.state, 'draft')
        self.assertEqual(inv_broken.mollie_charge_state, 'accepted')
        self.assertEqual(inv_ok.state, 'posted')

        acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv_broken.id),
            ('summary', '=', f'Mollie Recovery Posting Failed: Invoice #{inv_broken.id}'),
        ])
        self.assertEqual(len(acts), 1)

    # -------------------------------------------------------------------------
    # 5. Customer ID changed on partner after charge -> still found via saved customer_id + pagination
    # -------------------------------------------------------------------------
    def test_changed_partner_customer_id_still_found_via_saved_charge_customer_id(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=old_dt,
            mollie_charge_state='started',
            mollie_charge_started_at=old_dt,
            mollie_charge_customer_id='cst_step3_original',
            mollie_charge_attempt=1,
            mollie_charge_ref=f'changed-cust-1',
        )
        # Partner's current customer ID changed after the charge!
        self.partner.sudo().write({'mollie_customer_id': 'cst_step3_brand_new'})

        called_urls = []
        now_iso = fields.Datetime.now().strftime('%Y-%m-%dT%H:%M:%S+00:00')

        def _fake_api(order_self, method, url, **kwargs):
            self.assertEqual(method, 'GET', 'Must not send POST when payment exists at Mollie')
            called_urls.append(url)
            if 'page2' not in url:
                return self._mock_http_response(200, {
                    '_embedded': {'payments': [{
                        'id': 'tr_other_999',
                        'status': 'paid',
                        'createdAt': now_iso,
                        'amount': {'currency': self.currency.name or 'EUR', 'value': '10.00'},
                        'metadata': {'charge_ref': 'other-1'},
                    }]},
                    '_links': {'next': {'href': 'https://api.mollie.com/v2/customers/cst_step3_original/payments?page2=1'}},
                })
            return self._mock_http_response(200, {
                '_embedded': {'payments': [{
                    'id': 'tr_step3_found_paginated',
                    'status': 'pending',
                    'method': 'directdebit',
                    'createdAt': now_iso,
                    'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                    'metadata': {'charge_ref': 'changed-cust-1', 'invoice_id': inv.id},
                }]},
                '_links': {},
            })

        with patch.object(type(self.order), '_mollie_api_request', _fake_api):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertTrue(any('cst_step3_original' in u for u in called_urls))
        self.assertFalse(any('cst_step3_brand_new' in u for u in called_urls))
        self.assertEqual(inv.state, 'posted')
        self.assertEqual(inv.mollie_payment_id, 'tr_step3_found_paginated')
        self.assertEqual(inv.mollie_charge_state, 'accepted')

    # -------------------------------------------------------------------------
    # 6. Customer lookup gives 404 -> waits, NEVER resets even after 2 hours
    # -------------------------------------------------------------------------
    def test_customer_lookup_404_waits_and_no_reset(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(hours=3)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=old_dt,
            mollie_charge_state='started',
            mollie_charge_started_at=old_dt,
            mollie_charge_customer_id='cst_step3_deleted',
            mollie_charge_attempt=1,
            mollie_charge_ref='cust404-1',
        )
        resp_404 = self._mock_http_response(404, {'status': 404, 'detail': 'Customer not found'})
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_404) as mock_api:
            self.env['sale.order']._mollie_recover_renewals()

        mock_api.assert_called_once()
        self.assertEqual(mock_api.call_args.kwargs['method'], 'GET')
        self.assertEqual(inv.state, 'draft')
        self.assertEqual(inv.mollie_charge_state, 'started')
        self.assertEqual(inv.mollie_charge_ref, 'cust404-1')

    # -------------------------------------------------------------------------
    # 7. Status job and webhook on protected draft: nothing posted, nothing written, webhook 200
    # -------------------------------------------------------------------------
    def test_status_job_and_webhook_ignore_protected_draft_and_webhook_returns_200(self):
        from odoo.addons.mollie_recurring_payments.controllers.main import MollieRecurringController

        for state in ('started', 'accepted', 'unknown'):
            order = self._create_subscription_order()
            pid = f'tr_step3_prot_{state}'
            inv = self._create_draft_invoice(
                order,
                mollie_charge_state=state,
                mollie_payment_id=pid,
                mollie_charge_started_at=fields.Datetime.now(),
            )
            order.sudo().write({
                'last_payment_id': pid,
                'mollie_last_payment_status': 'open',
                'mollie_last_payment_paid': False,
            })

            paid_payload = {
                'id': pid,
                'status': 'paid',
                'method': 'creditcard',
                'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                'metadata': {'invoice_id': inv.id, 'order_id': order.id},
            }

            # 7a. Direct status sync (5-min job path)
            ok = order._mollie_sync_payment_data(pid, paid_payload)
            self.assertTrue(ok)
            self.assertEqual(inv.state, 'draft')
            self.assertEqual(order.mollie_last_payment_status, 'open')
            self.assertFalse(order.mollie_last_payment_paid)

            # 7b. Webhook controller path -> returns HTTP 200 with body b"ok", nothing written/posted
            controller = MollieRecurringController()
            fake_req = MagicMock()
            fake_req.env = self.env
            mock_get_resp = self._mock_http_response(200, paid_payload)
            with patch('odoo.addons.mollie_recurring_payments.controllers.main.request', fake_req), \
                 patch('odoo.addons.mollie_recurring_payments.controllers.main.requests.get', return_value=mock_get_resp):
                webhook_res = controller.handle_subscription_webhook(id=pid)

            if hasattr(webhook_res, 'status_code'):
                self.assertEqual(webhook_res.status_code, 200)
                self.assertEqual(webhook_res.get_data(), b'ok')
            else:
                self.assertEqual(webhook_res, 'ok')
            self.assertEqual(inv.state, 'draft')
            self.assertEqual(order.mollie_last_payment_status, 'open')
            self.assertFalse(order.mollie_last_payment_paid)

    # -------------------------------------------------------------------------
    # 8. Not found: waits <2h; >2h released so left-behind charges attempt+1; cap at 3 -> HOLD blocked
    # -------------------------------------------------------------------------
    def test_not_found_left_behind_charges_attempt_plus_1_and_caps_at_3(self):
        # 8a. Under 2 hours -> waits, no POST
        dt_1h = fields.Datetime.now() - datetime.timedelta(hours=1)
        order_wait = self._create_subscription_order()
        inv_wait = self._create_draft_invoice(
            order_wait,
            create_dt=dt_1h,
            mollie_charge_state='started',
            mollie_charge_started_at=dt_1h,
            mollie_charge_customer_id='cst_step3_001',
            mollie_charge_attempt=1,
            mollie_charge_ref='wait-1',
        )
        empty_list_resp = self._mock_http_response(200, {'_embedded': {'payments': []}, '_links': {}})
        with patch.object(type(order_wait), '_mollie_api_request', return_value=empty_list_resp) as mock_api:
            self.env['sale.order']._mollie_recover_renewals()
        self.assertEqual(mock_api.call_args.kwargs['method'], 'GET')
        self.assertEqual(inv_wait.state, 'draft')
        self.assertEqual(inv_wait.mollie_charge_state, 'started')

        # 8b. Older than 2 hours, attempt=1 -> Pass 2 clears fields keeping attempt=1,
        #     Pass 3 charges ONCE with attempt=2 and monta_renewal_run_started_utc = now (not old create_date)!
        dt_3h = fields.Datetime.now() - datetime.timedelta(hours=3)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=dt_3h,
            mollie_charge_state='started',
            mollie_charge_started_at=dt_3h,
            mollie_charge_customer_id='cst_step3_001',
            mollie_charge_attempt=1,
            mollie_charge_ref='retry-1',
        )
        post_calls = []
        observed_ctx = {}
        orig_action_post = type(inv).action_post

        def _spy_post(move_self, *args, **kwargs):
            if inv in move_self:
                observed_ctx['monta_renewal_run_started_utc'] = move_self.env.context.get('monta_renewal_run_started_utc')
            return orig_action_post(move_self, *args, **kwargs)

        def _fake_api(order_self, method, url, **kwargs):
            if method == 'GET':
                return empty_list_resp
            post_calls.append(kwargs)
            return self._mock_http_response(201, {
                'id': 'tr_step3_attempt2_001',
                'status': 'pending',
                'method': 'directdebit',
                'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            })

        before_run = fields.Datetime.now() - datetime.timedelta(seconds=5)
        with patch.object(type(self.order), '_mollie_api_request', _fake_api), \
             patch.object(type(inv), 'action_post', _spy_post):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(len(post_calls), 1)
        self.assertEqual(inv.state, 'posted')
        self.assertEqual(inv.mollie_charge_attempt, 2)
        self.assertEqual(inv.mollie_charge_ref, f'{inv.id}-2')
        self.assertEqual(post_calls[0]['idempotency_key'], f'mollie-renewal-{inv.id}-2')
        self.assertIsNotNone(observed_ctx.get('monta_renewal_run_started_utc'))
        self.assertGreaterEqual(observed_ctx['monta_renewal_run_started_utc'], before_run)

        # 8c. Already at 3 attempts & not found >2h -> HOLD blocked, ZERO new POSTs!
        order_cap = self._create_subscription_order()
        inv_cap = self._create_draft_invoice(
            order_cap,
            create_dt=dt_3h,
            mollie_charge_state='started',
            mollie_charge_started_at=dt_3h,
            mollie_charge_customer_id='cst_step3_001',
            mollie_charge_attempt=3,
            mollie_charge_ref='cap-3',
        )
        post_calls_cap = []

        def _fake_api_cap(order_self, method, url, **kwargs):
            if method == 'POST':
                post_calls_cap.append(kwargs)
            return empty_list_resp

        with patch.object(type(order_cap), '_mollie_api_request', _fake_api_cap):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(len(post_calls_cap), 0)
        self.assertEqual(inv_cap.state, 'draft')
        self.assertEqual(order_cap.mollie_hold_reason, 'blocked')

    # -------------------------------------------------------------------------
    # 9. Left-behind drafts: 4 days old, next_invoice_date in future, manual draft
    # -------------------------------------------------------------------------
    def test_left_behind_draft_4_days_old_future_date_and_manual_draft(self):
        # 9a. 4 days old -> HOLD blocked, no POST
        dt_4d = fields.Datetime.now() - datetime.timedelta(days=4)
        inv_old = self._create_draft_invoice(self.order, create_dt=dt_4d, renewal_draft=True)

        # 9b. next_invoice_date in the future -> HOLD blocked, no POST
        dt_20m = fields.Datetime.now() - datetime.timedelta(minutes=20)
        order_future = self._create_subscription_order()
        if 'next_invoice_date' in order_future._fields:
            order_future.sudo().write({'next_invoice_date': fields.Date.today() + datetime.timedelta(days=15)})
        inv_future = self._create_draft_invoice(order_future, create_dt=dt_20m, renewal_draft=True)

        # 9c. Manual draft (mollie_renewal_draft=False) -> completely untouched
        order_manual = self._create_subscription_order()
        inv_manual = self._create_draft_invoice(order_manual, create_dt=dt_20m, renewal_draft=False)

        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.env['sale.order']._mollie_recover_renewals()

        mock_api.assert_not_called()
        self.assertEqual(inv_old.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')

        if 'next_invoice_date' in order_future._fields:
            self.assertEqual(inv_future.state, 'draft')
            self.assertEqual(order_future.mollie_hold_reason, 'blocked')

        self.assertEqual(inv_manual.state, 'draft')
        self.assertFalse(order_manual.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 10. Pass 4: clears recent posted exception, ignores old accepted & unrelated orders
    # -------------------------------------------------------------------------
    def test_pass_4_clears_recent_exception_and_ignores_old_or_unrelated(self):
        if 'payment_exception' not in self.order._fields or 'next_invoice_date' not in self.order._fields:
            return
        future_date = fields.Date.today() + datetime.timedelta(days=30)

        # 10a. Eligible: posted accepted invoice within 48h, newest, no hold, next_invoice_date > today
        inv_recent = self._create_draft_invoice(
            self.order,
            mollie_charge_state='accepted',
            mollie_charge_started_at=fields.Datetime.now() - datetime.timedelta(hours=2),
            mollie_payment_id='tr_step3_p4_recent',
        )
        inv_recent.with_context(mollie_internal_draft_op=True).action_post()
        tx_recent = self.order._mollie_find_or_create_transaction(
            'tr_step3_p4_recent', 40.0, invoice=inv_recent, mollie_method_code='directdebit',
        )
        tx_recent._set_pending()
        self.order.sudo().write({
            'payment_exception': True,
            'next_invoice_date': future_date,
            'mollie_hold_reason': False,
        })

        # 10b. NOT eligible: old accepted invoice (>48h ago, e.g. 5 days old) -> new real exception must stay!
        order_old = self._create_subscription_order()
        inv_old = self._create_draft_invoice(
            order_old,
            mollie_charge_state='accepted',
            mollie_charge_started_at=fields.Datetime.now() - datetime.timedelta(days=5),
            mollie_payment_id='tr_step3_p4_old',
        )
        inv_old.with_context(mollie_internal_draft_op=True).action_post()
        tx_old = order_old._mollie_find_or_create_transaction(
            'tr_step3_p4_old', 40.0, invoice=inv_old, mollie_method_code='directdebit',
        )
        tx_old._set_pending()
        order_old.sudo().write({
            'payment_exception': True,
            'next_invoice_date': future_date,
            'mollie_hold_reason': False,
        })

        # 10c. NOT eligible: order not from our flow (no Mollie accepted invoice)
        order_other = self._create_subscription_order()
        order_other.sudo().write({
            'payment_exception': True,
            'next_invoice_date': future_date,
            'mollie_hold_reason': False,
        })

        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.env['sale.order']._mollie_recover_renewals()
        mock_api.assert_not_called()

        self.order.invalidate_recordset(['payment_exception'])
        order_old.invalidate_recordset(['payment_exception'])
        order_other.invalidate_recordset(['payment_exception'])

        self.assertFalse(self.order.payment_exception)
        self.assertTrue(order_old.payment_exception)
        self.assertTrue(order_other.payment_exception)

    # -------------------------------------------------------------------------
    # 11. Found payment with different amount or different invoice_id -> HOLD unknown, not finished
    # -------------------------------------------------------------------------
    def test_found_payment_mismatched_amount_or_invoice_id_holds_unknown(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)

        # 11a. Different amount (99.00 vs 40.00)
        inv_amt = self._create_draft_invoice(
            self.order,
            create_dt=old_dt,
            mollie_charge_state='unknown',
            mollie_payment_id='tr_step3_mismatch_amt',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='mm-amt-1',
        )
        resp_amt = self._mock_http_response(200, {
            'id': 'tr_step3_mismatch_amt',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '99.00'},
            'metadata': {'invoice_id': inv_amt.id, 'charge_ref': 'mm-amt-1'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_amt):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(inv_amt.state, 'draft')
        self.assertEqual(inv_amt.mollie_charge_state, 'unknown')
        self.assertEqual(self.order.mollie_hold_reason, 'unknown')

        # 11b. Different metadata.invoice_id
        order2 = self._create_subscription_order()
        inv_id = self._create_draft_invoice(
            order2,
            create_dt=old_dt,
            mollie_charge_state='unknown',
            mollie_payment_id='tr_step3_mismatch_inv',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='mm-inv-1',
        )
        resp_inv = self._mock_http_response(200, {
            'id': 'tr_step3_mismatch_inv',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv_id.id + 999999, 'charge_ref': 'mm-inv-1'},
        })
        with patch.object(type(order2), '_mollie_api_request', return_value=resp_inv):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(inv_id.state, 'draft')
        self.assertEqual(inv_id.mollie_charge_state, 'unknown')
        self.assertEqual(order2.mollie_hold_reason, 'unknown')

    # -------------------------------------------------------------------------
    # 12. Unresolved > 24 hours -> one Finance activity (idempotent)
    # -------------------------------------------------------------------------
    def test_unresolved_over_24h_creates_single_finance_activity(self):
        dt_25h = fields.Datetime.now() - datetime.timedelta(hours=25)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=dt_25h,
            mollie_charge_state='unknown',
            mollie_charge_started_at=dt_25h,
            mollie_charge_customer_id='cst_step3_001',
            mollie_charge_attempt=1,
            mollie_charge_ref='unres24-1',
        )
        with patch.object(type(self.order), '_mollie_api_request', side_effect=requests.Timeout('down')):
            self.env['sale.order']._mollie_recover_renewals()
            self.env['sale.order']._mollie_recover_renewals()

        acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv.id),
            ('summary', '=', 'Mollie Renewal Unresolved >24h: unres24-1'),
        ])
        self.assertEqual(len(acts), 1)

    # -------------------------------------------------------------------------
    # 13. Recovery raises an error -> 5-minute status refresh STILL runs
    # -------------------------------------------------------------------------
    def test_recovery_error_does_not_stop_status_refresh(self):
        self.order.sudo().write({
            'last_payment_id': 'tr_step3_refresh_ok',
            'mollie_last_payment_status': 'pending',
            'mollie_last_payment_paid': False,
        })
        called_sync = []

        def _fake_fetch(order_self, pid, tx=None, raise_on_error=False):
            called_sync.append((order_self.id, pid))
            return True

        with patch.object(type(self.order), '_mollie_recover_renewals', side_effect=RuntimeError('recovery crash')), \
             patch.object(type(self.order), '_mollie_subscription_status_refresh_domain', return_value=[('id', '=', self.order.id)]), \
             patch.object(type(self.order), '_mollie_paid_tx_chargeback_domain', return_value=[('id', '=', 0)]), \
             patch.object(type(self.order), '_mollie_legacy_paid_order_chargeback_domain', return_value=[('id', '=', 0)]), \
             patch.object(type(self.order), '_mollie_fetch_and_sync_payment', _fake_fetch):
            res = self.env['sale.order'].cron_refresh_mollie_last_payment_status()

        self.assertTrue(res)
        self.assertEqual(called_sync, [(self.order.id, 'tr_step3_refresh_ok')])

    # -------------------------------------------------------------------------
    # 14. Retry-After: 3600 on 429 is capped at 60 seconds
    # -------------------------------------------------------------------------
    def test_retry_after_3600_capped_at_60_seconds(self):
        resp_429 = self._mock_http_response(429, {'status': 429}, headers={'Retry-After': '3600'})
        resp_200 = self._mock_http_response(200, {'id': 'tr_step3_after429', 'status': 'paid'})
        with patch('odoo.addons.mollie_recurring_payments.models.sale_order.requests.request', side_effect=[resp_429, resp_200]), \
             patch('odoo.addons.mollie_recurring_payments.models.sale_order.time.sleep') as mock_sleep:
            res = self.order._mollie_api_request('GET', 'https://api.mollie.com/v2/payments/tr_step3_after429')

        self.assertEqual(res.status_code, 200)
        mock_sleep.assert_called_once_with(60)

    # -------------------------------------------------------------------------
    # 15. Bug 3 -> Requirement 9: draft with payment_id & empty state becomes unknown, then recovery finishes it
    # -------------------------------------------------------------------------
    def test_bug3_draft_with_payment_id_sets_unknown_then_recovery_finishes(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)
        inv = self._create_draft_invoice(
            self.order,
            create_dt=old_dt,
            mollie_payment_id='tr_step3_bug3_001',
            mollie_charge_state=False,
        )
        # Step 2 pre-charge guard sets mollie_charge_state='unknown' + HOLD unknown, no POST
        with patch.object(type(self.order), '_mollie_api_request') as mock_post:
            self.order._process_auto_invoice(inv)
        mock_post.assert_not_called()
        self.assertEqual(inv.state, 'draft')
        self.assertEqual(inv.mollie_charge_state, 'unknown')
        self.assertEqual(self.order.mollie_hold_reason, 'unknown')

        # Step 3 recovery looks up tr_step3_bug3_001 directly, verifies amount/currency/invoice_id, and posts it
        get_resp = self._mock_http_response(200, {
            'id': 'tr_step3_bug3_001',
            'status': 'paid',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv.id},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=get_resp) as mock_get:
            self.env['sale.order']._mollie_recover_renewals()

        mock_get.assert_called_once()
        self.assertEqual(mock_get.call_args.kwargs['method'], 'GET')
        self.assertEqual(inv.state, 'posted')
        self.assertEqual(inv.mollie_charge_state, 'accepted')
        self.assertFalse(self.order.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 16. Bug 1: Incomplete list / error payload / payments null / broken item / untrusted next host -> wait
    # -------------------------------------------------------------------------
    def test_lookup_incomplete_list_broken_item_and_untrusted_next_host_wait(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(hours=3)
        bad_payloads = [
            {},
            {'status': 500},
            {'_embedded': {'payments': None}},
            {'_embedded': {'payments': ['not-an-object']}},
            {'_embedded': {'payments': [{'id': 'tr_no_created', 'status': 'paid'}]}},
            {
                '_embedded': {'payments': []},
                '_links': {'next': {'href': 'https://evil.example.test/v2/customers/cst_step3_001/payments'}},
            },
        ]
        for idx, payload in enumerate(bad_payloads, start=1):
            order = self._create_subscription_order()
            inv = self._create_draft_invoice(
                order,
                create_dt=old_dt,
                mollie_charge_state='started',
                mollie_charge_started_at=old_dt,
                mollie_charge_customer_id='cst_step3_001',
                mollie_charge_attempt=1,
                mollie_charge_ref=f'badlist-{idx}',
            )
            called_urls = []

            def _fake_api(order_self, method, url, **kwargs):
                self.assertEqual(method, 'GET', f'Must never POST for bad payload #{idx}')
                called_urls.append(url)
                return self._mock_http_response(200, payload)

            with patch.object(type(order), '_mollie_api_request', _fake_api):
                self.env['sale.order']._mollie_recover_renewals()

            self.assertEqual(inv.state, 'draft', f'Payload #{idx} must stay draft')
            self.assertEqual(inv.mollie_charge_state, 'started', f'Payload #{idx} must stay started (not reset)')
            self.assertFalse(any('evil.example.test' in u for u in called_urls), 'Must never call untrusted host')
            # Clean up charge state so next iteration doesn't re-process previous test draft
            inv.sudo().write({'mollie_charge_state': False, 'mollie_renewal_draft': False})

    # -------------------------------------------------------------------------
    # 17. Bug 2: Switch OFF with started/unknown/accepted -> old loop no POST, recovery finishes with Monta
    # -------------------------------------------------------------------------
    def test_switch_off_with_started_unknown_accepted_skips_old_loop_and_recovers(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.new_renewal_flow', 'False'
        )
        old_dt = (fields.Datetime.now() - datetime.timedelta(hours=1)).replace(microsecond=0)
        today = fields.Date.today()

        o_started = self._create_subscription_order()
        inv_started = self._create_draft_invoice(
            o_started, create_dt=old_dt,
            mollie_charge_state='started', mollie_charge_started_at=old_dt,
            mollie_charge_customer_id='cst_step3_001', mollie_charge_attempt=1, mollie_charge_ref='off-st-1',
        )
        o_unknown = self._create_subscription_order()
        inv_unknown = self._create_draft_invoice(
            o_unknown, create_dt=old_dt,
            mollie_charge_state='unknown', mollie_charge_started_at=old_dt,
            mollie_payment_id='tr_step3_off_unk', mollie_charge_attempt=1, mollie_charge_ref='off-unk-1',
        )
        o_accepted = self._create_subscription_order()
        inv_accepted = self._create_draft_invoice(
            o_accepted, create_dt=old_dt,
            mollie_charge_state='accepted', mollie_charge_started_at=old_dt,
            mollie_payment_id='tr_step3_off_acc', mollie_charge_attempt=1, mollie_charge_ref='off-acc-1',
        )
        all_orders = o_started | o_unknown | o_accepted

        # 17a. Legacy _cron_recurring_create_invoice skips all 3 orders (ZERO POSTs)
        from odoo.addons.mollie_recurring_payments.models.sale_order import SaleOrder as MollieSaleOrder
        mro = type(o_started).__mro__
        mollie_idx = mro.index(MollieSaleOrder)
        parent_cls = next(
            (cls for cls in mro[mollie_idx + 1:] if '_cron_recurring_create_invoice' in cls.__dict__),
            mro[mollie_idx + 1],
        )
        with patch.object(type(o_started), '_mollie_api_request') as mock_post, \
             patch.object(type(o_started), '_mollie_subscription_base_domain', return_value=[('id', 'in', all_orders.ids)]), \
             patch.object(parent_cls, '_cron_recurring_create_invoice', return_value=True, create=True):
            self.env['sale.order']._cron_recurring_create_invoice()
        mock_post.assert_not_called()

        # 17b. Recovery STILL finishes all 3 drafts with Monta context even while switch is OFF!
        now_iso = fields.Datetime.now().strftime('%Y-%m-%dT%H:%M:%S+00:00')
        monta_flags = {}
        orig_action_post = type(inv_started).action_post

        def _spy_post(move_self, *args, **kwargs):
            for m in move_self:
                if m.id in (inv_started.id, inv_unknown.id, inv_accepted.id):
                    monta_flags[m.id] = bool(move_self.env.context.get('monta_renewal_run'))
            return orig_action_post(move_self, *args, **kwargs)

        def _fake_recovery_get(order_self, method, url, **kwargs):
            self.assertEqual(method, 'GET', 'Recovery must never POST when switch is OFF')
            if 'tr_step3_off_acc' in url:
                return self._mock_http_response(200, {
                    'id': 'tr_step3_off_acc', 'status': 'pending', 'method': 'directdebit',
                    'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                    'metadata': {'invoice_id': inv_accepted.id},
                })
            if 'tr_step3_off_unk' in url:
                return self._mock_http_response(200, {
                    'id': 'tr_step3_off_unk', 'status': 'pending', 'method': 'directdebit',
                    'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                    'metadata': {'invoice_id': inv_unknown.id},
                })
            return self._mock_http_response(200, {
                '_embedded': {'payments': [{
                    'id': 'tr_step3_off_st', 'status': 'pending', 'method': 'directdebit',
                    'createdAt': now_iso,
                    'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                    'metadata': {'charge_ref': 'off-st-1', 'invoice_id': inv_started.id},
                }]},
                '_links': {},
            })

        with patch.object(type(o_started), '_mollie_api_request', _fake_recovery_get), \
             patch.object(type(inv_started), 'action_post', _spy_post):
            self.env['sale.order']._mollie_recover_renewals()

        for inv in (inv_started, inv_unknown, inv_accepted):
            self.assertEqual(inv.state, 'posted')
            self.assertTrue(monta_flags.get(inv.id), f'Expected monta_renewal_run=True for invoice {inv.id}')

    # -------------------------------------------------------------------------
    # 18. Bug 2b: Switch OFF and surely not found -> HOLD blocked, no POST
    # -------------------------------------------------------------------------
    def test_switch_off_surely_not_found_holds_blocked_no_post(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.new_renewal_flow', 'False'
        )
        old_dt = fields.Datetime.now() - datetime.timedelta(hours=3)
        inv = self._create_draft_invoice(
            self.order, create_dt=old_dt, renewal_draft=True,
            mollie_charge_state='started', mollie_charge_started_at=old_dt,
            mollie_charge_customer_id='cst_step3_001', mollie_charge_attempt=1, mollie_charge_ref='off-nf-1',
        )
        empty_resp = self._mock_http_response(200, {'_embedded': {'payments': []}, '_links': {}})

        def _fake_api(order_self, method, url, **kwargs):
            self.assertEqual(method, 'GET', 'Switch OFF must NEVER send a POST')
            return empty_resp

        with patch.object(type(self.order), '_mollie_api_request', _fake_api):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(inv.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')

    # -------------------------------------------------------------------------
    # 19. Bug 2: Switch OFF and no invoices of the new flow -> old flow works unchanged
    # -------------------------------------------------------------------------
    def test_switch_off_no_new_flow_invoices_old_flow_unchanged(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.new_renewal_flow', 'False'
        )
        today = fields.Date.today()
        mock_post_resp = self._mock_http_response(201, {
            'id': 'tr_step3_legacy_ok',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        created_inv = {}

        def _fake_super_cron(model_self):
            inv = self.env['account.move'].create({
                'move_type': 'out_invoice',
                'partner_id': self.partner.id,
                'company_id': self.company.id,
                'invoice_line_ids': [(0, 0, {
                    'product_id': self.product.id,
                    'name': 'Legacy Renewal',
                    'quantity': 1.0,
                    'price_unit': 40.0,
                    'account_id': self.income_account.id,
                    'sale_line_ids': [(4, self.order.order_line[:1].id)],
                })],
            })
            inv.action_post()
            created_inv['inv'] = inv
            return True

        from odoo.addons.mollie_recurring_payments.models.sale_order import SaleOrder as MollieSaleOrder
        mro = type(self.order).__mro__
        mollie_idx = mro.index(MollieSaleOrder)
        parent_cls = next(
            (cls for cls in mro[mollie_idx + 1:] if '_cron_recurring_create_invoice' in cls.__dict__),
            mro[mollie_idx + 1],
        )

        with patch.object(type(self.order), '_mollie_api_request', return_value=mock_post_resp) as mock_api, \
             patch.object(parent_cls, '_cron_recurring_create_invoice', _fake_super_cron, create=True), \
             patch.object(type(self.order), '_mollie_subscription_base_domain', return_value=[('id', '=', self.order.id)]):
            self.env['sale.order']._cron_recurring_create_invoice()

        mock_api.assert_called_once()
        self.assertEqual(self.order.last_payment_id, 'tr_step3_legacy_ok')
        self.assertEqual(self.order.mollie_last_charged_date, today)
        self.assertEqual(created_inv['inv'].mollie_payment_id, 'tr_step3_legacy_ok')

    # -------------------------------------------------------------------------
    # 20. Bug 3: Pass 5 books paid posted invoice once; 2nd run does nothing; pending SEPA excluded
    # -------------------------------------------------------------------------
    def test_pass_5_paid_posted_handler_failed_books_once_and_second_run_does_nothing(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)

        # Posted accepted invoice whose paid handler failed (no tx, invoice still not_paid)
        inv_paid = self._create_draft_invoice(
            self.order, create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_charge_started_at=old_dt,
            mollie_payment_id='tr_step3_p5_paid_001',
            mollie_charge_attempt=1,
            mollie_charge_ref='p5-paid-1',
        )
        inv_paid.with_context(mollie_internal_draft_op=True).action_post()
        self.order.sudo().write({
            'last_payment_id': 'tr_step3_p5_paid_001',
            'mollie_last_payment_status': 'paid',
            'mollie_last_payment_paid': True,
        })
        self.assertEqual(inv_paid.payment_state, 'not_paid')

        # Normal pending SEPA posted invoice WITH a pending tx -> must NOT be polled by Pass 5!
        order_sepa = self._create_subscription_order()
        inv_sepa = self._create_draft_invoice(
            order_sepa, create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_charge_started_at=old_dt,
            mollie_payment_id='tr_step3_p5_sepa_pending',
            mollie_charge_attempt=1,
            mollie_charge_ref='p5-sepa-1',
        )
        inv_sepa.with_context(mollie_internal_draft_op=True).action_post()
        order_sepa.sudo().write({
            'last_payment_id': 'tr_step3_p5_sepa_pending',
            'mollie_last_payment_status': 'pending',
            'mollie_last_payment_paid': False,
        })
        tx_sepa = order_sepa._mollie_find_or_create_transaction(
            'tr_step3_p5_sepa_pending', 40.0, invoice=inv_sepa, mollie_method_code='directdebit',
        )
        tx_sepa._set_pending()

        get_paid_resp = self._mock_http_response(200, {
            'id': 'tr_step3_p5_paid_001',
            'status': 'paid',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })

        # Run 1: Pass 5 books payment for inv_paid, ignores inv_sepa
        with patch.object(type(self.order), '_mollie_api_request', return_value=get_paid_resp) as mock_api_1:
            self.env['sale.order']._mollie_recover_renewals()

        mock_api_1.assert_called_once()
        self.assertIn('tr_step3_p5_paid_001', mock_api_1.call_args.kwargs['url'])
        inv_paid.invalidate_recordset(['payment_state'])
        self.assertIn(inv_paid.payment_state, ('in_payment', 'paid'))
        payments = self.env['account.payment'].sudo().search([('mollie_payment_id', '=', 'tr_step3_p5_paid_001')])
        self.assertEqual(len(payments), 1)

        # Run 2: Pass 5 does nothing (zero API calls, still 1 payment)
        with patch.object(type(self.order), '_mollie_api_request') as mock_api_2:
            self.env['sale.order']._mollie_recover_renewals()

        mock_api_2.assert_not_called()
        payments_after = self.env['account.payment'].sudo().search([('mollie_payment_id', '=', 'tr_step3_p5_paid_001')])
        self.assertEqual(len(payments_after), 1)

    # -------------------------------------------------------------------------
    # 21. Bug 4: Same HOLD in 5 runs -> 1 note, 1 activity, mollie_hold_since unchanged;
    #            24h alert never recreates after Finance marks it done
    # -------------------------------------------------------------------------
    def test_same_hold_five_runs_dedup_and_unresolved_alerted_flag(self):
        dt_25h = fields.Datetime.now() - datetime.timedelta(hours=25)
        inv = self._create_draft_invoice(
            self.order, create_dt=dt_25h,
            mollie_charge_state='unknown',
            mollie_payment_id='tr_step3_dedup_001',
            mollie_charge_started_at=dt_25h,
            mollie_charge_attempt=1,
            mollie_charge_ref='dedup-1',
        )
        mismatch_resp = self._mock_http_response(200, {
            'id': 'tr_step3_dedup_001',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '99.00'},
            'metadata': {'invoice_id': inv.id},
        })

        # Run 1: creates hold note, hold activity, and 24h unresolved activity
        with patch.object(type(self.order), '_mollie_api_request', return_value=mismatch_resp):
            self.env['sale.order']._mollie_recover_renewals()

        first_hold_since = self.order.mollie_hold_since
        self.assertTrue(first_hold_since)
        self.assertTrue(inv.mollie_unresolved_alerted)

        # Mark 24h activity as done by Finance -> must NOT be recreated on subsequent runs
        act_24h = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv.id),
            ('summary', '=', 'Mollie Renewal Unresolved >24h: dedup-1'),
        ])
        self.assertEqual(len(act_24h), 1)
        act_24h.action_done()

        # Run 4 more times (even resetting mollie_recovery_checked_at to force re-evaluation)
        for _ in range(4):
            inv.sudo().write({'mollie_recovery_checked_at': False})
            with patch.object(type(self.order), '_mollie_api_request', return_value=mismatch_resp):
                self.env['sale.order']._mollie_recover_renewals()

        self.order.invalidate_recordset()
        self.assertEqual(self.order.mollie_hold_since, first_hold_since)
        hold_notes = self.order.message_ids.filtered(
            lambda m: 'Mollie renewal placed on hold (unknown)' in str(m.body or '')
        )
        self.assertEqual(len(hold_notes), 1)
        hold_acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=', f'Mollie Renewal Hold (unknown): {self.order.name}'),
        ])
        self.assertEqual(len(hold_acts), 1)
        act_24h_after = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv.id),
            ('summary', '=', 'Mollie Renewal Unresolved >24h: dedup-1'),
        ])
        self.assertEqual(len(act_24h_after), 0)

    # -------------------------------------------------------------------------
    # 22. Bug 5: Batch limit 2 with 4 held/unrelated orders still handles order 5 (Pass 3 & Pass 4)
    # -------------------------------------------------------------------------
    def test_batch_limit_2_with_4_held_orders_handles_order_5_pass3_and_pass4(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(minutes=30)
        future_date = fields.Date.today() + datetime.timedelta(days=30)

        # Pass 3 setup: 4 held orders with left-behind drafts + 5th unheld order with left-behind draft
        for _ in range(4):
            held_order = self._create_subscription_order()
            held_order.sudo().write({'mollie_hold_reason': 'refused', 'mollie_hold_note': 'Previously refused'})
            self._create_draft_invoice(held_order, create_dt=old_dt, renewal_draft=True)

        order5_p3 = self._create_subscription_order()
        inv5_p3 = self._create_draft_invoice(order5_p3, create_dt=old_dt, renewal_draft=True)

        # Pass 4 setup: 4 unrelated orders with payment_exception=True + 5th order with recent posted accepted invoice
        if 'payment_exception' in self.order._fields and 'next_invoice_date' in self.order._fields:
            for _ in range(4):
                unrel = self._create_subscription_order()
                unrel.sudo().write({'payment_exception': True, 'next_invoice_date': future_date})

            order5_p4 = self._create_subscription_order()
            inv5_p4 = self._create_draft_invoice(
                order5_p4,
                mollie_charge_state='accepted',
                mollie_charge_started_at=fields.Datetime.now() - datetime.timedelta(hours=1),
                mollie_payment_id='tr_step3_b5_p4_005',
            )
            inv5_p4.with_context(mollie_internal_draft_op=True).action_post()
            tx5_p4 = order5_p4._mollie_find_or_create_transaction(
                'tr_step3_b5_p4_005', 40.0, invoice=inv5_p4, mollie_method_code='directdebit',
            )
            tx5_p4._set_pending()
            order5_p4.sudo().write({'payment_exception': True, 'next_invoice_date': future_date})

        post_resp = self._mock_http_response(201, {
            'id': 'tr_step3_b5_p3_005',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })

        with patch('odoo.addons.mollie_recurring_payments.models.sale_order.MOLLIE_RECOVERY_BATCH_LIMIT', 2), \
             patch.object(type(self.order), '_mollie_api_request', return_value=post_resp) as mock_api:
            self.env['sale.order']._mollie_recover_renewals()

        mock_api.assert_called_once()
        self.assertEqual(inv5_p3.state, 'posted')
        if 'payment_exception' in self.order._fields and 'next_invoice_date' in self.order._fields:
            order5_p4.invalidate_recordset(['payment_exception'])
            self.assertFalse(order5_p4.payment_exception)

    # -------------------------------------------------------------------------
    # 23. ALSO: Open Finance activities are automatically closed after recovery finishes invoice
    # -------------------------------------------------------------------------
    def test_open_finance_activities_closed_after_recovery(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(hours=1)
        inv = self._create_draft_invoice(
            self.order, create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_closeact_001',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='closeact-1',
        )
        # Seed open activities matching all 3 prefixes
        self.order._mollie_schedule_finance_activity(
            self.order, f'Mollie Renewal Hold (unknown): {self.order.name}', '<p>Hold</p>',
        )
        self.order._mollie_schedule_finance_activity(
            inv, f'Mollie Recovery Posting Failed: Invoice #{inv.id}', '<p>Post failed</p>',
        )
        self.order._mollie_schedule_finance_activity(
            inv, 'Mollie Renewal Unresolved >24h: closeact-1', '<p>Unresolved</p>',
        )

        get_resp = self._mock_http_response(200, {
            'id': 'tr_step3_closeact_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv.id},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=get_resp):
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(inv.state, 'posted')
        remaining_order_acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=like', 'Mollie %'),
        ])
        remaining_inv_acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv.id),
            ('summary', '=like', 'Mollie %'),
        ])
        self.assertEqual(len(remaining_order_acts), 0)
        self.assertEqual(len(remaining_inv_acts), 0)

    # -------------------------------------------------------------------------
    # 24. Part 1.1: Recovery calls _process_invoices_to_send once; 2nd run skips; error does not stop run
    # -------------------------------------------------------------------------
    def test_recovered_invoice_emailed_once_and_error_does_not_stop_run(self):
        old_dt = fields.Datetime.now() - datetime.timedelta(hours=1)
        inv_ok = self._create_draft_invoice(
            self.order, create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_send_ok',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='sendok-1',
        )
        order_err = self._create_subscription_order()
        inv_err = self._create_draft_invoice(
            order_err, create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_send_err',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='senderr-1',
        )
        # Crashed already-posted invoice with is_move_sent = False (Pass 6)
        order_p6 = self._create_subscription_order()
        inv_p6 = self._create_draft_invoice(
            order_p6, create_dt=old_dt,
            mollie_charge_state='accepted',
            mollie_payment_id='tr_step3_send_p6',
            mollie_charge_started_at=old_dt,
            mollie_charge_attempt=1,
            mollie_charge_ref='sendp6-1',
        )
        inv_p6.with_context(mollie_internal_draft_op=True).action_post()
        tx_p6 = order_p6._mollie_find_or_create_transaction(
            'tr_step3_send_p6', 40.0, invoice=inv_p6, mollie_method_code='directdebit',
        )
        tx_p6._set_pending()
        if 'is_move_sent' in inv_p6._fields:
            inv_p6.sudo().write({'is_move_sent': False})

        sent_ids = []

        def _fake_send(order_self, invoices):
            for m in invoices:
                sent_ids.append(m.id)
                if m.id == inv_err.id:
                    raise RuntimeError('SMTP down')
                if 'is_move_sent' in m._fields:
                    m.sudo().write({'is_move_sent': True})

        def _fake_get(order_self, method, url, **kwargs):
            pid = 'tr_step3_send_ok' if 'tr_step3_send_ok' in url else 'tr_step3_send_err'
            target_inv = inv_ok if pid == 'tr_step3_send_ok' else inv_err
            return self._mock_http_response(200, {
                'id': pid, 'status': 'pending', 'method': 'directdebit',
                'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
                'metadata': {'invoice_id': target_inv.id},
            })

        with patch.object(type(self.order), '_mollie_api_request', _fake_get), \
             patch.object(type(self.order), '_process_invoices_to_send', _fake_send, create=True):
            self.env['sale.order']._mollie_recover_renewals()
            # Second run immediately after: none of the 3 invoices should be retried within 1 hour
            self.env['sale.order']._mollie_recover_renewals()

        self.assertEqual(inv_ok.state, 'posted')
        self.assertEqual(inv_err.state, 'posted')
        self.assertEqual(sent_ids.count(inv_ok.id), 1)
        self.assertEqual(sent_ids.count(inv_err.id), 1)
        self.assertEqual(sent_ids.count(inv_p6.id), 1)

    # -------------------------------------------------------------------------
    # 25. Part 1.3: Same hold again with new retry_date saves new date without new note
    # -------------------------------------------------------------------------
    def test_same_hold_with_new_retry_date_updates_date_without_new_note(self):
        today = fields.Date.today()
        d1 = today + datetime.timedelta(days=3)
        d2 = today + datetime.timedelta(days=7)
        inv = self._create_draft_invoice(self.order)

        self.order._mollie_put_on_hold(inv, 'refused', 'Card declined', retry_date=d1)
        self.assertEqual(self.order.mollie_retry_date, d1)
        first_since = self.order.mollie_hold_since

        # Same reason + same note, new retry date -> date updated, NO new chatter note
        self.order._mollie_put_on_hold(inv, 'refused', 'Card declined', retry_date=d2)
        self.assertEqual(self.order.mollie_retry_date, d2)
        self.assertEqual(self.order.mollie_hold_since, first_since)

        # Same reason + same note, retry_date=False (e.g. 2nd refusal) -> cleared to False, NO new note
        self.order._mollie_put_on_hold(inv, 'refused', 'Card declined', retry_date=False)
        self.assertFalse(self.order.mollie_retry_date)
        self.assertEqual(self.order.mollie_hold_since, first_since)

        notes = self.order.message_ids.filtered(
            lambda m: 'Mollie renewal placed on hold (refused)' in str(m.body or '')
        )
        self.assertEqual(len(notes), 1)



