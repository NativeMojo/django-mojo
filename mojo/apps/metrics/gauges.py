"""Gauges that are computed when they are read.

A stored gauge is only as fresh as its last ``set_value``. When the number can
be worked out from the source of truth, the app that owns the data registers a
provider here instead, and ``get_value`` calls it.

This module imports no other app: owners register from ``AppConfig.ready()``.
"""

_PROVIDERS = {}


def register_gauge(slug, fn, account="global"):
    """Compute ``slug`` on ``account`` with ``fn()`` on every read.

    Registering the same slug and account again replaces the provider."""
    _PROVIDERS[(account, slug)] = fn


def get_provider(slug, account="global"):
    return _PROVIDERS.get((account, slug))


def registered_slugs(account="global"):
    return sorted(slug for acct, slug in _PROVIDERS if acct == account)
