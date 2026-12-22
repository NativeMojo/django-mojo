"""Charging an account's default payment method, when the customer agreed to it."""


def run(account_id, today):
    """Charge each recurring invoice that is due. Nobody can agree yet, so nothing is."""
