import datetime

import pytz
from django.core.validators import RegexValidator, URLValidator
from django.db import models, transaction

from mojo.apps.account.services import fresh_auth, group_hierarchy
from mojo.helpers import dates
from mojo.models import MojoModel
from mojo.apps.billing.errors import BillingError
from .revisioned import CURRENCY, MONEY, Revisioned

UPGRADES = [("paid", "When it is paid"), ("now", "At once")]
TIMINGS = [("standard", "By the kind of change"), ("next_period", "With the next period")]


def reminder_days():
    return [-3, 0, 7, 14, 30]


class IssuerProfile(Revisioned, MojoModel):
    """A company that sends invoices.

    At or above `second_approval_amount`, someone else must approve. Empty means never.
    The invoices subscriptions make are issued after `auto_issue_days`. Empty means by staff.
    `tax_provider` names a service in services.tax. Empty means that no tax is added.
    A dearer plan that a customer chooses starts when the difference is `paid`, or `now`.
    With `change_timing` as `next_period` every change waits, unless staff ask for now.
    `reminder_days` are days after the due date of a bill, or before it. An empty list sends no
    reminder. A yearly renewal is announced `renewal_notice_days` before. Empty means never.
    `customer_url` is the project's own page, where its customers sign in.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    slug = models.SlugField(max_length=64, unique=True)
    legal_name = models.CharField(max_length=255)
    address = models.JSONField(blank=True, default=dict)
    email = models.EmailField(blank=True, default="")
    timezone = models.CharField(max_length=64, blank=True, default="UTC")
    currency = models.CharField(max_length=3, default="USD", validators=CURRENCY)
    invoice_prefix = models.CharField(max_length=16, blank=True, default="INV-")
    credit_prefix = models.CharField(max_length=16, blank=True, default="CN-")
    terms_days = models.PositiveSmallIntegerField(default=30)
    payment_instructions = models.TextField(blank=True, default="")
    # How its bills look. An invoice keeps its own copy from the day it is issued.
    logo_url = models.URLField(
        max_length=500, blank=True, default="", validators=[URLValidator(schemes=["https"])])
    brand_color = models.CharField(
        max_length=7, blank=True, default="", validators=[RegexValidator(r"^#[0-9a-fA-F]{6}\Z")])
    footer = models.CharField(max_length=1000, blank=True, default="")
    second_approval_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    # Where a customer may be sent back to after paying. Empty means nobody can pay online.
    return_origins = models.JSONField(blank=True, default=list)
    auto_issue_days = models.PositiveSmallIntegerField(null=True, blank=True)
    customer_can_cancel = models.BooleanField(default=False)
    customer_can_change = models.BooleanField(default=False)
    upgrade_when = models.CharField(max_length=8, choices=UPGRADES, default="paid")
    change_timing = models.CharField(max_length=12, choices=TIMINGS, default="standard")
    # Which payments may come this way online, in the bill's currency. An empty maximum is
    # no limit, and 0 never. Without a minimum nobody is offered a bank transfer.
    card_max_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    bank_debit_max_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    bank_transfer_min_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    # How long goods wait after a bank payment, and a bill for a transfer after its due date.
    bank_hold_days = models.PositiveSmallIntegerField(default=5)
    transfer_wait_days = models.PositiveSmallIntegerField(default=14)
    tax_provider = models.CharField(max_length=32, blank=True, default="")
    tax_rates = models.JSONField(blank=True, default=list)      # for `fixed`
    default_tax_category = models.CharField(max_length=64, blank=True, default="")
    tax_ids = models.JSONField(blank=True, default=list)
    # Empty means the head office that the tax service knows.
    ships_from = models.JSONField(blank=True, default=dict)
    reverse_charge_note = models.CharField(
        max_length=255, blank=True, default="Reverse charge: the customer accounts for the tax.")
    tax_exchange_rates = models.JSONField(blank=True, default=list)
    reminder_days = models.JSONField(blank=True, default=reminder_days)
    renewal_notice_days = models.PositiveSmallIntegerField(null=True, blank=True, default=30)
    customer_url = models.CharField(max_length=500, blank=True, default="")
    is_active = models.BooleanField(default=True)

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing", "configure_billing"]
        CREATE_PERMS = ["configure_billing"]
        SAVE_PERMS = ["configure_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["slug", "legal_name"]
        JSON_REPLACE_FIELDS = ["address", "return_origins", "tax_rates", "tax_ids", "ships_from",
                               "tax_exchange_rates", "reminder_days"]
        NO_SAVE_FIELDS = ["revision", "modified"]
        GRAPHS = {
            "basic": {"fields": ["id", "slug", "legal_name"]},
            "list": {"fields": ["id", "slug", "legal_name", "is_active", "revision", "created"]},
            "default": {"fields": [
                "id", "created", "modified", "revision", "slug", "legal_name", "address", "email",
                "timezone", "currency", "invoice_prefix", "credit_prefix", "terms_days",
                "payment_instructions", "logo_url", "brand_color", "footer",
                "second_approval_amount", "return_origins",
                "auto_issue_days", "customer_can_cancel", "customer_can_change", "upgrade_when",
                "change_timing", "card_max_amount",
                "bank_debit_max_amount", "bank_transfer_min_amount", "bank_hold_days",
                "transfer_wait_days", "tax_provider", "tax_rates", "default_tax_category",
                "tax_ids", "ships_from", "reverse_charge_note", "tax_exchange_rates",
                "reminder_days", "renewal_notice_days", "customer_url", "is_active"]},
        }

    def local_time(self, now=None):
        return dates.get_local_time(self.timezone, now)

    def local_day(self, now=None):
        """The day it is in the issuer's time zone."""
        return self.local_time(now).date()

    def end_of_day(self, day):
        """The last moment of a day in the issuer's time zone."""
        return pytz.timezone(self.timezone).localize(
            datetime.datetime.combine(day, datetime.time.max))

    def lock_stored(self):
        return group_hierarchy.lock_rows(IssuerProfile.objects.filter(pk=self.pk)).get()

    def on_rest_pre_save(self, changed_fields, created):
        from mojo.apps.billing.services import tax
        fresh_auth.require_fresh(self.active_request, 900)
        if self.tax_provider:
            tax.find_class(self.tax_provider)
        if IssuerProfile.objects.exclude(pk=self.pk).filter(slug=self.slug).exists():
            raise BillingError("already_exists", "That slug is taken")
        if not created:
            from mojo.apps.billing.services import approvals
            approvals.ask_to_raise_limit(self)

    @transaction.atomic
    def atomic_save(self):
        from mojo.apps.billing.services import schedule
        before = IssuerProfile.objects.filter(pk=self.pk).values_list("reminder_days", flat=True).first()
        super().atomic_save()
        if before not in (None, self.reminder_days):
            schedule.count_anew(self)
