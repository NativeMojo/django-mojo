"""Webhooks from a provider. One only says which record to read again."""
from django.db import transaction
from django.db.models import Q

from mojo.apps import jobs
from mojo.apps.incident import report_event_suppressed
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import (
    BillingProvider, PaymentAttempt, ProviderCustomer, ProviderEvent)
from mojo.apps.billing.services import attempts, funds, methods, providers
from mojo.apps.billing.services.providers.base import WebhookRefused

MAX_BYTES = 256 * 1024
FINISHED = ("done", "ignored")


def _incident(provider, category, details):
    """At most one an hour for each provider. It carries nothing from the request."""
    report_event_suppressed(details, key=provider.pk, category=category, level=6, group=None,
                            fail_open=False, provider=provider.pk)


def receive(uuid, body, headers):
    """Check a webhook and queue it. Anything unsigned is refused and not stored."""
    provider = BillingProvider.objects.filter(uuid=uuid).first()
    if provider is None or not provider.keys_are_set():
        raise BillingError("not_found", "Not found")
    if len(body) > MAX_BYTES:
        raise BillingError("invalid_field", "The body is too large")
    try:
        found = providers.connect(provider).call("verify_webhook", body, headers)
    except WebhookRefused:
        _incident(provider, "billing:webhook_refused", "A payment webhook had a bad signature")
        raise BillingError("invalid_field", "The signature could not be verified")
    ours = (found.account_ref, found.mode) == (provider.account_ref, provider.mode)
    with transaction.atomic():
        event, _ = ProviderEvent.objects.get_or_create(
            provider=provider, event_ref=found.event_ref, defaults={
                "kind": found.kind[:100], "object_kind": found.object_kind[:32],
                "object_ref": found.object_ref or "",
                "status": "received" if ours else "held", "error": "" if ours else "wrong_account"})
        if ours and event.status not in FINISHED:
            jobs.publish("mojo.apps.billing.asyncjobs.handle_event", {"event": event.pk})
    if not ours:
        _incident(provider, "billing:webhook_wrong_account",
                  "A payment webhook was for another account")


def handle(event):
    """Read what the event names. When the provider does not answer, the event
    stays `received` and is tried again."""
    if event.status in FINISHED:
        return
    work = {"payment": _payment, "methods": _methods, "funds": _funds}.get(event.object_kind)
    event.status, event.error = work(event) if work else ("ignored", "")
    event.save()


def _payment(event):
    attempt = PaymentAttempt.objects.filter(
        Q(provider_ref=event.object_ref) | Q(payment__provider_ref=event.object_ref),
        provider=event.provider).first()
    if attempt is None:
        state = providers.connect(event.provider).call("get_payment", event.object_ref)
        if state is not None and not state.reference:
            return "ignored", ""        # not started by billing
        if state is not None:
            attempt = PaymentAttempt.objects.filter(
                provider=event.provider, uuid=state.reference).first()
    if attempt is None:
        _incident(event.provider, "billing:webhook_unknown",
                  "A payment webhook named a payment billing does not know")
        return "held", "not_found"
    attempt = attempts.sync(attempt)
    if attempt._problem or attempt.status == "held":
        report_event_suppressed(
            "A payment webhook needs a person. See the provider events.", key=attempt.pk,
            category="billing:webhook_held", level=6, group=None, attempt=attempt.pk,
            event=event.pk, provider=event.provider_id)
        return "held", attempt._problem or "mismatch"
    return "done", ""


def _customer(event, **match):
    return ProviderCustomer.objects.filter(
        provider=event.provider, provider_ref=event.object_ref, **match).first()


def _methods(event):
    customer = _customer(event, is_guest=False)     # what a guest used is never saved
    if customer is None:
        return "ignored", ""
    methods.sync(customer)
    return "done", ""


def _funds(event):
    customer = _customer(event)
    if customer is None:
        return "ignored", ""
    funds.sync(customer)
    return "done", ""
