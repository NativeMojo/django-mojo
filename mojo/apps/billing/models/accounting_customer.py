from django.db import models


class AccountingCustomer(models.Model):
    """What an accounting system calls one of our accounts. No REST access.

    Two accounts are never one customer there, or one would show what the other owes.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    connection = models.ForeignKey("billing.AccountingConnection", on_delete=models.PROTECT,
                                   related_name="+")
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    remote_ref = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["connection", "account"],
                                    name="billing_accounting_customer_once"),
            models.UniqueConstraint(fields=["connection", "remote_ref"],
                                    name="billing_accounting_customer_ref"),
        ]
