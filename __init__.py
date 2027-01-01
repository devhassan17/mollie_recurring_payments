from . import controllers
from . import models


def post_init_hook(env):
    """Backfill mollie_charge_finished=True on already-posted accepted renewal invoices."""
    env.cr.execute(
        """
        UPDATE account_move
        SET mollie_charge_finished = TRUE
        WHERE state = 'posted'
          AND mollie_charge_state = 'accepted'
          AND COALESCE(mollie_charge_finished, FALSE) = FALSE
        """
    )
