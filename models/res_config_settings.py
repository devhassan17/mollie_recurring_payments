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
