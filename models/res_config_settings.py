# -*- coding: utf-8 -*-
import logging
from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    mollie_recurring_company_id = fields.Many2one(
        'res.company',
        string="Mollie Recurring Company",
        config_parameter='mollie_recurring_payments.mollie_recurring_company_id',
        help=(
            "Select the company for which Mollie Recurring Payments are active. "
            "The background cron jobs (payment charges and status refresh) will ONLY "
            "process subscriptions belonging to this company. Other companies are unaffected."
        ),
    )

    mollie_auto_pause_on_failure = fields.Boolean(
        string="Pause subscription on Mollie payment failure",
        config_parameter='mollie_recurring_payments.auto_pause_on_failure',
        default=False,
        help=(
            "When enabled, automatically set subscription_state to '4_paused' and log a chatter "
            "note when a Mollie renewal payment fails, is canceled, expires, or is fully charged back. "
            "Leave disabled if an existing Odoo Automated Action already pauses subscriptions."
        ),
    )

    mollie_require_test_key = fields.Boolean(
        string="Require Mollie test_ API key only",
        config_parameter='mollie_recurring_payments.require_test_key',
        default=False,
        help=(
            "Safety lock: when enabled (or when database.is_neutralized is True, or the Mollie "
            "provider is in Test Mode), Mollie recurring charges are only allowed with an API key "
            "starting with 'test_'. Live keys are blocked and logged."
        ),
    )

    mollie_new_renewal_flow = fields.Boolean(
        string="New renewal flow (invoice first, then charge)",
        config_parameter='mollie_recurring_payments.new_renewal_flow',
        default=False,
        help=(
            "When enabled, Mollie recurring charges run inside automatic invoice processing "
            "using the draft invoice amount before posting. Leave disabled to keep the legacy "
            "pre-invoice renewal flow."
        ),
    )

    mollie_retry_days = fields.Integer(
        string="Retry days after refused charge",
        default=3,
        help=(
            "Number of days to wait before automatically retrying a refused Mollie renewal charge. "
            "Empty, 0, negative, or invalid values default to 3."
        ),
    )

    @staticmethod
    def _mollie_sanitize_retry_days(value, default=3):
        try:
            days = int(value)
        except (ValueError, TypeError):
            return default
        return days if days > 0 else default

    @api.model
    def get_values(self):
        res = super().get_values()
        raw_days = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.retry_days'
        )
        res['mollie_retry_days'] = self._mollie_sanitize_retry_days(raw_days)
        return res

    def set_values(self):
        super().set_values()
        days = self._mollie_sanitize_retry_days(self.mollie_retry_days)
        self.env['ir.config_parameter'].sudo().set_param(
            'mollie_recurring_payments.retry_days', str(days)
        )

    mollie_finance_user_id = fields.Many2one(
        'res.users',
        string="Finance Activity Assignee",
        config_parameter='mollie_recurring_payments.finance_user_id',
        help=(
            "User assigned to Finance To-Do activities created for partial chargebacks and "
            "chargebacks/failures on legacy pre-upgrade payments."
        ),
    )

    mollie_finance_group_id = fields.Many2one(
        'res.groups',
        string="Finance Activity Group (Fallback)",
        config_parameter='mollie_recurring_payments.finance_group_id',
        help=(
            "Fallback security group used to pick an active Finance user when no specific "
            "Finance Activity Assignee is configured. Defaults to Accounting Manager if unset."
        ),
    )

    mollie_journal_setup_warning = fields.Text(
        string="Mollie Journal Setup Warning",
        compute="_compute_mollie_journal_setup_warning",
        help=(
            "Read-only check verifying that the Mollie payment journal's Default Account matches "
            "the Outstanding Receipts Account of the Mollie inbound payment method line."
        ),
    )

    @api.depends('mollie_recurring_company_id', 'company_id')
    def _compute_mollie_journal_setup_warning(self):
        Provider = self.env['payment.provider'].sudo()
        for rec in self:
            company = rec.mollie_recurring_company_id or rec.company_id or self.env.company
            providers = Provider.search([
                ('code', '=', 'mollie'),
                ('company_id', '=', company.id),
            ])
            provider = providers.filtered(lambda p: p.state != 'disabled')[:1] or providers[:1]
            if not provider:
                warning = _(
                    "No Mollie payment provider is configured for company '%(company)s'.",
                    company=company.display_name,
                )
                _logger.warning("⚠️ [Mollie Setup Check] %s", warning)
                rec.mollie_journal_setup_warning = warning
                continue

            check = provider._mollie_check_journal_account_setup(log_warning=True)
            rec.mollie_journal_setup_warning = check.get('warning') or False
