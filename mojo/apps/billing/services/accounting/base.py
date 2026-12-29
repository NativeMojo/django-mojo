"""What billing asks of an accounting system. See documents.py for what it is given."""
from django.db import connection

# A bill that is in the books from somewhere else, and an import of one that was undone
IMPORTED, UNDONE = "imported_invoice", "import_undone"


class AccountingUnavailable(Exception):
    """No answer, so nobody knows whether the document arrived. Only `find` can tell."""


class AccountingRefused(Exception):
    """A definite no. The message is for staff."""


class AccountingConnector:
    modes = ("test",)           # the documents it may be connected for
    calls_out = True            # False when `send` reaches nobody outside
    needs_sign_in = False       # True when staff let billing in at the system itself
    makes_customers = False     # True when it makes one for each account, see AccountingCustomer
    posts_to = ()               # the accounts and products there that staff choose

    def __init__(self, mode, ref="", row=None, transport=None):
        """`row` is the AccountingConnection. `transport` is for tests, and is called like
        `requests.request`."""
        self.mode = mode
        self.ref = ref
        self.row = row
        self.transport = transport

    def missing(self):
        """What staff still have to do before anything can be sent, one text each. It calls
        nobody."""
        return []

    def open(self):
        """Called before a run. AccountingRefused when nothing can go until staff did something,
        AccountingUnavailable when there is no answer. No document is marked for either."""

    def choices(self):
        """For each name in `posts_to`, a list of {id, name}."""
        return {}

    def customer_named(self, name):
        """The reference there of the one customer with this exact name."""
        raise AccountingRefused("Customers cannot be chosen in this accounting system")

    def customer_of(self, remote_ref, number):
        """The reference there of the customer that this invoice is on. AccountingRefused when it
        has another number. None when there are no customers."""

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

    def find(self, document):
        """The reference there of the record with this document's `reference`, or None."""
        raise NotImplementedError
