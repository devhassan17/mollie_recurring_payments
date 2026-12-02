# -*- coding: utf-8 -*-
from odoo import SUPERUSER_ID, http
from odoo.http import request
import requests
import logging

_logger = logging.getLogger(__name__)


class MollieRecurringController(http.Controller):

    def _get_scoped_mollie_provider(self, company_id=None):
        """
        Resolve the Mollie payment.provider strictly scoped by company:
        1. Explicit company_id (from matched transaction / sale order / metadata)
        2. Configured mollie_recurring_payments.mollie_recurring_company_id
        3. Fallback to active Mollie provider if no company filter is configured
        """
        Provider = request.env['payment.provider'].sudo()
        target_company_id = company_id
        if not target_company_id:
            param = request.env['ir.config_parameter'].sudo().get_param(
                'mollie_recurring_payments.mollie_recurring_company_id'
            )
            try:
                target_company_id = int(param) if param else None
            except (ValueError, TypeError):
                target_company_id = None

        if target_company_id:
            providers = Provider.search([
                ('code', '=', 'mollie'),
                ('company_id', '=', target_company_id),
            ])
            return providers.filtered(lambda p: p.state != 'disabled')[:1] or providers[:1]

        providers = Provider.search([('code', '=', 'mollie')])
        return providers.filtered(lambda p: p.state != 'disabled')[:1] or providers[:1]

    @http.route('/mollie/mandate/webhook', type='json', auth="public", csrf=False)
    def handle_webhook(self):
        """Handle Mollie webhook for mandate creation."""
        _logger.info("MANDATE RECURRING WEBHOOK CALLED")

        data = request.jsonrequest or {}
        payment_id = data.get("id")
        if not payment_id:
            return {"status": "error", "message": "no id"}

        tx = request.env['payment.transaction'].sudo().search([
            ('provider_reference', '=', payment_id),
            ('provider_id.code', '=', 'mollie'),
        ], limit=1)
        mollie_provider = (
            tx.provider_id if tx else self._get_scoped_mollie_provider()
        )
        api_key = mollie_provider.mollie_api_key if mollie_provider else False
        if not api_key:
            _logger.error("Webhook Mollie API key missing!")
            return {"status": "error", "message": "api key missing"}

        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            resp = requests.get(
                f"https://api.mollie.com/v2/payments/{payment_id}",
                headers=headers,
                timeout=15,
            )
        except Exception as e:
            _logger.exception("Webhook payment fetch exception: %s", e)
            return {"status": "error", "message": "fetch exception"}

        if resp.status_code != 200:
            _logger.error("Webhook payment fetch failed: %s", resp.text)
            return {"status": "error", "message": "fetch failed"}

        payment_data = resp.json() if resp.content else {}
        cust = payment_data.get("customerId")
        mand = payment_data.get("_links", {}).get("mandate", {}).get("href", "").split("/")[-1]
        status = payment_data.get("status")

        _logger.info("Mandate webhook payment_data=%s", payment_data)

        if cust:
            partner = request.env['res.partner'].sudo().search([('mollie_customer_id', '=', cust)], limit=1)
            if partner:
                partner.sudo().write({
                    'mollie_mandate_id': mand,
                    'mollie_transaction_id': payment_id,
                    'mollie_mandate_status': "valid" if status in ("paid", "authorized", "pending") else status,
                })
                _logger.info("Webhook updated partner %s with mandate %s", partner.name, mand)

        return {"status": "ok"}

    @http.route('/mollie/mandate/return', type='http', auth="public", website=True)
    def handle_return(self, **kwargs):
        _logger.info("Mollie return URL hit with params: %s", kwargs)
        return request.redirect('/shop/confirmation')

    @http.route('/mollie/subscription/webhook', type='http', auth="public", csrf=False, methods=['POST'])
    def handle_subscription_webhook(self, **kwargs):
        """
        Handle Mollie webhook for subscription renewal payments (paid, failed, canceled,
        expired, and chargebacks).
        Mollie posts form-encoded body: id=<payment_id>
        Always verifies current status directly via Mollie API using a company-scoped provider.
        """
        _logger.info("SUBSCRIPTION WEBHOOK CALLED kwargs=%s", kwargs)

        payment_id = kwargs.get("id") or kwargs.get("payment_id")
        if not payment_id:
            _logger.warning("Subscription webhook called but no payment id found.")
            return "ok"

        # 1) Locate matching payment.transaction or sale.order first so provider lookup is company-scoped
        tx = request.env['payment.transaction'].sudo().search([
            ('provider_reference', '=', payment_id),
            ('provider_id.code', '=', 'mollie'),
        ], limit=1)
        order = tx.mollie_subscription_order_id if tx else request.env['sale.order']

        if not order:
            order = request.env['sale.order'].sudo().search([('last_payment_id', '=', payment_id)], limit=1)

        if not order:
            inv = request.env['account.move'].sudo().search([('mollie_payment_id', '=', payment_id)], limit=1)
            if inv:
                order = inv.mapped('invoice_line_ids.sale_line_ids.order_id')[:1]

        company_id = (
            (tx.company_id.id if tx and tx.company_id else None)
            or (order.company_id.id if order and order.company_id else None)
        )
        mollie_provider = (
            tx.provider_id if (tx and tx.provider_id and tx.provider_id.mollie_api_key)
            else self._get_scoped_mollie_provider(company_id=company_id)
        )
        api_key, block_reason = request.env['sale.order'].sudo()._mollie_get_safe_api_key(
            mollie_provider, for_charge=False
        )
        if not api_key:
            _logger.error(
                "Subscription webhook blocked (company_id=%s): %s", company_id, block_reason
            )
            return "ok"

        # Always verify current payment state directly from Mollie (never trust webhook payload)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = requests.get(
                f"https://api.mollie.com/v2/payments/{payment_id}",
                headers=headers,
                timeout=15,
            )
        except Exception as e:
            _logger.exception("Subscription webhook Mollie fetch exception: %s", e)
            return "ok"

        if resp.status_code != 200:
            _logger.error("Subscription webhook Mollie fetch failed (%s): %s", resp.status_code, resp.text)
            return "ok"

        payment_data = resp.json() if resp.content else {}
        status = payment_data.get("status")
        metadata = payment_data.get("metadata") or {}
        meta_order_id = metadata.get("order_id")

        _logger.info("Subscription webhook payment_id=%s status=%s metadata=%s", payment_id, status, metadata)

        # Fallback match via Mollie metadata order_id
        if not order and meta_order_id:
            try:
                candidate = request.env['sale.order'].sudo().browse(int(meta_order_id))
                if candidate.exists():
                    order = candidate
            except Exception:
                order = request.env['sale.order']

        if not order:
            _logger.warning("No order found for Mollie payment ID %s", payment_id)
            return "ok"

        if not order.last_payment_id:
            order.sudo().write({"last_payment_id": payment_id})

        # Apply the already-fetched Mollie payload as OdooBot (SUPERUSER_ID) scoped to
        # order.company_id inside a savepoint so chatter/accounting never run under Public User.
        order = order.with_user(SUPERUSER_ID).with_company(order.company_id)
        if tx:
            tx = tx.with_user(SUPERUSER_ID).with_company(order.company_id)
        _logger.info("Processing subscription webhook for order %s and payment %s", order.name, payment_id)
        try:
            with request.env.cr.savepoint():
                order._mollie_sync_payment_data(payment_id, payment_data, tx=tx, headers=headers)
        except Exception as err:
            _logger.exception(
                "❌ Subscription webhook sync failed for order %s / payment %s (returning 500 so Mollie retries): %s",
                order.name, payment_id, err,
            )
            order.message_post(
                body=(
                    f"⚠️ Mollie webhook processing / payment reversal failed for {payment_id}: {err}\n"
                    f"Returned HTTP 500 so Mollie will retry automatically."
                )
            )
            order._mollie_schedule_finance_activity(
                order,
                summary=f"Mollie Sync/Reversal Failed: {payment_id}",
                note=(
                    f"<p>Webhook processing failed for Mollie payment <b>{payment_id}</b> "
                    f"on subscription <b>{order.name}</b>:</p><pre>{err}</pre>"
                    f"<p>Returned HTTP 500 so Mollie will retry. Please inspect if retries continue failing.</p>"
                ),
            )
            return request.make_response("Internal error processing Mollie webhook", status=500)

        return "ok"
