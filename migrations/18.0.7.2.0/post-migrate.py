# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """
    Clean up orphaned noupdate xmlid(s) left behind when cron_mollie_subscription_charges
    and its server action were removed in earlier versions (Issue 10).
    Does NOT touch any accounting entries, journals, or existing payments on 113002.
    """
    if not version:
        return

    cr.execute(
        """
        DELETE FROM ir_model_data
         WHERE module = 'mollie_recurring_payments'
           AND name IN (
               'cron_mollie_subscription_charges',
               'cron_mollie_subscription_charges_ir_actions_server'
           )
        RETURNING name, model, res_id
        """
    )
    removed = cr.fetchall()
    if removed:
        _logger.info("🧹 Removed obsolete Mollie xmlid(s): %s", removed)
