"""Input PostgreSQL cannot store or count with is a 400, never a 500.

Ten kinds of bad input used to come back as an unhandled error, a 500 with a
severe incident:

  * a NUL character (``\\u0000``) in a posted value or a filter;
  * a lone surrogate (``\\ud800``), which UTF-8 cannot encode, in a posted value;
  * text longer than its column;
  * an infinite number (``1e309``, too large for a float) or a NaN;
  * the id of a related record that does not exist;
  * a number past the range of its column;
  * a value that is no number, such as a list, for a number column;
  * a date past the range of a date, or one that is not a date at all;
  * JSON nested deeper than the framework can walk. Sent as text it was saved,
    and then no request could read the row;
  * a paging number past the bigint range (``?start=99999999999999999999``).

All answer 400 with a plain message. The incident a 400 files copies the
request body, so its own save must survive the bad value too: before the fix
that second failure escaped the error handler and no incident was kept.

Host models: ``account.Group`` (a text ``name``, a JSON ``metadata``, a list
with filters and search) and ``docit.Book`` (a whole number).
"""
import json
import uuid as _uuid

from testit import helpers as th
from testit.helpers import assert_true, assert_eq

IP = "127.0.0.1"
PWORD = "bi4##mojo99Input"
PREFIX = "bi4_"
URL = "/api/group"
HUGE = "99999999999999999999"
BIGINT_MAX = 9223372036854775807
NUL_MESSAGE = "NUL character"
SURROGATE = "\ud800"
SURROGATE_MESSAGE = "lone surrogate"
FINITE_MESSAGE = "finite"
BOOK_URL = "/api/docit/book"
INT_RANGE = "order_priority must be between -2147483648 and 2147483647"
DEEP_MESSAGE = "nested more than 200 levels deep"
MAX_DEPTH = 200
NO_SUCH_ID = 2000000011


def _clear():
    from mojo.apps.account.models import User, Group
    from mojo.apps.docit.models import Book
    from mojo.apps.chat.models import ChatRoom
    ChatRoom.objects.filter(name__startswith=PREFIX).delete()
    # A book protects its author from being deleted.
    Book.objects.filter(title__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__startswith=PREFIX).delete()


@th.django_unit_setup()
def setup_bad_input_400(opts):
    from mojo.apps.account.models import User, Group
    _clear()
    tag = _uuid.uuid4().hex[:8]
    user = User(username=f"{PREFIX}root_{tag}", email=f"{PREFIX}root_{tag}@example.com")
    user.save()
    user.is_email_verified = True
    user.is_superuser = True
    user.save_password(PWORD)
    user.save()
    opts.bi4_username = user.username
    opts.bi4_user_id = user.pk
    group = Group.objects.create(name=f"{PREFIX}group_{tag}", kind="organization")
    opts.bi4_group_id = group.pk
    opts.bi4_group_name = group.name


def _new_book(opts, **kwargs):
    from mojo.apps.docit.models import Book
    return Book(**{"title": f"{PREFIX}book", "group_id": opts.bi4_group_id,
                   "created_by_id": opts.bi4_user_id, **kwargs})


def _login(opts):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip=IP, key="login")
    assert_true(opts.client.login(opts.bi4_username, PWORD), "the test superuser must log in")


def _post_raw(opts, body, path=None):
    """Post JSON as written: the client refuses to encode an infinite number."""
    return opts.client.post(path or f"{URL}/{opts.bi4_group_id}", data=body,
                            headers={"Content-Type": "application/json"})


def _saved_by(model, body, data_dict=None):
    """What saving `model` raises when the request holds `body`, or None."""
    from objict import objict
    request = objict(DATA=objict(body), user=None, group=None)
    try:
        model.on_rest_save(request, body if data_dict is None else data_dict)
    except Exception as err:
        return err


def _assert_400(resp, needle, label):
    assert_eq(resp.status_code, 400, f"{label}: expected 400, got {resp.status_code}: {resp.response}")
    text = str(resp.response.get("error", ""))
    assert_true(needle in text, f"{label}: the error must say {needle!r}: {resp.response}")
    for word in ("PostgreSQL", "bigint", "character varying", "json", "codec"):
        assert_true(word not in text,
                    f"{label}: the error must not carry the database's own words: {resp.response}")


