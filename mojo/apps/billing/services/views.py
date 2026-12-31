"""Who opened an invoice, for staff. Customers are never told.

Every look is a row of its own. Only a page that is open already, and reads its invoice
again by itself, adds none. It says so with `refresh`.
"""
import datetime

from django.db import transaction

from mojo.db.pinning import use_primary
from mojo.helpers import dates, logit
from mojo.models.rest import _resolve_stamp_actor
from mojo.apps.billing.models import InvoiceView
from mojo.apps.billing.models.invoice_view import WAYS
from mojo.apps.billing.services import ledger

# How long a page counts as still open. Later it is a new look.
STAYS_OPEN = datetime.timedelta(days=1)


def _viewer(request, way, link):
    if link is None:
        if way not in dict(WAYS):
            raise ValueError(f"There is no way called {way}")
        return {"way": way, "user": _resolve_stamp_actor(request), "actor": ledger.actor_of(request)}
    # Nobody signs in to a link. One to print is opened by whoever asked for it.
    if link.can_pay:
        return {"way": "link", "user": None, "actor": {}, "link": link, "recipient": link.recipient}
    return {"way": "print", "user": link.user, "actor": link.actor, "link": link,
            "recipient": link.recipient}


def record(invoice, request, way="customer", link=None, refresh=False):
    """Keep that someone opened this invoice. Call it when they may see it.

    `way` is `customer` or `staff`. A pay link says its own. With `refresh` nothing is
    kept when the same viewer opened it less than a day ago. It never raises: a view that
    cannot be saved is logged, and must not keep anybody from their invoice."""
    try:
        with use_primary(), transaction.atomic():
            viewer = _viewer(request, way, link)
            place = {"ip": request.ip and request.ip[:45], "user_agent": request.user_agent[:500]}
            # Anybody can hold a link, so there only the same place is the same viewer.
            same = {**viewer, **place} if link else viewer
            if refresh and InvoiceView.objects.filter(
                    invoice=invoice, created__gt=dates.utcnow() - STAYS_OPEN, **same).exists():
                return
            InvoiceView.objects.create(invoice=invoice, **viewer, **place)
    except Exception:
        logit.exception(f"billing: a view of invoice {invoice.pk} was not saved")
