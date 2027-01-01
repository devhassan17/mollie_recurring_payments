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

        # Ensure self.bank_account is distinct from self.mollie_outstanding_account for mismatch tests
        if bank_account == self.mollie_outstanding_account:
            other_bank = Account.search(
                [('account_type', 'in', ('asset_cash', 'asset_current')), ('id', '!=', self.mollie_outstanding_account.id)] + acc_company_domain,
                limit=1,
            )
            if not other_bank:
                other_bank = Account.create({
                    'name': 'Test Bank Account Separate',
                    'code': 'BNKTST98',
                    'account_type': 'asset_cash',
                    **acc_company_vals,
                })
            bank_account = other_bank
        self.bank_account = bank_account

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
                'default_account_id': self.bank_account.id,
            })
        elif not self.rabo_journal.default_account_id:
            self.rabo_journal.default_account_id = self.bank_account.id

        # 5. Dedicated Mollie Payments journal with a unique code (never collides with existing MOLLI journal)
        # Default account is set to the same account as the Mollie payment method line's payment_account_id
        # so Odoo 18 marks Mollie payments as is_matched=True / state='paid' and invoices as payment_state='paid'.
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
            'default_account_id': self.mollie_outstanding_account.id,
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

        # Invoice must reach exactly 'paid' (not stop at 'in_payment')
        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(self.invoice.payment_state, 'paid')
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
        self.assertTrue(payment.is_matched, "Payment must have is_matched=True when journal default account matches outstanding account")
        self.assertEqual(payment.state, 'paid', "Payment state must reach 'paid'")
        self.assertTrue(payment.move_id, "Payment must have a journal entry")
        self.assertEqual(payment.move_id.state, 'posted', "Payment journal entry must be posted")
        outstanding_lines = payment.move_id.line_ids.filtered(
            lambda l: l.account_id == self.mollie_outstanding_account
        )
        self.assertTrue(outstanding_lines, "Posted journal entry must have a line on the Mollie outstanding account")
        self.assertAlmostEqual(sum(outstanding_lines.mapped('debit')), 100.0, places=2)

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
        self.assertTrue(tx.payment_id.is_matched)
        self.assertEqual(tx.payment_id.state, 'paid')
        self.assertTrue(tx.payment_id.move_id and tx.payment_id.move_id.state == 'posted')
        outstanding_lines = tx.payment_id.move_id.line_ids.filtered(
            lambda l: l.account_id == self.mollie_outstanding_account
        )
        self.assertAlmostEqual(sum(outstanding_lines.mapped('debit')), 100.0, places=2)
        self.assertEqual(self.invoice.payment_state, 'paid')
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
        self.assertEqual(self.invoice.payment_state, 'paid')

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        payment = tx.payment_id
        self.assertTrue(payment)
        self.assertTrue(payment.is_matched)
        self.assertEqual(payment.state, 'paid')
        self.assertTrue(payment.move_id and payment.move_id.state == 'posted')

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
        self.assertEqual(self.invoice.payment_state, 'paid')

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
        self.assertEqual(self.invoice.payment_state, 'paid')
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
        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertIn(legacy_payment.state, ('in_process', 'paid'))
        self.assertAlmostEqual(self.invoice.amount_residual, 0.0, places=2)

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

        # Use dedicated fresh providers so we never transition the existing staging provider
        # to 'disabled' (which triggers payment.provider token deactivation & cr.commit in tests).
        disabled_provider = self.env['payment.provider'].create({
            'name': 'Mollie Disabled Guard Test',
            'code': 'mollie',
            'state': 'disabled',
            'company_id': self.company.id,
            'mollie_api_key': 'test_abc123',
        })
        guard_provider = self.env['payment.provider'].create({
            'name': 'Mollie Active Guard Test',
            'code': 'mollie',
            'state': 'test',
            'company_id': self.company.id,
            'mollie_api_key': 'test_init123',
        })

        # 1. Disabled provider -> always blocked for charges even with test_ key
        key, reason = self.sale_order._mollie_get_safe_api_key(disabled_provider, for_charge=True)
        self.assertIsNone(key)
        self.assertIn('disabled', (reason or '').lower())

        # 2. Test mode + live_ key -> BLOCKED
        guard_provider.write({'state': 'test', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(guard_provider, for_charge=True)
        self.assertIsNone(key)
        self.assertIn("test_", reason or '')

        # 3. Test mode + test_ key -> ALLOWED
        guard_provider.write({'state': 'test', 'mollie_api_key': 'test_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(guard_provider, for_charge=True)
        self.assertEqual(key, 'test_secret123')
        self.assertIsNone(reason)

        # 4. Enabled provider + database.is_neutralized=True + live_ key -> BLOCKED
        ICP.set_param('database.is_neutralized', 'True')
        guard_provider.write({'state': 'enabled', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(guard_provider, for_charge=True)
        self.assertIsNone(key)

        # 5. Enabled provider + database.is_neutralized=True + test_ key -> ALLOWED
        guard_provider.write({'state': 'enabled', 'mollie_api_key': 'test_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(guard_provider, for_charge=True)
        self.assertEqual(key, 'test_secret123')

        # 6. Enabled provider + require_test_key=True + live_ key -> BLOCKED
        ICP.set_param('database.is_neutralized', 'False')
        ICP.set_param('mollie_recurring_payments.require_test_key', 'True')
        guard_provider.write({'state': 'enabled', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(guard_provider, for_charge=True)
        self.assertIsNone(key)

        # 7. Production (enabled, not neutralized, require_test_key=False) + live_ key -> ALLOWED
        ICP.set_param('mollie_recurring_payments.require_test_key', 'False')
        guard_provider.write({'state': 'enabled', 'mollie_api_key': 'live_secret123'})
        key, reason = self.sale_order._mollie_get_safe_api_key(guard_provider, for_charge=True)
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
        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(self.invoice.payment_state, 'paid')
        self.assertTrue(payments.is_matched)
        self.assertEqual(payments.state, 'paid')
        self.assertTrue(payments.move_id and payments.move_id.state == 'posted')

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

        from odoo.http import Response
        fake_request = MagicMock()
        fake_request.env = self.env
        fake_request.make_response.side_effect = lambda body, status=200: Response(body, status=status)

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

    # -------------------------------------------------------------------------
    # Test 13 (Task 1 & Task 2): Mismatched accounts -> in_payment + warning
    # -------------------------------------------------------------------------
    def test_mismatched_journal_accounts_leave_in_payment_and_warn(self):
        """When Mollie journal default_account_id differs from the Mollie method line's
        payment_account_id:
        - Task 1 setup check returns ok=False and surfaces a warning on res.config.settings,
        - Payment processing is NOT blocked (even if the setup check itself raises),
        - When the Accounting app (account_accountant) is installed, the invoice stays 'in_payment'
          and payment.is_matched is False."""
        # Clean setup first -> no warning
        ok_check = self.mollie_provider._mollie_check_journal_account_setup(log_warning=False)
        self.assertTrue(ok_check['ok'])
        self.assertFalse(ok_check['warning'])
        settings_ok = self.env['res.config.settings'].with_company(self.company).create({
            'mollie_recurring_company_id': self.company.id,
        })
        self.assertFalse(settings_ok.mollie_journal_setup_warning)

        # Introduce mismatch: journal default account != method line payment_account_id
        self.mollie_journal.default_account_id = self.bank_account.id
        mismatch_check = self.mollie_provider._mollie_check_journal_account_setup(log_warning=True)
        self.assertFalse(mismatch_check['ok'])
        self.assertTrue(mismatch_check['warning'])
        self.assertIn('in_payment', mismatch_check['warning'])

        settings_warn = self.env['res.config.settings'].with_company(self.company).create({
            'mollie_recurring_company_id': self.company.id,
        })
        self.assertTrue(
            settings_warn.mollie_journal_setup_warning,
            "Settings page must display a warning when journal default account differs from method line account",
        )

        # Empty payment_account_id must also trigger warning
        self.mollie_method_line.payment_account_id = False
        empty_check = self.mollie_provider._mollie_check_journal_account_setup(log_warning=False)
        self.assertFalse(empty_check['ok'])
        self.assertTrue(empty_check['warning'])
        # Restore outstanding account on method line (keeping mismatch against journal default_account_id)
        self.mollie_method_line.payment_account_id = self.mollie_outstanding_account.id

        # Payment must STILL succeed (never blocked by warning)
        payment_id = 'tr_mismatch_001'
        self.sale_order.last_payment_id = payment_id
        self.sale_order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'ideal',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'paidAt': '2026-12-05T10:00:00+00:00',
        })

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        payment = tx.payment_id
        self.assertTrue(payment)
        self.assertEqual(payment.move_id.state, 'posted')
        self.invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertAlmostEqual(self.invoice.amount_residual, 0.0, places=2)

        accounting_installed = bool(self.env['ir.module.module'].sudo().search_count([
            ('name', '=', 'account_accountant'),
            ('state', '=', 'installed'),
        ]))
        if accounting_installed:
            self.assertFalse(payment.is_matched)
            self.assertEqual(self.invoice.payment_state, 'in_payment')

        # Even if _mollie_check_journal_account_setup raises unexpectedly, payment must NOT roll back
        self.mollie_journal.default_account_id = self.mollie_outstanding_account.id
        order2, inv2 = self._create_order_and_invoice()
        pid2 = 'tr_check_boom_001'
        order2.last_payment_id = pid2
        with patch.object(type(self.mollie_provider), '_mollie_check_journal_account_setup', side_effect=RuntimeError("Boom")):
            order2._mollie_sync_payment_data(pid2, {
                'id': pid2,
                'status': 'paid',
                'method': 'ideal',
                'amount': {'currency': self.currency.name, 'value': '100.00'},
            })
        inv2.invalidate_recordset(['payment_state'])
        self.assertEqual(inv2.payment_state, 'paid')

    # -------------------------------------------------------------------------
    # Test 14 (Task 3): Hourly webshop check, signature dedup & non-blocking queue
    # -------------------------------------------------------------------------
    def test_webshop_hourly_check_signature_dedup_and_queue_rotation(self):
        """Verify Task 3 webshop monitoring cron:
        - Shipped hourly with active=False,
        - Checks non-subscription Mollie 'done' transactions within 60 days (<=1/24h),
        - Creates 1 Finance activity per distinct (status, refunded, charged_back) signature,
          so a chargeback after a refund creates a new alert while repeats do not duplicate,
        - Never reverses payments automatically,
        - Failed API calls do NOT update mollie_last_checked_at and do NOT block the queue."""
        cron = self.env.ref('mollie_recurring_payments.cron_mollie_check_webshop_payments', raise_if_not_found=False)
        self.assertTrue(cron)
        self.assertFalse(cron.active, "Webshop monitoring cron must ship with active=False")
        self.assertEqual(cron.interval_number, 1)
        self.assertEqual(cron.interval_type, 'hours')

        Tx = self.env['payment.transaction'].sudo()
        pm = self.mollie_provider.payment_method_ids[:1] or self.env['payment.method'].sudo().search([], limit=1)
        now = fields.Datetime.now()

        # Create 3 non-subscription webshop transactions (mollie_subscription_order_id = False)
        def _make_webshop_tx(ref, pid, inv, paid_days_ago=5):
            tx = Tx.with_company(self.company).create({
                'provider_id': self.mollie_provider.id,
                'payment_method_id': pm.id,
                'reference': ref,
                'provider_reference': pid,
                'amount': 100.0,
                'currency_id': self.currency.id,
                'partner_id': self.partner.id,
                'operation': 'online_redirect',
                'invoice_ids': [(6, 0, inv.ids)],
                'mollie_paid_at': now - datetime.timedelta(days=paid_days_ago),
            })
            tx._set_done()
            return tx

        _o1, inv_fail = self._create_order_and_invoice()
        _o2, inv_ok = self._create_order_and_invoice()
        _o3, inv_old = self._create_order_and_invoice()

        tx_fail = _make_webshop_tx('WEB-FAIL-01', 'tr_web_fail_01', inv_fail, paid_days_ago=5)
        tx_ok = _make_webshop_tx('WEB-OK-01', 'tr_web_ok_01', inv_ok, paid_days_ago=3)
        tx_old = _make_webshop_tx('WEB-OLD-01', 'tr_web_old_01', inv_old, paid_days_ago=65)
        test_tx_ids = [tx_fail.id, tx_ok.id, tx_old.id]

        orig_domain_fn = type(Tx)._mollie_webshop_check_domain

        def _scoped_webshop_domain(model_self, now=None):
            return orig_domain_fn(model_self, now=now) + [('id', 'in', test_tx_ids)]

        # >60 days old must be excluded by the real domain
        domain = Tx._mollie_webshop_check_domain(now=now)
        eligible = Tx.search(domain + [('id', 'in', test_tx_ids)])
        self.assertIn(tx_fail, eligible)
        self.assertIn(tx_ok, eligible)
        self.assertNotIn(tx_old, eligible)

        # Run 1: tx_fail hits HTTP 500, tx_ok returns paid with refund 20.00
        def _fake_api_run1(model_self, method, url, **kwargs):
            resp = MagicMock()
            if 'tr_web_fail_01' in url:
                resp.status_code = 500
                resp.content = b'Server error'
                resp.text = 'Server error'
                return resp
            resp.status_code = 200
            resp.content = b'{}'
            resp.json.return_value = {
                'id': 'tr_web_ok_01',
                'status': 'paid',
                'amount': {'currency': self.currency.name, 'value': '100.00'},
                'amountRefunded': {'currency': self.currency.name, 'value': '20.00'},
            }
            return resp

        with patch.object(type(Tx), '_mollie_webshop_check_domain', _scoped_webshop_domain), \
             patch.object(type(self.sale_order), '_mollie_api_request', _fake_api_run1):
            Tx.cron_check_mollie_webshop_payments(batch_limit=100)

        tx_fail.invalidate_recordset()
        tx_ok.invalidate_recordset()
        # Failed API call: mollie_last_checked_at stays False, attempt timestamp recorded
        self.assertFalse(tx_fail.mollie_last_checked_at)
        self.assertTrue(tx_fail.mollie_last_check_attempt_at)
        # Refunded webshop tx: checked_at set, signature saved, 1 Finance activity created, tx still 'done'
        self.assertTrue(tx_ok.mollie_last_checked_at)
        self.assertEqual(tx_ok.state, 'done')
        self.assertEqual(tx_ok.mollie_webshop_alert_signature, 'paid|ref:20.00|cb:0.00')
        acts_ok = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv_ok.id),
        ])
        self.assertEqual(len(acts_ok), 1)
        self.assertEqual(acts_ok.user_id, self.finance_user)

        # Queue rotation test: add a brand-new never-attempted tx; batch_limit=1 must pick the
        # never-attempted tx BEFORE the previously-failed tx_fail!
        _o4, inv_new = self._create_order_and_invoice()
        tx_new = _make_webshop_tx('WEB-NEW-01', 'tr_web_new_01', inv_new, paid_days_ago=1)
        test_tx_ids.append(tx_new.id)
        with patch.object(type(Tx), '_mollie_webshop_check_domain', _scoped_webshop_domain):
            next_batch = Tx._mollie_webshop_select_batch(batch_limit=1, now=now)
        self.assertEqual(next_batch, tx_new, "Failed API call must not block never-attempted transactions in queue")

        # Run 2 (25 hours later): tx_ok still has same refund 20.00 -> NO duplicate activity!
        tx_ok.sudo().write({'mollie_last_checked_at': now - datetime.timedelta(hours=25)})
        tx_ok._mollie_process_webshop_payment_payload({
            'id': 'tr_web_ok_01',
            'status': 'paid',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'amountRefunded': {'currency': self.currency.name, 'value': '20.00'},
        })
        acts_ok_after_repeat = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv_ok.id),
        ])
        self.assertEqual(len(acts_ok_after_repeat), 1, "Unchanged problem signature must not duplicate Finance activity")

        # Run 3: chargeback 80.00 occurs AFTER refund 20.00 -> signature changes -> NEW Finance activity created!
        tx_ok._mollie_process_webshop_payment_payload({
            'id': 'tr_web_ok_01',
            'status': 'paid',
            'amount': {'currency': self.currency.name, 'value': '100.00'},
            'amountRefunded': {'currency': self.currency.name, 'value': '20.00'},
            'amountChargedBack': {'currency': self.currency.name, 'value': '80.00'},
        })
        tx_ok.invalidate_recordset()
        self.assertEqual(tx_ok.mollie_webshop_alert_signature, 'paid|ref:20.00|cb:80.00')
        acts_ok_after_cb = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', inv_ok.id),
        ])
        self.assertEqual(len(acts_ok_after_cb), 2, "Chargeback after refund must create a new Finance activity")

    # -------------------------------------------------------------------------
    # Test 15 (Task 4): Backlog dry-run report, ID coverage, duplicates, retry, CSV
    # -------------------------------------------------------------------------
    def test_backlog_report_id_coverage_classification_duplicates_retry_and_csv(self):
        """Verify Task 4 dry-run backlog report:
        - Resume cron ships with active=False and only processes explicitly started reports,
        - Zero-API ID coverage check reports per-journal source counts,
        - Resolves ID from payment.mollie_payment_id -> tx -> memo -> single reconciled invoice (never >1),
        - DB-wide duplicate Mollie ID across any journal classifies all as MANUAL_REVIEW ('duplicate Mollie ID'),
        - Blocked API key stops run cleanly without marking payments MANUAL_REVIEW,
        - API errors can be retried in-place without rerunning the full report,
        - Detail CSV has strictly 12 columns; summary CSV splits totals by currency,
        - Zero mutations to payments, invoices, or moves."""
        import csv
        import io

        resume_cron = self.env.ref('mollie_recurring_payments.cron_mollie_resume_backlog_reports', raise_if_not_found=False)
        self.assertTrue(resume_cron)
        self.assertFalse(resume_cron.active, "Backlog resume cron must ship with active=False")

        # Put Mollie test journal into mismatched-account mode and create an isolated Rabobank-style
        # test journal (avoids scanning thousands of pre-existing staging Rabobank payments).
        self.mollie_journal.default_account_id = self.bank_account.id
        rabo_code = 'TRBK'
        ridx = 1
        while self.env['account.journal'].search_count([
            ('code', '=', rabo_code), ('company_id', '=', self.company.id)
        ]):
            ridx += 1
            rabo_code = f'TR{ridx}'
        rabo_test_journal = self.env['account.journal'].create({
            'name': 'Rabobank Backlog Test',
            'type': 'bank',
            'code': rabo_code,
            'sequence': 51,
            'company_id': self.company.id,
            'default_account_id': self.bank_account.id,
        })
        rabo_line = rabo_test_journal.inbound_payment_method_line_ids[:1]
        if not rabo_line:
            manual_method = self.env['account.payment.method'].search([
                ('payment_type', '=', 'inbound'), ('code', '=', 'manual'),
            ], limit=1)
            rabo_line = self.env['account.payment.method.line'].create({
                'name': 'Manual Payment',
                'payment_method_id': manual_method.id,
                'journal_id': rabo_test_journal.id,
            })
        rabo_line.payment_account_id = self.mollie_outstanding_account.id

        def _create_open_payment(journal, method_line, amount=100.0, mollie_id=False, memo=False, invoices=None):
            if invoices:
                reg = self.env['account.payment.register'].with_company(self.company).with_context(
                    active_model='account.move',
                    active_ids=invoices.ids,
                ).sudo().create({
                    'payment_date': fields.Date.today(),
                    'amount': amount,
                    'journal_id': journal.id,
                    'payment_method_line_id': method_line.id,
                    'group_payment': True,
                })
                pay = reg._create_payments()
            else:
                pay_vals = {
                    'payment_type': 'inbound',
                    'partner_type': 'customer',
                    'partner_id': self.partner.id,
                    'company_id': self.company.id,
                    'amount': amount,
                    'currency_id': self.currency.id,
                    'journal_id': journal.id,
                    'payment_method_line_id': method_line.id,
                }
                pay = self.env['account.payment'].sudo().create(pay_vals)
                pay.action_post()
            extra = {}
            if mollie_id is not False:
                extra['mollie_payment_id'] = mollie_id
            if memo is not False and 'memo' in pay._fields:
                extra['memo'] = memo
            if extra:
                pay.sudo().write(extra)
            pay.invalidate_recordset()
            self.assertEqual(pay.state, 'in_process')
            return pay

        # 1) payment.mollie_payment_id -> paid (MARK_PAID)
        _o1, inv_paid = self._create_order_and_invoice(price=100.0)
        p_paid = _create_open_payment(self.mollie_journal, self.mollie_method_line, 100.0, mollie_id='tr_bk_paid_01', invoices=inv_paid)

        # 2) memo -> failed (REVERSE)
        _o2, inv_fail = self._create_order_and_invoice(price=50.0)
        p_rev = _create_open_payment(rabo_test_journal, rabo_line, 50.0, memo='INV/2026 - tr_bk_fail_02', invoices=inv_fail)

        # 3) single reconciled invoice -> chargeback (MANUAL_REVIEW)
        _o3, inv_cb = self._create_order_and_invoice(price=75.0)
        inv_cb.sudo().write({'mollie_payment_id': 'tr_bk_cb_03'})
        p_cb = _create_open_payment(rabo_test_journal, rabo_line, 75.0, invoices=inv_cb)

        # 4) TWO reconciled invoices -> must NOT use invoice mollie_payment_id (MANUAL_REVIEW missing ID)
        _o4a, inv_m1 = self._create_order_and_invoice(price=30.0)
        _o4b, inv_m2 = self._create_order_and_invoice(price=30.0)
        inv_m1.sudo().write({'mollie_payment_id': 'tr_bk_multi_04'})
        inv_m2.sudo().write({'mollie_payment_id': 'tr_bk_multi_04'})
        p_multi = _create_open_payment(rabo_test_journal, rabo_line, 60.0, invoices=(inv_m1 | inv_m2))

        # 5) Duplicate Mollie ID across TWO journals (one on Mollie, one on Rabobank) -> BOTH MANUAL_REVIEW 'duplicate Mollie ID'
        p_dup1 = _create_open_payment(self.mollie_journal, self.mollie_method_line, 40.0, mollie_id='tr_bk_dup_05')
        p_dup2 = _create_open_payment(rabo_test_journal, rabo_line, 40.0, memo='tr_bk_dup_05')

        # 6) API error then retry succeeds -> updates in-place to MARK_PAID
        p_err = _create_open_payment(self.mollie_journal, self.mollie_method_line, 25.0, mollie_id='tr_bk_err_06')

        # 7) Amount mismatch -> MANUAL_REVIEW
        p_amt = _create_open_payment(self.mollie_journal, self.mollie_method_line, 80.0, mollie_id='tr_bk_amt_07')

        Report = self.env['mollie.backlog.report']
        report = Report.create({
            'name': 'Test Backlog Run',
            'company_id': self.company.id,
            'journal_ids': [(6, 0, [self.mollie_journal.id, rabo_test_journal.id])],
            'batch_size': 3,
        })

        # Draft report must NOT be touched by resume cron
        with patch.object(type(self.sale_order), '_mollie_api_request') as mock_api:
            Report.cron_resume_mollie_backlog_reports()
            mock_api.assert_not_called()
            self.assertEqual(report.state, 'draft')

            # Zero-API ID coverage check must NOT call Mollie API
            report.action_check_id_coverage()
            mock_api.assert_not_called()
            self.assertTrue(report.id_coverage_checked_at)
            self.assertTrue(report.id_coverage_summary_html)
            self.assertGreaterEqual(report.total_matching_payments, 7)

        # Blocked API key must stop run with UserError and create ZERO lines
        if 'mollie_api_key' in self.mollie_provider._fields:
            self.mollie_provider.write({'state': 'test', 'mollie_api_key': 'live_should_block'})
            with self.assertRaises(UserError):
                report.action_start_or_run_batch()
            self.assertEqual(len(report.line_ids), 0)
            self.assertEqual(report.last_processed_payment_id, 0)
            self.mollie_provider.write({'state': 'test', 'mollie_api_key': 'test_mock_api_key_12345'})

        api_state = {'fail_tr_06': True}

        def _fake_mollie_get(model_self, method, url, **kwargs):
            self.assertEqual(method, 'GET', "Backlog report must only ever make GET requests")
            resp = MagicMock()
            resp.content = b'{}'
            if 'tr_bk_paid_01' in url:
                resp.status_code = 200
                resp.json.return_value = {'id': 'tr_bk_paid_01', 'status': 'paid', 'amount': {'currency': self.currency.name, 'value': '100.00'}}
            elif 'tr_bk_fail_02' in url:
                resp.status_code = 200
                resp.json.return_value = {'id': 'tr_bk_fail_02', 'status': 'failed', 'amount': {'currency': self.currency.name, 'value': '50.00'}}
            elif 'tr_bk_cb_03' in url:
                resp.status_code = 200
                resp.json.return_value = {
                    'id': 'tr_bk_cb_03', 'status': 'paid',
                    'amount': {'currency': self.currency.name, 'value': '75.00'},
                    'amountChargedBack': {'currency': self.currency.name, 'value': '75.00'},
                }
            elif 'tr_bk_dup_05' in url:
                resp.status_code = 200
                resp.json.return_value = {'id': 'tr_bk_dup_05', 'status': 'paid', 'amount': {'currency': self.currency.name, 'value': '40.00'}}
            elif 'tr_bk_err_06' in url:
                if api_state['fail_tr_06']:
                    resp.status_code = 503
                    resp.text = 'Service unavailable'
                else:
                    resp.status_code = 200
                    resp.json.return_value = {'id': 'tr_bk_err_06', 'status': 'paid', 'amount': {'currency': self.currency.name, 'value': '25.00'}}
            elif 'tr_bk_amt_07' in url:
                resp.status_code = 200
                resp.json.return_value = {'id': 'tr_bk_amt_07', 'status': 'paid', 'amount': {'currency': self.currency.name, 'value': '70.00'}}
            else:
                resp.status_code = 200
                resp.json.return_value = {'id': 'tr_other', 'status': 'paid', 'amount': {'currency': self.currency.name, 'value': '1.00'}}
            return resp

        # Start first batch interactively (batch_size=3), then finish via resume cron
        with patch.object(type(self.sale_order), '_mollie_api_request', _fake_mollie_get):
            report.action_start_or_run_batch()
            self.assertEqual(report.state, 'in_progress')
            for _ in range(10):
                if report.state == 'done':
                    break
                Report.cron_resume_mollie_backlog_reports()

        self.assertEqual(report.state, 'done')
        # Resume cron does nothing once report is 'done'
        with patch.object(type(self.sale_order), '_mollie_api_request') as mock_after_done:
            Report.cron_resume_mollie_backlog_reports()
            mock_after_done.assert_not_called()

        by_pay = {l.payment_id.id: l for l in report.line_ids}
        self.assertEqual(by_pay[p_paid.id].proposed_action, 'MARK_PAID')
        self.assertEqual(by_pay[p_rev.id].proposed_action, 'REVERSE')
        self.assertEqual(by_pay[p_rev.id].id_source, 'memo')
        self.assertEqual(by_pay[p_cb.id].proposed_action, 'MANUAL_REVIEW')
        self.assertEqual(by_pay[p_cb.id].id_source, 'single_invoice')
        self.assertEqual(by_pay[p_multi.id].proposed_action, 'MANUAL_REVIEW')
        self.assertEqual(by_pay[p_multi.id].id_source, 'none')
        self.assertEqual(by_pay[p_dup1.id].proposed_action, 'MANUAL_REVIEW')
        self.assertEqual(by_pay[p_dup1.id].reason, 'duplicate Mollie ID')
        self.assertEqual(by_pay[p_dup2.id].proposed_action, 'MANUAL_REVIEW')
        self.assertEqual(by_pay[p_dup2.id].reason, 'duplicate Mollie ID')
        self.assertEqual(by_pay[p_err.id].proposed_action, 'MANUAL_REVIEW')
        self.assertTrue(by_pay[p_err.id].is_api_error)
        self.assertEqual(by_pay[p_amt.id].proposed_action, 'MANUAL_REVIEW')
        self.assertIn('Amount mismatch', by_pay[p_amt.id].reason or '')

        # Retry ONLY API errors without rerunning full report
        api_state['fail_tr_06'] = False
        with patch.object(type(self.sale_order), '_mollie_api_request', _fake_mollie_get):
            report.action_retry_api_errors()
        by_pay[p_err.id].invalidate_recordset()
        self.assertEqual(by_pay[p_err.id].proposed_action, 'MARK_PAID')
        self.assertFalse(by_pay[p_err.id].is_api_error)

        # Verify strict 12-column detail CSV and separate currency-split summary CSV
        detail_rows = list(csv.reader(io.StringIO(report._build_detail_csv_content())))
        self.assertEqual(detail_rows[0], [
            'payment', 'date', 'journal', 'invoice', 'amount', 'currency',
            'Mollie ID', 'Mollie status', 'refunded amount', 'charged-back amount',
            'proposed action', 'reason',
        ])
        self.assertEqual(len(detail_rows), 1 + len(report.line_ids))
        for row in detail_rows:
            self.assertEqual(len(row), 12)

        summary_rows = list(csv.reader(io.StringIO(report._build_summary_csv_content())))
        self.assertEqual(summary_rows[0], ['group_type', 'group_name', 'currency', 'count', 'total_amount'])
        self.assertTrue(any(r[0] == 'proposed_action' and r[1] == 'MARK_PAID' for r in summary_rows[1:]))
        self.assertTrue(any(r[0] == 'journal' for r in summary_rows[1:]))

        # Strictly dry-run: all tested payments remain untouched in 'in_process'
        for pay in (p_paid, p_rev, p_cb, p_multi, p_dup1, p_dup2, p_err, p_amt):
            pay.invalidate_recordset()
            self.assertEqual(pay.state, 'in_process')
            self.assertFalse(pay.mollie_reversal_move_id)

    # -------------------------------------------------------------------------
    # Test 16: Chargebacks/refunds link failures & error retry rotation
    # -------------------------------------------------------------------------
    def test_backlog_chargeback_refund_link_failures_never_mark_paid_or_reverse(self):
        """If _links.chargebacks or _links.refunds fails (raises, returns None, or non-200),
        _classify_payment_against_mollie must return MANUAL_REVIEW, is_api_error=True,
        reason='Could not verify chargebacks/refunds', never MARK_PAID or REVERSE."""
        self.mollie_journal.default_account_id = self.bank_account.id
        pay = self.env['account.payment'].sudo().create({
            'payment_type': 'inbound',
            'partner_type': 'customer',
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'amount': 100.0,
            'currency_id': self.currency.id,
            'journal_id': self.mollie_journal.id,
            'payment_method_line_id': self.mollie_method_line.id,
        })
        pay.action_post()
        Report = self.env['mollie.backlog.report']
        headers = {'Authorization': 'Bearer test_mock_api_key_12345'}

        # 1) paid + chargebacks link returns HTTP 500 -> MANUAL_REVIEW + is_api_error (never MARK_PAID)
        cb_api_res = {
            'ok': True,
            'headers': headers,
            'data': {
                'id': 'tr_link_cb_500',
                'status': 'paid',
                'amount': {'currency': self.currency.name, 'value': '100.00'},
                '_links': {'chargebacks': {'href': 'https://api.mollie.com/v2/payments/tr_link_cb_500/chargebacks'}},
            },
        }
        resp_500 = MagicMock()
        resp_500.status_code = 500
        with patch.object(type(self.sale_order), '_mollie_api_request', return_value=resp_500):
            vals = Report._classify_payment_against_mollie(pay, 'tr_link_cb_500', cb_api_res)
        self.assertEqual(vals['proposed_action'], 'MANUAL_REVIEW')
        self.assertTrue(vals['is_api_error'])
        self.assertEqual(vals['reason'], 'Could not verify chargebacks/refunds')

        # 2) paid + chargebacks link returns None -> MANUAL_REVIEW + is_api_error
        with patch.object(type(self.sale_order), '_mollie_api_request', return_value=None):
            vals = Report._classify_payment_against_mollie(pay, 'tr_link_cb_500', cb_api_res)
        self.assertEqual(vals['proposed_action'], 'MANUAL_REVIEW')
        self.assertTrue(vals['is_api_error'])
        self.assertEqual(vals['reason'], 'Could not verify chargebacks/refunds')

        # 3) paid + chargebacks link raises -> MANUAL_REVIEW + is_api_error
        with patch.object(type(self.sale_order), '_mollie_api_request', side_effect=ConnectionError("timeout")):
            vals = Report._classify_payment_against_mollie(pay, 'tr_link_cb_500', cb_api_res)
        self.assertEqual(vals['proposed_action'], 'MANUAL_REVIEW')
        self.assertTrue(vals['is_api_error'])
        self.assertEqual(vals['reason'], 'Could not verify chargebacks/refunds')

        # 4) failed + refunds link returns HTTP 503 -> MANUAL_REVIEW + is_api_error (never REVERSE)
        ref_api_res = {
            'ok': True,
            'headers': headers,
            'data': {
                'id': 'tr_link_ref_503',
                'status': 'failed',
                'amount': {'currency': self.currency.name, 'value': '100.00'},
                '_links': {'refunds': {'href': 'https://api.mollie.com/v2/payments/tr_link_ref_503/refunds'}},
            },
        }
        resp_503 = MagicMock()
        resp_503.status_code = 503
        with patch.object(type(self.sale_order), '_mollie_api_request', return_value=resp_503):
            vals = Report._classify_payment_against_mollie(pay, 'tr_link_ref_503', ref_api_res)
        self.assertEqual(vals['proposed_action'], 'MANUAL_REVIEW')
        self.assertTrue(vals['is_api_error'])
        self.assertEqual(vals['reason'], 'Could not verify chargebacks/refunds')

    def test_webshop_check_link_failure_preserves_checked_at_and_signature(self):
        """If _links.chargebacks or _links.refunds fails during webshop check (non-200, None, or raises),
        treat the check as failed: do NOT update mollie_last_checked_at or mollie_webshop_alert_signature,
        and update ONLY mollie_last_check_attempt_at so it is retried."""
        Tx = self.env['payment.transaction'].sudo()
        pm = self.mollie_provider.payment_method_ids[:1] or self.env['payment.method'].sudo().search([], limit=1)
        now = fields.Datetime.now()
        _o1, inv1 = self._create_order_and_invoice()
        _o2, inv2 = self._create_order_and_invoice()

        def _make_tx(ref, pid, inv):
            tx = Tx.with_company(self.company).create({
                'provider_id': self.mollie_provider.id,
                'payment_method_id': pm.id,
                'reference': ref,
                'provider_reference': pid,
                'amount': 100.0,
                'currency_id': self.currency.id,
                'partner_id': self.partner.id,
                'operation': 'online_redirect',
                'invoice_ids': [(6, 0, inv.ids)],
                'mollie_paid_at': now - datetime.timedelta(days=2),
            })
            tx._set_done()
            return tx

        tx_cb_err = _make_tx('WEB-CB-ERR-01', 'tr_web_cb_err_01', inv1)
        tx_ref_err = _make_tx('WEB-REF-ERR-01', 'tr_web_ref_err_01', inv2)
        test_ids = [tx_cb_err.id, tx_ref_err.id]

        orig_domain_fn = type(Tx)._mollie_webshop_check_domain

        def _scoped_domain(model_self, now=None):
            return orig_domain_fn(model_self, now=now) + [('id', 'in', test_ids)]

        def _fake_api(model_self, method, url, **kwargs):
            if url.endswith('/chargebacks'):
                resp = MagicMock()
                resp.status_code = 502
                resp.text = 'Bad gateway'
                return resp
            if url.endswith('/refunds'):
                return None
            resp = MagicMock()
            resp.status_code = 200
            resp.content = b'{}'
            if 'tr_web_cb_err_01' in url:
                resp.json.return_value = {
                    'id': 'tr_web_cb_err_01',
                    'status': 'paid',
                    'amount': {'currency': self.currency.name, 'value': '100.00'},
                    '_links': {'chargebacks': {'href': 'https://api.mollie.com/v2/payments/tr_web_cb_err_01/chargebacks'}},
                }
            else:
                resp.json.return_value = {
                    'id': 'tr_web_ref_err_01',
                    'status': 'paid',
                    'amount': {'currency': self.currency.name, 'value': '100.00'},
                    '_links': {'refunds': {'href': 'https://api.mollie.com/v2/payments/tr_web_ref_err_01/refunds'}},
                }
            return resp

        with patch.object(type(Tx), '_mollie_webshop_check_domain', _scoped_domain), \
             patch.object(type(self.sale_order), '_mollie_api_request', _fake_api):
            Tx.cron_check_mollie_webshop_payments(batch_limit=10)

        for tx, inv in ((tx_cb_err, inv1), (tx_ref_err, inv2)):
            tx.invalidate_recordset()
            self.assertFalse(tx.mollie_last_checked_at, "mollie_last_checked_at must NOT be updated on link failure")
            self.assertFalse(tx.mollie_webshop_alert_signature, "Alert signature must NOT be updated on link failure")
            self.assertTrue(tx.mollie_last_check_attempt_at, "mollie_last_check_attempt_at MUST be updated for retry rotation")
            acts = self.env['mail.activity'].search([('res_model', '=', 'account.move'), ('res_id', '=', inv.id)])
            self.assertEqual(len(acts), 0)

    def test_backlog_retry_api_errors_rotates_by_last_retry_at_and_default_batch_50(self):
        """Default batch_size must be 50, and action_retry_api_errors must rotate by last_retry_at
        so permanent errors (e.g. HTTP 404) do not block later error lines."""
        self.mollie_journal.default_account_id = self.bank_account.id
        Report = self.env['mollie.backlog.report']

        default_report = Report.create({
            'name': 'Default Batch Size Check',
            'company_id': self.company.id,
            'journal_ids': [(6, 0, [self.mollie_journal.id])],
        })
        self.assertEqual(default_report.batch_size, 50)

        def _make_pay(mid):
            p = self.env['account.payment'].sudo().create({
                'payment_type': 'inbound',
                'partner_type': 'customer',
                'partner_id': self.partner.id,
                'company_id': self.company.id,
                'amount': 25.0,
                'currency_id': self.currency.id,
                'journal_id': self.mollie_journal.id,
                'payment_method_line_id': self.mollie_method_line.id,
            })
            p.action_post()
            p.sudo().write({'mollie_payment_id': mid})
            return p

        p_404 = _make_pay('tr_retry_perm_404')
        p_ok = _make_pay('tr_retry_later_ok')

        report = Report.create({
            'name': 'Retry Rotation Test',
            'company_id': self.company.id,
            'journal_ids': [(6, 0, [self.mollie_journal.id])],
            'batch_size': 1,
        })
        line_404 = self.env['mollie.backlog.report.line'].sudo().create({
            'report_id': report.id,
            'payment_id': p_404.id,
            'payment_name': p_404.name,
            'payment_date': p_404.date,
            'journal_id': self.mollie_journal.id,
            'amount': 25.0,
            'currency_id': self.currency.id,
            'mollie_payment_id': 'tr_retry_perm_404',
            'proposed_action': 'MANUAL_REVIEW',
            'reason': 'Mollie API error (HTTP 404)',
            'is_api_error': True,
        })
        line_ok = self.env['mollie.backlog.report.line'].sudo().create({
            'report_id': report.id,
            'payment_id': p_ok.id,
            'payment_name': p_ok.name,
            'payment_date': p_ok.date,
            'journal_id': self.mollie_journal.id,
            'amount': 25.0,
            'currency_id': self.currency.id,
            'mollie_payment_id': 'tr_retry_later_ok',
            'proposed_action': 'MANUAL_REVIEW',
            'reason': 'Mollie API error (HTTP 503)',
            'is_api_error': True,
        })

        def _fake_retry_api(model_self, method, url, **kwargs):
            resp = MagicMock()
            if 'tr_retry_perm_404' in url:
                resp.status_code = 404
                resp.content = b'Not found'
                return resp
            resp.status_code = 200
            resp.content = b'{}'
            resp.json.return_value = {
                'id': 'tr_retry_later_ok',
                'status': 'paid',
                'amount': {'currency': self.currency.name, 'value': '25.00'},
            }
            return resp

        # Retry batch 1 (batch_size=1): picks line_404 (still 404 -> last_retry_at set, stays is_api_error=True)
        with patch.object(type(self.sale_order), '_mollie_api_request', _fake_retry_api):
            report.action_retry_api_errors()
        line_404.invalidate_recordset()
        line_ok.invalidate_recordset()
        self.assertTrue(line_404.is_api_error)
        self.assertTrue(line_404.last_retry_at)
        self.assertTrue(line_ok.is_api_error)
        self.assertFalse(line_ok.last_retry_at)

        # Retry batch 2 (batch_size=1): must rotate past permanent 404 and pick line_ok!
        with patch.object(type(self.sale_order), '_mollie_api_request', _fake_retry_api):
            report.action_retry_api_errors()
        line_ok.invalidate_recordset()
        self.assertFalse(line_ok.is_api_error)
        self.assertEqual(line_ok.proposed_action, 'MARK_PAID')
        self.assertTrue(line_ok.last_retry_at)

    # -------------------------------------------------------------------------
    # Tests 17-22: Register Mollie collected amount (not invoice residual)
    # -------------------------------------------------------------------------
    def test_collected_amount_mismatch_registers_mollie_amount_and_alerts(self):
        """Paid: Mollie 47.71 and invoice 63.61 -> payment & tx are 47.71, invoice keeps
        15.90 open, and exactly one 'Mollie Amount Mismatch' Finance activity exists."""
        order, invoice = self._create_order_and_invoice(price=63.61)
        payment_id = 'tr_collect_mis_001'
        order.last_payment_id = payment_id

        order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '47.71'},
            'paidAt': '2026-12-20T08:00:00+00:00',
        })

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        self.assertTrue(tx)
        self.assertAlmostEqual(tx.amount, 47.71, places=2)
        self.assertTrue(tx.payment_id)
        self.assertAlmostEqual(tx.payment_id.amount, 47.71, places=2)

        invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertAlmostEqual(invoice.amount_residual, 15.90, places=2)
        self.assertEqual(invoice.payment_state, 'partial')

        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', invoice.id),
            ('summary', '=', f'Mollie Amount Mismatch: {payment_id}'),
        ])
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.user_id, self.finance_user)

    def test_pending_sepa_uses_collected_amount_and_pays_collected_amount(self):
        """Pending SEPA with 48.20 and invoice 62.60 -> tx is 48.20 and stays pending;
        when Mollie reports paid, the registered payment is 48.20."""
        order, invoice = self._create_order_and_invoice(price=62.60)
        payment_id = 'tr_collect_sepa_002'
        order.last_payment_id = payment_id

        order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '48.20'},
        })

        tx = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)], limit=1)
        self.assertTrue(tx)
        self.assertEqual(tx.state, 'pending')
        self.assertAlmostEqual(tx.amount, 48.20, places=2)
        self.assertFalse(tx.payment_id)

        order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '48.20'},
            'paidAt': '2026-12-23T08:00:00+00:00',
        })

        tx.invalidate_recordset()
        invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(tx.state, 'done')
        self.assertAlmostEqual(tx.amount, 48.20, places=2)
        self.assertTrue(tx.payment_id)
        self.assertAlmostEqual(tx.payment_id.amount, 48.20, places=2)
        self.assertAlmostEqual(invoice.amount_residual, 14.40, places=2)

    def test_existing_pending_tx_with_wrong_amount_is_corrected_on_paid(self):
        """An existing pending transaction created with the wrong amount (62.60) is
        corrected to 48.20 when Mollie reports paid."""
        order, invoice = self._create_order_and_invoice(price=62.60)
        payment_id = 'tr_collect_repair_003'
        order.last_payment_id = payment_id

        pm = self.mollie_provider.payment_method_ids[:1] or self.env['payment.method'].sudo().search([], limit=1)
        tx = self.env['payment.transaction'].sudo().with_company(self.company).create({
            'provider_id': self.mollie_provider.id,
            'payment_method_id': pm.id,
            'reference': f'{invoice.name} - {payment_id}',
            'provider_reference': payment_id,
            'amount': 62.60,
            'currency_id': self.currency.id,
            'partner_id': self.partner.id,
            'operation': 'offline',
            'mollie_subscription_order_id': order.id,
            'invoice_ids': [(6, 0, invoice.ids)],
        })
        tx._set_pending()
        self.assertEqual(tx.state, 'pending')
        self.assertAlmostEqual(tx.amount, 62.60, places=2)

        order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '48.20'},
            'paidAt': '2026-12-23T09:00:00+00:00',
        })

        tx.invalidate_recordset()
        invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(tx.state, 'done')
        self.assertAlmostEqual(tx.amount, 48.20, places=2)
        self.assertTrue(tx.payment_id)
        self.assertAlmostEqual(tx.payment_id.amount, 48.20, places=2)
        self.assertAlmostEqual(invoice.amount_residual, 14.40, places=2)

        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', invoice.id),
            ('summary', '=', f'Mollie Amount Mismatch: {payment_id}'),
        ])
        self.assertEqual(len(activities), 1)

    def test_collected_amount_equal_marks_invoice_paid_without_mismatch_activity(self):
        """Equal amounts -> invoice is fully paid and no mismatch activity is created."""
        order, invoice = self._create_order_and_invoice(price=55.00)
        payment_id = 'tr_collect_equal_004'
        order.last_payment_id = payment_id

        order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '55.00'},
            'paidAt': '2026-12-23T10:00:00+00:00',
        })

        invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(invoice.payment_state, 'paid')
        self.assertAlmostEqual(invoice.amount_residual, 0.0, places=2)

        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', invoice.id),
            ('summary', '=', f'Mollie Amount Mismatch: {payment_id}'),
        ])
        self.assertEqual(len(activities), 0)

    def test_collected_amount_one_cent_difference_marks_paid_without_mismatch_activity(self):
        """A 0.01 rounding difference uses invoice residual so the invoice is fully paid
        and no mismatch activity is created."""
        order, invoice = self._create_order_and_invoice(price=55.01)
        payment_id = 'tr_collect_cent_005'
        order.last_payment_id = payment_id

        order._mollie_sync_payment_data(payment_id, {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '55.00'},
            'paidAt': '2026-12-23T11:00:00+00:00',
        })

        invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(invoice.payment_state, 'paid')
        self.assertAlmostEqual(invoice.amount_residual, 0.0, places=2)

        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', invoice.id),
            ('summary', '=', f'Mollie Amount Mismatch: {payment_id}'),
        ])
        self.assertEqual(len(activities), 0)

    def test_duplicate_paid_webhook_on_mismatched_payment_is_idempotent(self):
        """A duplicate paid webhook on a mismatched (partially paid) invoice creates
        no second payment and no second mismatch activity."""
        order, invoice = self._create_order_and_invoice(price=63.61)
        payment_id = 'tr_collect_dup_006'
        order.last_payment_id = payment_id
        payload = {
            'id': payment_id,
            'status': 'paid',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name, 'value': '47.71'},
            'paidAt': '2026-12-23T12:00:00+00:00',
        }

        order._mollie_sync_payment_data(payment_id, payload)
        order._mollie_sync_payment_data(payment_id, payload)

        payments = self.env['account.payment'].search([('mollie_payment_id', '=', payment_id)])
        txs = self.env['payment.transaction'].search([('provider_reference', '=', payment_id)])
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', invoice.id),
            ('summary', '=', f'Mollie Amount Mismatch: {payment_id}'),
        ])
        invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(len(payments), 1)
        self.assertEqual(len(txs), 1)
        self.assertAlmostEqual(payments.amount, 47.71, places=2)
        self.assertAlmostEqual(invoice.amount_residual, 15.90, places=2)
        self.assertEqual(len(activities), 1)
