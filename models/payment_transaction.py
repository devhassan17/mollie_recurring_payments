import requests
import logging
from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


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