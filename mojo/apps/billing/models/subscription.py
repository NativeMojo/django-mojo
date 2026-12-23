from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, OuterRef, Subquery

from mojo.models import MojoModel
from .invoice_line import InvoiceLine
from .revisioned import MONEY, Revisioned, new_uuid

STATES = [("pending", "Pending"), ("active", "Active"), ("ended", "Ended")]


class Subscription(Revisioned, MojoModel):
    """A plan an account has. Each period is billed once, as one invoice line.

    `ends_on` is the first day without service. `period_start` and `period_end` are
    the last period billed. `bills_on` is the day the next one is billed, and only
    services.ledger writes it. `pending` with a period is a sign-up that is not paid
    yet. Without one it starts on a later day.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    plan = models.ForeignKey("billing.Plan", on_delete=models.PROTECT, related_name="+")
    quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    # An agreed price, in place of the plan's.
    custom_unit_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    state = models.CharField(max_length=8, choices=STATES, default="pending", db_index=True)
    starts_on = models.DateField()
    ends_on = models.DateField(null=True, blank=True)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    bills_on = models.DateField(null=True, blank=True, db_index=True)
    reference = models.CharField(max_length=128, blank=True, default="", db_index=True)
    detail = models.JSONField(blank=True, default=dict)

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["cancel", "undo_cancel"]
        SEARCH_FIELDS = ["reference", "account__name"]
        JSON_REPLACE_FIELDS = ["detail"]
        NO_SAVE_FIELDS = [
            "modified", "revision", "account", "plan", "quantity", "state", "starts_on", "ends_on",
            "period_start", "period_end", "bills_on", "lines"]
        GRAPHS = {
            "basic": {
                "fields": ["id", "uuid", "revision", "account_id", "plan_id", "quantity", "state",
                           "reference"],
                "extra": [("shown_status", "status")]},
            "list": {
                "fields": ["id", "uuid", "revision", "created", "account_id", "plan_id", "quantity",
                           "state", "reference", "custom_unit_amount", "starts_on", "period_start",
                           "period_end", "bills_on", "ends_on"],
                "extra": [("shown_status", "status"), ("price_today", "unit_amount"),
                          ("account_currency", "currency")],
                "graphs": {"account": "basic", "plan": "basic"}},
            "default": {
                "fields": ["id", "uuid", "revision", "created", "modified", "account_id", "plan_id",
                           "quantity", "state", "reference", "custom_unit_amount", "starts_on",
                           "period_start", "period_end", "bills_on", "ends_on", "detail"],
                "extra": [("shown_status", "status"), ("price_today", "unit_amount"),
                          ("account_currency", "currency"), ("signup_invoice", "pay_invoice")],
                "graphs": {"account": "basic", "plan": "basic"}},
            "customer": {
                "fields": ["uuid", "revision", "quantity", "reference", "starts_on", "period_start",
                           "period_end", "bills_on", "ends_on"],
                "extra": [("shown_status", "status"), ("price_today", "unit_amount"),
                          ("account_currency", "currency"), ("signup_invoice", "pay_invoice")],
                "graphs": {"plan": "customer"}},
        }

    @classmethod
    def for_list(cls, rows):
        """With all that the graphs read, so that a list takes no query per row."""
        lines = InvoiceLine.objects.filter(
            subscription=OuterRef("pk"), is_void=False, invoice__state="issued")
        # The balance is only covered when all of it is on its way, as in Invoice.shown_status.
        unpaid = lines.filter(invoice__balance_amount__gt=F("invoice__pending_amount"))
        return rows.select_related("plan", "account__issuer").prefetch_related("plan__prices").annotate(
            unpaid_since=Subquery(unpaid.order_by("invoice__due_on").values("invoice__due_on")[:1]),
            invoice_uuid=Subquery(lines.values("invoice__uuid")[:1]))

    def _found(self, name):
        if name in self.__dict__:
            return self.__dict__[name]
        return getattr(self.for_list(Subscription.objects.filter(pk=self.pk)).get(), name)

    def unbilled_from(self):
        """The first day that is not billed."""
        return self.period_end or self.starts_on

    def is_unpaid_signup(self):
        return self.state == "pending" and self.period_start is not None

    def end_data(self):
        """What an event says about when it ends."""
        return {"subscription": self.pk, "ends_on": self.ends_on and self.ends_on.isoformat()}

    def shown_status(self):
        """The state people see. Sent as `status`, see Invoice.shown_status."""
        due_on = self._found("unpaid_since") if self.state == "active" else None
        return "past_due" if due_on and due_on < self.account.issuer.local_day() else self.state

    def signup_invoice(self):
        """What a sign-up must still pay. Sent as `pay_invoice`."""
        return self._found("invoice_uuid") if self.is_unpaid_signup() else None

    def price_on(self, day):
        """The full price of one, or None."""
        from mojo.apps.billing.services import plans
        if self.custom_unit_amount is not None:
            return self.custom_unit_amount
        return plans.price_on(self.plan, self.account.currency, day)

    def price_today(self):
        return self.price_on(self.account.issuer.local_day())

    def account_currency(self):
        return self.account.currency

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, cls.for_list(queryset))

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import inputs, subscriptions
        account = inputs.account(request, cls)
        data = inputs.only(request.DATA, "account", "idempotency_key", "plan", "quantity",
                           "starts_on", "custom_unit_amount", "pay_first", "reference", "detail")
        key = inputs.request_key(data.pop("idempotency_key", None))
        data.pop("account")
        return subscriptions.subscribe(account, data.pop("plan", None), key=key, request=request, **data)

    def _run(self, call, value, *names):
        from mojo.apps.billing.services import attempts, inputs
        values = inputs.action(value, *names)
        attempts.run(lambda: call(self, request=self.active_request, **values))
        self.refresh_from_db()

    def on_action_cancel(self, value):
        from mojo.apps.billing.services import subscriptions
        self._run(subscriptions.cancel, value, "reason", "ends_on")

    def on_action_undo_cancel(self, value):
        from mojo.apps.billing.services import subscriptions
        self._run(subscriptions.undo_cancel, value, "reason")
