# -*- coding: utf-8 -*-


def migrate(cr, version):
    """
    Upgrade to 18.0.8.0.0:
    Backfill mollie_charge_finished = TRUE on already-posted accepted renewal invoices.
    Performs no charges, no emails, no status changes, and keeps the new renewal flow switch OFF.
    """
    if not version:
        return
    cr.execute(
        """
        UPDATE account_move
        SET mollie_charge_finished = TRUE
        WHERE state = 'posted'
          AND mollie_charge_state = 'accepted'
          AND COALESCE(mollie_charge_finished, FALSE) = FALSE
        """
    )
