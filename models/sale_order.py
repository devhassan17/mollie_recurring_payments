# -*- coding: utf-8 -*-
from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import config
from odoo.tools.float_utils import float_compare
from markupsafe import escape
import psycopg2
import requests
import logging
import time
import datetime
from urllib.parse import urlsplit
from dateutil import parser as date_parser

_logger = logging.getLogger(__name__)

MOLLIE_TERMINAL_FAILURE_STATUSES = ("failed", "canceled", "expired", "charged_back")
MOLLIE_PENDING_STATUSES = ("open", "pending", "authorized")
MOLLIE_ACCEPTED_STATUSES = ("open", "pending", "authorized", "paid")
MOLLIE_REFUSED_HTTP_STATUSES = (400, 403, 404, 410, 422)
MOLLIE_RETRYABLE_DB_ERRORS = (
    psycopg2.errors.SerializationFailure,
    psycopg2.errors.LockNotAvailable,
    psycopg2.errors.DeadlockDetected,
)
MOLLIE_SAVE_RESULT_MAX_ATTEMPTS = 5
MOLLIE_MAX_CHARGE_ATTEMPTS = 3
MOLLIE_RECOVERY_BATCH_LIMIT = 50
MOLLIE_RELEASE_HOLD_BATCH_LIMIT = 200
MOLLIE_MAX_429_WAIT_SECONDS = 60
MOLLIE_RECOVERY_MIN_AGE_MINUTES = 10
MOLLIE_RECOVERY_NOT_FOUND_HOURS = 2
MOLLIE_RECOVERY_UNRESOLVED_ALERT_HOURS = 24
MOLLIE_RECOVERY_MAX_DRAFT_AGE_DAYS = 3
MOLLIE_RECOVERY_POSTED_EXC_WINDOW_HOURS = 48
MOLLIE_RECOVERY_UNKNOWN_RECHECK_HOURS = 1
MOLLIE_RECOVERY_PASS5_WINDOW_DAYS = 60
MOLLIE_CHARGEBACK_WINDOW_DAYS = 60
MOLLIE_PAID_RECHECK_HOURS = 24
MOLLIE_DEFAULT_RETRY_DAYS = 3
MOLLIE_HOLD_REASONS = [
    ("amount", "Amount mismatch"),
    ("credit", "Credit note or non-positive total"),
    ("no_mandate", "No usable mandate"),
    ("refused", "Payment refused"),
    ("unknown", "Unknown payment result"),
    ("settings", "Mollie settings / API key"),
    ("blocked", "Subscription blocked"),
]

