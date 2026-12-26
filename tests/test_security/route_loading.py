"""#14802: loading the routes reads MOJO_APPEND_SLASH once per process, and
happens while the worker starts instead of inside its first request.

Lives in this opt-in serial package because it swaps module attributes on the
route registry and the ASGI factory.
"""
import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
from unittest import mock

from testit import helpers as th
from testit.helpers import assert_eq, assert_true

SCRATCH = "scratch_routes_14802"


class _Settings:
    """Stands in for the settings helper and counts each key it is asked for."""

    def __init__(self, append_slash):
        self.append_slash = append_slash
        self.reads = []

    def get(self, name, default=None, **kwargs):
        self.reads.append(name)
        return self.append_slash if name == "MOJO_APPEND_SLASH" else default


def _register(patterns, append_slash):
    """Register throwaway GET routes; return (settings, module, absolute routes)."""
    from mojo.decorators import http

    module = types.ModuleType(SCRATCH)
    fake = _Settings(append_slash)
    methods = dict(http.URLPATTERN_METHODS)
    absolute_before = len(http.ABSOLUTE_URLPATTERNS)
    sys.modules[SCRATCH] = module
    http._reset_append_slash_cache()
    try:
        with mock.patch.object(http, "settings", fake):
            for pattern in patterns:
                def view(request):
                    return None
                view.__module__ = SCRATCH
                http.GET(pattern)(view)
        absolute = [str(p.pattern) for p in http.ABSOLUTE_URLPATTERNS[absolute_before:]]
    finally:
        del http.ABSOLUTE_URLPATTERNS[absolute_before:]
        http.URLPATTERN_METHODS.clear()
        http.URLPATTERN_METHODS.update(methods)
        sys.modules.pop(SCRATCH, None)
        http._reset_append_slash_cache()
    return fake, module, absolute


@th.django_unit_test("#14802: fifty routes read MOJO_APPEND_SLASH once, off or on")
def test_append_slash_read_once(opts):
    patterns = [f"scratch/{n}" for n in range(50)]
    for value in (False, True):
        fake, module, _absolute = _register(patterns, value)
        assert_eq(fake.reads.count("MOJO_APPEND_SLASH"), 1,
                  f"with the setting {value}, 50 routes must read it once per process")
        routes = [str(p.pattern) for p in module.urlpatterns]
        assert_eq(routes, [f"{p}/" if value else p for p in patterns],
                  f"with the setting {value}, every route must keep that answer")


