"""Every billing model protects itself the same way."""
from testit import helpers as th

EDITABLE = {
    "IssuerProfile": {"slug", "legal_name", "address", "email", "timezone", "currency",
                      "invoice_prefix", "credit_prefix", "terms_days", "payment_instructions",
                      "logo_url", "brand_color", "footer",
                      "second_approval_amount", "return_origins", "auto_issue_days",
                      "customer_can_cancel", "customer_can_change", "upgrade_when", "change_timing", "reminder_days",
                      "renewal_notice_days", "customer_url", "card_max_amount", "bank_debit_max_amount",
                      "bank_transfer_min_amount", "bank_hold_days", "transfer_wait_days", "tax_provider",
                      "tax_rates", "default_tax_category", "tax_ids", "ships_from", "reverse_charge_note",
                      "tax_exchange_rates", "is_active"},
    "BillingProvider": {"is_active"},
    "BillingAccount": {"name", "email", "extra_emails", "billing_address", "shipping_address",
                       "terms_days", "po_number", "internal_notes", "tax_number"},
    "ShippingOption": {"slug", "name", "speed", "description", "currency", "rule", "amount",
                       "unit_amount", "free_over_amount", "min_days", "max_days", "regions",
                       "tax_category", "accounting_code", "is_active"},
    "Plan": {"slug", "name", "description", "tax_category", "accounting_code", "customer_can_choose", "is_active"},
    "Subscription": {"reference", "detail"},
    "Invoice": {"reference", "po_number", "customer_note", "internal_notes",
                "payment_instructions"},
    "AccountingConnection": {"starts_on", "is_active"},
    "TaxExemption": {"reason", "certificate_number", "certificate_file", "starts_on",
                     "expires_on", "is_active"},
}
READ = {"view_billing", "manage_billing", "record_payments"}
OFFICE = {"view_billing", "manage_billing"}
MONEY = READ | {"refund_payments"}
SETUP = OFFICE | {"configure_billing"}
PERMS = {   # who may read, who may write, and who may create when that differs
    "IssuerProfile": (SETUP, {"configure_billing"}),
    "BillingProvider": (SETUP, {"configure_billing"}),
    "ProviderEvent": (SETUP, {"configure_billing"}),
    "PaymentAttempt": (READ, {"manage_billing"}),
    "PaymentMethod": (READ, {"manage_billing"}),
    "BillingAccount": (READ, {"manage_billing"}),
    "Invoice": (READ, {"manage_billing"}),
    "InvoiceLine": (READ, {"manage_billing"}),
    "Payment": (MONEY, {"record_payments", "refund_payments"}, {"record_payments"}),
    "PaymentAllocation": (READ, {"manage_billing"}),
    "Refund": (MONEY, {"refund_payments"}),
    "CreditRefund": (OFFICE | {"refund_payments"}, {"manage_billing", "refund_payments"}, {"manage_billing"}),
    "Dispute": (MONEY, {"record_payments"}),
    "Payout": (OFFICE, {"manage_billing"}),
    "PayoutItem": (OFFICE, {"manage_billing"}),
    "Discount": (OFFICE, {"manage_billing"}),
    "PendingItem": (OFFICE, {"manage_billing"}),
    "ShippingOption": (OFFICE, {"manage_billing"}),
    "Plan": (OFFICE, {"manage_billing"}),
    "PlanPrice": (OFFICE, {"manage_billing"}),
    "Subscription": (OFFICE, {"manage_billing"}),
    "SubscriptionChange": (OFFICE, {"manage_billing"}),
    "SubscriptionChangeItem": (OFFICE, {"manage_billing"}),
    "CreditNote": (OFFICE, {"manage_billing"}),
    "CreditNoteLine": (OFFICE, {"manage_billing"}),
    "ApprovalRequest": (MONEY | {"approve_money"}, {"approve_money"}),
    "BillingEvent": (OFFICE, {"manage_billing"}),
    "Notice": (OFFICE, {"manage_billing"}),
    "InvoiceView": (OFFICE, {"manage_billing"}),
    "AccountingConnection": (SETUP, {"configure_billing"}),
    "AccountingLink": (OFFICE, {"manage_billing"}),
    "TaxExemption": (OFFICE, {"manage_billing"}),
    "TaxRecord": (OFFICE, {"manage_billing"}),
}


def _models():
    from django.apps import apps
    return [m for m in apps.get_app_config("billing").get_models() if hasattr(m, "RestMeta")]


