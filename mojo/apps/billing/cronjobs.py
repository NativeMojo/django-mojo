from mojo.apps import jobs
from mojo.decorators.cron import schedule
from mojo.apps.billing.models import AccountingConnection
from mojo.apps.billing.services import taxes
from mojo.apps.billing.services.accounting import queue


@schedule(minutes="*/5")
def sweep_billing():
    jobs.publish("mojo.apps.billing.asyncjobs.sweep", {}, max_retries=0)


@schedule(minutes="5")
def run_billing():
    jobs.publish("mojo.apps.billing.asyncjobs.run_due", {}, max_retries=0)


@schedule(minutes="35", hours="4")
def check_billing_providers():
    jobs.publish("mojo.apps.billing.asyncjobs.check_providers", {}, max_retries=0)


@schedule(minutes="*/15")
def sync_accounting():
    for pk in AccountingConnection.objects.filter(is_active=True).values_list("pk", flat=True):
        queue.publish(pk)


@schedule(minutes="*/5")
def sweep_tax():
    for pk in taxes.unfinished():
        jobs.publish("mojo.apps.billing.asyncjobs.tax_sweep", {"issuer": pk}, max_retries=0)
