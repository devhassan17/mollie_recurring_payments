# -*- coding: utf-8 -*-
import datetime
from unittest.mock import MagicMock, patch

import psycopg2
import requests

from odoo import fields
from odoo.tests.common import TransactionCase, tagged
from odoo.tools import config


@tagged('post_install', '-at_install', 'mollie_step2')
class TestMollieStep2(TransactionCase):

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
                'name': 'Step2 Test Pricelist',
                'currency_id': self.currency.id,
                'company_id': self.company.id,
            })

        # Partner with usable mandate
        self.partner = self.env['res.partner'].create({
            'name': 'Step2 Test Subscriber',
            'email': 'step2_subscriber@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step2_001',
            'mollie_mandate_id': 'mdt_step2_001',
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
                'name': 'Step2 Sales Income',
                'code': 'INCS299',
                'account_type': 'income',
                **acc_vals,
            })

        self.mollie_account = Account.search(
            [('code', '=', '103001')] + acc_domain,
            limit=1,
        )
        if not self.mollie_account:
            self.mollie_account = Account.create({
                'name': 'Step2 Mollie Clearing',
                'code': '103001',
                'account_type': 'asset_current',
                'reconcile': True,
                **acc_vals,
            })

        # Dedicated Mollie journal
        journal_code = 'TS2M'
        idx = 1
        while self.env['account.journal'].search_count([
            ('code', '=', journal_code), ('company_id', '=', self.company.id),
        ]):
            idx += 1
            journal_code = f'T2{idx}'
        self.mollie_journal = self.env['account.journal'].create({
            'name': 'Step2 Mollie Journal',
            'type': 'bank',
            'code': journal_code,
            'sequence': 61,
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
            self.mollie_provider.mollie_api_key = 'test_step2_mock_key'

        # Inbound Mollie payment method line on the journal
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
            self.mollie_method_line = self.env['account.payment.method.line'].create({
                'name': 'Mollie',
                'sequence': 10,
                'payment_method_id': mollie_pm.id,
                'journal_id': self.mollie_journal.id,
                'payment_provider_id': self.mollie_provider.id,
                'payment_account_id': self.mollie_account.id,
            })
        else:
            self.mollie_method_line = mollie_line
            self.mollie_method_line.write({'payment_account_id': self.mollie_account.id})

        if not self.mollie_provider.payment_method_ids:
            pm = self.env['payment.method'].sudo().search([], limit=1)
            if pm:
                self.mollie_provider.payment_method_ids = [(4, pm.id)]

        # Finance assignee user
        self.finance_user = self.env['res.users'].sudo().search([
            ('active', '=', True),
            ('share', '=', False),
            ('id', '!=', 1),
        ], order='id asc', limit=1) or self.env.user

        # Config parameters: switch ON by default for Step 2 tests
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

        # Subscription plan & recurring product
        self.plan = False
        if 'sale.subscription.plan' in self.env:
            Plan = self.env['sale.subscription.plan']
            plan_domain = [('company_id', 'in', (False, self.company.id))] if 'company_id' in Plan._fields else []
            self.plan = Plan.search(plan_domain, limit=1)
            if not self.plan:
                plan_vals = {
                    'name': 'Step2 Monthly Plan',
                    'billing_period_value': 1,
                    'billing_period_unit': 'month',
                }
                if 'company_id' in Plan._fields:
                    plan_vals['company_id'] = self.company.id
                self.plan = Plan.create(plan_vals)

        product_vals = {
            'name': 'Step2 Recurring Coffee',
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

        self.order = self._create_subscription_order(partner=self.partner, price=40.0)

    def _create_subscription_order(self, partner=None, price=40.0, exempt=False, extra_lines=None):
        partner = partner or self.partner
        lines = [(0, 0, {
            'product_id': self.product.id,
            'product_uom_qty': 1.0,
            'price_unit': price,
        })]
        if extra_lines:
            lines.extend(extra_lines)
        vals = {
            'partner_id': partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
            'mollie_exempt': exempt,
            'order_line': lines,
        }
        if self.plan and 'plan_id' in self.env['sale.order']._fields:
            vals['plan_id'] = self.plan.id
        order = self.env['sale.order'].sudo().create(vals)
        with patch.object(type(partner), 'action_fetch_mollie_mandate'):
            order.action_confirm()
        today = fields.Date.today()
        write_vals = {}
        if 'subscription_state' in order._fields:
            write_vals['subscription_state'] = '3_progress'
        if 'next_invoice_date' in order._fields:
            write_vals['next_invoice_date'] = today
        if write_vals:
            order.sudo().write(write_vals)
        return order

    def _create_draft_invoice(self, orders, lines=None, move_type='out_invoice', renewal_draft=True):
        if lines is None:
            lines = []
            for o in orders:
                lines.append((0, 0, {
                    'product_id': self.product.id,
                    'name': f'Renewal {o.name}',
                    'quantity': 1.0,
                    'price_unit': o.amount_total,
                    'account_id': self.income_account.id,
                    'sale_line_ids': [(4, o.order_line[:1].id)],
                }))
        inv = self.env['account.move'].create({
            'move_type': move_type,
            'partner_id': orders[:1].partner_id.id,
            'company_id': orders[:1].company_id.id,
            'invoice_line_ids': lines,
        })
        if renewal_draft:
            inv.sudo().write({'mollie_renewal_draft': True})
        return inv

    def _mock_http_response(self, status_code=201, payload=None, raw_content=None, text=''):
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = text
        if raw_content is not None:
            resp.content = raw_content
            if payload is not None:
                resp.json.return_value = payload
            else:
                resp.json.side_effect = ValueError('Invalid JSON')
        else:
            resp.content = b'{}' if payload is not None else b''
            resp.json.return_value = payload if payload is not None else {}
        return resp

    # -------------------------------------------------------------------------
    # 1. Cron switch ON skips old charging loop
    # -------------------------------------------------------------------------
    def test_cron_switch_on_skips_old_loop_and_calls_super_only(self):
        from odoo.addons.mollie_recurring_payments.models.sale_order import SaleOrder as MollieSaleOrder
        mro = type(self.order).__mro__
        mollie_idx = mro.index(MollieSaleOrder)
        parent_cls = next(
            (cls for cls in mro[mollie_idx + 1:] if '_cron_recurring_create_invoice' in cls.__dict__),
            mro[mollie_idx + 1],
        )
        super_called = {'count': 0}

        def _fake_super_cron(model_self):
            super_called['count'] += 1
            return True

        with patch.object(type(self.order), '_mollie_api_request') as mock_api, \
             patch.object(parent_cls, '_cron_recurring_create_invoice', _fake_super_cron, create=True):
            res = self.env['sale.order']._cron_recurring_create_invoice()

        self.assertTrue(res)
        self.assertEqual(super_called['count'], 1)
        mock_api.assert_not_called()

    # -------------------------------------------------------------------------
    # 2. Normal renewal, SEPA pending (real _create_recurring_invoice on self.order only)
    # -------------------------------------------------------------------------
    def test_normal_renewal_sepa_pending(self):
        today = fields.Date.today()
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_sepa_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api:
            self.order._create_recurring_invoice()

        mock_api.assert_called_once()
        kwargs = mock_api.call_args.kwargs
        self.assertEqual(kwargs['method'], 'POST')
        self.assertEqual(kwargs['json']['amount']['value'], '40.00')
        self.assertEqual(kwargs['json']['sequenceType'], 'recurring')
        self.assertEqual(kwargs['json']['customerId'], 'cst_step2_001')
        self.assertEqual(kwargs['json']['mandateId'], 'mdt_step2_001')

        self.order.invalidate_recordset()
        inv = self.order.invoice_ids.sorted('id', reverse=True)[:1]
        self.assertTrue(inv)
        self.assertEqual(inv.state, 'posted')
        self.assertTrue(inv.mollie_renewal_draft)
        self.assertEqual(inv.mollie_payment_id, 'tr_step2_sepa_001')
        self.assertEqual(inv.mollie_charge_state, 'accepted')
        self.assertEqual(inv.mollie_charge_attempt, 1)
        self.assertEqual(inv.mollie_charge_ref, f'{inv.id}-1')
        self.assertEqual(kwargs['idempotency_key'], f'mollie-renewal-{inv.id}-1')
        self.assertEqual(kwargs['json']['metadata']['charge_ref'], f'{inv.id}-1')
        self.assertEqual(kwargs['json']['metadata']['invoice_id'], inv.id)
        self.assertEqual(kwargs['json']['metadata']['order_id'], self.order.id)
        self.assertEqual(kwargs['json']['metadata']['order_ids'], [self.order.id])
        self.assertEqual(kwargs['json']['metadata']['company_id'], self.company.id)

        self.assertEqual(self.order.last_payment_id, 'tr_step2_sepa_001')
        self.assertEqual(self.order.mollie_last_payment_status, 'pending')
        self.assertFalse(self.order.mollie_last_payment_paid)
        self.assertEqual(self.order.mollie_last_charged_date, today)
        self.assertFalse(self.order.mollie_hold_reason)
        if 'payment_exception' in self.order._fields:
            self.assertFalse(self.order.payment_exception)
        if 'next_invoice_date' in self.order._fields:
            self.assertGreater(self.order.next_invoice_date, today)

        tx = self.env['payment.transaction'].sudo().search([
            ('provider_reference', '=', 'tr_step2_sepa_001'),
            ('provider_id.code', '=', 'mollie'),
        ], limit=1)
        self.assertTrue(tx)
        self.assertEqual(tx.state, 'pending')
        self.assertIn(inv, tx.invoice_ids)

    # -------------------------------------------------------------------------
    # 3. Normal renewal, card paid immediately
    # -------------------------------------------------------------------------
    def test_normal_renewal_card_paid_immediately(self):
        today = fields.Date.today()
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_card_001',
            'status': 'paid',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api:
            self.order._create_recurring_invoice()

        mock_api.assert_called_once()
        self.order.invalidate_recordset()
        inv = self.order.invoice_ids.sorted('id', reverse=True)[:1]
        self.assertEqual(inv.state, 'posted')
        self.assertIn(inv.payment_state, ('in_payment', 'paid'))
        self.assertTrue(self.order.mollie_last_payment_paid)
        self.assertEqual(self.order.mollie_last_payment_status, 'paid')
        self.assertEqual(self.order.mollie_last_charged_date, today)

        payments = self.env['account.payment'].sudo().search([
            ('mollie_payment_id', '=', 'tr_step2_card_001'),
        ])
        self.assertEqual(len(payments), 1)

    # -------------------------------------------------------------------------
    # 4. Lower invoice amount (e.g. one-time product excluded on renewal)
    # -------------------------------------------------------------------------
    def test_lower_invoice_amount_charged_for_exact_invoice_total(self):
        inv = self._create_draft_invoice(self.order, lines=[(0, 0, {
            'product_id': self.product.id,
            'name': 'Recurring only',
            'quantity': 1.0,
            'price_unit': 25.0,
            'account_id': self.income_account.id,
            'sale_line_ids': [(4, self.order.order_line[:1].id)],
        })])
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_lower_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '25.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api:
            self.order._process_auto_invoice(inv)

        mock_api.assert_called_once()
        self.assertEqual(mock_api.call_args.kwargs['json']['amount']['value'], '25.00')
        self.assertEqual(inv.state, 'posted')
        self.assertEqual(self.order.mollie_last_payment_amount, 25.0)

    # -------------------------------------------------------------------------
    # 5. Higher invoice amount -> HOLD amount
    # -------------------------------------------------------------------------
    def test_higher_invoice_amount_holds_amount(self):
        today = fields.Date.today()
        inv = self._create_draft_invoice(self.order, lines=[(0, 0, {
            'product_id': self.product.id,
            'name': 'Missing discount line',
            'quantity': 1.0,
            'price_unit': 45.0,
            'account_id': self.income_account.id,
            'sale_line_ids': [(4, self.order.order_line[:1].id)],
        })])
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv)

        mock_api.assert_not_called()
        self.assertEqual(inv.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'amount')
        self.assertFalse(self.order.mollie_retry_date)
        if 'payment_exception' in self.order._fields:
            self.assertTrue(self.order.payment_exception)
        if 'next_invoice_date' in self.order._fields:
            self.assertEqual(self.order.next_invoice_date, today)
        acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=', f'Mollie Renewal Hold (amount): {self.order.name}'),
        ])
        self.assertEqual(len(acts), 1)

    # -------------------------------------------------------------------------
    # 6. Credit note, zero total, and negative line qty -> HOLD credit
    # -------------------------------------------------------------------------
    def test_credit_note_zero_total_and_negative_qty_hold_credit(self):
        # 6a. out_refund credit note
        inv_refund = self._create_draft_invoice(self.order, move_type='out_refund')
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv_refund)
        mock_api.assert_not_called()
        self.assertEqual(inv_refund.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'credit')

        # 6b. Zero total
        self.order._mollie_clear_hold_fields()
        inv_zero = self._create_draft_invoice(self.order, lines=[(0, 0, {
            'product_id': self.product.id,
            'name': 'Zero line',
            'quantity': 1.0,
            'price_unit': 0.0,
            'account_id': self.income_account.id,
            'sale_line_ids': [(4, self.order.order_line[:1].id)],
        })])
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv_zero)
        mock_api.assert_not_called()
        self.assertEqual(inv_zero.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'credit')

        # 6c. Negative quantity on one line (even though net total > 0)
        self.order._mollie_clear_hold_fields()
        inv_neg = self._create_draft_invoice(self.order, lines=[
            (0, 0, {
                'product_id': self.product.id,
                'name': 'Coffee',
                'quantity': 1.0,
                'price_unit': 40.0,
                'account_id': self.income_account.id,
                'sale_line_ids': [(4, self.order.order_line[:1].id)],
            }),
            (0, 0, {
                'product_id': self.product.id,
                'name': 'Negative discount qty',
                'quantity': -1.0,
                'price_unit': 5.0,
                'account_id': self.income_account.id,
            }),
        ])
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv_neg)
        mock_api.assert_not_called()
        self.assertEqual(inv_neg.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'credit')

    # -------------------------------------------------------------------------
    # 7. Blocked subscription and mixed exempt/non-exempt orders -> HOLD blocked
    # -------------------------------------------------------------------------
    def test_blocked_subscription_and_mixed_exempt_hold_blocked(self):
        # 7a. Paused/blocked subscription
        if 'subscription_state' in self.order._fields:
            self.order.sudo().write({'subscription_state': '4_paused'})
            inv = self._create_draft_invoice(self.order)
            with patch.object(type(self.order), '_mollie_api_request') as mock_api:
                self.order._process_auto_invoice(inv)
            mock_api.assert_not_called()
            self.assertEqual(inv.state, 'draft')
            self.assertEqual(self.order.mollie_hold_reason, 'blocked')
            self.order.sudo().write({'subscription_state': '3_progress'})
            self.order._mollie_clear_hold_fields()

        # 7b. Consolidated invoice mixing exempt and non-exempt orders
        order_exempt = self._create_subscription_order(partner=self.partner, price=20.0, exempt=True)
        orders = self.order | order_exempt
        inv_mixed = self._create_draft_invoice(orders)
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            orders._process_auto_invoice(inv_mixed)
        mock_api.assert_not_called()
        self.assertEqual(inv_mixed.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')
        self.assertEqual(order_exempt.mollie_hold_reason, 'blocked')

    # -------------------------------------------------------------------------
    # 8. Exempt order and order of another company post without Mollie charge
    # -------------------------------------------------------------------------
    def test_exempt_order_and_other_company_post_without_charge(self):
        # 8a. Exempt order
        order_exempt = self._create_subscription_order(partner=self.partner, price=30.0, exempt=True)
        inv_exempt = self._create_draft_invoice(order_exempt, renewal_draft=False)
        with patch.object(type(order_exempt), '_mollie_api_request') as mock_api:
            order_exempt._process_auto_invoice(inv_exempt)
        mock_api.assert_not_called()
        self.assertEqual(inv_exempt.state, 'posted')
        self.assertFalse(order_exempt.mollie_hold_reason)

        # 8b. Order outside the configured Mollie company
        other_company = self.env['res.company'].create({'name': 'Step2 Other Mollie Company'})
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.mollie_recurring_company_id', str(other_company.id)
        )
        inv_other = self._create_draft_invoice(self.order, renewal_draft=False)
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv_other)
        mock_api.assert_not_called()
        self.assertEqual(inv_other.state, 'posted')
        self.assertFalse(self.order.mollie_hold_reason)

    # -------------------------------------------------------------------------
    # 9. Missing API key & HTTP 401 -> HOLD settings, ONE activity per day
    # -------------------------------------------------------------------------
    def test_missing_api_key_and_http_401_hold_settings_one_activity_per_day(self):
        today = fields.Date.today()
        daily_summary = f'Mollie Renewal Settings Error ({self.company.name}, {today.isoformat()})'
        order2 = self._create_subscription_order(partner=self.partner, price=40.0)

        # 9a. Missing API key on order 1 (patch _mollie_get_safe_api_key; Odoo forbids active provider without key)
        inv1 = self._create_draft_invoice(self.order)
        with patch.object(
            type(self.order), '_mollie_get_safe_api_key',
            return_value=(None, 'Mollie API key is empty on provider.'),
        ), patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv1)
        mock_api.assert_not_called()
        self.assertEqual(inv1.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'settings')

        # 9b. HTTP 401 on order 2 -> HOLD settings, still ONLY 1 activity today
        inv2 = self._create_draft_invoice(order2)
        resp_401 = self._mock_http_response(401, {'status': 401, 'detail': 'Unauthorized'})
        with patch.object(type(order2), '_mollie_api_request', return_value=resp_401):
            order2._process_auto_invoice(inv2)
        self.assertEqual(inv2.state, 'draft')
        self.assertEqual(order2.mollie_hold_reason, 'settings')
        self.assertEqual(inv2.mollie_charge_state, 'refused')

        acts = self.env['mail.activity'].sudo().search([('summary', '=', daily_summary)])
        self.assertEqual(len(acts), 1)

    # -------------------------------------------------------------------------
    # 10. No journal / no Mollie method line on provider -> HOLD settings, no POST
    # -------------------------------------------------------------------------
    def test_no_journal_or_method_line_holds_settings_no_post(self):
        # 10a. No journal on provider (clear via SQL on a fresh provider and invalidate cache)
        no_journal_provider = self.env['payment.provider'].create({
            'name': 'Step2 No Journal Provider',
            'code': 'mollie',
            'state': 'test',
            'company_id': self.company.id,
            'journal_id': self.mollie_journal.id,
            'mollie_api_key': 'test_step2_mock_key',
        })
        self.env.cr.execute(
            "UPDATE payment_provider SET journal_id = NULL WHERE id = %s",
            (no_journal_provider.id,),
        )
        self.env.invalidate_all()
        self.assertFalse(no_journal_provider.journal_id)

        inv1 = self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_get_mollie_provider', return_value=no_journal_provider), \
             patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv1)
        mock_api.assert_not_called()
        self.assertEqual(inv1.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'settings')

        # 10b. Journal present, but no inbound payment method line linked to Mollie provider
        # Delete the line via SQL (Odoo forbids deleting an active provider's method line via ORM)
        empty_journal = self.env['account.journal'].create({
            'name': 'Step2 Empty Bank',
            'type': 'bank',
            'code': 'TS2E',
            'company_id': self.company.id,
            'default_account_id': self.mollie_account.id,
        })
        no_method_provider = self.env['payment.provider'].create({
            'name': 'Step2 No Method Line Provider',
            'code': 'mollie',
            'state': 'test',
            'company_id': self.company.id,
            'journal_id': empty_journal.id,
            'mollie_api_key': 'test_step2_mock_key',
        })
        self.env.cr.execute(
            "DELETE FROM account_payment_method_line WHERE journal_id = %s AND payment_provider_id = %s",
            (empty_journal.id, no_method_provider.id),
        )
        self.env.invalidate_all()

        self.order._mollie_clear_hold_fields()
        inv2 = self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_get_mollie_provider', return_value=no_method_provider), \
             patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv2)
        mock_api.assert_not_called()
        self.assertEqual(inv2.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'settings')

    # -------------------------------------------------------------------------
    # 11. Same-day accepted charge: unlinked -> HOLD unknown; linked -> HOLD blocked
    # -------------------------------------------------------------------------
    def test_already_charged_today_unlinked_unknown_and_second_renewal_blocked(self):
        today = fields.Date.today()

        # 11a. Charged today by old flow, NOT linked to any invoice -> HOLD unknown
        self.order.sudo().write({
            'last_payment_id': 'tr_step2_unlinked_today',
            'mollie_last_payment_status': 'pending',
            'mollie_last_charged_date': today,
        })
        inv1 = self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv1)
        mock_api.assert_not_called()
        self.assertEqual(inv1.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'unknown')

        # 11b. Charged today and linked to another invoice -> HOLD blocked ("second renewal on the same day")
        self.order._mollie_clear_hold_fields()
        first_inv = self._create_draft_invoice(self.order)
        first_inv.sudo().write({'mollie_payment_id': 'tr_step2_linked_today'})
        self.order.sudo().write({
            'last_payment_id': 'tr_step2_linked_today',
            'mollie_last_payment_status': 'paid',
            'mollie_last_charged_date': today,
        })
        second_inv = self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(second_inv)
        mock_api.assert_not_called()
        self.assertEqual(second_inv.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')
        self.assertIn('second renewal on the same day', (self.order.mollie_hold_note or '').lower())

    # -------------------------------------------------------------------------
    # 12. No mandate: syncs once -> holds no_mandate or charges if sync succeeds
    # -------------------------------------------------------------------------
    def test_no_mandate_syncs_once_and_holds_or_succeeds(self):
        self.partner.sudo().write({
            'mollie_mandate_id': False,
            'mollie_mandate_status': False,
        })
        inv1 = self._create_draft_invoice(self.order)

        # 12a. Sync returns no usable mandate -> HOLD no_mandate, no POST
        empty_mandates = self._mock_http_response(200, {'_embedded': {'mandates': []}})
        with patch.object(type(self.partner), '_mollie_partner_api_get', return_value=empty_mandates) as mock_sync, \
             patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv1)
        mock_sync.assert_called_once()
        mock_api.assert_not_called()
        self.assertEqual(inv1.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'no_mandate')

        # 12b. Sync finds a usable mandate -> charge proceeds and invoice posts
        self.order._mollie_clear_hold_fields()
        inv2 = self._create_draft_invoice(self.order)
        valid_mandates = self._mock_http_response(200, {
            '_embedded': {'mandates': [{
                'id': 'mdt_step2_resynced',
                'status': 'valid',
                'method': 'directdebit',
                'createdAt': '2026-12-01T10:00:00+00:00',
            }]},
        })
        post_resp = self._mock_http_response(201, {
            'id': 'tr_step2_after_sync',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.partner), '_mollie_partner_api_get', return_value=valid_mandates), \
             patch.object(type(self.order), '_mollie_api_request', return_value=post_resp) as mock_api:
            self.order._process_auto_invoice(inv2)
        mock_api.assert_called_once()
        self.assertEqual(mock_api.call_args.kwargs['json']['mandateId'], 'mdt_step2_resynced')
        self.assertEqual(inv2.state, 'posted')

    # -------------------------------------------------------------------------
    # 13. HTTP 422 and HTTP 201 with status='failed' -> HOLD refused
    # -------------------------------------------------------------------------
    def test_http_422_and_201_failed_hold_refused(self):
        today = fields.Date.today()
        expected_retry = today + datetime.timedelta(days=3)

        # 13a. HTTP 422
        inv1 = self._create_draft_invoice(self.order)
        resp_422 = self._mock_http_response(422, {'status': 422, 'detail': 'The mandate is invalid'})
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp_422):
            self.order._process_auto_invoice(inv1)
        self.assertEqual(inv1.state, 'draft')
        self.assertEqual(inv1.mollie_charge_state, 'refused')
        self.assertEqual(self.order.mollie_hold_reason, 'refused')
        self.assertEqual(self.order.mollie_refused_count, 1)
        self.assertEqual(self.order.mollie_retry_date, expected_retry)
        self.assertIn('mandate is invalid', (self.order.mollie_hold_note or '').lower())
        if 'next_invoice_date' in self.order._fields:
            self.assertEqual(self.order.next_invoice_date, today)

        # 13b. HTTP 201 with status='failed'
        order2 = self._create_subscription_order(partner=self.partner, price=40.0)
        inv2 = self._create_draft_invoice(order2)
        resp_failed = self._mock_http_response(201, {
            'id': 'tr_step2_failed_001',
            'status': 'failed',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(order2), '_mollie_api_request', return_value=resp_failed):
            order2._process_auto_invoice(inv2)
        self.assertEqual(inv2.state, 'draft')
        self.assertEqual(inv2.mollie_charge_state, 'refused')
        self.assertEqual(inv2.mollie_payment_id, 'tr_step2_failed_001')
        self.assertEqual(order2.mollie_hold_reason, 'refused')
        self.assertEqual(order2.mollie_refused_count, 1)
        self.assertEqual(order2.mollie_retry_date, expected_retry)

    # -------------------------------------------------------------------------
    # 14. Timeout, HTTP 500, HTTP 201 empty body, HTTP 201 without id -> unknown
    # -------------------------------------------------------------------------
    def test_timeout_500_empty_201_and_missing_id_201_mark_unknown(self):
        # 14a. requests.Timeout
        inv1 = self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_mollie_api_request', side_effect=requests.Timeout('timed out')):
            self.order._process_auto_invoice(inv1)
        self.assertEqual(inv1.state, 'draft')
        self.assertEqual(inv1.mollie_charge_state, 'unknown')
        self.assertEqual(self.order.mollie_hold_reason, 'unknown')
        self.assertFalse(self.order.mollie_retry_date)

        # 14b. HTTP 500
        order2 = self._create_subscription_order(partner=self.partner, price=40.0)
        inv2 = self._create_draft_invoice(order2)
        resp_500 = self._mock_http_response(500, {'status': 500, 'detail': 'Server error'})
        with patch.object(type(order2), '_mollie_api_request', return_value=resp_500):
            order2._process_auto_invoice(inv2)
        self.assertEqual(inv2.state, 'draft')
        self.assertEqual(inv2.mollie_charge_state, 'unknown')
        self.assertEqual(order2.mollie_hold_reason, 'unknown')

        # 14c. HTTP 201 with empty body -> unknown (never refused!)
        order3 = self._create_subscription_order(partner=self.partner, price=40.0)
        inv3 = self._create_draft_invoice(order3)
        resp_empty = self._mock_http_response(201, payload=None, raw_content=b'')
        with patch.object(type(order3), '_mollie_api_request', return_value=resp_empty):
            order3._process_auto_invoice(inv3)
        self.assertEqual(inv3.state, 'draft')
        self.assertEqual(inv3.mollie_charge_state, 'unknown')
        self.assertEqual(order3.mollie_hold_reason, 'unknown')

        # 14d. HTTP 201 without payment id -> unknown (never refused!)
        order4 = self._create_subscription_order(partner=self.partner, price=40.0)
        inv4 = self._create_draft_invoice(order4)
        resp_no_id = self._mock_http_response(201, payload={'status': 'pending'})
        with patch.object(type(order4), '_mollie_api_request', return_value=resp_no_id):
            order4._process_auto_invoice(inv4)
        self.assertEqual(inv4.state, 'draft')
        self.assertEqual(inv4.mollie_charge_state, 'unknown')
        self.assertEqual(order4.mollie_hold_reason, 'unknown')

    # -------------------------------------------------------------------------
    # 15. action_post fails after accepted charge -> no second charge possible
    # -------------------------------------------------------------------------
    def test_action_post_failure_after_accepted_charge_blocks_second_charge(self):
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_postfail_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        raised = False
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api, \
             patch.object(type(inv), 'action_post', side_effect=RuntimeError('Simulated posting error')):
            try:
                self.order._process_auto_invoice(inv)
            except RuntimeError:
                raised = True
        if not raised:
            self.fail('Expected action_post to raise RuntimeError')

        self.assertEqual(mock_api.call_count, 1)
        self.assertEqual(inv.state, 'draft')
        self.assertEqual(inv.mollie_charge_state, 'accepted')
        self.assertEqual(inv.mollie_payment_id, 'tr_step2_postfail_001')
        self.assertEqual(self.order.last_payment_id, 'tr_step2_postfail_001')

        # Re-entering _process_auto_invoice MUST NOT make a second POST
        with patch.object(type(self.order), '_mollie_api_request') as mock_api_2:
            self.order._process_auto_invoice(inv)
        mock_api_2.assert_not_called()

    # -------------------------------------------------------------------------
    # 16. Pre-existing started / accepted / unknown charge state blocks recharging
    # -------------------------------------------------------------------------
    def test_existing_started_accepted_unknown_state_blocks_recharging(self):
        for state in ('started', 'accepted', 'unknown'):
            inv = self._create_draft_invoice(self.order)
            inv.sudo().write({'mollie_charge_state': state})
            with patch.object(type(self.order), '_mollie_api_request') as mock_api:
                self.order._process_auto_invoice(inv)
            mock_api.assert_not_called()
            self.assertEqual(inv.state, 'draft')

    # -------------------------------------------------------------------------
    # 17. Consolidated invoice with two orders + different Mollie customers blocked
    # -------------------------------------------------------------------------
    def test_consolidated_invoice_two_orders_and_different_customers_blocked(self):
        today = fields.Date.today()
        # 17a. Two orders sharing same customer -> 1 charge, 1 tx, both orders updated
        order2 = self._create_subscription_order(partner=self.partner, price=25.0)
        orders = self.order | order2
        inv = self._create_draft_invoice(orders)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_consol_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '65.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api:
            orders._process_auto_invoice(inv)

        mock_api.assert_called_once()
        self.assertEqual(mock_api.call_args.kwargs['json']['amount']['value'], '65.00')
        self.assertEqual(set(mock_api.call_args.kwargs['json']['metadata']['order_ids']), set(orders.ids))
        self.assertEqual(inv.state, 'posted')
        for o in orders:
            self.assertEqual(o.last_payment_id, 'tr_step2_consol_001')
            self.assertEqual(o.mollie_last_payment_status, 'pending')
            self.assertEqual(o.mollie_last_charged_date, today)
            self.assertFalse(o.mollie_hold_reason)

        txs = self.env['payment.transaction'].sudo().search([
            ('provider_reference', '=', 'tr_step2_consol_001'),
            ('provider_id.code', '=', 'mollie'),
        ])
        self.assertEqual(len(txs), 1)
        self.assertIn(inv, txs.invoice_ids)

        # 17b. Two orders with DIFFERENT mollie_customer_id -> HOLD blocked, no POST
        other_partner = self.env['res.partner'].create({
            'name': 'Step2 Different Customer',
            'email': 'step2_diff@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step2_different_999',
            'mollie_mandate_id': 'mdt_step2_different_999',
            'mollie_mandate_status': 'valid',
        })
        order_a = self._create_subscription_order(partner=self.partner, price=30.0)
        order_b = self._create_subscription_order(partner=other_partner, price=30.0)
        mixed_cust_orders = order_a | order_b
        inv_diff = self._create_draft_invoice(mixed_cust_orders)
        with patch.object(type(order_a), '_mollie_api_request') as mock_api_diff:
            mixed_cust_orders._process_auto_invoice(inv_diff)
        mock_api_diff.assert_not_called()
        self.assertEqual(inv_diff.state, 'draft')
        self.assertEqual(order_a.mollie_hold_reason, 'blocked')
        self.assertEqual(order_b.mollie_hold_reason, 'blocked')

    # -------------------------------------------------------------------------
    # 18. Monta sees accepted charge and preserved context BEFORE action_post()
    # -------------------------------------------------------------------------
    def test_monta_sees_accepted_charge_and_context_before_action_post(self):
        today = fields.Date.today()
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_monta_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        observed = {}
        orig_action_post = type(inv).action_post

        def _spy_action_post(move_self, *args, **kwargs):
            if inv in move_self:
                observed['last_payment_id'] = self.order.last_payment_id
                observed['mollie_last_payment_status'] = self.order.mollie_last_payment_status
                observed['mollie_last_charged_date'] = self.order.mollie_last_charged_date
                observed['mollie_charge_state'] = inv.mollie_charge_state
                observed['monta_renewal_run'] = move_self.env.context.get('monta_renewal_run')
            return orig_action_post(move_self, *args, **kwargs)

        with patch.object(type(self.order), '_mollie_api_request', return_value=resp), \
             patch.object(type(inv), 'action_post', _spy_action_post):
            self.order.with_context(monta_renewal_run=True)._process_auto_invoice(
                inv.with_context(monta_renewal_run=True)
            )

        self.assertEqual(observed.get('last_payment_id'), 'tr_step2_monta_001')
        self.assertEqual(observed.get('mollie_last_payment_status'), 'pending')
        self.assertEqual(observed.get('mollie_last_charged_date'), today)
        self.assertEqual(observed.get('mollie_charge_state'), 'accepted')
        self.assertTrue(observed.get('monta_renewal_run'))
        self.assertEqual(inv.state, 'posted')

    # -------------------------------------------------------------------------
    # 19. Lock error: no POST, draft has mollie_renewal_draft = True; manual draft has False
    # -------------------------------------------------------------------------
    def test_lock_error_no_post_and_mollie_renewal_draft_flag(self):
        # 19a. Draft created automatically with recurring_automatic=True has mollie_renewal_draft = True
        auto_inv = self.order.with_context(recurring_automatic=True)._create_invoices(final=True)
        self.assertTrue(auto_inv)
        self.assertTrue(auto_inv.mollie_renewal_draft)

        # Lock error on _mollie_lock_orders_and_invoice -> raises LockNotAvailable, no POST, draft stays
        with patch.object(
            type(self.order), '_mollie_lock_orders_and_invoice',
            side_effect=psycopg2.errors.LockNotAvailable('could not obtain lock'),
        ), patch.object(type(self.order), '_mollie_api_request') as mock_api:
            with self.assertRaises(psycopg2.errors.LockNotAvailable):
                self.order._process_auto_invoice(auto_inv)

        mock_api.assert_not_called()
        self.assertEqual(auto_inv.state, 'draft')
        self.assertTrue(auto_inv.mollie_renewal_draft)
        self.assertFalse(auto_inv.mollie_charge_state)

        # 19b. Draft created manually by a person does NOT have mollie_renewal_draft = True
        manual_inv = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id,
                'name': 'Manual draft line',
                'quantity': 1.0,
                'price_unit': 40.0,
                'account_id': self.income_account.id,
            })],
        })
        self.assertFalse(manual_inv.mollie_renewal_draft)

    # -------------------------------------------------------------------------
    # 20. Pending/paid handler fails after posting -> invoice stays posted, no 2nd POST, 1 activity
    # -------------------------------------------------------------------------
    def test_post_charge_handler_failure_keeps_invoice_posted_and_creates_activity(self):
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_handlerfail_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api, \
             patch.object(
                 type(self.order), '_process_mollie_payment_pending',
                 side_effect=RuntimeError('Simulated pending handler failure'),
             ):
            self.order._process_auto_invoice(inv)

        mock_api.assert_called_once()
        self.assertEqual(inv.state, 'posted')
        self.assertEqual(inv.mollie_charge_state, 'accepted')
        self.assertEqual(inv.mollie_payment_id, 'tr_step2_handlerfail_001')

        acts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv.id),
            ('summary', '=', 'Mollie Post-Charge Finalization Failed: tr_step2_handlerfail_001'),
        ])
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts.user_id, self.finance_user)

    # -------------------------------------------------------------------------
    # 21. Creating payment.transaction fails -> payment_id + accepted saved, invoice still posted
    # -------------------------------------------------------------------------
    def test_tx_creation_failure_keeps_accepted_and_still_posts_invoice(self):
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_txfail_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api, \
             patch.object(
                 type(self.order), '_mollie_find_or_create_transaction',
                 side_effect=RuntimeError('Simulated tx creation failure'),
             ):
            self.order._process_auto_invoice(inv)

        mock_api.assert_called_once()
        self.assertEqual(inv.state, 'posted')
        self.assertEqual(inv.mollie_charge_state, 'accepted')
        self.assertEqual(inv.mollie_payment_id, 'tr_step2_txfail_001')
        self.assertEqual(self.order.last_payment_id, 'tr_step2_txfail_001')
        self.assertEqual(self.order.mollie_last_payment_status, 'pending')

    # -------------------------------------------------------------------------
    # 22. HOLD still saved when chatter note or Finance activity raises
    # -------------------------------------------------------------------------
    def test_hold_saved_even_when_note_or_activity_fails(self):
        inv = self._create_draft_invoice(self.order, move_type='out_refund')
        with patch.object(type(self.order), 'message_post', side_effect=RuntimeError('chatter fail')), \
             patch.object(type(self.order), '_mollie_schedule_finance_activity', side_effect=RuntimeError('activity fail')):
            self.order._process_auto_invoice(inv)

        self.assertEqual(inv.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'credit')
        if 'payment_exception' in self.order._fields:
            self.assertTrue(self.order.payment_exception)

    # -------------------------------------------------------------------------
    # 23. _mollie_commit_cursor never commits during tests
    # -------------------------------------------------------------------------
    def test_commit_cursor_never_commits_in_tests(self):
        self.assertTrue(bool(config['test_enable'] or config['test_file']))
        with patch.object(type(self.order), '_subscription_commit_cursor', create=True) as mock_sub_commit:
            self.order._mollie_commit_cursor()
        mock_sub_commit.assert_not_called()

    # -------------------------------------------------------------------------
    # 24. Bug 1a: ZERO SQL between Commit #1 and the POST
    # -------------------------------------------------------------------------
    def test_no_sql_between_commit_1_and_post(self):
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_nosql_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        orig_commit = type(self.order)._mollie_commit_cursor
        state = {'commit_count': 0, 'sql_after_commit1': None, 'sql_at_post': None}

        def _spy_commit(order_self, auto_commit=None):
            res = orig_commit(order_self, auto_commit=auto_commit)
            state['commit_count'] += 1
            if state['commit_count'] == 1:
                state['sql_after_commit1'] = self.env.cr.sql_log_count
            return res

        def _spy_post(order_self, **kwargs):
            state['sql_at_post'] = self.env.cr.sql_log_count
            return resp

        with patch.object(type(self.order), '_mollie_commit_cursor', _spy_commit), \
             patch.object(type(self.order), '_mollie_api_request', _spy_post):
            self.order._process_auto_invoice(inv)

        self.assertIsNotNone(state['sql_after_commit1'], 'Commit #1 must run before POST')
        self.assertEqual(
            state['sql_at_post'], state['sql_after_commit1'],
            'Zero SQL queries may run between Commit #1 and the Mollie POST',
        )
        self.assertEqual(inv.state, 'posted')

    # -------------------------------------------------------------------------
    # 25. Bug 1c: save helper retries SerializationFailure -> accepted saved, 1 POST
    # -------------------------------------------------------------------------
    def test_save_helper_retries_serialization_failure_and_saves_accepted(self):
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_retry_ok_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        orig_write = type(self.order).write
        attempts = {'count': 0}

        def _flaky_write(order_self, vals):
            if 'last_payment_id' in vals and vals.get('last_payment_id') == 'tr_step2_retry_ok_001':
                attempts['count'] += 1
                if attempts['count'] == 1:
                    raise psycopg2.errors.SerializationFailure('could not serialize access due to concurrent update')
            return orig_write(order_self, vals)

        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api, \
             patch.object(type(self.order), 'write', _flaky_write):
            self.order._process_auto_invoice(inv)

        mock_api.assert_called_once()
        self.assertEqual(attempts['count'], 2)
        self.assertEqual(inv.state, 'posted')
        self.assertEqual(inv.mollie_charge_state, 'accepted')
        self.assertEqual(inv.mollie_payment_id, 'tr_step2_retry_ok_001')
        self.assertEqual(self.order.last_payment_id, 'tr_step2_retry_ok_001')

    # -------------------------------------------------------------------------
    # 26. Bug 1e: save helper fails every time -> stays draft & 'started', no 2nd POST
    # -------------------------------------------------------------------------
    def test_save_helper_fails_every_time_leaves_started_and_no_second_post(self):
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_retry_fail_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        orig_write = type(self.order).write
        attempts = {'count': 0}

        def _always_fail_write(order_self, vals):
            if 'last_payment_id' in vals and vals.get('last_payment_id') == 'tr_step2_retry_fail_001':
                attempts['count'] += 1
                raise psycopg2.errors.SerializationFailure('could not serialize access due to concurrent update')
            return orig_write(order_self, vals)

        with patch.object(type(self.order), '_mollie_api_request', return_value=resp) as mock_api, \
             patch.object(type(self.order), 'write', _always_fail_write):
            self.order._process_auto_invoice(inv)

        mock_api.assert_called_once()
        self.assertEqual(attempts['count'], 5)
        self.assertEqual(inv.state, 'draft')
        self.assertEqual(inv.mollie_charge_state, 'started')

        # Next call MUST NOT send a second POST
        with patch.object(type(self.order), '_mollie_api_request') as mock_api_2:
            self.order._process_auto_invoice(inv)
        mock_api_2.assert_not_called()

    # -------------------------------------------------------------------------
    # 27. Bug 2: payment_exception is False at the exact moment of Commit #3
    # -------------------------------------------------------------------------
    def test_payment_exception_is_false_at_commit_3(self):
        if 'payment_exception' not in self.order._fields:
            return
        self.order.sudo().write({'payment_exception': True})
        inv = self._create_draft_invoice(self.order)
        resp = self._mock_http_response(201, {
            'id': 'tr_step2_payexc_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        })
        orig_commit = type(self.order)._mollie_commit_cursor
        observed = {'commit_calls': 0, 'pay_exc_at_commit3': None, 'inv_state_at_commit3': None}

        def _spy_commit(order_self, auto_commit=None):
            observed['commit_calls'] += 1
            # Commit #1 = started, Commit #2 (inside save helper when auto_commit=True; in tests save helper
            # uses savepoint so _mollie_commit_cursor calls are: #1 started, #2 Commit #3 after post, #3 Commit #4)
            if inv.state == 'posted' and observed['pay_exc_at_commit3'] is None:
                observed['pay_exc_at_commit3'] = self.order.payment_exception
                observed['inv_state_at_commit3'] = inv.state
            return orig_commit(order_self, auto_commit=auto_commit)

        with patch.object(type(self.order), '_mollie_api_request', return_value=resp), \
             patch.object(type(self.order), '_mollie_commit_cursor', _spy_commit):
            self.order._process_auto_invoice(inv)

        self.assertEqual(observed['inv_state_at_commit3'], 'posted')
        self.assertFalse(observed['pay_exc_at_commit3'])

    # -------------------------------------------------------------------------
    # 28. Bug 3a: draft with mollie_payment_id and empty state -> HOLD unknown, no POST
    # -------------------------------------------------------------------------
    def test_draft_with_mollie_payment_id_and_empty_state_holds_unknown(self):
        inv = self._create_draft_invoice(self.order)
        inv.sudo().write({
            'mollie_payment_id': 'tr_step2_preexisting_001',
            'mollie_charge_state': False,
        })
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv)

        mock_api.assert_not_called()
        self.assertEqual(inv.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'unknown')

    # -------------------------------------------------------------------------
    # 29. Bug 3b: charged today and linked to the same invoice -> HOLD unknown, no POST
    # -------------------------------------------------------------------------
    def test_charged_today_linked_to_same_invoice_holds_unknown(self):
        today = fields.Date.today()
        inv = self._create_draft_invoice(self.order)
        # Link via payment.transaction while keeping inv.mollie_payment_id empty to exercise check 2g directly
        tx = self.order._mollie_find_or_create_transaction(
            'tr_step2_same_inv_today', 40.0, invoice=inv, mollie_method_code='directdebit',
        )
        inv.sudo().write({'mollie_payment_id': False, 'mollie_charge_state': False})
        self.assertIn(inv, tx.invoice_ids)

        self.order.sudo().write({
            'last_payment_id': 'tr_step2_same_inv_today',
            'mollie_last_payment_status': 'pending',
            'mollie_last_charged_date': today,
        })
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(inv)

        mock_api.assert_not_called()
        self.assertEqual(inv.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'unknown')

    # -------------------------------------------------------------------------
    # 30. Bug 4a: status charged_back, "", and None -> unknown, payment id saved
    # -------------------------------------------------------------------------
    def test_status_charged_back_empty_and_none_unknown_with_payment_id(self):
        for idx, weird_status in enumerate(('charged_back', '', None), start=1):
            order = self._create_subscription_order(partner=self.partner, price=40.0)
            inv = self._create_draft_invoice(order)
            pid = f'tr_step2_weird_st_{idx}'
            payload = {'id': pid}
            if weird_status is not None:
                payload['status'] = weird_status
            else:
                payload['status'] = None
            resp = self._mock_http_response(201, payload)
            with patch.object(type(order), '_mollie_api_request', return_value=resp):
                order._process_auto_invoice(inv)

            self.assertEqual(inv.state, 'draft', f'Failed for status={weird_status!r}')
            self.assertEqual(inv.mollie_charge_state, 'unknown', f'Failed for status={weird_status!r}')
            self.assertEqual(inv.mollie_payment_id, pid, f'Payment ID lost for status={weird_status!r}')
            self.assertEqual(order.mollie_hold_reason, 'unknown', f'Failed for status={weird_status!r}')

    # -------------------------------------------------------------------------
    # 31. Bug 4b: amount as string (or list) -> unknown, payment id saved
    # -------------------------------------------------------------------------
    def test_amount_as_string_marks_unknown_and_saves_payment_id(self):
        for idx, bad_amount in enumerate(('40.00', ['40.00']), start=1):
            order = self._create_subscription_order(partner=self.partner, price=40.0)
            inv = self._create_draft_invoice(order)
            pid = f'tr_step2_bad_amt_{idx}'
            resp = self._mock_http_response(201, {
                'id': pid,
                'status': 'pending',
                'amount': bad_amount,
            })
            with patch.object(type(order), '_mollie_api_request', return_value=resp):
                order._process_auto_invoice(inv)

            self.assertEqual(inv.state, 'draft')
            self.assertEqual(inv.mollie_charge_state, 'unknown')
            self.assertEqual(inv.mollie_payment_id, pid)
            self.assertEqual(order.mollie_hold_reason, 'unknown')

    # -------------------------------------------------------------------------
    # 32. Bug 5: check 2g with a draft as the other invoice -> HOLD blocked (no TypeError)
    # -------------------------------------------------------------------------
    def test_check_2g_with_draft_as_other_invoice_holds_blocked(self):
        today = fields.Date.today()
        other_draft = self._create_draft_invoice(self.order)
        # Ensure other_draft has name=False (reproduces the exact draft TypeError)
        other_draft.sudo().write({'name': False, 'mollie_payment_id': 'tr_step2_other_draft_001'})
        self.assertEqual(other_draft.state, 'draft')

        self.order.sudo().write({
            'last_payment_id': 'tr_step2_other_draft_001',
            'mollie_last_payment_status': 'pending',
            'mollie_last_charged_date': today,
        })
        second_inv = self._create_draft_invoice(self.order)
        with patch.object(type(self.order), '_mollie_api_request') as mock_api:
            self.order._process_auto_invoice(second_inv)

        mock_api.assert_not_called()
        self.assertEqual(second_inv.state, 'draft')
        self.assertEqual(self.order.mollie_hold_reason, 'blocked')
        self.assertIn('second renewal on the same day', (self.order.mollie_hold_note or '').lower())
        self.assertIn(f'Draft #{other_draft.id}', self.order.mollie_hold_note or '')
