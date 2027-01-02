# -*- coding: utf-8 -*-
from unittest.mock import MagicMock, patch

import psycopg2

from odoo import fields
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'mollie_step5')
class TestMollieStep5(TransactionCase):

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
                'name': 'Step5 Test Pricelist',
                'currency_id': self.currency.id,
                'company_id': self.company.id,
            })

        self.partner = self.env['res.partner'].create({
            'name': 'Step5 Test Subscriber',
            'email': 'step5_subscriber@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step5_001',
            'mollie_mandate_id': 'mdt_step5_001',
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
                'name': 'Step5 Sales Income',
                'code': 'INCS599',
                'account_type': 'income',
                **acc_vals,
            })

        self.mollie_account = Account.search(
            [('code', '=', '103001')] + acc_domain,
            limit=1,
        )
        if not self.mollie_account:
            self.mollie_account = Account.create({
                'name': 'Step5 Mollie Clearing',
                'code': '103001',
                'account_type': 'asset_current',
                'reconcile': True,
                **acc_vals,
            })

        journal_code = 'TS5M'
        idx = 1
        while self.env['account.journal'].search_count([
            ('code', '=', journal_code), ('company_id', '=', self.company.id),
        ]):
            idx += 1
            journal_code = f'T5{idx}'
        self.mollie_journal = self.env['account.journal'].create({
            'name': 'Step5 Mollie Journal',
            'type': 'bank',
            'code': journal_code,
            'sequence': 65,
            'company_id': self.company.id,
            'default_account_id': self.mollie_account.id,
        })

        self.mollie_provider = self.env['payment.provider'].search([
            ('code', '=', 'mollie'),
            ('company_id', '=', self.company.id),
        ], limit=1)
        if not self.mollie_provider:
            self.mollie_provider = self.env['payment.provider'].create({
                'name': 'Mollie Step5 Test',
                'code': 'mollie',
                'state': 'test',
                'company_id': self.company.id,
                'journal_id': self.mollie_journal.id,
                'mollie_api_key': 'test_step5_mock_key',
            })
        else:
            self.mollie_provider.sudo().write({
                'state': 'test',
                'journal_id': self.mollie_journal.id,
                'mollie_api_key': 'test_step5_mock_key',
            })

        pm_line = self.mollie_journal.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == self.mollie_provider
        )
        if not pm_line:
            mollie_pm = self.env['account.payment.method'].search([
                ('code', '=', 'mollie'), ('payment_type', '=', 'inbound'),
            ], limit=1)
            if not mollie_pm:
                mollie_pm = self.env['account.payment.method'].create({
                    'name': 'Mollie',
                    'code': 'mollie',
                    'payment_type': 'inbound',
                })
            self.env['account.payment.method.line'].create({
                'name': 'Mollie',
                'payment_method_id': mollie_pm.id,
                'journal_id': self.mollie_journal.id,
                'payment_provider_id': self.mollie_provider.id,
                'payment_account_id': self.mollie_account.id,
            })

        self.plan = self.env['sale.subscription.plan'].search([], limit=1)
        if not self.plan:
            self.plan = self.env['sale.subscription.plan'].create({
                'name': 'Step5 Monthly',
                'billing_period_value': 1,
                'billing_period_unit': 'month',
            })

        self.product = self.env['product.product'].create({
            'name': 'Step5 Coffee Subscription',
            'type': 'service',
            'recurring_invoice': True,
            'list_price': 40.0,
            'taxes_id': [(5, 0, 0)],
            'property_account_income_id': self.income_account.id,
        })

        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('mollie_recurring_payments.mollie_new_renewal_flow', 'True')
        ICP.set_param('mollie_recurring_payments.mollie_recurring_company_id', str(self.company.id))
        ICP.set_param('mollie_recurring_payments.auto_pause_on_failure', 'False')

    def _create_subscription_order(self, partner=None, price=40.0):
        order = self.env['sale.order'].create({
            'partner_id': (partner or self.partner).id,
            'company_id': self.company.id,
            'pricelist_id': self.pricelist.id,
            'plan_id': self.plan.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1.0,
                'price_unit': price,
                'tax_id': [(5, 0, 0)],
            })],
        })
        order.sudo().write({
            'state': 'sale',
            'subscription_state': '3_progress',
            'next_invoice_date': fields.Date.today(),
        })
        return order

    def _create_invoice(self, orders, price=40.0, post=False, **extra_vals):
        lines = []
        for order in orders:
            lines.append((0, 0, {
                'product_id': self.product.id,
                'name': f'Renewal {order.name}',
                'quantity': 1.0,
                'price_unit': price,
                'tax_ids': [(5, 0, 0)],
                'account_id': self.income_account.id,
                'sale_line_ids': [(6, 0, order.order_line.ids)],
            }))
        vals = {
            'move_type': 'out_invoice',
            'partner_id': orders[:1].partner_id.id,
            'company_id': self.company.id,
            'invoice_date': fields.Date.today(),
            'invoice_line_ids': lines,
        }
        vals.update(extra_vals)
        inv = self.env['account.move'].create(vals)
        if post:
            inv.with_context(mollie_internal_draft_op=True).action_post()
        return inv

    # -------------------------------------------------------------------------
    # 2.1: Failed payment on a draft invoice NEVER posts it
    # -------------------------------------------------------------------------
    def test_failed_payment_never_posts_draft_invoice(self):
        order = self._create_subscription_order()
        draft = self._create_invoice(order, post=False, mollie_renewal_draft=False)
        order.sudo().write({'last_payment_id': 'tr_step5_fail_draft'})

        order._mollie_handle_payment_failure(
            'tr_step5_fail_draft',
            'failed',
            invoice=draft,
            amount_value=40.0,
        )
        self.assertEqual(draft.state, 'draft')
        self.assertEqual(order.mollie_last_payment_status, 'failed')

    # -------------------------------------------------------------------------
    # 2.2: Pending & success handlers never call action_post on mollie_renewal_draft=True
    # -------------------------------------------------------------------------
    def test_pending_and_success_never_post_new_flow_draft(self):
        order = self._create_subscription_order()
        draft = self._create_invoice(order, post=False, mollie_renewal_draft=True)

        order._process_mollie_payment_pending('tr_step5_p_draft', 'pending', 40.0, invoice=draft)
        self.assertEqual(draft.state, 'draft')

        order._process_mollie_payment_success('tr_step5_s_draft', 40.0, invoice=draft)
        self.assertEqual(draft.state, 'draft')

    # -------------------------------------------------------------------------
    # 2.3: Legacy fallback excludes mollie_renewal_draft=True and other mollie_payment_id
    # -------------------------------------------------------------------------
    def test_fallback_excludes_new_flow_draft_and_other_payment_id(self):
        order = self._create_subscription_order()
        old_posted = self._create_invoice(order, post=True, mollie_renewal_draft=False)
        new_draft = self._create_invoice(order, post=False, mollie_renewal_draft=True)
        other_pid_inv = self._create_invoice(order, post=True, mollie_renewal_draft=False, mollie_payment_id='tr_other_999')

        found = order._mollie_find_renewal_invoice('tr_legacy_001', allow_paid=False, metadata={})
        self.assertEqual(found, old_posted)
        self.assertNotEqual(found, new_draft)
        self.assertNotEqual(found, other_pid_inv)

    # -------------------------------------------------------------------------
    # 2.4: Webhook LockNotAvailable -> rollback, HTTP 500, NO chatter note, NO activity
    # -------------------------------------------------------------------------
    def test_webhook_lock_error_returns_500_without_note_or_activity(self):
        from odoo.addons.mollie_recurring_payments.controllers.main import MollieRecurringController

        order = self._create_subscription_order()
        order.sudo().write({'last_payment_id': 'tr_step5_lock_500'})
        notes_before = len(order.message_ids)
        acts_before = self.env['mail.activity'].sudo().search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', order.id),
        ])

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"id":"tr_step5_lock_500","status":"paid"}'
        mock_resp.json.return_value = {
            'id': 'tr_step5_lock_500',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'order_id': order.id},
        }

        from odoo.http import Response
        fake_req = MagicMock()
        fake_req.env = self.env
        fake_req.make_response.side_effect = lambda body, status=200: Response(body, status=status)

        controller = MollieRecurringController()
        with patch('odoo.addons.mollie_recurring_payments.controllers.main.request', fake_req), \
             patch('odoo.addons.mollie_recurring_payments.controllers.main.requests.get', return_value=mock_resp), \
             patch.object(self.env.cr, 'rollback', return_value=None) as mock_rb, \
             patch.object(type(order), '_mollie_sync_payment_data', side_effect=psycopg2.errors.LockNotAvailable('locked')):
            resp = controller.handle_subscription_webhook(id='tr_step5_lock_500')

        self.assertEqual(resp.status_code, 500)
        mock_rb.assert_called_once()
        self.assertEqual(len(order.message_ids), notes_before)
        acts_after = self.env['mail.activity'].sudo().search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', order.id),
        ])
        self.assertEqual(acts_after, acts_before)

    # -------------------------------------------------------------------------
    # 2.4b: Two parallel webhooks for the same paid payment -> ONE account.payment
    # -------------------------------------------------------------------------
    def test_two_parallel_webhooks_create_only_one_payment(self):
        order = self._create_subscription_order()
        inv = self._create_invoice(order, post=True, mollie_payment_id='tr_step5_par_paid')
        tx = order._mollie_find_or_create_transaction('tr_step5_par_paid', 40.0, invoice=inv)
        tx._set_pending()

        # Simulate first webhook booking the payment right between the initial check and the lock
        orig_execute = self.env.cr.execute
        already_ran = [False]

        def interleaved_execute(query, params=None, *args, **kwargs):
            res = orig_execute(query, params, *args, **kwargs)
            if (
                not already_ran[0]
                and isinstance(query, str)
                and 'FROM payment_transaction WHERE id = %s FOR NO KEY UPDATE NOWAIT' in query
            ):
                already_ran[0] = True
                # First worker finishes booking while second worker was waiting for the lock
                tx._set_done()
                tx._post_process()
                if not tx.payment_id:
                    tx._create_payment()
            return res

        with patch.object(self.env.cr, 'execute', side_effect=interleaved_execute):
            ok = order._process_mollie_payment_success('tr_step5_par_paid', 40.0, tx=tx, invoice=inv)

        self.assertTrue(ok)
        payments = self.env['account.payment'].sudo().search([('mollie_payment_id', '=', 'tr_step5_par_paid')])
        self.assertEqual(len(payments), 1)

    # -------------------------------------------------------------------------
    # 2.5: One invoice with two orders -> status & pause go to ALL orders, 1 activity per invoice
    # -------------------------------------------------------------------------
    def test_consolidated_invoice_propagates_status_and_pause_to_all_orders(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.auto_pause_on_failure', 'True'
        )
        order1 = self._create_subscription_order(price=20.0)
        order2 = self._create_subscription_order(price=20.0)
        inv = self._create_invoice(order1 | order2, price=20.0, post=True, mollie_payment_id='tr_step5_multi')
        (order1 | order2).sudo().write({
            'last_payment_id': 'tr_step5_multi',
            'mollie_last_payment_status': 'pending',
        })

        # Paid -> both orders updated
        order1._mollie_sync_payment_data('tr_step5_multi', {
            'id': 'tr_step5_multi',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv.id},
        })
        self.assertEqual(order1.mollie_last_payment_status, 'paid')
        self.assertEqual(order2.mollie_last_payment_status, 'paid')
        self.assertTrue(order1.mollie_last_payment_paid)
        self.assertTrue(order2.mollie_last_payment_paid)

        # Chargeback -> both orders updated and paused
        order1._mollie_sync_payment_data('tr_step5_multi', {
            'id': 'tr_step5_multi',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'amountChargedBack': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {'invoice_id': inv.id},
        })
        self.assertEqual(order1.mollie_last_payment_status, 'charged_back')
        self.assertEqual(order2.mollie_last_payment_status, 'charged_back')
        self.assertEqual(order1.subscription_state, '4_paused')
        self.assertEqual(order2.subscription_state, '4_paused')

    # -------------------------------------------------------------------------
    # 2.6: Pre-switch pending SEPA payment books & reverses cleanly with switch ON
    # -------------------------------------------------------------------------
    def test_pre_switch_pending_sepa_books_and_reverses_with_switch_on(self):
        order = self._create_subscription_order()
        # Old-flow posted invoice (mollie_renewal_draft=False, no metadata.invoice_id)
        old_inv = self._create_invoice(order, post=True, mollie_renewal_draft=False)
        order.sudo().write({
            'last_payment_id': 'tr_step5_preswitch',
            'mollie_last_payment_status': 'pending',
        })
        tx = order._mollie_find_or_create_transaction('tr_step5_preswitch', 40.0, invoice=old_inv)
        tx._set_pending()

        # Clears to paid with switch ON
        order._mollie_sync_payment_data('tr_step5_preswitch', {
            'id': 'tr_step5_preswitch',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {},
        }, tx=tx)
        self.assertIn(old_inv.payment_state, ('in_payment', 'paid'))
        self.assertTrue(order.mollie_last_payment_paid)

        # Full chargeback later -> payment reversed, invoice reopened
        order._mollie_sync_payment_data('tr_step5_preswitch', {
            'id': 'tr_step5_preswitch',
            'status': 'paid',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'amountChargedBack': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
            'metadata': {},
        }, tx=tx)
        old_inv.invalidate_recordset(['payment_state'])
        self.assertEqual(old_inv.payment_state, 'not_paid')
        self.assertEqual(order.mollie_last_payment_status, 'charged_back')

    # -------------------------------------------------------------------------
    # Case 3: One-time product in order -> Mollie charged for recurring invoice only
    # -------------------------------------------------------------------------
    def test_one_time_product_in_order_charges_recurring_invoice_only(self):
        one_time_product = self.env['product.product'].create({
            'name': 'Step5 One-Time Coffee Grinder',
            'type': 'consu',
            'recurring_invoice': False,
            'list_price': 100.0,
            'taxes_id': [(5, 0, 0)],
            'property_account_income_id': self.income_account.id,
        })
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'pricelist_id': self.pricelist.id,
            'plan_id': self.plan.id,
            'order_line': [
                (0, 0, {
                    'product_id': self.product.id,
                    'product_uom_qty': 1.0,
                    'price_unit': 40.0,
                    'tax_id': [(5, 0, 0)],
                }),
                (0, 0, {
                    'product_id': one_time_product.id,
                    'product_uom_qty': 1.0,
                    'price_unit': 100.0,
                    'tax_id': [(5, 0, 0)],
                }),
            ],
        })
        order.sudo().write({
            'state': 'sale',
            'subscription_state': '3_progress',
            'next_invoice_date': fields.Date.today(),
        })
        # Renewal draft contains only the recurring 40.00 line (not the 100.00 one-time product)
        rec_line = order.order_line.filtered(lambda l: l.product_id.recurring_invoice)
        draft = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'invoice_date': fields.Date.today(),
            'mollie_renewal_draft': True,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id,
                'name': 'Recurring renewal',
                'quantity': 1.0,
                'price_unit': 40.0,
                'tax_ids': [(5, 0, 0)],
                'account_id': self.income_account.id,
                'sale_line_ids': [(6, 0, rec_line.ids)],
            })],
        })
        posted_payloads = []
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_resp.content = b'{"id":"tr_step5_onetime"}'
        mock_resp.json.return_value = {
            'id': 'tr_step5_onetime',
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        }

        def fake_api(rec, method, url, **kwargs):
            if method == 'POST':
                posted_payloads.append(kwargs.get('json'))
            return mock_resp

        with patch.object(type(order), '_mollie_api_request', fake_api):
            order._process_auto_invoice(draft)

        self.assertEqual(len(posted_payloads), 1)
        self.assertEqual(posted_payloads[0]['amount']['value'], '40.00')
        self.assertEqual(draft.state, 'posted')

    # -------------------------------------------------------------------------
    # Case 19: Renewal date in the past -> charged and invoiced once
    # -------------------------------------------------------------------------
    def test_past_renewal_date_charged_and_invoiced_once(self):
        import datetime

        order = self._create_subscription_order()
        past_date = fields.Date.today() - datetime.timedelta(days=5)
        order.sudo().write({'next_invoice_date': past_date})
        draft = self._create_invoice(order, post=False, mollie_renewal_draft=True)

        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_resp.content = b'{"id":"tr_step5_past"}'
        mock_resp.json.return_value = {
            'id': 'tr_step5_past',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '40.00'},
        }
        with patch.object(type(order), '_mollie_api_request', return_value=mock_resp) as mock_api:
            order._process_auto_invoice(draft)

        self.assertEqual(mock_api.call_count, 1)
        self.assertEqual(draft.state, 'posted')
        self.assertEqual(draft.mollie_renewal_date, past_date)
        self.assertEqual(order.last_payment_id, 'tr_step5_past')

    # -------------------------------------------------------------------------
    # Verify every test name listed in RELEASE_NOTES_8.0.0.md 26-case table exists
    # -------------------------------------------------------------------------
    def test_release_notes_26_case_table_references_real_tests(self):
        import os
        import re

        module_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        rn_path = os.path.join(module_root, 'RELEASE_NOTES_8.0.0.md')
        self.assertTrue(os.path.exists(rn_path), 'RELEASE_NOTES_8.0.0.md must exist')
        with open(rn_path, 'r', encoding='utf-8') as f:
            content = f.read()

        refs = re.findall(r'`(test_mollie_[a-z0-9_]+\.py)::(test_[a-z0-9_]+)`', content)
        self.assertGreaterEqual(len(refs), 25, 'Expected test references in 26-case table')

        file_cache = {}
        missing = []
        for filename, method_name in refs:
            if filename not in file_cache:
                test_path = os.path.join(module_root, 'tests', filename)
                self.assertTrue(os.path.exists(test_path), f'Test file missing: {filename}')
                with open(test_path, 'r', encoding='utf-8') as tf:
                    file_cache[filename] = tf.read()
            if f'def {method_name}(' not in file_cache[filename]:
                missing.append(f'{filename}::{method_name}')

        self.assertFalse(missing, f'Missing tests referenced in RELEASE_NOTES_8.0.0.md: {missing}')

