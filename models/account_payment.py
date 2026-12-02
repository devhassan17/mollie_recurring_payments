# -*- coding: utf-8 -*-
from odoo import models, fields


class AccountPayment(models.Model):
    _inherit = "account.payment"

    mollie_payment_id = fields.Char(index=True, copy=False)
    mollie_reversal_move_id = fields.Many2one(
        "account.move",
        string="Mollie Reversal Entry",
        readonly=True,
        copy=False,
        help="Reversal journal entry created when this Mollie payment could not be cancelled directly (e.g. locked period/journal).",
    )