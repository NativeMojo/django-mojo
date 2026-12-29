"""What billing asks of an accounting system. See documents.py for what it is given."""
from django.db import connection

# A bill that is in the books from somewhere else, and an import of one that was undone
IMPORTED, UNDONE = "imported_invoice", "import_undone"


class AccountingUnavailable(Exception):
    """No answer, so nobody knows whether the document arrived. Only `find` can tell."""


class AccountingRefused(Exception):
    """A definite no. The message is for staff."""


class AccountingConnector:
    calls_out = True            # False when `send` reaches nobody outside

    def __init__(self, mode, ref=""):
        self.mode = mode
        self.ref = ref

    def _check(self, document):
        if self.calls_out and connection.in_atomic_block:
            raise RuntimeError("An accounting system was called inside a database transaction")
        if document.mode != self.mode:
            raise AccountingRefused(f"A {document.mode} document cannot go to {self.mode} books")

    def match(self, document):
        """The reference there of the invoice that billing imported: the one with its number
        and its total. Refused when there is none. It makes and changes nothing there."""
        self._check(document)
        return self._match(document)

    def _match(self, document):
        raise NotImplementedError

    def send(self, document):
        """Its reference there. The same document never makes a second record."""
        self._check(document)
        if self.calls_out and document.kind in (IMPORTED, UNDONE):
            raise AccountingRefused("This invoice was imported, so it is there already")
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
