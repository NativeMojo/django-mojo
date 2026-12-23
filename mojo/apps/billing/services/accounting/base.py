"""What billing asks of an accounting system. See documents.py for what it is given."""
from django.db import connection


class AccountingUnavailable(Exception):
    """No answer, so nobody knows whether the document arrived. Only `find` can tell."""


class AccountingRefused(Exception):
    """A definite no. The message is for staff."""


class AccountingConnector:
    calls_out = True            # False when `send` reaches nobody outside

    def __init__(self, mode, ref=""):
        self.mode = mode
        self.ref = ref

    def send(self, document):
        """Its reference there. The same document never makes a second record."""
        if self.calls_out and connection.in_atomic_block:
            raise RuntimeError("An accounting system was called inside a database transaction")
        if document.mode != self.mode:
            raise AccountingRefused(f"A {document.mode} document cannot go to {self.mode} books")
        found = sum(line.amount for line in document.lines)
        if found != document.total_amount:
            raise AccountingRefused(
                f"The lines add up to {found}, and billing has {document.total_amount}")
        return self._send(document)

    def _send(self, document):
        raise NotImplementedError

    def find(self, reference):
        """The reference there of the document with our `reference`, or None."""
        raise NotImplementedError
