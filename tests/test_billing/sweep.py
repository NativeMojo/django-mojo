"""Every billing model protects itself the same way."""
from testit import helpers as th

EDITABLE = {
    "IssuerProfile": {"slug", "legal_name", "address", "email", "timezone", "currency",
                      "invoice_prefix", "credit_prefix", "terms_days", "payment_instructions",
                      "is_active"},
    "BillingAccount": {"name", "email", "extra_emails", "billing_address", "terms_days",
                       "po_number", "internal_notes"},
    "Invoice": {"reference", "po_number", "customer_note", "internal_notes",
                "payment_instructions"},
}
READ = {"view_billing", "manage_billing", "record_payments"}
PERMS = {   # who may read, who may write
    "IssuerProfile": ({"view_billing", "manage_billing", "configure_billing"}, {"configure_billing"}),
    "BillingAccount": (READ, {"manage_billing"}),
    "Invoice": (READ, {"manage_billing"}),
    "InvoiceLine": (READ, {"manage_billing"}),
    "Payment": (READ, {"record_payments"}),
    "PaymentAllocation": (READ, {"manage_billing"}),
    "BillingEvent": ({"view_billing", "manage_billing"}, {"manage_billing"}),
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
        view, save = PERMS[name]
        assert set(meta.VIEW_PERMS) == view, f"{name} VIEW_PERMS changed: {meta.VIEW_PERMS}"
        assert set(meta.SAVE_PERMS) == set(meta.CREATE_PERMS) == save, \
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
    from mojo.apps.billing.models import BillingAccount, BillingEvent, Invoice, InvoiceLine, Payment
    private = {"id", "internal_notes", "account", "account_id", "issuer_id", "email", "group", "user"}
    for model in (BillingAccount, Invoice, InvoiceLine):
        assert "customer" in model.RestMeta.GRAPHS, f"{model.__name__} needs a customer graph"
    assert "customer_detail" in Invoice.RestMeta.GRAPHS, "Invoice needs a customer_detail graph"
    for model in _models():
        for graph, spec in model.RestMeta.GRAPHS.items():
            if graph.startswith("customer"):
                shown = set(spec["fields"]) & private
                assert not shown, f"{model.__name__}.{graph} shows customers {shown}"
            nested = spec.get("graphs", {}).get("issuer", "basic")
            assert nested == "basic", f"{model.__name__}.{graph} nests the issuer as {nested}"
    for model in (BillingAccount, Invoice, Payment):
        for graph in ("basic", "list", "default"):
            assert "revision" in model.RestMeta.GRAPHS[graph]["fields"], \
                f"{model.__name__}.{graph} must carry the revision a write has to send back"
    shown = str(BillingEvent.RestMeta.GRAPHS)
    assert "request_key" not in shown and "fingerprint" not in shown, "retry receipts must stay private"
    assert {"request_key", "fingerprint"} <= set(BillingEvent.RestMeta.SENSITIVE_FIELDS), \
        "retry receipts must not be filterable"


@th.django_unit_test("billing lists: 20 rows take as many queries as one")
def test_list_queries(opts):
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext
    from tests.test_billing import _helpers as bt
    w = bt.World(opts, "sweep")
    for _ in range(20):
        account = w.account(issuer=w.new_issuer())
        w.pay(account, 100, w.issued(account))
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
    for path in ("issuer", "account", "invoice", "payment", "event"):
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
