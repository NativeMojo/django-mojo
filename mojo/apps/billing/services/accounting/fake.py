"""Books that nobody keeps, for tests and for trying the connection out.

They are in Redis for a day, so web, job and test processes see the same ones."""
import json

from objict import objict

from mojo.helpers.redis import get_connection
from .base import AccountingConnector, AccountingRefused, AccountingUnavailable

KEEP = 86400


class Books:
    """What one fake connection holds, and what a test can make happen."""

    def __init__(self, ref):
        self.redis = get_connection()
        self.key = f"billing:fake_books:{ref}"

    def documents(self):
        """Every document, in the order it arrived."""
        rows = self.redis.hgetall(f"{self.key}:documents")
        return [objict.fromdict(json.loads(rows[reference]))
                for reference in self.redis.lrange(f"{self.key}:order", 0, -1)]

    def add(self, document):
        if self.redis.hsetnx(f"{self.key}:documents", document.reference, json.dumps(document)):
            self.redis.rpush(f"{self.key}:order", document.reference)
        for table in ("documents", "order"):
            self.redis.expire(f"{self.key}:{table}", KEEP)

    def calls(self):
        """The name of every call made, oldest first."""
        return self.redis.lrange(f"{self.key}:calls", 0, -1)

    def note_call(self, name):
        self.redis.rpush(f"{self.key}:calls", name)
        self.redis.expire(f"{self.key}:calls", KEEP)

    def fail_next(self, how):
        """Make the next `send` get no answer `before` or `after` the document arrived,
        or be `refused`."""
        self.redis.set(f"{self.key}:fail", how, ex=KEEP)

    def failure(self):
        return self.redis.getdel(f"{self.key}:fail")

    def clear(self):
        self.redis.delete(*(f"{self.key}:{name}"
                            for name in ("documents", "order", "calls", "fail")))


class FakeConnector(AccountingConnector):
    def __init__(self, **values):
        super().__init__(**values)
        self.books = Books(self.ref)

    def _send(self, document):
        self.books.note_call("send")
        how = self.books.failure()
        if how == "before":
            raise AccountingUnavailable()
        if how == "refused":
            raise AccountingRefused("The fake books refused this document")
        self.books.add(document)
        if how == "after":
            raise AccountingUnavailable()
        return self._ref(document.reference)

    def find(self, reference):
        self.books.note_call("find")
        found = self.books.redis.hexists(f"{self.books.key}:documents", reference)
        return self._ref(reference) if found else None

    def _ref(self, reference):
        return f"fdoc_{reference}"
