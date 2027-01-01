# -*- coding: utf-8 -*-
from odoo import models, fields, api


class AccountMove(models.Model):
    _inherit = "account.move"

    mollie_payment_id = fields.Char(
        string="Mollie Payment ID",
        index=True,
        copy=False,
        readonly=True,
        help="Mollie payment ID (tr_...) initiated for this specific renewal invoice.",
    )
    mollie_charge_ref = fields.Char(
        string="Mollie Charge Reference",
        index=True,
        copy=False,
        readonly=True,
        help="Unique charge attempt reference (<invoice_id>-<attempt>) for this renewal invoice.",
    )
    mollie_charge_attempt = fields.Integer(
        string="Mollie Charge Attempt",
        default=0,
        copy=False,
        readonly=True,
        help="Number of Mollie renewal charge attempts started for this invoice.",
    )
    mollie_charge_started_at = fields.Datetime(
        string="Mollie Charge Started At",
        copy=False,
        readonly=True,
        help="Timestamp when the latest Mollie charge attempt started.",
    )
    mollie_charge_customer_id = fields.Char(
        string="Mollie Charged Customer ID",
        copy=False,
        readonly=True,
        help="Mollie customer ID (cst_...) charged for this renewal invoice.",
    )
    mollie_charge_state = fields.Selection(
        [
            ("started", "Started"),
            ("accepted", "Accepted"),
            ("refused", "Refused"),
            ("unknown", "Unknown"),
        ],
        string="Mollie Charge State",
        index=True,
        copy=False,
        readonly=True,
        help="Charge workflow state for the invoice-first Mollie renewal flow.",
    )
    mollie_renewal_draft = fields.Boolean(
        string="Mollie Renewal Draft",
        default=False,
        index=True,
        copy=False,
        readonly=True,
        help="True when this draft invoice was created automatically by the new Mollie renewal flow.",
    )
    mollie_recovery_checked_at = fields.Datetime(
        string="Mollie Recovery Checked At",
        index=True,
        copy=False,
        readonly=True,
        help="Last time Step 3 recovery inspected this invoice (used to rotate batches without starvation).",
    )
    mollie_unresolved_alerted = fields.Boolean(
        string="Mollie Unresolved 24h Alerted",
        default=False,
        copy=False,
        readonly=True,
        help="Set to True once the 24-hour unresolved Finance activity has been created for the current charge_ref.",
    )
    mollie_send_attempt_at = fields.Datetime(
        string="Mollie Send Attempt At",
        index=True,
        copy=False,
        readonly=True,
        help="Last time Step 3 recovery attempted to email this posted invoice via _process_invoices_to_send.",
    )

    mollie_last_payment_status = fields.Char(
        string="Mollie Last Payment Status",
        compute="_compute_mollie_from_so",
        store=True,
        index=True
    )

    @api.depends('invoice_line_ids.sale_line_ids.order_id.mollie_last_payment_status')
    def _compute_mollie_from_so(self):
        for move in self:
            move.mollie_last_payment_status = False
            sale_orders = move.mapped('invoice_line_ids.sale_line_ids.order_id')
            if sale_orders:
                so = sale_orders[:1]
                move.mollie_last_payment_status = so.mollie_last_payment_status