# -*- coding: utf-8 -*-
import base64
import csv
import io
import logging
import re
from collections import defaultdict
from markupsafe import escape

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools.float_utils import float_compare

_logger = logging.getLogger(__name__)

MOLLIE_ID_RE = re.compile(r'(?<![A-Za-z0-9_])(tr_[A-Za-z0-9_]+)(?![A-Za-z0-9_])')
MOLLIE_REVERSE_STATUSES = ('failed', 'expired', 'canceled')
CSV_DETAIL_HEADERS = [
    'payment',
    'date',
    'journal',
    'invoice',
    'amount',
    'currency',
    'Mollie ID',
    'Mollie status',
    'refunded amount',
    'charged-back amount',
    'proposed action',
    'reason',
]

ID_SOURCE_LABELS = {
    'payment_field': 'payment.mollie_payment_id',
    'transaction': 'transaction.provider_reference',
    'memo': 'payment.memo',
    'single_invoice': 'single reconciled invoice',
    'none': 'no Mollie ID',
}


class MollieBacklogReport(models.Model):
    _name = 'mollie.backlog.report'
    _description = 'Mollie Open Payments Backlog Report (Dry Run Only)'
    _order = 'create_date desc, id desc'

    name = fields.Char(
        string="Report Name",
        required=True,
        default=lambda self: f"Mollie Backlog Dry-Run {fields.Date.today().isoformat()}",
    )
    company_id = fields.Many2one(
        'res.company',
        string="Company",
        required=True,
        default=lambda self: self._default_company_id(),
    )
    journal_ids = fields.Many2many(
        'account.journal',
        'mollie_backlog_report_journal_rel',
        'report_id',
        'journal_id',
        string="Journals",
        required=True,
        domain="[('company_id', '=', company_id), ('type', '=', 'bank')]",
        help="Select the Mollie journal and/or older Rabobank bank journal(s) to inspect.",
    )
    batch_size = fields.Integer(
        string="Batch Size",
        default=50,
        required=True,
        help="Maximum number of open inbound payments processed per batch.",
    )
    state = fields.Selection(
        [
            ('draft', 'Draft'),
            ('in_progress', 'In Progress'),
            ('done', 'Done'),
        ],
        string="Status",
        default='draft',
        readonly=True,
        copy=False,
        index=True,
    )
    last_processed_payment_id = fields.Integer(
        string="Last Processed Payment ID",
        default=0,
        readonly=True,
        copy=False,
    )
    total_matching_payments = fields.Integer(
        string="Open Inbound Payments Found",
        readonly=True,
        copy=False,
    )
    processed_count = fields.Integer(
        string="Processed Payments",
        compute='_compute_summary',
    )
    remaining_count = fields.Integer(
        string="Estimated Remaining",
        compute='_compute_summary',
    )
    api_error_count = fields.Integer(
        string="API Error Lines",
        compute='_compute_summary',
    )
    id_coverage_checked_at = fields.Datetime(
        string="ID Coverage Checked At",
        readonly=True,
        copy=False,
    )
    id_coverage_summary_html = fields.Html(
        string="ID Coverage Summary",
        readonly=True,
        copy=False,
        sanitize=False,
    )
    last_error_message = fields.Text(
        string="Last Run Message / Blocker",
        readonly=True,
        copy=False,
    )
    summary_html = fields.Html(
        string="Totals Summary",
        compute='_compute_summary',
        sanitize=False,
    )
    line_ids = fields.One2many(
        'mollie.backlog.report.line',
        'report_id',
        string="Report Lines",
        readonly=True,
    )

    @api.model
    def _default_company_id(self):
        param = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.mollie_recurring_company_id'
        )
        if param:
            try:
                company = self.env['res.company'].sudo().browse(int(param))
                if company.exists():
                    return company.id
            except (ValueError, TypeError):
                pass
        return self.env.company.id

    def _check_accounting_manager_access(self):
        if not self.env.is_superuser() and not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(_(
                "Only Accounting Managers may run or export the Mollie Backlog Report."
            ))

    def _get_open_payments_domain(self, after_id=0):
        self.ensure_one()
        domain = [
            ('company_id', '=', self.company_id.id),
            ('journal_id', 'in', self.journal_ids.ids),
            ('payment_type', '=', 'inbound'),
            ('state', '=', 'in_process'),
        ]
        if after_id:
            domain.append(('id', '>', after_id))
        return domain

    # -------------------------------------------------------------------------
    # Strict 4-Source Mollie ID Extraction (No Guessing by Amount/Customer/Date)
    # -------------------------------------------------------------------------
    @api.model
    def _extract_tr_id(self, value):
        if not value:
            return False
        match = MOLLIE_ID_RE.search(str(value))
        return match.group(1) if match else False

    @api.model
    def _get_reconciled_invoices_for_payment(self, payment):
        """Return customer invoices reconciled with `payment` without modifying anything."""
        payment = payment.sudo()
        if 'reconciled_invoice_ids' in payment._fields:
            invs = payment.reconciled_invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')
            if invs:
                return invs
            if payment.reconciled_invoice_ids:
                return payment.reconciled_invoice_ids
        return self.env['account.move']

    @api.model
    def _resolve_mollie_id_for_payment(self, payment):
        """
        Strictly resolve a Mollie payment ID (tr_...) for `payment` using ONLY:
        1. payment.mollie_payment_id
        2. payment.payment_transaction_id.provider_reference (Mollie provider)
        3. payment.memo (or payment_reference)
        4. mollie_payment_id on the SINGLE reconciled invoice (skipped if >1 invoice)

        NEVER guesses by amount, customer, or date.

        Returns:
            tuple(mollie_id_or_False, source_key)
        """
        payment = payment.sudo()

        # 1. payment.mollie_payment_id
        if 'mollie_payment_id' in payment._fields:
            tr_id = self._extract_tr_id(payment.mollie_payment_id)
            if tr_id:
                return tr_id, 'payment_field'

        # 2. payment.payment_transaction_id.provider_reference
        tx = (
            payment.payment_transaction_id
            if 'payment_transaction_id' in payment._fields
            else self.env['payment.transaction']
        )
        if tx and tx.provider_code == 'mollie':
            tr_id = self._extract_tr_id(tx.provider_reference)
            if tr_id:
                return tr_id, 'transaction'

        # 3. payment.memo (and payment_reference if present)
        for fname in ('memo', 'payment_reference'):
            if fname in payment._fields and payment[fname]:
                tr_id = self._extract_tr_id(payment[fname])
                if tr_id:
                    return tr_id, 'memo'

        # 4. mollie_payment_id on the SINGLE reconciled invoice (never if >1 invoice)
        reconciled_invs = self._get_reconciled_invoices_for_payment(payment)
        if len(reconciled_invs) == 1 and 'mollie_payment_id' in reconciled_invs._fields:
            tr_id = self._extract_tr_id(reconciled_invs.mollie_payment_id)
            if tr_id:
                return tr_id, 'single_invoice'

        return False, 'none'

    # -------------------------------------------------------------------------
    # DB-Wide Duplicate Mollie ID Detection (Active Payments, Any Journal)
    # -------------------------------------------------------------------------
    @api.model
    def _find_duplicate_mollie_ids_across_db(self, mollie_ids):
        """
        Check across the ENTIRE database (any journal, any company) whether each Mollie ID
        in `mollie_ids` appears on more than one active payment (state in ('in_process', 'paid')
        and not reversed via mollie_reversal_move_id).

        Checks all 4 ID sources:
        1. account.payment.mollie_payment_id
        2. account.payment.payment_transaction_id.provider_reference
        3. account.payment.memo / payment_reference (exact tr_... token match)
        4. Single reconciled invoice's mollie_payment_id

        Returns:
            set of Mollie IDs that appear on >1 active payment.
        """
        unique_ids = sorted({mid for mid in mollie_ids if mid})
        if not unique_ids:
            return set()

        Payment = self.env['account.payment'].sudo()
        AccountMove = self.env['account.move'].sudo()
        active_base = [
            ('state', 'in', ('in_process', 'paid')),
            ('mollie_reversal_move_id', '=', False),
        ]
        payments_by_mollie_id = defaultdict(set)

        # Source 1: payment.mollie_payment_id
        if 'mollie_payment_id' in Payment._fields:
            for pay in Payment.search(active_base + [('mollie_payment_id', 'in', unique_ids)]):
                tr_id = self._extract_tr_id(pay.mollie_payment_id)
                if tr_id in unique_ids:
                    payments_by_mollie_id[tr_id].add(pay.id)

        # Source 2: payment.payment_transaction_id.provider_reference
        if 'payment_transaction_id' in Payment._fields:
            tx_payments = Payment.search(active_base + [
                ('payment_transaction_id.provider_id.code', '=', 'mollie'),
                ('payment_transaction_id.provider_reference', 'in', unique_ids),
            ])
            for pay in tx_payments:
                tr_id = self._extract_tr_id(pay.payment_transaction_id.provider_reference)
                if tr_id in unique_ids:
                    payments_by_mollie_id[tr_id].add(pay.id)

        # Source 3: stored memo / payment_reference via read-only PostgreSQL word-boundary regex
        stored_text_cols = [
            fname for fname in ('memo', 'payment_reference')
            if fname in Payment._fields and Payment._fields[fname].store
        ]
        if stored_text_cols:
            self.env.flush_all()
            pattern = r'\m(' + '|'.join(re.escape(mid) for mid in unique_ids) + r')\M'
            col_select = ', '.join(stored_text_cols)
            col_where = ' OR '.join(f'{col} ~ %s' for col in stored_text_cols)
            params = [pattern] * len(stored_text_cols)
            self.env.cr.execute(
                f"""
                SELECT id, {col_select}
                FROM account_payment
                WHERE state IN ('in_process', 'paid')
                  AND mollie_reversal_move_id IS NULL
                  AND ({col_where})
                """,
                params,
            )
            unique_set = set(unique_ids)
            for row in self.env.cr.fetchall():
                pay_id = row[0]
                for cell in row[1:]:
                    if not cell:
                        continue
                    for match in MOLLIE_ID_RE.findall(str(cell)):
                        if match in unique_set:
                            payments_by_mollie_id[match].add(pay_id)

        # Source 4: single reconciled invoice carrying mollie_payment_id
        if 'mollie_payment_id' in AccountMove._fields:
            matched_invoices = AccountMove.search([
                ('move_type', '=', 'out_invoice'),
                ('mollie_payment_id', 'in', unique_ids),
            ])
            if matched_invoices:
                candidate_pay_ids = set()
                for inv in matched_invoices:
                    recv_lines = inv.line_ids.filtered(
                        lambda l: l.account_id.account_type == 'asset_receivable'
                    )
                    counterpart_lines = (
                        recv_lines.mapped('matched_credit_ids.credit_move_id')
                        | recv_lines.mapped('matched_debit_ids.debit_move_id')
                    )
                    if 'payment_id' in counterpart_lines._fields:
                        candidate_pay_ids.update(counterpart_lines.mapped('payment_id').ids)
                    counterpart_moves = counterpart_lines.mapped('move_id')
                    if 'origin_payment_id' in counterpart_moves._fields:
                        candidate_pay_ids.update(counterpart_moves.mapped('origin_payment_id').ids)
                    if 'payment_id' in counterpart_moves._fields:
                        candidate_pay_ids.update(counterpart_moves.mapped('payment_id').ids)

                if candidate_pay_ids:
                    active_cand = Payment.search(active_base + [('id', 'in', list(candidate_pay_ids))])
                    for pay in active_cand:
                        rec_invs = self._get_reconciled_invoices_for_payment(pay)
                        if len(rec_invs) == 1:
                            tr_id = self._extract_tr_id(rec_invs.mollie_payment_id)
                            if tr_id in unique_ids:
                                payments_by_mollie_id[tr_id].add(pay.id)

        return {mid for mid, pay_ids in payments_by_mollie_id.items() if len(pay_ids) > 1}

    # -------------------------------------------------------------------------
    # Step 1 (Zero API): Check ID Coverage
    # -------------------------------------------------------------------------
    def action_check_id_coverage(self):
        """
        Inspect all matching open inbound (state='in_process') payments per journal
        WITHOUT making any Mollie API requests. Shows ID coverage by source.
        """
        self._check_accounting_manager_access()
        self.ensure_one()
        if not self.journal_ids:
            raise UserError(_("Please select at least one journal before checking ID coverage."))

        Payment = self.env['account.payment'].sudo()
        all_ids = Payment.search(self._get_open_payments_domain(), order='id asc').ids
        total = len(all_ids)

        per_journal = {
            j.id: {
                'name': j.display_name,
                'total': 0,
                'with_id': 0,
                'sources': defaultdict(int),
            }
            for j in self.journal_ids
        }

        chunk_size = 500
        for start in range(0, total, chunk_size):
            payments = Payment.browse(all_ids[start:start + chunk_size])
            for pay in payments:
                stats = per_journal.setdefault(pay.journal_id.id, {
                    'name': pay.journal_id.display_name,
                    'total': 0,
                    'with_id': 0,
                    'sources': defaultdict(int),
                })
                tr_id, source = self._resolve_mollie_id_for_payment(pay)
                stats['total'] += 1
                stats['sources'][source] += 1
                if tr_id:
                    stats['with_id'] += 1

        rows = []
        grand_total = 0
        grand_with_id = 0
        grand_sources = defaultdict(int)

        for j in self.journal_ids:
            s = per_journal[j.id]
            grand_total += s['total']
            grand_with_id += s['with_id']
            for k, v in s['sources'].items():
                grand_sources[k] += v
            pct = (100.0 * s['with_id'] / s['total']) if s['total'] else 0.0
            rows.append(
                f"<tr>"
                f"<td>{escape(s['name'])}</td>"
                f"<td style='text-align:right;'>{s['total']}</td>"
                f"<td style='text-align:right;'>{s['with_id']} ({pct:.1f}%)</td>"
                f"<td style='text-align:right;'>{s['sources']['payment_field']}</td>"
                f"<td style='text-align:right;'>{s['sources']['transaction']}</td>"
                f"<td style='text-align:right;'>{s['sources']['memo']}</td>"
                f"<td style='text-align:right;'>{s['sources']['single_invoice']}</td>"
                f"<td style='text-align:right;'><strong>{s['sources']['none']}</strong></td>"
                f"</tr>"
            )

        grand_pct = (100.0 * grand_with_id / grand_total) if grand_total else 0.0
        rows.append(
            f"<tr style='font-weight:bold; background-color:#f8f9fa;'>"
            f"<td>Total</td>"
            f"<td style='text-align:right;'>{grand_total}</td>"
            f"<td style='text-align:right;'>{grand_with_id} ({grand_pct:.1f}%)</td>"
            f"<td style='text-align:right;'>{grand_sources['payment_field']}</td>"
            f"<td style='text-align:right;'>{grand_sources['transaction']}</td>"
            f"<td style='text-align:right;'>{grand_sources['memo']}</td>"
            f"<td style='text-align:right;'>{grand_sources['single_invoice']}</td>"
            f"<td style='text-align:right;'>{grand_sources['none']}</td>"
            f"</tr>"
        )

        html = (
            "<table class='table table-sm table-bordered'>"
            "<thead><tr>"
            "<th>Journal</th>"
            "<th style='text-align:right;'>Open Payments</th>"
            "<th style='text-align:right;'>With Mollie ID</th>"
            "<th style='text-align:right;'>From payment.mollie_payment_id</th>"
            "<th style='text-align:right;'>From transaction</th>"
            "<th style='text-align:right;'>From memo</th>"
            "<th style='text-align:right;'>From single invoice</th>"
            "<th style='text-align:right;'>No Mollie ID</th>"
            "</tr></thead>"
            f"<tbody>{''.join(rows)}</tbody>"
            "</table>"
        )

        self.write({
            'total_matching_payments': total,
            'id_coverage_checked_at': fields.Datetime.now(),
            'id_coverage_summary_html': html,
        })
        return True

    # -------------------------------------------------------------------------
    # Mollie API Classification (GET-Only, Dry Run Only)
    # -------------------------------------------------------------------------
    def _get_safe_api_key_or_stop(self, raise_user_error=True):
        """
        Validate the Mollie API key via _mollie_get_safe_api_key(..., for_charge=False).
        If blocked, NEVER bypass and NEVER mark payments as MANUAL_REVIEW — stop the run
        with a clear message.
        """
        self.ensure_one()
        sale_helper = self.env['sale.order'].sudo()
        provider = sale_helper._get_mollie_provider(company=self.company_id)
        api_key, block_reason = sale_helper._mollie_get_safe_api_key(provider, for_charge=False)
        if not api_key:
            msg = _(
                "Backlog report stopped because the Mollie API key is blocked or unavailable "
                "for company '%(company)s': %(reason)s",
                company=self.company_id.display_name,
                reason=block_reason,
            )
            _logger.error("🛑 [Mollie Backlog Report %s] %s", self.name, msg)
            if raise_user_error:
                raise UserError(msg)
            self.write({'last_error_message': msg})
            return None
        return api_key

    @api.model
    def _classify_payment_against_mollie(self, payment, mollie_id, api_result, is_duplicate_id=False):
        """
        Evaluate a single open inbound payment against a verified Mollie GET payload.
        Returns dict of line values (never touches any accounting record).
        """
        payment = payment.sudo()
        currency = payment.currency_id or payment.company_id.currency_id
        currency_name = currency.name or 'EUR'
        precision = currency.rounding or 0.01

        reconciled_invs = self._get_reconciled_invoices_for_payment(payment)
        if not reconciled_invs and 'payment_transaction_id' in payment._fields and payment.payment_transaction_id:
            reconciled_invs = payment.payment_transaction_id.invoice_ids
        invoice_names = (
            ", ".join(
                (m.name if (m.name and m.name != "/") else f"Draft #{m.id}") for m in reconciled_invs.sorted('id')
            )
            if reconciled_invs
            else ""
        )

        base_vals = {
            'payment_id': payment.id,
            'payment_name': payment.name or f"Payment #{payment.id}",
            'payment_date': payment.date,
            'journal_id': payment.journal_id.id,
            'invoice_names': invoice_names,
            'amount': payment.amount,
            'currency_id': currency.id,
            'mollie_payment_id': mollie_id or False,
            'mollie_status': False,
            'refunded_amount': 0.0,
            'charged_back_amount': 0.0,
            'is_api_error': False,
        }

        if not mollie_id:
            base_vals.update({
                'proposed_action': 'MANUAL_REVIEW',
                'reason': 'Missing Mollie payment ID',
            })
            return base_vals

        if not api_result.get('ok'):
            base_vals.update({
                'proposed_action': 'MANUAL_REVIEW',
                'reason': api_result.get('error') or 'Mollie API error',
                'is_api_error': True,
            })
            return base_vals

        data = api_result.get('data') or {}
        mollie_status = (data.get('status') or '').strip()

        def _parse_val(obj):
            try:
                return float((obj or {}).get('value') or 0.0)
            except (ValueError, TypeError):
                return 0.0

        mollie_amount = _parse_val(data.get('amount'))
        mollie_currency = ((data.get('amount') or {}).get('currency') or '').strip()
        refunded_amount = round(_parse_val(data.get('amountRefunded')), 2)
        charged_back_amount = round(_parse_val(data.get('amountChargedBack')), 2)

        # Fallback to links if summary fields missing — if a link exists and cannot be verified,
        # never ignore it or allow MARK_PAID/REVERSE; mark MANUAL_REVIEW with is_api_error=True.
        links = data.get('_links') or {}
        headers = api_result.get('headers')
        sale_helper = self.env['sale.order'].sudo()
        cb_href = (links.get('chargebacks') or {}).get('href')
        if charged_back_amount <= 0.0 and cb_href:
            if not headers:
                base_vals.update({
                    'mollie_status': mollie_status,
                    'refunded_amount': refunded_amount,
                    'charged_back_amount': charged_back_amount,
                    'proposed_action': 'MANUAL_REVIEW',
                    'reason': 'Could not verify chargebacks/refunds',
                    'is_api_error': True,
                })
                return base_vals
            try:
                cb_resp = sale_helper._mollie_api_request(
                    method='GET', url=cb_href, headers=headers, timeout=15, max_retries=2,
                )
                if cb_resp is None or cb_resp.status_code != 200:
                    raise ValueError(f"HTTP {cb_resp.status_code if cb_resp is not None else 'None'}")
                if cb_resp.content:
                    for cb in (cb_resp.json().get('_embedded') or {}).get('chargebacks') or []:
                        if not cb.get('reversedAt'):
                            charged_back_amount += _parse_val(cb.get('amount'))
                    charged_back_amount = round(charged_back_amount, 2)
            except Exception as err:
                _logger.warning("⚠️ Could not verify Mollie chargebacks link %s: %s", cb_href, err)
                base_vals.update({
                    'mollie_status': mollie_status,
                    'refunded_amount': refunded_amount,
                    'charged_back_amount': charged_back_amount,
                    'proposed_action': 'MANUAL_REVIEW',
                    'reason': 'Could not verify chargebacks/refunds',
                    'is_api_error': True,
                })
                return base_vals

        ref_href = (links.get('refunds') or {}).get('href')
        if refunded_amount <= 0.0 and ref_href:
            if not headers:
                base_vals.update({
                    'mollie_status': mollie_status,
                    'refunded_amount': refunded_amount,
                    'charged_back_amount': charged_back_amount,
                    'proposed_action': 'MANUAL_REVIEW',
                    'reason': 'Could not verify chargebacks/refunds',
                    'is_api_error': True,
                })
                return base_vals
            try:
                ref_resp = sale_helper._mollie_api_request(
                    method='GET', url=ref_href, headers=headers, timeout=15, max_retries=2,
                )
                if ref_resp is None or ref_resp.status_code != 200:
                    raise ValueError(f"HTTP {ref_resp.status_code if ref_resp is not None else 'None'}")
                if ref_resp.content:
                    for ref in (ref_resp.json().get('_embedded') or {}).get('refunds') or []:
                        if (ref.get('status') or '').lower() != 'failed':
                            refunded_amount += _parse_val(ref.get('amount'))
                    refunded_amount = round(refunded_amount, 2)
            except Exception as err:
                _logger.warning("⚠️ Could not verify Mollie refunds link %s: %s", ref_href, err)
                base_vals.update({
                    'mollie_status': mollie_status,
                    'refunded_amount': refunded_amount,
                    'charged_back_amount': charged_back_amount,
                    'proposed_action': 'MANUAL_REVIEW',
                    'reason': 'Could not verify chargebacks/refunds',
                    'is_api_error': True,
                })
                return base_vals

        base_vals.update({
            'mollie_status': mollie_status,
            'refunded_amount': refunded_amount,
            'charged_back_amount': charged_back_amount,
        })

        # Duplicate Mollie ID across active payments in any journal -> always MANUAL_REVIEW
        if is_duplicate_id:
            base_vals.update({
                'proposed_action': 'MANUAL_REVIEW',
                'reason': 'duplicate Mollie ID',
            })
            return base_vals

        # Chargebacks -> MANUAL_REVIEW
        if mollie_status == 'charged_back' or float_compare(charged_back_amount, 0.0, precision_rounding=precision) > 0:
            base_vals.update({
                'proposed_action': 'MANUAL_REVIEW',
                'reason': f"Chargeback reported ({charged_back_amount:.2f} {mollie_currency or currency_name})",
            })
            return base_vals

        # Refunds -> MANUAL_REVIEW
        if float_compare(refunded_amount, 0.0, precision_rounding=precision) > 0:
            base_vals.update({
                'proposed_action': 'MANUAL_REVIEW',
                'reason': f"Refund reported ({refunded_amount:.2f} {mollie_currency or currency_name})",
            })
            return base_vals

        # Currency or amount mismatch -> MANUAL_REVIEW
        if mollie_currency and mollie_currency.upper() != currency_name.upper():
            base_vals.update({
                'proposed_action': 'MANUAL_REVIEW',
                'reason': f"Currency mismatch (Odoo {currency_name} vs Mollie {mollie_currency})",
            })
            return base_vals

        if float_compare(payment.amount, mollie_amount, precision_rounding=precision) != 0:
            base_vals.update({
                'proposed_action': 'MANUAL_REVIEW',
                'reason': f"Amount mismatch (Odoo {payment.amount:.2f} vs Mollie {mollie_amount:.2f})",
            })
            return base_vals

        # REVERSE strictly only for failed, expired, or canceled
        if mollie_status in MOLLIE_REVERSE_STATUSES:
            base_vals.update({
                'proposed_action': 'REVERSE',
                'reason': f"Mollie status is '{mollie_status}'",
            })
            return base_vals

        # MARK_PAID strictly only when Mollie confirms paid (no refund/chargeback, exact amount)
        if mollie_status == 'paid':
            base_vals.update({
                'proposed_action': 'MARK_PAID',
                'reason': 'Mollie confirms payment is paid',
            })
            return base_vals

        # Any other non-terminal or unknown status (open, pending, authorized, etc.)
        base_vals.update({
            'proposed_action': 'MANUAL_REVIEW',
            'reason': f"Mollie status is '{mollie_status or 'unknown'}'",
        })
        return base_vals

    def _fetch_mollie_payments_for_ids(self, mollie_ids, api_key):
        """Perform GET-only requests to Mollie for unique IDs with HTTP 429 retry handling."""
        headers = {
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
        }
        sale_helper = self.env['sale.order'].sudo()
        results = {}
        for mid in sorted({m for m in mollie_ids if m}):
            try:
                resp = sale_helper._mollie_api_request(
                    method='GET',
                    url=f'https://api.mollie.com/v2/payments/{mid}',
                    headers=headers,
                    timeout=15,
                    max_retries=3,
                )
                if resp is not None and resp.status_code == 200:
                    results[mid] = {
                        'ok': True,
                        'data': resp.json() if resp.content else {},
                        'headers': headers,
                    }
                else:
                    code = resp.status_code if resp is not None else 'N/A'
                    results[mid] = {
                        'ok': False,
                        'error': f"Mollie API error (HTTP {code})",
                    }
            except Exception as err:
                results[mid] = {
                    'ok': False,
                    'error': f"Mollie API exception: {err}",
                }
        return results

    # -------------------------------------------------------------------------
    # Resumable Batch Execution & API Error Retry
    # -------------------------------------------------------------------------
    def action_start_or_run_batch(self):
        """Interactive button for Accounting Managers to start or resume the next batch."""
        self._check_accounting_manager_access()
        for report in self:
            if not report.journal_ids:
                raise UserError(_("Please select at least one journal before running the report."))
            if report.batch_size <= 0:
                raise UserError(_("Batch Size must be a positive integer."))
            if report.state == 'done':
                continue
            report._run_next_batch(raise_on_blocked_key=True)
        return True

    def _run_next_batch(self, raise_on_blocked_key=True):
        """
        Process up to `batch_size` open inbound payments (`id > last_processed_payment_id`).
        Strictly read-only on payments/invoices/moves.
        Stops cleanly without creating MANUAL_REVIEW lines if _mollie_get_safe_api_key blocks the key.
        """
        self.ensure_one()
        Payment = self.env['account.payment'].sudo()
        Line = self.env['mollie.backlog.report.line'].sudo()

        if self.state == 'draft':
            total = Payment.search_count(self._get_open_payments_domain())
            self.write({
                'state': 'in_progress',
                'total_matching_payments': total,
                'last_error_message': False,
            })

        batch = Payment.search(
            self._get_open_payments_domain(after_id=self.last_processed_payment_id),
            order='id asc',
            limit=self.batch_size,
        )
        if not batch:
            self.write({'state': 'done', 'last_error_message': False})
            return True

        # Resolve Mollie IDs for this batch first
        resolved = {}
        mollie_ids_needed = set()
        for pay in batch:
            mid, source = self._resolve_mollie_id_for_payment(pay)
            resolved[pay.id] = (mid, source)
            if mid:
                mollie_ids_needed.add(mid)

        # Always validate safe API key BEFORE any Mollie call; stop cleanly if blocked
        api_key = self._get_safe_api_key_or_stop(raise_user_error=raise_on_blocked_key)
        if not api_key:
            return False

        # DB-wide duplicate Mollie ID check across ALL active payments in ANY journal
        duplicate_ids = self._find_duplicate_mollie_ids_across_db(mollie_ids_needed)

        # Fetch Mollie status via GET only for unique IDs in this batch
        api_results = self._fetch_mollie_payments_for_ids(mollie_ids_needed, api_key)

        existing_pay_ids = set(
            Line.search([
                ('report_id', '=', self.id),
                ('payment_id', 'in', batch.ids),
            ]).mapped('payment_id').ids
        )

        vals_to_create = []
        last_id = self.last_processed_payment_id
        for pay in batch:
            last_id = max(last_id, pay.id)
            if pay.id in existing_pay_ids:
                continue
            mid, source = resolved[pay.id]
            api_res = api_results.get(mid, {'ok': False, 'error': 'Missing Mollie payment ID'}) if mid else {}
            line_vals = self._classify_payment_against_mollie(
                pay,
                mid,
                api_res,
                is_duplicate_id=(mid in duplicate_ids if mid else False),
            )
            line_vals['report_id'] = self.id
            line_vals['id_source'] = source
            vals_to_create.append(line_vals)

        if vals_to_create:
            Line.create(vals_to_create)

        more_remaining = Payment.search_count(self._get_open_payments_domain(after_id=last_id)) > 0
        self.write({
            'last_processed_payment_id': last_id,
            'state': 'in_progress' if more_remaining else 'done',
            'last_error_message': False,
        })
        return True

    def _select_error_lines_for_retry(self):
        """
        Select up to `batch_size` API error lines rotated by `last_retry_at`:
        never-retried lines first, then oldest-retried lines so permanent errors
        (such as HTTP 404) cannot block later error lines.
        """
        self.ensure_one()
        Line = self.env['mollie.backlog.report.line'].sudo()
        base_domain = [
            ('report_id', '=', self.id),
            ('is_api_error', '=', True),
            ('mollie_payment_id', '!=', False),
        ]
        never_retried = Line.search(
            base_domain + [('last_retry_at', '=', False)],
            order='id asc',
            limit=self.batch_size,
        )
        remaining = self.batch_size - len(never_retried)
        if remaining <= 0:
            return never_retried
        previously_retried = Line.search(
            base_domain + [('last_retry_at', '!=', False)],
            order='last_retry_at asc, id asc',
            limit=remaining,
        )
        return never_retried | previously_retried

    def action_retry_api_errors(self):
        """
        Re-fetch Mollie status ONLY for lines that previously failed with an API error,
        rotating by last_retry_at so permanent errors (e.g. HTTP 404) do not block later lines.
        """
        self._check_accounting_manager_access()
        self.ensure_one()

        error_lines = self._select_error_lines_for_retry()
        if not error_lines:
            return True

        api_key = self._get_safe_api_key_or_stop(raise_user_error=True)
        if not api_key:
            return False

        retry_now = fields.Datetime.now()
        mollie_ids = set(error_lines.mapped('mollie_payment_id'))
        duplicate_ids = self._find_duplicate_mollie_ids_across_db(mollie_ids)
        api_results = self._fetch_mollie_payments_for_ids(mollie_ids, api_key)

        for line in error_lines:
            pay = line.payment_id
            if not pay or not pay.exists():
                line.sudo().write({'last_retry_at': retry_now})
                continue
            mid = line.mollie_payment_id
            api_res = api_results.get(mid, {'ok': False, 'error': 'Mollie API error'})
            new_vals = self._classify_payment_against_mollie(
                pay,
                mid,
                api_res,
                is_duplicate_id=(mid in duplicate_ids),
            )
            line.sudo().write({
                'mollie_status': new_vals['mollie_status'],
                'refunded_amount': new_vals['refunded_amount'],
                'charged_back_amount': new_vals['charged_back_amount'],
                'proposed_action': new_vals['proposed_action'],
                'reason': new_vals['reason'],
                'is_api_error': new_vals['is_api_error'],
                'last_retry_at': retry_now,
            })

        self.write({'last_error_message': False})
        return True

    @api.model
    def cron_resume_mollie_backlog_reports(self):
        """
        Optional resume cron (shipped with active=False).
        Processes ONLY reports explicitly started by an Accounting Manager (state='in_progress').
        Does nothing for 'draft' or 'done' reports.
        """
        reports = self.sudo().search([('state', '=', 'in_progress')], order='id asc')
        if not reports:
            return True
        for report in reports:
            try:
                report._run_next_batch(raise_on_blocked_key=False)
            except Exception as err:
                _logger.exception("❌ Backlog report cron error for report %s: %s", report.name, err)
                report.write({'last_error_message': str(err)})
        return True

    # -------------------------------------------------------------------------
    # Totals Computation & CSV Exports (12-Column Detail + Separate Summary CSV)
    # -------------------------------------------------------------------------
    def _compute_totals_breakdown(self):
        """
        Compute count and amount totals split by currency:
        - per proposed_action
        - per journal
        """
        self.ensure_one()
        by_action = defaultdict(lambda: {'count': 0, 'amount': 0.0})
        by_journal = defaultdict(lambda: {'count': 0, 'amount': 0.0})

        for line in self.line_ids:
            curr_name = (line.currency_id.name if line.currency_id else '') or 'EUR'
            action_key = (line.proposed_action or 'MANUAL_REVIEW', curr_name)
            by_action[action_key]['count'] += 1
            by_action[action_key]['amount'] += line.amount

            journal_name = line.journal_id.display_name if line.journal_id else 'N/A'
            journal_key = (journal_name, curr_name)
            by_journal[journal_key]['count'] += 1
            by_journal[journal_key]['amount'] += line.amount

        return by_action, by_journal

    @api.depends(
        'line_ids',
        'line_ids.proposed_action',
        'line_ids.amount',
        'line_ids.currency_id',
        'line_ids.journal_id',
        'line_ids.is_api_error',
        'total_matching_payments',
        'state',
    )
    def _compute_summary(self):
        for rec in self:
            lines = rec.line_ids
            rec.processed_count = len(lines)
            rec.api_error_count = len(lines.filtered('is_api_error'))
            if rec.state == 'done':
                rec.remaining_count = 0
            else:
                rec.remaining_count = max(0, rec.total_matching_payments - rec.processed_count)

            if not lines:
                rec.summary_html = "<p class='text-muted'>No payments processed yet.</p>"
                continue

            by_action, by_journal = rec._compute_totals_breakdown()

            action_rows = []
            for (action, curr), vals in sorted(by_action.items()):
                action_rows.append(
                    f"<tr>"
                    f"<td><strong>{escape(action)}</strong></td>"
                    f"<td>{escape(curr)}</td>"
                    f"<td style='text-align:right;'>{vals['count']}</td>"
                    f"<td style='text-align:right;'>{vals['amount']:,.2f} {escape(curr)}</td>"
                    f"</tr>"
                )

            journal_rows = []
            for (jname, curr), vals in sorted(by_journal.items()):
                journal_rows.append(
                    f"<tr>"
                    f"<td>{escape(jname)}</td>"
                    f"<td>{escape(curr)}</td>"
                    f"<td style='text-align:right;'>{vals['count']}</td>"
                    f"<td style='text-align:right;'>{vals['amount']:,.2f} {escape(curr)}</td>"
                    f"</tr>"
                )

            rec.summary_html = (
                "<h4>Totals by Proposed Action (Split by Currency)</h4>"
                "<table class='table table-sm table-bordered'>"
                "<thead><tr><th>Proposed Action</th><th>Currency</th>"
                "<th style='text-align:right;'>Count</th><th style='text-align:right;'>Total Amount</th></tr></thead>"
                f"<tbody>{''.join(action_rows)}</tbody></table>"
                "<h4 class='mt16'>Totals by Journal (Split by Currency)</h4>"
                "<table class='table table-sm table-bordered'>"
                "<thead><tr><th>Journal</th><th>Currency</th>"
                "<th style='text-align:right;'>Count</th><th style='text-align:right;'>Total Amount</th></tr></thead>"
                f"<tbody>{''.join(journal_rows)}</tbody></table>"
            )

    def _build_detail_csv_content(self):
        """Build the strict 12-column detail CSV (no extra totals rows)."""
        self.ensure_one()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(CSV_DETAIL_HEADERS)
        for line in self.line_ids.sorted('id'):
            writer.writerow([
                line.payment_name or '',
                line.payment_date.isoformat() if line.payment_date else '',
                line.journal_id.display_name if line.journal_id else '',
                line.invoice_names or '',
                f"{line.amount:.2f}",
                line.currency_id.name if line.currency_id else '',
                line.mollie_payment_id or '',
                line.mollie_status or '',
                f"{line.refunded_amount:.2f}",
                f"{line.charged_back_amount:.2f}",
                line.proposed_action or '',
                line.reason or '',
            ])
        return buf.getvalue()

    def _build_summary_csv_content(self):
        """Build the separate summary CSV with count and amount totals split by currency."""
        self.ensure_one()
        by_action, by_journal = self._compute_totals_breakdown()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(['group_type', 'group_name', 'currency', 'count', 'total_amount'])
        for (action, curr), vals in sorted(by_action.items()):
            writer.writerow(['proposed_action', action, curr, vals['count'], f"{vals['amount']:.2f}"])
        for (jname, curr), vals in sorted(by_journal.items()):
            writer.writerow(['journal', jname, curr, vals['count'], f"{vals['amount']:.2f}"])
        return buf.getvalue()

    def _make_csv_download_action(self, filename, csv_text):
        self.ensure_one()
        attachment = self.env['ir.attachment'].create({
            'name': filename,
            'type': 'binary',
            'datas': base64.b64encode(csv_text.encode('utf-8')),
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'text/csv',
        })
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'self',
        }

    def action_export_csv(self):
        """Export the strict 12-column backlog detail CSV."""
        self._check_accounting_manager_access()
        self.ensure_one()
        if not self.line_ids:
            raise UserError(_("No report lines to export yet. Run at least one batch first."))
        safe_name = re.sub(r'[^A-Za-z0-9_.-]+', '_', self.name or 'mollie_backlog_report')
        return self._make_csv_download_action(f"{safe_name}.csv", self._build_detail_csv_content())

    def action_export_summary_csv(self):
        """Export the separate summary totals CSV (by proposed action and by journal, split by currency)."""
        self._check_accounting_manager_access()
        self.ensure_one()
        if not self.line_ids:
            raise UserError(_("No report lines to summarize yet. Run at least one batch first."))
        safe_name = re.sub(r'[^A-Za-z0-9_.-]+', '_', self.name or 'mollie_backlog_report')
        return self._make_csv_download_action(f"{safe_name}_summary.csv", self._build_summary_csv_content())