@th.django_unit_test("#14802: two first registrations at once still read MOJO_APPEND_SLASH once")
def test_append_slash_read_once_across_threads(opts):
    from mojo.decorators import http

    reads = []

    def slow_get(name, default=None, **kwargs):
        reads.append(name)
        time.sleep(0.1)  # long enough for the other thread to find the cache empty
        return True

    answers = []
    together = threading.Barrier(2)

    def first_route():
        together.wait(timeout=10)
        answers.append(http._mojo_append_slash())

    http._reset_append_slash_cache()
    try:
        with mock.patch.object(http, "settings", types.SimpleNamespace(get=slow_get)):
            threads = [threading.Thread(target=first_route, daemon=True) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
    finally:
        http._reset_append_slash_cache()
    assert_eq(answers, [True, True], "both registrations must get the setting's value")
    assert_eq(reads, ["MOJO_APPEND_SLASH"], "overlapping registrations must share one read")


@th.django_unit_test("#14802: append-slash keeps an absolute route's leading slash off")
def test_append_slash_absolute_route(opts):
    _fake, _module, absolute = _register(["/scratch/x/", "/scratch/y"], True)
    assert_eq(absolute, ["scratch/x/", "scratch/y/"],
              "Django matches paths without the leading slash, so a route that "
              "gets it back can never match")


def _start(app):
    """Send the app the startup event a server sends before it accepts requests."""
    sent = []

    async def run():
        events = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

        async def receive():
            return events.pop(0)

        async def send(message):
            sent.append(message["type"])

        await app({"type": "lifespan"}, receive, send)

    asyncio.run(run())
    return sent


STARTED = ["lifespan.startup.complete", "lifespan.shutdown.complete"]


@th.django_unit_test("#14802: the routes load at worker startup, before any request")
def test_startup_warms_routes(opts):
    from django.conf import settings
    from django.urls import URLResolver
    from django.urls.resolvers import RegexPattern
    from mojo.apps.realtime import routing

    # A resolver of its own: the process's shared one may already be loaded.
    resolver = URLResolver(RegexPattern(r"^/"), settings.ROOT_URLCONF)
    with mock.patch("django.urls.get_resolver", return_value=resolver):
        app = routing.create_application()
        assert_true("url_patterns" not in resolver.__dict__,
                    "the server module is still importing here, so loading must wait")
        assert_eq(_start(app), STARTED, "the server must be told startup finished")
    assert_true(resolver.__dict__.get("url_patterns"),
                "the route list must be loaded once startup is complete")
    assert_true(any(len(table) for table in resolver._reverse_dict.values()),
                "the reverse lookup table must be built once startup is complete")


# A URLconf may import a view from the module the server imports. Loading the
# routes while that module is still importing waits on its import lock forever,
# so this runs in a process of its own with a time limit.
IMPORT_ORDER_SERVER = """
import asyncio
import os

from django.conf import settings
from mojo.helpers import paths

paths.LOG_ROOT = os.path.abspath("logs")
settings.configure(
    ALLOWED_HOSTS=["*"], ROOT_URLCONF="urls_14802", SECRET_KEY="test-only",
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=[], MIDDLEWARE=[])


async def main():
    import uvicorn

    config = uvicorn.Config("asgi_14802:application", log_level="critical")
    config.load()  # imports the module on the running loop, as a real server does
    lifespan = config.lifespan_class(config)
    await lifespan.startup()
    assert not lifespan.error_occurred, "the app must support the startup event"

    from django.urls import get_resolver
    print("warm", "url_patterns" in get_resolver().__dict__)

    sent = []
    request = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        if request:
            return request.pop()
        await asyncio.Event().wait()  # the client stays connected

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": "GET", "scheme": "http", "path": "/ready", "raw_path": b"/ready",
             "query_string": b"", "headers": [(b"host", b"localhost")],
             "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
    await config.loaded_app(scope, receive, send)
    print("status", sent[0]["status"])
    await lifespan.shutdown()


asyncio.run(main())
"""


@th.django_unit_test("#14802: a URLconf that imports the server module cannot hang the worker")
def test_startup_survives_urlconf_importing_asgi_module(opts):
    import mojo

    with tempfile.TemporaryDirectory(prefix="testit_14802.") as where:
        files = {
            "asgi_14802.py": """
                from django.http import HttpResponse

                def ready(request):
                    return HttpResponse("ready")

                from mojo.apps.realtime.routing import create_application
                application = create_application()
                """,
            "urls_14802.py": """
                from django.urls import path
                from asgi_14802 import ready
                urlpatterns = [path("ready", ready)]
                """,
            "serve_14802.py": IMPORT_ORDER_SERVER,
        }
        for name, text in files.items():
            with open(os.path.join(where, name), "w") as handle:
                handle.write(textwrap.dedent(text))
        source = os.path.dirname(os.path.dirname(os.path.abspath(mojo.__file__)))
        env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
        env["PYTHONPATH"] = os.pathsep.join([where, source])
        try:
            done = subprocess.run([sys.executable, "serve_14802.py"], cwd=where, env=env,
                                  capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            raise AssertionError("the worker never finished starting") from None
    assert_eq(done.returncode, 0, f"the worker must start and answer: {done.stderr[-2000:]}")
    assert_eq(done.stdout.split("\n")[:2], ["warm True", "status 200"],
              "the routes must be loaded before the first request, which must succeed")


@th.django_unit_test("#14802: warming can read the database inside a server's event loop")
def test_warm_routes_can_query_inside_event_loop(opts):
    from mojo.apps.account.models import Setting
    from mojo.apps.realtime import routing

    # uvicorn imports the application on its running loop, where Django refuses
    # every query. A refused read would silently drop a setting kept only in the
    # database, and the append-slash answer is then held for the whole process.
    answers = []

    class Resolver:
        reverse_dict = {}

        @property
        def url_patterns(self):
            answers.append(Setting.objects.filter(key="NO_SUCH_KEY_14802").exists())
            return []

    async def serve():
        await routing._warm_routes()

    with mock.patch("django.urls.get_resolver", return_value=Resolver()), \
            mock.patch("mojo.helpers.logit.error") as logged:
        asyncio.run(serve())
    assert_eq(answers, [False],
              f"a route module must be able to read the database, logged {logged.call_args_list}")


@th.django_unit_test("#14802: a broken route module is logged once and the worker still starts")
def test_warm_routes_failure_is_not_fatal(opts):
    from mojo.apps.realtime import routing

    with mock.patch("django.urls.get_resolver", side_effect=RuntimeError("broken urls")), \
            mock.patch("mojo.helpers.logit.error") as logged:
        sent = _start(routing.create_application())
    assert_eq(sent, STARTED, "the worker must still start")
    assert_eq(logged.call_count, 1, "the failure must be logged exactly once")


@th.django_unit_test("#14802: a worker that cannot start the loading thread logs once and starts")
def test_warm_routes_thread_failure_is_not_fatal(opts):
    from mojo.apps.realtime import routing

    app = routing.create_application()
    start = threading.Thread.start
    refused = []

    def refuse_first(thread):
        if not refused:
            refused.append(thread)
            raise RuntimeError("can't start new thread")
        start(thread)  # asyncio.run needs one of its own to shut down

    with mock.patch("threading.Thread.start", refuse_first), \
            mock.patch("mojo.helpers.logit.error") as logged:
        sent = _start(app)
    assert_eq(len(refused), 1, "the loading thread must have been refused")
    assert_eq(sent, STARTED, "the worker must still start")
    assert_eq(logged.call_count, 1, "the failure must be logged exactly once")


@th.django_unit_test("#14802: MOJO_WARM_ROUTES=False leaves the routes to the first request")
def test_warm_routes_opt_out(opts):
    from mojo.apps.realtime import routing

    off = types.SimpleNamespace(get_static=lambda name, default=None, kind=None: False)
    with mock.patch("mojo.helpers.settings.settings", off), \
            mock.patch("django.urls.get_resolver") as resolver:
        sent = _start(routing.create_application())
    assert_eq(sent, STARTED, "the worker must start either way")
    assert_eq(resolver.call_count, 0, "switched off, startup must not touch the routes")
