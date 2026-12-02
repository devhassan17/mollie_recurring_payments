from odoo import models, fields, api
import requests
import logging

_logger = logging.getLogger(__name__)

class ResPartner(models.Model):
    _inherit = "res.partner"

    mollie_customer_id = fields.Char("Mollie Customer ID", readonly=True)
    mollie_mandate_id = fields.Char("Mollie Mandate ID", readonly=True)
    mollie_transaction_id = fields.Char("Mollie Transaction ID", readonly=True)
    mollie_mandate_status = fields.Char("Mollie Mandate Status", readonly=True)
    
    def action_fetch_mollie_mandate(self):
        """Manually fetch Mollie mandates for this partner."""
        for partner in self:
            if not partner.mollie_customer_id:
                _logger.warning("Partner %s has no Mollie customer ID", partner.name)
                continue

            company_id = partner.company_id.id
            if not company_id:
                param = self.env['ir.config_parameter'].sudo().get_param(
                    'mollie_recurring_payments.mollie_recurring_company_id'
                )
                try:
                    company_id = int(param) if param else self.env.company.id
                except (ValueError, TypeError):
                    company_id = self.env.company.id

            providers = self.env['payment.provider'].sudo().search([
                ('code', '=', 'mollie'),
                ('company_id', '=', company_id),
            ])
            mollie_provider = providers.filtered(lambda p: p.state != 'disabled')[:1] or providers[:1]
            api_key = mollie_provider.mollie_api_key if mollie_provider else False
            
            if not api_key:
                _logger.error("Missing Mollie API key.")
                continue

            headers = {"Authorization": f"Bearer {api_key}"}
            url = f"https://api.mollie.com/v2/customers/{partner.mollie_customer_id}/mandates"
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code != 200:
                _logger.error("Failed to fetch mandates: %s", resp.text)
                continue

            data = resp.json().get("_embedded", {}).get("mandates", [])
            _logger.debug("Fetched mandates for partner %s: %s", partner.name, data)
            valid = [m for m in data if m.get("status") == "valid"]
            if valid:
                partner.sudo().write({
                    "mollie_mandate_id": valid[0].get("id"),
                    "mollie_mandate_status": valid[0].get("status"),
                })
                _logger.info("Stored valid mandate %s for %s", valid[0].get("id"), partner.name)
            else:
                # Clear stale mandate so it's not re-used for charges
                partner.sudo().write({"mollie_mandate_id": False, "mollie_mandate_status": False})
                _logger.warning("No valid mandate found for partner %s — cleared stale mandate.", partner.name)

            self.env['res.partner'].flush_model()