@th.django_unit_test("a NUL character in a posted text field is a 400 and saves nothing")
def test_nul_posted_text(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    resp = opts.client.post(f"{URL}/{opts.bi4_group_id}", {"name": f"{PREFIX}a\u0000b"})
    _assert_400(resp, NUL_MESSAGE, "posted text")
    group = Group.objects.get(pk=opts.bi4_group_id)
    assert_eq(group.name, opts.bi4_group_name, "the refused name must not be saved")


@th.django_unit_test("a NUL character inside posted JSON, as a value or a key, is a 400")
def test_nul_posted_json(opts):
    _login(opts)
    for label, metadata in (
            ("nested value", {"notes": ["ok", {"text": "a\u0000b"}]}),
            ("nested key", {"a\u0000b": "ok"}),
            ("JSON sent as text", json.dumps({"notes": "a\u0000b"}))):
        resp = opts.client.post(f"{URL}/{opts.bi4_group_id}", {"metadata": metadata})
        _assert_400(resp, NUL_MESSAGE, label)


@th.django_unit_test("a NUL character on create is a 400 and creates nothing")
def test_nul_create(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    before = Group.objects.filter(name__startswith=PREFIX).count()
    resp = opts.client.post(URL, {"name": f"{PREFIX}new\u0000", "kind": "organization"})
    _assert_400(resp, NUL_MESSAGE, "create")
    assert_eq(Group.objects.filter(name__startswith=PREFIX).count(), before,
              "a refused create must leave no row")


@th.django_unit_test("a NUL character in a filter, an __in list or a search is a 400")
def test_nul_filters(opts):
    _login(opts)
    for params in ({"name": "a\u0000b"}, {"name__in": "ok,a\u0000b"},
                   {"name__icontains": "\u0000"}, {"search": "a\u0000b"}):
        _assert_400(opts.client.get(URL, params=params), NUL_MESSAGE, f"filter {params}")


@th.django_unit_test("a NUL character in group_uuid, read before the view runs, is a 400")
def test_nul_group_uuid(opts):
    _login(opts)
    resp = opts.client.get(URL, params={"group_uuid": "a\u0000b"})
    _assert_400(resp, "Invalid group UUID", "group_uuid")


@th.django_unit_test("a NUL character on an endpoint outside the model REST path is a 400")
def test_nul_custom_endpoint(opts):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip=IP, key="login")
    opts.client.logout()
    resp = opts.client.post("/api/login", {"username": f"{PREFIX}a\u0000b", "password": PWORD})
    _assert_400(resp, NUL_MESSAGE, "login")


@th.django_unit_test("a NUL character in the URL path is a 400")
def test_nul_path(opts):
    _assert_400(opts.client.get("/s/a%00b"), NUL_MESSAGE, "path")


@th.django_unit_test("a lone surrogate in a posted text field is a 400 and saves nothing")
def test_surrogate_posted_text(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    for text in (SURROGATE, "\udc00", "\ude00\ud83d"):
        resp = opts.client.post(f"{URL}/{opts.bi4_group_id}", {"name": f"{PREFIX}a{text}b"})
        _assert_400(resp, SURROGATE_MESSAGE, f"posted text {text!a}")
    group = Group.objects.get(pk=opts.bi4_group_id)
    assert_eq(group.name, opts.bi4_group_name, "the refused name must not be saved")
    before = Group.objects.filter(name__startswith=PREFIX).count()
    resp = opts.client.post(URL, {"name": f"{PREFIX}new{SURROGATE}", "kind": "organization"})
    _assert_400(resp, SURROGATE_MESSAGE, "create")
    assert_eq(Group.objects.filter(name__startswith=PREFIX).count(), before,
              "a refused create must leave no row")


@th.django_unit_test("a lone surrogate inside posted JSON, as a value or a key, is a 400")
def test_surrogate_posted_json(opts):
    _login(opts)
    for label, metadata in (
            ("nested value", {"notes": ["ok", {"text": f"a{SURROGATE}b"}]}),
            ("nested key", {f"a{SURROGATE}b": "ok"}),
            ("JSON sent as text", json.dumps({"notes": f"a{SURROGATE}b"}))):
        resp = opts.client.post(f"{URL}/{opts.bi4_group_id}", {"metadata": metadata})
        _assert_400(resp, SURROGATE_MESSAGE, label)


@th.django_unit_test("a lone surrogate outside the model REST path, or before the view runs, is a 400")
def test_surrogate_other_endpoints(opts):
    from mojo.decorators.limits import clear_rate_limits
    _login(opts)
    resp = opts.client.post(f"{URL}/{opts.bi4_group_id}", {"group_uuid": f"a{SURROGATE}b"})
    _assert_400(resp, "Invalid group UUID", "group_uuid")
    clear_rate_limits(ip=IP, key="login")
    opts.client.logout()
    resp = opts.client.post("/api/login", {"username": f"{PREFIX}a{SURROGATE}b", "password": PWORD})
    _assert_400(resp, SURROGATE_MESSAGE, "login")


@th.django_unit_test("a whole surrogate pair is an ordinary character and is saved")
def test_surrogate_pair_saved(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    group = Group.objects.create(name=f"{PREFIX}pair", kind="organization")
    # The client sends JSON with ASCII escapes, so this travels as "\\ud83d\\ude00".
    resp = opts.client.post(f"{URL}/{group.pk}", {"name": f"{PREFIX}\U0001f600", "metadata": {"a": "\U0001f600"}})
    assert_eq(resp.status_code, 200, f"an emoji must save: {resp.response}")
    group.refresh_from_db()
    assert_eq(group.name, f"{PREFIX}\U0001f600", "the emoji must be stored whole")
    assert_eq(group.metadata.get("a"), "\U0001f600", "the emoji must be stored whole in JSON")


@th.django_unit_test("text longer than its column is a 400 naming the field and saves nothing")
def test_long_text(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    long_name = PREFIX + "q" * 5000
    for label, data, field, limit in (
            ("one over", {"name": PREFIX + "q" * (201 - len(PREFIX))}, "name", 200),
            ("far over", {"name": long_name}, "name", 200),
            ("second field", {"name": f"{PREFIX}ok", "kind": "q" * 81}, "kind", 80),
            ("a list", {"name": ["q" * 300]}, "name", 200)):
        resp = opts.client.post(f"{URL}/{opts.bi4_group_id}", data)
        _assert_400(resp, f"{field} cannot be longer than {limit} characters", label)
        assert_true("qqq" not in str(resp.response), f"{label}: the error must not quote the text sent")
    group = Group.objects.get(pk=opts.bi4_group_id)
    assert_eq((group.name, group.kind), (opts.bi4_group_name, "organization"), "nothing refused may be saved")
    before = Group.objects.filter(name__startswith=PREFIX).count()
    _assert_400(opts.client.post(URL, {"name": long_name, "kind": "organization"}),
                "name cannot be longer than 200 characters", "create")
    assert_eq(Group.objects.filter(name__startswith=PREFIX).count(), before,
              "a refused create must leave no row")


@th.django_unit_test("text that fits its column still saves: the full length, and spaces past it")
def test_long_text_fits(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    group = Group.objects.create(name=f"{PREFIX}fits", kind="organization")
    full = PREFIX + "\u00e9" * (200 - len(PREFIX))
    # PostgreSQL itself drops spaces past the end of a varchar.
    for label, name in (("200 characters", full), ("200 and spaces", full + "   ")):
        resp = opts.client.post(f"{URL}/{group.pk}", {"name": name})
        assert_eq(resp.status_code, 200, f"{label} must save: {resp.response}")
        group.refresh_from_db()
        assert_eq(group.name, full, f"{label}: the stored name must be the full 200 characters")


@th.django_unit_test("too-long text our own code wrote, not the request, stays a database error")
def test_long_text_not_the_callers(opts):
    from django.db import DataError
    from objict import objict
    from mojo import errors as me
    from mojo.apps.account.models import GeoLocatedIP, Group

    long = "q" * 201

    def raised(group, body, data_dict):
        request = objict(DATA=objict(body), user=None, group=None)
        try:
            group.on_rest_save(request, data_dict)
        except Exception as err:
            return err

    def new(**kwargs):
        return Group(**{"name": f"{PREFIX}own", "kind": "organization", **kwargs})

    def with_setter(change):
        group = new()
        group.set_name = lambda text: setattr(group, "name", change(text))
        return group

    err = raised(new(), {"name": long}, {"name": long})
    assert_true(isinstance(err, me.ValueException) and err.status == 400,
                f"the text the request sent must be a 400, got {err!r}")
    assert_true(err.__suppress_context__, "the database's message must not reach the stack trace")
    for label, group, body, data_dict in (
            ("a value the request never held", new(), {"name": "ok"}, {"name": long}),
            ("a field the request did not send", new(kind="q" * 81), {"name": "ok"}, {"name": "ok"}),
            ("long text sent for a field REST never saves",
             GeoLocatedIP(ip_address="203.0.113.77", firewall_sync_error="q" * 513),
             {"firewall_sync_error": "q" * 513, "city": "ok"}, {"firewall_sync_error": "q" * 513, "city": "ok"}),
            ("short text a setter made too long", with_setter(lambda text: text * 300), {"name": "ok"}, {"name": "ok"}),
            ("long text sent for a field without a limit", new(kind="q" * 81),
             {"metadata": {"a": long}}, {"metadata": {"a": long}})):
        err = raised(group, body, data_dict)
        assert_true(isinstance(err, DataError), f"{label}: must stay a database error, got {err!r}")

    shortened = with_setter(lambda text: PREFIX + text[:100])
    assert_eq(raised(shortened, {"name": long}, {"name": long}), None,
              "long text the model shortens itself must still save")
    assert_true(Group.objects.filter(pk=shortened.pk).exists(), "the shortened name must be saved")


@th.django_unit_test("an infinite number or a NaN inside posted JSON is a 400 and saves nothing")
def test_infinite_posted_json(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    for label, body in (
            ("too large for a float", '{"metadata": {"a": 1e309}}'),
            ("negative, nested", '{"metadata": {"a": ["ok", {"b": -1e309}]}}'),
            ("Infinity", '{"metadata": {"a": Infinity}}'),
            ("NaN", '{"metadata": {"a": NaN}}'),
            ("JSON sent as text", json.dumps({"metadata": '{"a": 1e309}'}))):
        _assert_400(_post_raw(opts, body), FINITE_MESSAGE, label)
    assert_eq(Group.objects.get(pk=opts.bi4_group_id).metadata, {}, "nothing refused may be saved")
    before = Group.objects.filter(name__startswith=PREFIX).count()
    body = '{"name": "%snew", "kind": "organization", "metadata": {"a": 1e309}}' % PREFIX
    _assert_400(_post_raw(opts, body, path=URL), FINITE_MESSAGE, "create")
    assert_eq(Group.objects.filter(name__startswith=PREFIX).count(), before,
              "a refused create must leave no row")


@th.django_unit_test("an infinite number for an ordinary field is a 400 naming the field")
def test_infinite_posted_field(opts):
    from objict import objict
    from mojo import errors as me
    from mojo.apps.account.models import GeoLocatedIP, Group
    from mojo.apps.dnsman.models import DomainPurchase
    from mojo.apps.incident.models import RuleSet
    _login(opts)
    for field in ("name", "last_activity", "is_active", "parent"):
        for number in ("1e309", "-1e309", "NaN"):
            _assert_400(_post_raw(opts, '{"%s": %s}' % (field, number)),
                        f"{field} must be a finite number", f"{field} {number}")
    assert_eq(Group.objects.get(pk=opts.bi4_group_id).name, opts.bi4_group_name, "nothing refused may be saved")
    # A float column stores an infinity, and every later read is then not JSON.
    inf, nan = float("inf"), float("nan")
    for model, field, values in (
            (GeoLocatedIP, "latitude", (inf, -inf, nan, "1e309", "NaN", "-Infinity", 10 ** 310, -10 ** 310)),
            (RuleSet, "priority", (inf, nan))):
        for value in values:
            err = _saved_by(model(), {field: value})
            assert_true(isinstance(err, me.ValueException) and err.status == 400,
                        f"{model.__name__}.{field} {value!r} must be a 400, got {err!r}")
            assert_eq(err.reason, f"{field} must be a finite number", "the error must name only the field")
    # No model here lets REST write its decimal column, so only the field step is run.
    for value in (inf, nan, "NaN"):
        try:
            DomainPurchase().on_rest_save_field("price", value, objict(DATA=objict(price=value)))
            err = None
        except Exception as raised:
            err = raised
        assert_true(isinstance(err, me.ValueException), f"a decimal {value!r} must be a 400, got {err!r}")


@th.django_unit_test("an infinite number outside the model REST path, or before the view runs, is a 400")
def test_infinite_other_endpoints(opts):
    _login(opts)
    for number in ("1e309", "-1e309", "NaN"):
        _assert_400(_post_raw(opts, '{"group": %s, "kind": "organization"}' % number),
                    "Invalid group ID", f"group {number}")
    _assert_400(_post_raw(opts, '{"category": "bi4_event", "details": "d", "metadata": {"a": 1e309}}',
                          path="/api/incident/event"), FINITE_MESSAGE, "incident event")


@th.django_unit_test("large finite numbers, and the words Infinity and NaN in text, still save")
def test_large_finite_saved(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    group = Group.objects.create(name=f"{PREFIX}finite", kind="organization")
    resp = _post_raw(opts, '{"name": "%sInfinity", "metadata": {"a": 1e308, "b": %s, "c": "NaN", "d": "1e309"}}'
                     % (PREFIX, HUGE), path=f"{URL}/{group.pk}")
    assert_eq(resp.status_code, 200, f"finite numbers and plain text must save: {resp.response}")
    group.refresh_from_db()
    assert_eq(group.name, f"{PREFIX}Infinity", "the word must be stored as text")
    # PostgreSQL gives a whole number back without its exponent.
    assert_eq({**group.metadata, "a": float(group.metadata["a"])},
              {"a": 1e308, "b": int(HUGE), "c": "NaN", "d": "1e309"}, "every value must be stored as sent")


@th.django_unit_test("the id of a related record that does not exist is a 400 naming the field")
def test_unknown_related_id(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    parent = Group.objects.create(name=f"{PREFIX}parent", kind="organization")
    child = Group.objects.create(name=f"{PREFIX}child", kind="organization", parent=parent)
    message = "parent is not the id of an existing record"
    for key, value in (("parent", NO_SUCH_ID), ("parent", str(NO_SUCH_ID)), ("parent", -5),
                       ("parent", int(HUGE)), ("parent_id", NO_SUCH_ID)):
        resp = opts.client.post(f"{URL}/{child.pk}", {"name": f"{PREFIX}changed", key: value})
        _assert_400(resp, message, f"{key}={value!r}")
        assert_true(str(value) not in str(resp.response.get("error")), "the error must not quote the id sent")
    child.refresh_from_db()
    assert_eq((child.name, child.parent_id), (f"{PREFIX}child", parent.pk), "nothing refused may be saved")
    # A record inside a posted record is part of the same request.
    resp = opts.client.post(f"{URL}/{child.pk}", {"parent": {"parent": NO_SUCH_ID}})
    _assert_400(resp, message, "nested record")
    before = Group.objects.filter(name__startswith=PREFIX).count()
    resp = opts.client.post(URL, {"name": f"{PREFIX}new", "kind": "organization", "parent": NO_SUCH_ID})
    _assert_400(resp, message, "create")
    assert_eq(Group.objects.filter(name__startswith=PREFIX).count(), before,
              "a refused create must leave no row")


@th.django_unit_test("an unknown id is also a 400 for a related model with its own save hook")
def test_unknown_related_id_custom_hook(opts):
    from types import SimpleNamespace
    from mojo import errors as me
    from mojo.apps.account.models import Group
    from objict import objict

    class Hooked:
        objects = Group.objects
        DoesNotExist = Group.DoesNotExist

        @staticmethod
        def rest_check_permission(*args, **kwargs):
            raise AssertionError("an unknown id has no record to check")

        @staticmethod
        def on_rest_related_save(*args, **kwargs):
            raise AssertionError("an unknown id must not reach the hook")

    field = SimpleNamespace(name="parent", related_model=Hooked)
    for body, expected in (({"parent": NO_SUCH_ID}, me.ValueException), ({"qty": NO_SUCH_ID}, Group.DoesNotExist)):
        try:
            Group().on_rest_save_related_field(field, NO_SUCH_ID, objict(DATA=objict(body), user=None, group=None))
            raised = None
        except Exception as err:
            raised = err
        assert_true(isinstance(raised, expected), f"request {body}: expected {expected.__name__}, got {raised!r}")


@th.django_unit_test("an infinite number or an unknown id our own code supplied is not the caller's fault")
def test_own_numbers_and_ids_stay(opts):
    from django.db import DataError
    from mojo import errors as me
    from mojo.apps.account.models import Group
    from mojo.models.rest import _was_sent

    def new():
        return Group(name=f"{PREFIX}own", kind="organization")

    inf = float("inf")
    err = _saved_by(new(), {"name": "ok"}, {"name": "ok", "parent": NO_SUCH_ID})
    assert_true(isinstance(err, Group.DoesNotExist), f"an id the request never held must stay unhandled, got {err!r}")
    # The same number elsewhere in the request is a coincidence, and True == 1.
    ours = {"name": "ok", "parent": NO_SUCH_ID}
    for body in ({"qty": NO_SUCH_ID}, {"rows": [NO_SUCH_ID]}, {"parent": NO_SUCH_ID + 1}):
        err = _saved_by(new(), {"name": "ok", **body}, ours)
        assert_true(isinstance(err, Group.DoesNotExist), f"{body}: our own id must stay unhandled, got {err!r}")
    assert_true(not _was_sent({"parent": True}, ("parent",), 1), "a true is not the id 1")
    for body in ({"parent": NO_SUCH_ID}, {"parent_id": NO_SUCH_ID}, {"batched": [{"parent": NO_SUCH_ID}]}):
        err = _saved_by(new(), body, ours)
        assert_true(isinstance(err, me.ValueException), f"{body}: the id was sent, so a 400, got {err!r}")
    err = _saved_by(new(), {"name": "ok"}, {"name": "ok", "last_activity": inf})
    assert_true(isinstance(err, OverflowError), f"a number the request never held must stay unhandled, got {err!r}")
    err = _saved_by(new(), {"name": "ok"}, {"name": "ok", "metadata": {"a": inf}})
    assert_true(isinstance(err, DataError), f"JSON the request never held must stay unhandled, got {err!r}")
    err = _saved_by(new(), {"name": "ok", "parent": NO_SUCH_ID})
    assert_true(isinstance(err, me.ValueException) and err.status == 400,
                f"the id the request sent must be a 400, got {err!r}")


@th.django_unit_test("only an infinite number the request sent becomes a 400 at the dispatcher")
def test_infinite_refusal_needs_the_request(opts):
    from types import SimpleNamespace
    from django.db import DataError, connection
    from objict import objict
    from mojo import errors as me
    from mojo.decorators.http import _call_view

    inf, nan = float("inf"), float("nan")

    def insert(value):
        def view(request):
            with connection.cursor() as cursor:
                cursor.execute("SELECT %s::jsonb", [json.dumps({"a": value})])
        return view

    def whole(request):
        int(inf)

    def too_late(request):
        raise OverflowError("date value out of range")

    class Refusal(Exception):
        """PostgreSQL's answer when its messages are in German."""
        sqlstate = "22P02"
        diag = SimpleNamespace(message_detail="Token \u00bb-Infinity\u00ab ist ung\u00fcltig.")

    def in_german(request):
        raise DataError("ung\u00fcltige Eingabesyntax") from Refusal()

    def raised(view, data, **kwargs):
        try:
            _call_view(view, objict(DATA=objict(data)), (), kwargs)
        except Exception as err:
            return err

    views = (("infinity", insert(inf), DataError), ("minus infinity", insert(-inf), DataError),
             ("NaN", insert(nan), DataError), ("int()", whole, OverflowError),
             ("another language", in_german, DataError))
    for label, view, kind in views:
        for data in ({"a": inf}, {"rows": [{"a": nan}]}, {"text": '{"a": [1e309]}'}, {"text": "-Infinity"},
                     {"text": "1e309"}):
            err = raised(view, data)
            assert_true(isinstance(err, me.ValueException) and err.status == 400,
                        f"{label} on a request with {data} must be a 400, got {err!r}")
            assert_true(err.__suppress_context__, "the database's message must not reach the stack trace")
        for data in ({"a": 1e308}, {"name": "Infinity Ltd"}, {"name": "NaN soup"}, {"a": "\u0000"}):
            err = raised(view, data)
            assert_true(isinstance(err, kind) and not isinstance(err, me.ValueException),
                        f"{label} the request {data} did not cause must stay unhandled, got {err!r}")
    assert_true(isinstance(raised(too_late, {"a": inf}), OverflowError),
                "an infinite number elsewhere in the request must not hide another overflow")
    assert_true(isinstance(raised(insert("\ud800"), {"a": inf}), DataError),
                "an infinite number elsewhere in the request must not hide another refusal")


@th.django_unit_test("a number past the range of its column is a 400 naming the field and the range")
def test_number_out_of_range(opts):
    from mojo.apps.docit.models import Book
    _login(opts)
    book = _new_book(opts, title=f"{PREFIX}range", order_priority=7)
    book.save()
    for number in ("2147483648", "-2147483649", "99999999999", HUGE, '"99999999999"', "1e300", '"-2147483649"'):
        for path in (f"{BOOK_URL}/{book.pk}", BOOK_URL):
            body = '{"title": "%snew", "group": %s, "order_priority": %s}' % (PREFIX, opts.bi4_group_id, number)
            resp = _post_raw(opts, body, path=path)
            _assert_400(resp, INT_RANGE, f"{path} {number}")
            assert_true(number.strip('"-') not in resp.response.get("error").replace("2147483648", ""),
                        f"the error must not quote the number sent: {resp.response}")
    book.refresh_from_db()
    assert_eq((book.title, book.order_priority), (f"{PREFIX}range", 7), "nothing refused may be saved")
    assert_eq(Book.objects.filter(title__startswith=PREFIX).count(), 1, "a refused create must leave no row")
    for number in (2147483647, -2147483648, 0):
        resp = opts.client.post(f"{BOOK_URL}/{book.pk}", {"order_priority": number})
        assert_eq(resp.status_code, 200, f"{number} fits and must save: {resp.response}")
        book.refresh_from_db()
        assert_eq(book.order_priority, number, "a number at the end of the range must be stored as sent")


@th.django_unit_test("the range a 400 reports is the one PostgreSQL enforces")
def test_range_matches_database(opts):
    from django.db import DataError, connection, models as dm
    from mojo.models.rest import _out_of_range_reason

    def refused(kind, value):
        with connection.cursor() as cursor:
            try:
                cursor.execute(f"SELECT CAST(%s AS {kind})", [str(value)])
            except DataError:
                return True
        return False

    money = dm.DecimalField(max_digits=5, decimal_places=2)
    whole = dm.DecimalField(max_digits=3, decimal_places=0)
    for field, kind, values in (
            (dm.SmallIntegerField(), "smallint", (32767, 32768, -32768, -32769)),
            (dm.IntegerField(), "integer", (2 ** 31 - 1, 2 ** 31, -2 ** 31, -2 ** 31 - 1)),
            (dm.BigIntegerField(), "bigint", (2 ** 63 - 1, 2 ** 63, -2 ** 63, -2 ** 63 - 1)),
            (money, "numeric(5,2)", ("999.99", "999.994", "999.995", 1000, -1000, "-999.995", "1e400", 0,
                                     "1e-16383", "1e-16384", "1.5e-16383", "0e-20000", "0e20000")),
            (whole, "numeric(3,0)", (999, "999.4", "999.5", 1000))):
        for value in values:
            assert_eq(_out_of_range_reason(field, value) is not None, refused(kind, value),
                      f"{kind} {value}: the reason must agree with the database")
    for field, value in ((dm.PositiveIntegerField(), -1), (dm.PositiveSmallIntegerField(), 32768)):
        assert_true(_out_of_range_reason(field, value), f"{field.get_internal_type()} {value} must be out of range")
    for field, value in ((dm.PositiveIntegerField(), 0), (dm.IntegerField(), "abc"), (dm.IntegerField(), None),
                         (dm.IntegerField(), [1]), (dm.CharField(max_length=5), 10 ** 40), (money, "abc"),
                         (dm.FloatField(), 1e300), (None, 10 ** 40)):
        assert_eq(_out_of_range_reason(field, value), None, f"{field!r} {value!r} has no range to be outside of")


@th.django_unit_test("a decimal or a negative number its column refuses is a 400 too")
def test_decimal_and_positive_out_of_range(opts):
    from mojo import errors as me
    from mojo.apps.account.models import GeoLocatedIP
    from mojo.apps.dnsman.models import DomainPurchase

    def writable(model):
        # Neither model lets REST write the column; the save path is the same.
        model.get_no_save_fields = lambda: []
        return model

    for model, data, reason in (
            (DomainPurchase(), {"price": 10 ** 8}, "price cannot have more than 7 digits before the decimal point"),
            (GeoLocatedIP(ip_address="203.0.113.78"), {"firewall_generation": -1},
             "firewall_generation must be between 0 and 9223372036854775807")):
        err = _saved_by(writable(model), data)
        assert_true(isinstance(err, me.ValueException) and err.status == 400,
                    f"{data} must be a 400, got {err!r}")
        assert_eq(err.reason, reason, "the error must name the field and its range")
        assert_true(err.__suppress_context__, "the database's message must not reach the stack trace")


@th.django_unit_test("a value that is no number is a 400 naming the field, and saves nothing")
def test_no_number_posted(opts):
    from mojo.apps.docit.models import Book
    _login(opts)
    book = _new_book(opts, title=f"{PREFIX}type", order_priority=7)
    book.save()
    for value in ("[1]", "[]", '{"zz": 1}', '"zz"', '"1.5"', '" "', '"[1]"', '"%s"' % ("9" * 5000)):
        for path in (f"{BOOK_URL}/{book.pk}", BOOK_URL):
            body = '{"title": "%snew", "group": %s, "order_priority": %s}' % (PREFIX, opts.bi4_group_id, value)
            resp = _post_raw(opts, body, path=path)
            label = f"{path} {value[:20]}"
            assert_eq(resp.status_code, 400, f"{label}: expected 400, got {resp.status_code}: {resp.response}")
            assert_eq(resp.response.get("error"), "order_priority must be a whole number",
                      f"{label}: the error must name the field and not quote the value")
    book.refresh_from_db()
    assert_eq((book.title, book.order_priority), (f"{PREFIX}type", 7), "nothing refused may be saved")
    assert_eq(Book.objects.filter(title=f"{PREFIX}new").count(), 0, "a refused create must leave no row")
    for value, stored in (("12", 12), (" 13 ", 13), (14.9, 14), (True, 1), ("", 0)):
        resp = opts.client.post(f"{BOOK_URL}/{book.pk}", {"order_priority": value})
        assert_eq(resp.status_code, 200, f"{value!r} is read as a number and must save: {resp.response}")
        book.refresh_from_db()
        assert_eq(book.order_priority, stored, f"{value!r} must be stored as before")


@th.django_unit_test("a value that is no number is a 400 for a float and a decimal column too")
def test_no_number_float_and_decimal(opts):
    from mojo import errors as me
    from mojo.apps.account.models import GeoLocatedIP
    from mojo.apps.dnsman.models import DomainPurchase

    for model, key, values, reason in (
            (GeoLocatedIP, "latitude", ([1], {"a": 1}, "abc", "1,5"), "must be a number"),
            (GeoLocatedIP, "firewall_generation", ([1], "abc"), "must be a whole number"),
            (DomainPurchase, "price", ([1], [], {"a": 1}, "abc", "1,5", " ", "sNaN"), "must be a number"),
            # Python reads a list of sign, digits and exponent as a decimal.
            (DomainPurchase, "price", ("1e-20000", "0e-20000", [0, [1], -20000]),
             "cannot have more than 16383 decimal places"),
            (DomainPurchase, "price", ([1, [9] * 12, 0],), "cannot have more than 7 digits before the decimal point")):
        for value in values:
            row = model()
            # REST may not write some of these columns; the save path is the same.
            row.get_no_save_fields = lambda: []
            err = _saved_by(row, {key: value})
            assert_true(isinstance(err, me.ValueException) and err.status == 400,
                        f"{key} {value!r} must be a 400, got {err!r}")
            assert_eq(err.reason, f"{key} {reason}", f"{value!r}: the error must name the field")
            assert_true(err.__suppress_context__, "a message that quotes the value must not reach the stack trace")


@th.django_unit_test("a wrong type our own code supplied, or an error of our own, is not the caller's fault")
def test_own_wrong_type_stays(opts):
    from django.db.models import F
    from mojo.apps.docit.models import Book

    for body in ({"title": "ok"}, {"qty": [1]}, {"order_priority": 5}, {"order_priority": [2]}):
        err = _saved_by(_new_book(opts), body, {"order_priority": [1]})
        assert_true(isinstance(err, TypeError), f"{body}: our own list must stay unhandled, got {err!r}")

    def counted(title):
        book = _new_book(opts, title=f"{PREFIX}{title}")
        book.set_order_priority = lambda value: setattr(book, "order_priority", len(value))
        return book

    book = counted("counted")
    assert_eq(_saved_by(book, {"order_priority": [1, 2]}), None, "a list the model turns into a number must save")
    assert_eq(Book.objects.get(pk=book.pk).order_priority, 2, "the number the model made must be stored")
    book = _new_book(opts, title=f"{PREFIX}hooked")
    book.on_rest_pre_save = lambda changed, created: setattr(book, "order_priority", 3)
    assert_eq(_saved_by(book, {"order_priority": "abc"}), None, "text a hook replaces before the save must save")

    def broken():
        raise TypeError("our own bug")

    def added(opts):
        # An expression on the row is no number, but Django saves it.
        book = _new_book(opts)
        book.set_order_priority = lambda value: setattr(book, "order_priority", F("order_priority") + value["add"])
        return book

    for make, body in ((_new_book, {"order_priority": 5}), (added, {"order_priority": {"add": 2}}),
                       (lambda _: counted("broken"), {"order_priority": [1, 2]})):
        book = make(opts)
        book.atomic_save = broken
        err = _saved_by(book, body)
        assert_true(isinstance(err, TypeError), f"{body}: a bug of our own must stay unhandled, got {err!r}")


@th.django_unit_test("a number or a date our own code supplied is not the caller's fault")
def test_own_range_and_dates_stay(opts):
    from django.db import DataError
    from mojo import errors as me
    from mojo.apps.account.models import Group
    from mojo.apps.docit.models import Book

    big = 2 ** 31
    for body in ({"title": "ok"}, {"qty": big}, {"order_priority": 5}):
        err = _saved_by(_new_book(opts), body, {"order_priority": big})
        assert_true(isinstance(err, DataError), f"{body}: our own number must stay unhandled, got {err!r}")
    err = _saved_by(_new_book(opts), {"order_priority": big})
    assert_true(isinstance(err, me.ValueException), f"the number the request sent must be a 400, got {err!r}")
    capped = _new_book(opts, title=f"{PREFIX}capped")
    capped.set_order_priority = lambda number: setattr(capped, "order_priority", min(number, 100))
    assert_eq(_saved_by(capped, {"order_priority": big}), None, "a number the model caps itself must still save")
    assert_eq(Book.objects.get(pk=capped.pk).order_priority, 100, "the capped number must be stored")
    for value, kind in ((1e300, OverflowError), ([1], TypeError)):
        err = _saved_by(Group(name=f"{PREFIX}own", kind="organization"), {"name": "ok"}, {"last_activity": value})
        assert_true(isinstance(err, kind), f"our own date {value!r} must stay unhandled, got {err!r}")


@th.django_unit_test("a date out of range, or a value that is no date, is a 400 naming the field")
def test_date_out_of_range(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    group = Group.objects.create(name=f"{PREFIX}date", kind="organization")
    path = f"{URL}/{group.pk}"
    for value in ("1e300", "-1e300", HUGE, f'"{HUGE}"', '"9999-12-31T23:59:59-12:00"',
                  '"0001-01-01T00:00:00+12:00"', "[1]", '{"a": 1}', "99999999999999", '"junk"', '"99999-01-01"'):
        _assert_400(_post_raw(opts, '{"last_activity": %s}' % value, path=path),
                    "last_activity is not a valid date", value)
    group.refresh_from_db()
    assert_eq(group.last_activity, None, "a refused date must not be saved")
    for value in ("253402300799", '"0001-01-02T00:00:00Z"', '"2026-12-22"'):
        resp = _post_raw(opts, '{"last_activity": %s}' % value, path=path)
        assert_eq(resp.status_code, 200, f"{value} is a date and must save: {resp.response}")


def _nested(depth, kind="list"):
    return "[" * depth + "1" + "]" * depth if kind == "list" else '{"a": ' * depth + "1" + "}" * depth


@th.django_unit_test("JSON nested past the limit is a 400 and saves nothing, sent as JSON or as text")
def test_deep_json(opts):
    from mojo.apps.account.models import Group
    from mojo.decorators.limits import clear_rate_limits
    _login(opts)
    group = Group.objects.create(name=f"{PREFIX}deep", kind="organization")
    path = f"{URL}/{group.pk}"
    # 1100 is past the parser's own limit, where the whole body used to be dropped and answered 200.
    # 20000 is past what json.loads can parse, which a model may call before the framework does.
    for depth in (MAX_DEPTH + 1, 600, 1000, 1100, 3000, 20000):
        for kind in ("list", "dict"):
            deep = _nested(depth, kind)
            label = f"{kind} {depth}"
            _assert_400(_post_raw(opts, '{"name": "%sx", "metadata": {"b": %s}}' % (PREFIX, deep), path=path),
                        DEEP_MESSAGE, f"{label} as JSON")
            _assert_400(opts.client.post(path, {"name": f"{PREFIX}x", "metadata": '{"b": %s}' % deep}),
                        DEEP_MESSAGE, f"{label} as text")
            _assert_400(_post_raw(opts, '{"unknown": %s}' % deep, path=path), DEEP_MESSAGE, f"{label} unknown field")
    group.refresh_from_db()
    assert_eq((group.name, group.metadata), (f"{PREFIX}deep", {}), "nothing refused may be saved")
    _assert_400(_post_raw(opts, _nested(MAX_DEPTH + 1), path=path), DEEP_MESSAGE, "the body itself")
    _assert_400(opts.client.get(path, params={".".join(["a"] * (MAX_DEPTH + 2)): "1"}), DEEP_MESSAGE, "dotted name")
    clear_rate_limits(ip=IP, key="login")
    opts.client.logout()
    _assert_400(_post_raw(opts, '{"username": "x", "password": %s}' % _nested(600), path="/api/login"),
                DEEP_MESSAGE, "outside the model REST path")
    # This public route refuses bad input inside its own limiter, and files no incident for it.
    resp = _post_raw(opts, '{"category": "frontend:bi4", "message": "m", "group": %s}' % _nested(600),
                     path="/api/incident/event/client")
    assert_eq(resp.status_code, 400, f"a crash report nested too deeply must be refused: {resp.response}")
    assert_true("category" in str(resp.response.get("error")), f"the route itself must answer: {resp.response}")


@th.django_unit_test("deep JSON text a model or a view unpacks itself is a 400 too")
def test_deep_text_unpacked_elsewhere(opts):
    from objict import objict
    from mojo import errors as me
    from mojo.apps.account.models import Group
    from mojo.apps.chat.models import ChatRoom
    from mojo.apps.fileman.models import File
    from mojo.apps.filevault.models import VaultData, VaultFile
    from mojo.apps.incident.models import RuleSet
    from mojo.decorators.http import _call_view
    from mojo.models.rest import ACTIVE_REQUEST
    _login(opts)
    room = ChatRoom.objects.create(name=f"{PREFIX}room", kind="group", group_id=opts.bi4_group_id,
                                   user_id=opts.bi4_user_id)
    for depth in (MAX_DEPTH + 1, 600, 20000):
        text = '{"b": %s}' % _nested(depth)
        _assert_400(opts.client.put(f"/api/chat/room/{room.pk}", {"rules": text}), DEEP_MESSAGE, f"room {depth}")
        body = {"name": f"{PREFIX}deep", "category": PREFIX, "metadata": text}
        _assert_400(opts.client.post("/api/incident/event/ruleset", body), DEEP_MESSAGE, f"rule set {depth}")
        request = objict(DATA=objict(metadata=text), user=None, group=None)

        def view(request):
            File()._save_metadata_from_api(request.DATA.metadata)

        token = ACTIVE_REQUEST.set(request)
        try:
            _call_view(view, request, (), {})
            err = None
        except Exception as raised:
            err = raised
        finally:
            ACTIVE_REQUEST.reset(token)
        assert_true(isinstance(err, me.ValueException) and DEEP_MESSAGE in err.reason,
                    f"file metadata {depth} levels deep must be a 400, got {err!r}")
        try:
            VaultFile.create_from_file(None, f"{PREFIX}deep", request=objict(DATA=objict()), metadata=text)
            err = None
        except Exception as raised:
            err = raised
        assert_true(err is not None and not isinstance(err, me.ValueException),
                    f"metadata our own code passes is not the caller's fault, got {err!r}")
        body = {"group": opts.bi4_group_id, "name": f"{PREFIX}deep", "data": text}
        _assert_400(opts.client.post("/api/filevault/data/store", body), DEEP_MESSAGE, f"vault data {depth}")
        try:
            VaultFile.create_from_file(None, f"{PREFIX}deep", request=request)
            err = None
        except Exception as raised:
            err = raised
        assert_true(isinstance(err, me.ValueException) and DEEP_MESSAGE in err.reason,
                    f"vault file metadata {depth} levels deep must be a 400, got {err!r}")
    assert_eq(RuleSet.objects.filter(name=f"{PREFIX}deep").count(), 0, "a refused rule set must leave no row")
    assert_eq(VaultData.objects.filter(name=f"{PREFIX}deep").count(), 0, "refused vault data must leave no row")

    room.refresh_from_db()
    assert_true("b" not in room.rules, f"refused rules must not be saved: {str(room.rules)[:80]}")
    room.delete()

    # A view may put what it unpacked back into the request.
    for depth, refused in ((MAX_DEPTH, False), (MAX_DEPTH + 1, True)):
        value = json.loads(_nested(depth, "dict"))
        err = _saved_by(Group(name=f"{PREFIX}deep{depth}", kind="organization"), {"metadata": value})
        assert_eq(isinstance(err, me.ValueException), refused, f"unpacked by a view, {depth} levels: got {err!r}")

    def endless(request):
        return endless(request)

    # Our own deep value or runaway recursion is not the caller's fault.
    own = 1
    for _ in range(MAX_DEPTH + 50):
        own = {"a": own}
    err = _saved_by(Group(name=f"{PREFIX}own", kind="organization"), {"name": "ok"}, {"metadata": own})
    assert_eq(err, None, "deep JSON our own code saves must keep working")
    for data in ({"name": "ok"}, {"name": "[" * 150}, {"name": '"' + "[" * 300 + '"'}, {"name": "[]" * 300}):
        try:
            _call_view(endless, objict(DATA=objict(data)), (), {})
            err = None
        except Exception as raised:
            err = raised
        assert_true(isinstance(err, RecursionError), f"{data}: our own recursion must stay unhandled, got {err!r}")


@th.django_unit_test("text full of brackets is only text, and is saved")
def test_brackets_in_text_saved(opts):
    _login(opts)
    book = _new_book(opts, title=f"{PREFIX}brackets")
    book.save()
    text = "[" * 5000
    resp = opts.client.post(f"{BOOK_URL}/{book.pk}", {"description": text, "config": json.dumps({"a": text})})
    assert_eq(resp.status_code, 200, f"brackets in text must save: {resp.response}")
    book.refresh_from_db()
    assert_eq((book.description, dict(book.config)), (text, {"a": text}), "the text must be stored as sent")


@th.django_unit_test("a number with too many digits to parse is a 400, not an empty request")
def test_endless_digits(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    for number in ("9" * 5000, "-" + "9" * 5000):
        _assert_400(_post_raw(opts, '{"name": "%sdigits", "metadata": {"a": %s}}' % (PREFIX, number)),
                    "A number has too many digits", "5000 digits")
    assert_eq(Group.objects.get(pk=opts.bi4_group_id).name, opts.bi4_group_name, "nothing refused may be saved")


@th.django_unit_test("JSON nested up to the limit saves, reads back, and may sit in a refused request")
def test_deepest_json_allowed(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    group = Group.objects.create(name=f"{PREFIX}deepest", kind="organization")
    path = f"{URL}/{group.pk}"
    for kind in ("list", "dict"):
        metadata = '{"b": %s}' % _nested(MAX_DEPTH - 1, kind)
        for label, resp in (("JSON", _post_raw(opts, '{"metadata": %s}' % metadata, path=path)),
                            ("text", opts.client.post(path, {"metadata": metadata})),
                            ("read", opts.client.get(path)),
                            ("list", opts.client.get(URL, params={"name": group.name}))):
            assert_eq(resp.status_code, 200, f"{kind} {label}: the deepest JSON allowed must work: {resp.response}")
        group.refresh_from_db()
        assert_eq(group.metadata, json.loads(metadata), f"{kind}: it must be stored as sent")
        _assert_400(_post_raw(opts, '{"graph": "nope", "metadata": %s}' % metadata, path=path), "Unknown graph", kind)


@th.django_unit_test("a request nested too deeply never reaches the view, and its incident can be saved")
def test_deep_request_refused(opts):
    from django.test import RequestFactory
    from mojo import errors as me
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event
    from mojo.decorators.http import _call_view, handles_invalid_group
    from mojo.helpers.request_parser import parse_request_data

    def view(request):
        return dict(request.DATA)

    @handles_invalid_group
    def own_limiter(request):
        return dict(request.DATA)

    def parsed(body):
        request = RequestFactory().post("/x", data=body, content_type="application/json")
        request.DATA = parse_request_data(request)
        return request

    for depth in (MAX_DEPTH + 1, 1000):
        request = parsed('{"name": "ok", "rows": [1, {"a": 2}], "bad": %s}' % _nested(depth, "dict"))
        # The incident copies the request, and this one is filed before any route limit runs.
        note = {"_json_parse_error": f"JSON cannot be {DEEP_MESSAGE}"}
        assert_eq(dict(request.DATA), note, "nothing of the body may be kept")
        try:
            _call_view(view, request, (), {})
            err = None
        except Exception as raised:
            err = raised
        assert_true(isinstance(err, me.ValueException) and err.status == 400, f"depth {depth}: got {err!r}")
        # A public route that refuses bad input inside its own limiter keeps doing so.
        assert_eq(_call_view(own_limiter, request, (), {}), note, "a marked route must be called")
        category = f"{PREFIX}{_uuid.uuid4().hex[:12]}"
        event = reporter.record_event("deep", category=category, group=None, request_data=request.DATA)
        try:
            assert_eq(Event.objects.get(pk=event.pk).metadata["request_data"], note,
                      "the incident must say what was wrong with the body")
        finally:
            Event.objects.filter(category=category).delete()
    fine = parsed('{"a": %s}' % _nested(MAX_DEPTH))
    assert_true("a" in _call_view(view, fine, (), {}), "a value at the limit must reach the view")


@th.django_unit_test("only a refused character the request sent becomes a 400; other database errors stay")
def test_other_data_errors_stay(opts):
    from django.db import DataError, connection
    from objict import objict
    from psycopg import errors as pg
    from mojo import errors as me
    from mojo.decorators.http import _call_view

    nul_text = pg.DataError("PostgreSQL text fields cannot contain NUL (0x00) bytes")
    nul_json = pg.UntranslatableCharacter("unsupported Unicode escape sequence")
    too_long = pg.StringDataRightTruncation("value too long for type character varying(32)")
    clean = {"name": "ok"}
    dirty = {"rows": [{"name": "a\u0000"}]}
    broken = {"rows": [{"name": f"a{SURROGATE}"}]}

    def database_error(sql, value):
        with connection.cursor() as cursor:
            try:
                cursor.execute(sql, [value])
            except DataError as err:
                return err.__cause__

    def encode_error(text, codec):
        try:
            text.encode(codec)
        except UnicodeEncodeError as err:
            return err

    def raised(cause, data):
        def view(request):
            if isinstance(cause, UnicodeEncodeError):
                raise cause
            raise DataError(str(cause)) from cause
        try:
            _call_view(view, objict(DATA=objict(data)), (), {})
        except Exception as err:
            return err

    for cause in (nul_text, nul_json):
        err = raised(cause, dirty)
        assert_true(isinstance(err, me.ValueException) and err.status == 400,
                    f"{cause!r} on a request with a NUL must be a 400, got {err!r}")
        assert_true(err.__suppress_context__, "the database's message must not reach the stack trace")
        assert_true(isinstance(raised(cause, clean), DataError),
                    f"{cause!r} the request did not cause must stay unhandled")
    assert_true(isinstance(raised(too_long, dirty), DataError),
                "a NUL elsewhere in the request must not hide an unrelated database error")

    text = encode_error(SURROGATE, "utf-8")
    in_json = database_error("SELECT %s::jsonb", json.dumps({"a": SURROGATE}))
    for cause in (text, in_json):
        err = raised(cause, broken)
        assert_true(isinstance(err, me.ValueException) and err.status == 400,
                    f"{cause!r} on a request with a lone surrogate must be a 400, got {err!r}")
        assert_true(err.__suppress_context__, "the refused text must not reach the stack trace")
        assert_true(not isinstance(raised(cause, clean), me.ValueException),
                    f"{cause!r} the request did not cause must not be blamed on it")
    nan = database_error("SELECT %s::jsonb", json.dumps({"a": float("nan")}))
    for cause in (too_long, nul_text, nan, database_error("SELECT %s::uuid", "json")):
        assert_true(isinstance(raised(cause, broken), DataError),
                    f"a surrogate elsewhere in the request must not hide {cause!r}")
    too_late = pg.DataError("timestamp too large (after year 10K)")
    assert_true(isinstance(raised(too_late, dirty), DataError),
                "a NUL elsewhere in the request must not hide another error the driver raised")

    # A setter or a view may parse JSON sent as text; the request then holds only the escape.
    for cause, text_sent in ((nul_json, {"a": "\u0000"}), (in_json, {"a": SURROGATE}), (in_json, {"a": "\ude00\ud83d"})):
        err = raised(cause, {"metadata": json.dumps(text_sent)})
        assert_true(isinstance(err, me.ValueException),
                    f"{cause!r} from JSON sent as text {text_sent!a} must be a 400, got {err!r}")
    whole = {"metadata": json.dumps({"a": "\U0001f600"})}
    assert_true(isinstance(raised(in_json, whole), DataError),
                "the escapes of a whole pair are not a lone surrogate, so the request is not at fault")
    other = encode_error("\u00e9", "ascii")
    assert_true(raised(other, broken) is other, "another encoding error must be left alone")


@th.django_unit_test("bad text is found however deep the request nests it")
def test_deeply_nested(opts):
    from mojo.helpers.safe_text import NUL_REFUSED, SURROGATE_REFUSED, unstorable_reason
    from mojo.models.rest import _is_within
    for text, reason in (("a\u0000", NUL_REFUSED), (SURROGATE, SURROGATE_REFUSED), ("ok", None)):
        value = text
        for _ in range(3000):
            value = [{"a": value}]
        assert_eq(unstorable_reason(value), reason, f"wrong reason for {text!a} nested 6000 levels deep")
        assert_true(_is_within(value, text), "a value nested 6000 levels deep must be found")


@th.django_unit_test("a paging number past the bigint range is a 400 naming the parameter")
def test_paging_out_of_range(opts):
    _login(opts)
    for param, value in (("start", HUGE), ("offset", HUGE), ("size", HUGE), ("limit", HUGE),
                         ("start", str(BIGINT_MAX + 1)), ("size", str(BIGINT_MAX + 1))):
        _assert_400(opts.client.get(URL, params={param: value}), f"Invalid {param}:", f"{param}={value}")


@th.django_unit_test("a negative paging number is a 400 naming the parameter")
def test_paging_negative(opts):
    _login(opts)
    for params, name in (({"start": "-1"}, "start"), ({"size": "-1"}, "size"),
                         ({"start": "10", "size": "-5"}, "size"), ({"start": f"-{HUGE}"}, "start")):
        _assert_400(opts.client.get(URL, params=params), f"Invalid {name}:", f"paging {params}")


@th.django_unit_test("paging numbers inside the range keep working, up to the bigint limit")
def test_paging_in_range(opts):
    _login(opts)
    name = opts.bi4_group_name
    for params, rows in (({}, 1), ({"start": "0", "size": "5"}, 1), ({"size": "0"}, 0),
                         ({"start": str(BIGINT_MAX)}, 0), ({"size": str(BIGINT_MAX)}, 1),
                         ({"start": "1", "size": str(BIGINT_MAX)}, 0), ({"start": "abc"}, 1)):
        resp = opts.client.get(URL, params={"name": name, **params})
        assert_eq(resp.status_code, 200, f"paging {params}: expected 200, got {resp.status_code}: {resp.response}")
        assert_eq(len(resp.response["data"]), rows, f"paging {params}: wrong number of rows")
        assert_eq(resp.response["count"], 1, f"paging {params}: count must ignore paging")


@th.django_unit_test("an incident whose request body holds a lone surrogate can still be saved")
def test_incident_with_surrogate_saved(opts):
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event
    category = f"{PREFIX}{_uuid.uuid4().hex[:12]}"
    event = reporter.record_event(
        f"bad{SURROGATE}details", category=category, group=None,
        request_data={"name": f"a{SURROGATE}b", f"k{SURROGATE}": [{"y": "\udfff"}],
                      f"password{SURROGATE}": "bi4-secret", "pair": "\U0001f600"})
    try:
        saved = Event.objects.get(pk=event.pk)
        data = saved.metadata["request_data"]
        assert_eq(saved.details, "baddetails", "the surrogate must be dropped from the details")
        assert_eq(data["name"], "ab", "the rest of the value must be kept")
        assert_eq(data["k"], [{"y": ""}], "a key and a nested value must be cleaned too")
        assert_eq(data["pair"], "\U0001f600", "a whole pair must be kept")
        assert_true("bi4-secret" not in repr(saved.metadata),
                    "a surrogate in a sensitive key must not get its value past the redaction")
    finally:
        Event.objects.filter(category=category).delete()


@th.django_unit_test("an incident whose request body holds an infinite number can still be saved")
def test_incident_with_infinite_saved(opts):
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event
    category = f"{PREFIX}{_uuid.uuid4().hex[:12]}"
    inf, nan = float("inf"), float("nan")
    body = {"a": inf, "b": [{"c": -inf}, nan], "ok": 1.5}
    event = reporter.record_event("too big", category=category, group=None, request_data=body, score=nan)
    try:
        saved = Event.objects.get(pk=event.pk)
        assert_eq(saved.metadata["request_data"], {"a": "inf", "b": [{"c": "-inf"}, "nan"], "ok": 1.5},
                  "an infinite number must be kept as text, and the rest as sent")
        assert_eq(saved.metadata["score"], "nan", "a number our own code reported must be kept too")
    finally:
        Event.objects.filter(category=category).delete()


@th.django_unit_test("an incident whose request body holds a NUL can still be saved")
def test_incident_with_nul_saved(opts):
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event
    category = f"{PREFIX}{_uuid.uuid4().hex[:12]}"
    event = reporter.record_event(
        "bad\u0000details", category=category, group=None,
        request_data={"name": "a\u0000b", "k\u0000": ["x\u0000", {"y": "\u0000"}],
                      "password\u0000": "bi4-secret"},
        pair=("a\u0000", "b"))
    try:
        saved = Event.objects.get(pk=event.pk)
        assert_true("\u0000" not in repr(saved.metadata) and "\\x00" not in repr(saved.metadata),
                    f"no NUL may be stored: {saved.metadata}")
        assert_eq(saved.metadata["request_data"]["name"], "ab", "the rest of the value must be kept")
        assert_eq(saved.metadata["pair"], str(("a", "b")), "a tuple must be stored the way it always was")
        assert_true("bi4-secret" not in repr(saved.metadata),
                    "a NUL in a sensitive key must not get its value past the redaction")
    finally:
        Event.objects.filter(category=category).delete()
