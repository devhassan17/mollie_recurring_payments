import datetime
import logging
import requests
from dateutil import parser as date_parser

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.float_utils import float_compare

_logger = logging.getLogger(__name__)

MOLLIE_WEBSHOP_WINDOW_DAYS = 60
MOLLIE_WEBSHOP_RECHECK_HOURS = 24
MOLLIE_WEBSHOP_DEFAULT_BATCH_LIMIT = 100


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    mollie_subscription_order_id = fields.Many2one(
        'sale.order',
        string="Mollie Subscription Order",
        index=True,
        copy=False,
        readonly=True,
        help="Subscription sale order for which this Mollie recurring renewal transaction was created.",
    )
    mollie_chargeback_status = fields.Selection(
        [
            ('none', 'None'),
            ('partial', 'Partial Chargeback'),
            ('full', 'Full Chargeback'),
        ],
        string="Mollie Chargeback Status",
        default='none',
        readonly=True,
        copy=False,
        index=True,
    )
    mollie_charged_back_amount = fields.Monetary(
        string="Charged Back Amount",
        currency_field='currency_id',
        readonly=True,
        copy=False,
    )
    mollie_paid_at = fields.Datetime(
        string="Mollie Paid At",
        readonly=True,
        copy=False,
        index=True,
    )
    mollie_last_checked_at = fields.Datetime(
        string="Mollie Last Checked At",
        readonly=True,
        copy=False,
        index=True,
    )
    mollie_last_check_attempt_at = fields.Datetime(
        string="Mollie Last Check Attempt At",
        readonly=True,
        copy=False,
        index=True,
        help="Timestamp of the last Mollie status check attempt (including failed API calls) used to rotate the retry queue.",
    )
    mollie_webshop_alert_signature = fields.Char(
        string="Mollie Webshop Alert Signature",
        readonly=True,
        copy=False,
        help=(
            "Stored signature of (status, refunded amount, charged-back amount) from the last "
            "Finance alert created for this non-subscription webshop payment."
        ),
    )

    def _mollie_build_payment_memo(self):
        """Build a clear payment memo containing the invoice number(s) and Mollie tr_ ID."""
        self.ensure_one()
        inv_names = ", ".join(self.invoice_ids.filtered(lambda m: m.name and m.name != '/').mapped('name'))
        parts = [p for p in (inv_names, self.provider_reference) if p]
        return " - ".join(parts) if parts else (self.reference or self.provider_reference or "")

    def _mollie_get_provider_journal_and_method_line(self):
        """
        Resolve the Mollie journal and the exact inbound payment method line whose
        payment_provider_id matches this transaction's Mollie provider.
        Never falls back to Manual Payment or arbitrary bank journals.
        """
        self.ensure_one()
        provider = self.provider_id
        journal = provider.journal_id
        if not journal:
            raise UserError(_(
                "Mollie payment provider '%s' (company '%s') has no Payment Journal configured.",
                provider.name, provider.company_id.name,
            ))

        method_lines = journal.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == provider
        )
        if not method_lines:
            raise UserError(_(
                "Journal '%s' has no inbound payment method line linked to payment provider '%s'.",
                journal.display_name, provider.name,
            ))
        # Prefer the line whose method code is 'mollie' if multiple somehow exist
        mollie_line = method_lines.filtered(lambda l: l.code == 'mollie')[:1] or method_lines[:1]
        return journal, mollie_line

    def _create_payment(self, **extra_create_values):
        """
        For Mollie subscription renewal transactions, guarantee that the created account.payment:
        - Uses the Mollie provider's configured journal (never another bank journal),
        - Uses the inbound payment method line linked to the Mollie provider (never Manual Payment),
        - Carries both the invoice number and Mollie tr_... ID in memo / payment_reference,
        - Stores mollie_payment_id = provider_reference for idempotent lookups.
        """
        self.ensure_one()
        is_mollie_renewal = bool(self.provider_code == 'mollie' and self.mollie_subscription_order_id)
        if is_mollie_renewal:
            journal, method_line = self._mollie_get_provider_journal_and_method_line()
            memo_text = self._mollie_build_payment_memo()
            payment_fields = self.env['account.payment']._fields

            extra_create_values['journal_id'] = journal.id
            extra_create_values['payment_method_line_id'] = method_line.id
            if self.provider_reference and 'mollie_payment_id' in payment_fields:
                extra_create_values['mollie_payment_id'] = self.provider_reference
            if memo_text:
                if 'memo' in payment_fields:
                    extra_create_values['memo'] = memo_text
                if 'payment_reference' in payment_fields:
                    extra_create_values['payment_reference'] = memo_text

        payment = super()._create_payment(**extra_create_values)

        if payment and is_mollie_renewal and self.provider_reference:
            if 'mollie_payment_id' in payment._fields and payment.mollie_payment_id != self.provider_reference:
                payment.sudo().write({'mollie_payment_id': self.provider_reference})
        return payment

    def _mollie_prepare_payment_request_payload(self):
        """ Override to prepare Mollie payment request payload with subscription and voucher support. """
        payload = super()._mollie_prepare_payment_request_payload()
        
        # Odoo 17/18: self.sale_order_ids is the standard way to get linked orders
        order = self.sale_order_ids[:1]
        if not order:
            return payload

        partner = self.partner_id
        mollie_provider = self.provider_id
        if not mollie_provider or not mollie_provider.mollie_api_key:
            return payload

        headers = {
            "Authorization": f"Bearer {mollie_provider.mollie_api_key}",
            "Content-Type": "application/json"
        }

        # 1. Handle Subscription metadata if applicable
        # Check both product.product and product.template for recurring_invoice (Odoo 18 compat)
        is_subscription_order = any(
            line.product_id.recurring_invoice or
            (line.product_id.product_tmpl_id and line.product_id.product_tmpl_id.recurring_invoice)
            for line in order.order_line
            if not line.display_type
        )
        if is_subscription_order:
            customer_id = partner.mollie_customer_id
            if not customer_id:
                try:
                    customer_payload = {
                        "name": partner.name,
                        "email": partner.email,
                        "metadata": {"odoo_partner_id": partner.id},
                    }
                    resp = requests.post("https://api.mollie.com/v2/customers", json=customer_payload, headers=headers, timeout=10)
                    if resp.status_code == 201:
                        customer_id = resp.json().get("id")
                        partner.sudo().write({"mollie_customer_id": customer_id})
                        _logger.info("Created Mollie customer %s for partner %s", customer_id, partner.name)
                except Exception as e:
                    _logger.error("Mollie customer creation exception: %s", str(e))

            if customer_id:
                payload.update({
                    'sequenceType': 'first',
                    'customerId': customer_id,
                })
                # Ensure mandate is fetched (asynchronously/queued in a real production, but here we trigger sync)
                partner.action_fetch_mollie_mandate()

        # 2. Add Line Items for Voucher/Gift Card support if enabled
        if mollie_provider.mollie_use_vouchers:
            lines = []
            voucher_mapping = {v.category_id.id: v.mollie_voucher_type for v in mollie_provider.mollie_voucher_ids}
            
            for line in order.order_line:
                if line.display_type:
                    continue
                
                # Determine Mollie voucher category
                mollie_category = voucher_mapping.get(line.product_id.categ_id.id)
                
                # Mollie rule: totalAmount must include VAT and must equal unitPrice * quantity.
                # To avoid precision errors when dividing a rounded price_total by quantity, 
                # we send quantity=1 and prepend the true quantity to the description.
                # vatAmount MUST be exactly: totalAmount * (vatRate / (100 + vatRate)).
                total_incl = round(line.price_total, 2)
                
                vat_rate_sum = sum(t.amount for t in line.tax_id)
                if vat_rate_sum:
                    vat_amount = round(total_incl * (vat_rate_sum / (100 + vat_rate_sum)), 2)
                else:
                    vat_amount = 0.0

                actual_qty = int(line.product_uom_qty)
                description = f"{actual_qty}x {line.name}" if actual_qty != 1 else line.name

                line_data = {
                    'description': description,
                    'quantity': 1,
                    'unitPrice': {
                        'currency': order.currency_id.name,
                        'value': f"{total_incl:.2f}"
                    },
                    'totalAmount': {
                        'currency': order.currency_id.name,
                        'value': f"{total_incl:.2f}"
                    },
                    'vatAmount': {
                        'currency': order.currency_id.name,
                        'value': f"{vat_amount:.2f}"
                    },
                    # Mollie requires vatRate as a string (e.g. "21.00")
                    'vatRate': f"{sum(t.amount for t in line.tax_id):.2f}"
                }
                if mollie_category:
                    line_data['category'] = mollie_category
                
                lines.append(line_data)
            
            if lines and 'amount' in payload and 'value' in payload['amount']:
                # Absolute guarantee: sum of lines MUST exactly match the payment payload amount.
                # Odoo's sum of price_total can sometimes drift by 0.01 from amount_total due to rounding.
                expected_total = float(payload['amount']['value'])
                lines_total = sum(float(l['totalAmount']['value']) for l in lines)
                
                diff = round(expected_total - lines_total, 2)
                if diff != 0.0 and len(lines) > 0:
                    # Apply discrepancy to the last line to perfectly balance the payload
                    last_line = lines[-1]
                    new_total = round(float(last_line['totalAmount']['value']) + diff, 2)
                    last_line['totalAmount']['value'] = f"{new_total:.2f}"
                    last_line['unitPrice']['value'] = f"{new_total:.2f}"
            
            if lines:
                payload['lines'] = lines
              
        return payload

    # -------------------------------------------------------------------------
    # Task 3: Hourly Monitoring for Non-Subscription (Webshop) Mollie Payments
    # -------------------------------------------------------------------------
    @api.model
    def _mollie_webshop_check_domain(self, now=None):
        """
        Domain for non-subscription Mollie transactions in state 'done' within 60 days
        of payment that have not been successfully checked in the last 24 hours.
        """
        now = now or fields.Datetime.now()
        window_start = now - datetime.timedelta(days=MOLLIE_WEBSHOP_WINDOW_DAYS)
        recheck_cutoff = now - datetime.timedelta(hours=MOLLIE_WEBSHOP_RECHECK_HOURS)

        date_field = 'last_state_change' if 'last_state_change' in self._fields else 'create_date'
        domain = [
            ('provider_id.code', '=', 'mollie'),
            ('mollie_subscription_order_id', '=', False),
            ('state', '=', 'done'),
            ('provider_reference', '!=', False),
            '|',
                ('mollie_paid_at', '>=', window_start),
                '&', ('mollie_paid_at', '=', False), (date_field, '>=', window_start),
            '|',
                ('mollie_last_checked_at', '=', False),
                ('mollie_last_checked_at', '<=', recheck_cutoff),
        ]

        company_id = self.env['sale.order'].sudo()._get_mollie_recurring_company_id()
        if company_id:
            domain = [('company_id', '=', company_id)] + domain
        return domain

    @api.model
    def _mollie_webshop_select_batch(self, batch_limit=MOLLIE_WEBSHOP_DEFAULT_BATCH_LIMIT, now=None):
        """
        Select up to `batch_limit` eligible webshop transactions, prioritizing never-attempted
        transactions first and then oldest-attempted transactions so failed API calls rotate
        to the back of the queue instead of blocking other transactions.
        """
        base_domain = self._mollie_webshop_check_domain(now=now)
        Tx = self.sudo()

        never_attempted = Tx.search(
            base_domain + [('mollie_last_check_attempt_at', '=', False)],
            order='id asc',
            limit=batch_limit,
        )
        remaining = batch_limit - len(never_attempted)
        if remaining <= 0:
            return never_attempted

        previously_attempted = Tx.search(
            base_domain + [('mollie_last_check_attempt_at', '!=', False)],
            order='mollie_last_check_attempt_at asc, id asc',
            limit=remaining,
        )
        return never_attempted | previously_attempted

    def _mollie_extract_webshop_amounts(self, data, headers=None):
        """
        Extract (status, refunded_amount, charged_back_amount) from a Mollie v2 payment payload.
        Falls back to _links.chargebacks / _links.refunds when summary fields are absent.
        """
        self.ensure_one()
        status = (data.get('status') or '').strip()
        sale_helper = self.env['sale.order'].sudo()

        def _parse_val(obj):
            try:
                return float((obj or {}).get('value') or 0.0)
            except (ValueError, TypeError):
                return 0.0

        refunded_amount = _parse_val(data.get('amountRefunded'))
        charged_back_amount = _parse_val(data.get('amountChargedBack'))

        links = data.get('_links') or {}
        cb_href = (links.get('chargebacks') or {}).get('href')
        if charged_back_amount <= 0.0 and cb_href:
            if not headers:
                raise RuntimeError(f"Could not verify webshop chargebacks link {cb_href}: missing headers")
            cb_resp = sale_helper._mollie_api_request(
                method='GET', url=cb_href, headers=headers, timeout=15, max_retries=2,
            )
            if cb_resp is None or cb_resp.status_code != 200:
                status_code = cb_resp.status_code if cb_resp is not None else 'None'
                raise RuntimeError(
                    f"Could not verify webshop chargebacks link {cb_href} (HTTP {status_code})"
                )
            if cb_resp.content:
                for cb in (cb_resp.json().get('_embedded') or {}).get('chargebacks') or []:
                    if cb.get('reversedAt'):
                        continue
                    charged_back_amount += _parse_val(cb.get('amount'))

        ref_href = (links.get('refunds') or {}).get('href')
        if refunded_amount <= 0.0 and ref_href:
            if not headers:
                raise RuntimeError(f"Could not verify webshop refunds link {ref_href}: missing headers")
            ref_resp = sale_helper._mollie_api_request(
                method='GET', url=ref_href, headers=headers, timeout=15, max_retries=2,
            )
            if ref_resp is None or ref_resp.status_code != 200:
                status_code = ref_resp.status_code if ref_resp is not None else 'None'
                raise RuntimeError(
                    f"Could not verify webshop refunds link {ref_href} (HTTP {status_code})"
                )
            if ref_resp.content:
                for ref in (ref_resp.json().get('_embedded') or {}).get('refunds') or []:
                    if (ref.get('status') or '').lower() == 'failed':
                        continue
                    refunded_amount += _parse_val(ref.get('amount'))

        return status, round(refunded_amount, 2), round(charged_back_amount, 2)

    def _mollie_build_webshop_signature(self, status, refunded_amount, charged_back_amount):
        return f"{status}|ref:{refunded_amount:.2f}|cb:{charged_back_amount:.2f}"

    def _mollie_process_webshop_payment_payload(self, data, headers=None, now=None):
        """
        Inspect a verified Mollie v2 payload for a non-subscription webshop payment.
        - Updates mollie_last_checked_at (and mollie_paid_at if missing).
        - NEVER reverses or modifies any payment, invoice, or transaction state.
        - If status != 'paid', refunded > 0, or charged_back > 0, and the signature differs
          from mollie_webshop_alert_signature, creates ONE Finance mail.activity and stores
          the new signature.
        """
        self.ensure_one()
        now = now or fields.Datetime.now()
        payment_id = self.provider_reference
        precision = (self.currency_id.rounding if self.currency_id else 0.01) or 0.01

        status, refunded_amount, charged_back_amount = self._mollie_extract_webshop_amounts(
            data, headers=headers
        )

        write_vals = {
            'mollie_last_checked_at': now,
            'mollie_last_check_attempt_at': now,
        }
        if not self.mollie_paid_at and data.get('paidAt'):
            try:
                write_vals['mollie_paid_at'] = date_parser.isoparse(data['paidAt']).replace(tzinfo=None)
            except Exception:
                pass

        has_refund = float_compare(refunded_amount, 0.0, precision_rounding=precision) > 0
        has_chargeback = float_compare(charged_back_amount, 0.0, precision_rounding=precision) > 0
        non_paid_status = (status != 'paid')
        has_problem = bool(non_paid_status or has_refund or has_chargeback)

        if has_problem:
            signature = self._mollie_build_webshop_signature(status, refunded_amount, charged_back_amount)
            if signature != (self.mollie_webshop_alert_signature or ''):
                currency_name = (self.currency_id.name if self.currency_id else '') or (
                    (data.get('amount') or {}).get('currency') or 'EUR'
                )
                problems = []
                if non_paid_status:
                    problems.append(f"status={status or 'unknown'}")
                if has_refund:
                    problems.append(f"refund {refunded_amount:.2f} {currency_name}")
                if has_chargeback:
                    problems.append(f"chargeback {charged_back_amount:.2f} {currency_name}")
                problem_label = ", ".join(problems)

                # Pick a mail.activity.mixin target (invoice -> sale order -> partner)
                target = (
                    self.invoice_ids.sorted('id', reverse=True)[:1]
                    or self.sale_order_ids.sorted('id', reverse=True)[:1]
                    or self.partner_id
                )
                inv_names = ", ".join(
                    (m.name if (m.name and m.name != "/") else f"Draft #{m.id}") for m in self.invoice_ids
                ) or "N/A"
                so_names = ", ".join(self.sale_order_ids.mapped('name')) or "N/A"
                summary = f"Mollie Webshop Payment Alert ({problem_label}): {payment_id}"
                note = (
                    f"<p>Mollie reported an issue on webshop payment <b>{payment_id}</b> "
                    f"(Transaction: <b>{self.reference}</b>):</p>"
                    f"<ul>"
                    f"<li><b>Mollie Status:</b> {status or 'N/A'}</li>"
                    f"<li><b>Refunded Amount:</b> {refunded_amount:.2f} {currency_name}</li>"
                    f"<li><b>Charged-Back Amount:</b> {charged_back_amount:.2f} {currency_name}</li>"
                    f"<li><b>Invoice(s):</b> {inv_names}</li>"
                    f"<li><b>Sale Order(s):</b> {so_names}</li>"
                    f"</ul>"
                    f"<p>No automatic reversal was performed. Please review in Accounting.</p>"
                )
                sale_helper = self.env['sale.order'].sudo().with_company(self.company_id)
                sale_helper._mollie_schedule_finance_activity(target, summary, note)
                write_vals['mollie_webshop_alert_signature'] = signature
                _logger.warning(
                    "⚠️ Webshop Mollie payment %s (tx %s) flagged for Finance: %s",
                    payment_id, self.reference, problem_label,
                )

        self.sudo().write(write_vals)
        return True

    @api.model
    def cron_check_mollie_webshop_payments(self, batch_limit=MOLLIE_WEBSHOP_DEFAULT_BATCH_LIMIT):
        """
        Hourly cron (shipped inactive by default) that checks non-subscription Mollie
        transactions in state 'done' within 60 days after payment, at most once per 24h,
        in bounded batches.
        - Isolates each transaction in a savepoint.
        - Updates mollie_last_checked_at ONLY after a successful HTTP 200 Mollie response.
        - Rotates failed API calls to the back of the queue via mollie_last_check_attempt_at
          so they never block other transactions.
        - Never reverses payments automatically; schedules one Finance activity per distinct
          problem signature (status + refunded amount + charged-back amount).
        """
        now = fields.Datetime.now()
        batch = self._mollie_webshop_select_batch(batch_limit=batch_limit, now=now)
        if not batch:
            _logger.info("✅ Mollie webshop payment check: 0 transactions due.")
            return True

        sale_helper = self.env['sale.order'].sudo()
        checked_ok = 0
        failed_calls = 0

        for tx in batch:
            payment_id = tx.provider_reference
            provider = tx.provider_id
            api_key, block_reason = sale_helper._mollie_get_safe_api_key(provider, for_charge=False)
            if not api_key:
                _logger.warning(
                    "🛑 Skipping webshop Mollie check for tx %s (%s): %s",
                    tx.reference, payment_id, block_reason,
                )
                tx.sudo().write({'mollie_last_check_attempt_at': now})
                failed_calls += 1
                continue

            headers = {
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
            }

            try:
                resp = sale_helper._mollie_api_request(
                    method='GET',
                    url=f'https://api.mollie.com/v2/payments/{payment_id}',
                    headers=headers,
                    timeout=15,
                    max_retries=3,
                )
            except Exception as req_err:
                _logger.warning(
                    "⚠️ Webshop Mollie GET exception for tx %s (%s): %s — will retry later.",
                    tx.reference, payment_id, req_err,
                )
                tx.sudo().write({'mollie_last_check_attempt_at': now})
                failed_calls += 1
                continue

            if resp is None or resp.status_code != 200:
                status_code = resp.status_code if resp is not None else 'N/A'
                text = resp.text if resp is not None else 'No response'
                _logger.warning(
                    "⚠️ Webshop Mollie GET failed for tx %s (%s) [HTTP %s]: %s — will retry later.",
                    tx.reference, payment_id, status_code, text,
                )
                tx.sudo().write({'mollie_last_check_attempt_at': now})
                failed_calls += 1
                continue

            data = resp.json() if resp.content else {}
            try:
                with self.env.cr.savepoint():
                    tx._mollie_process_webshop_payment_payload(data, headers=headers, now=now)
                checked_ok += 1
            except Exception as proc_err:
                _logger.exception(
                    "❌ Failed processing webshop Mollie payload for tx %s (%s): %s",
                    tx.reference, payment_id, proc_err,
                )
                tx.sudo().write({'mollie_last_check_attempt_at': now})
                failed_calls += 1

        _logger.info(
            "✅ Mollie webshop payment check finished: %d/%d checked OK, %d failed/deferred.",
            checked_ok, len(batch), failed_calls,
        )
        return True