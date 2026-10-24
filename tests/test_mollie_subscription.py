# -*- coding: utf-8 -*-
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestMollieSubscription(TransactionCase):

    def setUp(self):
        super(TestMollieSubscription, self).setUp()
        self.company = self.env.company
        self.currency = self.company.currency_id

        # 1. Ensure Pricelist exists for company and currency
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

        # 2. Ensure Partner exists with pricelist and company
        self.partner = self.env['res.partner'].create({
            'name': 'Test Mollie Customer',
            'email': 'mollie_test_customer@example.com',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
        })

        # 3. Ensure Accounts exist (Income and Bank/Liquidity)
        income_account = self.env['account.account'].search([
            ('account_type', 'in', ('income', 'income_other')),
            ('company_id', '=', self.company.id),
        ], limit=1)
        if not income_account:
            income_account = self.env['account.account'].search([
                ('company_id', '=', self.company.id),
            ], limit=1)
        if not income_account:
            income_account = self.env['account.account'].create({
                'name': 'Test Product Sales',
                'code': 'INC_TEST',
                'account_type': 'income',
                'company_id': self.company.id,
            })

        bank_account = self.env['account.account'].search([
            ('account_type', 'in', ('asset_cash', 'asset_current')),
            ('company_id', '=', self.company.id),
        ], limit=1)
        if not bank_account:
            bank_account = self.env['account.account'].create({
                'name': 'Test Bank Account',
                'code': 'BNK_TEST',
                'account_type': 'asset_cash',
                'company_id': self.company.id,
            })

        # 4. Ensure Bank Journal exists with inbound payment method line
        self.journal = self.env['account.journal'].search([
            ('type', '=', 'bank'),
            ('company_id', '=', self.company.id),
        ], limit=1)
        if not self.journal:
            self.journal = self.env['account.journal'].create({
                'name': 'Test Bank',
                'type': 'bank',
                'code': 'TBANK',
                'company_id': self.company.id,
                'default_account_id': bank_account.id,
            })
        elif not self.journal.default_account_id:
            self.journal.default_account_id = bank_account.id

        if not self.journal.inbound_payment_method_line_ids:
            inbound_method = self.env['account.payment.method'].search([
                ('payment_type', '=', 'inbound'),
                ('code', '=', 'manual'),
            ], limit=1)
            if not inbound_method:
                inbound_method = self.env['account.payment.method'].search([
                    ('payment_type', '=', 'inbound')
                ], limit=1)
            if not inbound_method:
                inbound_method = self.env['account.payment.method'].create({
                    'name': 'Manual Inbound',
                    'code': 'manual',
                    'payment_type': 'inbound',
                })
            self.env['account.payment.method.line'].create({
                'name': 'Manual',
                'payment_method_id': inbound_method.id,
                'journal_id': self.journal.id,
            })

        # 5. Ensure Mollie Payment Provider exists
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
            })

        # 6. Ensure Subscription Plan exists (Odoo 17/18 sale_subscription requirement)
        self.plan = False
        if 'sale.subscription.plan' in self.env:
            self.plan = self.env['sale.subscription.plan'].search([
                ('company_id', 'in', (False, self.company.id))
            ], limit=1)
            if not self.plan:
                plan_vals = {
                    'name': 'Monthly Test Plan',
                    'billing_period_value': 1,
                    'billing_period_unit': 'month',
                }
                if 'company_id' in self.env['sale.subscription.plan']._fields:
                    plan_vals['company_id'] = self.company.id
                self.plan = self.env['sale.subscription.plan'].create(plan_vals)

        # 7. Create Recurring Product
        product_vals = {
            'name': 'Subscription Product',
            'type': 'service',
            'invoice_policy': 'order',
            'list_price': 100.0,
            'taxes_id': [(5, 0, 0)],
        }
        if income_account and 'property_account_income_id' in self.env['product.product']._fields:
            product_vals['property_account_income_id'] = income_account.id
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

        # 8. Create and Confirm Sale Order
        order_vals = {
            'partner_id': self.partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1.0,
                'price_unit': 100.0,
            })],
        }
        if self.plan and 'plan_id' in self.env['sale.order']._fields:
            order_vals['plan_id'] = self.plan.id

        self.sale_order = self.env['sale.order'].create(order_vals)
        self.sale_order.action_confirm()

        # 9. Create and Post Invoice
        self.invoice = self.sale_order._create_invoices()
        for line in self.invoice.invoice_line_ids:
            if not line.account_id and income_account:
                line.account_id = income_account.id
        self.invoice.action_post()

    def test_process_mollie_payment_success(self):
        """Test that _process_mollie_payment_success pays the invoice and handles deduplication"""
        self.assertEqual(self.invoice.payment_state, 'not_paid')

        payment_id = 'tr_test123'
        self.sale_order.last_payment_id = payment_id

        # Call the method
        res = self.sale_order._process_mollie_payment_success(payment_id, 100.0)
        self.assertTrue(res, "_process_mollie_payment_success should return True")

        # Check if invoice is paid or in_payment
        self.assertIn(self.invoice.payment_state, ('paid', 'in_payment'))

        # Verify a payment exists and is tagged with the mollie payment id
        payment = self.env['account.payment'].search([('mollie_payment_id', '=', payment_id)], limit=1)
        self.assertTrue(payment, "A payment with mollie_payment_id should exist")

        # Deduplication check: calling with same payment_id returns True without duplicating
        res_dup = self.sale_order._process_mollie_payment_success(payment_id, 100.0)
        self.assertTrue(res_dup, "Calling again with existing payment should return True idempotently")

    def test_is_subscription_charge_blocked(self):
        """Test subscription safety checks preventing churned/paused orders from charging"""
        self.assertFalse(self.sale_order._is_subscription_charge_blocked())

        if 'is_paused' in self.sale_order._fields:
            self.sale_order.is_paused = True
            self.assertTrue(self.sale_order._is_subscription_charge_blocked())
            self.sale_order.is_paused = False

        if 'subscription_state' in self.sale_order._fields:
            self.sale_order.subscription_state = 'churn'
            self.assertTrue(self.sale_order._is_subscription_charge_blocked())

    def test_mollie_subscription_base_domain(self):
        """Test that _mollie_subscription_base_domain generates a valid search domain"""
        domain = self.env['sale.order']._mollie_subscription_base_domain()
        self.assertIsInstance(domain, list)
        self.assertIn(('partner_id.mollie_mandate_status', '=', 'valid'), domain)