@th.django_unit_test("billing models: permissions, delete, batch and AI access")
def test_restmeta_is_closed(opts):
    found = {model.__name__ for model in _models()}
    assert found == set(PERMS), f"a billing model is missing from this test's lists: {found ^ set(PERMS)}"
    for model in _models():
        meta, name = model.RestMeta, model.__name__
        view, save, create = (*PERMS[name], PERMS[name][1])[:3]
        assert set(meta.VIEW_PERMS) == view, f"{name} VIEW_PERMS changed: {meta.VIEW_PERMS}"
        assert (set(meta.SAVE_PERMS), set(meta.CREATE_PERMS)) == (save, create), \
            f"{name} write permissions changed: {meta.SAVE_PERMS} {meta.CREATE_PERMS}"
        assert save <= view, f"{name}: people must read what they can write"
        assert meta.DENY_AI is True, f"{name} must stay out of the assistant"
        assert meta.CAN_DELETE is False, f"{name} must not be deletable"
        assert not getattr(meta, "CAN_BATCH", False), f"{name} must not take batches"
        assert not getattr(meta, "LOG_CHANGES", False), f"{name} must not copy field values to the log"
        assert getattr(meta, "SEARCH_FIELDS", None), f"{name} must name its search fields"
        assert not [f for f in meta.SEARCH_FIELDS if "note" in f], f"{name} must not search notes"
        for field in ("internal_notes", "customer_note"):
            for graph in ("basic", "list"):
                assert field not in meta.GRAPHS.get(graph, {}).get("fields", []), \
                    f"{name}.{graph} is the export, so it must not carry {field}"


@th.django_unit_test("billing models: every field is blocked or on the editable list")
def test_no_field_is_editable_by_accident(opts):
    from mojo.models.rest import DEFAULT_NO_SAVE_FIELDS
    for model in _models():
        meta, name = model.RestMeta, model.__name__
        blocked = set(meta.NO_SAVE_FIELDS) | set(DEFAULT_NO_SAVE_FIELDS)
        names = {f.name for f in model._meta.get_fields() if not (f.is_relation and f.hidden)}
        editable = names - blocked
        assert editable == EDITABLE.get(name, set()), \
            f"{name}: editable fields are {sorted(editable)}, expected {sorted(EDITABLE.get(name, set()))}"
        actions = set(meta.POST_SAVE_ACTIONS)
        assert not actions & blocked, f"{name}: a blocked name would skip its action: {actions & blocked}"
        for action in actions:
            assert hasattr(model, f"on_action_{action}"), f"{name} has no handler for {action}"


@th.django_unit_test("billing graphs: what customers see, and no nested issuer details")
def test_graphs(opts):
    from mojo.apps.billing.models import (
        ApprovalRequest, BillingAccount, BillingEvent, CreditNote, Invoice, InvoiceLine,
        PaymentAttempt, PaymentMethod, Plan, Subscription, SubscriptionChange)
    private = {"id", "internal_notes", "reason", "discounts", "shipping", "account", "account_id", "issuer_id", "email", "group", "user",
               "provider", "provider_id", "provider_ref", "accounting_code",
               "tax_provider", "tax_status", "tax_problem", "tax_warning", "tax_facts", "tax_fingerprint",
               "tax_tried_at", "tax_part", "tax_line_ref", "zero_tax_reason", "tax_category"}
    for model in (BillingAccount, Invoice, CreditNote, PaymentAttempt, PaymentMethod, Plan, Subscription,
                  SubscriptionChange):
        assert "customer" in model.RestMeta.GRAPHS, f"{model.__name__} needs a customer graph"
    assert "customer_detail" in Invoice.RestMeta.GRAPHS, "Invoice needs a customer_detail graph"
    assert "customer" not in InvoiceLine.RestMeta.GRAPHS, "customers get rows of lines, see services.bill_lines"
    for model in _models():
        for graph, spec in model.RestMeta.GRAPHS.items():
            if graph.startswith("customer"):
                shown = set(spec["fields"]) & private
                assert not shown, f"{model.__name__}.{graph} shows customers {shown}"
            nested = spec.get("graphs", {}).get("issuer", "basic")
            assert nested == "basic", f"{model.__name__}.{graph} nests the issuer as {nested}"
    for model in [m for m in _models() if any(f.name == "revision" for f in m._meta.fields)]:
        # The issuer's basic graph is what other records nest. Nobody edits from it.
        for graph in ("list", "default") if model.__name__ == "IssuerProfile" else ("basic", "list", "default"):
            assert "revision" in model.RestMeta.GRAPHS[graph]["fields"], \
                f"{model.__name__}.{graph} must carry the revision a write has to send back"
    for model in (BillingEvent, ApprovalRequest):
        shown = str(model.RestMeta.GRAPHS)
        assert "request_key" not in shown and "fingerprint" not in shown, "retry receipts must stay private"
        assert {"request_key", "fingerprint"} <= set(model.RestMeta.SENSITIVE_FIELDS), \
            "retry receipts must not be filterable"


