# -*- coding: utf-8 -*-
import datetime
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestMollieSubscription(TransactionCase):

    def setUp(self):
        super(TestMollieSubscription, self).setUp()
        self.company = self.env.company
        self.currency = self.company.currency_id

        # 1. Pricelist
        self.pricelist = self.env['product.pricelist'].search([
            ('company_id', 'in', (False, self.company.id)),
            ('currency_id', '=', self.currency.id),
        ], limit=1)
        if not self.pricelist:
            self.pricelist = self.env['product.pricelist'].create({
                'name': 'Test Mollie Pricelist',
                'currency_id': self.currency.id,
                'company_id': self.company.id,
            })

        # 2. Partner
        self.partner = self.env['res.partner'].create({
            'name': 'Test Mollie Customer',
            'email': 'mollie_test_customer@example.com',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_test_001',
            'mollie_mandate_id': 'mdt_test_001',
            'mollie_mandate_status': 'valid',
        })

        # 3. Accounts (Odoo 18 uses company_ids M2M on account.account, not company_id)
        Account = self.env['account.account']
        if 'company_ids' in Account._fields:
            acc_company_domain = [('company_ids', 'in', [self.company.id])]
            acc_company_vals = {'company_ids': [(6, 0, [self.company.id])]}
        else:
            acc_company_domain = [('company_id', '=', self.company.id)]
            acc_company_vals = {'company_id': self.company.id}

        self.income_account = Account.search(
            [('account_type', 'in', ('income', 'income_other'))] + acc_company_domain,
            limit=1,
        )
        if not self.income_account:
            self.income_account = Account.create({
                'name': 'Test Product Sales',
                'code': 'INCTST99',
                'account_type': 'income',
                **acc_company_vals,
            })

        bank_account = Account.search(
            [('account_type', 'in', ('asset_cash', 'asset_current'))] + acc_company_domain,
            limit=1,
        )
        if not bank_account:
            bank_account = Account.create({
                'name': 'Test Bank Account',
                'code': 'BNKTST99',
                'account_type': 'asset_cash',
                **acc_company_vals,
            })

        self.mollie_outstanding_account = Account.search(
            [('code', '=', '103001')] + acc_company_domain,
            limit=1,
        )
        if not self.mollie_outstanding_account:
            self.mollie_outstanding_account = Account.create({
                'name': 'Mollie Outstanding Receipts',
                'code': '103001',
                'account_type': 'asset_current',
                'reconcile': True,
                **acc_company_vals,
            })

        # 4. First bank journal (simulates Rabobank id 13 — MUST NOT be used for Mollie)
        self.rabo_journal = self.env['account.journal'].search([
            ('type', '=', 'bank'),
            ('company_id', '=', self.company.id),
        ], order='sequence asc, id asc', limit=1)
        if not self.rabo_journal:
            self.rabo_journal = self.env['account.journal'].create({
                'name': 'Rabobank Test',
                'type': 'bank',
                'code': 'TRABO',
                'sequence': 1,
                'company_id': self.company.id,
                'default_account_id': bank_account.id,
            })
        elif not self.rabo_journal.default_account_id:
            self.rabo_journal.default_account_id = bank_account.id

        # 5. Dedicated Mollie Payments journal with a unique code (never collides with existing MOLLI journal)
        journal_code = 'TMOL'
        idx = 1
        while self.env['account.journal'].search_count([
            ('code', '=', journal_code), ('company_id', '=', self.company.id)
        ]):
            idx += 1
            journal_code = f'TM{idx}'
        self.mollie_journal = self.env['account.journal'].create({
            'name': 'Mollie Payments Test',
            'type': 'bank',
            'code': journal_code,
            'sequence': 50,
            'company_id': self.company.id,
            'default_account_id': bank_account.id,
        })

        # 6. Mollie Payment Provider linked to Mollie Payments journal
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
            self.mollie_provider.mollie_api_key = 'test_mock_api_key_12345'

        # Ensure Manual Payment method line ALSO exists on Mollie journal with SAME sequence (10)
        # so any naive [:1] lookup would fail this test!
        manual_method = self.env['account.payment.method'].search([
            ('payment_type', '=', 'inbound'),
            ('code', '=', 'manual'),
        ], limit=1)
        if not manual_method:
            manual_method = self.env['account.payment.method'].create({
                'name': 'Manual Payment',
                'code': 'manual',
                'payment_type': 'inbound',
            })
        if not self.mollie_journal.inbound_payment_method_line_ids.filtered(lambda l: l.code == 'manual'):
            self.env['account.payment.method.line'].create({
                'name': 'Manual Payment',
                'sequence': 10,
                'payment_method_id': manual_method.id,
                'journal_id': self.mollie_journal.id,
            })

        # Ensure Mollie inbound payment method line exists linked to self.mollie_provider
        self.mollie_method_line = self.mollie_journal.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == self.mollie_provider
        )[:1]
        if not self.mollie_method_line:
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
                'payment_account_id': self.mollie_outstanding_account.id,
            })
        else:
            self.mollie_method_line.write({
                'sequence': 10,
                'payment_account_id': self.mollie_outstanding_account.id,
            })

        # Ensure provider has at least one payment.method
        if not self.mollie_provider.payment_method_ids:
            pm = self.env['payment.method'].sudo().search([], limit=1)
            if pm:
                self.mollie_provider.payment_method_ids = [(4, pm.id)]

        # Ensure deterministic config parameters and isolate from DB-level sale.order automations
        self.finance_user = self.env['res.users'].sudo().search([
            ('active', '=', True),
            ('share', '=', False),
            ('id', '!=', 1),
        ], order='id asc', limit=1) or self.env.user
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('mollie_recurring_payments.auto_pause_on_failure', 'False')
        ICP.set_param('mollie_recurring_payments.require_test_key', 'False')
        ICP.set_param('mollie_recurring_payments.mollie_recurring_company_id', str(self.company.id))
        ICP.set_param('mollie_recurring_payments.finance_user_id', str(self.finance_user.id))
        if 'base.automation' in self.env:
            self.env['base.automation'].sudo().search([
                ('model_id.model', '=', 'sale.order'),
                ('active', '=', True),
            ]).write({'active': False})

        # 7. Subscription Plan
        self.plan = False
        if 'sale.subscription.plan' in self.env:
            Plan = self.env['sale.subscription.plan']
            plan_domain = [('company_id', 'in', (False, self.company.id))] if 'company_id' in Plan._fields else []
            self.plan = Plan.search(plan_domain, limit=1)
            if not self.plan:
                plan_vals = {
                    'name': 'Monthly Test Plan',
                    'billing_period_value': 1,
                    'billing_period_unit': 'month',
                }
                if 'company_id' in Plan._fields:
                    plan_vals['company_id'] = self.company.id
                self.plan = Plan.create(plan_vals)

        # 8. Recurring Product
        product_vals = {
            'name': 'Subscription Coffee Box',
            'type': 'service',
            'invoice_policy': 'order',
            'list_price': 100.0,
            'taxes_id': [(5, 0, 0)],
        }
        if self.income_account and 'property_account_income_id' in self.env['product.product']._fields:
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

        # 9. Create & Confirm Sale Order + Posted Invoice
        self.sale_order, self.invoice = self._create_order_and_invoice()

    def _create_order_and_invoice(self, price=100.0):
        order_vals = {
            'partner_id': self.partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1.0,
                'price_unit': price,
            })],
        }
        if self.plan and 'plan_id' in self.env['sale.order']._fields:
            order_vals['plan_id'] = self.plan.id

        order = self.env['sale.order'].create(order_vals)
        # Avoid unmocked outbound Mollie mandate GET during test order confirmation
        with patch.object(type(self.partner), 'action_fetch_mollie_mandate'):
            order.action_confirm()
        if 'subscription_state' in order._fields:
            order.sudo().write({'subscription_state': '3_progress'})

        invoice = order._create_invoices()
        for line in invoice.invoice_line_ids:
            if not line.account_id and self.income_account:
                line.account_id = self.income_account.id
        invoice.action_post()
        return order, invoice

    # -------------------------------------------------------------------------
    # Test 1: Paid Card / iDEAL renewal posts on Mollie journal (NEVER Rabobank)
    # -------------------------------------------------------------------------
    def test_paid_card_ideal_renewal_posts_on_mollie_journal(self):
        """A renewal paid by card/iDEAL creates a Mollie payment.transaction and posts
        account.payment on the Mollie journal with the Mollie method line and tr_ + invoice in memo."""
        self.assertEqual(self.invoice.payment_state, 'not_paid')
        payment_id = 'tr_card_paid_001'
        self.sale_order.last_payment_id = payment_id

        payload = {
            'id': payment_id,
            'status': 'paid',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'paidAt': '2026-12-01T08:00:00+00:00',
        }
        res = self.sale_order._mollie_sync_payment_data(payment_id, payload)
        self.assertTrue(res)

        # Invoice must be paid / in_payment
        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertIn(self.invoice.payment_state, ('paid', 'in_payment'))
        self.assertEqual(self.invoice.mollie_payment_id, payment_id)

        # payment.transaction must exist with provider=Mollie, provider_reference=tr_..., operation=offline, no sale_order_ids
        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        self.assertTrue(tx, "A payment.transaction must be created for the renewal")
        self.assertEqual(tx.provider_id, self.mollie_provider)
        self.assertEqual(tx.provider_reference, payment_id)
        self.assertEqual(tx.operation, 'offline')
        self.assertFalse(tx.sale_order_ids, "Renewal tx must not populate sale_order_ids (avoids sale _post_process side effects)")
        self.assertEqual(tx.mollie_subscription_order_id, self.sale_order)
        self.assertEqual(tx.state, 'done')
        self.assertIn(self.invoice, tx.invoice_ids)

        # account.payment must be on Mollie Payments journal + Mollie payment method line (NOT Rabobank / Manual)
        payment = tx.payment_id
        self.assertTrue(payment, "Transaction must have created an account.payment")
        self.assertEqual(payment.journal_id, self.mollie_journal)
        self.assertNotEqual(payment.journal_id, self.rabo_journal)
        self.assertEqual(payment.payment_method_line_id, self.mollie_method_line)
        self.assertEqual(payment.payment_method_line_id.payment_provider_id, self.mollie_provider)
        self.assertEqual(payment.mollie_payment_id, payment_id)

        # Memo / payment_reference must contain both tr_ id and invoice number
        memo_val = payment.memo if 'memo' in payment._fields else payment.payment_reference
        self.assertIn(payment_id, memo_val or '')
        self.assertIn(self.invoice.name, memo_val or '')

        # Sale order fields updated
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'paid')
        self.assertTrue(self.sale_order.mollie_last_payment_paid)
        self.assertFalse(self.sale_order.mollie_last_payment_unpaid_since)

    # -------------------------------------------------------------------------
    # Test 2: SEPA Direct Debit pending -> stays open -> paid -> posts payment
    # -------------------------------------------------------------------------
    def test_sepa_pending_stays_open_until_paid(self):
        """A SEPA Direct Debit in 'pending' (or 'open'/'authorized') keeps transaction pending
        and invoice open, then posts the payment only when Mollie reports 'paid'."""
        payment_id = 'tr_sepa_pending_001'
        self.sale_order.last_payment_id = payment_id

        pending_payload = {
            'id': payment_id,
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        }
        self.sale_order._mollie_sync_payment_data(payment_id, pending_payload)

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        self.assertTrue(tx)
        self.assertEqual(tx.state, 'pending')
        self.assertFalse(tx.payment_id, "No account.payment should be created while SEPA is pending")

        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(self.invoice.payment_state, 'not_paid')
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'pending')
        self.assertFalse(self.sale_order.mollie_last_payment_paid)
        self.assertFalse(self.sale_order.mollie_last_payment_unpaid_since)

        # Also verify 'authorized' does NOT mark paid
        auth_payload = dict(pending_payload, status='authorized')
        self.sale_order._mollie_sync_payment_data(payment_id, auth_payload)
        self.assertFalse(tx.payment_id)
        self.assertEqual(self.invoice.payment_state, 'not_paid')
        self.assertFalse(self.sale_order.mollie_last_payment_paid)

        # Now Mollie reports 'paid'
        paid_payload = {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'paidAt': '2026-12-04T10:00:00+00:00',
        }
        self.sale_order._mollie_sync_payment_data(payment_id, paid_payload)

        tx.invalidate_recordset()
        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(tx.state, 'done')
        self.assertTrue(tx.payment_id)
        self.assertEqual(tx.payment_id.journal_id, self.mollie_journal)
        self.assertEqual(tx.payment_id.payment_method_line_id, self.mollie_method_line)
        self.assertIn(self.invoice.payment_state, ('paid', 'in_payment'))
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'paid')
        self.assertTrue(self.sale_order.mollie_last_payment_paid)

    # -------------------------------------------------------------------------
    # Test 3: Failed SEPA debit + optional Auto-Pause flag
    # -------------------------------------------------------------------------
    def test_failed_debit_and_auto_pause_config_flag(self):
        """Failed debit keeps invoice open, sets failure fields, and pauses only when config flag is enabled."""
        payment_id = 'tr_sepa_failed_001'
        self.sale_order.last_payment_id = payment_id

        # Pending first
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        })

        # Transition to failed with auto-pause disabled (default)
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'failed',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        })

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        self.assertEqual(tx.state, 'cancel')
        self.assertEqual(self.invoice.payment_state, 'not_paid')
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'failed')
        self.assertFalse(self.sale_order.mollie_last_payment_paid)
        self.assertTrue(self.sale_order.mollie_last_payment_unpaid_since)
        if 'subscription_state' in self.sale_order._fields:
            self.assertNotEqual(self.sale_order.subscription_state, '4_paused')

        # Now test with auto-pause ENABLED on a second subscription order
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.auto_pause_on_failure', 'True'
        )
        order2, inv2 = self._create_order_and_invoice()
        pid2 = 'tr_sepa_failed_002'
        order2.last_payment_id = pid2
        order2._mollie_sync_payment_data(pid2, {
            'id': pid2,
            'status': 'failed',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        })
        self.assertEqual(order2.mollie_last_payment_status, 'failed')
        self.assertFalse(order2.mollie_last_payment_paid)
        self.assertTrue(order2.mollie_last_payment_unpaid_since)
        if 'subscription_state' in order2._fields:
            self.assertEqual(order2.subscription_state, '4_paused')

    # -------------------------------------------------------------------------
    # Test 4: Full chargeback reopens invoice & triggers failure / auto-pause
    # -------------------------------------------------------------------------
    def test_full_chargeback_reopens_invoice_and_pauses(self):
        """A full chargeback on a paid Mollie payment (Mollie v2 keeps status='paid' with
        amountChargedBack == amount) unreconciles & reverses/cancels the payment, reopens
        the invoice to not_paid, sets status='charged_back', and pauses if flag enabled."""
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.auto_pause_on_failure', 'True'
        )
        payment_id = 'tr_cb_full_001'
        self.sale_order.last_payment_id = payment_id

        # Step 1: Mark paid
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'paidAt': '2026-11-20T09:00:00+00:00',
        })
        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertIn(self.invoice.payment_state, ('paid', 'in_payment'))

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        payment = tx.payment_id
        self.assertTrue(payment)

        # Step 2: Mollie v2 reports full chargeback (status stays 'paid', amountChargedBack == '100.00')
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'amountChargedBack': {'currency': self.currency.name, 'value': '100.00'},
            'paidAt': '2026-11-20T09:00:00+00:00',
        })

        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        payment.invalidate_recordset()
        tx.invalidate_recordset()

        # Payment must be cancelled or reversed, and invoice must be reopened
        self.assertTrue(
            payment.state in ('cancel', 'canceled') or bool(payment.mollie_reversal_move_id),
            f"Payment must be cancelled or have a reversal journal entry after full chargeback (state={payment.state})",
        )
        self.assertEqual(self.invoice.payment_state, 'not_paid')
        self.assertAlmostEqual(self.invoice.amount_residual, 100.0, places=2)

        # Transaction & Order status updated (done -> cancel explicitly for full chargeback)
        self.assertEqual(tx.state, 'cancel')
        self.assertIn('charged_back', tx.state_message or '')
        self.assertEqual(tx.mollie_chargeback_status, 'full')
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'charged_back')
        self.assertFalse(self.sale_order.mollie_last_payment_paid)
        self.assertTrue(self.sale_order.mollie_last_payment_unpaid_since)
        if 'subscription_state' in self.sale_order._fields:
            self.assertEqual(self.sale_order.subscription_state, '4_paused')

    # -------------------------------------------------------------------------
    # Test 5: Partial chargeback logs & creates Finance mail.activity without reopening
    # -------------------------------------------------------------------------
    def test_partial_chargeback_flags_finance_without_reopening(self):
        """A partial chargeback flags the order & transaction, creates a Finance mail.activity
        (idempotently), and leaves the payment posted."""
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.finance_user_id', str(self.finance_user.id)
        )
        payment_id = 'tr_cb_partial_001'
        self.sale_order.last_payment_id = payment_id

        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'paidAt': '2026-11-20T09:00:00+00:00',
        })
        self.invoice.invalidate_recordset(['payment_state'])
        self.assertIn(self.invoice.payment_state, ('paid', 'in_payment'))

        partial_payload = {
            'id': payment_id,
            'status': 'paid',
            'method': 'creditcard',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'amountChargedBack': {'currency': self.currency.name, 'value': '25.00'},
        }
        self.sale_order._mollie_sync_payment_data(payment_id, partial_payload)
        msg_count_after_first = len(self.sale_order.message_ids)
        # Replay to verify no duplicate activity or duplicate chatter warning is created
        self.sale_order._mollie_sync_payment_data(payment_id, partial_payload)
        self.assertEqual(
            len(self.sale_order.message_ids),
            msg_count_after_first,
            "Replaying the same partial chargeback must not post duplicate chatter warnings",
        )

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        self.invoice.invalidate_recordset(['payment_state'])
        self.assertIn(self.invoice.payment_state, ('paid', 'in_payment'))
        self.assertTrue(self.sale_order.mollie_partial_chargeback)
        self.assertAlmostEqual(self.sale_order.mollie_charged_back_amount, 25.0, places=2)
        self.assertEqual(tx.mollie_chargeback_status, 'partial')

        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', self.invoice.id),
            ('summary', '=', f'Mollie Partial Chargeback: {payment_id}'),
        ])
        self.assertEqual(len(activities), 1, "Exactly one Finance activity must be created for a partial chargeback")
        self.assertEqual(activities.user_id, self.finance_user)

    # -------------------------------------------------------------------------
    # Test 5b: Legacy payment (Rabobank / Manual) is NOT auto-reversed; creates Finance activity
    # -------------------------------------------------------------------------
    def test_legacy_payment_not_auto_reversed_creates_finance_activity(self):
        """A chargeback on a pre-upgrade legacy payment (Rabobank journal / no renewal payment.transaction)
        must NOT be auto-cancelled or reversed; instead it updates order status and creates a Finance activity."""
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.finance_user_id', str(self.finance_user.id)
        )
        payment_id = 'tr_legacy_cb_001'
        self.sale_order.last_payment_id = payment_id

        # Ensure Rabobank journal has a Manual inbound payment method line
        rabo_line = self.rabo_journal.inbound_payment_method_line_ids[:1]
        if not rabo_line:
            manual_method = self.env['account.payment.method'].search([
                ('payment_type', '=', 'inbound'), ('code', '=', 'manual'),
            ], limit=1)
            rabo_line = self.env['account.payment.method.line'].create({
                'name': 'Manual Payment',
                'payment_method_id': manual_method.id,
                'journal_id': self.rabo_journal.id,
            })

        # Register a legacy payment directly on Rabobank (no payment.transaction)
        reg = self.env['account.payment.register'].with_company(self.company).with_context(
            active_model='account.move',
            active_ids=self.invoice.ids,
        ).sudo().create({
            'payment_date': fields.Date.today(),
            'amount': 100.0,
            'journal_id': self.rabo_journal.id,
            'payment_method_line_id': rabo_line.id,
        })
        legacy_payment = reg._create_payments()
        legacy_payment.sudo().write({'mollie_payment_id': payment_id})
        self.invoice.invalidate_recordset(['payment_state'])
        self.assertIn(self.invoice.payment_state, ('paid', 'in_payment'))

        # Trigger full chargeback
        cb_payload = {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'amountChargedBack': {'currency': self.currency.name, 'value': '100.00'},
        }
        self.sale_order._mollie_sync_payment_data(payment_id, cb_payload)
        msg_count_after_first = len(self.sale_order.message_ids)
        # Replay to verify idempotency of Finance activity AND no duplicate chatter warnings
        self.sale_order._mollie_sync_payment_data(payment_id, cb_payload)
        self.assertEqual(
            len(self.sale_order.message_ids),
            msg_count_after_first,
            "Replaying a legacy chargeback must not post duplicate chatter warnings",
        )

        legacy_payment.invalidate_recordset()
        self.assertNotIn(legacy_payment.state, ('cancel', 'canceled'), "Legacy Rabobank payment must NOT be auto-cancelled")
        self.assertFalse(legacy_payment.mollie_reversal_move_id, "Legacy Rabobank payment must NOT be auto-reversed")

        # Order status fields ARE updated
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'charged_back')
        self.assertFalse(self.sale_order.mollie_last_payment_paid)
        self.assertTrue(self.sale_order.mollie_last_payment_unpaid_since)

        # Finance activity created idempotently
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', self.invoice.id),
            ('summary', '=', f'Mollie Legacy Payment charged_back: {payment_id}'),
        ])
        self.assertEqual(len(activities), 1, "Exactly one Finance activity must be created for a legacy payment chargeback")
        self.assertEqual(activities.user_id, self.finance_user)

    # -------------------------------------------------------------------------
    # Test 5c: Live-charge safety guard blocks non-test keys outside production
    # -------------------------------------------------------------------------
    def test_safety_guard_blocks_live_key_outside_production(self):
        """Ensure live Mollie API keys can NEVER be used when provider is disabled/test
        or database.is_neutralized / require_test_key is enabled."""
        if 'mollie_api_key' not in self.mollie_provider._fields:
            return

        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('database.is_neutralized', 'False')
        ICP.set_param('mollie_recurring_payments.require_test_key', 'False')

        # 1. Disabled provider -> always blocked for charges even with test_ key
        self.mollie_provider.write({'state': 'disabled', 'mollie_api_key': 'test_abc123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(self.mollie_provider, for_charge=True)
        self.assertIsNone(key)
        self.assertIn('disabled', (reason or '').lower())

        # 2. Test mode + live_ key -> BLOCKED
        self.mollie_provider.write({'state': 'test', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(self.mollie_provider, for_charge=True)
        self.assertIsNone(key)
        self.assertIn("test_", reason or '')

        # 3. Test mode + test_ key -> ALLOWED
        self.mollie_provider.write({'state': 'test', 'mollie_api_key': 'test_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(self.mollie_provider, for_charge=True)
        self.assertEqual(key, 'test_secret123')
        self.assertIsNone(reason)

        # 4. Enabled provider + database.is_neutralized=True + live_ key -> BLOCKED
        ICP.set_param('database.is_neutralized', 'True')
        self.mollie_provider.write({'state': 'enabled', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(self.mollie_provider, for_charge=True)
        self.assertIsNone(key)

        # 5. Enabled provider + database.is_neutralized=True + test_ key -> ALLOWED
        self.mollie_provider.write({'state': 'enabled', 'mollie_api_key': 'test_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(self.mollie_provider, for_charge=True)
        self.assertEqual(key, 'test_secret123')

        # 6. Enabled provider + require_test_key=True + live_ key -> BLOCKED
        ICP.set_param('database.is_neutralized', 'False')
        ICP.set_param('mollie_recurring_payments.require_test_key', 'True')
        self.mollie_provider.write({'state': 'enabled', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(self.mollie_provider, for_charge=True)
        self.assertIsNone(key)

        # 7. Production (enabled, not neutralized, require_test_key=False) + live_ key -> ALLOWED
        ICP.set_param('mollie_recurring_payments.require_test_key', 'False')
        self.mollie_provider.write({'state': 'enabled', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(self.mollie_provider, for_charge=True)
        self.assertEqual(key, 'live_secret123')
        self.assertIsNone(reason)

    # -------------------------------------------------------------------------
    # Test 6: Duplicate webhooks / polls are strictly idempotent
    # -------------------------------------------------------------------------
    def test_duplicate_webhook_is_idempotent(self):
        """Calling sync multiple times for the same tr_ id must never create duplicate transactions or payments."""
        payment_id = 'tr_dup_001'
        self.sale_order.last_payment_id = payment_id

        paid_payload = {
            'id': payment_id,
            'status': 'paid',
            'method': 'ideal',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'paidAt': '2026-12-01T12:00:00+00:00',
        }
        self.sale_order._mollie_sync_payment_data(payment_id, paid_payload)
        self.sale_order._mollie_sync_payment_data(payment_id, paid_payload)
        self.sale_order._process_mollie_payment_success(payment_id, 100.0)

        txs = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)])
        payments = self.env['account.payment'].search([('mollie_payment_id', '=', payment_id)])
        self.assertEqual(len(txs), 1, "Duplicate webhooks must not create duplicate payment.transaction records")
        self.assertEqual(len(payments), 1, "Duplicate webhooks must not create duplicate account.payment records")

    # -------------------------------------------------------------------------
    # Test 7: Reversal failure does NOT advance status (allows retry)
    # -------------------------------------------------------------------------
    def test_reversal_failure_preserves_status_for_retry(self):
        """If payment reversal raises an exception, mollie_last_payment_status stays 'paid' so cron retries."""
        payment_id = 'tr_rev_fail_001'
        self.sale_order.last_payment_id = payment_id
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        })
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'paid')

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{}'
        mock_resp.json.return_value = {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'amountChargedBack': {'currency': self.currency.name, 'value': '100.00'},
        }

        with patch.object(type(self.sale_order), '_mollie_api_request', return_value=mock_resp), \
             patch.object(type(self.sale_order), '_mollie_reverse_or_cancel_payment', side_effect=UserError("Period locked")):
            ok = self.sale_order._mollie_fetch_and_sync_payment(payment_id)

        self.assertFalse(ok)
        self.sale_order.invalidate_recordset()
        self.assertEqual(
            self.sale_order.mollie_last_payment_status,
            'paid',
            "Status must NOT be updated to charged_back when reversal failed, so future polls retry",
        )
        # Finance activity must be scheduled when sync/reversal fails in background
        fail_activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.sale_order.id),
            ('summary', '=', f'Mollie Sync/Reversal Failed: {payment_id}'),
        ])
        self.assertEqual(len(fail_activities), 1)

        # Interactive button click (single order) must surface UserError instead of swallowing silently
        with patch.object(type(self.sale_order), '_mollie_api_request', return_value=mock_resp), \
             patch.object(type(self.sale_order), '_mollie_reverse_or_cancel_payment', side_effect=UserError("Period locked")):
            with self.assertRaises(UserError):
                self.sale_order.action_refresh_last_mollie_payment_status()

    def test_expired_payment_records_cancelled_transaction(self):
        """An expired Mollie payment creates a cancelled payment.transaction linked to the invoice (Issue 9)."""
        payment_id = 'tr_expired_001'
        self.sale_order.last_payment_id = payment_id
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'expired',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        })
        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        self.assertTrue(tx, "Expired payment must still leave a cancelled payment.transaction audit record")
        self.assertEqual(tx.state, 'cancel')
        self.assertIn(self.invoice, tx.invoice_ids)
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'expired')
        self.assertFalse(self.sale_order.mollie_last_payment_paid)

    # -------------------------------------------------------------------------
    # Test 8: Cron 105 domains (no endless 5-min polling; 60-day daily chargeback window)
    # -------------------------------------------------------------------------
    def test_cron_105_domains_respect_24h_cooldown_and_60d_window(self):
        """Paid transactions checked recently are excluded; paid transactions unchecked for >24h
        within 60 days are included; paid transactions older than 60 days are excluded."""
        payment_id = 'tr_cron_domain_001'
        self.sale_order.last_payment_id = payment_id
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'ideal',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        })
        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        now = fields.Datetime.now()

        # Just checked -> must NOT appear in fast poll or 24h chargeback poll
        fast_orders = self.env['sale.order'].search(self.env['sale.order']._mollie_subscription_status_refresh_domain())
        self.assertNotIn(self.sale_order, fast_orders)

        cb_txs_now = self.env['payment.transaction'].search(
            self.env['sale.order']._mollie_paid_tx_chargeback_domain(now=now)
        )
        self.assertNotIn(tx, cb_txs_now)

        # Checked 25 hours ago, paid 10 days ago -> MUST appear in chargeback poll
        tx.sudo().write({
            'mollie_paid_at': now - datetime.timedelta(days=10),
            'mollie_last_checked_at': now - datetime.timedelta(hours=25),
        })
        cb_txs_due = self.env['payment.transaction'].search(
            self.env['sale.order']._mollie_paid_tx_chargeback_domain(now=now)
        )
        self.assertIn(tx, cb_txs_due)

        # Paid 65 days ago -> outside 60-day window -> MUST NOT appear
        tx.sudo().write({
            'mollie_paid_at': now - datetime.timedelta(days=65),
            'mollie_last_checked_at': now - datetime.timedelta(hours=25),
        })
        cb_txs_expired = self.env['payment.transaction'].search(
            self.env['sale.order']._mollie_paid_tx_chargeback_domain(now=now)
        )
        self.assertNotIn(tx, cb_txs_expired)

    # -------------------------------------------------------------------------
    # Test 9: Safety guards & webhook URL builder
    # -------------------------------------------------------------------------
    def test_is_subscription_charge_blocked(self):
        """Test subscription safety checks preventing churned/paused orders from charging."""
        self.assertFalse(self.sale_order._is_subscription_charge_blocked())

        if 'is_paused' in self.sale_order._fields:
            self.sale_order.is_paused = True
            self.assertTrue(self.sale_order._is_subscription_charge_blocked())
            self.sale_order.is_paused = False

        if 'subscription_state' in self.sale_order._fields:
            self.sale_order.subscription_state = '4_paused'
            self.assertTrue(self.sale_order._is_subscription_charge_blocked())
            self.sale_order.subscription_state = '6_churn'
            self.assertTrue(self.sale_order._is_subscription_charge_blocked())

    def test_mollie_subscription_base_domain_and_webhook_url(self):
        """Test base domain and public vs localhost webhookUrl building."""
        domain = self.env['sale.order']._mollie_subscription_base_domain()
        self.assertIsInstance(domain, list)
        self.assertIn(('partner_id.mollie_mandate_status', '=', 'valid'), domain)

        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('web.base.url', 'https://staging.moyeecoffee.com/')
        self.assertEqual(
            self.sale_order._get_mollie_webhook_url(),
            'https://staging.moyeecoffee.com/mollie/subscription/webhook',
        )
        ICP.set_param('web.base.url', 'http://localhost:8069')
        self.assertFalse(self.sale_order._get_mollie_webhook_url())

    # -------------------------------------------------------------------------
    # Test 10: Daily customer mandate sync cron & detail parsing
    # -------------------------------------------------------------------------
    def test_daily_mandate_sync_cron_saves_customer_mandate_details(self):
        """Daily cron fetches Mollie customer & mandate details (SEPA + card) and saves them on res.partner."""
        if 'mollie_api_key' not in self.mollie_provider._fields:
            return

        # Create a second partner missing mollie_customer_id (with active subscription) to test discovery
        new_partner = self.env['res.partner'].create({
            'name': 'Missing Cust Partner',
            'email': 'discover_me@example.com',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
        })
        sub_order_vals = {
            'partner_id': new_partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1.0,
                'price_unit': 50.0,
            })],
        }
        if self.plan and 'plan_id' in self.env['sale.order']._fields:
            sub_order_vals['plan_id'] = self.plan.id
        sub_order = self.env['sale.order'].create(sub_order_vals)
        with patch.object(type(self.partner), 'action_fetch_mollie_mandate'):
            sub_order.action_confirm()

        def _fake_get(partner_self, url, headers, timeout=15, max_retries=3):
            resp = MagicMock()
            resp.status_code = 200
            resp.content = b'{}'
            if url.startswith('https://api.mollie.com/v2/customers?'):
                resp.json.return_value = {
                    '_embedded': {
                        'customers': [{
                            'id': 'cst_discovered_999',
                            'email': 'discover_me@example.com',
                            'metadata': {'odoo_partner_id': new_partner.id},
                        }]
                    },
                    '_links': {},
                }
            elif 'cst_test_001/mandates' in url:
                resp.json.return_value = {
                    '_embedded': {
                        'mandates': [{
                            'id': 'mdt_sepa_valid_01',
                            'status': 'valid',
                            'method': 'directdebit',
                            'mandateReference': 'MOYEE-MD-001',
                            'signatureDate': '2026-11-15',
                            'createdAt': '2026-11-15T10:00:00+00:00',
                            'details': {
                                'consumerName': 'Jan Jansen',
                                'consumerAccount': 'NL55INGB0000000000',
                                'consumerBic': 'INGBNL2A',
                            },
                        }]
                    }
                }
            elif 'cst_discovered_999/mandates' in url:
                resp.json.return_value = {
                    '_embedded': {
                        'mandates': [{
                            'id': 'mdt_card_valid_02',
                            'status': 'valid',
                            'method': 'creditcard',
                            'createdAt': '2026-11-20T12:00:00+00:00',
                            'details': {
                                'cardHolder': 'Alice Coffee',
                                'cardNumber': '6787',
                                'cardLabel': 'Mastercard',
                                'cardExpiryDate': '2029-05-31',
                            },
                        }]
                    }
                }
            else:
                resp.json.return_value = {'_embedded': {'mandates': []}}
            return resp

        with patch.object(type(self.partner), '_mollie_partner_api_get', _fake_get):
            ok = self.env['res.partner'].cron_sync_mollie_customer_mandates()

        self.assertTrue(ok)
        self.partner.invalidate_recordset()
        new_partner.invalidate_recordset()

        # Verify SEPA mandate details saved on self.partner
        self.assertEqual(self.partner.mollie_mandate_id, 'mdt_sepa_valid_01')
        self.assertEqual(self.partner.mollie_mandate_status, 'valid')
        self.assertEqual(self.partner.mollie_mandate_method, 'directdebit')
        self.assertEqual(self.partner.mollie_mandate_holder, 'Jan Jansen')
        self.assertEqual(self.partner.mollie_mandate_account, 'NL55INGB0000000000')
        self.assertEqual(self.partner.mollie_mandate_bic, 'INGBNL2A')
        self.assertEqual(self.partner.mollie_mandate_reference, 'MOYEE-MD-001')
        self.assertEqual(str(self.partner.mollie_mandate_signature_date), '2026-11-15')
        self.assertTrue(self.partner.mollie_mandate_synced_at)

        # Verify discovered customer & card mandate details saved on new_partner
        self.assertEqual(new_partner.mollie_customer_id, 'cst_discovered_999')
        self.assertEqual(new_partner.mollie_mandate_id, 'mdt_card_valid_02')
        self.assertEqual(new_partner.mollie_mandate_status, 'valid')
        self.assertEqual(new_partner.mollie_mandate_method, 'creditcard')
        self.assertEqual(new_partner.mollie_mandate_holder, 'Alice Coffee')
        self.assertEqual(new_partner.mollie_mandate_account, '**** 6787 (Mastercard)')
        self.assertEqual(new_partner.mollie_mandate_card_expiry, '2029-05-31')
        self.assertTrue(new_partner.mollie_mandate_synced_at)

    # -------------------------------------------------------------------------
    # Test 11: Bug 2c — Webhook returns HTTP 500 + creates Finance activity + preserves status
    # -------------------------------------------------------------------------
    def test_webhook_failure_returns_http_500_and_creates_finance_activity(self):
        """When _mollie_sync_payment_data raises during /mollie/subscription/webhook:
        - Controller returns HTTP 500 so Mollie retries automatically,
        - Inner savepoint rolls back so mollie_last_payment_status stays unchanged ('paid'),
        - Exactly 1 Finance mail.activity ('Mollie Sync/Reversal Failed: tr_...') is created,
        - Error note is posted in order chatter."""
        from odoo.addons.mollie_recurring_payments.controllers.main import MollieRecurringController

        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.finance_user_id', str(self.finance_user.id)
        )
        payment_id = 'tr_webhook_500_001'
        self.sale_order.last_payment_id = payment_id
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
        })
        self.assertEqual(self.sale_order.mollie_last_payment_status, 'paid')

        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 200
        mock_get_resp.content = b'{}'
        mock_get_resp.json.return_value = {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'amountChargedBack': {'currency': self.currency.name, 'value': '100.00'},
            'metadata': {'order_id': self.sale_order.id},
        }

        fake_request = MagicMock()
        fake_request.env = self.env

        def _make_response(body, status=200):
            r = MagicMock()
            r.data = body
            r.status_code = status
            return r

        fake_request.make_response.side_effect = _make_response

        controller = MollieRecurringController()
        with patch('odoo.addons.mollie_recurring_payments.controllers.main.request', fake_request), \
             patch('odoo.addons.mollie_recurring_payments.controllers.main.requests.get', return_value=mock_get_resp), \
             patch.object(type(self.sale_order), '_mollie_sync_payment_data', side_effect=UserError("Period hard locked")):
            response = controller.handle_subscription_webhook(id=payment_id)

        self.assertEqual(response.status_code, 500, "Webhook must return HTTP 500 on sync/reversal failure so Mollie retries")
        self.sale_order.invalidate_recordset()
        self.assertEqual(
            self.sale_order.mollie_last_payment_status,
            'paid',
            "mollie_last_payment_status must stay unchanged when sync rolls back",
        )
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.sale_order.id),
            ('summary', '=', f'Mollie Sync/Reversal Failed: {payment_id}'),
        ])
        self.assertEqual(len(activities), 1, "Finance activity must be created on webhook processing failure")
        self.assertEqual(activities.user_id, self.finance_user)

    # -------------------------------------------------------------------------
    # Test 12: Issue 11 — Second renewal on same date alerts Finance instead of silent skip
    # -------------------------------------------------------------------------
    def test_same_day_second_renewal_alerts_finance_instead_of_silent_skip(self):
        """If an order already charged today is renewed a second time on the same day,
        no duplicate Mollie charge is sent AND Finance gets a chatter warning + mail.activity."""
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.finance_user_id', str(self.finance_user.id)
        )
        today = fields.Date.today()
        first_payment_id = 'tr_first_today_001'

        # Mark order as already charged & paid today, with next_invoice_date reset to today
        order_vals = {
            'last_payment_id': first_payment_id,
            'mollie_last_payment_status': 'paid',
            'mollie_last_payment_paid': True,
            'mollie_last_charged_date': today,
        }
        if 'next_invoice_date' in self.sale_order._fields:
            order_vals['next_invoice_date'] = today
        self.sale_order.sudo().write(order_vals)

        # Create a second renewal invoice inside a mocked super()._cron_recurring_create_invoice()
        created_second = {}

        def _fake_super_cron(model_self):
            inv2 = self.env['account.move'].create({
                'move_type': 'out_invoice',
                'partner_id': self.partner.id,
                'company_id': self.company.id,
                'invoice_line_ids': [(0, 0, {
                    'product_id': self.product.id,
                    'name': 'Second same-day renewal',
                    'quantity': 1.0,
                    'price_unit': 100.0,
                    'account_id': self.income_account.id,
                    'sale_line_ids': [(4, self.sale_order.order_line[:1].id)],
                })],
            })
            inv2.action_post()
            created_second['inv'] = inv2
            return True

        from odoo.addons.mollie_recurring_payments.models.sale_order import SaleOrder as MollieSaleOrder
        mro = type(self.sale_order).__mro__
        mollie_idx = mro.index(MollieSaleOrder)
        parent_cls = next(
            (cls for cls in mro[mollie_idx + 1:] if '_cron_recurring_create_invoice' in cls.__dict__),
            mro[mollie_idx + 1],
        )
        with patch.object(type(self.sale_order), '_mollie_api_request') as mock_api, \
             patch.object(parent_cls, '_cron_recurring_create_invoice', _fake_super_cron, create=True):
            # Scope search to self.sale_order only
            with patch.object(type(self.sale_order), '_mollie_subscription_base_domain', return_value=[('id', '=', self.sale_order.id)]):
                self.env['sale.order']._cron_recurring_create_invoice()

        mock_api.assert_not_called()
        inv2 = created_second['inv']
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv2.id),
            ('summary', '=', f'Mollie Renewal Charge Skipped (Same-Day Duplicate): {inv2.name}'),
        ])
        self.assertEqual(len(activities), 1, "Finance activity must be created when same-day duplicate renewal creates an uncharged invoice")
        self.assertEqual(activities.user_id, self.finance_user)
        self.assertTrue(
            any('same-day duplicate guard' in str(m.body or '').lower() for m in self.sale_order.message_ids),
            "Chatter warning must be posted on the subscription order",
        )
        self.assertTrue(
            any('same-day duplicate guard' in str(m.body or '').lower() for m in inv2.message_ids),
            "Chatter warning must be posted on the second renewal invoice",
        )
