import logging
from odoo import _, fields, models

_logger = logging.getLogger(__name__)


class MollieVoucherConfig(models.Model):
    _name = 'mollie.voucher.config'
    _description = 'Mollie Voucher Configuration'

    provider_id = fields.Many2one('payment.provider', string='Payment Provider', ondelete='cascade', required=True)
    category_id = fields.Many2one('product.category', string='Product Category', required=True)
    mollie_voucher_type = fields.Selection([
        ('eco', 'Eco'),
        ('meal', 'Meal'),
        ('gift', 'Gift'),
        ('sport_culture', 'Sport Culture'),
        ('holiday', 'Holiday')
    ], string='Mollie Voucher Type', required=True, default='gift')


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    mollie_voucher_ids = fields.One2many(
        'mollie.voucher.config', 'provider_id', string='Mollie Voucher Configuration'
    )
    mollie_use_vouchers = fields.Boolean(
        string='Mollie: Use Vouchers',
        help='If enabled, line items with categories will be sent to Mollie.'
    )

    def _get_supported_payment_method_codes(self):
        """ Override to include 'giftcard' in supported Mollie methods. """
        codes = super()._get_supported_payment_method_codes()
        if self.code == 'mollie':
            codes.append('giftcard')
        return codes

    def _mollie_ensure_giftcard_support(self):
        """ Link giftcard method to mollie provider if not already linked. """
        mollie_providers = self.search([('code', '=', 'mollie')])
        gift_card_method = self.env['payment.method'].search([('code', '=', 'giftcard')], limit=1)
        if gift_card_method and mollie_providers:
            for provider in mollie_providers:
                if gift_card_method not in provider.payment_method_ids:
                    provider.write({'payment_method_ids': [(4, gift_card_method.id)]})

    def _mollie_check_journal_account_setup(self, log_warning=True):
        """
        Read-only check comparing the Mollie provider journal's default_account_id
        with the payment_account_id of the inbound Mollie payment method line.
        Never modifies any record and never blocks payment processing.

        Returns:
            dict with keys: ok (bool), warning (str|False), journal, method_line,
            default_account, payment_account.
        """
        self.ensure_one()
        provider = self.sudo()
        empty_acc = self.env['account.account']
        empty_journal = self.env['account.journal']
        empty_line = self.env['account.payment.method.line']

        if provider.code != 'mollie':
            return {
                'ok': True,
                'warning': False,
                'journal': empty_journal,
                'method_line': empty_line,
                'default_account': empty_acc,
                'payment_account': empty_acc,
            }

        journal = provider.journal_id
        if not journal:
            warning = _(
                "Mollie provider '%(provider)s' (company '%(company)s') has no Payment Journal configured. "
                "Invoices paid through Mollie cannot reach 'paid' until a journal is configured with "
                "matching Default Account and Mollie payment method Outstanding Receipts Account.",
                provider=provider.name,
                company=provider.company_id.display_name,
            )
            if log_warning:
                _logger.warning("⚠️ [Mollie Setup Check] %s", warning)
            return {
                'ok': False,
                'warning': warning,
                'journal': empty_journal,
                'method_line': empty_line,
                'default_account': empty_acc,
                'payment_account': empty_acc,
            }

        method_lines = journal.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == provider
        )
        method_line = method_lines.filtered(lambda l: l.code == 'mollie')[:1] or method_lines[:1]
        default_account = journal.default_account_id
        payment_account = method_line.payment_account_id if method_line else empty_acc

        warning = False
        if not method_line:
            warning = _(
                "Mollie journal '%(journal)s' (company '%(company)s') has no inbound payment method line "
                "linked to provider '%(provider)s'. Configure the Mollie inbound method line with the same "
                "account as the journal's Default Account so invoices reach 'paid'.",
                journal=journal.display_name,
                company=provider.company_id.display_name,
                provider=provider.name,
            )
        elif not default_account and not payment_account:
            warning = _(
                "Mollie journal '%(journal)s' (company '%(company)s') has both Default Account and "
                "Mollie payment method Outstanding Receipts Account ('%(line)s') empty. "
                "Set both to the same Mollie transit account so paid invoices reach 'paid' instead of 'in_payment'.",
                journal=journal.display_name,
                company=provider.company_id.display_name,
                line=method_line.display_name,
            )
        elif not default_account:
            warning = _(
                "Mollie journal '%(journal)s' (company '%(company)s') has no Default Account set, "
                "while Mollie method line '%(line)s' uses '%(pay_acc)s'. "
                "Set the journal's Default Account to '%(pay_acc)s' so paid invoices reach 'paid' instead of 'in_payment'.",
                journal=journal.display_name,
                company=provider.company_id.display_name,
                line=method_line.display_name,
                pay_acc=payment_account.display_name,
            )
        elif not payment_account:
            warning = _(
                "Mollie payment method line '%(line)s' on journal '%(journal)s' (company '%(company)s') "
                "has no Outstanding Receipts Account set, while the journal Default Account is '%(def_acc)s'. "
                "Set the method line's account to '%(def_acc)s' so Mollie payments post cleanly and reach 'paid'.",
                line=method_line.display_name,
                journal=journal.display_name,
                company=provider.company_id.display_name,
                def_acc=default_account.display_name,
            )
        elif default_account != payment_account:
            warning = _(
                "Account mismatch on Mollie journal '%(journal)s' (company '%(company)s'): "
                "journal Default Account is '%(def_acc)s' but Mollie method line '%(line)s' Outstanding Account is '%(pay_acc)s'. "
                "Invoices paid through Mollie will remain 'in_payment' instead of 'paid' until both point to the same account.",
                journal=journal.display_name,
                company=provider.company_id.display_name,
                def_acc=default_account.display_name,
                line=method_line.display_name,
                pay_acc=payment_account.display_name,
            )

        if warning and log_warning:
            _logger.warning("⚠️ [Mollie Setup Check] %s", warning)

        return {
            'ok': not bool(warning),
            'warning': warning,
            'journal': journal,
            'method_line': method_line,
            'default_account': default_account,
            'payment_account': payment_account,
        }
