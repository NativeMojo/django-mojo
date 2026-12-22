from mojo.apps import jobs
from mojo.decorators.cron import schedule


@schedule(minutes="*/5")
def sweep_billing():
    jobs.publish("mojo.apps.billing.asyncjobs.sweep", {}, max_retries=0)
