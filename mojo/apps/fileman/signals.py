"""
Fileman signals (maestro #12677).

Each is sent after the transaction that made the change commits, with ids,
never instances: a receiver loads what it needs.

    file_completed.send(sender=File, file_id=7, group_id=3)
        An upload finished (`File.mark_as_completed` won the transition).

    file_described.send(sender=File, file_id=7, group_id=3,
                        changed=frozenset({"summary", "state", "tags"}))
        A file's summary, its state or its tags changed.

    file_tag_changed.send(sender=FileTag, tag_id=9, group_id=3,
                          action="renamed" | "deleted")
        A group's tag was renamed or deleted.

Sent with `send_robust`: a receiver that raises is logged and never fails
the upload or the save, and never stops the other receivers. Connect in your
app's `ready()`:

    from mojo.apps.fileman import signals
    signals.file_completed.connect(on_upload, sender=File)
"""

from django.db import transaction
from django.dispatch import Signal

from mojo.helpers import logit


logger = logit.get_logger("fileman", "fileman.log")

file_completed = Signal()
file_described = Signal()
file_tag_changed = Signal()


def announce(signal, sender, **kwargs):
    """Send `signal` once the current transaction commits; never raise."""

    def _send():
        try:
            results = signal.send_robust(sender=sender, **kwargs)
        except Exception as error:
            logger.exception("fileman signal from %s failed: %s", sender.__name__, error)
            return
        for receiver, result in results:
            if isinstance(result, Exception):
                logger.error(
                    "fileman signal receiver %r failed for %s %s: %r",
                    receiver, sender.__name__, kwargs, result)

    # on_commit runs at once when there is no transaction.
    transaction.on_commit(_send)
