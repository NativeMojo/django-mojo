import datetime

import pytz
from django.core.validators import RegexValidator, URLValidator
from django.db import models

from mojo.apps.account.services import fresh_auth, group_hierarchy
from mojo.helpers import dates
from mojo.models import MojoModel
from mojo.apps.billing.errors import BillingError
from .revisioned import CURRENCY, MONEY, Revisioned


class IssuerProfile(Revisioned, MojoModel):
    """A company that sends invoices.

    At or above `second_approval_amount`, someone else must approve. Empty means never.
    The invoices subscriptions make are issued after `auto_issue_days`. Empty means by staff.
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
    # Which payments may come this way online, in the bill's currency. An empty maximum is
    # no limit, and 0 never. Without a minimum nobody is offered a bank transfer.
    card_max_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    bank_debit_max_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    bank_transfer_min_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    # How long goods wait after a bank payment, and a bill for a transfer after its due date.
    bank_hold_days = models.PositiveSmallIntegerField(default=5)
    transfer_wait_days = models.PositiveSmallIntegerField(default=14)
    is_active = models.BooleanField(default=True)

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing", "configure_billing"]
        CREATE_PERMS = ["configure_billing"]
        SAVE_PERMS = ["configure_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["slug", "legal_name"]
        JSON_REPLACE_FIELDS = ["address", "return_origins"]
        NO_SAVE_FIELDS = ["revision", "modified"]
        GRAPHS = {
            "basic": {"fields": ["id", "slug", "legal_name"]},
            "list": {"fields": ["id", "slug", "legal_name", "is_active", "revision", "created"]},
            "default": {"fields": [
                "id", "created", "modified", "revision", "slug", "legal_name", "address", "email",
                "timezone", "currency", "invoice_prefix", "credit_prefix", "terms_days",
                "payment_instructions", "logo_url", "brand_color", "footer",
                "second_approval_amount", "return_origins",
                "auto_issue_days", "customer_can_cancel", "card_max_amount",
                "bank_debit_max_amount", "bank_transfer_min_amount", "bank_hold_days",
                "transfer_wait_days", "is_active"]},
        }

    def local_day(self, now=None):
        """The day it is in the issuer's time zone."""
        return dates.get_local_time(self.timezone, now).date()

    def end_of_day(self, day):
        """The last moment of a day in the issuer's time zone."""
        return pytz.timezone(self.timezone).localize(
            datetime.datetime.combine(day, datetime.time.max))

    def lock_stored(self):
        return group_hierarchy.lock_rows(IssuerProfile.objects.filter(pk=self.pk)).get()

    def on_rest_pre_save(self, changed_fields, created):
        fresh_auth.require_fresh(self.active_request, 900)
        if IssuerProfile.objects.exclude(pk=self.pk).filter(slug=self.slug).exists():
            raise BillingError("already_exists", "That slug is taken")
        if not created:
            from mojo.apps.billing.services import approvals
            approvals.ask_to_raise_limit(self)
