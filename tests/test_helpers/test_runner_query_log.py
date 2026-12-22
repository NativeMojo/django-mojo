"""Each test starts with an empty database query log.

Django keeps only the last 9,000 queries. Once that log is full, a test that
counts queries sees none, however many it ran.
"""
from testit import helpers as th

TESTIT_TIER = "framework"


@th.django_unit_setup()
def setup_full_log(opts):
    """What a long run leaves behind on this thread."""
    from django.db import connection
    log = connection.queries_log
    log.extend([{"sql": "-- an earlier test", "time": "0"}] * log.maxlen)


@th.django_unit_test("a test can count its queries after thousands of earlier ones")
def test_counts_after_a_full_log(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    assert len(queries) == 1, f"one query ran, but {len(queries)} were counted"