class MollieBacklogReportLine(models.Model):
    _name = 'mollie.backlog.report.line'
    _description = 'Mollie Backlog Report Line (Dry Run Only)'
    _order = 'id asc'

    report_id = fields.Many2one(
        'mollie.backlog.report',
        string="Report",
        required=True,
        ondelete='cascade',
        index=True,
    )
    payment_id = fields.Many2one(
        'account.payment',
        string="Payment",
        readonly=True,
        index=True,
    )
    payment_name = fields.Char(string="Payment Ref", readonly=True)
    payment_date = fields.Date(string="Date", readonly=True)
    journal_id = fields.Many2one('account.journal', string="Journal", readonly=True)
    invoice_names = fields.Char(string="Invoice", readonly=True)
    amount = fields.Monetary(string="Amount", currency_field='currency_id', readonly=True)
    currency_id = fields.Many2one('res.currency', string="Currency", readonly=True)
    mollie_payment_id = fields.Char(string="Mollie ID", readonly=True, index=True)
    id_source = fields.Selection(
        [
            ('payment_field', 'payment.mollie_payment_id'),
            ('transaction', 'transaction.provider_reference'),
            ('memo', 'payment.memo'),
            ('single_invoice', 'single reconciled invoice'),
            ('none', 'None'),
        ],
        string="ID Source",
        readonly=True,
    )
    mollie_status = fields.Char(string="Mollie Status", readonly=True)
    refunded_amount = fields.Monetary(string="Refunded Amount", currency_field='currency_id', readonly=True)
    charged_back_amount = fields.Monetary(string="Charged-Back Amount", currency_field='currency_id', readonly=True)
    proposed_action = fields.Selection(
        [
            ('MARK_PAID', 'MARK_PAID'),
            ('REVERSE', 'REVERSE'),
            ('MANUAL_REVIEW', 'MANUAL_REVIEW'),
        ],
        string="Proposed Action",
        readonly=True,
        index=True,
    )
    reason = fields.Char(string="Reason", readonly=True)
    is_api_error = fields.Boolean(string="API Error", default=False, readonly=True, index=True)
    last_retry_at = fields.Datetime(string="Last Retry At", readonly=True, copy=False, index=True)