# Map Mollie API payment method codes to Odoo payment.method codes (in preference order)
MOLLIE_METHOD_CODE_MAP = {
    "directdebit": ("sepa_direct_debit", "directdebit"),
    "creditcard": ("card", "creditcard"),
    "ideal": ("ideal",),
    "bancontact": ("bancontact",),
    "paypal": ("paypal",),
    "applepay": ("apple_pay", "applepay"),
    "banktransfer": ("wire_transfer", "banktransfer"),
    "sofort": ("sofort",),
    "eps": ("eps",),
    "giropay": ("giropay",),
    "kbc": ("kbc",),
    "belfius": ("belfius",),
}


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # -------------------------------------------------------------------------
    # Stored related fields for domain filters
    # -------------------------------------------------------------------------
    mollie_customer_id = fields.Char(
        string="Mollie Customer ID",
        related="partner_id.mollie_customer_id",
        store=True,
        readonly=True,
        index=True,
    )

    mollie_mandate_id = fields.Char(
        string="Mollie Mandate ID",
        related="partner_id.mollie_mandate_id",
        store=True,
        readonly=True,
        index=True,
    )

    mollie_transaction_id = fields.Char(
        string="Mollie Transaction ID",
        related="partner_id.mollie_transaction_id",
        store=True,
        readonly=True,
        index=True,
    )

    mollie_mandate_status = fields.Char(
        string="Mollie Mandate Status",
        related="partner_id.mollie_mandate_status",
        store=True,
        readonly=True,
        index=True,
    )

    subscription_type = fields.Selection(
        [
            ("monthly", "Monthly"),
            ("bimonthly", "Every 2 Months"),
        ],
        string="Subscription Type",
    )

    next_payment_date = fields.Date("Next Payment Date")
    last_payment_id = fields.Char("Last Mollie Payment ID", index=True)

    partner_email = fields.Char(
        string="Email",
        related="partner_id.email",
        store=True,
        readonly=True,
        index=True,
    )

    mollie_last_payment_status = fields.Char(string="Last Mollie Payment Status", readonly=True, index=True)
    mollie_last_payment_paid = fields.Boolean(string="Paid", readonly=True, index=True)
    mollie_last_payment_amount = fields.Monetary(string="Paid Amount", currency_field="currency_id", readonly=True)
    mollie_last_payment_paid_at = fields.Datetime(string="Paid At", readonly=True, index=True)
    mollie_last_payment_checked_at = fields.Datetime(string="Status Checked At", readonly=True)

    mollie_last_payment_unpaid_since = fields.Datetime(
        string="Unpaid Since",
        readonly=True,
        index=True,
    )

    mollie_last_charged_date = fields.Date(
        string="Last Charged Renewal Date",
        readonly=True,
        index=True,
        help="The specific renewal date (next_invoice_date) that was last successfully submitted to Mollie.",
    )

    mollie_partial_chargeback = fields.Boolean(
        string="Partial Chargeback Flag",
        readonly=True,
        copy=False,
        index=True,
        help="Flagged when Mollie reports a partial chargeback on a renewal payment requiring Finance review.",
    )
    mollie_charged_back_amount = fields.Monetary(
        string="Charged Back Amount",
        currency_field="currency_id",
        readonly=True,
        copy=False,
    )

    mollie_exempt = fields.Boolean(
        string="Pays another way than Mollie",
        default=False,
        copy=False,
        tracking=True,
        help="When enabled, automatic Mollie recurring charges are skipped for this subscription.",
    )
    mollie_can_edit_exempt = fields.Boolean(
        compute="_compute_mollie_can_edit_exempt",
    )
    mollie_hold_reason = fields.Selection(
        MOLLIE_HOLD_REASONS,
        string="Mollie Hold Reason",
        readonly=True,
        copy=False,
        index=True,
    )
    mollie_hold_note = fields.Text(
        string="Mollie Hold Note",
        readonly=True,
        copy=False,
    )
    mollie_hold_since = fields.Datetime(
        string="Mollie Hold Since",
        readonly=True,
        copy=False,
    )
    mollie_retry_date = fields.Date(
        string="Mollie Retry Date",
        readonly=True,
        copy=False,
        index=True,
    )
    mollie_refused_count = fields.Integer(
        string="Mollie Refused Count",
        default=0,
        readonly=True,
        copy=False,
    )
    mollie_can_manage_unknown = fields.Boolean(
        compute="_compute_mollie_can_manage_unknown",
    )
    mollie_held_invoice_id = fields.Many2one(
        "account.move",
        string="Held Draft Invoice",
        compute="_compute_mollie_held_invoice_info",
    )
    mollie_held_invoice_amount = fields.Monetary(
        string="Invoice Amount",
        currency_field="currency_id",
        compute="_compute_mollie_held_invoice_info",
    )
    mollie_held_charge_state = fields.Selection(
        [
            ("started", "Started"),
            ("accepted", "Accepted"),
            ("refused", "Refused"),
            ("unknown", "Unknown"),
        ],
        string="Charge State",
        compute="_compute_mollie_held_invoice_info",
    )
    mollie_held_payment_id = fields.Char(
        string="Draft Mollie Payment ID",
        compute="_compute_mollie_held_invoice_info",
    )

    def _mollie_user_can_change_exempt(self):
        return bool(
            self.env.su
            or self.env.user.has_group("account.group_account_manager")
            or self.env.user.has_group("sales_team.group_sale_manager")
        )

    def _mollie_user_is_account_manager(self):
        return bool(
            self.env.su
            or self.env.user.has_group("account.group_account_manager")
        )

    def _compute_mollie_can_edit_exempt(self):
        can_edit = self._mollie_user_can_change_exempt()
        for order in self:
            order.mollie_can_edit_exempt = can_edit

    def _compute_mollie_can_manage_unknown(self):
        can_manage = self._mollie_user_is_account_manager()
        for order in self:
            order.mollie_can_manage_unknown = can_manage

    def _compute_mollie_held_invoice_info(self):
        for order in self:
            draft = order.invoice_ids.filtered(
                lambda m: (
                    m.state == "draft"
                    and m.mollie_renewal_draft
                    and m.move_type == "out_invoice"
                    and not m.mollie_charge_finished
                )
            ).sorted("id", reverse=True)[:1]
            order.mollie_held_invoice_id = draft
            order.mollie_held_invoice_amount = draft.amount_total if draft else 0.0
            order.mollie_held_charge_state = draft.mollie_charge_state if draft else False
            order.mollie_held_payment_id = draft.mollie_payment_id if draft else False

    @api.model_create_multi
    def create(self, vals_list):
        if not self._mollie_user_can_change_exempt():
            for vals in vals_list:
                if bool(vals.get("mollie_exempt")):
                    raise AccessError(_(
                        "Only Accounting or Sales Managers can change 'Pays another way than Mollie'."
                    ))
        return super().create(vals_list)

    def write(self, vals):
        if "mollie_exempt" in vals and not self._mollie_user_can_change_exempt():
            new_val = bool(vals["mollie_exempt"])
            if any(bool(order.mollie_exempt) != new_val for order in self):
                raise AccessError(_(
                    "Only Accounting or Sales Managers can change 'Pays another way than Mollie'."
                ))

        track_sub_state = (
            not self.env.context.get("mollie_hold_transition_handled")
            and "subscription_state" in vals
            and "subscription_state" in self._fields
        )
        track_exempt = (
            not self.env.context.get("mollie_hold_transition_handled")
            and "mollie_exempt" in vals
        )
        prev_sub_states = {o.id: o.subscription_state for o in self} if track_sub_state else {}
        prev_exempt = {o.id: bool(o.mollie_exempt) for o in self} if track_exempt else {}

        res = super().write(vals)

        if track_sub_state or track_exempt:
            today = fields.Date.today()
            ctx_self = self.with_context(mollie_hold_transition_handled=True)
            for order in ctx_self:
                if not order.mollie_hold_reason:
                    continue
                if track_sub_state:
                    old_st = prev_sub_states.get(order.id)
                    new_st = order.subscription_state
                    if new_st == "4_paused" and old_st != "4_paused":
                        # Paused: keep the hold, no automatic retry
                        if order.mollie_retry_date:
                            order.sudo().write({"mollie_retry_date": False})
                    elif old_st == "4_paused" and new_st == "3_progress":
                        # Paused -> in progress: retry today & reset refused count for auto-retryable holds
                        if order.mollie_hold_reason in ("refused", "no_mandate", "settings"):
                            order.sudo().write({
                                "mollie_retry_date": today,
                                "mollie_refused_count": 0,
                            })
                    elif new_st in ("6_churn", "5_renewed") and old_st != new_st:
                        # Closed: NEVER commit, rollback, or call Mollie inside write().
                        # Only touch our own renewal drafts (mollie_renewal_draft=True, out_invoice,
                        # not mollie_charge_finished). If any has started/accepted/unknown, leave
                        # everything to recovery; if empty or refused, delete & clear in this tx.
                        drafts = order.invoice_ids.filtered(
                            lambda m: (
                                m.state == "draft"
                                and m.mollie_renewal_draft
                                and m.move_type == "out_invoice"
                                and not m.mollie_charge_finished
                            )
                        )
                        if not any(d.mollie_charge_state in ("started", "accepted", "unknown") for d in drafts):
                            all_orders = order | drafts.invoice_line_ids.mapped("sale_line_ids.order_id") if drafts else order
                            note_lines = [
                                f"Deleted held draft #{d.id} (amount={d.amount_total:.2f}, "
                                f"payment_id={d.mollie_payment_id or 'none'}, "
                                f"charge_ref={d.mollie_charge_ref or 'none'}, reason=subscription closed)."
                                for d in drafts
                            ]
                            note_body = "\n".join(note_lines) if note_lines else "Mollie hold cleared because subscription was closed."
                            if drafts:
                                drafts.with_context(mollie_internal_draft_op=True).sudo().unlink()
                            all_orders._mollie_clear_hold_fields(
                                reset_refused_count=True,
                                clear_payment_exception=True,
                            )
                            all_orders._mollie_close_open_activities()
                            for target_order in all_orders:
                                try:
                                    with self.env.cr.savepoint():
                                        target_order.sudo().message_post(
                                            body=note_body,
                                            subtype_xmlid="mail.mt_note",
                                        )
                                except Exception:
                                    pass
                if track_exempt and (not prev_exempt.get(order.id)) and order.mollie_exempt:
                    # Order becomes exempt: schedule retry today so next renewal posts without charge
                    if order.mollie_hold_reason in ("refused", "no_mandate", "settings"):
                        order.sudo().write({"mollie_retry_date": today})
        return res

    # -------------------------------------------------------------------------
    # Configuration & Provider Helpers
    # -------------------------------------------------------------------------
    def _is_subscription_order(self):
        """Check if this sale order includes subscription products."""
        return any(line.product_id.recurring_invoice for line in self.order_line)

    def _get_blocked_subscription_keywords(self):
        return ["churn", "closed", "cancel", "pause", "hold", "stop", "renew", "renewed", "draft"]

    def _safe_text_contains_blocked_status(self, value):
        value = (value or "").strip().lower()
        if not value:
            return False
        return any(keyword in value for keyword in self._get_blocked_subscription_keywords())

    def _is_subscription_charge_blocked(self):
        """
        Extra runtime safety check.
        Stops churned / paused / closed / cancelled subscriptions from being sent to Mollie
        even if domain filters miss some customization/version-specific field.
        """
        self.ensure_one()

        blocked_boolean_fields = [
            "is_paused",
            "paused",
            "subscription_paused",
            "to_close",
            "is_closed",
        ]
        for field_name in blocked_boolean_fields:
            if field_name in self._fields and bool(self[field_name]):
                return True

        blocked_text_fields = [
            "subscription_state",
            "subscription_status",
            "stage_category",
            "state",
        ]
        for field_name in blocked_text_fields:
            if field_name in self._fields and self._safe_text_contains_blocked_status(self[field_name]):
                return True

        if "stage_id" in self._fields and self.stage_id:
            stage_parts = [
                getattr(self.stage_id, "name", ""),
                getattr(self.stage_id, "category", ""),
                getattr(self.stage_id, "code", ""),
            ]
            stage_text = " ".join([part for part in stage_parts if part])
            if self._safe_text_contains_blocked_status(stage_text):
                return True

        today = fields.Date.today()
        for field_name in ["end_date", "date_end"]:
            if field_name in self._fields and self[field_name] and self[field_name] <= today:
                _logger.info(
                    "⏭️ Subscription %s is blocked because its end date (%s) has passed or is today.",
                    self.name, self[field_name],
                )
                return True

        return False

    def _get_mollie_recurring_company_id(self):
        """Return the company ID configured for Mollie Recurring, or None if not set."""
        param = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.mollie_recurring_company_id'
        )
        try:
            return int(param) if param else None
        except (ValueError, TypeError):
            return None

    def _is_mollie_auto_pause_enabled(self):
        """Return True when the config flag 'Pause subscription on Mollie payment failure' is enabled."""
        param = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.auto_pause_on_failure', 'False'
        )
        return str(param).strip().lower() in ('1', 'true', 'yes')

    def _is_mollie_new_renewal_flow_enabled(self):
        """Return True when the 'New renewal flow (invoice first, then charge)' switch is enabled."""
        param = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.new_renewal_flow', 'False'
        )
        return str(param).strip().lower() in ('1', 'true', 'yes')

    def _get_mollie_retry_days(self):
        """Return configured retry days after a refused charge (empty, 0, negative, or invalid => 3)."""
        param = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.retry_days'
        )
        try:
            days = int(param)
        except (ValueError, TypeError):
            return MOLLIE_DEFAULT_RETRY_DAYS
        return days if days > 0 else MOLLIE_DEFAULT_RETRY_DAYS

    def _mollie_is_order_exempt(self):
        """Return True when this subscription pays another way than Mollie."""
        self.ensure_one()
        if self.mollie_exempt:
            return True
        if "monta_ship_without_mollie" in self._fields and bool(self["monta_ship_without_mollie"]):
            return True
        return False

    def _mollie_all_orders_exempt(self):
        return bool(self) and all(order._mollie_is_order_exempt() for order in self)

    def _mollie_has_mixed_exempt(self):
        if len(self) <= 1:
            return False
        flags = [order._mollie_is_order_exempt() for order in self]
        return any(flags) and not all(flags)

    def _mollie_is_in_scope_company(self, company=None):
        """
        Return True when `company` (or the order's company) is handled by Mollie recurring:
        - If mollie_recurring_company_id is configured: strictly that company.
        - Otherwise: any company that has an active (state != 'disabled') Mollie provider.
        """
        target_company = company or (self[:1].company_id if self else self.env.company)
        if not target_company:
            return False
        mollie_company_id = self._get_mollie_recurring_company_id()
        if mollie_company_id:
            return target_company.id == mollie_company_id
        active_provider = self.env["payment.provider"].sudo().search([
            ("code", "=", "mollie"),
            ("company_id", "=", target_company.id),
            ("state", "!=", "disabled"),
        ], limit=1)
        return bool(active_provider)

    @staticmethod
    def _mollie_format_move_label(move):
        if not move:
            return "N/A"
        return move.name if (move.name and move.name != "/") else f"Draft #{move.id}"

    def _mollie_commit_cursor(self, auto_commit=None):
        """
        Commit the cursor in production using Odoo's _subscription_commit_cursor(auto_commit),
        and NEVER commit during test runs.
        """
        if auto_commit is None:
            auto_commit = not bool(config['test_enable'] or config['test_file'])
        if not auto_commit:
            return
        if hasattr(self, '_subscription_commit_cursor'):
            self._subscription_commit_cursor(auto_commit)
        else:
            self.env.cr.commit()

    def _mollie_start_fresh_transaction(self, auto_commit=None):
        """
        Start a fresh PostgreSQL snapshot after an external HTTP call in production
        (never rolls back the test cursor when auto_commit is False).
        """
        if auto_commit is None:
            auto_commit = not bool(config['test_enable'] or config['test_file'])
        if auto_commit:
            self.env.cr.rollback()
            self.env.invalidate_all()

    def _mollie_save_post_charge_result(
        self,
        callback,
        auto_commit=None,
        payment_id=None,
        charge_ref=None,
        max_attempts=MOLLIE_SAVE_RESULT_MAX_ATTEMPTS,
    ):
        """
        Persist a post-POST Mollie charge outcome (accepted, refused, 401/settings, or unknown)
        with retries on retryable PostgreSQL concurrency errors (SerializationFailure,
        LockNotAvailable, DeadlockDetected).
        - In production (auto_commit=True): rollback + invalidate_all + short wait + retry + commit.
        - In tests (auto_commit=False): uses a savepoint per try and NEVER rolls back the test transaction.
        - Returns True when saved, False when all retryable attempts fail (leaving state 'started').
        """
        if auto_commit is None:
            auto_commit = not bool(config['test_enable'] or config['test_file'])

        for attempt_idx in range(1, max_attempts + 1):
            try:
                if auto_commit:
                    callback()
                    self.env.flush_all()
                    self._mollie_commit_cursor(True)
                else:
                    with self.env.cr.savepoint():
                        callback()
                        self.env.flush_all()
                return True
            except MOLLIE_RETRYABLE_DB_ERRORS as db_err:
                _logger.warning(
                    "⚠️ Retryable DB error saving Mollie charge result "
                    "(attempt %d/%d, charge_ref=%s, payment_id=%s): %s",
                    attempt_idx, max_attempts, charge_ref, payment_id, db_err,
                )
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()
                else:
                    self.env.invalidate_all()
                if attempt_idx < max_attempts:
                    time.sleep(0.1 * attempt_idx if auto_commit else 0.01)
            except Exception:
                # Requirement 8: on a non-retryable error, roll back (only with auto_commit)
                # before raising so callers can still save 'unknown' in a clean transaction.
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()
                raise

        _logger.error(
            "❌ Exhausted %d attempts saving Mollie charge result (charge_ref=%s, payment_id=%s). "
            "Invoice stays in 'started' state for recovery and will NOT be posted.",
            max_attempts, charge_ref, payment_id,
        )
        return False

    def _mollie_clear_hold_fields(self, reset_refused_count=True, clear_payment_exception=False):
        """Clear hold metadata (and optionally payment_exception) on all orders in self."""
        if not self:
            return
        vals = {
            "mollie_hold_reason": False,
            "mollie_hold_note": False,
            "mollie_hold_since": False,
            "mollie_retry_date": False,
        }
        if reset_refused_count:
            vals["mollie_refused_count"] = 0
        if clear_payment_exception and "payment_exception" in self._fields:
            vals["payment_exception"] = False
        self.sudo().write(vals)

    def _mollie_put_on_hold(
        self,
        invoice,
        reason,
        note,
        retry_date=False,
        per_day_activity_summary=None,
    ):
        """
        Place all orders in self on HOLD while leaving `invoice` in draft.
        - Saves hold fields and ensures payment_exception = True first.
        - Posts one internal note (mail.mt_note, no customer email) per order inside a savepoint.
        - Schedules one Finance activity (or one per day when per_day_activity_summary is set)
          inside a savepoint, with HTML-escaped content.
        An error in chatter or activity creation NEVER prevents the HOLD from being saved.
        """
        now = fields.Datetime.now()
        # Bug 4: if every order already has the exact same reason & note, avoid duplicate
        # chatter notes, duplicate activities, and overwriting mollie_hold_since.
        already_same_hold = bool(self) and all(
            order.mollie_hold_reason == reason and (order.mollie_hold_note or "") == (note or "")
            for order in self
        )
        if already_same_hold:
            new_retry = retry_date or False
            for order in self:
                patch_vals = {}
                if "payment_exception" in order._fields and not order.payment_exception:
                    patch_vals["payment_exception"] = True
                if order.mollie_retry_date != new_retry:
                    patch_vals["mollie_retry_date"] = new_retry
                if patch_vals:
                    order.sudo().write(patch_vals)
            return

        hold_vals = {
            "mollie_hold_reason": reason,
            "mollie_hold_note": note,
            "mollie_hold_since": now,
            "mollie_retry_date": retry_date or False,
        }
        if "payment_exception" in self._fields:
            hold_vals["payment_exception"] = True
        self.sudo().write(hold_vals)

        inv_label = self._mollie_format_move_label(invoice)
        body = f"⏸️ Mollie renewal placed on hold ({reason}) for {inv_label}: {note}"
        for order in self:
            try:
                with self.env.cr.savepoint():
                    order.sudo().message_post(body=body, subtype_xmlid="mail.mt_note")
            except Exception as note_err:
                _logger.warning(
                    "⚠️ Failed to post internal hold note on order %s (%s): %s",
                    order.name, reason, note_err,
                )

        primary_order = self[:1]
        company = (invoice.company_id if invoice else False) or primary_order.company_id
        order_names = ", ".join(self.mapped("name"))
        activity_note = (
            f"<p>Subscription renewal <b>{escape(order_names)}</b> (Invoice: <b>{escape(inv_label)}</b>) "
            f"was placed on Mollie hold (<b>{escape(reason)}</b>).</p>"
            f"<p>{escape(note or '')}</p>"
            f"<p>The invoice remains a draft and has not been posted.</p>"
        )
        try:
            with self.env.cr.savepoint():
                if per_day_activity_summary:
                    existing = self.env["mail.activity"].sudo().search([
                        ("summary", "=", per_day_activity_summary),
                    ], limit=1)
                    if not existing:
                        primary_order.with_company(company)._mollie_schedule_finance_activity(
                            primary_order,
                            summary=per_day_activity_summary,
                            note=activity_note,
                        )
                else:
                    for order in self:
                        summary = f"Mollie Renewal Hold ({reason}): {order.name}"
                        order.with_company(order.company_id)._mollie_schedule_finance_activity(
                            order,
                            summary=summary,
                            note=activity_note,
                        )
        except Exception as act_err:
            _logger.warning(
                "⚠️ Failed to schedule Finance hold activity for %s (%s): %s",
                order_names, reason, act_err,
            )

    def _mollie_mark_charge_unknown(
        self,
        invoice,
        note,
        auto_commit=None,
        payment_id=None,
        charge_ref=None,
    ):
        """
        Mark invoice charge state as 'unknown' (saving payment_id when known),
        place order(s) on HOLD 'unknown', and commit using the retryable save helper.
        """
        inv_vals = {"mollie_charge_state": "unknown"}
        if payment_id:
            inv_vals["mollie_payment_id"] = payment_id

        def _write_unknown():
            invoice.sudo().write(inv_vals)
            self._mollie_put_on_hold(invoice, "unknown", note, retry_date=False)

        return self._mollie_save_post_charge_result(
            _write_unknown,
            auto_commit=auto_commit,
            payment_id=payment_id,
            charge_ref=charge_ref,
        )

    def _mollie_find_duplicate_renewal_date_move(self, invoice, today=None):
        """
        Step 4 (2.1): Check if any order in self already has another draft or posted (non-reversed)
        invoice with the same mollie_renewal_date and mollie_charge_state in ('started', 'accepted', 'unknown').
        Returns tuple(order, duplicate_move) or (None, None).
        """
        today = today or fields.Date.today()
        AccountMove = self.env["account.move"].sudo()
        for order in self:
            r_date = (
                order.next_invoice_date
                if ("next_invoice_date" in order._fields and order.next_invoice_date)
                else today
            )
            dup = AccountMove.search([
                ("id", "!=", invoice.id),
                ("mollie_renewal_date", "=", r_date),
                ("state", "in", ("draft", "posted")),
                ("payment_state", "!=", "reversed"),
                ("mollie_charge_state", "in", ("started", "accepted", "unknown")),
                ("invoice_line_ids.sale_line_ids.order_id", "=", order.id),
            ], limit=1)
            if dup:
                return (order, dup)
        return (None, None)

    @staticmethod
    def _mollie_is_mandate_refusal_error(err_detail):
        text = (err_detail or "").strip().lower()
        if not text:
            return False
        keywords = (
            "mandate",
            "scope is not allowed",
            "mandateid",
            "mandate_id",
        )
        return any(k in text for k in keywords)

    def _mollie_apply_refusal(
        self,
        invoice,
        status_label,
        note,
        payment_id=None,
        retry_days=None,
        now=None,
        today=None,
    ):
        """
        Shared refusal state updater (Step 4, 2.6):
        - Increments mollie_refused_count on every order in self.
        - 1st refusal (count == 1): HOLD refused, retry_date = today + retry_days, do NOT pause.
        - 2nd+ refusal in a row (count >= 2): HOLD refused, retry_date = False, Finance activity,
          and pause subscription (4_paused) ONLY when 'Pause subscription on Mollie payment failure' is ON.
        """
        now = now or fields.Datetime.now()
        today = today or fields.Date.today()
        primary_order = self[:1]
        if retry_days is None:
            retry_days = primary_order._get_mollie_retry_days()

        inv_vals = {"mollie_charge_state": "refused"}
        if payment_id:
            inv_vals["mollie_payment_id"] = payment_id
        invoice.sudo().write(inv_vals)

        new_counts = {o.id: (o.mollie_refused_count or 0) + 1 for o in self}
        is_second_or_more = any(c >= 2 for c in new_counts.values())
        retry_date = False if is_second_or_more else (today + datetime.timedelta(days=retry_days))

        auto_pause = is_second_or_more and primary_order._is_mollie_auto_pause_enabled()
        paused_orders = self.env["sale.order"]

        for order in self:
            o_vals = {
                "mollie_last_payment_status": status_label,
                "mollie_last_payment_paid": False,
                "mollie_last_payment_checked_at": now,
                "mollie_refused_count": new_counts[order.id],
            }
            if payment_id:
                o_vals["last_payment_id"] = payment_id
            if auto_pause and "subscription_state" in order._fields and order.subscription_state != "4_paused":
                o_vals["subscription_state"] = "4_paused"
                paused_orders |= order
            order.sudo().with_context(mollie_hold_transition_handled=True).write(o_vals)

        self._mollie_put_on_hold(
            invoice,
            "refused",
            note,
            retry_date=retry_date,
        )

        if is_second_or_more:
            inv_label = self._mollie_format_move_label(invoice)
            for order in self:
                try:
                    with self.env.cr.savepoint():
                        order.with_company(order.company_id)._mollie_schedule_finance_activity(
                            order,
                            summary=f"Mollie Renewal 2nd Refusal: {order.name}",
                            note=(
                                f"<p>Subscription <b>{escape(order.name or '')}</b> (Invoice: <b>{escape(inv_label)}</b>) "
                                f"was refused by Mollie for the <b>{new_counts[order.id]}</b> time in a row. "
                                f"No further automatic retry is scheduled.</p>"
                                f"<p>{escape(note or '')}</p>"
                            ),
                        )
                except Exception:
                    pass

        for order in paused_orders:
            try:
                with self.env.cr.savepoint():
                    order.sudo().message_post(
                        body="⏸️ Subscription automatically paused after 2nd consecutive Mollie renewal refusal.",
                        subtype_xmlid="mail.mt_note",
                    )
            except Exception:
                pass

    def _mollie_lock_orders_and_invoice(self, invoice):
        """
        Lock sale.order rows (ordered by id ASC) and then the account.move row with
        FOR NO KEY UPDATE NOWAIT inside a savepoint, returning the latest DB row for
        account.move: (id, state, mollie_charge_state, mollie_charge_attempt, mollie_payment_id).
        """
        self.env.flush_all()
        sorted_order_ids = tuple(sorted(self.ids))
        with self.env.cr.savepoint():
            self.env.cr.execute(
                "SELECT id FROM sale_order WHERE id IN %s ORDER BY id FOR NO KEY UPDATE NOWAIT",
                (sorted_order_ids,),
            )
            self.env.cr.execute(
                "SELECT id, state, mollie_charge_state, mollie_charge_attempt, mollie_payment_id "
                "FROM account_move WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                (invoice.id,),
            )
            return self.env.cr.fetchone()

    def _is_mollie_test_key_required(self, provider=None):
        """
        Return True whenever live Mollie API keys must be blocked:
        - database.is_neutralized is True (automatically set by Odoo.sh on staging/dev)
        - mollie_recurring_payments.require_test_key is True
        - Mollie payment.provider state is not 'enabled' (e.g. 'test' or 'disabled')
        """
        ICP = self.env['ir.config_parameter'].sudo()
        is_neutralized = str(ICP.get_param('database.is_neutralized', 'False')).strip().lower() in ('1', 'true', 'yes')
        require_test = str(ICP.get_param('mollie_recurring_payments.require_test_key', 'False')).strip().lower() in ('1', 'true', 'yes')
        if is_neutralized or require_test:
            return True
        if provider and provider.state != 'enabled':
            return True
        return False

    def _mollie_get_safe_api_key(self, provider, for_charge=True):
        """
        Validate the Mollie provider state and API key before making API requests.
        Odoo 18 payment_mollie stores a single `mollie_api_key` field regardless of state.
        Safety rules:
        - If provider is missing or disabled (when charging), block completely.
        - If non-production (database.is_neutralized / require_test_key) or provider.state != 'enabled',
          ONLY accept an API key starting with 'test_'; refuse any live key and log clearly.

        Returns:
            tuple(api_key_or_None, block_reason_or_None)
        """
        if not provider:
            return (None, "No Mollie payment provider configured for this company.")
        if for_charge and provider.state == "disabled":
            return (None, f"Mollie provider '{provider.name}' is disabled (state='disabled').")

        api_key = (getattr(provider, "mollie_api_key", False) or "").strip()
        if not api_key:
            return (None, f"Mollie API key is empty on provider '{provider.name}'.")

        if self._is_mollie_test_key_required(provider=provider):
            if not api_key.startswith("test_"):
                ICP = self.env['ir.config_parameter'].sudo()
                is_neutralized = ICP.get_param('database.is_neutralized', 'False')
                require_test = ICP.get_param('mollie_recurring_payments.require_test_key', 'False')
                return (
                    None,
                    f"Non-test Mollie API key blocked in non-production/test mode "
                    f"(provider.state={provider.state!r}, database.is_neutralized={is_neutralized!r}, "
                    f"require_test_key={require_test!r}). Key must start with 'test_'.",
                )

        return (api_key, None)

    def _mollie_get_finance_activity_user(self):
        """
        Resolve the res.users assignee for Finance To-Do activities:
        1. Configured mollie_recurring_payments.finance_user_id
        2. Active user in configured mollie_recurring_payments.finance_group_id
        3. Active user in Accounting Manager / Billing group (company-scoped when possible)
        4. Fallback to order salesperson or current user.
        """
        ICP = self.env['ir.config_parameter'].sudo()
        Users = self.env['res.users'].sudo()
        company = self.company_id if len(self) == 1 and self.company_id else self.env.company
        bot_user = self.env.ref('base.user_root', raise_if_not_found=False)
        bot_id = bot_user.id if bot_user else 1

        # 1. Explicit configured user
        user_param = ICP.get_param('mollie_recurring_payments.finance_user_id')
        if user_param:
            try:
                user = Users.browse(int(user_param))
                if user.exists() and user.active:
                    return user
            except (ValueError, TypeError):
                pass

        # 2. Explicit configured group
        def _pick_user_from_group(group):
            if not group or not group.exists():
                return Users.browse()
            candidates = group.users.filtered(lambda u: u.active and not u.share and u.id != bot_id)
            in_company = candidates.filtered(lambda u: company in u.company_ids or u.company_id == company)
            return (in_company or candidates).sorted('id')[:1]

        group_param = ICP.get_param('mollie_recurring_payments.finance_group_id')
        if group_param:
            try:
                grp = self.env['res.groups'].sudo().browse(int(group_param))
                user = _pick_user_from_group(grp)
                if user:
                    return user
            except (ValueError, TypeError):
                pass

        # 3. Standard Accounting Manager / Billing groups
        for xmlid in ('account.group_account_manager', 'account.group_account_invoice'):
            grp = self.env.ref(xmlid, raise_if_not_found=False)
            user = _pick_user_from_group(grp)
            if user:
                return user

        # 4. Safe fallback
        if len(self) == 1 and self.user_id and self.user_id.active:
            return self.user_id
        return self.env.user

    def _mollie_schedule_finance_activity(self, record, summary, note):
        """
        Create a mail.activity To-Do for Finance on `record` (invoice preferred, else sale.order).
        Idempotent by (res_model, res_id, summary) so duplicate webhooks/polls never duplicate tasks.
        """
        target = record if (record and hasattr(record, 'activity_schedule')) else self
        if not target or not hasattr(target, 'activity_schedule'):
            return self.env['mail.activity']

        Activity = self.env['mail.activity'].sudo()
        existing = Activity.search([
            ('res_model', '=', target._name),
            ('res_id', '=', target.id),
            ('summary', '=', summary),
        ], limit=1)
        if existing:
            return existing

        user = self._mollie_get_finance_activity_user()
        todo_type = self.env.ref('mail.mail_activity_data_todo', raise_if_not_found=False)
        if not todo_type:
            todo_type = self.env['mail.activity.type'].sudo().search([], limit=1)

        if not todo_type:
            _logger.warning("⚠️ Could not create Finance mail.activity (no mail.activity.type found).")
            return Activity.browse()

        return target.sudo().activity_schedule(
            activity_type_id=todo_type.id,
            summary=summary,
            note=note,
            user_id=user.id,
            date_deadline=fields.Date.context_today(self),
        )

    def _mollie_is_payment_auto_reversible(self, payment, tx=None):
        """
        Return True ONLY if `payment` was created by the new payment.transaction flow on the
        Mollie provider's configured journal using the Mollie payment method line.
        Legacy pre-upgrade payments (e.g. Manual Payment on Rabobank journal 13 / 113002)
        return False so Finance can review them manually without risking double-reversals.
        """
        payment = payment.sudo()
        pay_tx = (
            payment.payment_transaction_id
            if 'payment_transaction_id' in payment._fields
            else self.env['payment.transaction']
        )
        if not pay_tx and tx and tx.payment_id == payment:
            pay_tx = tx
        if not pay_tx or pay_tx.provider_code != 'mollie' or not pay_tx.mollie_subscription_order_id:
            return False

        provider = pay_tx.provider_id
        if not provider or not provider.journal_id or payment.journal_id != provider.journal_id:
            return False
        if not payment.payment_method_line_id or payment.payment_method_line_id.payment_provider_id != provider:
            return False
        return True

    def _get_mollie_webhook_url(self):
        """Build the public subscription webhook URL from web.base.url, or False if local/unset."""
        base_url = (
            self.env['ir.config_parameter'].sudo().get_param('web.base.url') or ''
        ).strip().rstrip('/')
        if not base_url or not base_url.startswith(('http://', 'https://')):
            return False
        lower_url = base_url.lower()
        if '://localhost' in lower_url or '://127.0.0.1' in lower_url:
            return False
        return f"{base_url}/mollie/subscription/webhook"

    def _get_mollie_provider(self, company=None):
        """Resolve the Mollie payment.provider strictly scoped to the given company."""
        if company is None:
            company = self.company_id if len(self) == 1 and self.company_id else self.env.company
        providers = self.env["payment.provider"].sudo().search([
            ("code", "=", "mollie"),
            ("company_id", "=", company.id),
        ])
        return providers.filtered(lambda p: p.state != "disabled")[:1] or providers[:1]

    def _get_mollie_payment_method(self, provider, mollie_method_code=None):
        """
        Resolve an Odoo payment.method record suitable for creating a payment.transaction
        for the Mollie provider. Never hardcodes database IDs.
        """
        PaymentMethod = self.env["payment.method"].sudo()
        provider_methods = provider.payment_method_ids
        candidate_codes = MOLLIE_METHOD_CODE_MAP.get((mollie_method_code or "").lower(), ())
        if mollie_method_code and mollie_method_code.lower() not in candidate_codes:
            candidate_codes = tuple(candidate_codes) + (mollie_method_code.lower(),)

        if candidate_codes:
            for code in candidate_codes:
                matched = provider_methods.filtered(lambda m, c=code: m.code == c)[:1]
                if matched:
                    return matched
            matched = PaymentMethod.search([("code", "in", list(candidate_codes)), ("active", "in", [True, False])], limit=1)
            if matched:
                return matched

        method = provider_methods.filtered("active")[:1] or provider_methods[:1]
        if method:
            return method
        return PaymentMethod.search([("active", "in", [True, False])], limit=1)

    # -------------------------------------------------------------------------
    # Domains
    # -------------------------------------------------------------------------
    def _mollie_subscription_base_domain(self, today=None):
        today = today or fields.Date.today()
        domain = [
            ("plan_id", "!=", False),
            ("next_invoice_date", "=", today),
            ("state", "in", ["sale", "done"]),
            ("partner_id.mollie_mandate_id", "!=", False),
            ("partner_id.mollie_mandate_status", "=", "valid"),
        ]

        mollie_company_id = self._get_mollie_recurring_company_id()
        if mollie_company_id:
            domain = [("company_id", "=", mollie_company_id)] + domain

        exclude_states = [
            "churn", "churned", "closed", "cancelled", "canceled", "done", "paused", "pause",
            "4_paused", "6_churn", "renewed", "2_renewal", "4_renewed", "renewal", "draft", "1_draft",
        ]

        if "subscription_state" in self._fields:
            domain += [("subscription_state", "not in", exclude_states)]
        if "subscription_status" in self._fields:
            domain += [("subscription_status", "not in", exclude_states)]
        if "stage_category" in self._fields:
            domain += [("stage_category", "not in", exclude_states)]
        if "is_subscription" in self._fields:
            domain += [("is_subscription", "=", True)]
        if "is_paused" in self._fields:
            domain += [("is_paused", "=", False)]
        if "paused" in self._fields:
            domain += [("paused", "=", False)]
        if "subscription_paused" in self._fields:
            domain += [("subscription_paused", "=", False)]
        if "to_close" in self._fields:
            domain += [("to_close", "=", False)]
        if "is_closed" in self._fields:
            domain += [("is_closed", "=", False)]

        for field_name in ["end_date", "date_end"]:
            if field_name in self._fields:
                domain += ["|", (field_name, "=", False), (field_name, ">", today)]

        return domain

    def _mollie_subscription_status_refresh_domain(self):
        """
        Domain for fast (every 5 min) polling of non-terminal Mollie renewal payments
        (open / pending / authorized / empty status, plus paid orders missing amount).
        Recently paid orders are NOT polled every 5 minutes — they are checked at most once
        per 24h for up to 60 days in _mollie_paid_chargeback_check_domains().
        """
        domain = [
            ("last_payment_id", "!=", False),
            ("state", "in", ["sale", "done"]),
            "|",
                ("mollie_last_payment_status", "=", False),
                "|",
                    ("mollie_last_payment_status", "not in", ["paid", "failed", "canceled", "expired", "charged_back"]),
                    "&",
                        ("mollie_last_payment_status", "=", "paid"),
                        ("mollie_last_payment_amount", "=", 0.0),
        ]

        mollie_company_id = self._get_mollie_recurring_company_id()
        if mollie_company_id:
            domain = [("company_id", "=", mollie_company_id)] + domain

        return domain

    def _mollie_paid_tx_chargeback_domain(self, now=None):
        """
        Domain for payment.transaction records paid within the last 60 days that have not
        been checked in the last 24 hours, so SEPA/card chargebacks are caught even if a
        webhook was missed or a newer renewal has already updated sale.order.last_payment_id.
        """
        now = now or fields.Datetime.now()
        window_start = now - datetime.timedelta(days=MOLLIE_CHARGEBACK_WINDOW_DAYS)
        recheck_cutoff = now - datetime.timedelta(hours=MOLLIE_PAID_RECHECK_HOURS)

        domain = [
            ("provider_id.code", "=", "mollie"),
            ("mollie_subscription_order_id", "!=", False),
            ("provider_reference", "!=", False),
            ("state", "=", "done"),
            ("mollie_chargeback_status", "!=", "full"),
            "|",
                ("mollie_paid_at", ">=", window_start),
                "&", ("mollie_paid_at", "=", False), ("create_date", ">=", window_start),
            "|",
                ("mollie_last_checked_at", "=", False),
                ("mollie_last_checked_at", "<=", recheck_cutoff),
        ]
        mollie_company_id = self._get_mollie_recurring_company_id()
        if mollie_company_id:
            domain = [("company_id", "=", mollie_company_id)] + domain
        return domain

    def _mollie_legacy_paid_order_chargeback_domain(self, now=None):
        """
        Fallback domain for paid subscription orders within the last 60 days (including
        renewals created before payment.transaction tracking was introduced) that have not
        been checked in the last 24 hours.
        """
        now = now or fields.Datetime.now()
        window_start_dt = now - datetime.timedelta(days=MOLLIE_CHARGEBACK_WINDOW_DAYS)
        window_start_date = fields.Date.today() - datetime.timedelta(days=MOLLIE_CHARGEBACK_WINDOW_DAYS)
        recheck_cutoff = now - datetime.timedelta(hours=MOLLIE_PAID_RECHECK_HOURS)

        domain = [
            ("last_payment_id", "!=", False),
            ("state", "in", ["sale", "done"]),
            ("mollie_last_payment_status", "=", "paid"),
            "|",
                ("mollie_last_payment_paid_at", ">=", window_start_dt),
                "&",
                    ("mollie_last_payment_paid_at", "=", False),
                    ("mollie_last_charged_date", ">=", window_start_date),
            "|",
                ("mollie_last_payment_checked_at", "=", False),
                ("mollie_last_payment_checked_at", "<=", recheck_cutoff),
        ]
        mollie_company_id = self._get_mollie_recurring_company_id()
        if mollie_company_id:
            domain = [("company_id", "=", mollie_company_id)] + domain
        return domain

    # -------------------------------------------------------------------------
    # HTTP Helper
    # -------------------------------------------------------------------------
    def _mollie_api_request(self, method, url, headers=None, json=None, timeout=15, max_retries=3, idempotency_key=None):
        """
        Wrapper for Mollie API calls with 429 retry handling and Idempotency support.
        """
        headers = dict(headers or {})
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        last_response = None
        for attempt in range(max_retries + 1):
            try:
                response = requests.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json,
                    timeout=timeout,
                )
                last_response = response

                if response.status_code != 429:
                    return response

                retry_after = response.headers.get("Retry-After")
                try:
                    wait_seconds = int(retry_after) if retry_after else MOLLIE_MAX_429_WAIT_SECONDS
                except Exception:
                    wait_seconds = MOLLIE_MAX_429_WAIT_SECONDS
                wait_seconds = max(1, min(wait_seconds, MOLLIE_MAX_429_WAIT_SECONDS))

                _logger.warning(
                    "⚠️ Mollie rate limit hit on %s %s. Attempt %s/%s. Waiting %s seconds.",
                    method, url, attempt + 1, max_retries + 1, wait_seconds,
                )

                if attempt >= max_retries:
                    return response

                time.sleep(wait_seconds)

            except requests.RequestException:
                if attempt >= max_retries:
                    raise
                wait_seconds = 5 * (attempt + 1)
                _logger.warning(
                    "⚠️ Mollie request exception on %s %s. Retrying in %s seconds.",
                    method, url, wait_seconds,
                )
                time.sleep(wait_seconds)

        return last_response

    # -------------------------------------------------------------------------
    # Confirm flow: fetch mandate after confirm
    # -------------------------------------------------------------------------
    def action_confirm(self):
        res = super().action_confirm()
        for order in self:
            if not order._is_subscription_order():
                continue

            mollie_provider = order._get_mollie_provider(company=order.company_id)
            if mollie_provider and mollie_provider.mollie_api_key:
                order.partner_id.action_fetch_mollie_mandate()

            if order.partner_id.mollie_mandate_status == "no_recurring_scope":
                order.partner_id._mollie_notify_no_recurring_scope(orders=order)
        return res

    # -------------------------------------------------------------------------
    # Invoice creation hook: tag automatic renewal drafts under the new flow
    # -------------------------------------------------------------------------
    def _create_invoices(self, grouped=False, final=False, date=None):
        moves = super()._create_invoices(grouped=grouped, final=final, date=date)
        if (
            moves
            and self.env.context.get("recurring_automatic")
            and self._is_mollie_new_renewal_flow_enabled()
        ):
            for move in moves:
                if move.state != "draft":
                    continue
                move_orders = self & move.invoice_line_ids.mapped("sale_line_ids.order_id")
                if not move_orders:
                    move_orders = self
                if (
                    move_orders._mollie_is_in_scope_company(company=move.company_id)
                    and not move_orders._mollie_all_orders_exempt()
                ):
                    move.sudo().write({"mollie_renewal_draft": True})
        return moves

    # -------------------------------------------------------------------------
    # New invoice-first renewal flow: charge inside _process_auto_invoice
    # -------------------------------------------------------------------------
    def _process_auto_invoice(self, invoice):
        """
        Invoice-first Mollie recurring renewal charge (behind 'New renewal flow' switch).
        When the switch is OFF, delegates directly to standard Odoo _process_auto_invoice.
        """
        if not self or not invoice:
            return super()._process_auto_invoice(invoice)

        # Bug 2d: Even when the switch is OFF, never blindly post a protected/held/new-flow draft
        if not self._is_mollie_new_renewal_flow_enabled():
            if (
                invoice.mollie_charge_state in ("started", "accepted", "unknown")
                or invoice.mollie_renewal_draft
                or any(o.mollie_hold_reason for o in self)
            ):
                _logger.warning(
                    "⏭️ Switch is OFF: refusing to blindly post protected/held renewal draft %s "
                    "(charge_state=%s, mollie_renewal_draft=%s).",
                    invoice.id, invoice.mollie_charge_state, invoice.mollie_renewal_draft,
                )
                return
            return super()._process_auto_invoice(invoice)

        company = invoice.company_id or self[:1].company_id
        if not self._mollie_is_in_scope_company(company=company):
            return super()._process_auto_invoice(invoice)

        if self._mollie_all_orders_exempt():
            return super()._process_auto_invoice(invoice)

        if invoice.mollie_charge_state in ("started", "accepted", "unknown"):
            _logger.info(
                "⏭️ Invoice %s already has mollie_charge_state='%s' — skipping Mollie charge.",
                invoice.id, invoice.mollie_charge_state,
            )
            return

        # Pre-charge guard (Bug 3 + Step 3 #9): draft already carrying a Mollie payment ID (not refused)
        # -> set mollie_charge_state='unknown' together with HOLD unknown so Step 3 recovery looks it up.
        if invoice.mollie_payment_id and invoice.mollie_charge_state != "refused":
            inv_unknown_vals = {"mollie_charge_state": "unknown"}
            if not invoice.mollie_charge_started_at:
                inv_unknown_vals["mollie_charge_started_at"] = invoice.create_date or fields.Datetime.now()
            invoice.sudo().write(inv_unknown_vals)
            self._mollie_put_on_hold(
                invoice,
                "unknown",
                f"Draft invoice already has Mollie payment {invoice.mollie_payment_id} (charge_state={invoice.mollie_charge_state or 'empty'}).",
                retry_date=False,
            )
            return

        auto_commit = not bool(config['test_enable'] or config['test_file'])
        today = fields.Date.today()
        daily_settings_summary = f"Mollie Renewal Settings Error ({company.name}, {today.isoformat()})"
        next_day_retry = today + datetime.timedelta(days=1)

        # --- Stage 1: Mixed exempt check ---
        if self._mollie_has_mixed_exempt():
            self._mollie_put_on_hold(
                invoice,
                "blocked",
                "Consolidated invoice mixes Mollie-exempt and non-exempt subscriptions.",
                retry_date=False,
            )
            return

        # --- Stage 2: Pre-charge checks ---
        # 2a. Credit note or non-positive invoice total
        precision = (invoice.currency_id.rounding if invoice.currency_id else 0.01) or 0.01
        if invoice.move_type != "out_invoice" or float_compare(
            invoice.amount_total, 0.0, precision_rounding=precision
        ) <= 0:
            self._mollie_put_on_hold(
                invoice,
                "credit",
                f"Invoice has move_type='{invoice.move_type}' and amount_total={invoice.amount_total:.2f}.",
                retry_date=False,
            )
            return

        # 2b. Negative quantity on any product/invoice line
        regular_lines = invoice.invoice_line_ids.filtered(
            lambda l: not l.display_type or l.display_type == "product"
        )
        if any(float_compare(line.quantity, 0.0, precision_digits=4) < 0 for line in regular_lines):
            self._mollie_put_on_hold(
                invoice,
                "credit",
                "Draft invoice contains a line with a negative quantity.",
                retry_date=False,
            )
            return

        # 2c. Invoice total higher than sum of order totals (+0.02 rounding tolerance)
        orders_total = sum(self.mapped("amount_total"))
        if float_compare(invoice.amount_total, orders_total + 0.02, precision_digits=2) > 0:
            self._mollie_put_on_hold(
                invoice,
                "amount",
                f"Draft invoice total ({invoice.amount_total:.2f}) exceeds subscription total ({orders_total:.2f}) by more than 0.02.",
                retry_date=False,
            )
            return

        # 2d. Blocked subscription check
        blocked_orders = self.filtered(lambda o: o._is_subscription_charge_blocked())
        if blocked_orders:
            self._mollie_put_on_hold(
                invoice,
                "blocked",
                f"Subscription charge blocked for: {', '.join(blocked_orders.mapped('name'))}.",
                retry_date=False,
            )
            return

        # 2e. Provider, API key, journal & Mollie inbound payment method line check
        primary_order = self[:1]
        provider = primary_order._get_mollie_provider(company=company)
        api_key, block_reason = primary_order._mollie_get_safe_api_key(provider, for_charge=True)
        if not api_key:
            self._mollie_put_on_hold(
                invoice,
                "settings",
                block_reason or "Mollie provider or API key is not configured/allowed.",
                retry_date=next_day_retry,
                per_day_activity_summary=daily_settings_summary,
            )
            return

        if not provider.journal_id:
            self._mollie_put_on_hold(
                invoice,
                "settings",
                f"Mollie payment provider '{provider.name}' has no Payment Journal configured.",
                retry_date=next_day_retry,
                per_day_activity_summary=daily_settings_summary,
            )
            return

        mollie_method_lines = provider.journal_id.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == provider
        )
        if not mollie_method_lines:
            self._mollie_put_on_hold(
                invoice,
                "settings",
                f"Journal '{provider.journal_id.display_name}' has no inbound payment method line linked to Mollie provider '{provider.name}'.",
                retry_date=next_day_retry,
                per_day_activity_summary=daily_settings_summary,
            )
            return

        # 2f. Consolidated orders must share the same Mollie customer ID
        if len(self) > 1:
            customer_ids = {order.partner_id.mollie_customer_id or False for order in self}
            if len(customer_ids) > 1:
                self._mollie_put_on_hold(
                    invoice,
                    "blocked",
                    "Consolidated invoice combines subscriptions with different Mollie customer IDs.",
                    retry_date=False,
                )
                return

        # 2g. Same-day accepted charge guard (linked to another invoice -> blocked; unlinked -> unknown)
        AccountMove = self.env["account.move"].sudo()
        Tx = self.env["payment.transaction"].sudo()
        for order in self:
            if (
                order.mollie_last_charged_date == today
                and order.last_payment_id
                and order.mollie_last_payment_status in MOLLIE_ACCEPTED_STATUSES
            ):
                linked_moves = AccountMove.search([("mollie_payment_id", "=", order.last_payment_id)])
                existing_tx = Tx.search([
                    ("provider_reference", "=", order.last_payment_id),
                    ("provider_id.code", "=", "mollie"),
                ], limit=1)
                if existing_tx and existing_tx.invoice_ids:
                    linked_moves |= existing_tx.invoice_ids

                other_moves = linked_moves - invoice
                if other_moves:
                    other_labels = ", ".join(self._mollie_format_move_label(m) for m in other_moves)
                    self._mollie_put_on_hold(
                        invoice,
                        "blocked",
                        f"Second renewal on the same day: order {order.name} was already charged today via {order.last_payment_id} for {other_labels}.",
                        retry_date=False,
                    )
                    return
                if invoice in linked_moves:
                    inv_unknown_vals = {
                        "mollie_charge_state": "unknown",
                        "mollie_payment_id": invoice.mollie_payment_id or order.last_payment_id,
                    }
                    if not invoice.mollie_charge_started_at:
                        inv_unknown_vals["mollie_charge_started_at"] = invoice.create_date or fields.Datetime.now()
                    invoice.sudo().write(inv_unknown_vals)
                    self._mollie_put_on_hold(
                        invoice,
                        "unknown",
                        f"Order {order.name} was already charged today via {order.last_payment_id} (status={order.mollie_last_payment_status}) for this same invoice.",
                        retry_date=False,
                    )
                    return
                if not linked_moves:
                    self._mollie_put_on_hold(
                        invoice,
                        "unknown",
                        f"Order {order.name} was already charged today via {order.last_payment_id} (status={order.mollie_last_payment_status}) with no linked invoice.",
                        retry_date=False,
                    )
                    return

        # 2g2. Duplicate mollie_renewal_date check (Step 4, 2.1): never charge twice for the same renewal date
        dup_order, dup_move = self._mollie_find_duplicate_renewal_date_move(invoice, today=today)
        if dup_move:
            self._mollie_put_on_hold(
                invoice,
                "blocked",
                f"Order {dup_order.name} already has invoice {self._mollie_format_move_label(dup_move)} "
                f"for renewal date {dup_move.mollie_renewal_date} (charge_state={dup_move.mollie_charge_state}).",
                retry_date=False,
            )
            return

        # 2h. Usable mandate check (sync once from Mollie if customer_id exists)
        partner = primary_order.partner_id
        def _has_usable_mandate(p):
            return bool(p.mollie_customer_id and p.mollie_mandate_id and p.mollie_mandate_status == "valid")

        if not _has_usable_mandate(partner) and partner.mollie_customer_id:
            partner.action_fetch_mollie_mandate()
            partner.invalidate_recordset(["mollie_mandate_id", "mollie_mandate_status"])

        if not _has_usable_mandate(partner):
            self._mollie_put_on_hold(
                invoice,
                "no_mandate",
                f"No usable Mollie recurring mandate for partner {partner.name} (status={partner.mollie_mandate_status or 'missing'}).",
                retry_date=next_day_retry,
            )
            return

        # --- Stage 3 & 4: Lock BOTH sale_order and account_move in fixed order, then re-read charge state ---
        move_row = self._mollie_lock_orders_and_invoice(invoice)
        invoice.invalidate_recordset([
            "state", "mollie_charge_state", "mollie_charge_attempt", "mollie_payment_id",
        ])
        if not move_row or move_row[1] != "draft":
            _logger.info("⏭️ Invoice %s is no longer a draft under lock — skipping Mollie charge.", invoice.id)
            return

        db_charge_state = move_row[2]
        db_charge_attempt = move_row[3] or 0
        db_payment_id = move_row[4]
        if db_charge_state in ("started", "accepted", "unknown"):
            _logger.info(
                "⏭️ Invoice %s already has mollie_charge_state='%s' — skipping charge (will be handled by recovery).",
                invoice.id, db_charge_state,
            )
            return

        if db_payment_id and db_charge_state != "refused":
            inv_unknown_vals = {"mollie_charge_state": "unknown"}
            if not invoice.mollie_charge_started_at:
                inv_unknown_vals["mollie_charge_started_at"] = invoice.create_date or fields.Datetime.now()
            invoice.sudo().write(inv_unknown_vals)
            self._mollie_put_on_hold(
                invoice,
                "unknown",
                f"Draft invoice already has Mollie payment {db_payment_id} under lock (charge_state={db_charge_state or 'empty'}).",
                retry_date=False,
            )
            return

        if db_charge_attempt >= MOLLIE_MAX_CHARGE_ATTEMPTS:
            self._mollie_put_on_hold(
                invoice,
                "blocked",
                f"Maximum {MOLLIE_MAX_CHARGE_ATTEMPTS} Mollie charge attempts reached for {self._mollie_format_move_label(invoice)}.",
                retry_date=False,
            )
            return

        # Re-check duplicate mollie_renewal_date under the lock (Step 4, 2.1)
        dup_order, dup_move = self._mollie_find_duplicate_renewal_date_move(invoice, today=today)
        if dup_move:
            self._mollie_put_on_hold(
                invoice,
                "blocked",
                f"Order {dup_order.name} already has invoice {self._mollie_format_move_label(dup_move)} "
                f"for renewal date {dup_move.mollie_renewal_date} (charge_state={dup_move.mollie_charge_state}).",
                retry_date=False,
            )
            return

        # --- Stage 5 & 6: Build EVERYTHING before Commit #1 (zero ORM/SQL between Commit #1 and POST!) ---
        # Supports at most ONE immediate retry with an alternate usable mandate after HTTP 4xx mandate error (2.6).
        amount = round(invoice.amount_total, 2)
        currency_name = (invoice.currency_id.name if invoice.currency_id else None) or primary_order.currency_id.name or "EUR"
        renewal_date = (
            primary_order.next_invoice_date
            if ("next_invoice_date" in primary_order._fields and primary_order.next_invoice_date)
            else today
        )
        webhook_url = primary_order._get_mollie_webhook_url()
        order_names_str = ", ".join(self.mapped("name"))
        retry_days = primary_order._get_mollie_retry_days()
        invoice_id = invoice.id
        company_id = company.id
        charged_customer_id = partner.mollie_customer_id
        current_mandate_id = partner.mollie_mandate_id
        order_ids_list = list(self.ids)
        primary_order_id = primary_order.id
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        mandate_retried = False
        while True:
            attempt = db_charge_attempt + 1
            charge_ref = f"{invoice_id}-{attempt}"
            started_at = fields.Datetime.now()
            idempotency_key = f"mollie-renewal-{charge_ref}"

            payload = {
                "amount": {"currency": currency_name, "value": f"{amount:.2f}"},
                "customerId": charged_customer_id,
                "mandateId": current_mandate_id,
                "description": f"Subscription renewal for {order_names_str}",
                "sequenceType": "recurring",
                "metadata": {
                    "charge_ref": charge_ref,
                    "invoice_id": invoice_id,
                    "order_id": primary_order_id,
                    "order_ids": order_ids_list,
                    "company_id": company_id,
                    "renewal_date": renewal_date.isoformat(),
                },
            }
            if webhook_url:
                payload["webhookUrl"] = webhook_url

            invoice.sudo().write({
                "mollie_charge_attempt": attempt,
                "mollie_charge_ref": charge_ref,
                "mollie_charge_started_at": started_at,
                "mollie_renewal_date": renewal_date,
                "mollie_charge_customer_id": charged_customer_id,
                "mollie_charge_state": "started",
                "mollie_unresolved_alerted": False,
            })
            self.env.flush_all()
            self._mollie_commit_cursor(auto_commit)  # Commit #1

            # --- Stage 6: POST to Mollie (NO ORM reads and NO SQL between Commit #1 and Mollie's answer!) ---
            response = None
            post_error = None
            try:
                response = primary_order._mollie_api_request(
                    method="POST",
                    url="https://api.mollie.com/v2/payments",
                    json=payload,
                    headers=headers,
                    idempotency_key=idempotency_key,
                )
            except Exception as req_err:
                post_error = req_err
                _logger.exception(
                    "⚠️ Mollie POST exception for invoice %s (charge_ref=%s) — marking unknown: %s",
                    invoice_id, charge_ref, req_err,
                )

            # Start a fresh DB snapshot before the first read or write after the POST (Bug 1b)
            self._mollie_start_fresh_transaction(auto_commit)

            if post_error is not None:
                self._mollie_mark_charge_unknown(
                    invoice,
                    f"Mollie API request failed (charge_ref={charge_ref}): {post_error}",
                    auto_commit=auto_commit,
                    charge_ref=charge_ref,
                )
                return

            if response is None:
                self._mollie_mark_charge_unknown(
                    invoice,
                    f"Mollie API returned no response (charge_ref={charge_ref}).",
                    auto_commit=auto_commit,
                    charge_ref=charge_ref,
                )
                return

            status_code = getattr(response, "status_code", None)

            # --- Stage 7: Classify answer & persist through retryable save helper ---
            # 7A. HTTP 401 -> settings (not charged)
            if status_code == 401:
                def _save_401():
                    invoice.sudo().write({"mollie_charge_state": "refused"})
                    self._mollie_put_on_hold(
                        invoice,
                        "settings",
                        f"Mollie API returned HTTP 401 Unauthorized (charge_ref={charge_ref}). Check the API key.",
                        retry_date=next_day_retry,
                        per_day_activity_summary=daily_settings_summary,
                    )

                self._mollie_save_post_charge_result(
                    _save_401, auto_commit=auto_commit, charge_ref=charge_ref
                )
                return

            # 7B. HTTP 400 / 403 / 404 / 410 / 422 -> Refused (with optional 1x mandate-error retry)
            if status_code in MOLLIE_REFUSED_HTTP_STATUSES:
                err_detail = ""
                try:
                    err_data = response.json() if response.content else {}
                    if isinstance(err_data, dict):
                        err_detail = err_data.get("detail") or err_data.get("title") or str(err_data)
                    else:
                        err_detail = str(err_data)
                except Exception:
                    err_detail = (getattr(response, "text", "") or "")[:500]

                # Step 4 (2.6): Direct second try with another usable mandate ONLY after HTTP 4xx mandate error
                if (
                    not mandate_retried
                    and attempt < MOLLIE_MAX_CHARGE_ATTEMPTS
                    and self._mollie_is_mandate_refusal_error(err_detail)
                    and partner.mollie_customer_id
                ):
                    try:
                        partner.action_fetch_mollie_mandate()
                        partner.invalidate_recordset(["mollie_mandate_id", "mollie_mandate_status"])
                    except Exception as sync_err:
                        _logger.warning("⚠️ Mandate resync after HTTP %s failed: %s", status_code, sync_err)

                    new_mandate_id = partner.mollie_mandate_id
                    if (
                        partner.mollie_mandate_status == "valid"
                        and new_mandate_id
                        and new_mandate_id != current_mandate_id
                    ):
                        _logger.info(
                            "🔄 Mandate error on %s (%s) — found alternate usable mandate %s; retrying once.",
                            charge_ref, current_mandate_id, new_mandate_id,
                        )
                        mandate_retried = True
                        current_mandate_id = new_mandate_id
                        db_charge_attempt = attempt
                        continue

                def _save_http_refused():
                    self._mollie_apply_refusal(
                        invoice,
                        status_label="refused",
                        note=f"Mollie refused charge (HTTP {status_code}): {err_detail or 'no details'}",
                        payment_id=None,
                        retry_days=retry_days,
                        today=today,
                    )

                self._mollie_save_post_charge_result(
                    _save_http_refused, auto_commit=auto_commit, charge_ref=charge_ref
                )
                return

            break

        # 7C. Any status other than 200/201 (e.g. 409, 429, 5xx) -> Unknown
        if status_code not in (200, 201):
            self._mollie_mark_charge_unknown(
                invoice,
                f"Mollie returned unexpected HTTP {status_code} (charge_ref={charge_ref}).",
                auto_commit=auto_commit,
                charge_ref=charge_ref,
            )
            return

        # 7D. HTTP 200/201: parse EVERYTHING inside one try; any error -> Unknown (keeping payment_id if parsed!)
        payment_id = None
        payment_status = ""
        charged_amount = amount
        paid_at = False
        mollie_method_code = None

        try:
            if not getattr(response, "content", None):
                raise ValueError("Empty response body on HTTP 200/201")
            data = response.json()
            if not isinstance(data, dict) or not data:
                raise ValueError("Empty or non-object JSON payload on HTTP 200/201")

            raw_id = data.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                payment_id = raw_id.strip()
            if not payment_id:
                raise ValueError(f"Mollie HTTP {status_code} response missing payment id")

            raw_status = data.get("status")
            payment_status = raw_status.strip() if isinstance(raw_status, str) else ""

            if payment_status in MOLLIE_ACCEPTED_STATUSES:
                raw_amount = data.get("amount")
                if raw_amount is not None:
                    if not isinstance(raw_amount, dict):
                        raise ValueError(
                            f"Invalid Mollie 'amount' field (expected object, got {type(raw_amount).__name__})"
                        )
                    raw_val = raw_amount.get("value")
                    if raw_val is not None and raw_val != "":
                        parsed_amt = float(raw_val)
                        if parsed_amt > 0:
                            charged_amount = parsed_amt

                raw_method = data.get("method")
                mollie_method_code = raw_method if isinstance(raw_method, str) else None

                if payment_status == "paid" and data.get("paidAt"):
                    try:
                        paid_at = date_parser.isoparse(data["paidAt"]).replace(tzinfo=None)
                    except Exception:
                        paid_at = False
        except Exception as parse_err:
            self._mollie_mark_charge_unknown(
                invoice,
                f"Invalid Mollie HTTP {status_code} response (charge_ref={charge_ref}): {parse_err}",
                auto_commit=auto_commit,
                payment_id=payment_id,
                charge_ref=charge_ref,
            )
            return

        # 7E. HTTP 200/201 with immediate terminal refusal status -> Refused (NEVER direct mandate retry)
        if payment_status in ("failed", "canceled", "expired"):
            def _save_status_refused():
                self._mollie_apply_refusal(
                    invoice,
                    status_label=payment_status,
                    note=f"Mollie payment {payment_id} immediately returned status '{payment_status}'.",
                    payment_id=payment_id,
                    retry_days=retry_days,
                    today=today,
                )

            self._mollie_save_post_charge_result(
                _save_status_refused,
                auto_commit=auto_commit,
                payment_id=payment_id,
                charge_ref=charge_ref,
            )
            return

        # 7F. HTTP 200/201 with unexpected/missing/charged_back status -> Unknown (saving payment_id!)
        if payment_status not in MOLLIE_ACCEPTED_STATUSES:
            self._mollie_mark_charge_unknown(
                invoice,
                f"Mollie payment {payment_id} returned unexpected status '{payment_status}' (charge_ref={charge_ref}).",
                auto_commit=auto_commit,
                payment_id=payment_id,
                charge_ref=charge_ref,
            )
            return

        # --- Stage 7G: Accepted! Save payment_id, state='accepted', and order payment fields FIRST + Commit #2 ---
        is_paid = (payment_status == "paid")

        def _save_accepted():
            now = fields.Datetime.now()
            invoice.sudo().write({
                "mollie_payment_id": payment_id,
                "mollie_charge_state": "accepted",
            })
            self.sudo().write({
                "last_payment_id": payment_id,
                "mollie_last_payment_status": payment_status,
                "mollie_last_payment_amount": charged_amount,
                "mollie_last_payment_checked_at": now,
                "mollie_last_charged_date": today,
                "mollie_last_payment_paid": is_paid,
                "mollie_last_payment_paid_at": (paid_at or now) if is_paid else False,
                "mollie_partial_chargeback": False,
                "mollie_charged_back_amount": 0.0,
            })

        try:
            saved_accepted = self._mollie_save_post_charge_result(
                _save_accepted,
                auto_commit=auto_commit,
                payment_id=payment_id,
                charge_ref=charge_ref,
            )
        except Exception as save_err:
            _logger.exception(
                "❌ Non-retryable error saving accepted Mollie charge %s for invoice %s — marking unknown: %s",
                payment_id, invoice_id, save_err,
            )
            self._mollie_mark_charge_unknown(
                invoice,
                f"Failed to persist accepted Mollie charge {payment_id} (charge_ref={charge_ref}): {save_err}",
                auto_commit=auto_commit,
                payment_id=payment_id,
                charge_ref=charge_ref,
            )
            return

        if not saved_accepted:
            # All retryable attempts failed; state stays 'started' for Step 3 recovery. NEVER post!
            return

        # --- Stage 7H & Stage 8: Finish the accepted invoice via shared helper ---
        return self._mollie_finish_charged_invoice(
            invoice,
            payment_id=payment_id,
            payment_status=payment_status,
            charged_amount=charged_amount,
            mollie_method_code=mollie_method_code,
            paid_at=paid_at,
            auto_commit=auto_commit,
            add_monta_context=False,
        )

    def _mollie_finish_charged_invoice(
        self,
        invoice,
        payment_id=None,
        payment_status=None,
        charged_amount=None,
        mollie_method_code=None,
        paid_at=False,
        tx=None,
        auto_commit=None,
        started_at=None,
        add_monta_context=True,
    ):
        """
        Shared finisher for an ALREADY-ACCEPTED Mollie renewal charge (used by Step 2 Stage 7H/8
        and Step 3 recovery). NEVER sends a POST to Mollie.
        1. Creates/links payment.transaction in its own savepoint (errors do not stop posting).
        2. Posts the invoice via super()._process_auto_invoice(invoice) (preserving context, or adding
           recurring_automatic + monta_renewal_run + monta_renewal_run_started_utc during recovery).
        3. Clears hold fields, resets mollie_refused_count = 0, sets payment_exception = False, Commit #3.
        4. Runs paid or pending handler in its own savepoint with try/except + Finance activity on error, Commit #4.
        """
        if auto_commit is None:
            auto_commit = not bool(config['test_enable'] or config['test_file'])

        primary_order = self[:1]
        company = invoice.company_id or primary_order.company_id
        payment_id = payment_id or invoice.mollie_payment_id or primary_order.last_payment_id
        payment_status = payment_status or primary_order.mollie_last_payment_status or "pending"
        if charged_amount is None:
            charged_amount = primary_order.mollie_last_payment_amount or round(invoice.amount_total, 2)

        # Stage 7H: Create payment.transaction in its own savepoint (error must not stop posting)
        if tx is None:
            tx = self.env["payment.transaction"]
            try:
                with self.env.cr.savepoint():
                    tx = primary_order._mollie_find_or_create_transaction(
                        payment_id,
                        charged_amount,
                        invoice=invoice,
                        mollie_method_code=mollie_method_code,
                    )
            except Exception as tx_err:
                _logger.exception(
                    "⚠️ Failed to create payment.transaction for accepted Mollie payment %s (invoice %s) — continuing to post: %s",
                    payment_id, invoice.id, tx_err,
                )
                tx = self.env["payment.transaction"]

        # Stage 8a & 8b: Post invoice (keeping or setting Monta context, plus mollie_internal_draft_op=True),
        # clear holds + payment_exception, close activities, Commit #3
        extra_ctx = {"mollie_internal_draft_op": True}
        if add_monta_context:
            run_started = started_at or invoice.mollie_charge_started_at or invoice.create_date or fields.Datetime.now()
            extra_ctx.update({
                "recurring_automatic": True,
                "monta_renewal_run": True,
                "monta_renewal_run_started_utc": run_started,
            })
        orders_ctx = self.with_context(**extra_ctx)
        inv_ctx = invoice.with_context(**extra_ctx)

        res = super(SaleOrder, orders_ctx)._process_auto_invoice(inv_ctx)
        invoice.with_context(mollie_internal_draft_op=True).sudo().write({"mollie_charge_finished": True})
        self._mollie_clear_hold_fields(reset_refused_count=True, clear_payment_exception=True)
        self._mollie_close_open_activities(invoice=invoice)
        self._mollie_commit_cursor(auto_commit)  # Commit #3

        # Stage 8c: Paid / pending handler in its own savepoint with try/except, then Commit #4
        try:
            with self.env.cr.savepoint():
                if payment_status == "paid":
                    ok = primary_order._process_mollie_payment_success(
                        payment_id,
                        charged_amount,
                        tx=tx or None,
                        invoice=invoice,
                        mollie_method_code=mollie_method_code,
                        paid_at=paid_at,
                    )
                    if not ok:
                        raise UserError(_(
                            "Failed to finalize paid Mollie payment %s for invoice %s.",
                            payment_id, invoice.name,
                        ))
                else:
                    primary_order._process_mollie_payment_pending(
                        payment_id,
                        payment_status,
                        charged_amount,
                        tx=tx or None,
                        invoice=invoice,
                        mollie_method_code=mollie_method_code,
                    )
        except Exception as handler_err:
            _logger.exception(
                "⚠️ Mollie %s handler failed after posting invoice %s (%s): %s",
                payment_status, invoice.name, payment_id, handler_err,
            )
            inv_label = self._mollie_format_move_label(invoice)
            try:
                with self.env.cr.savepoint():
                    primary_order.with_company(company)._mollie_schedule_finance_activity(
                        invoice,
                        summary=f"Mollie Post-Charge Finalization Failed: {payment_id}",
                        note=(
                            f"<p>Mollie payment <b>{escape(payment_id or '')}</b> (status: <b>{escape(payment_status or '')}</b>) was accepted "
                            f"and invoice <b>{escape(inv_label)}</b> was posted, but recording the payment/transaction "
                            f"in Odoo failed:</p><pre>{escape(str(handler_err))}</pre>"
                            f"<p>The invoice remains posted and the 5-minute status job will finish it.</p>"
                        ),
                    )
            except Exception:
                _logger.exception("⚠️ Could not schedule Finance activity after post-charge handler failure.")

        self._mollie_commit_cursor(auto_commit)  # Commit #4
        return res

    # -------------------------------------------------------------------------
    # Step 3: Crash & Unknown-Answer Recovery
    # -------------------------------------------------------------------------
    def _mollie_send_recovered_invoice(self, invoice, auto_commit=None):
        """
        Send a recovered posted invoice using Odoo's standard _process_invoices_to_send(invoice)
        when is_move_sent is still False. Retries at most once per hour on error and never raises.
        Does not alter any email settings or templates.
        """
        if auto_commit is None:
            auto_commit = not bool(config['test_enable'] or config['test_file'])
        if not invoice or invoice.state != "posted":
            return False
        if "is_move_sent" in invoice._fields and invoice.is_move_sent:
            return False

        now = fields.Datetime.now()
        if invoice.mollie_send_attempt_at and invoice.mollie_send_attempt_at > now - datetime.timedelta(hours=1):
            return False

        send_method = getattr(self, "_process_invoices_to_send", None)
        if not send_method:
            return False

        try:
            if auto_commit:
                invoice.sudo().write({"mollie_send_attempt_at": now})
                send_method(invoice)
                self._mollie_commit_cursor(True)
            else:
                with self.env.cr.savepoint():
                    invoice.sudo().write({"mollie_send_attempt_at": now})
                    send_method(invoice)
            return True
        except Exception as send_err:
            _logger.warning(
                "⚠️ Failed to send recovered invoice %s via _process_invoices_to_send: %s",
                self._mollie_format_move_label(invoice), send_err,
            )
            if auto_commit:
                self.env.cr.rollback()
                self.env.invalidate_all()
            try:
                def _mark_send_attempt():
                    invoice.sudo().write({"mollie_send_attempt_at": now})
                self._mollie_save_post_charge_result(
                    _mark_send_attempt,
                    auto_commit=auto_commit,
                    payment_id=invoice.mollie_payment_id,
                    charge_ref=invoice.mollie_charge_ref,
                )
            except Exception:
                pass
            return False

    def _mollie_close_open_activities(self, invoice=None, feedback="Solved automatically"):
        """
        Mark open Mollie renewal Finance activities on `self` (sale.order) and `invoice`
        (account.move) as done with feedback 'Solved automatically'.
        Runs inside a savepoint so an error never stops processing.
        """
        prefixes = (
            "Mollie Renewal Hold (",
            "Mollie Renewal 2nd Refusal",
            "Mollie Recovery Posting Failed",
            "Mollie Renewal Unresolved",
            "Mollie Post-Charge Finalization Failed",
        )
        try:
            with self.env.cr.savepoint():
                Activity = self.env["mail.activity"].sudo()
                targets = []
                if self:
                    targets.append(("sale.order", self.ids))
                if invoice:
                    targets.append(("account.move", invoice.ids))
                for model_name, rec_ids in targets:
                    if not rec_ids:
                        continue
                    open_acts = Activity.search([
                        ("res_model", "=", model_name),
                        ("res_id", "in", rec_ids),
                    ]).filtered(lambda a: any((a.summary or "").startswith(p) for p in prefixes))
                    if open_acts:
                        open_acts.action_feedback(feedback=feedback)
        except Exception as err:
            _logger.warning("⚠️ Could not auto-close Mollie Finance activities: %s", err)

    def _mollie_recovery_company_ids(self):
        """Return list of company IDs in Mollie recurring scope."""
        mollie_company_id = self._get_mollie_recurring_company_id()
        if mollie_company_id:
            return [mollie_company_id]
        return self.env["payment.provider"].sudo().search([
            ("code", "=", "mollie"),
            ("state", "!=", "disabled"),
        ]).mapped("company_id").ids

    def _mollie_recovery_company_domain(self):
        """Return a company_id domain restricting Step 3 recovery to the Mollie scope company(ies)."""
        company_ids = self._mollie_recovery_company_ids()
        if not company_ids:
            return [("id", "=", 0)]
        return [("company_id", "in", company_ids)]

    def _mollie_parse_and_verify_recovered_payment(self, invoice, payment_data):
        """
        Parse a Mollie v2 payment object and verify it matches `invoice` before finishing:
        - metadata.invoice_id (when present) MUST equal invoice.id
        - amount currency MUST equal invoice currency
        - amount value MUST equal invoice.amount_total (within 0.02)

        Returns:
            tuple(is_valid, parsed_dict_or_None, mismatch_or_error_reason)
        """
        if not isinstance(payment_data, dict) or not payment_data:
            return (False, None, "Empty or non-object Mollie payment payload.")

        raw_id = payment_data.get("id")
        payment_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else ""
        if not payment_id:
            return (False, None, "Mollie payment payload missing id.")

        raw_status = payment_data.get("status")
        payment_status = raw_status.strip() if isinstance(raw_status, str) else ""

        metadata = payment_data.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}

        # Verify metadata.invoice_id when present
        meta_inv_id = metadata.get("invoice_id")
        if meta_inv_id not in (None, "", False):
            try:
                if int(meta_inv_id) != invoice.id:
                    return (
                        False,
                        {"id": payment_id, "status": payment_status},
                        f"Mollie payment {payment_id} metadata.invoice_id ({meta_inv_id}) does not match invoice #{invoice.id}.",
                    )
            except (ValueError, TypeError):
                return (
                    False,
                    {"id": payment_id, "status": payment_status},
                    f"Mollie payment {payment_id} has non-numeric metadata.invoice_id ({meta_inv_id!r}).",
                )

        # Verify amount & currency
        raw_amount = payment_data.get("amount")
        if not isinstance(raw_amount, dict):
            return (
                False,
                {"id": payment_id, "status": payment_status},
                f"Mollie payment {payment_id} has invalid amount object.",
            )
        try:
            found_amount = float(raw_amount.get("value") or 0.0)
        except (ValueError, TypeError):
            return (
                False,
                {"id": payment_id, "status": payment_status},
                f"Mollie payment {payment_id} has unparseable amount value ({raw_amount.get('value')!r}).",
            )

        found_currency = (raw_amount.get("currency") or "").strip().upper()
        expected_currency = ((invoice.currency_id.name if invoice.currency_id else None) or "EUR").strip().upper()
        if found_currency != expected_currency:
            return (
                False,
                {"id": payment_id, "status": payment_status},
                f"Mollie payment {payment_id} currency ({found_currency or 'missing'}) does not match invoice currency ({expected_currency}).",
            )

        if float_compare(abs(found_amount - invoice.amount_total), 0.02, precision_digits=2) > 0:
            return (
                False,
                {"id": payment_id, "status": payment_status},
                f"Mollie payment {payment_id} amount ({found_amount:.2f} {found_currency}) does not match invoice total ({invoice.amount_total:.2f} {expected_currency}).",
            )

        paid_at = False
        if payment_status == "paid" and payment_data.get("paidAt"):
            try:
                paid_at = date_parser.isoparse(payment_data["paidAt"]).replace(tzinfo=None)
            except Exception:
                paid_at = False

        raw_method = payment_data.get("method")
        return (
            True,
            {
                "id": payment_id,
                "status": payment_status,
                "amount": found_amount,
                "currency": found_currency,
                "method": raw_method if isinstance(raw_method, str) else None,
                "paid_at": paid_at,
                "metadata": metadata,
            },
            None,
        )

    def _mollie_lookup_payment_for_recovery(
        self,
        api_key,
        payment_id=None,
        charge_customer_id=None,
        charge_ref=None,
        started_at=None,
    ):
        """
        Look up a renewal payment at Mollie WITHOUT holding any DB lock or touching ORM/SQL.
        1. If payment_id is known: GET /v2/payments/{payment_id}.
        2. Otherwise (or if ID lookup returned 404 and charge_ref is known): paginate
           GET /v2/customers/{charge_customer_id}/payments following _links.next, stopping
           at payments older than started_at - 1 hour, matching metadata.charge_ref.
        NEVER uses partner.mollie_customer_id; empty charge_customer_id or 404/410 on
        the customer endpoint is strictly 'failed' (wait), NEVER 'not_found'.

        Returns:
            tuple(outcome, payload_or_reason)
            where outcome is one of ('found', 'not_found', 'failed').
        """
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        # 1. Direct lookup by saved payment_id
        if payment_id:
            try:
                resp = self._mollie_api_request(
                    method="GET",
                    url=f"https://api.mollie.com/v2/payments/{payment_id}",
                    headers=headers,
                    timeout=15,
                    max_retries=2,
                )
            except Exception as err:
                return ("failed", f"GET /v2/payments/{payment_id} exception: {err}")

            if resp is None:
                return ("failed", f"GET /v2/payments/{payment_id} returned no response")
            if resp.status_code == 200:
                try:
                    data = resp.json() if resp.content else None
                    if not isinstance(data, dict) or not data:
                        return ("failed", f"GET /v2/payments/{payment_id} returned empty/invalid JSON")
                    return ("found", data)
                except Exception as json_err:
                    return ("failed", f"GET /v2/payments/{payment_id} invalid JSON: {json_err}")
            if resp.status_code in (404, 410):
                # Only fall through to customer-list verification when we also have charge_ref
                if not charge_ref:
                    return ("failed", f"GET /v2/payments/{payment_id} returned HTTP {resp.status_code} (no charge_ref)")
            else:
                return ("failed", f"GET /v2/payments/{payment_id} returned HTTP {resp.status_code}")

        # 2. Customer payments pagination by metadata.charge_ref using saved mollie_charge_customer_id ONLY
        if not charge_customer_id or not charge_ref:
            return ("failed", "Missing mollie_charge_customer_id or mollie_charge_ref for Mollie customer lookup")

        cutoff_dt = (started_at or fields.Datetime.now()) - datetime.timedelta(hours=1)
        next_url = f"https://api.mollie.com/v2/customers/{charge_customer_id}/payments?limit=250"
        max_pages = 50

        for _page in range(max_pages):
            if not next_url:
                return ("not_found", None)

            try:
                resp = self._mollie_api_request(
                    method="GET",
                    url=next_url,
                    headers=headers,
                    timeout=15,
                    max_retries=2,
                )
            except Exception as err:
                return ("failed", f"GET customer payments exception: {err}")

            if resp is None:
                return ("failed", "GET customer payments returned no response")
            if resp.status_code != 200:
                # 404/410 on the customer endpoint is strictly 'failed' (wait), NEVER 'not_found'!
                return ("failed", f"GET customer payments returned HTTP {resp.status_code}")

            try:
                payload = resp.json() if resp.content else None
                if not isinstance(payload, dict):
                    return ("failed", "GET customer payments returned non-object JSON")
            except Exception as json_err:
                return ("failed", f"GET customer payments invalid JSON: {json_err}")

            # Bug 1: 'not_found' is ONLY allowed when _embedded is a dict AND payments is a list on EVERY page.
            embedded = payload.get("_embedded")
            if not isinstance(embedded, dict):
                return ("failed", "GET customer payments missing/invalid _embedded object")
            payments = embedded.get("payments")
            if not isinstance(payments, list):
                return ("failed", "GET customer payments missing/invalid payments list")

            for p in payments:
                if not isinstance(p, dict):
                    return ("failed", "GET customer payments contained a non-object item")
                p_meta = p.get("metadata") or {}
                if isinstance(p_meta, dict) and p_meta.get("charge_ref") == charge_ref:
                    return ("found", p)

                created_str = p.get("createdAt")
                if not isinstance(created_str, str) or not created_str.strip():
                    return ("failed", "GET customer payments item missing createdAt")
                try:
                    created_dt = date_parser.isoparse(created_str)
                    if created_dt.tzinfo is not None:
                        created_dt = created_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                except Exception as dt_err:
                    return ("failed", f"GET customer payments item invalid createdAt ({created_str!r}): {dt_err}")

                if created_dt < cutoff_dt:
                    return ("not_found", None)

            links = payload.get("_links")
            if links is not None and not isinstance(links, dict):
                return ("failed", "GET customer payments returned invalid _links object")
            next_obj = (links or {}).get("next")
            if next_obj is None:
                return ("not_found", None)
            if not isinstance(next_obj, dict):
                return ("failed", f"GET customer payments invalid _links.next object: {next_obj!r}")
            next_href = next_obj.get("href")
            if not isinstance(next_href, str) or not next_href.startswith("https://api.mollie.com/"):
                return ("failed", f"Untrusted or invalid _links.next href: {next_href!r}")
            parsed_next = urlsplit(next_href)
            if parsed_next.scheme != "https" or parsed_next.netloc != "api.mollie.com":
                return ("failed", f"Untrusted _links.next host: {next_href!r}")
            next_url = next_href

        return ("failed", "Reached pagination safety cap before cutoff time")

    def _mollie_touch_recovery_checked_at(self, invoice, auto_commit=None):
        """Update mollie_recovery_checked_at so unresolvable invoices rotate to the back of the batch."""
        now = fields.Datetime.now()

        def _write_checked():
            invoice.sudo().write({"mollie_recovery_checked_at": now})

        try:
            self._mollie_save_post_charge_result(
                _write_checked,
                auto_commit=auto_commit,
                payment_id=invoice.mollie_payment_id,
                charge_ref=invoice.mollie_charge_ref,
            )
        except Exception as err:
            _logger.warning("⚠️ Could not update mollie_recovery_checked_at for invoice %s: %s", invoice.id, err)

    def _mollie_schedule_recovery_posting_failed_activity(self, orders, invoice, err, auto_commit=None):
        """Schedule ONE idempotent Finance activity per invoice when recovery posting fails."""
        inv_label = self._mollie_format_move_label(invoice)
        primary_order = orders[:1]
        company = invoice.company_id or primary_order.company_id
        summary = f"Mollie Recovery Posting Failed: Invoice #{invoice.id}"
        note = (
            f"<p>Mollie renewal payment <b>{escape(invoice.mollie_payment_id or '')}</b> was accepted "
            f"for subscription <b>{escape(', '.join(orders.mapped('name')))}</b>, "
            f"but posting invoice <b>{escape(inv_label)}</b> failed during recovery:</p>"
            f"<pre>{escape(str(err))}</pre>"
            f"<p>The invoice stays in <b>accepted</b> draft state (no second Mollie charge will be made) "
            f"and recovery will retry on the next run.</p>"
        )

        def _write_activity():
            invoice.sudo().write({"mollie_recovery_checked_at": fields.Datetime.now()})
            primary_order.with_company(company)._mollie_schedule_finance_activity(
                invoice,
                summary=summary,
                note=note,
            )

        try:
            self._mollie_save_post_charge_result(
                _write_activity,
                auto_commit=auto_commit,
                payment_id=invoice.mollie_payment_id,
                charge_ref=invoice.mollie_charge_ref,
            )
        except Exception as act_err:
            _logger.warning("⚠️ Could not schedule recovery posting-failed activity for invoice %s: %s", invoice.id, act_err)

    def _mollie_schedule_unresolved_24h_activity(self, orders, invoice, auto_commit=None):
        """
        Schedule ONE idempotent Finance activity per charge_ref when a renewal charge stays
        unresolved >24 hours. Persists mollie_unresolved_alerted = True on the invoice so it
        is never recreated even after Finance marks the activity as done (Bug 4).
        """
        if invoice.mollie_unresolved_alerted:
            return
        inv_label = self._mollie_format_move_label(invoice)
        primary_order = orders[:1]
        company = invoice.company_id or primary_order.company_id
        ref_label = invoice.mollie_charge_ref or inv_label
        summary = f"Mollie Renewal Unresolved >24h: {ref_label}"
        note = (
            f"<p>Mollie renewal charge for subscription <b>{escape(', '.join(orders.mapped('name')))}</b> "
            f"(Invoice: <b>{escape(inv_label)}</b>, Charge Ref: <b>{escape(invoice.mollie_charge_ref or 'N/A')}</b>, "
            f"Payment ID: <b>{escape(invoice.mollie_payment_id or 'N/A')}</b>) has remained in state "
            f"<b>{escape(invoice.mollie_charge_state or 'unknown')}</b> for more than 24 hours.</p>"
            f"<p>Please verify the payment status in Mollie and resolve manually.</p>"
        )

        def _write_alert():
            invoice.sudo().write({"mollie_unresolved_alerted": True})
            primary_order.with_company(company)._mollie_schedule_finance_activity(
                invoice,
                summary=summary,
                note=note,
            )

        try:
            self._mollie_save_post_charge_result(
                _write_alert,
                auto_commit=auto_commit,
                payment_id=invoice.mollie_payment_id,
                charge_ref=invoice.mollie_charge_ref,
            )
        except Exception as act_err:
            _logger.warning("⚠️ Could not schedule 24h unresolved activity for invoice %s: %s", invoice.id, act_err)

    def _mollie_recover_apply_found_payment(
        self,
        orders,
        invoice,
        payment_data,
        expected_states,
        started_at,
        auto_commit=None,
    ):
        """
        Verify a payment retrieved from Mollie, lock orders + invoice, re-check state,
        and apply the outcome (finish accepted, record refused, or hold unknown on mismatch).
        """
        is_valid, parsed, mismatch_reason = self._mollie_parse_and_verify_recovered_payment(invoice, payment_data)
        found_id = (parsed or {}).get("id")
        now = fields.Datetime.now()
        today = fields.Date.today()
        primary_order = orders[:1]
        retry_days = primary_order._get_mollie_retry_days()
        charge_ref = invoice.mollie_charge_ref

        try:
            move_row = orders._mollie_lock_orders_and_invoice(invoice)
        except psycopg2.errors.LockNotAvailable:
            _logger.info("⏭️ Recovery skipped invoice %s — row locked by another job.", invoice.id)
            return

        invoice.invalidate_recordset([
            "state", "mollie_charge_state", "mollie_charge_attempt", "mollie_payment_id",
        ])
        if not move_row or move_row[1] != "draft" or move_row[2] not in expected_states:
            _logger.info(
                "⏭️ Recovery skipped invoice %s — state changed under lock (state=%s, charge_state=%s).",
                invoice.id, move_row[1] if move_row else None, move_row[2] if move_row else None,
            )
            return

        # Verification mismatch (amount / currency / metadata.invoice_id) -> keep HOLD unknown, never finish/release!
        if not is_valid:
            def _save_mismatch():
                inv_vals = {
                    "mollie_charge_state": "unknown",
                    "mollie_recovery_checked_at": now,
                }
                if found_id:
                    inv_vals["mollie_payment_id"] = found_id
                invoice.sudo().write(inv_vals)
                orders._mollie_put_on_hold(invoice, "unknown", mismatch_reason, retry_date=False)

            self._mollie_save_post_charge_result(
                _save_mismatch, auto_commit=auto_commit, payment_id=found_id, charge_ref=charge_ref,
            )
            return

        found_status = parsed["status"]
        found_amount = parsed["amount"]
        found_method = parsed["method"]
        found_paid_at = parsed["paid_at"]
        charged_date = (started_at or invoice.mollie_charge_started_at or invoice.create_date or now).date()

        # Refused at Mollie -> HOLD refused (using shared 1st/2nd refusal handler), do NOT post
        if found_status in ("failed", "canceled", "expired"):
            def _save_recovered_refused():
                invoice.sudo().write({"mollie_recovery_checked_at": now})
                orders._mollie_apply_refusal(
                    invoice,
                    status_label=found_status,
                    note=f"Recovered Mollie payment {found_id} has status '{found_status}'.",
                    payment_id=found_id,
                    retry_days=retry_days,
                    now=now,
                    today=today,
                )

            self._mollie_save_post_charge_result(
                _save_recovered_refused, auto_commit=auto_commit, payment_id=found_id, charge_ref=charge_ref,
            )
            return

        # Accepted at Mollie -> save accepted + order payment fields (with started_at date for Monta), then finish!
        if found_status in MOLLIE_ACCEPTED_STATUSES:
            is_paid = (found_status == "paid")

            def _save_recovered_accepted():
                invoice.sudo().write({
                    "mollie_payment_id": found_id,
                    "mollie_charge_state": "accepted",
                    "mollie_recovery_checked_at": now,
                })
                orders.sudo().write({
                    "last_payment_id": found_id,
                    "mollie_last_payment_status": found_status,
                    "mollie_last_payment_amount": found_amount,
                    "mollie_last_payment_checked_at": now,
                    "mollie_last_charged_date": charged_date,
                    "mollie_last_payment_paid": is_paid,
                    "mollie_last_payment_paid_at": (found_paid_at or now) if is_paid else False,
                    "mollie_partial_chargeback": False,
                    "mollie_charged_back_amount": 0.0,
                })

            saved = self._mollie_save_post_charge_result(
                _save_recovered_accepted, auto_commit=auto_commit, payment_id=found_id, charge_ref=charge_ref,
            )
            if not saved:
                return

            # Finish posting with Monta context; if posting fails, keep accepted + 1 Finance activity and continue!
            try:
                if auto_commit:
                    orders._mollie_finish_charged_invoice(
                        invoice,
                        payment_id=found_id,
                        payment_status=found_status,
                        charged_amount=found_amount,
                        mollie_method_code=found_method,
                        paid_at=found_paid_at,
                        auto_commit=True,
                        started_at=started_at,
                        add_monta_context=True,
                    )
                else:
                    with self.env.cr.savepoint():
                        orders._mollie_finish_charged_invoice(
                            invoice,
                            payment_id=found_id,
                            payment_status=found_status,
                            charged_amount=found_amount,
                            mollie_method_code=found_method,
                            paid_at=found_paid_at,
                            auto_commit=False,
                            started_at=started_at,
                            add_monta_context=True,
                        )
            except Exception as post_err:
                _logger.exception(
                    "⚠️ Recovery failed to post accepted invoice %s (%s): %s",
                    invoice.id, found_id, post_err,
                )
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()
                self._mollie_schedule_recovery_posting_failed_activity(
                    orders, invoice, post_err, auto_commit=auto_commit,
                )
                return

            # Part 1.1: Send recovered posted invoice once via standard _process_invoices_to_send
            invoice.invalidate_recordset(["state", "is_move_sent", "mollie_send_attempt_at"])
            if invoice.state == "posted":
                orders._mollie_send_recovered_invoice(invoice, auto_commit=auto_commit)
            return

        # Any other unexpected status (e.g. charged_back) -> keep HOLD unknown with payment_id saved
        def _save_recovered_unknown():
            invoice.sudo().write({
                "mollie_payment_id": found_id,
                "mollie_charge_state": "unknown",
                "mollie_recovery_checked_at": now,
            })
            orders._mollie_put_on_hold(
                invoice,
                "unknown",
                f"Recovered Mollie payment {found_id} has unexpected status '{found_status}'.",
                retry_date=False,
            )

        self._mollie_save_post_charge_result(
            _save_recovered_unknown, auto_commit=auto_commit, payment_id=found_id, charge_ref=charge_ref,
        )

    @api.model
    def _mollie_recover_renewals(self):
        """
        Step 3 crash & unknown-answer recovery.
        - Passes 1, 2, 4, and 5 ALWAYS run (even when 'New renewal flow' is OFF) because they
          only touch records belonging to the new flow; without such records the old flow is unaffected.
        - Pass 3 (left-behind drafts) ONLY runs when 'New renewal flow' is ON; when OFF, no new
          charges are ever initiated and 'surely not found' puts the order on HOLD 'blocked'.
        All passes are bounded to MOLLIE_RECOVERY_BATCH_LIMIT (50) per run.
        """
        switch_on = self._is_mollie_new_renewal_flow_enabled()
        auto_commit = not bool(config['test_enable'] or config['test_file'])
        now = fields.Datetime.now()
        today = fields.Date.today()
        cutoff_10m = now - datetime.timedelta(minutes=MOLLIE_RECOVERY_MIN_AGE_MINUTES)
        cutoff_1h = now - datetime.timedelta(hours=MOLLIE_RECOVERY_UNKNOWN_RECHECK_HOURS)
        cutoff_2h = now - datetime.timedelta(hours=MOLLIE_RECOVERY_NOT_FOUND_HOURS)
        cutoff_24h = now - datetime.timedelta(hours=MOLLIE_RECOVERY_UNRESOLVED_ALERT_HOURS)
        cutoff_3d = now - datetime.timedelta(days=MOLLIE_RECOVERY_MAX_DRAFT_AGE_DAYS)
        cutoff_48h = now - datetime.timedelta(hours=MOLLIE_RECOVERY_POSTED_EXC_WINDOW_HOURS)
        cutoff_60d = now - datetime.timedelta(days=MOLLIE_RECOVERY_PASS5_WINDOW_DAYS)

        company_ids = self._mollie_recovery_company_ids()
        if not company_ids:
            return False

        AccountMove = self.env["account.move"].sudo()
        company_domain = [("company_id", "in", company_ids)]
        company_tuple = tuple(company_ids)

        # ---------------------------------------------------------------------
        # Pass 1: Draft invoices with mollie_charge_state == 'accepted' (>10 min old)
        # ---------------------------------------------------------------------
        accepted_domain = company_domain + [
            ("state", "=", "draft"),
            ("mollie_charge_state", "=", "accepted"),
            ("mollie_charge_finished", "=", False),
            "|",
                ("mollie_charge_started_at", "<=", cutoff_10m),
                "&", ("mollie_charge_started_at", "=", False), ("create_date", "<=", cutoff_10m),
        ]
        accepted_drafts = AccountMove.search(
            accepted_domain,
            order="mollie_recovery_checked_at asc nulls first, mollie_charge_started_at asc nulls first, id asc",
            limit=MOLLIE_RECOVERY_BATCH_LIMIT,
        )
        for invoice in accepted_drafts:
            try:
                orders = invoice.invoice_line_ids.mapped("sale_line_ids.order_id")
                if not orders:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue
                payment_id = invoice.mollie_payment_id
                started_at = invoice.mollie_charge_started_at or invoice.create_date or now
                company = invoice.company_id or orders[:1].company_id
                provider = orders[:1]._get_mollie_provider(company=company)
                api_key, _reason = orders[:1]._mollie_get_safe_api_key(provider, for_charge=False)
                if not payment_id or not api_key:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue

                # Requirement 3: Always GET payment first WITHOUT any lock, then fresh transaction
                outcome, result = orders[:1]._mollie_lookup_payment_for_recovery(
                    api_key=api_key,
                    payment_id=payment_id,
                    charge_customer_id=None,
                    charge_ref=None,
                    started_at=started_at,
                )
                self._mollie_start_fresh_transaction(auto_commit)

                if outcome != "found":
                    _logger.info(
                        "⏳ Recovery Pass 1 waiting on accepted invoice %s (payment %s): %s",
                        invoice.id, payment_id, result,
                    )
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue

                self._mollie_recover_apply_found_payment(
                    orders=orders,
                    invoice=invoice,
                    payment_data=result,
                    expected_states=("accepted",),
                    started_at=started_at,
                    auto_commit=auto_commit,
                )
            except Exception as err:
                _logger.exception("⚠️ Recovery Pass 1 unexpected error for invoice %s: %s", invoice.id, err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()

        # ---------------------------------------------------------------------
        # Pass 2: Draft invoices with mollie_charge_state in ('started', 'unknown') (>10 min old)
        # Exclude HOLD-unknown drafts with a saved payment_id checked within the last hour (Bug 4).
        # ---------------------------------------------------------------------
        self.env.flush_all()
        self.env.cr.execute(
            """
            SELECT m.id
            FROM account_move m
            WHERE m.state = 'draft'
              AND m.mollie_charge_state IN ('started', 'unknown')
              AND NOT COALESCE(m.mollie_charge_finished, FALSE)
              AND m.company_id IN %s
              AND (
                  m.mollie_charge_started_at <= %s
                  OR (m.mollie_charge_started_at IS NULL AND m.create_date <= %s)
              )
              AND NOT (
                  m.mollie_payment_id IS NOT NULL
                  AND m.mollie_recovery_checked_at IS NOT NULL
                  AND m.mollie_recovery_checked_at > %s
                  AND EXISTS (
                      SELECT 1
                      FROM account_move_line aml
                      JOIN sale_order_line_invoice_rel rel ON rel.invoice_line_id = aml.id
                      JOIN sale_order_line sol ON sol.id = rel.order_line_id
                      JOIN sale_order so ON so.id = sol.order_id
                      WHERE aml.move_id = m.id
                        AND so.mollie_hold_reason = 'unknown'
                  )
              )
            ORDER BY m.mollie_recovery_checked_at ASC NULLS FIRST,
                     m.mollie_charge_started_at ASC NULLS FIRST,
                     m.id ASC
            LIMIT %s
            """,
            (company_tuple, cutoff_10m, cutoff_10m, cutoff_1h, MOLLIE_RECOVERY_BATCH_LIMIT),
        )
        unresolved_ids = [r[0] for r in self.env.cr.fetchall()]
        unresolved_drafts = AccountMove.browse(unresolved_ids)

        for invoice in unresolved_drafts:
            try:
                orders = invoice.invoice_line_ids.mapped("sale_line_ids.order_id")
                if not orders:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue

                # Pre-read everything before external HTTP call (no lock held during HTTP)
                payment_id = invoice.mollie_payment_id or None
                charge_ref = invoice.mollie_charge_ref or None
                charge_customer_id = invoice.mollie_charge_customer_id or None
                started_at = invoice.mollie_charge_started_at or invoice.create_date or now
                company = invoice.company_id or orders[:1].company_id
                provider = orders[:1]._get_mollie_provider(company=company)
                api_key, _reason = orders[:1]._mollie_get_safe_api_key(provider, for_charge=False)

                if not api_key:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    if started_at <= cutoff_24h:
                        self._mollie_schedule_unresolved_24h_activity(orders, invoice, auto_commit=auto_commit)
                    continue

                outcome, result = orders[:1]._mollie_lookup_payment_for_recovery(
                    api_key=api_key,
                    payment_id=payment_id,
                    charge_customer_id=charge_customer_id,
                    charge_ref=charge_ref,
                    started_at=started_at,
                )
                self._mollie_start_fresh_transaction(auto_commit)

                if outcome == "found":
                    self._mollie_recover_apply_found_payment(
                        orders=orders,
                        invoice=invoice,
                        payment_data=result,
                        expected_states=("started", "unknown"),
                        started_at=started_at,
                        auto_commit=auto_commit,
                    )
                    invoice.invalidate_recordset(["state", "mollie_charge_state"])
                    if (
                        invoice.state == "draft"
                        and invoice.mollie_charge_state in ("started", "unknown")
                        and started_at <= cutoff_24h
                    ):
                        self._mollie_schedule_unresolved_24h_activity(orders, invoice, auto_commit=auto_commit)
                    continue

                if outcome == "not_found":
                    if started_at > cutoff_2h:
                        # Less than 2 hours old: wait for idempotency/network settling
                        self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                        continue

                    # Surely not found AND older than 2 hours -> lock & re-check
                    try:
                        move_row = orders._mollie_lock_orders_and_invoice(invoice)
                    except psycopg2.errors.LockNotAvailable:
                        _logger.info("⏭️ Recovery Pass 2 skipped invoice %s — row locked.", invoice.id)
                        continue

                    invoice.invalidate_recordset([
                        "state", "mollie_charge_state", "mollie_charge_attempt", "mollie_payment_id",
                    ])
                    if not move_row or move_row[1] != "draft" or move_row[2] not in ("started", "unknown"):
                        continue

                    db_attempt = move_row[3] or 0
                    if not switch_on:
                        # Bug 2b: Switch OFF -> never release for a new charge; HOLD blocked for Finance
                        def _hold_switch_off_not_found():
                            invoice.sudo().write({
                                "mollie_charge_state": False,
                                "mollie_payment_id": False,
                                "mollie_charge_ref": False,
                                "mollie_charge_started_at": False,
                                "mollie_charge_customer_id": False,
                                "mollie_recovery_checked_at": now,
                            })
                            orders._mollie_put_on_hold(
                                invoice,
                                "blocked",
                                f"Charge {charge_ref or 'N/A'} was not found at Mollie after 2 hours while New renewal flow is OFF; Finance review required.",
                                retry_date=False,
                            )

                        self._mollie_save_post_charge_result(
                            _hold_switch_off_not_found, auto_commit=auto_commit, charge_ref=charge_ref,
                        )
                    elif not invoice.mollie_renewal_draft:
                        def _hold_non_renewal_draft():
                            invoice.sudo().write({"mollie_recovery_checked_at": now})
                            orders._mollie_put_on_hold(
                                invoice,
                                "blocked",
                                f"Charge {charge_ref or 'N/A'} was not found at Mollie after 2 hours on a non-automatic draft; Finance review required.",
                                retry_date=False,
                            )

                        self._mollie_save_post_charge_result(
                            _hold_non_renewal_draft, auto_commit=auto_commit, charge_ref=charge_ref,
                        )
                    elif db_attempt >= MOLLIE_MAX_CHARGE_ATTEMPTS:
                        def _hold_max_attempts():
                            invoice.sudo().write({
                                "mollie_charge_state": False,
                                "mollie_payment_id": False,
                                "mollie_charge_ref": False,
                                "mollie_charge_started_at": False,
                                "mollie_charge_customer_id": False,
                                "mollie_recovery_checked_at": now,
                            })
                            orders._mollie_put_on_hold(
                                invoice,
                                "blocked",
                                f"Maximum {MOLLIE_MAX_CHARGE_ATTEMPTS} Mollie charge attempts reached for {self._mollie_format_move_label(invoice)}.",
                                retry_date=False,
                            )

                        self._mollie_save_post_charge_result(
                            _hold_max_attempts, auto_commit=auto_commit, charge_ref=charge_ref,
                        )
                    else:
                        # Requirement 5: clear charge fields, payment id, and hold, KEEP mollie_charge_attempt
                        # so Pass 3 (left-behind drafts) charges it once with attempt + 1.
                        def _release_for_left_behind_pass():
                            invoice.sudo().write({
                                "mollie_charge_state": False,
                                "mollie_payment_id": False,
                                "mollie_charge_ref": False,
                                "mollie_charge_started_at": False,
                                "mollie_charge_customer_id": False,
                                "mollie_recovery_checked_at": False,
                                "mollie_unresolved_alerted": False,
                            })
                            orders._mollie_clear_hold_fields(reset_refused_count=False)

                        self._mollie_save_post_charge_result(
                            _release_for_left_behind_pass, auto_commit=auto_commit, charge_ref=charge_ref,
                        )
                    continue

                # Lookup failed -> wait, rotate checked_at, and alert after 24h
                _logger.info(
                    "⏳ Recovery Pass 2 lookup failed for invoice %s (ref=%s): %s",
                    invoice.id, charge_ref, result,
                )
                self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                if started_at <= cutoff_24h:
                    self._mollie_schedule_unresolved_24h_activity(orders, invoice, auto_commit=auto_commit)
            except Exception as err:
                _logger.exception("⚠️ Recovery Pass 2 unexpected error for invoice %s: %s", invoice.id, err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()

        # ---------------------------------------------------------------------
        # Pass 3: Left-behind automatic renewal drafts (excludes orders on hold in SQL BEFORE LIMIT)
        # - Switch ON: charge if safety checks pass, then send via _process_invoices_to_send.
        # - Switch OFF (Part 1.2): never charge; place on HOLD blocked with Finance activity.
        # ---------------------------------------------------------------------
        self.env.flush_all()
        self.env.cr.execute(
            """
            SELECT m.id
            FROM account_move m
            WHERE m.state = 'draft'
              AND m.mollie_renewal_draft = TRUE
              AND NOT COALESCE(m.mollie_charge_finished, FALSE)
              AND m.mollie_charge_state IS NULL
              AND m.mollie_payment_id IS NULL
              AND m.create_date <= %s
              AND m.company_id IN %s
              AND NOT EXISTS (
                  SELECT 1
                  FROM account_move_line aml
                  JOIN sale_order_line_invoice_rel rel ON rel.invoice_line_id = aml.id
                  JOIN sale_order_line sol ON sol.id = rel.order_line_id
                  JOIN sale_order so ON so.id = sol.order_id
                  WHERE aml.move_id = m.id
                    AND so.mollie_hold_reason IS NOT NULL
              )
            ORDER BY m.mollie_recovery_checked_at ASC NULLS FIRST,
                     m.create_date ASC,
                     m.id ASC
            LIMIT %s
            """,
            (cutoff_10m, company_tuple, MOLLIE_RECOVERY_BATCH_LIMIT),
        )
        left_behind_ids = [r[0] for r in self.env.cr.fetchall()]
        left_behind_drafts = AccountMove.browse(left_behind_ids)
        today_start = datetime.datetime.combine(today, datetime.time.min)

        for invoice in left_behind_drafts:
            try:
                orders = invoice.invoice_line_ids.mapped("sale_line_ids.order_id")
                if not orders:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue
                if any(o.mollie_hold_reason for o in orders):
                    continue

                try:
                    move_row = orders._mollie_lock_orders_and_invoice(invoice)
                except psycopg2.errors.LockNotAvailable:
                    _logger.info("⏭️ Recovery Pass 3 skipped invoice %s — row locked.", invoice.id)
                    continue

                invoice.invalidate_recordset([
                    "state", "mollie_charge_state", "mollie_charge_attempt", "mollie_payment_id", "mollie_renewal_draft",
                ])
                orders.invalidate_recordset(["mollie_hold_reason", "next_invoice_date", "mollie_last_charged_date"])

                if (
                    not move_row
                    or move_row[1] != "draft"
                    or move_row[2]
                    or move_row[4]
                    or not invoice.mollie_renewal_draft
                    or any(o.mollie_hold_reason for o in orders)
                ):
                    continue

                if not switch_on:
                    def _hold_left_behind_switch_off():
                        invoice.sudo().write({"mollie_recovery_checked_at": now})
                        orders._mollie_put_on_hold(
                            invoice,
                            "blocked",
                            "New renewal flow is OFF, this draft was not charged",
                            retry_date=False,
                        )

                    self._mollie_save_post_charge_result(
                        _hold_left_behind_switch_off, auto_commit=auto_commit,
                    )
                    continue

                db_attempt = move_row[3] or 0
                block_msg = None
                if db_attempt >= MOLLIE_MAX_CHARGE_ATTEMPTS:
                    block_msg = f"Maximum {MOLLIE_MAX_CHARGE_ATTEMPTS} Mollie charge attempts reached for {self._mollie_format_move_label(invoice)}."
                elif invoice.create_date and invoice.create_date <= cutoff_3d:
                    block_msg = f"Left-behind renewal draft {self._mollie_format_move_label(invoice)} is older than {MOLLIE_RECOVERY_MAX_DRAFT_AGE_DAYS} days; Finance review required."
                elif "next_invoice_date" in orders._fields and any(
                    o.next_invoice_date and o.next_invoice_date > today for o in orders
                ):
                    block_msg = "Subscription next_invoice_date is already in the future; period already renewed."
                else:
                    for order in orders:
                        other_posted_today = AccountMove.search([
                            ("id", "!=", invoice.id),
                            ("state", "=", "posted"),
                            ("mollie_charge_state", "=", "accepted"),
                            ("mollie_charge_started_at", ">=", today_start),
                            ("invoice_line_ids.sale_line_ids.order_id", "=", order.id),
                        ], limit=1)
                        if other_posted_today:
                            block_msg = (
                                f"Order {order.name} already has posted Mollie renewal invoice "
                                f"{self._mollie_format_move_label(other_posted_today)} charged today."
                            )
                            break

                if block_msg:
                    def _hold_left_behind_blocked():
                        invoice.sudo().write({"mollie_recovery_checked_at": now})
                        orders._mollie_put_on_hold(invoice, "blocked", block_msg, retry_date=False)

                    self._mollie_save_post_charge_result(
                        _hold_left_behind_blocked, auto_commit=auto_commit,
                    )
                    continue

                # Requirement 4: left-behind draft charged NOW gets monta_renewal_run_started_utc = now!
                run_now = fields.Datetime.now()
                ctx = {
                    "recurring_automatic": True,
                    "monta_renewal_run": True,
                    "monta_renewal_run_started_utc": run_now,
                }
                orders.with_context(**ctx)._process_auto_invoice(invoice.with_context(**ctx))
                self._mollie_commit_cursor(auto_commit)

                # Part 1.1: Send newly posted left-behind renewal invoice via standard _process_invoices_to_send
                invoice.invalidate_recordset(["state", "is_move_sent", "mollie_send_attempt_at"])
                if invoice.state == "posted":
                    orders._mollie_send_recovered_invoice(invoice, auto_commit=auto_commit)
            except psycopg2.errors.LockNotAvailable:
                _logger.info("⏭️ Recovery Pass 3 skipped invoice %s — lock conflict during processing.", invoice.id)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()
            except Exception as err:
                _logger.exception("⚠️ Recovery Pass 3 unexpected error for invoice %s: %s", invoice.id, err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()

        # ---------------------------------------------------------------------
        # Pass 4: Posted new-flow invoice (within 48h, newest on order) with payment_exception still True
        # Start from account.move (posted, accepted, started within 48h) so unrelated exceptions
        # never consume batch slots (Bug 5).
        # ---------------------------------------------------------------------
        if "payment_exception" in self._fields and "next_invoice_date" in self._fields:
            self.env.flush_all()
            self.env.cr.execute(
                """
                SELECT DISTINCT so.id
                FROM account_move m
                JOIN account_move_line aml ON aml.move_id = m.id
                JOIN sale_order_line_invoice_rel rel ON rel.invoice_line_id = aml.id
                JOIN sale_order_line sol ON sol.id = rel.order_line_id
                JOIN sale_order so ON so.id = sol.order_id
                WHERE m.state = 'posted'
                  AND m.mollie_charge_state = 'accepted'
                  AND m.mollie_charge_started_at >= %s
                  AND m.company_id IN %s
                  AND so.payment_exception = TRUE
                  AND so.mollie_hold_reason IS NULL
                  AND so.next_invoice_date > %s
                  AND so.plan_id IS NOT NULL
                ORDER BY so.id ASC
                LIMIT %s
                """,
                (cutoff_48h, company_tuple, today, MOLLIE_RECOVERY_BATCH_LIMIT),
            )
            exc_order_ids = [r[0] for r in self.env.cr.fetchall()]
            exc_orders = self.sudo().browse(exc_order_ids)

            for order in exc_orders:
                try:
                    # Must have NO draft invoices left on the order
                    if order.invoice_ids.filtered(lambda m: m.state == "draft"):
                        continue
                    newest_inv = order.invoice_ids.filtered(
                        lambda m: m.move_type == "out_invoice"
                    ).sorted("id", reverse=True)[:1]
                    if (
                        not newest_inv
                        or newest_inv.state != "posted"
                        or newest_inv.mollie_charge_state != "accepted"
                        or not newest_inv.mollie_charge_started_at
                        or newest_inv.mollie_charge_started_at < cutoff_48h
                    ):
                        continue

                    try:
                        with self.env.cr.savepoint():
                            self.env.cr.execute(
                                "SELECT id, payment_exception, mollie_hold_reason, next_invoice_date "
                                "FROM sale_order WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                                (order.id,),
                            )
                            row = self.env.cr.fetchone()
                    except psycopg2.errors.LockNotAvailable:
                        _logger.info("⏭️ Recovery Pass 4 skipped order %s — row locked.", order.id)
                        continue

                    if not row or not row[1] or row[2] or not row[3] or row[3] <= today:
                        continue

                    def _clear_stale_payment_exception():
                        order.sudo().write({"payment_exception": False})

                    self._mollie_save_post_charge_result(
                        _clear_stale_payment_exception, auto_commit=auto_commit,
                    )
                except Exception as err:
                    _logger.exception("⚠️ Recovery Pass 4 unexpected error for order %s: %s", order.id, err)
                    if auto_commit:
                        self.env.cr.rollback()
                        self.env.invalidate_all()

        # ---------------------------------------------------------------------
        # Pass 5 (Bug 3): Posted accepted invoice (10 min .. 60 days), not_paid/partial,
        # no 'done' transaction yet, while order says 'paid' OR transaction is missing/draft.
        # Normal pending SEPA invoices with a 'pending' transaction are excluded in SQL.
        # ---------------------------------------------------------------------
        self.env.flush_all()
        self.env.cr.execute(
            """
            SELECT m.id
            FROM account_move m
            WHERE m.state = 'posted'
              AND m.mollie_charge_state = 'accepted'
              AND m.mollie_payment_id IS NOT NULL
              AND m.payment_state IN ('not_paid', 'partial')
              AND m.mollie_charge_started_at <= %s
              AND m.mollie_charge_started_at >= %s
              AND m.company_id IN %s
              AND NOT EXISTS (
                  SELECT 1
                  FROM payment_transaction t
                  JOIN payment_provider p ON p.id = t.provider_id
                  WHERE t.provider_reference = m.mollie_payment_id
                    AND p.code = 'mollie'
                    AND t.state = 'done'
              )
              AND (
                  NOT EXISTS (
                      SELECT 1
                      FROM payment_transaction t
                      JOIN payment_provider p ON p.id = t.provider_id
                      WHERE t.provider_reference = m.mollie_payment_id
                        AND p.code = 'mollie'
                        AND t.state <> 'draft'
                  )
                  OR EXISTS (
                      SELECT 1
                      FROM account_move_line aml
                      JOIN sale_order_line_invoice_rel rel ON rel.invoice_line_id = aml.id
                      JOIN sale_order_line sol ON sol.id = rel.order_line_id
                      JOIN sale_order so ON so.id = sol.order_id
                      WHERE aml.move_id = m.id
                        AND so.mollie_last_payment_status = 'paid'
                  )
              )
            ORDER BY m.mollie_recovery_checked_at ASC NULLS FIRST,
                     m.mollie_charge_started_at ASC NULLS FIRST,
                     m.id ASC
            LIMIT %s
            """,
            (cutoff_10m, cutoff_60d, company_tuple, MOLLIE_RECOVERY_BATCH_LIMIT),
        )
        unbooked_ids = [r[0] for r in self.env.cr.fetchall()]
        unbooked_invoices = AccountMove.browse(unbooked_ids)

        for invoice in unbooked_invoices:
            try:
                orders = invoice.invoice_line_ids.mapped("sale_line_ids.order_id")
                if not orders:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue

                payment_id = invoice.mollie_payment_id
                primary_order = orders[:1]
                company = invoice.company_id or primary_order.company_id
                provider = primary_order._get_mollie_provider(company=company)
                api_key, _reason = primary_order._mollie_get_safe_api_key(provider, for_charge=False)
                if not payment_id or not api_key:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue

                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                }
                # GET payment WITHOUT lock, then fresh transaction
                outcome, payment_data = primary_order._mollie_lookup_payment_for_recovery(
                    api_key=api_key,
                    payment_id=payment_id,
                    charge_customer_id=None,
                    charge_ref=None,
                    started_at=invoice.mollie_charge_started_at or now,
                )
                self._mollie_start_fresh_transaction(auto_commit)

                if outcome != "found":
                    _logger.info(
                        "⏳ Recovery Pass 5 waiting on posted invoice %s (payment %s): %s",
                        invoice.id, payment_id, payment_data,
                    )
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue

                try:
                    move_row = orders._mollie_lock_orders_and_invoice(invoice)
                except psycopg2.errors.LockNotAvailable:
                    _logger.info("⏭️ Recovery Pass 5 skipped invoice %s — row locked.", invoice.id)
                    continue

                invoice.invalidate_recordset(["state", "mollie_charge_state", "payment_state", "mollie_payment_id"])
                if (
                    not move_row
                    or move_row[1] != "posted"
                    or move_row[2] != "accepted"
                    or invoice.payment_state not in ("not_paid", "partial")
                ):
                    continue

                Tx = self.env["payment.transaction"].sudo()
                tx = Tx.search([
                    ("provider_reference", "=", payment_id),
                    ("provider_id.code", "=", "mollie"),
                ], limit=1)
                if tx and tx.state == "done":
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
                    continue

                status = (payment_data.get("status") or "").strip() if isinstance(payment_data.get("status"), str) else ""
                mollie_method_code = payment_data.get("method") if isinstance(payment_data.get("method"), str) else None
                amount_value = 0.0
                raw_amount = payment_data.get("amount")
                if isinstance(raw_amount, dict):
                    try:
                        amount_value = float(raw_amount.get("value") or 0.0)
                    except (ValueError, TypeError):
                        amount_value = 0.0
                if amount_value <= 0.0:
                    amount_value = invoice.amount_total

                paid_at = False
                if status == "paid" and payment_data.get("paidAt"):
                    try:
                        paid_at = date_parser.isoparse(payment_data["paidAt"]).replace(tzinfo=None)
                    except Exception:
                        paid_at = False

                cb_type, cb_amount = primary_order._mollie_extract_chargeback_info(payment_data, headers=headers)
                if cb_type == "full":
                    def _handle_pass5_chargeback():
                        invoice.sudo().write({"mollie_recovery_checked_at": now})
                        primary_order._mollie_handle_payment_failure(
                            payment_id,
                            "charged_back",
                            tx=tx or None,
                            invoice=invoice,
                            amount_value=amount_value,
                            charged_back_amount=cb_amount,
                        )
                    self._mollie_save_post_charge_result(
                        _handle_pass5_chargeback, auto_commit=auto_commit, payment_id=payment_id,
                    )
                elif status == "paid":
                    def _handle_pass5_paid():
                        ok = primary_order._process_mollie_payment_success(
                            payment_id,
                            amount_value,
                            tx=tx or None,
                            invoice=invoice,
                            mollie_method_code=mollie_method_code,
                            paid_at=paid_at,
                        )
                        if not ok:
                            raise UserError(_("Failed to book paid Mollie payment %s for invoice %s.", payment_id, invoice.name))
                        invoice.sudo().write({"mollie_recovery_checked_at": now})
                        for order in orders:
                            if (not order.last_payment_id) or (order.last_payment_id == payment_id):
                                order.sudo().write({
                                    "mollie_last_payment_status": "paid",
                                    "mollie_last_payment_paid": True,
                                    "mollie_last_payment_amount": amount_value,
                                    "mollie_last_payment_paid_at": paid_at or order.mollie_last_payment_paid_at or now,
                                    "mollie_last_payment_checked_at": now,
                                    "mollie_last_payment_unpaid_since": False,
                                })
                        orders._mollie_close_open_activities(invoice=invoice)
                    self._mollie_save_post_charge_result(
                        _handle_pass5_paid, auto_commit=auto_commit, payment_id=payment_id,
                    )
                elif status in MOLLIE_PENDING_STATUSES:
                    def _handle_pass5_pending():
                        primary_order._process_mollie_payment_pending(
                            payment_id,
                            status,
                            amount_value,
                            tx=tx or None,
                            invoice=invoice,
                            mollie_method_code=mollie_method_code,
                        )
                        invoice.sudo().write({"mollie_recovery_checked_at": now})
                        for order in orders:
                            if (not order.last_payment_id) or (order.last_payment_id == payment_id):
                                order.sudo().write({
                                    "mollie_last_payment_status": status,
                                    "mollie_last_payment_paid": False,
                                    "mollie_last_payment_amount": amount_value,
                                    "mollie_last_payment_checked_at": now,
                                })
                        orders._mollie_close_open_activities(invoice=invoice)
                    self._mollie_save_post_charge_result(
                        _handle_pass5_pending, auto_commit=auto_commit, payment_id=payment_id,
                    )
                elif status in ("failed", "canceled", "expired"):
                    def _handle_pass5_failed():
                        invoice.sudo().write({"mollie_recovery_checked_at": now})
                        primary_order._mollie_handle_payment_failure(
                            payment_id,
                            status,
                            tx=tx or None,
                            invoice=invoice,
                            amount_value=amount_value,
                        )
                    self._mollie_save_post_charge_result(
                        _handle_pass5_failed, auto_commit=auto_commit, payment_id=payment_id,
                    )
                else:
                    self._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
            except Exception as err:
                _logger.exception("⚠️ Recovery Pass 5 unexpected error for invoice %s: %s", invoice.id, err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()

        # ---------------------------------------------------------------------
        # Pass 6 (Part 1.1): Posted accepted invoices (10 min .. 48h old) with is_move_sent = False
        # Filtered directly in search (limit 50), retries at most once per hour on error.
        # ---------------------------------------------------------------------
        if "is_move_sent" in AccountMove._fields:
            unsent_domain = company_domain + [
                ("state", "=", "posted"),
                ("mollie_charge_state", "=", "accepted"),
                ("is_move_sent", "=", False),
                ("mollie_charge_started_at", "<=", cutoff_10m),
                ("mollie_charge_started_at", ">=", cutoff_48h),
                "|",
                    ("mollie_send_attempt_at", "=", False),
                    ("mollie_send_attempt_at", "<=", cutoff_1h),
            ]
            unsent_invoices = AccountMove.search(
                unsent_domain,
                order="mollie_send_attempt_at asc nulls first, mollie_charge_started_at asc, id asc",
                limit=MOLLIE_RECOVERY_BATCH_LIMIT,
            )
            for invoice in unsent_invoices:
                try:
                    orders = invoice.invoice_line_ids.mapped("sale_line_ids.order_id")
                    if not orders:
                        invoice.sudo().write({"mollie_send_attempt_at": now})
                        self._mollie_commit_cursor(auto_commit)
                        continue
                    orders._mollie_send_recovered_invoice(invoice, auto_commit=auto_commit)
                except Exception as err:
                    _logger.exception("⚠️ Recovery Pass 6 unexpected error for invoice %s: %s", invoice.id, err)
                    if auto_commit:
                        self.env.cr.rollback()
                        self.env.invalidate_all()

        return True

    # -------------------------------------------------------------------------
    # Step 4: Safe Held-Draft Deletion, Hold Release, Daily Summary & Manager Actions
    # -------------------------------------------------------------------------
    def _mollie_safe_delete_held_drafts(
        self,
        drafts=None,
        reason_label="retry release",
        clear_hold=True,
        reset_refused_count=False,
        clear_payment_exception=True,
        close_activities=False,
        auto_commit=None,
    ):
        """
        Step 4 (2.2 & 2.3): Safely delete held draft invoice(s) for all orders sharing those drafts,
        in the exact required order:
        1. Read payment IDs across all drafts and expand to all orders sharing those drafts.
        2. GET any existing Mollie payment IDs WITHOUT holding any lock.
        3. Fresh transaction.
        4. Lock ALL orders and ALL drafts together (fixed order), re-verify everything under lock.
           If lookup failed or payment is open/pending/authorized/paid: do NOT delete; set
           mollie_charge_state = 'unknown' + HOLD 'unknown' so Step 3 recovery handles it.
        5. Write ONE internal note on every order: draft id, amount, payment id, charge_ref, reason.
        6. Delete the draft(s) (with mollie_internal_draft_op=True), clear hold & payment_exception, commit.

        Returns:
            tuple(ok_bool, error_message_or_None)
        """
        if auto_commit is None:
            auto_commit = not bool(config['test_enable'] or config['test_file'])

        if drafts is None:
            drafts = self.invoice_ids.filtered(
                lambda m: (
                    m.state == "draft"
                    and m.mollie_renewal_draft
                    and m.move_type == "out_invoice"
                    and not m.mollie_charge_finished
                )
            )
        else:
            drafts = drafts.filtered(
                lambda m: (
                    m.exists()
                    and m.state == "draft"
                    and m.mollie_renewal_draft
                    and m.move_type == "out_invoice"
                    and not m.mollie_charge_finished
                )
            )

        # 2.3: Expand to ALL orders linked to these drafts so consolidated invoices release together or not at all
        all_orders = self | drafts.invoice_line_ids.mapped("sale_line_ids.order_id")
        if not all_orders:
            return (False, "No subscription order found for held draft.")

        # Pre-check open charge states before any HTTP call
        open_drafts = drafts.filtered(lambda d: d.mollie_charge_state in ("started", "accepted", "unknown"))
        if open_drafts:
            return (
                False,
                f"Cannot release draft {', '.join(self._mollie_format_move_label(d) for d in open_drafts)}: "
                f"a Mollie charge is already open ({open_drafts[:1].mollie_charge_state}).",
            )

        # Step 1: Read payment IDs before HTTP
        draft_pids = {d.id: d.mollie_payment_id for d in drafts if d.mollie_payment_id}
        primary_order = all_orders[:1]
        company = (drafts[:1].company_id if drafts else False) or primary_order.company_id
        provider = primary_order._get_mollie_provider(company=company)
        api_key = None
        if draft_pids:
            api_key, _reason = primary_order._mollie_get_safe_api_key(provider, for_charge=False)

        # Step 2: GET payments at Mollie WITHOUT lock
        unsafe_reasons = {}
        for draft_id, pid in draft_pids.items():
            if not api_key:
                unsafe_reasons[draft_id] = (pid, "Cannot verify Mollie payment (missing/unsafe API key).")
                continue
            outcome, data = primary_order._mollie_lookup_payment_for_recovery(
                api_key=api_key,
                payment_id=pid,
                charge_customer_id=None,
                charge_ref=None,
            )
            if outcome != "found":
                unsafe_reasons[draft_id] = (pid, f"Could not verify Mollie payment {pid} before deletion: {data}")
                continue
            st = (data.get("status") or "").strip() if isinstance(data.get("status"), str) else ""
            if st not in ("failed", "canceled", "expired"):
                unsafe_reasons[draft_id] = (
                    pid,
                    f"Mollie payment {pid} has status '{st or 'unknown'}' — draft must not be deleted.",
                )

        # Step 3: Fresh transaction after HTTP
        if draft_pids:
            self._mollie_start_fresh_transaction(auto_commit)

        # Step 4: Lock ALL orders (id ASC) and ALL drafts (id ASC) together
        self.env.flush_all()
        sorted_order_ids = tuple(sorted(all_orders.ids))
        sorted_draft_ids = tuple(sorted(drafts.ids))
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "SELECT id FROM sale_order WHERE id IN %s ORDER BY id FOR NO KEY UPDATE NOWAIT",
                    (sorted_order_ids,),
                )
                locked_rows = {}
                if sorted_draft_ids:
                    self.env.cr.execute(
                        "SELECT id, state, mollie_charge_state, mollie_payment_id, mollie_charge_ref, amount_total "
                        "FROM account_move WHERE id IN %s ORDER BY id FOR NO KEY UPDATE NOWAIT",
                        (sorted_draft_ids,),
                    )
                    for r in self.env.cr.fetchall():
                        locked_rows[r[0]] = r
        except psycopg2.errors.LockNotAvailable:
            return (False, "LOCKED")

        if drafts:
            drafts.invalidate_recordset(["state", "mollie_charge_state", "mollie_payment_id", "mollie_charge_ref"])

        # Re-verify every locked draft under lock
        for d_id, row in locked_rows.items():
            d_state, d_charge_state, d_pid = row[1], row[2], row[3]
            if d_state != "draft":
                continue
            if d_charge_state in ("started", "accepted", "unknown"):
                return (False, f"Draft #{d_id} now has open Mollie charge state '{d_charge_state}'.")
            if d_pid and d_pid != draft_pids.get(d_id):
                unsafe_reasons[d_id] = (d_pid, f"Draft #{d_id} gained unverified Mollie payment {d_pid}.")

        if unsafe_reasons:
            # 2.2: Lookup failed or status open/pending/authorized/paid -> do NOT delete; mark 'unknown' for recovery!
            first_d_id, (first_pid, first_msg) = next(iter(unsafe_reasons.items()))
            target_draft = self.env["account.move"].sudo().browse(first_d_id)

            def _mark_unsafe_unknown():
                now = fields.Datetime.now()
                for d_id, (pid, _msg) in unsafe_reasons.items():
                    d = self.env["account.move"].sudo().browse(d_id)
                    if d.exists() and d.state == "draft":
                        vals = {"mollie_charge_state": "unknown"}
                        if pid and not d.mollie_payment_id:
                            vals["mollie_payment_id"] = pid
                        if not d.mollie_charge_started_at:
                            vals["mollie_charge_started_at"] = d.create_date or now
                        d.with_context(mollie_internal_draft_op=True).write(vals)
                all_orders._mollie_put_on_hold(target_draft, "unknown", first_msg, retry_date=False)

            self._mollie_save_post_charge_result(
                _mark_unsafe_unknown, auto_commit=auto_commit, payment_id=first_pid,
            )
            return (False, first_msg)

        # Collect draft details before deletion for the internal note (Step 5)
        drafts_to_delete = self.env["account.move"].sudo().browse([
            d_id for d_id, row in locked_rows.items() if row[1] == "draft"
        ]).exists()
        note_lines = []
        for d in drafts_to_delete:
            row = locked_rows.get(d.id)
            d_amt = row[5] if row and row[5] is not None else d.amount_total
            d_pid = (row[3] if row else d.mollie_payment_id) or "none"
            d_ref = (row[4] if row else d.mollie_charge_ref) or "none"
            note_lines.append(
                f"Deleted held draft #{d.id} (amount={d_amt:.2f}, payment_id={d_pid}, "
                f"charge_ref={d_ref}, reason={reason_label})."
            )
        note_body = "\n".join(note_lines) if note_lines else f"Mollie hold cleared ({reason_label})."

        # Steps 5 & 6: Internal note, delete draft(s), clear hold & payment_exception, commit
        def _delete_and_release():
            for order in all_orders:
                try:
                    with self.env.cr.savepoint():
                        order.sudo().message_post(body=note_body, subtype_xmlid="mail.mt_note")
                except Exception as note_err:
                    _logger.warning("⚠️ Failed posting held-draft deletion note on %s: %s", order.name, note_err)

            if drafts_to_delete:
                drafts_to_delete.with_context(mollie_internal_draft_op=True).sudo().unlink()

            if clear_hold:
                all_orders._mollie_clear_hold_fields(
                    reset_refused_count=reset_refused_count,
                    clear_payment_exception=clear_payment_exception,
                )
            elif clear_payment_exception and "payment_exception" in all_orders._fields:
                all_orders.sudo().write({"payment_exception": False})

            if close_activities:
                all_orders._mollie_close_open_activities()

        saved = self._mollie_save_post_charge_result(_delete_and_release, auto_commit=auto_commit)
        if not saved:
            return (False, "Failed to persist held-draft release due to DB contention.")
        return (True, None)

    def _mollie_settings_are_ready(self, company, probe_cache=None):
        """
        Return True when the company's Mollie provider has a safe API key, journal, method line,
        AND a live GET https://api.mollie.com/v2/methods probe returns HTTP 200 (cached per run).
        """
        provider = self[:1]._get_mollie_provider(company=company)
        api_key, _reason = self[:1]._mollie_get_safe_api_key(provider, for_charge=True)
        if not api_key or not provider or not provider.journal_id:
            return False
        method_lines = provider.journal_id.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == provider
        )
        if not method_lines:
            return False

        cache_key = (company.id if company else 0, api_key)
        if probe_cache is not None and cache_key in probe_cache:
            return probe_cache[cache_key]

        ready = False
        try:
            resp = self[:1]._mollie_api_request(
                "GET",
                "https://api.mollie.com/v2/methods",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=15,
            )
            ready = bool(resp is not None and getattr(resp, "status_code", None) == 200)
        except Exception as err:
            _logger.warning("⚠️ Mollie settings probe GET /v2/methods failed: %s", err)
            ready = False

        if probe_cache is not None:
            probe_cache[cache_key] = ready
        return ready

    @api.model
    def _mollie_release_holds(self):
        """
        Step 4 (2.5, 2.12, 2.13): Release eligible held orders at the start of the renewal cron
        (ONLY when 'New renewal flow' switch is ON; NEVER in the 5-minute status job).
        - Limit 200 orders per run, oldest mollie_retry_date first, each in its own try/except + commit.
        - Only auto-releases reasons ('refused', 'no_mandate', 'settings') with subscription_state='3_progress'
          and mollie_retry_date <= today.
        - 'no_mandate' & 'settings': check/sync first; if still unresolved, move mollie_retry_date to tomorrow
          without creating a new note, draft, or activity (ensures at most 1 check per day across batches).
        - Orders that still have a manual (non-renewal) draft are NOT released; retry_date moves to tomorrow.
        - Orders that became exempt are released immediately without requiring a mandate/settings.
        - Releases all orders sharing a consolidated draft together (2.3).
        """
        if not self._is_mollie_new_renewal_flow_enabled():
            return False

        auto_commit = not bool(config['test_enable'] or config['test_file'])
        today = fields.Date.today()
        tomorrow = today + datetime.timedelta(days=1)

        company_domain = self._mollie_recovery_company_domain()
        domain = company_domain + [
            ("mollie_hold_reason", "in", ("refused", "no_mandate", "settings")),
            ("mollie_retry_date", "!=", False),
            ("mollie_retry_date", "<=", today),
        ]
        if "subscription_state" in self._fields:
            domain.append(("subscription_state", "=", "3_progress"))

        candidates = self.sudo().search(
            domain,
            order="mollie_retry_date asc, id asc",
            limit=MOLLIE_RELEASE_HOLD_BATCH_LIMIT,
        )
        handled_order_ids = set()
        settings_probe_cache = {}

        for order in candidates:
            if order.id in handled_order_ids:
                continue
            try:
                drafts = order.invoice_ids.filtered(
                    lambda m: (
                        m.state == "draft"
                        and m.mollie_renewal_draft
                        and m.move_type == "out_invoice"
                        and not m.mollie_charge_finished
                    )
                )
                all_orders = order | drafts.invoice_line_ids.mapped("sale_line_ids.order_id")
                handled_order_ids.update(all_orders.ids)

                # Point 2 + 1.4: If any non-renewal draft (manual invoice / credit note) OR a reset
                # finished renewal draft exists on these orders, Odoo would skip the order anyway.
                # Keep the hold and move retry_date to tomorrow silently.
                other_drafts = all_orders.invoice_ids.filtered(
                    lambda m: (
                        m.state == "draft"
                        and not (m.mollie_renewal_draft and m.move_type == "out_invoice" and not m.mollie_charge_finished)
                    )
                )
                if other_drafts:
                    def _bump_manual_draft_retry():
                        all_orders.sudo().write({"mollie_retry_date": tomorrow})

                    self._mollie_save_post_charge_result(_bump_manual_draft_retry, auto_commit=auto_commit)
                    continue

                # If order(s) became exempt, release directly so super() posts without charging (2.11)
                if all_orders._mollie_all_orders_exempt():
                    all_orders._mollie_safe_delete_held_drafts(
                        drafts=drafts,
                        reason_label="exempt hold release",
                        clear_hold=True,
                        reset_refused_count=True,
                        clear_payment_exception=True,
                        close_activities=True,
                        auto_commit=auto_commit,
                    )
                    continue

                reason = order.mollie_hold_reason
                if reason == "no_mandate":
                    # 2.5 + Fix 3: Sync mandate, COMMIT so the new mandate is not rolled back, then fresh tx
                    partner = all_orders[:1].partner_id
                    if partner.mollie_customer_id:
                        partner.action_fetch_mollie_mandate()
                        self._mollie_commit_cursor(auto_commit)
                        self._mollie_start_fresh_transaction(auto_commit)
                        partner.invalidate_recordset(["mollie_mandate_id", "mollie_mandate_status"])
                    usable = bool(
                        partner.mollie_customer_id
                        and partner.mollie_mandate_id
                        and partner.mollie_mandate_status == "valid"
                    )
                    if not usable:
                        def _bump_no_mandate_retry():
                            all_orders.sudo().write({"mollie_retry_date": tomorrow})

                        self._mollie_save_post_charge_result(_bump_no_mandate_retry, auto_commit=auto_commit)
                        continue
                elif reason == "settings":
                    # 2.5 + Fix 7: Check API key, journal, method line & live GET /v2/methods (cached per run)
                    company = (drafts[:1].company_id if drafts else False) or all_orders[:1].company_id
                    had_cached = (company.id if company else 0) in {k[0] for k in settings_probe_cache}
                    ready = all_orders._mollie_settings_are_ready(company, probe_cache=settings_probe_cache)
                    if not had_cached:
                        self._mollie_start_fresh_transaction(auto_commit)
                    if not ready:
                        def _bump_settings_retry():
                            all_orders.sudo().write({"mollie_retry_date": tomorrow})

                        self._mollie_save_post_charge_result(_bump_settings_retry, auto_commit=auto_commit)
                        continue

                # Safe release (keep mollie_refused_count for 'refused' so 2nd refusal triggers 2nd-refusal handling!)
                all_orders._mollie_safe_delete_held_drafts(
                    drafts=drafts,
                    reason_label=f"scheduled retry ({reason})",
                    clear_hold=True,
                    reset_refused_count=(reason != "refused"),
                    clear_payment_exception=True,
                    auto_commit=auto_commit,
                )
            except Exception as err:
                _logger.exception("⚠️ _mollie_release_holds failed for order %s: %s", order.name, err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()

        return True

    @api.model
    def _mollie_update_daily_summary_activity(self):
        """
        Step 4 (2.14): Maintain ONE Finance activity per day with DB-computed totals:
        charged today + currently held per reason. Updates the same activity on repeat runs.
        No customer email.
        """
        if not self._is_mollie_new_renewal_flow_enabled():
            return False

        auto_commit = not bool(config['test_enable'] or config['test_file'])
        today = fields.Date.today()
        today_start = datetime.datetime.combine(today, datetime.time.min)
        tomorrow_start = today_start + datetime.timedelta(days=1)

        company_ids = self._mollie_recovery_company_ids()
        if not company_ids:
            return False

        AccountMove = self.env["account.move"].sudo()
        Activity = self.env["mail.activity"].sudo()
        Company = self.env["res.company"].sudo()

        for cid in company_ids:
            try:
                company = Company.browse(cid)
                if not company.exists() or not company.partner_id:
                    continue

                charged_count = AccountMove.search_count([
                    ("company_id", "=", cid),
                    ("mollie_charge_state", "=", "accepted"),
                    ("mollie_charge_started_at", ">=", today_start),
                    ("mollie_charge_started_at", "<", tomorrow_start),
                ])

                held_counts = {}
                total_held = 0
                for reason_key, reason_label in MOLLIE_HOLD_REASONS:
                    cnt = self.sudo().search_count([
                        ("company_id", "=", cid),
                        ("mollie_hold_reason", "=", reason_key),
                    ])
                    if cnt:
                        held_counts[reason_label] = cnt
                        total_held += cnt

                if charged_count == 0 and total_held == 0:
                    continue

                summary = f"Mollie Daily Renewal Summary ({company.name}, {today.isoformat()})"
                held_rows = "".join(
                    f"<li><b>{escape(label)}:</b> {cnt}</li>"
                    for label, cnt in held_counts.items()
                ) or "<li>None</li>"
                note = (
                    f"<p><b>Mollie Renewal Summary for {escape(company.name)} ({today.isoformat()}):</b></p>"
                    f"<ul>"
                    f"<li><b>Charged today:</b> {charged_count}</li>"
                    f"<li><b>Currently on hold (total):</b> {total_held}</li>"
                    f"</ul>"
                    f"<p><b>Held by reason:</b></p>"
                    f"<ul>{held_rows}</ul>"
                )

                def _upsert_summary():
                    existing = Activity.search([
                        ("res_model", "=", "res.partner"),
                        ("res_id", "=", company.partner_id.id),
                        ("summary", "=", summary),
                    ], limit=1)
                    if existing:
                        existing.write({"note": note})
                    else:
                        self.with_company(company)._mollie_schedule_finance_activity(
                            company.partner_id,
                            summary=summary,
                            note=note,
                        )

                self._mollie_save_post_charge_result(_upsert_summary, auto_commit=auto_commit)
            except Exception as err:
                _logger.warning("⚠️ Failed updating Mollie daily renewal summary for company %s: %s", cid, err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()

        return True

    @api.model
    def action_open_mollie_no_usable_mandate(self):
        """Open 'No Usable Mandate' list scoped to the configured Mollie company."""
        company_ids = self._mollie_recovery_company_ids()
        domain = [
            ("plan_id", "!=", False),
            ("state", "in", ("sale", "done")),
            ("subscription_state", "=", "3_progress"),
            ("mollie_exempt", "=", False),
            "|",
                ("mollie_mandate_id", "=", False),
                ("mollie_mandate_status", "!=", "valid"),
        ]
        if company_ids:
            domain.append(("company_id", "in", company_ids))
        list_view = self.env.ref("mollie_recurring_payments.view_mollie_no_usable_mandate_list", raise_if_not_found=False)
        return {
            "type": "ir.actions.act_window",
            "name": _("No Usable Mandate"),
            "res_model": "sale.order",
            "view_mode": "list,form",
            "views": [(list_view.id if list_view else False, "list"), (False, "form")],
            "domain": domain,
            "help": _(
                "<p class='o_view_nocontent_smiling_face'>All running non-exempt subscriptions have a usable Mollie mandate.</p>"
                "<p>Running subscriptions without a usable recurring mandate (and not marked as paying another way) are listed here.</p>"
            ),
        }

    # -------------------------------------------------------------------------
    # Step 4 Manager Buttons: Charge again, Check at Mollie now, No payment at Mollie
    # -------------------------------------------------------------------------
    def action_mollie_charge_again(self):
        """
        Step 4 (2.7 & 2.8) + Fixes 2, 4, 5: Manually release hold and charge this subscription immediately.
        Restricted to Accounting or Sales Managers; runs with sudo() after rights check.
        """
        self.ensure_one()
        if not self._mollie_user_can_change_exempt():
            raise AccessError(_("Only Accounting or Sales Managers can run 'Charge again'."))

        actor_name = self.env.user.name or self.env.user.login or "Manager"
        self_sudo = self.sudo()
        auto_commit = not bool(config['test_enable'] or config['test_file'])

        if not self_sudo._is_mollie_new_renewal_flow_enabled():
            raise UserError(_("Cannot charge again: 'New renewal flow' is currently OFF."))

        if "subscription_state" in self_sudo._fields and self_sudo.subscription_state != "3_progress":
            raise UserError(_("Cannot charge again: subscription is not in progress (3_progress)."))

        today = fields.Date.today()
        if "next_invoice_date" in self_sudo._fields and self_sudo.next_invoice_date and self_sudo.next_invoice_date > today:
            raise UserError(_("Cannot charge again: next invoice date (%s) is in the future.", self_sudo.next_invoice_date))

        drafts = self_sudo.invoice_ids.filtered(
            lambda m: (
                m.state == "draft"
                and m.mollie_renewal_draft
                and m.move_type == "out_invoice"
                and not m.mollie_charge_finished
            )
        )
        if any(d.mollie_charge_state in ("started", "accepted", "unknown") for d in drafts):
            raise UserError(_("Cannot charge again: a Mollie charge is already started, accepted, or unknown for this subscription."))

        all_orders = self_sudo | drafts.invoice_line_ids.mapped("sale_line_ids.order_id")

        # Fix 2 + 1.4: Block if any manual (non-renewal) draft or reset finished renewal draft exists
        other_drafts = all_orders.invoice_ids.filtered(
            lambda m: (
                m.state == "draft"
                and not (m.mollie_renewal_draft and m.move_type == "out_invoice" and not m.mollie_charge_finished)
            )
        )
        if other_drafts:
            raise UserError(_("There is another draft invoice on this order. Post or delete it first"))

        ok, err_msg = all_orders._mollie_safe_delete_held_drafts(
            drafts=drafts,
            reason_label=f"Charge again by {actor_name}",
            clear_hold=True,
            reset_refused_count=True,
            clear_payment_exception=True,
            close_activities=True,
            auto_commit=auto_commit,
        )
        if not ok:
            if err_msg == "LOCKED":
                raise UserError(_("This subscription is currently locked by another process. Please wait and try again."))
            raise UserError(err_msg or _("Could not release held draft for Charge again."))

        existing_inv_ids = set(all_orders.invoice_ids.ids)

        # 2.7 + Fix 4: Pass Monta context under sudo(); if anything fails after release,
        # place on HOLD blocked so the order is never left without a hold.
        try:
            all_orders.with_context(
                monta_renewal_run=True,
                monta_renewal_run_started_utc=fields.Datetime.now(),
            )._create_recurring_invoice()
        except Exception as charge_err:
            is_lock_or_serial = isinstance(
                charge_err,
                (
                    psycopg2.errors.LockNotAvailable,
                    psycopg2.errors.SerializationFailure,
                    psycopg2.errors.DeadlockDetected,
                ),
            )
            _logger.exception("⚠️ Charge again by %s failed after release for %s: %s", actor_name, self_sudo.name, charge_err)
            if auto_commit:
                self.env.cr.rollback()
                self.env.invalidate_all()
            if is_lock_or_serial:
                all_orders.invalidate_recordset(["invoice_ids"])
                in_flight = all_orders.invoice_ids.filtered(
                    lambda m: (
                        (m.state == "draft" and not m.mollie_charge_finished and m.mollie_charge_state in ("started", "accepted", "unknown"))
                        or (m.id not in existing_inv_ids and m.state == "posted")
                    )
                )
                if in_flight:
                    return {
                        "type": "ir.actions.client",
                        "tag": "display_notification",
                        "params": {
                            "title": _("Mollie Charge Again"),
                            "message": _("Another process is already working on this order"),
                            "type": "warning",
                            "sticky": False,
                        },
                    }
            err_note = f"Charge again by {actor_name} failed: {charge_err}"

            def _hold_after_charge_again_error():
                latest_draft = all_orders.invoice_ids.filtered(lambda m: m.state == "draft").sorted("id", reverse=True)[:1]
                all_orders._mollie_put_on_hold(latest_draft or None, "blocked", err_note, retry_date=False)

            self._mollie_save_post_charge_result(_hold_after_charge_again_error, auto_commit=auto_commit)
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Mollie Charge Again"),
                    "message": _("Charge again failed and placed %(order)s on HOLD (blocked): %(err)s", order=self_sudo.name, err=str(charge_err)),
                    "type": "warning",
                    "sticky": False,
                },
            }

        all_orders.invalidate_recordset(["mollie_hold_reason", "mollie_hold_note", "last_payment_id", "invoice_ids"])
        new_posted = all_orders.invoice_ids.filtered(
            lambda m: m.id not in existing_inv_ids and m.state == "posted"
        )
        # Fix 5: Success ONLY when a new posted invoice has mollie_charge_state == 'accepted'
        # or is a posted invoice of an exempt order.
        succeeded = bool(
            new_posted.filtered(lambda m: m.mollie_charge_state == "accepted")
            or (all_orders._mollie_all_orders_exempt() and new_posted)
        )
        if succeeded:
            msg = _("Subscription %(order)s was charged and invoiced.", order=self_sudo.name)
            notif_type = "success"
        elif self_sudo.mollie_hold_reason:
            msg = _(
                "Charge again placed %(order)s on hold (%(reason)s): %(note)s",
                order=self_sudo.name,
                reason=self_sudo.mollie_hold_reason,
                note=self_sudo.mollie_hold_note or "",
            )
            notif_type = "warning"
        else:
            msg = _(
                "Charge again did not create a posted renewal invoice for %(order)s. Check the order and its invoices.",
                order=self_sudo.name,
            )
            notif_type = "warning"

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Mollie Charge Again"),
                "message": msg,
                "type": notif_type,
                "sticky": False,
            },
        }

    def action_mollie_check_now(self):
        """
        Step 4 (2.9) + Fixes 2, 4: Accounting-Manager-only button to run recovery immediately for this order's
        open/unknown renewal draft without the 10-minute or 1-hour waiting periods.
        """
        self.ensure_one()
        if not self._mollie_user_is_account_manager():
            raise AccessError(_("Only Accounting Managers can run 'Check at Mollie now'."))

        self_sudo = self.sudo()
        auto_commit = not bool(config['test_enable'] or config['test_file'])
        invoice = self_sudo.invoice_ids.filtered(
            lambda m: (
                m.state == "draft"
                and m.mollie_renewal_draft
                and m.move_type == "out_invoice"
                and not m.mollie_charge_finished
                and m.mollie_charge_state in ("started", "accepted", "unknown")
            )
        ).sorted("id", reverse=True)[:1]
        if not invoice:
            raise UserError(_("No draft invoice with an open Mollie charge (started/accepted/unknown) was found."))

        orders = self_sudo | invoice.invoice_line_ids.mapped("sale_line_ids.order_id")
        company = invoice.company_id or orders[:1].company_id
        provider = orders[:1]._get_mollie_provider(company=company)
        api_key, block_reason = orders[:1]._mollie_get_safe_api_key(provider, for_charge=False)
        if not api_key:
            raise UserError(_("Cannot check Mollie right now: %s", block_reason or "API key unavailable."))

        started_at = invoice.mollie_charge_started_at or invoice.create_date or fields.Datetime.now()
        outcome, result = orders[:1]._mollie_lookup_payment_for_recovery(
            api_key=api_key,
            payment_id=invoice.mollie_payment_id or None,
            charge_customer_id=invoice.mollie_charge_customer_id or None,
            charge_ref=invoice.mollie_charge_ref or None,
            started_at=started_at,
        )
        self_sudo._mollie_start_fresh_transaction(auto_commit)

        if outcome == "found":
            self_sudo._mollie_recover_apply_found_payment(
                orders=orders,
                invoice=invoice,
                payment_data=result,
                expected_states=("started", "accepted", "unknown"),
                started_at=started_at,
                auto_commit=auto_commit,
            )
            invoice.invalidate_recordset(["state", "mollie_charge_state"])
            if invoice.state == "posted":
                msg = _("Mollie payment found and invoice posted.")
                notif_type = "success"
            else:
                msg = _(
                    "Mollie payment found; invoice stays draft (charge_state=%(state)s, hold=%(hold)s).",
                    state=invoice.mollie_charge_state or "none",
                    hold=self_sudo.mollie_hold_reason or "none",
                )
                notif_type = "warning"
        elif outcome == "not_found":
            self_sudo._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
            msg = _("No matching payment was found at Mollie. Use 'No payment at Mollie' if you want to clear it for re-charging.")
            notif_type = "warning"
        else:
            self_sudo._mollie_touch_recovery_checked_at(invoice, auto_commit=auto_commit)
            msg = _("Mollie lookup failed: %s", result)
            notif_type = "danger"

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Mollie Check Now"),
                "message": msg,
                "type": notif_type,
                "sticky": False,
            },
        }

    def action_mollie_confirm_no_payment(self):
        """
        Step 4 (2.9) + Fixes 2, 4: Accounting-Manager-only button for HOLD unknown.
        1. Looks up at Mollie first.
        2. Payment found & matching -> finishes it (never releases).
        3. Payment found & mismatched (amount/currency/invoice_id) -> raises UserError.
        4. Lookup failed -> raises UserError.
        5. Surely not found -> clears charge fields keeping mollie_charge_attempt, sets HOLD 'blocked'
           so a manager can then click 'Charge again'.
        """
        self.ensure_one()
        if not self._mollie_user_is_account_manager():
            raise AccessError(_("Only Accounting Managers can run 'No payment at Mollie'."))

        actor_name = self.env.user.name or self.env.user.login or "Manager"
        self_sudo = self.sudo()
        auto_commit = not bool(config['test_enable'] or config['test_file'])
        invoice = self_sudo.invoice_ids.filtered(
            lambda m: (
                m.state == "draft"
                and m.mollie_renewal_draft
                and m.move_type == "out_invoice"
                and not m.mollie_charge_finished
                and m.mollie_charge_state in ("started", "unknown")
            )
        ).sorted("id", reverse=True)[:1]
        if not invoice:
            raise UserError(_("No draft invoice in 'started' or 'unknown' state was found for this subscription."))

        orders = self_sudo | invoice.invoice_line_ids.mapped("sale_line_ids.order_id")
        company = invoice.company_id or orders[:1].company_id
        provider = orders[:1]._get_mollie_provider(company=company)
        api_key, block_reason = orders[:1]._mollie_get_safe_api_key(provider, for_charge=False)
        if not api_key:
            raise UserError(_("Cannot verify with Mollie right now: %s", block_reason or "API key unavailable."))

        started_at = invoice.mollie_charge_started_at or invoice.create_date or fields.Datetime.now()
        charge_ref = invoice.mollie_charge_ref
        outcome, result = orders[:1]._mollie_lookup_payment_for_recovery(
            api_key=api_key,
            payment_id=invoice.mollie_payment_id or None,
            charge_customer_id=invoice.mollie_charge_customer_id or None,
            charge_ref=charge_ref or None,
            started_at=started_at,
        )
        self_sudo._mollie_start_fresh_transaction(auto_commit)

        if outcome == "failed":
            raise UserError(_("Mollie lookup failed (%s). Cannot confirm absence of payment.", result))

        if outcome == "found":
            is_valid, _parsed, mismatch_reason = self_sudo._mollie_parse_and_verify_recovered_payment(invoice, result)
            if not is_valid:
                raise UserError(_("A payment was found at Mollie, but it does not match this invoice: %s", mismatch_reason))
            # Found & matching -> finish it, do NOT release!
            self_sudo._mollie_recover_apply_found_payment(
                orders=orders,
                invoice=invoice,
                payment_data=result,
                expected_states=("started", "unknown"),
                started_at=started_at,
                auto_commit=auto_commit,
            )
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Mollie Payment Found"),
                    "message": _("A matching payment was found at Mollie and processed instead of releasing."),
                    "type": "success",
                    "sticky": False,
                },
            }

        # Surely not found -> lock, re-check, clear charge fields keeping mollie_charge_attempt, HOLD blocked
        try:
            move_row = orders._mollie_lock_orders_and_invoice(invoice)
        except psycopg2.errors.LockNotAvailable:
            raise UserError(_("This subscription is currently locked by another process. Please try again."))

        if not move_row or move_row[1] != "draft" or move_row[2] not in ("started", "unknown"):
            raise UserError(_("Invoice state changed while verifying. Please refresh and check again."))

        def _clear_and_block():
            invoice.with_context(mollie_internal_draft_op=True).sudo().write({
                "mollie_charge_state": False,
                "mollie_payment_id": False,
                "mollie_charge_ref": False,
                "mollie_charge_started_at": False,
                "mollie_charge_customer_id": False,
                "mollie_recovery_checked_at": False,
                "mollie_unresolved_alerted": False,
            })
            orders._mollie_put_on_hold(
                invoice,
                "blocked",
                f"Confirmed no payment at Mollie by {actor_name} for {charge_ref or self_sudo._mollie_format_move_label(invoice)}; ready for manual Charge again.",
                retry_date=False,
            )

        self_sudo._mollie_save_post_charge_result(_clear_and_block, auto_commit=auto_commit, charge_ref=charge_ref)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("No Payment at Mollie Confirmed"),
                "message": _("Charge state cleared and order placed on HOLD (blocked). You may now use 'Charge again'."),
                "type": "warning",
                "sticky": False,
            },
        }

    # -------------------------------------------------------------------------
    # Subscription cron: charge first, then create invoice (standard Odoo override)
    # -------------------------------------------------------------------------
    @api.model
    def _cron_recurring_create_invoice(self):
        """
        Overridden to inject Mollie recurring payment processing.
        - When 'New renewal flow' is ON: skip the legacy pre-invoice charging loop and delegate
          directly to super() so charging happens inside _process_auto_invoice.
        - When 'New renewal flow' is OFF: keep the exact 18.0.7.6.0 legacy flow unchanged.
        """
        if self._is_mollie_new_renewal_flow_enabled():
            _logger.info("🆕 New Mollie renewal flow is ON — running recovery and hold release before standard invoice run.")
            auto_commit = not bool(config['test_enable'] or config['test_file'])
            try:
                self._mollie_recover_renewals()
            except Exception as rec_err:
                _logger.exception("⚠️ Mollie renewal recovery failed at start of renewal cron — continuing: %s", rec_err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()
            try:
                self._mollie_release_holds()
            except Exception as rel_err:
                _logger.exception("⚠️ Mollie hold release failed at start of renewal cron — continuing: %s", rel_err)
                if auto_commit:
                    self.env.cr.rollback()
                    self.env.invalidate_all()
            res = super()._cron_recurring_create_invoice()
            try:
                self._mollie_update_daily_summary_activity()
            except Exception as sum_err:
                _logger.warning("⚠️ Mollie daily summary activity update failed: %s", sum_err)
            return res

        today = fields.Date.today()
        orders = self.search(self._mollie_subscription_base_domain(today=today))

        if not orders:
            _logger.info("✅ No Mollie subscription payments due for %s", today)
            return super()._cron_recurring_create_invoice()

        _logger.info("💳 Processing %d Mollie subscription(s) due for payment", len(orders))

        webhook_url = self._get_mollie_webhook_url()
        charged_orders = self.env["sale.order"]
        charged_payloads = {}
        # Track orders skipped by the same-day duplicate guard (Issue 11) so if super() still
        # generates a new renewal invoice on the same date, we alert Finance instead of staying silent.
        skipped_duplicate_orders = {}
        charged_pre_invoice_ids = {}

        for order in orders:
            if order._is_subscription_charge_blocked():
                _logger.info("⏭️ Skipped Mollie charge for %s because subscription is blocked.", order.name)
                continue

            # Bug 2c: When switched OFF during/after using the new flow, skip orders on hold
            # or having a protected draft (started/accepted/unknown or mollie_renewal_draft=True).
            if order.mollie_hold_reason:
                _logger.warning(
                    "⏭️ Legacy Mollie renewal loop skipping order %s — order is on Mollie hold (%s).",
                    order.name, order.mollie_hold_reason,
                )
                continue

            protected_draft = self.env["account.move"].sudo().search([
                ("state", "=", "draft"),
                ("invoice_line_ids.sale_line_ids.order_id", "=", order.id),
                "|",
                    ("mollie_charge_state", "in", ("started", "accepted", "unknown")),
                    ("mollie_renewal_draft", "=", True),
            ], limit=1)
            if protected_draft:
                _logger.warning(
                    "⏭️ Legacy Mollie renewal loop skipping order %s — protected draft invoice %s "
                    "(charge_state=%s, mollie_renewal_draft=%s).",
                    order.name, protected_draft.id, protected_draft.mollie_charge_state, protected_draft.mollie_renewal_draft,
                )
                continue

            # Strict duplication check: skip if already charged for this renewal date unless previously failed
            if order.mollie_last_charged_date == today:
                if order.mollie_last_payment_status not in MOLLIE_TERMINAL_FAILURE_STATUSES:
                    _logger.warning(
                        "⏭️ Order %s already processed today (%s). Skipping charge to prevent duplication.",
                        order.name, order.last_payment_id,
                    )
                    skipped_duplicate_orders[order.id] = set(order.invoice_ids.ids)
                    continue

            charged_pre_invoice_ids[order.id] = set(order.invoice_ids.ids)

            mollie_provider = order._get_mollie_provider(company=order.company_id)
            api_key, block_reason = order._mollie_get_safe_api_key(mollie_provider, for_charge=True)
            if not api_key:
                _logger.error("🛑 Skipping Mollie charge for %s (company %s): %s", order.name, order.company_id.name, block_reason)
                continue

            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }

            amount = round(order.amount_total, 2)
            idempotency_key = f"mollie-charge-{order.id}-{today.isoformat()}"

            payload = {
                "amount": {"currency": order.currency_id.name or "EUR", "value": f"{amount:.2f}"},
                "customerId": order.partner_id.mollie_customer_id,
                "mandateId": order.partner_id.mollie_mandate_id,
                "description": f"Subscription renewal for {order.name}",
                "sequenceType": "recurring",
                "metadata": {
                    "order_id": order.id,
                    "company_id": order.company_id.id,
                    "renewal_date": today.isoformat(),
                },
            }
            if webhook_url:
                payload["webhookUrl"] = webhook_url

            try:
                response = order._mollie_api_request(
                    method="POST",
                    url="https://api.mollie.com/v2/payments",
                    json=payload,
                    headers=headers,
                    idempotency_key=idempotency_key,
                )
                data = response.json() if response is not None and response.content else {}

                if response is None or response.status_code not in (200, 201):
                    order.message_post(body=f"❌ Mollie payment failed: {data.get('detail', data)}")
                    _logger.error("❌ Mollie payment failed for %s: %s", order.name, data)
                    continue

                payment_id = data.get("id")
                status = data.get("status")
                now = fields.Datetime.now()
                # ONLY 'paid' counts as paid — pending/open/authorized must keep invoice open
                is_paid = (status == "paid")

                order.sudo().write({
                    "last_payment_id": payment_id,
                    "mollie_last_payment_status": status,
                    "mollie_last_payment_amount": amount,
                    "mollie_last_payment_checked_at": now,
                    "mollie_last_charged_date": today,
                    "mollie_last_payment_paid": is_paid,
                    "mollie_last_payment_paid_at": now if is_paid else False,
                    "mollie_partial_chargeback": False,
                    "mollie_charged_back_amount": 0.0,
                })

                order.message_post(
                    body=f"✅ Mollie Subscription Payment Initiated. ID: {payment_id} | Status: {status}"
                )
                charged_orders |= order
                charged_payloads[order.id] = data

            except Exception as e:
                _logger.exception("⚠️ Mollie exception for %s", order.name)
                order.message_post(body=f"⚠️ Mollie API exception: {str(e)}")

        if charged_orders:
            _logger.info("🧾 Deferring to standard sale_subscription to generate renewal invoices...")

        try:
            res = super()._cron_recurring_create_invoice()
        except Exception:
            _logger.exception("⚠️ Standard subscription invoice creation failed")
            res = False

        if charged_orders:
            _logger.info("💰 Creating payment transactions & applying status for charged Mollie renewals...")
            for order in charged_orders:
                try:
                    with self.env.cr.savepoint():
                        order._reconcile_with_mollie_payment(
                            payment_data=charged_payloads.get(order.id),
                            pre_invoice_ids=charged_pre_invoice_ids.get(order.id),
                        )
                except Exception:
                    _logger.exception(
                        "⚠️ Failed to process Mollie renewal transaction for order %s — "
                        "savepoint rolled back; other orders are unaffected.",
                        order.name,
                    )

        # Issue 11: If a same-day duplicate renewal created a new invoice while charging was
        # skipped by the duplicate-charge guard, alert Finance via chatter + mail.activity.
        if skipped_duplicate_orders:
            self.env.flush_all()
            AccountMove = self.env["account.move"].sudo()
            for order_id, prev_inv_ids in skipped_duplicate_orders.items():
                order = self.browse(order_id)
                order.order_line.invalidate_recordset(["invoice_lines"])
                order.invalidate_recordset(["invoice_ids"])
                new_invoices = AccountMove.search([
                    ("move_type", "=", "out_invoice"),
                    ("state", "in", ("draft", "posted")),
                    ("id", "not in", list(prev_inv_ids) or [0]),
                    ("invoice_line_ids.sale_line_ids.order_id", "=", order.id),
                ])
                if new_invoices:
                    try:
                        with self.env.cr.savepoint():
                            order._mollie_alert_same_day_duplicate_invoice(
                                new_invoices,
                                payment_id=order.last_payment_id,
                                renewal_date=today,
                            )
                    except Exception:
                        _logger.exception(
                            "⚠️ Failed to post same-day duplicate renewal alert for order %s", order.name
                        )

        return res

    def _mollie_alert_same_day_duplicate_invoice(self, new_invoices, payment_id=False, renewal_date=None):
        """
        Post chatter warnings and schedule a Finance mail.activity when a second renewal
        invoice is created on the same date as an existing Mollie charge (Issue 11).
        """
        self.ensure_one()
        inv_names = ", ".join(self._mollie_format_move_label(m) for m in new_invoices)
        date_str = str(renewal_date or fields.Date.today())
        msg = (
            f"⚠️ Mollie renewal charge skipped (same-day duplicate guard) for {inv_names}.\n"
            f"Subscription {self.name} was already charged on {date_str} "
            f"(Mollie payment {payment_id or 'N/A'}, status={self.mollie_last_payment_status or 'N/A'}).\n"
            f"No new Mollie charge or payment transaction was created — Finance review required "
            f"(collect manually or cancel duplicate invoice)."
        )
        self.message_post(body=msg)
        for inv in new_invoices:
            inv.message_post(body=msg)
            self._mollie_schedule_finance_activity(
                inv,
                summary=f"Mollie Renewal Charge Skipped (Same-Day Duplicate): {inv.name}",
                note=(
                    f"<p>A second renewal invoice <b>{inv.name}</b> was generated on <b>{date_str}</b> "
                    f"for subscription <b>{self.name}</b>, which was already charged via Mollie payment "
                    f"<b>{payment_id or 'N/A'}</b>.</p>"
                    f"<p>No automatic Mollie payment was created to prevent double-billing. "
                    f"Please collect manually or cancel the duplicate invoice.</p>"
                ),
            )

    def _subscription_post_success_free_renewal(self):
        """
        Safe per-record wrapper for _subscription_post_success_free_renewal when present
        on the installed sale_subscription module.
        """
        parent_method = getattr(super(), "_subscription_post_success_free_renewal", None)
        if not parent_method:
            return
        for order in self:
            try:
                super(SaleOrder, order)._subscription_post_success_free_renewal()
            except Exception:
                _logger.exception(
                    "⚠️ _subscription_post_success_free_renewal failed for order %s", order.name
                )

    # -------------------------------------------------------------------------
    # Payment Transaction & Invoice Helpers
    # -------------------------------------------------------------------------
    def _mollie_find_renewal_invoice(self, payment_id, tx=None, allow_paid=False, metadata=None):
        """
        Find the renewal invoice corresponding to a Mollie payment_id.
        Step 4 (2.4):
        - Lookup order: transaction -> mollie_payment_id -> metadata.invoice_id / metadata.charge_ref -> legacy fallback.
        - When metadata.invoice_id is present: ONLY use that exact invoice (return empty if deleted!).
        - When metadata.charge_ref is present: ONLY match by charge_ref (never fall back to newest unpaid!).
        - The fallback 'newest unpaid invoice' is ONLY allowed when neither invoice_id nor charge_ref is in metadata.
        """
        self.ensure_one()
        AccountMove = self.env["account.move"].sudo()
        if tx and tx.invoice_ids:
            inv = tx.invoice_ids.sorted("id", reverse=True)[:1]
            if inv:
                return inv

        self.env.flush_all()
        self.invalidate_recordset(["invoice_ids"])

        tagged = self.invoice_ids.filtered(
            lambda inv: inv.mollie_payment_id == payment_id and inv.state in ("draft", "posted")
        ).sorted("id", reverse=True)[:1]
        if tagged:
            return tagged

        meta = metadata if isinstance(metadata, dict) else {}
        meta_inv_id = meta.get("invoice_id")
        meta_charge_ref = meta.get("charge_ref")

        if meta_inv_id not in (None, "", False):
            try:
                inv = AccountMove.browse(int(meta_inv_id))
                if (
                    inv.exists()
                    and inv.state in ("draft", "posted")
                    and (allow_paid or inv.payment_state not in ("in_payment", "paid", "reversed"))
                ):
                    return inv
            except (ValueError, TypeError):
                pass
            return AccountMove.browse()

        if meta_charge_ref not in (None, "", False):
            by_ref = self.invoice_ids.filtered(
                lambda inv: inv.mollie_charge_ref == str(meta_charge_ref)
                and inv.state in ("draft", "posted")
                and (allow_paid or inv.payment_state not in ("in_payment", "paid", "reversed"))
            ).sorted("id", reverse=True)[:1]
            return by_ref

        # Step 5 (2.3): Legacy fallback 'newest unpaid invoice' must NEVER pick a new-flow
        # renewal draft or an invoice already tagged with a different mollie_payment_id.
        candidates = self.invoice_ids.filtered(
            lambda inv: inv.state in ("draft", "posted")
            and not inv.mollie_renewal_draft
            and (not inv.mollie_payment_id or inv.mollie_payment_id == payment_id)
            and (allow_paid or inv.payment_state not in ("in_payment", "paid", "reversed"))
        ).sorted("id", reverse=True)[:1]
        return candidates

    def _mollie_build_unique_tx_reference(self, payment_id, invoice=None):
        """Build a unique payment.transaction reference containing the invoice number and tr_ ID."""
        self.ensure_one()
        prefix = invoice.name if (invoice and invoice.name and invoice.name != "/") else self.name
        base_ref = f"{prefix} - {payment_id}" if prefix else payment_id
        Tx = self.env["payment.transaction"].sudo()
        ref = base_ref
        counter = 1
        while Tx.search_count([("reference", "=", ref)]):
            counter += 1
            ref = f"{base_ref} ({counter})"
        return ref

    def _mollie_get_tx_amount(self, amount_value, invoice=None):
        """Amount to register in Odoo = what Mollie really collected.

        The invoice residual is only used when Mollie's amount is unknown, or when
        both differ by a rounding cent or two."""
        self.ensure_one()
        residual = invoice.amount_residual if invoice else 0.0
        if not amount_value:
            return residual if residual > 0 else (invoice.amount_total if invoice else self.amount_total)
        if residual > 0 and float_compare(abs(residual - amount_value), 0.02, precision_digits=2) <= 0:
            return residual
        return amount_value

    def _mollie_alert_amount_mismatch(self, payment_id, amount_value, invoice):
        """Tell Finance when Mollie's amount differs from the open invoice amount.
        Must never block or roll back payment processing."""
        self.ensure_one()
        if not invoice or not amount_value or invoice.amount_residual <= 0:
            return
        residual = invoice.amount_residual
        if float_compare(abs(residual - amount_value), 0.02, precision_digits=2) <= 0:
            return
        currency = invoice.currency_id.name or "EUR"
        _logger.warning(
            "Mollie payment %s is %.2f but invoice %s has %.2f open (order %s).",
            payment_id, amount_value, invoice.name, residual, self.name,
        )
        try:
            with self.env.cr.savepoint():
                self._mollie_schedule_finance_activity(
                    invoice,
                    summary=f"Mollie Amount Mismatch: {payment_id}",
                    note=(
                        f"<p>Mollie payment <b>{payment_id}</b> for subscription <b>{self.name}</b> is "
                        f"<b>{amount_value:.2f} {currency}</b>, but invoice <b>{invoice.name}</b> has "
                        f"<b>{residual:.2f} {currency}</b> open.</p>"
                        f"<p>Only the Mollie amount is registered. Please check the invoice.</p>"
                    ),
                )
        except Exception:
            _logger.exception("Could not create the Mollie amount mismatch activity for %s", payment_id)

    def _mollie_find_or_create_transaction(self, payment_id, amount_value, invoice=None, mollie_method_code=None):
        """
        Idempotently find or create a payment.transaction for a Mollie renewal payment.
        - provider = Mollie (scoped to invoice/order company)
        - provider_reference = tr_...
        - invoice_ids = renewal invoice
        - operation = 'offline'
        - mollie_subscription_order_id = self (avoids triggering sale.order confirmation hooks)
        """
        self.ensure_one()
        Tx = self.env["payment.transaction"].sudo()
        tx = Tx.search([
            ("provider_reference", "=", payment_id),
            ("provider_id.code", "=", "mollie"),
        ], limit=1)

        if tx:
            write_vals = {"mollie_last_checked_at": fields.Datetime.now()}
            if tx.state in ("draft", "pending"):
                # Repair open transactions that were created with the invoice amount
                tx_invoice = invoice or tx.invoice_ids[:1]
                collected = self._mollie_get_tx_amount(amount_value, invoice=tx_invoice)
                if float_compare(tx.amount, collected, precision_digits=2) != 0:
                    write_vals["amount"] = collected
                self._mollie_alert_amount_mismatch(payment_id, amount_value, tx_invoice)
            if not tx.mollie_subscription_order_id:
                write_vals["mollie_subscription_order_id"] = self.id
            if invoice and invoice not in tx.invoice_ids:
                write_vals["invoice_ids"] = [Command.link(invoice.id)]
                if tx.state in ("draft", "pending") and invoice.name and invoice.name != "/" and invoice.name not in (tx.reference or ""):
                    write_vals["reference"] = self._mollie_build_unique_tx_reference(payment_id, invoice=invoice)
            tx.write(write_vals)
            if invoice and not invoice.mollie_payment_id:
                invoice.sudo().write({"mollie_payment_id": payment_id})
            return tx

        company = (invoice.company_id if invoice else False) or self.company_id
        provider = self._get_mollie_provider(company=company)
        if not provider:
            raise UserError(_("No Mollie payment provider found for company '%s'.", company.name))
        if not provider.journal_id:
            raise UserError(_(
                "Mollie payment provider '%s' (company '%s') has no Payment Journal configured.",
                provider.name, company.name,
            ))
        method_lines = provider.journal_id.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == provider
        )
        if not method_lines:
            raise UserError(_(
                "Journal '%s' has no inbound payment method line linked to provider '%s'.",
                provider.journal_id.display_name, provider.name,
            ))

        payment_method = self._get_mollie_payment_method(provider, mollie_method_code=mollie_method_code)
        if not payment_method:
            raise UserError(_("No payment.method record found for Mollie provider '%s'.", provider.name))

        tx_amount = self._mollie_get_tx_amount(amount_value, invoice=invoice)
        self._mollie_alert_amount_mismatch(payment_id, amount_value, invoice)
        tx_currency = (invoice.currency_id if invoice else False) or self.currency_id
        reference = self._mollie_build_unique_tx_reference(payment_id, invoice=invoice)

        tx_vals = {
            "provider_id": provider.id,
            "payment_method_id": payment_method.id,
            "reference": reference,
            "provider_reference": payment_id,
            "amount": tx_amount,
            "currency_id": tx_currency.id,
            "partner_id": self.partner_id.id,
            "operation": "offline",
            "mollie_subscription_order_id": self.id,
            "mollie_last_checked_at": fields.Datetime.now(),
        }
        if invoice:
            tx_vals["invoice_ids"] = [Command.set(invoice.ids)]

        tx = Tx.with_company(company).create(tx_vals)
        if invoice and not invoice.mollie_payment_id:
            invoice.sudo().write({"mollie_payment_id": payment_id})

        _logger.info(
            "🧾 Created payment.transaction %s (provider_reference=%s) for order %s / invoice %s",
            tx.reference, payment_id, self.name, invoice.name if invoice else "N/A",
        )
        return tx

    def _reconcile_with_mollie_payment(self, payment_data=None, pre_invoice_ids=None):
        """
        Called right after standard subscription invoice creation in _cron_recurring_create_invoice.
        Always creates the Mollie payment.transaction for the renewal invoice:
        - If status == 'paid': finalizes transaction & posts PMOLLI/... payment on Mollie journal.
        - If status in ('pending', 'open', 'authorized'): marks transaction pending; invoice stays OPEN.
        - If status in terminal failure states: runs unified failure handler.
        - If Mollie returned an idempotent payment_id already tied to an earlier invoice while a
          brand-new invoice was just created (Issue 11), alerts Finance via chatter + activity.
        """
        self.ensure_one()
        payment_id = self.last_payment_id
        if not payment_id:
            return

        # Detect if Mollie's Idempotency-Key returned a payment already linked to a different invoice
        if pre_invoice_ids is not None:
            self.env.flush_all()
            self.order_line.invalidate_recordset(["invoice_lines"])
            self.invalidate_recordset(["invoice_ids"])
            new_invoices = self.env["account.move"].sudo().search([
                ("move_type", "=", "out_invoice"),
                ("state", "in", ("draft", "posted")),
                ("id", "not in", list(pre_invoice_ids) or [0]),
                ("invoice_line_ids.sale_line_ids.order_id", "=", self.id),
            ])
            existing_tx = self.env["payment.transaction"].sudo().search([
                ("provider_reference", "=", payment_id),
                ("provider_id.code", "=", "mollie"),
            ], limit=1)
            if new_invoices and existing_tx and existing_tx.invoice_ids and not (new_invoices & existing_tx.invoice_ids):
                self._mollie_alert_same_day_duplicate_invoice(
                    new_invoices,
                    payment_id=payment_id,
                    renewal_date=self.mollie_last_charged_date or fields.Date.today(),
                )
                return

        status = (payment_data or {}).get("status") or self.mollie_last_payment_status
        mollie_method_code = (payment_data or {}).get("method")
        amount_value = self.mollie_last_payment_amount or self.amount_total
        if payment_data:
            amount_data = payment_data.get("amount") or {}
            try:
                parsed_amt = float(amount_data.get("value") or 0.0)
                if parsed_amt > 0:
                    amount_value = parsed_amt
            except (ValueError, TypeError):
                pass

        if status == "paid":
            self._process_mollie_payment_success(
                payment_id,
                amount_value,
                mollie_method_code=mollie_method_code,
            )
        elif status in MOLLIE_PENDING_STATUSES:
            self._process_mollie_payment_pending(
                payment_id,
                status,
                amount_value,
                mollie_method_code=mollie_method_code,
            )
        elif status in MOLLIE_TERMINAL_FAILURE_STATUSES:
            self._mollie_handle_payment_failure(
                payment_id,
                status,
                amount_value=amount_value,
            )

    def _process_mollie_payment_pending(
        self,
        payment_id,
        status,
        amount_value,
        tx=None,
        invoice=None,
        mollie_method_code=None,
        metadata=None,
    ):
        """
        Keep a pending/open/authorized Mollie renewal payment in pending state on payment.transaction.
        Does NOT register an account.payment — the invoice remains open until Mollie reports 'paid'.
        """
        self.ensure_one()
        if invoice is None:
            invoice = self._mollie_find_renewal_invoice(payment_id, tx=tx, allow_paid=False, metadata=metadata)
        if invoice and invoice.state == "draft":
            if invoice.mollie_renewal_draft:
                _logger.info(
                    "⏭️ Skipping _process_mollie_payment_pending for payment %s — draft invoice %s is a new-flow renewal draft.",
                    payment_id, invoice.id,
                )
                return tx
            invoice.sudo().action_post()

        tx = tx or self._mollie_find_or_create_transaction(
            payment_id,
            amount_value,
            invoice=invoice,
            mollie_method_code=mollie_method_code,
        )
        if invoice and invoice not in tx.invoice_ids:
            tx.sudo().write({"invoice_ids": [Command.link(invoice.id)]})
        if invoice and not invoice.mollie_payment_id:
            invoice.sudo().write({"mollie_payment_id": payment_id})

        if tx.state == "draft":
            tx._set_pending(
                state_message=f"Mollie payment {payment_id} is '{status}' (awaiting settlement)."
            )
        tx.sudo().write({"mollie_last_checked_at": fields.Datetime.now()})

        _logger.info(
            "⏳ Mollie payment %s is '%s' for order %s — transaction %s kept pending, invoice %s stays open.",
            payment_id, status, self.name, tx.reference, invoice.name if invoice else "N/A",
        )
        return tx

    def _process_mollie_payment_success(
        self,
        payment_id,
        amount_value,
        tx=None,
        invoice=None,
        mollie_method_code=None,
        paid_at=False,
        metadata=None,
    ):
        """
        Process a confirmed 'paid' Mollie renewal payment via Odoo's standard payment.transaction flow:
        - Idempotent per tr_... payment_id (no duplicate payments on duplicate webhooks or polls)
        - Creates/reuses payment.transaction (provider=Mollie, provider_reference=tr_..., invoice_ids=[invoice])
        - Calls _set_done() + _post_process() so Odoo creates the account.payment (PMOLLI/...) on
          the Mollie journal using the Mollie payment method line (outstanding account 103001)
          and reconciles it with the renewal invoice.
        """
        self.ensure_one()
        _logger.info("✅ Processing Mollie payment success payment_id=%s order=%s", payment_id, self.name)

        now = fields.Datetime.now()
        if tx is None:
            tx = self.env["payment.transaction"].sudo().search([
                ("provider_reference", "=", payment_id),
                ("provider_id.code", "=", "mollie"),
            ], limit=1)

        # Idempotency check 1: payment already created on the transaction and still active
        if tx and tx.payment_id and not tx.payment_id.mollie_reversal_move_id:
            pay = tx.payment_id
            if pay.state not in ("cancel", "canceled") and (
                not pay.move_id or (pay.move_id.exists() and pay.move_id.state == "posted")
            ):
                tx.sudo().write({
                    "mollie_paid_at": paid_at or tx.mollie_paid_at or now,
                    "mollie_last_checked_at": now,
                })
                _logger.info("⏭️ Mollie payment %s already posted via tx %s (%s).", payment_id, tx.reference, pay.name)
                return True

        # Idempotency check 2: pre-existing active account.payment tagged with mollie_payment_id
        existing_payment = self.env["account.payment"].sudo().search([
            ("mollie_payment_id", "=", payment_id),
            ("mollie_reversal_move_id", "=", False),
        ], limit=1)
        if existing_payment and existing_payment.state not in ("cancel", "canceled") and (
            not existing_payment.move_id or (existing_payment.move_id.exists() and existing_payment.move_id.state == "posted")
        ):
            _logger.info("⏭️ Mollie payment %s already posted in Odoo (%s).", payment_id, existing_payment.name)
            if tx:
                tx.sudo().write({
                    "mollie_paid_at": paid_at or tx.mollie_paid_at or now,
                    "mollie_last_checked_at": now,
                })
            return True

        # Find the renewal invoice
        if invoice is None:
            invoice = self._mollie_find_renewal_invoice(payment_id, tx=tx, allow_paid=False, metadata=metadata)
        if not invoice:
            _logger.warning(
                "⚠️ No eligible unpaid invoice for order %s / payment %s — already paid or no invoice yet.",
                self.name, payment_id,
            )
            return True

        if invoice.state == "draft":
            if invoice.mollie_renewal_draft:
                _logger.info(
                    "⏭️ Skipping _process_mollie_payment_success for payment %s — draft invoice %s is a new-flow renewal draft.",
                    payment_id, invoice.id,
                )
                return True
            invoice.sudo().action_post()

        if invoice.payment_state in ("in_payment", "paid"):
            if not invoice.mollie_payment_id:
                invoice.sudo().write({"mollie_payment_id": payment_id})
            return True

        # Step 5 (2.4): Lock the transaction row (or invoice row if no tx yet) and re-check
        # for an existing payment before booking so two concurrent webhooks create at most ONE account.payment.
        self.env.flush_all()
        if tx:
            self.env.cr.execute(
                "SELECT id FROM payment_transaction WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                (tx.id,),
            )
            tx.invalidate_recordset(["state", "payment_id", "is_post_processed"])
        else:
            self.env.cr.execute(
                "SELECT id FROM account_move WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                (invoice.id,),
            )
            invoice.invalidate_recordset(["state", "payment_state", "amount_residual"])

        if tx and tx.payment_id and not tx.payment_id.mollie_reversal_move_id:
            pay = tx.payment_id
            if pay.state not in ("cancel", "canceled") and (
                not pay.move_id or (pay.move_id.exists() and pay.move_id.state == "posted")
            ):
                tx.sudo().write({
                    "mollie_paid_at": paid_at or tx.mollie_paid_at or now,
                    "mollie_last_checked_at": now,
                })
                _logger.info("⏭️ Mollie payment %s already posted after lock via tx %s (%s).", payment_id, tx.reference, pay.name)
                return True

        recheck_payment = self.env["account.payment"].sudo().search([
            ("mollie_payment_id", "=", payment_id),
            ("mollie_reversal_move_id", "=", False),
        ], limit=1)
        if recheck_payment and recheck_payment.state not in ("cancel", "canceled") and (
            not recheck_payment.move_id or (recheck_payment.move_id.exists() and recheck_payment.move_id.state == "posted")
        ):
            _logger.info("⏭️ Mollie payment %s already posted after lock (%s).", payment_id, recheck_payment.name)
            return True

        tx = self._mollie_find_or_create_transaction(
            payment_id,
            amount_value,
            invoice=invoice,
            mollie_method_code=mollie_method_code,
        )

        # Read-only journal/account setup check — wrapped in savepoint + try/except so
        # any error here can NEVER block or roll back payment processing.
        try:
            with self.env.cr.savepoint():
                if tx.provider_id:
                    tx.provider_id._mollie_check_journal_account_setup(log_warning=True)
        except Exception as check_err:
            _logger.warning(
                "⚠️ Non-blocking Mollie setup check failed for order %s / payment %s: %s",
                self.name, payment_id, check_err,
            )

        # Transition transaction to done and run Odoo's standard post-processing to create & reconcile PMOLLI/...
        if tx.state != "done":
            tx._set_done()

        if not tx.payment_id:
            if not tx.is_post_processed:
                tx._post_process()
            # Safety net if post_process had already run earlier while in another state
            if not tx.payment_id:
                tx._create_payment()

        tx.sudo().write({
            "mollie_paid_at": paid_at or tx.mollie_paid_at or now,
            "mollie_last_checked_at": now,
        })

        payment = tx.payment_id
        if payment:
            self.env.flush_all()
            invoice.invalidate_recordset(["payment_state", "amount_residual"])
            # Ensure reconciliation if standard _create_payment left receivable lines unreconciled
            if invoice.payment_state not in ("in_payment", "paid") and payment.move_id and payment.move_id.state == "posted":
                pay_recv = payment.move_id.line_ids.filtered(
                    lambda l: l.account_id.account_type == "asset_receivable" and not l.reconciled
                )
                inv_recv = invoice.line_ids.filtered(
                    lambda l: l.account_id.account_type == "asset_receivable" and not l.reconciled
                )
                matching_accounts = pay_recv.mapped("account_id") & inv_recv.mapped("account_id")
                if matching_accounts:
                    lines_to_reconcile = (pay_recv | inv_recv).filtered(
                        lambda l: l.account_id in matching_accounts
                    )
                    if lines_to_reconcile:
                        lines_to_reconcile.sudo().reconcile()
                        invoice.invalidate_recordset(["payment_state", "amount_residual"])

            _logger.info(
                "✅ Mollie payment %s posted as %s (journal=%s, method=%s) | Invoice %s payment_state=%s residual=%s",
                payment_id,
                payment.name,
                payment.journal_id.display_name,
                payment.payment_method_line_id.display_name,
                invoice.name,
                invoice.payment_state,
                invoice.amount_residual,
            )
            return True

        _logger.error("❌ Transaction %s reached done but no account.payment was created for %s.", tx.reference, payment_id)
        return False

    # -------------------------------------------------------------------------
    # Chargeback Detection & Payment Reversal / Unified Failure Handling
    # -------------------------------------------------------------------------
    def _mollie_extract_chargeback_info(self, data, headers=None):
        """
        Inspect a Mollie v2 payment payload for chargebacks.
        In Mollie API v2, a charged-back payment keeps status == 'paid' and populates
        amountChargedBack (and _links.chargebacks). Also handles explicit status == 'charged_back'.

        Returns:
            tuple(chargeback_type, charged_back_amount)
            where chargeback_type is one of ('none', 'partial', 'full').
        """
        self.ensure_one()
        status = data.get("status")
        amount_data = data.get("amount") or {}
        try:
            total_amount = float(amount_data.get("value") or 0.0)
        except (ValueError, TypeError):
            total_amount = 0.0

        cb_data = data.get("amountChargedBack") or {}
        try:
            charged_back_amount = float(cb_data.get("value") or 0.0)
        except (ValueError, TypeError):
            charged_back_amount = 0.0

        # Fallback: if amountChargedBack is absent/zero but _links.chargebacks is present, query chargebacks endpoint
        links = data.get("_links") or {}
        cb_link = (links.get("chargebacks") or {}).get("href")
        if charged_back_amount <= 0.0 and cb_link and headers:
            try:
                cb_resp = self._mollie_api_request(
                    method="GET",
                    url=cb_link,
                    headers=headers,
                    timeout=15,
                    max_retries=2,
                )
                if cb_resp is not None and cb_resp.status_code == 200 and cb_resp.content:
                    cb_list = (cb_resp.json().get("_embedded") or {}).get("chargebacks") or []
                    for cb in cb_list:
                        if cb.get("reversedAt"):
                            continue
                        try:
                            charged_back_amount += float((cb.get("amount") or {}).get("value") or 0.0)
                        except (ValueError, TypeError):
                            pass
            except Exception as err:
                _logger.warning("⚠️ Failed to fetch Mollie chargebacks link %s: %s", cb_link, err)

        if status == "charged_back" and charged_back_amount <= 0.0:
            charged_back_amount = total_amount or self.mollie_last_payment_amount or self.amount_total
            return ("full", charged_back_amount)

        precision = (self.currency_id.rounding if self.currency_id else 0.01) or 0.01
        if float_compare(charged_back_amount, 0.0, precision_rounding=precision) <= 0:
            return ("none", 0.0)

        if total_amount > 0.0 and float_compare(charged_back_amount, total_amount, precision_rounding=precision) < 0:
            return ("partial", charged_back_amount)

        return ("full", charged_back_amount)

    def _mollie_reverse_or_cancel_payment(self, payment, payment_id, status):
        """
        Safely reverse or cancel a registered account.payment so the invoice reopens:
        1. Unreconcile receivable lines (breaks reconciliation with the invoice).
        2. Try action_draft() + action_cancel() inside a savepoint when no other lines
           (e.g. bank/Mollie settlement) remain reconciled.
        3. If direct cancellation fails (locked period, hashed/inalterable journal, or
           settled liquidity line), create and post a reversal journal entry in the
           current open period and reconcile its receivable line with the original payment.

        Does NOT swallow exceptions — raises on failure so callers do NOT advance
        mollie_last_payment_status and can retry later.
        """
        self.ensure_one()
        payment = payment.sudo()

        if payment.state in ("cancel", "canceled") or (
            payment.move_id and payment.move_id.exists() and payment.move_id.state == "cancel"
        ):
            _logger.info("ℹ️ Payment %s is already cancelled — skipping reversal.", payment.name)
            return ("already_cancelled", False)

        if payment.mollie_reversal_move_id:
            _logger.info(
                "ℹ️ Payment %s already has reversal entry %s — skipping reversal.",
                payment.name, payment.mollie_reversal_move_id.name,
            )
            return ("already_reversed", payment.mollie_reversal_move_id)

        move = payment.move_id

        # Step 1: Unreconcile receivable lines so the invoice is detached immediately
        if move and move.exists():
            recv_lines = move.line_ids.filtered(
                lambda l: l.account_id.account_type == "asset_receivable" and l.reconciled
            )
            if recv_lines:
                recv_lines.sudo().remove_move_reconcile()

        # Step 2: Attempt direct action_draft() + action_cancel() if no other lines (e.g. bank statement) are reconciled.
        # NOTE (Odoo 18): account.payment.action_draft() unlinks payment.move_id, and
        # account.payment.action_cancel() sets payment.state = 'canceled' (one 'l', with move_id = False).
        other_reconciled = move.line_ids.filtered("reconciled") if (move and move.exists()) else self.env["account.move.line"]
        if not other_reconciled:
            try:
                with self.env.cr.savepoint():
                    if payment.state != "draft":
                        payment.action_draft()
                    payment.action_cancel()
                payment.invalidate_recordset(["state", "move_id"])
                if payment.state in ("cancel", "canceled") or (
                    payment.move_id and payment.move_id.exists() and payment.move_id.state == "cancel"
                ):
                    _logger.info(
                        "🔄 Payment %s cancelled for Mollie payment %s (status=%s).",
                        payment.name, payment_id, status,
                    )
                    return ("cancelled", False)
            except Exception as cancel_err:
                _logger.warning(
                    "⚠️ Direct draft/cancel of payment %s failed (%s); falling back to reversal entry.",
                    payment.name, cancel_err,
                )

        # Step 3: Fallback to reversal journal entry (locked period, inalterable journal, or settled liquidity line).
        # Re-read payment.move_id cleanly so we never dereference a move deleted by action_draft().
        move = payment.move_id
        if not move or not move.exists() or move.state != "posted":
            raise UserError(_(
                "Cannot cancel or reverse payment %s (state=%s) for Mollie payment %s.",
                payment.name, payment.state, payment_id,
            ))

        # Ensure receivable lines are unreconciled before reversing
        recv_lines = move.line_ids.filtered(
            lambda l: l.account_id.account_type == "asset_receivable" and l.reconciled
        )
        if recv_lines:
            recv_lines.sudo().remove_move_reconcile()

        reversal_ref = f"Reversal of {payment.name} (Mollie {status}: {payment_id})"
        reversal_moves = move.sudo()._reverse_moves(
            default_values_list=[{
                "date": fields.Date.context_today(self),
                "ref": reversal_ref,
            }],
            cancel=False,
        )
        reversal_move = reversal_moves[:1]
        if not reversal_move:
            raise UserError(_("Failed to create reversal journal entry for payment %s.", payment.name))

        if reversal_move.state == "draft":
            reversal_move.sudo().action_post()

        # Reconcile original payment's receivable line against the reversal move's receivable line
        # so the partner ledger nets to zero while the invoice stays Not Paid.
        orig_recv = move.line_ids.filtered(
            lambda l: l.account_id.account_type == "asset_receivable" and not l.reconciled
        )
        rev_recv = reversal_move.line_ids.filtered(
            lambda l: l.account_id.account_type == "asset_receivable" and not l.reconciled
        )
        if orig_recv and rev_recv:
            (orig_recv | rev_recv).sudo().reconcile()

        payment.write({"mollie_reversal_move_id": reversal_move.id})
        _logger.info(
            "🔄 Created reversal entry %s for locked/reconciled payment %s (Mollie %s, status=%s).",
            reversal_move.name, payment.name, payment_id, status,
        )
        return ("reversed", reversal_move)

    def _mollie_handle_payment_failure(
        self,
        payment_id,
        status,
        tx=None,
        invoice=None,
        amount_value=0.0,
        charged_back_amount=0.0,
        metadata=None,
    ):
        """
        Unified failure handler for ALL Mollie renewal failures:
        failed, canceled, expired, and full charged_back.

        Order of operations (strictly preserved so failures can retry):
        1. Unreconcile and cancel/reverse any posted account.payment for payment_id.
           If reversal raises an exception, DO NOT update mollie_last_payment_status — let it bubble.
        2. Mark payment.transaction as canceled (and record chargeback metadata if applicable).
        3. Update sale.order status fields:
           - mollie_last_payment_status = status ('charged_back' for chargebacks)
           - mollie_last_payment_paid = False
           - mollie_last_payment_unpaid_since = now (if empty)
        4. If config flag 'Pause subscription on Mollie payment failure' is enabled,
           set subscription_state = '4_paused' and log in chatter.
        5. Log clear details in chatter on the order (and reopened invoice).
        """
        self.ensure_one()
        now = fields.Datetime.now()
        old_status = self.mollie_last_payment_status

        if tx is None:
            tx = self.env["payment.transaction"].sudo().search([
                ("provider_reference", "=", payment_id),
                ("provider_id.code", "=", "mollie"),
            ], limit=1)

        # Gather all Odoo payments associated with this Mollie tr_... payment_id
        payments = self.env["account.payment"].sudo().search([
            ("mollie_payment_id", "=", payment_id),
        ])
        if tx and tx.payment_id:
            payments |= tx.payment_id.sudo()

        # Step 5 (2.1): NEVER post a draft invoice on a failed payment.
        # If the draft has an open new-flow charge state, leave it to recovery.
        inv_for_check = invoice or self._mollie_find_renewal_invoice(
            payment_id, tx=tx, allow_paid=True, metadata=metadata
        )
        if (
            inv_for_check
            and inv_for_check.state == "draft"
            and inv_for_check.mollie_charge_state in ("started", "accepted", "unknown")
        ):
            _logger.info(
                "⏭️ Skipping _mollie_handle_payment_failure for payment %s — draft invoice %s has open charge state '%s' (recovery decides).",
                payment_id, inv_for_check.id, inv_for_check.mollie_charge_state,
            )
            return True

        # Ensure a cancelled payment.transaction audit record exists even if the payment went
        # directly to expired/failed/canceled without passing through pending first (Issue 9).
        # Skip for legacy payments (when an account.payment already exists without a renewal tx).
        # NEVER post a draft invoice here.
        if not tx and not payments and payment_id:
            try:
                inv_for_tx = inv_for_check if (inv_for_check and inv_for_check.state == "posted") else self.env["account.move"]
                if inv_for_tx:
                    tx = self._mollie_find_or_create_transaction(
                        payment_id,
                        amount_value or self.mollie_last_payment_amount or self.amount_total,
                        invoice=inv_for_tx,
                    )
            except Exception as tx_err:
                _logger.warning(
                    "⚠️ Could not create audit payment.transaction for failed/expired Mollie payment %s: %s",
                    payment_id, tx_err,
                )

        reversed_descriptions = []
        legacy_skipped_payments = self.env["account.payment"]
        affected_invoices = self.env["account.move"]
        if invoice:
            affected_invoices |= invoice
        if tx and tx.invoice_ids:
            affected_invoices |= tx.invoice_ids

        # Step 1: Only auto-reverse payments created by the new payment.transaction flow on the
        # Mollie journal. Legacy payments (e.g. Manual Payment on Rabobank journal 13 / 113002)
        # are NEVER auto-cancelled/reversed; instead we alert Finance via chatter + mail.activity.
        for pay in payments:
            if pay.move_id:
                reconciled_inv = pay.reconciled_invoice_ids if "reconciled_invoice_ids" in pay._fields else self.env["account.move"]
                affected_invoices |= reconciled_inv

            if not self._mollie_is_payment_auto_reversible(pay, tx=tx):
                is_cancelled = pay.state in ("cancel", "canceled") or (
                    pay.move_id and pay.move_id.exists() and pay.move_id.state == "cancel"
                )
                if not is_cancelled and not pay.mollie_reversal_move_id:
                    legacy_skipped_payments |= pay
                    _logger.warning(
                        "⚠️ Skipping automatic reversal of legacy payment %s (journal=%s, method=%s) "
                        "for Mollie payment %s (%s) — flagging for Finance.",
                        pay.name,
                        pay.journal_id.display_name,
                        pay.payment_method_line_id.display_name if pay.payment_method_line_id else "N/A",
                        payment_id,
                        status,
                    )
                continue

            outcome, rev_move = self._mollie_reverse_or_cancel_payment(pay, payment_id, status)
            if outcome == "cancelled":
                reversed_descriptions.append(f"{pay.name} (cancelled)")
            elif outcome == "reversed":
                reversed_descriptions.append(f"{pay.name} (reversed via {rev_move.name})")

        # Step 2: Update payment.transaction
        if tx:
            tx_msg = f"Mollie payment {payment_id} status: {status}."
            if tx.state in ("draft", "pending", "authorized"):
                tx._set_canceled(state_message=tx_msg)
            elif tx.state == "done":
                # Odoo's _set_canceled() ignores 'done' transactions; explicitly update for chargebacks
                tx.sudo().write({
                    "state": "cancel",
                    "state_message": tx_msg,
                })
            tx_extra = {"mollie_last_checked_at": now}
            if status == "charged_back":
                tx_extra.update({
                    "mollie_chargeback_status": "full",
                    "mollie_charged_back_amount": charged_back_amount or tx.amount,
                })
            tx.sudo().write(tx_extra)

        # Invalidate affected invoices so payment_state reflects reopened state
        if affected_invoices:
            self.env.flush_all()
            affected_invoices.invalidate_recordset(["payment_state", "amount_residual"])

        # Step 3 & Step 4 (2.4): Only update sale.order payment fields / auto-pause when this
        # payment_id IS the order's latest payment (never let an older payment overwrite newer fields!).
        # Step 5 (2.5): Propagate payment fields & auto-pause to ALL orders linked to affected_invoices
        all_orders = self | affected_invoices.invoice_line_ids.mapped("sale_line_ids.order_id")
        auto_paused = False
        for target_order in all_orders:
            is_latest = (not target_order.last_payment_id) or (target_order.last_payment_id == payment_id)
            if is_latest:
                order_vals = {
                    "mollie_last_payment_status": status,
                    "mollie_last_payment_paid": False,
                    "mollie_last_payment_checked_at": now,
                }
                if not target_order.mollie_last_payment_unpaid_since:
                    order_vals["mollie_last_payment_unpaid_since"] = now
                if status == "charged_back":
                    order_vals["mollie_charged_back_amount"] = (
                        charged_back_amount or amount_value or target_order.mollie_last_payment_amount
                    )
                    order_vals["mollie_partial_chargeback"] = False
                target_order.sudo().write(order_vals)

            # Fix 10: Auto-pause also applies to failures/chargebacks of older payments (not deleted drafts,
            # which are already filtered out in _mollie_sync_payment_data), while leaving payment fields untouched.
            if target_order._is_mollie_auto_pause_enabled():
                if "subscription_state" in target_order._fields and target_order.subscription_state != "4_paused":
                    target_order.sudo().write({"subscription_state": "4_paused"})
                    auto_paused = True

        # Step 5: Chatter logging + Finance mail.activity for legacy payments.
        # Avoid re-posting duplicate chatter notes when a webhook is replayed after the same
        # failure status was already recorded (including legacy payments which stay unreversed).
        should_notify = bool(reversed_descriptions or old_status != status or auto_paused)
        if should_notify:
            inv_list = ", ".join(self._mollie_format_move_label(m) for m in affected_invoices) if affected_invoices else "N/A"
            lines = [f"🔴 Mollie payment {payment_id} status is '{status}'."]
            if reversed_descriptions:
                lines.append(f"Odoo payment(s) updated: {', '.join(reversed_descriptions)}.")
                lines.append(f"Invoice(s) reopened to Not Paid: {inv_list}.")
            if legacy_skipped_payments:
                legacy_info = ", ".join(
                    f"{p.name} ({p.journal_id.display_name})" for p in legacy_skipped_payments
                )
                lines.append(
                    f"⚠️ Legacy pre-upgrade payment(s) NOT auto-reversed (Finance review required): {legacy_info}. "
                    f"Invoice(s): {inv_list}."
                )
            elif not reversed_descriptions and affected_invoices:
                lines.append(f"Invoice(s) remain open: {inv_list}.")
            if auto_paused:
                lines.append("⏸️ Subscription automatically paused (subscription_state = '4_paused').")
            self.message_post(body="\n".join(lines))

            if reversed_descriptions:
                for inv in affected_invoices:
                    inv.message_post(
                        body=(
                            f"🔴 Reopened due to Mollie payment {payment_id} ({status}). "
                            f"Reversed payment(s): {', '.join(reversed_descriptions)}."
                        )
                    )

            if legacy_skipped_payments:
                legacy_info = ", ".join(
                    f"{p.name} ({p.journal_id.display_name})" for p in legacy_skipped_payments
                )
                activity_target = affected_invoices[:1] or self
                activity_summary = f"Mollie Legacy Payment {status}: {payment_id}"
                activity_note = (
                    f"<p>Mollie reported <b>{status}</b> for legacy renewal payment <b>{payment_id}</b> "
                    f"on subscription <b>{self.name}</b> (Invoice: {inv_list}).</p>"
                    f"<p>Legacy Odoo payment(s) <b>{legacy_info}</b> were <b>NOT</b> automatically "
                    f"cancelled/reversed because Finance may have already moved them manually from 113002 to 103001. "
                    f"Please review and unreconcile/reverse manually as appropriate.</p>"
                )
                self._mollie_schedule_finance_activity(activity_target, activity_summary, activity_note)
                for inv in affected_invoices:
                    inv.message_post(
                        body=(
                            f"⚠️ Mollie reported '{status}' for legacy payment {payment_id} ({legacy_info}). "
                            f"Not auto-reversed — Finance activity created for manual review."
                        )
                    )

        return True

    def _process_mollie_payment_failure(self, payment_id, status):
        """Backwards-compatible alias delegating to the unified failure handler."""
        return self._mollie_handle_payment_failure(payment_id, status)

    # -------------------------------------------------------------------------
    # Status Synchronization (shared by Webhook, Cron 105, and Manual Refresh)
    # -------------------------------------------------------------------------
    def _mollie_sync_payment_data(self, payment_id, data, tx=None, headers=None):
        """
        Apply a verified Mollie v2 GET /v2/payments/{id} payload to this sale order,
        its payment.transaction, and its renewal invoice.
        """
        self.ensure_one()

        # Step 3 Requirement 2 + Bug 2a + Step 4 (2.4):
        # 1) If metadata.invoice_id points to an invoice that no longer exists (deleted draft),
        #    change nothing on the order or any new invoice, log it, alert Finance if 'paid', return True (200).
        # 2) ALWAYS protect new-flow drafts (started / accepted / unknown) regardless of the switch.
        AccountMove = self.env["account.move"].sudo()
        matched_moves = AccountMove.browse()
        if payment_id:
            matched_moves |= AccountMove.search([("mollie_payment_id", "=", payment_id)])
        metadata = (data or {}).get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        meta_inv_id = metadata.get("invoice_id")
        if meta_inv_id not in (None, "", False):
            try:
                meta_inv_int = int(meta_inv_id)
                meta_inv = AccountMove.browse(meta_inv_int)
                if meta_inv.exists():
                    matched_moves |= meta_inv
                else:
                    # 2.4: Deleted draft invoice — never fall back to a newer invoice!
                    _logger.info(
                        "⏭️ Ignoring Mollie webhook/sync for payment %s (status=%s) — invoice #%s no longer exists.",
                        payment_id, (data or {}).get("status"), meta_inv_int,
                    )
                    if (data or {}).get("status") == "paid":
                        amt_str = ((data or {}).get("amount") or {}).get("value", "N/A") if isinstance((data or {}).get("amount"), dict) else "N/A"
                        cur_str = ((data or {}).get("amount") or {}).get("currency", "EUR") if isinstance((data or {}).get("amount"), dict) else "EUR"
                        self._mollie_schedule_finance_activity(
                            self,
                            summary=f"Mollie Paid Payment for Deleted Invoice: {payment_id}",
                            note=(
                                f"<p>Mollie reported status <b>paid</b> for payment <b>{escape(payment_id or '')}</b> "
                                f"(<b>{escape(str(amt_str))} {escape(str(cur_str))}</b>) referencing deleted draft invoice "
                                f"<b>#{meta_inv_int}</b> on subscription <b>{escape(self.name or '')}</b>.</p>"
                                f"<p>No invoice or order fields were modified. Please review in Accounting.</p>"
                            ),
                        )
                    return True
            except (ValueError, TypeError):
                pass
        protected_draft = matched_moves.filtered(
            lambda m: m.state == "draft" and m.mollie_charge_state in ("started", "accepted", "unknown")
        )[:1]
        if protected_draft:
            _logger.info(
                "⏭️ Skipping _mollie_sync_payment_data for payment %s — draft invoice %s has mollie_charge_state='%s' (handled by recovery).",
                payment_id, protected_draft.id, protected_draft.mollie_charge_state,
            )
            return True

        now = fields.Datetime.now()
        old_status = self.mollie_last_payment_status
        status = data.get("status")
        mollie_method_code = data.get("method")

        amount_data = data.get("amount") or {}
        try:
            amount_value = float(amount_data.get("value") or 0.0)
        except (ValueError, TypeError):
            amount_value = 0.0

        paid_at = False
        paid_at_str = data.get("paidAt")
        if paid_at_str:
            try:
                paid_at = date_parser.isoparse(paid_at_str).replace(tzinfo=None)
            except Exception:
                paid_at = False

        if tx is None:
            tx = self.env["payment.transaction"].sudo().search([
                ("provider_reference", "=", payment_id),
                ("provider_id.code", "=", "mollie"),
            ], limit=1)

        # 1. Chargeback detection (Mollie v2 keeps status == 'paid' on chargebacks!)
        cb_type, charged_back_amount = self._mollie_extract_chargeback_info(data, headers=headers)

        if cb_type == "full":
            return self._mollie_handle_payment_failure(
                payment_id,
                "charged_back",
                tx=tx,
                amount_value=amount_value,
                charged_back_amount=charged_back_amount,
                metadata=metadata,
            )

        if cb_type == "partial":
            prev_cb_amount = (
                tx.mollie_charged_back_amount
                if (tx and tx.mollie_chargeback_status == "partial")
                else self.mollie_charged_back_amount
            ) or 0.0
            precision = (self.currency_id.rounding if self.currency_id else 0.01) or 0.01
            already_flagged = (
                (tx and tx.mollie_chargeback_status == "partial")
                or self.mollie_partial_chargeback
            )
            is_new_partial = (
                not already_flagged
                or float_compare(charged_back_amount, prev_cb_amount, precision_rounding=precision) != 0
            )

            inv = self._mollie_find_renewal_invoice(payment_id, tx=tx, allow_paid=True, metadata=metadata)
            all_orders = self | (inv.invoice_line_ids.mapped("sale_line_ids.order_id") if inv else self.env["sale.order"])
            for target_order in all_orders:
                if (not target_order.last_payment_id) or (target_order.last_payment_id == payment_id):
                    target_order.sudo().write({
                        "mollie_partial_chargeback": True,
                        "mollie_charged_back_amount": charged_back_amount,
                        "mollie_last_payment_checked_at": now,
                    })
            if tx:
                tx.sudo().write({
                    "mollie_chargeback_status": "partial",
                    "mollie_charged_back_amount": charged_back_amount,
                    "mollie_last_checked_at": now,
                })

            if is_new_partial:
                _logger.warning(
                    "⚠️ Partial chargeback detected for order %s / payment %s: %.2f of %.2f %s — flagged for Finance.",
                    self.name, payment_id, charged_back_amount, amount_value, self.currency_id.name or "EUR",
                )
                currency_name = self.currency_id.name or "EUR"
                msg = (
                    f"⚠️ Partial chargeback reported by Mollie for payment {payment_id}: "
                    f"{charged_back_amount:.2f} {currency_name} of {amount_value:.2f}. "
                    f"Invoice was NOT automatically reopened — Finance review required."
                )
                self.message_post(body=msg)
                if inv:
                    inv.message_post(body=msg)
                activity_target = inv or self
                activity_summary = f"Mollie Partial Chargeback: {payment_id}"
                activity_note = (
                    f"<p>Mollie reported a <b>partial chargeback</b> of "
                    f"<b>{charged_back_amount:.2f} {currency_name}</b> (out of {amount_value:.2f} {currency_name}) "
                    f"for payment <b>{payment_id}</b> on subscription <b>{self.name}</b>"
                    f"{f' (Invoice: {inv.name})' if inv else ''}.</p>"
                    f"<p>The payment was NOT automatically reversed. Please review and reconcile the partial dispute.</p>"
                )
                self._mollie_schedule_finance_activity(activity_target, activity_summary, activity_note)
            return True

        # 2. Confirmed PAID — strictly ONLY status == 'paid'
        if status == "paid":
            ok = self._process_mollie_payment_success(
                payment_id,
                amount_value,
                tx=tx,
                mollie_method_code=mollie_method_code,
                paid_at=paid_at,
                metadata=metadata,
            )
            if not ok:
                raise UserError(_(
                    "Failed to post Mollie payment %s for order %s.", payment_id, self.name
                ))

            invoice = self._mollie_find_renewal_invoice(payment_id, tx=tx, allow_paid=True, metadata=metadata)
            all_orders = self | (invoice.invoice_line_ids.mapped("sale_line_ids.order_id") if invoice else self.env["sale.order"])
            for target_order in all_orders:
                is_latest = (not target_order.last_payment_id) or (target_order.last_payment_id == payment_id)
                if is_latest:
                    target_order.sudo().write({
                        "mollie_last_payment_status": "paid",
                        "mollie_last_payment_paid": True,
                        "mollie_last_payment_amount": amount_value,
                        "mollie_last_payment_paid_at": paid_at or target_order.mollie_last_payment_paid_at or now,
                        "mollie_last_payment_checked_at": now,
                        "mollie_last_payment_unpaid_since": False,
                    })

            if ((not self.last_payment_id) or (self.last_payment_id == payment_id)) and old_status in MOLLIE_PENDING_STATUSES:
                inv_name = invoice.name if invoice else "Invoice"
                self.message_post(
                    body=f"✅ Mollie payment {payment_id} has cleared. {inv_name} is now paid."
                )
            return True

        # 3. Terminal failures: failed / canceled / expired
        if status in ("failed", "canceled", "expired"):
            return self._mollie_handle_payment_failure(
                payment_id,
                status,
                tx=tx,
                amount_value=amount_value,
                metadata=metadata,
            )

        # 4. Pending / open / authorized — keep transaction pending and invoice OPEN
        if status in MOLLIE_PENDING_STATUSES:
            self._process_mollie_payment_pending(
                payment_id,
                status,
                amount_value,
                tx=tx,
                mollie_method_code=mollie_method_code,
                metadata=metadata,
            )
            invoice = self._mollie_find_renewal_invoice(payment_id, tx=tx, allow_paid=True, metadata=metadata)
            all_orders = self | (invoice.invoice_line_ids.mapped("sale_line_ids.order_id") if invoice else self.env["sale.order"])
            for target_order in all_orders:
                if (not target_order.last_payment_id) or (target_order.last_payment_id == payment_id):
                    target_order.sudo().write({
                        "mollie_last_payment_status": status,
                        "mollie_last_payment_paid": False,
                        "mollie_last_payment_amount": amount_value,
                        "mollie_last_payment_checked_at": now,
                    })
            return True

        # 5. Any other unknown status — record timestamp only
        invoice = self._mollie_find_renewal_invoice(payment_id, tx=tx, allow_paid=True, metadata=metadata)
        all_orders = self | (invoice.invoice_line_ids.mapped("sale_line_ids.order_id") if invoice else self.env["sale.order"])
        for target_order in all_orders:
            if (not target_order.last_payment_id) or (target_order.last_payment_id == payment_id):
                target_order.sudo().write({
                    "mollie_last_payment_status": status,
                    "mollie_last_payment_checked_at": now,
                })
        if tx:
            tx.sudo().write({"mollie_last_checked_at": now})
        return True

    def _mollie_fetch_and_sync_payment(self, payment_id, tx=None, raise_on_error=False):
        """
        Fetch GET /v2/payments/{payment_id} from Mollie using the order's company-scoped
        provider and apply the response via _mollie_sync_payment_data().
        Runs inside a savepoint so a reversal failure rolls back cleanly without updating
        mollie_last_payment_status, logs the failure in chatter, and allows future retries.
        """
        self.ensure_one()
        if not payment_id:
            return False

        company = (tx.company_id if tx else False) or self.company_id
        mollie_provider = self._get_mollie_provider(company=company)
        api_key, block_reason = self._mollie_get_safe_api_key(mollie_provider, for_charge=False)
        if not api_key:
            _logger.warning(
                "🛑 Skipping Mollie status fetch for order %s / payment %s (Company: %s): %s",
                self.name, payment_id, company.name, block_reason,
            )
            return False

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        resp = self._mollie_api_request(
            method="GET",
            url=f"https://api.mollie.com/v2/payments/{payment_id}",
            headers=headers,
            timeout=15,
            max_retries=3,
        )
        if resp is None or resp.status_code != 200:
            text = resp.text if resp is not None else "No response"
            status_code = resp.status_code if resp is not None else "N/A"
            _logger.warning(
                "⚠️ Mollie status fetch failed for %s (Status %s): %s", payment_id, status_code, text
            )
            return False

        data = resp.json() if resp.content else {}
        try:
            with self.env.cr.savepoint():
                return self._mollie_sync_payment_data(payment_id, data, tx=tx, headers=headers)
        except Exception as err:
            _logger.exception(
                "❌ Failed to sync Mollie payment %s for order %s (status NOT updated so it will retry): %s",
                payment_id, self.name, err,
            )
            if raise_on_error:
                raise
            # Log failure in chatter & schedule a Finance activity outside the rolled-back savepoint
            err_marker = f"Mollie payment {payment_id}"
            recent_msgs = self.message_ids[:3]
            already_logged = any(
                err_marker in str(m.body or "") and "reversal failed" in str(m.body or "").lower()
                for m in recent_msgs
            )
            if not already_logged:
                self.message_post(
                    body=(
                        f"⚠️ Mollie status sync / payment reversal failed for {payment_id}: {err}\n"
                        f"Status was NOT updated so the next cron run will retry automatically."
                    )
                )
            self._mollie_schedule_finance_activity(
                self,
                summary=f"Mollie Sync/Reversal Failed: {payment_id}",
                note=(
                    f"<p>Failed to process/reverse Mollie payment <b>{payment_id}</b> "
                    f"for subscription <b>{self.name}</b>:</p><pre>{err}</pre>"
                    f"<p>Status was NOT updated so cron will retry automatically. Please inspect.</p>"
                ),
            )
            return False

    # -------------------------------------------------------------------------
    # Manual + Cron Refresh Entry Points
    # -------------------------------------------------------------------------
    def action_refresh_last_mollie_payment_status(self):
        """
        Refresh the last Mollie payment status for each order in self.
        When triggered interactively on a single order (e.g. 'Refresh Mollie Status' button),
        surface errors to the user instead of swallowing them silently.
        """
        is_interactive_single = (len(self) == 1 and not self.env.context.get("mollie_cron_run"))
        for order in self:
            if not order.last_payment_id:
                continue
            try:
                order._mollie_fetch_and_sync_payment(
                    order.last_payment_id,
                    raise_on_error=is_interactive_single,
                )
            except Exception as err:
                raise UserError(_(
                    "Mollie sync failed for %s (%s): %s",
                    order.last_payment_id, order.name, err,
                )) from err

    @api.model
    def cron_refresh_mollie_last_payment_status(self):
        """
        Cron 105 ('Mollie: Refresh Last Payment Status'):
        0. When 'New renewal flow' is ON: run _mollie_recover_renewals() FIRST (isolated so an
           error in recovery never stops status refresh).
        1. Fast polling (every run / 5 min): non-terminal payments (open / pending / authorized).
        2. Chargeback polling (at most once per 24h for 60 days after payment):
           - Paid Mollie renewal payment.transaction records (covers historical renewals too),
           - Legacy paid sale.order renewals without a payment.transaction.
        """
        # Bug 2a: Always run recovery FIRST (Passes 1, 2, 4, 5 run even when switch is OFF;
        # Pass 3 only runs when switch is ON). Isolated so an error never stops status refresh.
        try:
            self._mollie_recover_renewals()
        except Exception as rec_err:
            _logger.exception(
                "⚠️ Mollie renewal recovery failed in 5-min status cron — continuing with status refresh: %s",
                rec_err,
            )
            auto_commit = not bool(config['test_enable'] or config['test_file'])
            if auto_commit:
                self.env.cr.rollback()
                self.env.invalidate_all()

        now = fields.Datetime.now()
        processed_payment_ids = set()

        # 1. Fast polling for pending / non-terminal renewals
        pending_orders = self.search(self._mollie_subscription_status_refresh_domain())
        for order in pending_orders:
            pid = order.last_payment_id
            if not pid or pid in processed_payment_ids:
                continue
            processed_payment_ids.add(pid)
            order._mollie_fetch_and_sync_payment(pid)

        # 2a. Daily chargeback check on paid renewal payment.transactions within 60-day window
        paid_txs = self.env["payment.transaction"].sudo().search(
            self._mollie_paid_tx_chargeback_domain(now=now)
        )
        for tx in paid_txs:
            pid = tx.provider_reference
            order = tx.mollie_subscription_order_id
            if not pid or not order or pid in processed_payment_ids:
                continue
            processed_payment_ids.add(pid)
            order._mollie_fetch_and_sync_payment(pid, tx=tx)

        # 2b. Daily chargeback check on legacy paid sale.order renewals (pre-tx upgrade) within 60-day window
        legacy_paid_orders = self.search(self._mollie_legacy_paid_order_chargeback_domain(now=now))
        for order in legacy_paid_orders:
            pid = order.last_payment_id
            if not pid or pid in processed_payment_ids:
                continue
            processed_payment_ids.add(pid)
            order._mollie_fetch_and_sync_payment(pid)

        return True
