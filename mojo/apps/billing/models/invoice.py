from django.db import models
from django.db.models import F, Q

from mojo.apps.account.services import fresh_auth
from mojo.helpers import dates
from mojo.models import MojoModel
from mojo.apps.billing.errors import BillingError
from .revisioned import CURRENCY, MODES, MONEY, Revisioned, new_uuid

STATES = [("draft", "Draft"), ("issued", "Issued"), ("void", "Void")]
AUTOPAY = [("held", "Waits for approval"), ("approved", "Approved"), ("failed", "Failed")]
TAX_STATUSES = [("needed", "Not worked out"), ("ready", "Ready"), ("waiting", "Tax pending"),
                ("held", "Needs a person")]
# What sets the price of a new invoice, and of a preview.
PRICED = ("lines", "discounts", "shipping", "ship_to", "include_pending")
# What one that was sent from another system comes with.
IMPORTED = ("number", "issued_on", "due_on", "lines", "total_amount", "shipping", "ship_to",
            "reference", "po_number", "customer_note", "internal_notes")


class Invoice(Revisioned, MojoModel):
    """A bill. Editable while a draft, fixed once issued.

    services.ledger recomputes `balance_amount` from the allocations.
    `pending_amount` is on its way through a provider and pays nothing yet.
    `written_off_amount` is set by write_off and cannot be rebuilt from them.
    `discounts` and `shipping` are the draft's own copies, so pricing it again
    never depends on a record that changed since.
    `recurring_on` is the billing date of an invoice that subscriptions made.
    `template_version` is the page it was issued with, so it always prints the same.
    `replaces` is the issued invoice whose place a draft takes when it is issued.
    `pay_by` is set while it is the bill of a plan change that starts when it is paid: by
    card, all at once, and before that moment. services.offers ends it.
    `back_url` is where the Back link on its page leads, with `back_label` as its words.
    `is_disputed` while the customer's bank has an open dispute about a payment on it.
    `remind_from` is the day its reminders are counted from, and `remind_on` the day of the
    next one. Without a `remind_from` it never has any. See services.schedule.
    services.taxes writes everything about tax. An empty `tax_status` means that the
    business adds none. `tax_problem` says why a draft waits or is held, and
    `tax_fingerprint` is of the question that was asked. `supplied_on` is the tax date.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    mode = models.CharField(max_length=8, choices=MODES)
    currency = models.CharField(max_length=3, validators=CURRENCY)
    state = models.CharField(max_length=8, choices=STATES, default="draft", db_index=True)
    number = models.CharField(max_length=48, null=True, blank=True)
    subtotal_amount = models.BigIntegerField(default=0, validators=MONEY)
    discount_amount = models.BigIntegerField(default=0, validators=MONEY)
    shipping_amount = models.BigIntegerField(default=0, validators=MONEY)
    tax_amount = models.BigIntegerField(default=0, validators=MONEY)
    total_amount = models.BigIntegerField(default=0, validators=MONEY)
    balance_amount = models.BigIntegerField(default=0, validators=MONEY)
    written_off_amount = models.BigIntegerField(default=0, validators=MONEY)
    credited_amount = models.BigIntegerField(default=0, validators=MONEY)
    pending_amount = models.BigIntegerField(default=0, validators=MONEY)
    discounts = models.JSONField(blank=True, default=list)
    shipping = models.JSONField(blank=True, default=dict)
    ship_to = models.JSONField(blank=True, default=dict)
    issued_on = models.DateField(null=True, blank=True, db_index=True)
    due_on = models.DateField(null=True, blank=True, db_index=True)
    recurring_on = models.DateField(null=True, blank=True, db_index=True)
    pay_by = models.DateTimeField(null=True, blank=True, db_index=True)
    autopay_state = models.CharField(max_length=8, choices=AUTOPAY, blank=True, default="")
    replaces = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT,
                                 related_name="+")
    reference = models.CharField(max_length=128, blank=True, default="", db_index=True)
    po_number = models.CharField(max_length=64, blank=True, default="")
    bill_to = models.JSONField(blank=True, default=dict)
    issued_by_profile = models.JSONField(blank=True, default=dict)
    customer_note = models.TextField(blank=True, default="")
    internal_notes = models.TextField(blank=True, default="")
    payment_instructions = models.TextField(blank=True, default="")
    back_url = models.CharField(max_length=2000, blank=True, default="")
    back_label = models.CharField(max_length=40, blank=True, default="")
    template_version = models.PositiveSmallIntegerField(default=1)
    remind_from = models.DateField(null=True, blank=True)
    remind_on = models.DateField(null=True, blank=True, db_index=True)
    is_disputed = models.BooleanField(default=False, db_index=True)
    supplied_on = models.DateField(null=True, blank=True)
    tax_status = models.CharField(
        max_length=8, choices=TAX_STATUSES, blank=True, default="", db_index=True)
    tax_problem = models.CharField(max_length=24, blank=True, default="")
    tax_warning = models.BooleanField(default=False, db_index=True)
    tax_provider = models.CharField(max_length=32, blank=True, default="")
    tax_fingerprint = models.CharField(max_length=64, blank=True, default="")
    tax_tried_at = models.DateTimeField(null=True, blank=True)
    tax_facts = models.JSONField(blank=True, default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["issuer", "mode", "number"],
                condition=Q(number__isnull=False), name="billing_invoice_number"),
            models.CheckConstraint(
                condition=Q(balance_amount__gte=0, written_off_amount__gte=0,
                            credited_amount__gte=0,
                            total_amount__gte=F("balance_amount") + F("written_off_amount")
                            + F("credited_amount")),
                name="billing_invoice_balance"),
            models.CheckConstraint(
                condition=Q(state="issued") | Q(balance_amount=0, written_off_amount=0,
                                                credited_amount=0),
                name="billing_invoice_only_issued_owes"),
            models.CheckConstraint(
                condition=~Q(state="issued") | Q(number__isnull=False),
                name="billing_invoice_issued_number"),
            models.CheckConstraint(
                condition=Q(discount_amount__gte=0, shipping_amount__gte=0, tax_amount__gte=0,
                            total_amount=F("subtotal_amount") - F("discount_amount")
                            + F("shipping_amount") + F("tax_amount")),
                name="billing_invoice_total"),
            models.CheckConstraint(
                condition=~Q(state="issued") | Q(tax_status__in=("", "ready")),
                name="billing_invoice_tax_ready"),
        ]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        REFUND_PERMS = ["refund_payments"]      # `credit_refund` needs this one too
        GOODWILL_PERMS = ["record_payments"]    # and `issue` with `waive` this one
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = [
            "issue", "void", "undo_import", "use_credit", "write_off", "credit", "credit_refund",
            "add_line", "remove_line", "add_discount", "remove_discount", "set_shipping", "rebill",
            "replace", "create_link",
            "revoke_links", "send", "use_transfer", "calculate_tax"]
        SEARCH_FIELDS = ["number", "reference", "po_number", "account__name"]
        NO_SAVE_FIELDS = [
            "modified", "revision", "account", "issuer", "mode", "currency", "state", "number",
            "subtotal_amount", "discount_amount", "shipping_amount", "tax_amount", "total_amount",
            "balance_amount", "written_off_amount", "credited_amount", "pending_amount",
            "supplied_on", "tax_status", "tax_problem", "tax_warning", "tax_provider",
            "tax_fingerprint", "tax_tried_at", "tax_facts",
            "discounts", "shipping",
            "ship_to", "issued_on", "due_on", "recurring_on", "pay_by", "autopay_state", "replaces", "bill_to",
            "issued_by_profile", "back_url", "back_label", "template_version", "remind_from", "remind_on",
            "is_disputed",
            "lines", "allocations", "credit_notes"]
        GRAPHS = {
            "basic": {
                "fields": [
                    "id", "uuid", "revision", "account_id", "issuer_id", "mode", "currency", "state",
                    "number", "subtotal_amount", "discount_amount", "shipping_amount",
                    "tax_amount", "tax_status", "tax_warning",
                    "total_amount", "balance_amount", "written_off_amount", "credited_amount",
                    "pending_amount", "is_disputed",
                    "issued_on", "due_on", "reference", "po_number"],
                "extra": [("shown_status", "status"), ("applied_amount", "paid_amount")]},
            "list": {
                "fields": [
                    "id", "uuid", "revision", "created", "account_id", "issuer_id", "mode", "currency", "state",
                    "number", "subtotal_amount", "discount_amount", "shipping_amount",
                    "tax_amount", "tax_status", "tax_warning",
                    "total_amount", "balance_amount", "written_off_amount", "credited_amount",
                    "pending_amount", "is_disputed",
                    "issued_on", "due_on", "recurring_on", "autopay_state", "replaces_id",
                    "reference", "po_number"],
                "extra": [("shown_status", "status"), ("applied_amount", "paid_amount")],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "uuid", "revision", "created", "modified", "mode", "currency", "state",
                    "number", "subtotal_amount", "discount_amount", "shipping_amount",
                    "tax_amount", "tax_status", "tax_problem", "tax_warning", "tax_provider",
                    "tax_facts", "supplied_on",
                    "total_amount", "balance_amount", "written_off_amount", "credited_amount",
                    "pending_amount", "is_disputed",
                    "issued_on", "due_on", "recurring_on", "pay_by", "autopay_state", "remind_on",
                    "reference", "po_number",
                    "bill_to", "ship_to", "discounts", "shipping", "issued_by_profile",
                    "customer_note", "internal_notes", "payment_instructions"],
                "extra": [("shown_status", "status"), ("applied_amount", "paid_amount"),
                          ("tax_rows", "taxes"), ("first_bill", "replaces"),
                          ("new_bill", "replaced_by"), ("what_changes", "change"), ("rows", "rows"),
                          ("imported_number", "imported_number")],
                "graphs": {"account": "basic", "issuer": "basic", "lines": "default",
                           "allocations": "default", "credit_notes": "basic"}},
            "customer": {
                "fields": ["uuid", "number", "mode", "currency", "tax_amount", "total_amount",
                           "balance_amount", "issued_on", "due_on", "revision"],
                "extra": [("customer_status", "status"), ("is_held", "needs_approval"),
                          ("charge_day", "charge_on")]},
            "customer_detail": {
                "fields": ["uuid", "number", "mode", "currency", "tax_amount", "total_amount",
                           "balance_amount", "issued_on", "due_on", "revision",
                           "subtotal_amount", "discount_amount", "shipping_amount",
                           "credited_amount", "po_number", "reference", "bill_to", "ship_to",
                           "customer_note", "payment_instructions", "is_disputed", "pay_by"],
                "extra": [("customer_status", "status"), ("applied_amount", "paid_amount"),
                          ("issued_by_profile", "issuer"), ("customer_payments", "payments"),
                          ("sent_back", "refunds"), ("waiting_transfer", "transfer"),
                          ("shipping_label", "shipping_name"),
                          ("tax_rows", "taxes"), ("tax_words", "tax_notes"),
                          ("payable_online", "can_pay_online"), ("ways_to_pay", "pay_with"),
                          ("account_uuid", "account"), ("first_page", "replaces"),
                          ("new_page", "replaced_by"),
                          ("is_held", "needs_approval"), ("charge_day", "charge_on"),
                          ("rows", "lines")],
                "graphs": {"credit_notes": "customer"}},
        }

    def applied_amount(self):
        """Money received, from payments and credit. Sent as `paid_amount`."""
        if self.state != "issued":
            return 0
        return (self.total_amount - self.balance_amount - self.written_off_amount
                - self.credited_amount)

    def shown_status(self):
        """The state people see. Sent as `status`. Never add an attribute named
        `status` or `paid_amount`: a list request that filters on it would be a 500."""
        if self.state != "issued":
            return self.state
        if self.total_amount and self.credited_amount == self.total_amount:
            return "credited"
        if not self.balance_amount:
            return "written_off" if self.written_off_amount else "paid"
        if self.pending_amount >= self.balance_amount:
            return "processing"
        if self.due_on < dates.get_local_time(self.issued_by_profile["timezone"]).date():
            return "overdue"
        return "part_paid" if self.applied_amount() else "open"

    def customer_status(self):
        status = self.shown_status()
        return "closed" if status == "written_off" else status

    def account_uuid(self):
        return self.account.uuid

    def is_held(self):
        """Autopay waits until the customer approves it. Sent as `needs_approval`."""
        return self.autopay_state == "held" and self.balance_amount > 0

    def charge_day(self):
        """When autopay charges it, or None. Sent as `charge_on`. A list sets
        `_charge_day`, so that it takes no query per row."""
        from mojo.apps.billing.services import autopay
        day = self._charge_day if hasattr(self, "_charge_day") else autopay.will_charge(self)
        return day and day.isoformat()

    def payment_on_its_way(self):
        """A payment is at the bank, waits for a person to look at it, or autopay has
        started one that has no result yet."""
        from mojo.apps.billing.models import PaymentAttempt
        return bool(self.balance_amount and (
            self.pending_amount or PaymentAttempt.objects.filter(
                PaymentAttempt.WAITS_FOR_RESULT, invoice=self).exists()))

    def page_status(self):
        """The status on the bill itself and on its page, which offers no payment
        while one is on its way."""
        return "processing" if self.payment_on_its_way() else self.customer_status()

    def ways_to_pay(self, own_page=False):
        """What can pay the balance online now: `card`, `bank_debit` and `bank_transfer`.
        Sent as `pay_with`."""
        from mojo.apps.billing.services import attempts, providers
        if (self.state != "issued" or not self.balance_amount or self.payment_on_its_way()
                or not providers.can(self.account, "start_payment", own_page)):
            return []
        return attempts.allowed(self, self.balance_amount)

    def payable_online(self, own_page=False):
        return bool(self.ways_to_pay(own_page))

    def imported_number(self):
        """The number it came in with from another system, or None. It keeps that when the
        import is undone and `number` is empty."""
        from mojo.apps.billing.models import BillingEvent
        event = BillingEvent.objects.filter(invoice=self, kind="invoice.imported").first()
        return event and event.data["number"]

    def first_bill(self, ref="id"):
        """The invoice this one replaces, or will when it is issued. Sent as `replaces`."""
        return self.replaces and {ref: getattr(self.replaces, ref), "number": self.replaces.number}

    def new_bill(self, ref="id"):
        """The issued invoice that took this one's place. Sent as `replaced_by`."""
        found = Invoice.objects.filter(
            replaces=self, number__isnull=False).first() if self.credited_amount else None
        return found and {ref: getattr(found, ref), "number": found.number}

    def first_page(self):
        return self.first_bill("uuid")

    def new_page(self):
        return self.new_bill("uuid")

    def what_changes(self):
        """What issuing a draft that replaces an invoice would do. Sent as `change`."""
        from mojo.apps.billing.services import replacements
        if not self.replaces_id or self.state != "draft":
            return None
        return replacements.outcome(self)

    def rows(self):
        """Its lines as people read them. Sent to customers as `lines`."""
        from mojo.apps.billing.services import bill_lines
        return bill_lines.groups(bill_lines.of(self))

    def tax_rows(self):
        """The tax of each name and percent. Sent as `taxes`."""
        from mojo.apps.billing.services import taxes
        return taxes.summary(self.lines.all())

    def tax_words(self):
        """What the law wants printed. Sent as `tax_notes`."""
        return self.tax_facts.get("notes", [])

    def shipping_label(self):
        return self.shipping.get("name", "")

    def customer_payments(self):
        """What each payment still covers here. A returned one drops off."""
        from mojo.apps.billing.services import ledger
        rows = {}
        for row in self.allocations.select_related("payment"):
            rows.setdefault(row.payment, []).append(row.amount)
        paid = [(payment, sum(amounts)) for payment, amounts in rows.items()]
        return [{"uuid": p.uuid, "status": p.state, "amount": net, "currency": p.currency,
                 "method_kind": p.method_kind, "paid_with": p.paid_with, "brand": p.brand,
                 "last4": p.last4, "received_on": p.received_on.isoformat()}
                for p, net in sorted(paid, key=lambda x: (x[0].received_on, x[0].pk)) if net > 0]

    def sent_back(self):
        """Refunds that were made with a credit note of this invoice, and others of the online
        payments that were started for it. Sent as `refunds`."""
        from mojo.apps.billing.models import Refund
        return [{"amount": row.amount, "currency": row.currency, "status": row.status,
                 "created": row.created.isoformat()}
                for row in Refund.objects.filter(
                    Q(credit_refund__invoice=self)
                    | Q(credit_refund=None, payment__attempt__invoice=self)).order_by("pk")]

    def waiting_transfer(self):
        """The bank transfer it waits for, or None. Sent as `transfer`."""
        from mojo.apps.billing.models import PaymentAttempt
        attempt = PaymentAttempt.objects.select_related("account__issuer").filter(
            PaymentAttempt.WAITS_FOR_TRANSFER, invoice=self).first()
        return attempt and attempt.waiting_transfer()

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        # A whole invoice is opened one at a time, so that staff can see who did.
        if request.DATA.get("graph", "list") not in ("list", "basic", "customer"):
            request.DATA["graph"] = "list"
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    @classmethod
    def on_rest_handle_get(cls, request, instance):
        """One invoice, opened by staff. A list, an edit and an action do not come here."""
        from mojo.apps.billing.services import views
        answer = super().on_rest_handle_get(request, instance)
        views.record(instance, request, way="staff",
                     refresh=request.DATA.get_typed("refresh", False, bool))
        return answer

    def on_rest_save_and_respond(self, request):
        """The reply shows the invoice. A save that changes nothing and working out the tax are
        not in the history, so they are views."""
        from mojo.apps.billing.services import views
        revision, asked = self.revision, set(self.RestMeta.POST_SAVE_ACTIONS) & set(request.DATA)
        answer = super().on_rest_save_and_respond(request)
        if asked == {"calculate_tax"} or (not asked and self.revision == revision):
            views.record(self, request, way="staff", refresh=True)
        return answer

    def on_rest_pre_save(self, changed_fields, created):
        if changed_fields and self.state != "draft":
            raise BillingError("wrong_state", "An issued invoice cannot be edited")

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import inputs, invoices, taxes
        account = inputs.account(request, cls)
        data = inputs.only(request.DATA, "account", "idempotency_key", "reference", "po_number",
                           "due_on", "supplied_on", "customer_note", "internal_notes", "payment_instructions",
                           *PRICED)
        key = inputs.request_key(data.pop("idempotency_key", None))
        data.pop("account")
        return taxes.prepare(invoices.create_invoice(account, key=key, request=request, **data))

    def _run(self, call, value, *names):
        from mojo.apps.billing.services import attempts, inputs, taxes
        values = inputs.action(value, *names)
        attempts.run(lambda: call(self, request=self.active_request, **values))
        taxes.prepare(self)
        self.refresh_from_db()

    def _ask(self, kind, value, *names):
        """Run a call that a second person may have to approve first."""
        from mojo.apps.billing.services import approvals, attempts, inputs
        values = inputs.action(value, *names)
        attempts.run(lambda: approvals.run_or_ask(self.active_request, kind, self, **values))
        self.refresh_from_db()

    def on_action_issue(self, value):
        if isinstance(value, dict) and value.get("waive"):      # as for other goodwill
            self.rest_check_permission_or_raise(self.active_request, "GOODWILL_PERMS", self)
            fresh_auth.require_fresh(self.active_request, 900)
        self._ask("invoice_issue", value, "due_on", "waive", "reason")

    def on_action_credit(self, value):
        self._ask("credit_note", value, "reason", "lines", "customer_note")

    def on_action_credit_refund(self, value):
        """Credit it and send the money back. The answer is the new record, not this invoice."""
        from mojo.apps.billing.services import approvals, attempts, inputs
        self.rest_check_permission_or_raise(self.active_request, "REFUND_PERMS", self)
        fresh_auth.require_fresh(self.active_request, 900)
        values = inputs.action(value, "reason", "lines", "customer_note", "wait")
        row = attempts.run(lambda: approvals.run_or_ask(
            self.active_request, "credit_refund", self, **values))
        return {"status": True, "data": row.to_dict("default")}

    def on_action_add_line(self, value):
        from mojo.apps.billing.services import drafts
        self._run(drafts.add_line, value, "kind", "description", "quantity", "unit_amount",
                  "tax_category", "accounting_code", "detail", "reason")

    def on_action_remove_line(self, value):
        from mojo.apps.billing.services import drafts
        self._run(drafts.remove_line, value, "line")

    def on_action_add_discount(self, value):
        from mojo.apps.billing.services import drafts
        self._run(drafts.add_discount, value, "name", "percent_bps", "fixed_amount", "covers",
                  "reason")

    def on_action_remove_discount(self, value):
        from mojo.apps.billing.services import drafts
        self._run(drafts.remove_discount, value, "discount")

    def on_action_set_shipping(self, value):
        from mojo.apps.billing.services import drafts
        if isinstance(value, dict) and "option" not in value:
            raise BillingError("invalid_field", "option is required. Send null for no shipping.")
        self._run(drafts.set_shipping, value, "option", "weight", "amount", "ship_to")

    def on_action_void(self, value):
        from mojo.apps.billing.services import invoices
        self._run(invoices.void, value, "reason")

    def on_action_undo_import(self, value):
        from mojo.apps.billing.services import invoices
        self._run(invoices.undo_import, value, "reason")

    def on_action_rebill(self, value):
        """The answer is the new draft, not this invoice."""
        from mojo.apps.billing.services import inputs, recurring, taxes
        draft = taxes.prepare(
            recurring.rebill(self, request=self.active_request, **inputs.action(value)))
        return {"status": True, "data": draft.to_dict("default")}

    def on_action_replace(self, value):
        """The answer is the draft of the updated invoice, not this one."""
        from mojo.apps.billing.services import inputs, replacements, taxes
        draft = taxes.prepare(replacements.start(
            self, request=self.active_request, **inputs.action(value, "ship_to", "shipping")))
        return {"status": True, "data": draft.to_dict("default")}

    def on_action_write_off(self, value):
        from mojo.apps.billing.services import invoices
        self._run(invoices.write_off, value, "reason")

    def on_action_use_credit(self, value):
        from mojo.apps.billing.services import payments
        self._run(payments.use_credit, value, "amount")

    def on_action_use_transfer(self, value):
        """Pay it with a bank transfer that arrived and that no payment took."""
        from mojo.apps.billing.services import funds
        self._run(funds.use_transfer, value)

    def on_action_create_link(self, value):
        """The answer is the link's address. It cannot be shown again."""
        from mojo.apps.billing.services import inputs, links
        link, url = links.create(self, request=self.active_request, **inputs.action(value))
        return {"status": True, "data": {"url": url, "expires_at": link.expires_at}}

    def on_action_revoke_links(self, value):
        from mojo.apps.billing.services import links
        self._run(links.revoke, value)

    def on_action_calculate_tax(self, value):
        """Try again, also when the draft is held."""
        from mojo.apps.billing.services import taxes
        if self.state != "draft":
            raise BillingError("wrong_state", "The tax of an issued invoice is final")
        taxes.prepare(self, must=True)
        self.refresh_from_db()

    def on_action_send(self, value):
        """Email it again. A job sends it."""
        from mojo.apps.billing.services import notices
        self._run(notices.send_invoice, value)
