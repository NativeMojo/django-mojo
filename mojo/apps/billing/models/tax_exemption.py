from django.db import models

from mojo.models import MojoModel
from .revisioned import Revisioned


class TaxExemption(Revisioned, MojoModel):
    """A customer who pays no tax in one country, or in one region of it.

    It counts for invoices issued from `starts_on` to `expires_on`, both included.
    Billing does not check that the certificate is genuine.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    region = models.CharField(max_length=6)
    reason = models.CharField(max_length=255)
    certificate_number = models.CharField(max_length=64, blank=True, default="")
    certificate_file = models.ForeignKey("fileman.File", null=True, blank=True,
                                         on_delete=models.SET_NULL, related_name="+")
    starts_on = models.DateField()
    expires_on = models.DateField(null=True, blank=True, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["region", "account__name"]
        NO_SAVE_FIELDS = ["modified", "revision", "account", "region"]
        GRAPHS = {
            "basic": {"fields": ["id", "revision", "account_id", "region", "reason", "starts_on",
                                 "expires_on", "is_active"]},
            "list": {
                "fields": ["id", "revision", "created", "account_id", "region", "reason",
                           "starts_on", "expires_on", "is_active"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": ["id", "revision", "created", "modified", "region", "reason",
                           "certificate_number", "certificate_file_id", "starts_on", "expires_on",
                           "is_active"],
                "graphs": {"account": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    # The framework would make a day a moment in UTC, which can be the day before.
    def set_starts_on(self, value):
        from mojo.apps.billing.services import inputs
        self.starts_on = inputs.day(value, "starts_on")

    def set_expires_on(self, value):
        from mojo.apps.billing.services import inputs
        self.expires_on = None if value is None else inputs.day(value, "expires_on")

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import inputs
        account = inputs.account(request, cls)
        data = inputs.only(request.DATA, "account", "region", "reason", "certificate_number",
                           "certificate_file", "starts_on", "expires_on", "is_active")
        return super().create_from_request(request, account=account, region=data.get("region"))
