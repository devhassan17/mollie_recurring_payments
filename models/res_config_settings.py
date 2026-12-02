# -*- coding: utf-8 -*-
from odoo import fields, models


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
