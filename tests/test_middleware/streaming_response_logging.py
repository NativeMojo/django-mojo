"""
Regression tests: a streamed response must get through LoggerMiddleware.

A StreamingHttpResponse has no `content`. The middleware read it anyway, so any
logged path that streams answered 500. The one people met first was a CSV
export of more than 1,000 rows, which is where the CSV formatter switches to a
streamed body.
"""
import uuid

from testit import helpers as th

TESTIT_TIER = "bug"

USERNAME = "stream_log_viewer"
PWORD = "stream##mojo99"
KIND_PREFIX = "stream_log_test:"
OVER_THRESHOLD = 1001


@th.django_unit_setup()
def setup_streamed_export(opts):
    from mojo.apps.account.models import User
    from mojo.apps.logit.models import Log

    User.objects.filter(username=USERNAME).delete()
    user = User(username=USERNAME, email=f"{USERNAME}@example.com")
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.save()
    user.save_password(PWORD)
    user.add_permission("view_logs")

    Log.objects.filter(kind__startswith=KIND_PREFIX).delete()
    opts.kind = f"{KIND_PREFIX}{uuid.uuid4().hex}"
    Log.objects.bulk_create(
        [Log(kind=opts.kind, path=f"/row/{i}") for i in range(OVER_THRESHOLD)])


def _middleware(response):
    """LoggerMiddleware over a fixed response, writing no Log rows."""
    from mojo.middleware.logging import LoggerMiddleware

    middleware = LoggerMiddleware(lambda request: response)
    middleware.queue_log = lambda *args: None
    return middleware


def _request():
    from django.test import RequestFactory
    from objict import objict

    request = RequestFactory().get("/api/streamed/thing")
    request.DATA = objict()
    return request


def _streamed(status=200):
    """A streamed response, and the list its body appends to once it is read."""
    from django.http import StreamingHttpResponse

    read = []

    def body():
        for chunk in (b"first,", b"second"):
            read.append(chunk)
            yield chunk

    return StreamingHttpResponse(body(), status=status), read


def _debug_all_log_content(middleware, request, response):
    """get_response_log_content as it behaves with LOGIT_DEBUG_ALL on, run on a
    private copy of the module globals so no other test sees the setting."""
    import types

    method = type(middleware).get_response_log_content
    debug = types.FunctionType(
        method.__code__, {**method.__globals__, "LOGIT_DEBUG_ALL": True})
    return debug(middleware, request, response)


@th.django_unit_test("a CSV export just over the streaming limit downloads every row")
def test_csv_export_over_threshold(opts):
    from mojo.apps.logit.models import Log

    assert opts.client.login(USERNAME, PWORD), "the export viewer must be able to log in"
    try:
        resp = opts.client.get("/api/logs", params={
            "kind": opts.kind, "download_format": "csv"})
    finally:
        opts.client.logout()
        Log.objects.filter(kind=opts.kind).delete()
    assert resp.status_code == 200, \
        f"a {OVER_THRESHOLD}-row CSV export must download, got {resp.status_code}: {str(resp.response)[:200]}"
    lines = resp.response.splitlines()
    assert len(lines) == OVER_THRESHOLD + 1, \
        f"the export must hold a header and {OVER_THRESHOLD} rows, got {len(lines)} lines"


@th.django_unit_test("a streamed response passes the middleware with its body unread")
def test_streamed_response_passes_through(opts):
    # 200 and an error take different branches in should_log_full_content.
    for status in (200, 404):
        response, read = _streamed(status)
        middleware = _middleware(response)
        request = _request()

        assert middleware(request) is response, f"{status}: the view's own response must come back"
        logged = middleware.get_response_log_content(request, response)
        assert logged == f"Response: {status}, streamed", \
            f"{status}: a streamed response must log a short summary, got {logged!r}"
        assert read == [], f"{status}: logging must not read the streamed body, it read {read}"
        body = b"".join(response.streaming_content)
        assert body == b"first,second", f"{status}: the client must still get the whole body, got {body!r}"


@th.django_unit_test("LOGIT_DEBUG_ALL also logs only a summary of a streamed response")
def test_streamed_response_debug_all(opts):
    from django.http import HttpResponse

    response, read = _streamed()
    middleware = _middleware(response)
    logged = _debug_all_log_content(middleware, _request(), response)
    assert logged == "Response: 200, streamed", \
        f"debug logging must summarise a streamed response, got {logged!r}"
    assert read == [], f"debug logging must not read the streamed body, it read {read}"

    ordinary = HttpResponse(b"x" * 5000)
    ordinary.log_context = {"endpoint": "list"}
    logged = _debug_all_log_content(middleware, _request(), ordinary)
    assert logged == ordinary.content, "debug logging must still log an ordinary body in full"


@th.django_unit_test("log_context on a streamed response is what gets logged")
def test_streamed_response_log_context(opts):
    import json

    response, read = _streamed()
    response.log_context = {"endpoint": "export", "count": 3}
    logged = _middleware(response).get_response_log_content(_request(), response)
    assert json.loads(logged) == response.log_context, \
        f"log_context must be logged for a streamed response, got {logged!r}"
    assert read == [], f"log_context logging must not read the streamed body, it read {read}"


@th.django_unit_test("ordinary responses are logged as before")
def test_ordinary_responses_unchanged(opts):
    import json
    from django.http import HttpResponse
    from mojo.middleware.logging import LOGIT_MAX_RESPONSE_SIZE

    def logged(response):
        return _middleware(response).get_response_log_content(_request(), response)

    big = b"x" * (LOGIT_MAX_RESPONSE_SIZE + 1)
    assert logged(HttpResponse(b"small")) == b"small", "a small body must be logged in full"
    assert logged(HttpResponse(big)) == f"Response: 200, Size: {len(big)} bytes", \
        "a large body must be logged as its size"
    assert logged(HttpResponse(big, status=400)) == big, "an error body must be logged in full"

    response = HttpResponse(big)
    response.log_context = {"endpoint": "list", "count": 3}
    assert json.loads(logged(response)) == response.log_context, "log_context must replace the body"
