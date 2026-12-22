"""Tests that talk to a real Stripe sandbox. They need the network, and
its key in the environment as TESTIT_STRIPE_KEY:

    bin/run_tests --agent -t test_billing_stripe_sandbox --extra stripe_sandbox

Put `@th.requires_extra("stripe_sandbox")` on every test and every setup here
as well. `--all` runs each package whatever its own tag says, and must not reach
Stripe.
"""
import os

TESTIT = {
    "requires_apps": ["mojo.apps.billing"],
    "requires_extra": ["stripe_sandbox"],
    # One sandbox, shared by everybody who tests: one call after another.
    "serial": True,
}


def sandbox_key():
    """The key, for a test that makes its own provider. Never print it."""
    from testit import TestitSkip
    key = os.environ.get("TESTIT_STRIPE_KEY")
    if not key:
        raise TestitSkip("set TESTIT_STRIPE_KEY to the key of a Stripe sandbox")
    if not key.startswith("sk_test_"):
        raise RuntimeError("TESTIT_STRIPE_KEY must start with sk_test_. No other key is used here.")
    return key


def connect():
    from mojo.apps.billing.services.stripe_api import StripeApi
    return StripeApi(sandbox_key())
