{
    'name': 'Mollie Subscription Renewals Dashboard & Recurring Payments',
    'version': '18.0.7.6.0',
    'category': 'Payment',
    'author': 'Managemyweb.co',
    'website': 'https://managemyweb.co',
    'maintainer': 'ali@moyeecoffee.com',
    'summary': 'Automated Odoo 18 subscription renewals with Mollie. Includes dashboard, mandate sync, webshop monitoring, backlog dry-run report, and setup checks.',
    'description': """
Mollie Recurring Payments for Odoo 18 Subscriptions.

Key Features:
- **Subscription Renewals Dashboard**: Real-time tracking of upcoming renewals and Mollie payment statuses (Paid, Failed, Pending, etc.).
- **Automated Mandate & Customer Sync**: Automatically fetches and verifies Mollie mandates upon sale order confirmation and via daily cron.
- **Background Recurring Charges**: Cron-driven processing that charges Mollie mandates and creates Odoo invoices automatically.
- **Standard Transaction Accounting**: Posts renewals via payment.transaction on the Mollie journal & Mollie method line, with a read-only journal account setup check.
- **Payment Reversal on Failure & Chargebacks**: Automatically reverses/cancels Odoo payments on failed, canceled, expired, or full chargeback renewals.
- **Webshop Payment Monitoring**: Optional hourly cron (shipped inactive) checking non-subscription Mollie payments for 60 days and creating Finance activities on refunds/chargebacks/non-paid statuses.
- **Backlog Dry-Run Report**: Accounting-Manager-only read-only report inspecting open inbound payments in resumable batches with ID coverage check, DB-wide duplicate ID detection, and CSV exports.
- **Charge Safety**: Prevents charging for churned, paused, or closed subscriptions and blocks non-test API keys outside production.
""",
    'depends': [
        'base', 'contacts', 'sale', 'sale_management',
        'website_sale', 'payment_mollie', 'account_payment', 'sale_subscription', 'marketing_automation', 'account',
    ],
    'data': [
        'security/ir.model.access.csv',

        'views/mollie_dashboard_views.xml',
        'views/mollie_hold_views.xml',             # must load before mollie_menu.xml (menu refs the actions)
        'views/mollie_config_settings_views.xml',  # must load before mollie_menu.xml (menu refs the action)
        'views/mollie_backlog_report_views.xml',   # must load before mollie_menu.xml (menu refs the action)
        'views/mollie_menu.xml',

        'views/res_partner_views.xml',
        'views/sale_order_views.xml',
        'views/payment_provider_views.xml',
        'data/payment_method_data.xml',
        'data/cron_data.xml',
    ],
    'post_init_hook': 'post_init_hook',
    'installable': True,
    'application': True,
    'license': 'LGPL-3',
}
