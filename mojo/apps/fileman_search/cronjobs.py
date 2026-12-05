"""
fileman_search scheduled work.

A THIN DISPATCHER: it publishes the sweep job and returns. The sweep is what
heals a missed signal, re-makes stale fingerprints within its fixed budget and
removes vectors of groups that turned reading off.
"""

from mojo.decorators.cron import schedule
from mojo.helpers import logit


# The cron field values MUST be strings — see mojo/helpers/cron.py.
@schedule(minutes="*/15")
def sweep_fingerprints():
    """Queue one fileman search sweep per 15 minutes.

    The whole body is guarded: cron's run_now() is unguarded, and a raising
    dispatcher aborts every later app's cron tick.
    """
    try:
        from mojo.apps.fileman_search.services import fingerprints
        return fingerprints.dispatch_sweep()
    except Exception as err:
        logit.error(f"fileman_search: sweep dispatch failed: {err}")
        return None
