from django.db import models

from mojo.models import MojoModel

KINDS = [("sale", "Sale"), ("reversal", "Reversal")]
STATUSES = [("waiting", "Waiting"), ("recorded", "Recorded"), ("failed", "Failed")]


class TaxRecord(models.Model, MojoModel):
    """What a tax service must be told: a sale, or the tax of one that is given back.

    It is written in the transaction that issued, credited or voided the invoice, and a
    job sends it. `reference` works only once there, so two jobs make one record. One
    calculation is one `part` of an invoice and one sale. `posted_at` is the day it
    counts on: the moment of issue for a sale, what the service answered for a reversal.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT, related_name="+")
    credit_note = models.ForeignKey("billing.CreditNote", null=True, blank=True,
                                    on_delete=models.PROTECT, related_name="+")
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT,
                                 related_name="+")
    part = models.CharField(max_length=16)
    kind = models.CharField(max_length=8, choices=KINDS)
    reference = models.CharField(max_length=80, unique=True)
    calculation_ref = models.CharField(max_length=255, blank=True, default="")
    remote_ref = models.CharField(max_length=255, blank=True, default="")
    posted_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=8, choices=STATUSES, default="waiting", db_index=True)
    error = models.CharField(max_length=255, blank=True, default="")
    tried_at = models.DateTimeField(null=True, blank=True)

    class RestMeta:
        GROUP_FIELD = "invoice__account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["retry"]
        SEARCH_FIELDS = ["reference", "remote_ref", "invoice__number"]
        NO_SAVE_FIELDS = ["modified", "invoice", "credit_note", "provider", "part", "kind",
                          "reference", "calculation_ref", "remote_ref", "posted_at", "status",
                          "error", "tried_at"]
        GRAPHS = {
            "basic": {"fields": ["id", "invoice_id", "credit_note_id", "provider_id", "part", "kind",
                                 "reference", "remote_ref", "posted_at", "status"]},
            "list": {
                "fields": ["id", "created", "invoice_id", "credit_note_id", "provider_id", "part",
                           "kind", "reference", "remote_ref", "posted_at", "status", "error",
                           "tried_at"],
                "graphs": {"invoice": "basic"}},
            "default": {
                "fields": ["id", "created", "modified", "invoice_id", "credit_note_id",
                           "provider_id", "part", "kind", "reference", "calculation_ref",
                           "remote_ref", "posted_at", "status", "error", "tried_at"],
                "graphs": {"invoice": "basic"}},
        }

    def __str__(self):
        return f"TaxRecord({self.pk})"

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("invoice"))

    def on_action_retry(self, value):
        from mojo.apps.billing.services import tax_records
        tax_records.retry(self)
        self.refresh_from_db()
