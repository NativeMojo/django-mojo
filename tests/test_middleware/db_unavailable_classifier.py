"""
``is_database_unavailable`` recognises only a database with no free connection
(maestro item #8776).

Those errors become a 503 with ``Retry-After``. Every other database error must
stay a real error, so the look-alikes matter as much as the matches. The chains
here are built by raising, the way Django re-raises a driver error.
"""
from testit import helpers as th
from testit.helpers import assert_eq

TESTIT_TIER = "bug"


def _chained(outer, inner):
    """``outer`` as raised ``from inner``, which is what Django does."""
    try:
        try:
            raise inner
        except Exception as err:
            raise outer from err
    except Exception as err:
        return err


def _django_error(inner):
    from django.db import utils
    return _chained(utils.OperationalError(str(inner)), inner)


@th.django_unit_test("database busy: pool errors are recognised")
def test_pool_errors(opts):
    from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests
    from mojo.helpers.db_unavailable import is_database_unavailable

    for kind in (PoolTimeout, TooManyRequests, PoolClosed):
        assert_eq(is_database_unavailable(kind("x")), True, f"{kind.__name__} on its own")
        assert_eq(is_database_unavailable(_django_error(kind("x"))), True,
                  f"{kind.__name__} behind Django's OperationalError")


@th.django_unit_test("database busy: Postgres 53300 and 57P03 are recognised")
def test_postgres_states(opts):
    from psycopg import errors
    from mojo.helpers.db_unavailable import is_database_unavailable

    for kind in (errors.TooManyConnections, errors.CannotConnectNow):
        assert_eq(is_database_unavailable(_django_error(kind("x"))), True,
                  f"sqlstate {kind.sqlstate} must be recognised")


@th.django_unit_test("database busy: an error raised while handling one is recognised")
def test_context_chain(opts):
    from psycopg_pool import PoolTimeout
    from mojo.helpers.db_unavailable import is_database_unavailable

    try:
        try:
            raise _django_error(PoolTimeout("x"))
        except Exception:
            raise RuntimeError("while cleaning up")
    except RuntimeError as err:
        assert_eq(is_database_unavailable(err), True, "the implicit chain is followed")


@th.django_unit_test("database busy: every other error stays a real error")
def test_other_errors(opts):
    from django.db import utils
    from psycopg import OperationalError, errors
    from mojo.helpers.db_unavailable import is_database_unavailable

    others = [
        ValueError("PoolTimeout"),
        utils.OperationalError("couldn't get a connection after 5.00 sec"),
        OperationalError("connection refused"),
        _chained(utils.IntegrityError("x"), errors.UniqueViolation("x")),
        _chained(utils.ProgrammingError("x"), errors.UndefinedTable("x")),
        _django_error(errors.QueryCanceled("x")),
        _django_error(errors.LockNotAvailable("x")),
        _django_error(errors.SerializationFailure("x")),
    ]
    for err in others:
        cause = type(err.__cause__).__name__
        assert_eq(is_database_unavailable(err), False,
                  f"{type(err).__name__} (cause {cause}) must not count as busy")


@th.django_unit_test("database busy: a circular or very long chain ends")
def test_chain_is_bounded(opts):
    from psycopg_pool import PoolTimeout
    from mojo.helpers.db_unavailable import is_database_unavailable

    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first
    assert_eq(is_database_unavailable(first), False, "a loop must end")

    err = PoolTimeout("x")
    for _ in range(10):
        err = _chained(RuntimeError("wrap"), err)
    assert_eq(is_database_unavailable(err), False, "the search stops after a few links")
