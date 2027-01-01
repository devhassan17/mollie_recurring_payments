# -*- coding: utf-8 -*-
import datetime
import logging
import time

from markupsafe import escape
import requests
from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class ResPartner(models.Model):
    _inherit = "res.partner"

    mollie_customer_id = fields.Char("Mollie Customer ID", readonly=True, index=True)
    mollie_mandate_id = fields.Char("Mollie Mandate ID", readonly=True, index=True)
    mollie_transaction_id = fields.Char("Mollie Transaction ID", readonly=True)
    mollie_mandate_status = fields.Char("Mollie Mandate Status", readonly=True, index=True)

    # Detailed mandate / customer fields synced from Mollie
    mollie_mandate_method = fields.Char("Mollie Mandate Method", readonly=True)
    mollie_mandate_holder = fields.Char("Mandate Account / Card Holder", readonly=True)
    mollie_mandate_account = fields.Char("Mandate IBAN / Card / Account", readonly=True)
    mollie_mandate_bic = fields.Char("Mandate BIC", readonly=True)
    mollie_mandate_card_expiry = fields.Char("Mandate Card Expiry", readonly=True)
    mollie_mandate_reference = fields.Char("Mollie Mandate Reference", readonly=True)
    mollie_mandate_signature_date = fields.Date("Mandate Signature Date", readonly=True)
    mollie_mandate_synced_at = fields.Datetime("Mandate Synced At", readonly=True, index=True)

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------
    def _mollie_get_partner_company_id(self):
        """Resolve the company ID to use for Mollie provider lookup for this partner."""
        if len(self) == 1 and self.company_id:
            return self.company_id.id
        param = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.mollie_recurring_company_id'
        )
        try:
            return int(param) if param else self.env.company.id
        except (ValueError, TypeError):
            return self.env.company.id

    def _mollie_get_safe_partner_api_key(self, company_id=None):
        """
        Resolve the company-scoped Mollie API key, enforcing the non-production test_ key safety guard.
        If mollie_recurring_company_id is not explicitly configured and the default company has no
        active Mollie provider with a key, falls back to any active Mollie provider (still enforcing
        the test_ key safety guard).
        """
        Provider = self.env['payment.provider'].sudo()
        target_company_id = company_id or self._mollie_get_partner_company_id()
        providers = Provider.search([
            ('code', '=', 'mollie'),
            ('company_id', '=', target_company_id),
        ])
        mollie_provider = providers.filtered(lambda p: p.state != 'disabled')[:1] or providers[:1]

        # If mollie_recurring_company_id was not explicitly configured and no usable provider was
        # found on the fallback company (e.g. OdooBot default company differs), check active Mollie providers.
        explicit_company = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.mollie_recurring_company_id'
        )
        if (not explicit_company and not company_id) and (
            not mollie_provider or mollie_provider.state == 'disabled' or not getattr(mollie_provider, 'mollie_api_key', False)
        ):
            active_providers = Provider.search([
                ('code', '=', 'mollie'),
                ('state', '!=', 'disabled'),
            ])
            if active_providers:
                mollie_provider = active_providers[:1]

        return self.env['sale.order'].sudo()._mollie_get_safe_api_key(
            mollie_provider, for_charge=False
        )

    def _mollie_partner_api_get(self, url, headers, timeout=15, max_retries=3):
        """GET wrapper with Mollie 429 rate-limit backoff and transient retry."""
        last_resp = None
        for attempt in range(max_retries + 1):
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                last_resp = resp
                if resp.status_code != 429:
                    return resp

                retry_after = resp.headers.get("Retry-After")
                try:
                    wait_seconds = int(retry_after) if retry_after else 60
                except Exception:
                    wait_seconds = 60

                _logger.warning(
                    "⚠️ Mollie rate limit hit on GET %s (attempt %s/%s). Waiting %ss.",
                    url, attempt + 1, max_retries + 1, wait_seconds,
                )
                if attempt >= max_retries:
                    return resp
                time.sleep(wait_seconds)
            except requests.RequestException:
                if attempt >= max_retries:
                    raise
                time.sleep(5 * (attempt + 1))
        return last_resp

    @staticmethod
    def _mollie_mandate_is_usable_for_recurring(mandate):
        """
        Return True when a valid Mollie mandate can be used for recurring off-session
        charges: either 'scopes' is missing/empty (e.g. SEPA) or 'customer-not-present'
        is included in 'scopes'.
        """
        scopes = mandate.get("scopes")
        if not scopes:
            return True
        if isinstance(scopes, str):
            scopes = [scopes]
        return "customer-not-present" in scopes

    @staticmethod
    def _mollie_parse_mandate_vals(mandates):
        """
        Parse the list of mandates returned by GET /v2/customers/{id}/mandates into
        res.partner write values.
        - Prefers the newest usable 'valid' mandate (by createdAt desc), where usable means
          'scopes' is missing/empty (e.g. SEPA) or includes 'customer-not-present'.
        - If 'valid' mandates exist but none is usable for recurring charges, clears
          mollie_mandate_id and sets mollie_mandate_status = 'no_recurring_scope'.
        - If no 'valid' mandate exists, clears mollie_mandate_id so charges cannot use a stale
          mandate, while still recording the latest mandate's status/details if present.
        """
        now = fields.Datetime.now()
        mandates = list(mandates or [])
        mandates.sort(key=lambda m: m.get("createdAt") or "", reverse=True)

        valid = [m for m in mandates if m.get("status") == "valid"]
        usable_valid = [m for m in valid if ResPartner._mollie_mandate_is_usable_for_recurring(m)]
        pending = [m for m in mandates if m.get("status") == "pending"]

        if usable_valid:
            chosen = usable_valid[0]
            mandate_id = chosen.get("id") or False
            mandate_status = "valid"
        elif valid:
            chosen = valid[0]
            mandate_id = False
            mandate_status = "no_recurring_scope"
        else:
            chosen = pending[0] if pending else (mandates[0] if mandates else None)
            mandate_id = False
            mandate_status = (chosen.get("status") or False) if chosen else False

        if not chosen:
            return {
                "mollie_mandate_id": False,
                "mollie_mandate_status": False,
                "mollie_mandate_method": False,
                "mollie_mandate_holder": False,
                "mollie_mandate_account": False,
                "mollie_mandate_bic": False,
                "mollie_mandate_card_expiry": False,
                "mollie_mandate_reference": False,
                "mollie_mandate_signature_date": False,
                "mollie_mandate_synced_at": now,
            }

        details = chosen.get("details") or {}
        method = chosen.get("method") or False

        holder = details.get("consumerName") or details.get("cardHolder") or False
        account = details.get("consumerAccount") or False
        if not account and details.get("cardNumber"):
            card_label = details.get("cardLabel")
            account = f"**** {details['cardNumber']}" + (f" ({card_label})" if card_label else "")
        bic = details.get("consumerBic") or False
        card_expiry = details.get("cardExpiryDate") or False
        mandate_ref = chosen.get("mandateReference") or False

        sig_date = False
        sig_date_str = chosen.get("signatureDate")
        if sig_date_str:
            try:
                sig_date = fields.Date.from_string(sig_date_str[:10])
            except Exception:
                sig_date = False

        return {
            "mollie_mandate_id": mandate_id,
            "mollie_mandate_status": mandate_status,
            "mollie_mandate_method": method,
            "mollie_mandate_holder": holder,
            "mollie_mandate_account": account,
            "mollie_mandate_bic": bic,
            "mollie_mandate_card_expiry": card_expiry,
            "mollie_mandate_reference": mandate_ref,
            "mollie_mandate_signature_date": sig_date,
            "mollie_mandate_synced_at": now,
        }

    def _mollie_notify_no_recurring_scope(self, orders=None):
        """
        Schedule one Finance activity on each running, non-exempt subscription
        (subscription_state = '3_progress', mollie_exempt = False) for this partner
        in the Mollie company when their mandate has status 'no_recurring_scope'.
        Never sends customer email and never raises out of mandate sync.
        """
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                SaleOrder = self.env["sale.order"].sudo()
                mollie_company_id = SaleOrder._get_mollie_recurring_company_id()
                active_company_ids = None
                if not mollie_company_id:
                    active_company_ids = self.env["payment.provider"].sudo().search([
                        ("code", "=", "mollie"),
                        ("state", "!=", "disabled"),
                    ]).mapped("company_id").ids
                    if not active_company_ids:
                        return

                if orders is not None:
                    candidate_orders = orders.sudo().filtered(
                        lambda o: o.partner_id == self
                        and o.plan_id
                        and o.state in ("sale", "done")
                        and not o._mollie_is_order_exempt()
                        and (
                            "subscription_state" not in o._fields
                            or o.subscription_state == "3_progress"
                        )
                        and (
                            o.company_id.id == mollie_company_id
                            if mollie_company_id
                            else o.company_id.id in active_company_ids
                        )
                    )
                else:
                    so_domain = [
                        ("partner_id", "=", self.id),
                        ("plan_id", "!=", False),
                        ("state", "in", ["sale", "done"]),
                        ("mollie_exempt", "=", False),
                    ]
                    if "subscription_state" in SaleOrder._fields:
                        so_domain.append(("subscription_state", "=", "3_progress"))
                    if mollie_company_id:
                        so_domain.append(("company_id", "=", mollie_company_id))
                    else:
                        so_domain.append(("company_id", "in", active_company_ids))
                    candidate_orders = SaleOrder.search(so_domain).filtered(
                        lambda o: not o._mollie_is_order_exempt()
                    )

                for order in candidate_orders:
                    summary = f"Mollie Mandate Without Recurring Scope: {order.name}"
                    note = (
                        f"<p>Partner <b>{escape(self.name or '')}</b> does not have a Mollie mandate with "
                        f"<code>customer-not-present</code> scope for subscription <b>{escape(order.name or '')}</b> "
                        f"(mandate status is <b>no_recurring_scope</b>).</p>"
                        f"<p>Automatic Mollie recurring charges will not run for this subscription. "
                        f"Please review the mandate or mark the subscription as exempt if paid another way.</p>"
                    )
                    order.with_company(order.company_id)._mollie_schedule_finance_activity(
                        order,
                        summary=summary,
                        note=note,
                    )
        except Exception as err:
            _logger.warning(
                "⚠️ Failed to create Finance activity for no_recurring_scope on partner %s: %s",
                self.name, err,
            )

    # -------------------------------------------------------------------------
    # Manual & Scheduled Mandate Sync
    # -------------------------------------------------------------------------
    def action_fetch_mollie_mandate(self):
        """Fetch Mollie mandate & customer details from Mollie API and save them on each partner."""
        for partner in self:
            if not partner.mollie_customer_id:
                _logger.warning("Partner %s has no Mollie customer ID", partner.name)
                continue

            api_key, block_reason = partner._mollie_get_safe_partner_api_key()
            if not api_key:
                _logger.warning(
                    "🛑 Skipping Mollie mandate fetch for partner %s: %s", partner.name, block_reason
                )
                continue

            headers = {"Authorization": f"Bearer {api_key}"}
            url = f"https://api.mollie.com/v2/customers/{partner.mollie_customer_id}/mandates"
            try:
                resp = partner._mollie_partner_api_get(url, headers=headers, timeout=15)
            except Exception as err:
                _logger.exception("⚠️ Mollie mandate fetch exception for partner %s: %s", partner.name, err)
                continue

            if resp is None or resp.status_code != 200:
                status_code = resp.status_code if resp is not None else "N/A"
                if status_code == 404:
                    # Common on staging when test_ key encounters prod cst_ IDs — NEVER wipe existing fields!
                    _logger.info(
                        "ℹ️ Mollie customer %s not found (404) for partner %s — keeping existing mandate fields untouched.",
                        partner.mollie_customer_id, partner.name,
                    )
                else:
                    _logger.error(
                        "Failed to fetch mandates for partner %s (%s): %s",
                        partner.name,
                        status_code,
                        resp.text if resp is not None else "No response",
                    )
                continue

            mandates = (resp.json().get("_embedded") or {}).get("mandates") or []
            _logger.debug("Fetched %d mandate(s) for partner %s", len(mandates), partner.name)
            prev_status = partner.mollie_mandate_status
            vals = self._mollie_parse_mandate_vals(mandates)
            partner.sudo().write(vals)

            if vals.get("mollie_mandate_id"):
                _logger.info(
                    "✅ Synced valid Mollie mandate %s (%s) for partner %s",
                    vals["mollie_mandate_id"], vals.get("mollie_mandate_method") or "unknown", partner.name,
                )
            else:
                _logger.warning(
                    "⚠️ No valid Mollie mandate found for partner %s (latest status=%s) — cleared stale mandate ID.",
                    partner.name, vals.get("mollie_mandate_status"),
                )
                if prev_status != "no_recurring_scope" and vals.get("mollie_mandate_status") == "no_recurring_scope":
                    partner._mollie_notify_no_recurring_scope()

            self.env['res.partner'].flush_model()

    def _mollie_discover_missing_customer_ids(self, partners_without_cust, headers):
        """
        Paginate GET /v2/customers?limit=250 once to link Mollie customer IDs (cst_...)
        to active subscription partners missing mollie_customer_id, matching by
        metadata.odoo_partner_id first and normalized email second.
        """
        if not partners_without_cust:
            return self.browse()

        by_id = {p.id: p for p in partners_without_cust}
        by_email = {}
        for p in partners_without_cust:
            if p.email:
                by_email.setdefault(p.email.strip().lower(), []).append(p)

        matched = self.browse()
        next_url = "https://api.mollie.com/v2/customers?limit=250"
        pages = 0
        max_pages = 200  # Safety cap (up to 50,000 customers)

        while next_url and pages < max_pages and (by_id or by_email):
            pages += 1
            try:
                resp = self._mollie_partner_api_get(next_url, headers=headers, timeout=15)
            except Exception as err:
                _logger.warning("⚠️ Mollie customer list fetch exception on page %d: %s", pages, err)
                break

            if resp is None or resp.status_code != 200:
                _logger.warning(
                    "⚠️ Mollie customer list fetch failed (%s): %s",
                    resp.status_code if resp is not None else "N/A",
                    resp.text if resp is not None else "No response",
                )
                break

            payload = resp.json() if resp.content else {}
            customers = (payload.get("_embedded") or {}).get("customers") or []
            for cust in customers:
                cust_id = cust.get("id")
                if not cust_id:
                    continue

                partner = None
                meta = cust.get("metadata") or {}
                meta_pid = meta.get("odoo_partner_id")
                if meta_pid:
                    try:
                        partner = by_id.pop(int(meta_pid), None)
                    except (ValueError, TypeError):
                        partner = None

                if not partner and cust.get("email"):
                    email_key = cust["email"].strip().lower()
                    candidates = by_email.get(email_key) or []
                    if len(candidates) == 1:
                        partner = candidates[0]
                        by_email.pop(email_key, None)
                        by_id.pop(partner.id, None)

                if partner and not partner.mollie_customer_id:
                    partner.sudo().write({"mollie_customer_id": cust_id})
                    matched |= partner
                    _logger.info("🔗 Linked Mollie customer %s to partner %s", cust_id, partner.name)

            next_url = ((payload.get("_links") or {}).get("next") or {}).get("href")

        return matched

    @api.model
    def cron_sync_mollie_customer_mandates(self):
        """
        Daily scheduled job: sync Mollie customer & mandate details into Odoo for each customer.
        1. If any active subscription partners are missing mollie_customer_id, discover & link
           them from Mollie's /v2/customers list (by metadata.odoo_partner_id or unique email).
        2. Fetch latest mandate details from GET /v2/customers/{id}/mandates for all partners
           with a Mollie customer ID that haven't been synced in the last 12 hours, ordered
           oldest-synced first, each inside its own savepoint.
        """
        company_id = self._mollie_get_partner_company_id()
        api_key, block_reason = self._mollie_get_safe_partner_api_key(company_id=company_id)
        if not api_key:
            _logger.warning("🛑 Daily Mollie mandate sync skipped: %s", block_reason)
            return False

        headers = {"Authorization": f"Bearer {api_key}"}

        # 1. Discover missing mollie_customer_id for active subscription partners
        so_domain = [
            ("plan_id", "!=", False),
            ("state", "in", ["sale", "done"]),
            ("partner_id.mollie_customer_id", "=", False),
        ]
        mollie_company_param = self.env['ir.config_parameter'].sudo().get_param(
            'mollie_recurring_payments.mollie_recurring_company_id'
        )
        mollie_company_id = int(mollie_company_param) if (mollie_company_param and mollie_company_param.isdigit()) else None
        if mollie_company_id:
            so_domain = [("company_id", "=", mollie_company_id)] + so_domain

        missing_partners = self.env["sale.order"].sudo().search(so_domain).mapped("partner_id")
        if missing_partners:
            _logger.info(
                "🔍 Checking Mollie for %d subscription partner(s) missing mollie_customer_id...",
                len(missing_partners),
            )
            self._mollie_discover_missing_customer_ids(missing_partners, headers=headers)

        # 2. Sync mandate details for all partners with a mollie_customer_id not synced in last 12h
        cutoff = fields.Datetime.now() - datetime.timedelta(hours=12)
        partner_domain = [
            ("mollie_customer_id", "!=", False),
            "|",
                ("mollie_mandate_synced_at", "=", False),
                ("mollie_mandate_synced_at", "<=", cutoff),
        ]
        if mollie_company_id:
            partner_domain = [("company_id", "in", [False, mollie_company_id])] + partner_domain

        partners = self.sudo().search(
            partner_domain,
            order="mollie_mandate_synced_at asc nulls first, id asc",
        )
        _logger.info("🔄 Daily Mollie mandate sync starting for %d partner(s).", len(partners))

        synced_count = 0
        for partner in partners:
            try:
                with self.env.cr.savepoint():
                    partner.action_fetch_mollie_mandate()
                synced_count += 1
            except Exception:
                _logger.exception(
                    "⚠️ Daily Mollie mandate sync failed for partner %s (%s) — continuing batch.",
                    partner.name, partner.mollie_customer_id,
                )

        _logger.info("✅ Daily Mollie mandate sync finished: %d/%d partner(s) processed.", synced_count, len(partners))
        return True
