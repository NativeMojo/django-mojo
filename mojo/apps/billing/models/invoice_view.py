from django.db import models

from mojo.models import MojoModel
from .event import name_of

WAYS = [("customer", "Signed in"), ("link", "Pay link"), ("print", "Printed page"), ("staff", "Staff")]


class InvoiceView(models.Model, MojoModel):
    """Someone opened an invoice, at `created`. Every look is a row of its own.

    Without a `user` or a key in `actor` it was opened with a link, and `recipient` is
    the address that link was emailed to. It is empty when someone passed the link on.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT, related_name="+")
    way = models.CharField(max_length=8, choices=WAYS, db_index=True)
    user = models.ForeignKey("account.User", null=True, blank=True,
                             on_delete=models.SET_NULL, related_name="+")
    actor = models.JSONField(blank=True, default=dict)
    link = models.ForeignKey("billing.GuestLink", null=True, blank=True,
                             on_delete=models.PROTECT, related_name="+")
    recipient = models.EmailField(blank=True, default="")
    ip = models.CharField(max_length=45, null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True, default="")

    class RestMeta:
        GROUP_FIELD = "invoice__account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["recipient", "ip"]
        SENSITIVE_FIELDS = ["link"]
        NO_SAVE_FIELDS = ["modified", "invoice", "way", "user", "actor", "link", "recipient", "ip",
                          "user_agent"]
        GRAPHS = {
            "default": {
                "fields": ["id", "created", "invoice_id", "way", "user_id", "actor", "recipient", "ip",
                           "user_agent"],
                "extra": [("done_by", "actor_name")]},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("user"))

    def done_by(self):
        """Sent as `actor_name`: a person, a key, or the address the link was emailed to."""
        return name_of(self.user, self.actor) or self.recipient or None

    def __str__(self):
        return f"InvoiceView({self.pk})"
