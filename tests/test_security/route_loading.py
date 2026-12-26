"""#14802: loading the routes reads MOJO_APPEND_SLASH once per process, and
happens while the worker starts instead of inside its first request.

Lives in this opt-in serial package because it swaps module attributes on the
route registry and the ASGI factory.
"""
import asyncio
import sys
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


@th.django_unit_test("#14802: append-slash keeps an absolute route's leading slash off")
def test_append_slash_absolute_route(opts):
    _fake, _module, absolute = _register(["/scratch/x/", "/scratch/y"], True)
    assert_eq(absolute, ["scratch/x/", "scratch/y/"],
              "Django matches paths without the leading slash, so a route that "
              "gets it back can never match")


@th.django_unit_test("#14802: create_application loads the routes before any request")
def test_create_application_warms_routes(opts):
    from django.urls import get_resolver
    from mojo.apps.realtime import routing

    resolver = get_resolver()
    resolver.__dict__.pop("url_patterns", None)
    resolver._populated = False
    routing.create_application()
    assert_true("url_patterns" in resolver.__dict__,
                "the route list must be loaded once the application exists")
    assert_true(resolver._populated,
                "the reverse lookup tables must be built once the application exists")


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
        routing._warm_routes()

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
        app = routing.create_application()
    assert_true(isinstance(app, routing.ProtocolTypeRouter),
                f"the worker must still get its application, got {app!r}")
    assert_eq(logged.call_count, 1, "the failure must be logged exactly once")


@th.django_unit_test("#14802: MOJO_WARM_ROUTES=False leaves the routes to the first request")
def test_warm_routes_opt_out(opts):
    from mojo.apps.realtime import routing

    off = types.SimpleNamespace(get_static=lambda name, default=None, kind=None: False)
    with mock.patch("mojo.helpers.settings.settings", off), \
            mock.patch("django.urls.get_resolver") as resolver:
        routing._warm_routes()
    assert_eq(resolver.call_count, 0, "switched off, startup must not touch the routes")
