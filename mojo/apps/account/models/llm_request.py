from django.db import models

from mojo.models import MojoModel


class LLMRequest(models.Model, MojoModel):
    STATUS_CHOICES = tuple((value, value.replace("_", " ").title()) for value in (
        "started", "succeeded", "failed", "blocked", "unknown"))

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True, default=None)
    feature = models.CharField(max_length=32, db_index=True)
    operation = models.CharField(max_length=64)
    provider = models.CharField(max_length=32, db_index=True)
    model = models.CharField(max_length=128)
    credential_fingerprint = models.CharField(max_length=64, db_index=True)
    policy_hash = models.CharField(max_length=64, db_index=True)
    provider_request_id = models.CharField(max_length=128, blank=True, default="")
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default="started", db_index=True)
    error_code = models.CharField(max_length=64, blank=True, default="")
    # The provider's own error text, verbatim and cut to 512 characters. The
    # framework adds no request content, but the provider may echo some.
    error_detail = models.CharField(max_length=512, blank=True, default="")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_input_tokens = models.PositiveIntegerField(default=0)
    cache_creation_input_tokens = models.PositiveIntegerField(default=0)
    reserved_tokens = models.PositiveIntegerField(default=0)
    # The provider's own input count behind the reservation, and where the
    # reservation came from ("count" or "bytes"); compare with input_tokens.
    estimated_input_tokens = models.PositiveIntegerField(default=0)
    estimate_source = models.CharField(max_length=16, blank=True, default="")
    duration_ms = models.PositiveIntegerField(default=0)
    job_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    incident_id = models.BigIntegerField(null=True, blank=True, default=None, db_index=True)
    conversation_id = models.BigIntegerField(null=True, blank=True, default=None, db_index=True)
    file_id = models.BigIntegerField(null=True, blank=True, default=None)
    # Plain ids, like incident_id: the ledger outlives the group and the user.
    # A group's monthly cap is rebuilt from the rows that carry its id.
    group_id = models.BigIntegerField(null=True, blank=True, default=None)
    user_id = models.BigIntegerField(null=True, blank=True, default=None)

    class Meta:
        ordering = ["-created"]
        indexes = [
            models.Index(fields=("provider", "credential_fingerprint", "created"),
                         name="account_llmr_provider_idx"),
            models.Index(fields=("feature", "status", "created"),
                         name="account_llmr_feature_idx"),
            models.Index(fields=("group_id", "feature", "created"),
                         condition=models.Q(group_id__isnull=False),
                         name="account_llmr_group_idx"),
        ]
