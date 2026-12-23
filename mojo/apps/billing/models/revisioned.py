import uuid

from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction

from mojo.models.rest import REST_TRANSPORT_KEYS
from mojo.apps.billing.errors import BillingError

MAX_AMOUNT = 10 ** 12
MONEY = [MinValueValidator(0), MaxValueValidator(MAX_AMOUNT)]
CURRENCY = [RegexValidator(r"^[A-Z]{3}\Z", "must be a three-letter code")]
MODES = [("live", "Live"), ("test", "Test")]
# How an online payment was made. A page that offers these uses the same words.
PAID_WITH = [("card", "Card"), ("bank_debit", "Bank debit"), ("bank_transfer", "Bank transfer")]


def new_uuid():
    return uuid.uuid4().hex


class Revisioned(models.Model):
    """Base for the billing rows people edit.

    `revision` rises on every write. A REST edit must send the revision it was
    made from as `expected_revision`, and is refused when the row has moved on.
    """

    revision = models.PositiveIntegerField(default=1, editable=False)
    _expected_revision = None

    class Meta:
        abstract = True

    def __str__(self):
        return f"{type(self).__name__}({self.pk})"

    def set_expected_revision(self, value):
        # The framework calls set_<key> for a posted key.
        self._expected_revision = value

    def on_rest_save(self, request, data_dict):
        # The framework saves the fields first and runs the action after, so a
        # refused action would leave the edit saved.
        keys = set(data_dict) - REST_TRANSPORT_KEYS
        if len(keys) > 1 and keys & set(self.get_rest_meta_prop("POST_SAVE_ACTIONS", [])):
            raise BillingError("invalid_field", "Send one action at a time, with no other fields")
        return super().on_rest_save(request, data_dict)

    def lock_stored(self):
        """Take the one billing lock, then read the row as it is stored now."""
        from mojo.apps.billing.services import ledger
        ledger.lock_account(self.account_id)
        return type(self).objects.get(pk=self.pk)

    def changed_from(self, stored):
        return [f.name for f in self._meta.concrete_fields
                if getattr(self, f.attname) != getattr(stored, f.attname)]

    def atomic_save(self):
        """Save only what changed, under the lock. The framework version writes
        every column of the loaded copy, which could undo a payment update."""
        from mojo.apps.billing.services import inputs, ledger
        inputs.clean(self)
        with transaction.atomic():
            if self.pk is None:
                self.save()
                return ledger.log_edit(self, "created")
            stored = self.lock_stored()
            changed = self.changed_from(stored)
            if not changed:
                return
            expected = inputs.revision(self._expected_revision)
            if not expected == stored.revision == self.revision:
                raise BillingError("record_changed", "This record changed. Reload and try again.")
            self.revision += 1
            self.save(update_fields=changed + ["revision", "modified"])
            ledger.log_edit(self, "updated", changed)