@th.django_unit_test("billing lists: 20 rows take as many queries as one")
def test_list_queries(opts):
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.models import (
        AccountingLink, ApprovalRequest, BillingEvent, BillingProvider, CreditRefund, Dispute, InvoiceView, Notice,
        PaymentAttempt, PaymentMethod, Payout, PayoutItem, ProviderEvent, Refund, ShippingOption, TaxExemption, TaxRecord)
    from mojo.apps.billing.services import credits, discounts, pending, plan_changes
    from mojo.helpers import dates
    from tests.test_billing import _helpers as bt
    w = bt.World(opts, "sweep")
    for _ in range(20):
        account = w.account(issuer=w.new_issuer())
        bill = w.issued(account)
        paid = w.pay(account, 100, bill)
        note = credits.credit(bill, "x")
        discounts.add_discount(account, name="x", percent_bps=1, reason="x")
        pending.add_pending(account, "x", 5, reason="x")
        ShippingOption.objects.create(issuer=account.issuer, slug="x", name="x", currency="USD")
        for state in ({}, {"pay_first": True}):
            row = w.subscribe(account, w.plan(issuer=account.issuer), **state)
        waits = w.subscribe(account, row.plan)
        plan_changes.start(account, [{"subscription": waits.pk, "quantity": 2}], when="next_period", key=bt.new_key())
        person = w.user()
        ApprovalRequest.objects.create(issuer=account.issuer, account=account, invoice=bill, kind="goodwill",
                                       expires_at=dates.utcnow(), requested_by=person, decided_by=person)
        BillingEvent.objects.filter(account=account).update(user=person)
        Notice.objects.create(account=account, invoice=bill, recipient="ap@example.com",
                              event=BillingEvent.objects.get(invoice=bill, kind="invoice.issued"))
        InvoiceView.objects.create(invoice=bill, way="staff", user=person)
        provider = BillingProvider.objects.create(issuer=account.issuer, kind="fake", mode="test")
        method = PaymentMethod.objects.create(
            account=account, provider=provider, provider_ref=bt.new_key(), kind="card")
        PaymentAttempt.objects.create(
            account=account, invoice=bill, provider=provider, payment_method=method, amount=5,
            currency="USD", status="failed", expires_at=dates.utcnow())
        TaxExemption.objects.create(account=account, region="US-TX", reason="x", starts_on="2026-01-01")
        TaxRecord.objects.create(invoice=bill, provider=provider, part="goods", kind="sale", reference=bt.new_key())
        both = CreditRefund.objects.create(account=account, invoice=bill, currency="USD", reason="x",
                                           state="credited", credit_note=note)
        Refund.objects.create(account=account, payment=paid, amount=5, currency="USD", credit_refund=both)
        Dispute.objects.create(account=account, payment=paid, provider=provider, provider_ref="x", kind="dispute",
                               amount=5, currency="USD")
        payout = Payout.objects.create(provider=provider, provider_ref="x", amount=5, currency="USD",
                                       status="paid", arrives_on=dates.utcnow().date())
        PayoutItem.objects.create(payout=payout, provider_ref="x", kind="payment", payment=paid,
                                  gross_amount=5, fee_amount=0, net_amount=5)
        ProviderEvent.objects.create(provider=provider, event_ref="x", kind="x", object_kind="payment")
        AccountingLink.objects.create(connection=w.books(account.issuer).row,
                                      event=BillingEvent.objects.get(invoice=bill, kind="invoice.issued"))
    headers = w.staff(*bt.STAFF, "configure_billing").headers
    client = Client(HTTP_AUTHORIZATION=headers["Authorization"])

    def count(path, size):
        url = f"/api/billing/{path}?size={size}"
        client.get(url)             # the first request also fills caches
        connection.queries_log.clear()   # a full log (9000 queries) captures nothing
        with CaptureQueriesContext(connection) as queries:
            got = client.get(url).json()
        assert len(got["data"]) == size, f"{url} returned {len(got['data'])} rows"
        return len(queries)
    for path in ("issuer", "account", "invoice", "payment", "event", "discount", "pending_item",
                 "plan", "subscription", "subscription_change", "shipping_option", "credit_note", "approval", "provider", "attempt", "provider_event",
                 "notice", "accounting", "accounting_link", "refund", "credit_refund", "dispute", "payout",
                 "payout_item", "tax_exemption", "tax_record", "invoice_view"):
        one, twenty = count(path, 1), count(path, 20)
        assert one == twenty, f"{path}: 1 row takes {one} queries and 20 rows take {twenty}"
    account = w.account(w.group())
    few, many = w.pay(account, 10, (w.issued(account), 1)), w.pay(
        account, 10, *[(w.issued(account), 1) for _ in range(5)])

    def detail(payment):
        connection.queries_log.clear()   # a full log (9000 queries) captures nothing
        with CaptureQueriesContext(connection) as queries:
            got = client.get(f"/api/billing/payment/{payment.pk}").json()
        return len(queries), len(got["data"]["allocations"])
    detail(few)
    assert (detail(few)[1], detail(many)[1]) == (1, 5), "a payment lists what it covers"
    assert detail(few)[0] == detail(many)[0], "a payment on five invoices takes as many queries as one"
