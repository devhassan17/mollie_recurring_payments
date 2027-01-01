# -*- coding: utf-8 -*-
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'mollie_step1')
class TestMollieStep1(TransactionCase):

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
                'name': 'Step1 Test Pricelist',
                'currency_id': self.currency.id,
                'company_id': self.company.id,
            })

        # Partner with an initially usable mandate
        self.partner = self.env['res.partner'].create({
            'name': 'Step1 Test Subscriber',
            'email': 'step1_subscriber@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step1_001',
            'mollie_mandate_id': 'mdt_step1_initial',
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
                'name': 'Step1 Sales Income',
                'code': 'INCS199',
                'account_type': 'income',
                **acc_vals,
            })

        self.mollie_account = Account.search(
            [('code', '=', '103001')] + acc_domain,
            limit=1,
        )
        if not self.mollie_account:
            self.mollie_account = Account.create({
                'name': 'Step1 Mollie Clearing',
                'code': '103001',
                'account_type': 'asset_current',
                'reconcile': True,
                **acc_vals,
            })

        # Dedicated Mollie journal
        journal_code = 'TS1M'
        idx = 1
        while self.env['account.journal'].search_count([
            ('code', '=', journal_code), ('company_id', '=', self.company.id),
        ]):
            idx += 1
            journal_code = f'TS{idx}'
        self.mollie_journal = self.env['account.journal'].create({
            'name': 'Step1 Mollie Journal',
            'type': 'bank',
            'code': journal_code,
            'sequence': 60,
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
            self.mollie_provider.mollie_api_key = 'test_step1_mock_key'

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
            self.env['account.payment.method.line'].create({
                'name': 'Mollie',
                'sequence': 10,
                'payment_method_id': mollie_pm.id,
                'journal_id': self.mollie_journal.id,
                'payment_provider_id': self.mollie_provider.id,
                'payment_account_id': self.mollie_account.id,
            })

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

        # Config parameters (deterministic baseline)
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('mollie_recurring_payments.mollie_recurring_company_id', str(self.company.id))
        ICP.set_param('mollie_recurring_payments.finance_user_id', str(self.finance_user.id))
        ICP.set_param('mollie_recurring_payments.auto_pause_on_failure', 'False')
        ICP.set_param('mollie_recurring_payments.require_test_key', 'False')
        ICP.search([('key', 'in', [
            'mollie_recurring_payments.new_renewal_flow',
            'mollie_recurring_payments.retry_days',
        ])]).unlink()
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
                    'name': 'Step1 Monthly Plan',
                    'billing_period_value': 1,
                    'billing_period_unit': 'month',
                }
                if 'company_id' in Plan._fields:
                    plan_vals['company_id'] = self.company.id
                self.plan = Plan.create(plan_vals)

        product_vals = {
            'name': 'Step1 Recurring Box',
            'type': 'service',
            'invoice_policy': 'order',
            'list_price': 25.0,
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

        # Confirmed running subscription order
        order_vals = {
            'partner_id': self.partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1.0,
                'price_unit': 25.0,
            })],
        }
        if self.plan and 'plan_id' in self.env['sale.order']._fields:
            order_vals['plan_id'] = self.plan.id
        self.order = self.env['sale.order'].create(order_vals)
        with patch.object(type(self.partner), 'action_fetch_mollie_mandate'):
            self.order.action_confirm()
        if 'subscription_state' in self.order._fields:
            self.order.sudo().write({'subscription_state': '3_progress'})

    def _mock_mandates_response(self, mandates):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b'{}'
        resp.json.return_value = {'_embedded': {'mandates': mandates}}
        return resp

    def _create_user(self, login, group_xmlids):
        groups = self.env.ref('base.group_user')
        for xmlid in group_xmlids:
            grp = self.env.ref(xmlid, raise_if_not_found=False)
            if grp:
                groups |= grp
        return self.env['res.users'].with_context(no_reset_password=True).create({
            'name': f'Step1 {login}',
            'login': login,
            'email': f'{login}@example.test',
            'company_id': self.company.id,
            'company_ids': [(6, 0, [self.company.id])],
            'groups_id': [(6, 0, groups.ids)],
        })

    # -------------------------------------------------------------------------
    # Mandate scope tests (Issue 7)
    # -------------------------------------------------------------------------
    def test_mandate_newest_customer_present_uses_older_customer_not_present(self):
        """Newest valid mandate with only customer-present is skipped in favor of older customer-not-present."""
        mandates = [
            {
                'id': 'mdt_newest_pos_only',
                'status': 'valid',
                'method': 'creditcard',
                'scopes': ['customer-present'],
                'createdAt': '2026-12-10T10:00:00+00:00',
                'details': {'cardHolder': 'Card Holder A', 'cardNumber': '1111'},
            },
            {
                'id': 'mdt_older_recurring',
                'status': 'valid',
                'method': 'creditcard',
                'scopes': ['customer-not-present'],
                'createdAt': '2026-11-01T10:00:00+00:00',
                'details': {'cardHolder': 'Card Holder A', 'cardNumber': '2222'},
            },
        ]
        with patch.object(
            type(self.partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(mandates),
        ):
            self.partner.action_fetch_mollie_mandate()

        self.assertEqual(self.partner.mollie_mandate_id, 'mdt_older_recurring')
        self.assertEqual(self.partner.mollie_mandate_status, 'valid')

    def test_mandate_card_with_both_scopes_is_used(self):
        """A valid card mandate having both customer-present and customer-not-present scopes is used."""
        mandates = [
            {
                'id': 'mdt_card_both_scopes',
                'status': 'valid',
                'method': 'creditcard',
                'scopes': ['customer-present', 'customer-not-present'],
                'createdAt': '2026-12-01T10:00:00+00:00',
                'details': {'cardHolder': 'Card Holder B', 'cardNumber': '3333'},
            },
        ]
        with patch.object(
            type(self.partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(mandates),
        ):
            self.partner.action_fetch_mollie_mandate()

        self.assertEqual(self.partner.mollie_mandate_id, 'mdt_card_both_scopes')
        self.assertEqual(self.partner.mollie_mandate_status, 'valid')

    def test_mandate_sepa_without_scopes_is_used(self):
        """A valid SEPA mandate with missing or empty scopes is usable for recurring charges."""
        mandates = [
            {
                'id': 'mdt_sepa_no_scopes',
                'status': 'valid',
                'method': 'directdebit',
                'createdAt': '2026-12-02T10:00:00+00:00',
                'details': {'consumerName': 'SEPA Holder', 'consumerAccount': 'NL00TEST0000000001'},
            },
        ]
        with patch.object(
            type(self.partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(mandates),
        ):
            self.partner.action_fetch_mollie_mandate()

        self.assertEqual(self.partner.mollie_mandate_id, 'mdt_sepa_no_scopes')
        self.assertEqual(self.partner.mollie_mandate_status, 'valid')

        # Also verify explicit empty scopes list []
        mandates[0]['id'] = 'mdt_sepa_empty_scopes'
        mandates[0]['scopes'] = []
        with patch.object(
            type(self.partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(mandates),
        ):
            self.partner.action_fetch_mollie_mandate()

        self.assertEqual(self.partner.mollie_mandate_id, 'mdt_sepa_empty_scopes')
        self.assertEqual(self.partner.mollie_mandate_status, 'valid')

    def test_mandate_only_customer_present_sets_no_recurring_scope_and_single_activity(self):
        """Transitioning from usable mandate to customer-present-only clears mandate ID, sets
        no_recurring_scope, creates one Finance activity on the running subscription, and does
        not create a second activity on a subsequent sync."""
        mandates = [
            {
                'id': 'mdt_pos_only',
                'status': 'valid',
                'method': 'creditcard',
                'scopes': ['customer-present'],
                'createdAt': '2026-12-05T10:00:00+00:00',
                'details': {'cardHolder': 'POS Holder', 'cardNumber': '4444'},
            },
        ]

        # First sync: transitions from mdt_step1_initial/valid -> False/no_recurring_scope
        with patch.object(
            type(self.partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(mandates),
        ):
            self.partner.action_fetch_mollie_mandate()

        self.partner.invalidate_recordset()
        self.order.invalidate_recordset()

        self.assertFalse(self.partner.mollie_mandate_id)
        self.assertEqual(self.partner.mollie_mandate_status, 'no_recurring_scope')
        self.assertFalse(self.order.mollie_mandate_id)
        self.assertEqual(self.order.mollie_mandate_status, 'no_recurring_scope')

        # Must not match the recurring charge domain
        domain = self.env['sale.order']._mollie_subscription_base_domain()
        matched = self.env['sale.order'].search(domain + [('id', '=', self.order.id)])
        self.assertFalse(matched)

        activities = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {self.order.name}'),
        ])
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.user_id, self.finance_user)

        # Second sync with same response: no second activity
        with patch.object(
            type(self.partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(mandates),
        ):
            self.partner.action_fetch_mollie_mandate()

        activities_after = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {self.order.name}'),
        ])
        self.assertEqual(len(activities_after), 1)

    def test_mandate_no_recurring_scope_activity_error_does_not_stop_sync(self):
        """An error while creating the Finance activity must never abort or roll back mandate sync."""
        mandates = [
            {
                'id': 'mdt_pos_only_err',
                'status': 'valid',
                'method': 'creditcard',
                'scopes': ['customer-present'],
                'createdAt': '2026-12-06T10:00:00+00:00',
                'details': {'cardHolder': 'POS Holder Err', 'cardNumber': '5555'},
            },
        ]
        with patch.object(
            type(self.partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(mandates),
        ), patch.object(
            type(self.order), '_mollie_schedule_finance_activity',
            side_effect=RuntimeError('Simulated activity error'),
        ):
            self.partner.action_fetch_mollie_mandate()

        self.partner.invalidate_recordset()
        self.assertFalse(self.partner.mollie_mandate_id)
        self.assertEqual(self.partner.mollie_mandate_status, 'no_recurring_scope')

    def test_mandate_no_recurring_scope_new_subscriber_exempt_confirm_and_done_activity(self):
        """Correction A:
        - New subscriber (no prior mandate) becoming no_recurring_scope gets 1 Finance activity.
        - Marking that activity done + running daily sync again does NOT recreate it.
        - Confirming a new subscription for a partner already in no_recurring_scope creates 1 activity for it.
        - Subscriptions with mollie_exempt=True are skipped."""
        pos_only_mandates = [
            {
                'id': 'mdt_new_sub_pos_only',
                'status': 'valid',
                'method': 'creditcard',
                'scopes': ['customer-present'],
                'createdAt': '2026-12-07T10:00:00+00:00',
                'details': {'cardHolder': 'New Sub Holder', 'cardNumber': '6666'},
            },
        ]

        # New subscriber with NO prior mandate at all
        new_partner = self.env['res.partner'].create({
            'name': 'Step1 New Subscriber',
            'email': 'step1_new_sub@example.test',
            'company_id': self.company.id,
            'property_product_pricelist': self.pricelist.id,
            'mollie_customer_id': 'cst_step1_new_001',
            'mollie_mandate_id': False,
            'mollie_mandate_status': False,
        })

        def _make_sub(partner, exempt=False, mock_mandate_on_confirm=True):
            vals = {
                'partner_id': partner.id,
                'pricelist_id': self.pricelist.id,
                'company_id': self.company.id,
                'mollie_exempt': exempt,
                'order_line': [(0, 0, {
                    'product_id': self.product.id,
                    'product_uom_qty': 1.0,
                    'price_unit': 25.0,
                })],
            }
            if self.plan and 'plan_id' in self.env['sale.order']._fields:
                vals['plan_id'] = self.plan.id
            so = self.env['sale.order'].sudo().create(vals)
            if mock_mandate_on_confirm:
                with patch.object(type(partner), 'action_fetch_mollie_mandate'):
                    so.action_confirm()
            else:
                so.action_confirm()
            if 'subscription_state' in so._fields:
                so.sudo().write({'subscription_state': '3_progress'})
            return so

        sub_normal = _make_sub(new_partner, exempt=False)
        sub_exempt = _make_sub(new_partner, exempt=True)

        # 1. First sync transitions False -> no_recurring_scope: activity on sub_normal ONLY, NOT sub_exempt
        with patch.object(
            type(new_partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(pos_only_mandates),
        ):
            new_partner.action_fetch_mollie_mandate()

        self.assertEqual(new_partner.mollie_mandate_status, 'no_recurring_scope')
        self.assertFalse(new_partner.mollie_mandate_id)

        acts_normal = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', sub_normal.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {sub_normal.name}'),
        ])
        acts_exempt = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', sub_exempt.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {sub_exempt.name}'),
        ])
        self.assertEqual(len(acts_normal), 1)
        self.assertEqual(len(acts_exempt), 0)

        # 2. Finance marks the activity as done; next sync must NOT recreate it
        acts_normal.action_done()
        with patch.object(
            type(new_partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(pos_only_mandates),
        ):
            new_partner.action_fetch_mollie_mandate()

        acts_after_done = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', sub_normal.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {sub_normal.name}'),
        ])
        self.assertEqual(len(acts_after_done), 0)

        # 3. Confirming a brand-new non-exempt subscription when partner ALREADY has no_recurring_scope
        #    must create 1 activity on the new subscription, and still 0 on sub_normal
        with patch.object(
            type(new_partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(pos_only_mandates),
        ):
            sub_second = _make_sub(new_partner, exempt=False, mock_mandate_on_confirm=False)

        acts_second = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', sub_second.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {sub_second.name}'),
        ])
        acts_normal_still_none = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', sub_normal.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {sub_normal.name}'),
        ])
        self.assertEqual(len(acts_second), 1)
        self.assertEqual(len(acts_normal_still_none), 0)

        # 4. Confirming an exempt subscription when partner already has no_recurring_scope creates 0 activities
        with patch.object(
            type(new_partner), '_mollie_partner_api_get',
            return_value=self._mock_mandates_response(pos_only_mandates),
        ):
            sub_second_exempt = _make_sub(new_partner, exempt=True, mock_mandate_on_confirm=False)

        acts_second_exempt = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', sub_second_exempt.id),
            ('summary', '=', f'Mollie Mandate Without Recurring Scope: {sub_second_exempt.name}'),
        ])
        self.assertEqual(len(acts_second_exempt), 0)

    # -------------------------------------------------------------------------
    # mollie_exempt access control tests
    # -------------------------------------------------------------------------
    def test_mollie_exempt_permissions(self):
        """Salesperson cannot change mollie_exempt, managers can, and normal save/create with False works."""
        salesperson = self._create_user(
            'step1_salesperson', ['sales_team.group_sale_salesman_all_leads']
        )
        sales_manager = self._create_user(
            'step1_sales_mgr', ['sales_team.group_sale_manager']
        )
        account_manager = self._create_user(
            'step1_account_mgr', ['account.group_account_manager', 'sales_team.group_sale_salesman_all_leads']
        )

        self.assertFalse(salesperson.has_group('sales_team.group_sale_manager'))
        self.assertFalse(salesperson.has_group('account.group_account_manager'))
        self.assertFalse(account_manager.has_group('sales_team.group_sale_manager'))
        self.assertTrue(account_manager.has_group('account.group_account_manager'))

        self.order.sudo().write({'user_id': salesperson.id, 'mollie_exempt': False})

        # Salesperson can save order with mollie_exempt=False (unchanged)
        self.order.with_user(salesperson).write({'mollie_exempt': False, 'client_order_ref': 'REF-OK'})
        self.assertFalse(self.order.mollie_exempt)

        # Salesperson can create order with mollie_exempt=False
        created = self.env['sale.order'].with_user(salesperson).create({
            'partner_id': self.partner.id,
            'pricelist_id': self.pricelist.id,
            'company_id': self.company.id,
            'mollie_exempt': False,
        })
        self.assertFalse(created.mollie_exempt)

        # Salesperson cannot create order with mollie_exempt=True
        with self.assertRaises(AccessError):
            self.env['sale.order'].with_user(salesperson).create({
                'partner_id': self.partner.id,
                'pricelist_id': self.pricelist.id,
                'company_id': self.company.id,
                'mollie_exempt': True,
            })

        # Salesperson cannot toggle mollie_exempt to True
        with self.assertRaises(AccessError):
            self.order.with_user(salesperson).write({'mollie_exempt': True})

        # Sales Manager can enable and disable mollie_exempt
        self.order.with_user(sales_manager).write({'mollie_exempt': True})
        self.assertTrue(self.order.mollie_exempt)

        # Salesperson cannot toggle it back to False
        with self.assertRaises(AccessError):
            self.order.with_user(salesperson).write({'mollie_exempt': False})

        # Salesperson can still save with mollie_exempt=True (unchanged)
        self.order.with_user(salesperson).write({'mollie_exempt': True, 'client_order_ref': 'REF-UNCHANGED'})

        # Accounting Manager can toggle mollie_exempt back to False
        self.order.with_user(account_manager).write({'mollie_exempt': False})
        self.assertFalse(self.order.mollie_exempt)

        # env.su (sudo) is always allowed
        self.order.sudo().write({'mollie_exempt': True})
        self.assertTrue(self.order.mollie_exempt)

    # -------------------------------------------------------------------------
    # Default settings & retry days sanitization tests
    # -------------------------------------------------------------------------
    def test_default_settings_and_retry_days(self):
        """Default switch is OFF, default retry days is 3, and invalid/empty/<=0 values fall back to 3."""
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.search([('key', 'in', [
            'mollie_recurring_payments.new_renewal_flow',
            'mollie_recurring_payments.retry_days',
        ])]).unlink()
        if 'base.automation' in self.env:
            self.env['base.automation'].sudo().search([
                ('model_id.model', '=', 'sale.order'),
                ('active', '=', True),
            ]).write({'active': False})

        settings = self.env['res.config.settings'].create({})
        self.assertFalse(settings.mollie_new_renewal_flow)
        self.assertEqual(settings.mollie_retry_days, 3)
        self.assertFalse(self.env['sale.order']._is_mollie_new_renewal_flow_enabled())
        self.assertEqual(self.env['sale.order']._get_mollie_retry_days(), 3)

        for bad_val in ('', '0', '-1', '-10', 'not_a_number'):
            ICP.set_param('mollie_recurring_payments.retry_days', bad_val)
            self.assertEqual(
                self.env['sale.order']._get_mollie_retry_days(), 3,
                f"Expected retry_days={bad_val!r} to fall back to 3",
            )
            self.assertEqual(
                self.env['res.config.settings'].create({}).mollie_retry_days, 3,
                f"Expected settings retry_days={bad_val!r} to fall back to 3",
            )

        ICP.set_param('mollie_recurring_payments.retry_days', '5')
        self.assertEqual(self.env['sale.order']._get_mollie_retry_days(), 5)
        self.assertEqual(self.env['res.config.settings'].create({}).mollie_retry_days, 5)

    # -------------------------------------------------------------------------
    # Switch OFF regression test (matches 18.0.7.6.0 behavior)
    # -------------------------------------------------------------------------
    def test_switch_off_daily_run_charges_like_7_6_0(self):
        """With the new renewal flow switch OFF, the daily cron charges via the 18.0.7.6.0 flow."""
        today = fields.Date.today()
        if 'next_invoice_date' in self.order._fields:
            self.order.sudo().write({'next_invoice_date': today})

        self.assertFalse(self.env['sale.order']._is_mollie_new_renewal_flow_enabled())

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 201
        mock_post_resp.content = b'{}'
        mock_post_resp.json.return_value = {
            'id': 'tr_step1_legacy_001',
            'status': 'pending',
            'method': 'directdebit',
            'amount': {'currency': self.currency.name or 'EUR', 'value': '25.00'},
        }

        created_inv = {}

        def _fake_super_cron(model_self):
            inv = self.env['account.move'].create({
                'move_type': 'out_invoice',
                'partner_id': self.partner.id,
                'company_id': self.company.id,
                'invoice_line_ids': [(0, 0, {
                    'product_id': self.product.id,
                    'name': 'Step1 Renewal Line',
                    'quantity': 1.0,
                    'price_unit': 25.0,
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
        call_kwargs = mock_api.call_args.kwargs
        self.assertEqual(call_kwargs.get('method'), 'POST')
        self.assertEqual(call_kwargs.get('url'), 'https://api.mollie.com/v2/payments')
        self.assertEqual(call_kwargs['json']['amount']['value'], '25.00')

        self.order.invalidate_recordset()
        inv = created_inv['inv']
        inv.invalidate_recordset()

        self.assertEqual(self.order.last_payment_id, 'tr_step1_legacy_001')
        self.assertEqual(self.order.mollie_last_payment_status, 'pending')
        self.assertEqual(self.order.mollie_last_charged_date, today)
        self.assertFalse(self.order.mollie_hold_reason)
        self.assertEqual(inv.mollie_payment_id, 'tr_step1_legacy_001')
        self.assertFalse(inv.mollie_charge_state)

        tx = self.env['payment.transaction'].sudo().search([
            ('provider_reference', '=', 'tr_step1_legacy_001'),
            ('provider_id.code', '=', 'mollie'),
        ], limit=1)
        self.assertTrue(tx)
        self.assertEqual(tx.state, 'pending')
        self.assertIn(inv, tx.invoice_ids)

    def test_dead_mandate_webhook_removed(self):
        """Issue 11: dead /mollie/mandate/webhook handler is removed while return & subscription webhooks remain."""
        from odoo.addons.mollie_recurring_payments.controllers.main import MollieRecurringController
        self.assertFalse(hasattr(MollieRecurringController, 'handle_webhook'))
        self.assertTrue(hasattr(MollieRecurringController, 'handle_return'))
        self.assertTrue(hasattr(MollieRecurringController, 'handle_subscription_webhook'))
