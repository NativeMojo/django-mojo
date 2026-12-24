from django.db import models
from django.db.models import Q

from mojo.apps.billing.errors import BillingError
from mojo.models import MojoModel
from .revisioned import CURRENCY, MODES, MONEY, Revisioned, new_uuid


class BillingAccount(Revisioned, MojoModel):
    """Who pays one issuer, in one currency. Owned by one group or one user.

    `credit_amount` is the unused money on the account's payments. Only
    services.ledger writes it. `tax_number` changes the tax only once staff looked it
    up and confirmed it.
    With a `hold_reason` it is on hold, until `hold_until` is over: no reminder goes out and
    nothing is charged by itself.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    group = models.ForeignKey("account.Group", null=True, blank=True,
                              on_delete=models.PROTECT, related_name="+")
    user = models.ForeignKey("account.User", null=True, blank=True,
                             on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=255)
    email = models.EmailField(blank=True, default="")
    extra_emails = models.JSONField(blank=True, default=list)
    billing_address = models.JSONField(blank=True, default=dict)
    shipping_address = models.JSONField(blank=True, default=dict)
    currency = models.CharField(max_length=3, validators=CURRENCY)
    mode = models.CharField(max_length=8, choices=MODES, default="live")
    terms_days = models.PositiveSmallIntegerField(null=True, blank=True)
    po_number = models.CharField(max_length=64, blank=True, default="")
    internal_notes = models.TextField(blank=True, default="")
    credit_amount = models.BigIntegerField(default=0, validators=MONEY)
    tax_number = models.CharField(max_length=32, blank=True, default="")
    tax_number_confirmed = models.BooleanField(default=False)
    hold_reason = models.CharField(max_length=500, blank=True, default="")
    hold_until = models.DateField(null=True, blank=True)
    default_payment_method = models.ForeignKey(
        "billing.PaymentMethod", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(group__isnull=False, user__isnull=True)
                | Q(group__isnull=True, user__isnull=False),
                name="billing_account_one_payer"),
            models.UniqueConstraint(
                fields=["issuer", "group", "mode", "currency"],
                condition=Q(group__isnull=False), name="billing_account_group"),
            models.UniqueConstraint(
                fields=["issuer", "user", "mode", "currency"],
                condition=Q(user__isnull=False), name="billing_account_user"),
            models.CheckConstraint(condition=Q(credit_amount__gte=0), name="billing_account_credit"),
        ]

    class RestMeta:
        GROUP_FIELD = "group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["stop_autopay", "confirm_tax_number", "hold", "release_hold"]
        SEARCH_FIELDS = ["name", "email", "po_number"]
        JSON_REPLACE_FIELDS = ["billing_address", "shipping_address"]
        NO_SAVE_FIELDS = ["modified", "revision", "issuer", "group", "user", "currency", "mode",
                          "credit_amount", "tax_number_confirmed", "hold_reason", "hold_until",
                          "default_payment_method"]
        GRAPHS = {
            "name": {"fields": ["id", "uuid", "name", "mode"]},
            "basic": {"fields": [
                "id", "uuid", "revision", "issuer_id", "group_id", "user_id", "name", "email", "currency",
                "mode", "terms_days", "po_number", "credit_amount"]},
            "list": {"fields": [
                "id", "uuid", "revision", "issuer_id", "group_id", "user_id", "name", "email", "currency",
                "mode", "terms_days", "po_number", "credit_amount", "created", "hold_reason",
                "hold_until"],
                "extra": [("money_unplaced", "unplaced_amount")]},
            "default": {
                "fields": [
                    "id", "uuid", "revision", "created", "modified", "group", "user", "name",
                    "email", "extra_emails", "billing_address", "shipping_address", "currency",
                    "mode", "terms_days",
                    "po_number", "internal_notes", "credit_amount", "tax_number",
                    "tax_number_confirmed", "hold_reason", "hold_until"],
                "extra": [("autopay_terms", "autopay"), ("money_unplaced", "unplaced_amount")],
                "graphs": {"issuer": "basic", "default_payment_method": "default"}},
            "customer": {"fields": ["uuid", "name", "mode", "currency", "credit_amount",
                                    "billing_address", "shipping_address", "tax_number",
                                    "tax_number_confirmed"],
                         "extra": [("group_id", "group"), ("_can", "can"),
                                   ("_exemptions", "tax_exemptions")]},
        }

    def on_rest_pre_save(self, changed_fields, created):
        if "tax_number" in changed_fields:
            self.tax_number_confirmed = False

    def lock_stored(self):
        from mojo.apps.billing.services import ledger
        return ledger.lock_account(self.pk)

    @staticmethod
    def held(day, account=""):
        """What is on hold on this day, for a query. `account` is the path to the account."""
        return ~Q(**{f"{account}hold_reason": ""}) & (
            Q(**{f"{account}hold_until": None}) | Q(**{f"{account}hold_until__gte": day}))

    def is_on_hold(self, day=None):
        return bool(self.hold_reason) and (
            self.hold_until is None or self.hold_until >= (day or self.issuer.local_day()))

    def days_to_pay(self):
        return self.issuer.terms_days if self.terms_days is None else self.terms_days

    def autopay_terms(self):
        """What the customer agreed to, or None. Sent as `autopay`."""
        from mojo.apps.billing.services import autopay
        consent = autopay.find(self)
        return consent and {
            "max_amount": consent.max_amount, "starts_on": consent.starts_on.isoformat()}

    @classmethod
    def on_rest_list_filter(cls, request, queryset):
        """Every row has its `unplaced_amount`. `unplaced=1` keeps those that have some.
        `follow_up=1` keeps those with a bill that is late and has had its last reminder."""
        from mojo.apps.billing.models import ProviderCustomer
        from mojo.apps.billing.services import schedule
        waits = ProviderCustomer.objects.filter(
            account=models.OuterRef("pk"), unplaced_amount__gt=0).values("account").annotate(
            total=models.Sum("unplaced_amount")).values("total")
        rows = super().on_rest_list_filter(request, queryset).annotate(
            unplaced_total=models.Subquery(waits))
        if request.DATA.get_typed("unplaced", False, bool):
            rows = rows.filter(unplaced_total__gt=0)
        if request.DATA.get_typed("follow_up", False, bool):
            rows = rows.filter(pk__in=schedule.over().values("account"))
        return rows

    def money_unplaced(self):
        """Sent by bank transfer and still at the provider, where no payment took it. It is
        not credit. Sent as `unplaced_amount`. A list has read it already."""
        from mojo.apps.billing.models import ProviderCustomer
        if hasattr(self, "unplaced_total"):
            return self.unplaced_total or 0
        return ProviderCustomer.objects.filter(account=self).aggregate(
            total=models.Sum("unplaced_amount"))["total"] or 0

    def on_action_stop_autopay(self, value):
        """For a customer who asked. Only they can turn it on."""
        from mojo.apps.billing.services import autopay, inputs
        values = inputs.action(value, "reason")
        inputs.text(values.get("reason"), "reason")
        autopay.turn_off(self, request=self.active_request, **values)
        self.refresh_from_db()

    def on_action_confirm_tax_number(self, value):
        """Staff looked the number up themselves."""
        from mojo.apps.billing.services import inputs, taxes
        taxes.confirm_number(self, request=self.active_request, **inputs.action(value, "reason"))
        self.refresh_from_db()

    def on_action_hold(self, value):
        """Send no reminder and charge nothing by itself, `until` a day or without an end."""
        from mojo.apps.billing.services import accounts, inputs
        accounts.hold(self, request=self.active_request, **inputs.action(value, "reason", "until"))
        self.refresh_from_db()

    def on_action_release_hold(self, value):
        from mojo.apps.billing.services import accounts, inputs
        accounts.release_hold(self, request=self.active_request, **inputs.action(value, "reason"))
        self.refresh_from_db()

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.account.models import Group, User
        from mojo.apps.billing.services import accounts, inputs
        data = inputs.only(request.DATA, "group", "user", "name", "issuer", "currency", "mode",
                           "email", "extra_emails", "billing_address", "shipping_address",
                           "terms_days", "po_number", "internal_notes", "tax_number")
        group, user = data.pop("group", None), data.pop("user", None)
        if (group is None) == (user is None):
            raise BillingError("invalid_field", "Send a group or a user, not both")
        if group is not None:
            payer = {"group": Group.get_instance_or_404(inputs.pk(group, "group"))}
            cls.rest_check_permission_or_raise(request, "CREATE_PERMS", cls(**payer))
        else:
            # Permission first, so a caller cannot probe which users exist.
            pk = inputs.pk(user, "user")
            cls.rest_check_permission_or_raise(request, "CREATE_PERMS", cls(user_id=pk))
            payer = {"user": User.get_instance_or_404(pk)}
        account, created = accounts.find_or_create(**payer, **data)
        if not created:
            raise BillingError("already_exists", "This payer already has an account")
        return account
