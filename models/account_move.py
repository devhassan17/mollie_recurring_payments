# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError

MOLLIE_OPEN_CHARGE_STATES = ("started", "accepted", "unknown")
MOLLIE_PROTECTED_MOVE_FIELDS = frozenset({
    "invoice_line_ids",
    "line_ids",
    "partner_id",
    "currency_id",
    "amount_total",
    "amount_untaxed",
    "amount_tax",
})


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
    mollie_renewal_date = fields.Date(
        string="Mollie Renewal Date",
        index=True,
        copy=False,
        readonly=True,
        help="The subscription next_invoice_date being renewed by this Mollie charge.",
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
    mollie_charge_finished = fields.Boolean(
        string="Mollie Charge Finished",
        default=False,
        index=True,
        copy=False,
        readonly=True,
        help="Set to True once an accepted Mollie renewal invoice has been posted. "
             "Allows Finance to reset it to draft later without triggering open-charge guards or recovery.",
    )

    mollie_last_payment_status = fields.Char(
        string="Mollie Last Payment Status",
        compute="_compute_mollie_from_so",
        store=True,
        index=True,
    )

    @api.depends('invoice_line_ids.sale_line_ids.order_id.mollie_last_payment_status')
    def _compute_mollie_from_so(self):
        for move in self:
            move.mollie_last_payment_status = False
            sale_orders = move.mapped('invoice_line_ids.sale_line_ids.order_id')
            if sale_orders:
                so = sale_orders[:1]
                move.mollie_last_payment_status = so.mollie_last_payment_status

    # -------------------------------------------------------------------------
    # Step 4 (2.10): Guard manual changes on drafts with open Mollie charges &
    # clear holds when a person manually posts, cancels, or deletes a held draft
    # -------------------------------------------------------------------------
    def _mollie_is_open_charge_draft(self):
        self.ensure_one()
        return (
            not self.mollie_charge_finished
            and self.state == "draft"
            and self.mollie_charge_state in MOLLIE_OPEN_CHARGE_STATES
        )

    def _mollie_check_open_charge_guard(self):
        if self.env.context.get("mollie_internal_draft_op"):
            return
        for move in self:
            if not move.mollie_charge_finished and move.mollie_charge_state in MOLLIE_OPEN_CHARGE_STATES:
                raise UserError(_("A Mollie charge is open for this invoice."))

    def _mollie_get_held_orders_for_manual_action(self):
        """Return sale.order records currently on Mollie hold linked to draft moves in self."""
        held_orders = self.env["sale.order"]
        for move in self:
            if (
                not move.mollie_charge_finished
                and move.state == "draft"
                and move.mollie_charge_state in (False, "refused")
            ):
                linked = move.invoice_line_ids.mapped("sale_line_ids.order_id").filtered("mollie_hold_reason")
                held_orders |= linked
        return held_orders

    def _mollie_clear_holds_after_manual_action(self, orders, note_text):
        if not orders:
            return
        orders._mollie_clear_hold_fields(reset_refused_count=True, clear_payment_exception=True)
        orders._mollie_close_open_activities(invoice=self if self.exists() else None)
        for order in orders:
            try:
                with self.env.cr.savepoint():
                    order.sudo().message_post(body=note_text, subtype_xmlid="mail.mt_note")
            except Exception:
                pass

    def write(self, vals):
        if (
            not self.env.context.get("mollie_internal_draft_op")
            and (MOLLIE_PROTECTED_MOVE_FIELDS & set(vals.keys()))
        ):
            for move in self:
                if move._mollie_is_open_charge_draft():
                    raise UserError(_("A Mollie charge is open for this invoice."))
        return super().write(vals)

    def _post(self, soft=True):
        if not self.env.context.get("mollie_internal_draft_op"):
            draft_open = self.filtered(lambda m: m._mollie_is_open_charge_draft())
            if draft_open:
                raise UserError(_("A Mollie charge is open for this invoice."))
            held_orders = self._mollie_get_held_orders_for_manual_action()
        else:
            held_orders = self.env["sale.order"]

        res = super()._post(soft=soft)

        if held_orders:
            self._mollie_clear_holds_after_manual_action(
                held_orders,
                "Posted by hand, no Mollie charge was made",
            )
        return res

    def button_cancel(self):
        if not self.env.context.get("mollie_internal_draft_op"):
            draft_open = self.filtered(lambda m: m._mollie_is_open_charge_draft())
            if draft_open:
                raise UserError(_("A Mollie charge is open for this invoice."))
            held_orders = self._mollie_get_held_orders_for_manual_action()
        else:
            held_orders = self.env["sale.order"]

        res = super().button_cancel()

        if held_orders:
            self._mollie_clear_holds_after_manual_action(
                held_orders,
                "The next renewal run makes a new invoice and charges the customer. "
                "Pause or close the subscription if that is not wanted",
            )
        return res

    def button_draft(self):
        if not self.env.context.get("mollie_internal_draft_op"):
            for move in self:
                if not move.mollie_charge_finished and move.mollie_charge_state in MOLLIE_OPEN_CHARGE_STATES:
                    raise UserError(_("A Mollie charge is open for this invoice."))
        return super().button_draft()

    def unlink(self):
        if not self.env.context.get("mollie_internal_draft_op"):
            draft_open = self.filtered(lambda m: m._mollie_is_open_charge_draft())
            if draft_open:
                raise UserError(_("A Mollie charge is open for this invoice."))
            held_orders = self._mollie_get_held_orders_for_manual_action()
        else:
            held_orders = self.env["sale.order"]

        res = super().unlink()

        if held_orders:
            held_orders._mollie_clear_hold_fields(reset_refused_count=True, clear_payment_exception=True)
            held_orders._mollie_close_open_activities()
            for order in held_orders:
                try:
                    with self.env.cr.savepoint():
                        order.sudo().message_post(
                            body=(
                                "The next renewal run makes a new invoice and charges the customer. "
                                "Pause or close the subscription if that is not wanted"
                            ),
                            subtype_xmlid="mail.mt_note",
                        )
                except Exception:
                    pass
        return res


MOLLIE_PROTECTED_LINE_FIELDS = frozenset({
    "quantity",
    "price_unit",
    "discount",
    "product_id",
    "tax_ids",
    "currency_id",
    "partner_id",
})


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.context.get("mollie_internal_draft_op"):
            move_ids = {vals["move_id"] for vals in vals_list if vals.get("move_id")}
            if move_ids:
                moves = self.env["account.move"].sudo().browse(list(move_ids))
                if any(m._mollie_is_open_charge_draft() for m in moves):
                    raise UserError(_("A Mollie charge is open for this invoice."))
        return super().create(vals_list)

    def write(self, vals):
        if (
            not self.env.context.get("mollie_internal_draft_op")
            and (MOLLIE_PROTECTED_LINE_FIELDS & set(vals.keys()))
        ):
            for line in self:
                if line.move_id and line.move_id._mollie_is_open_charge_draft():
                    raise UserError(_("A Mollie charge is open for this invoice."))
        return super().write(vals)

    def unlink(self):
        if not self.env.context.get("mollie_internal_draft_op"):
            for line in self:
                if line.move_id and line.move_id._mollie_is_open_charge_draft():
                    raise UserError(_("A Mollie charge is open for this invoice."))
        return super().unlink()

