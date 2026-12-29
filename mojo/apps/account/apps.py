from django.apps import AppConfig as BaseAppConfig

class AppConfig(BaseAppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'mojo.apps.account'

    def ready(self):
        # A bad MOJO_SENSITIVE_BODY_PATHS stops startup rather than the first
        # request (which would otherwise fail closed and mask every path).
        self._check_sensitive_body_paths()
        # A bad WEBAPP_ALLOWED_ORIGINS stops startup: it decides where token
        # links may point.
        self._check_webapp_allowed_origins()
        # Import the protected-setting registry at startup so downstream apps
        # can extend one stable boundary from their own AppConfig.ready().
        from mojo.apps.account.services import system_settings  # noqa: F401
        from mojo.apps.account.services import admin_settings
        admin_settings.register_core_descriptors()
        self._register_metric_gauges()
        from mojo.helpers.settings import settings
        from mojo.deploy import config_override
        config_override.load_schema_modules(
            settings.get_static("ADMIN_FLEET_CONFIG_SCHEMA_MODULES", []))
        # A bad LLM_HOST_FEATURES stops startup rather than the first call.
        from mojo.helpers import llm
        llm.feature_names()
        if settings.is_app_installed("django.contrib.admin"):
            self.unregister_apps()
        self._warn_dev_bypass()

    def _register_metric_gauges(self):
        """Count active users and groups when the gauges are read, so the
        totals are right however the rows were written (maestro #4880)."""
        from mojo.apps import metrics
        from mojo.apps.account.models import Group, User
        metrics.register_gauge(
            "total_users", lambda: User.objects.filter(is_active=True).count())
        metrics.register_gauge(
            "total_groups", lambda: Group.objects.filter(is_active=True).count())

    def _check_sensitive_body_paths(self):
        from mojo.helpers import request
        request.host_sensitive_paths()

    def _check_webapp_allowed_origins(self):
        from mojo.apps.account.utils import webapp_url
        webapp_url.allowed_origins()

    def unregister_apps(self):
        from django.contrib import admin
        from django.contrib.auth.models import Group
        for model in [Group]:
            admin.site.unregister(model)

    def _warn_dev_bypass(self):
        """Loud-log when AUTH_PHONE_VERIFY_DEV_BYPASS_CODE is set, so
        operators see the misconfiguration in prod startup logs if they
        forget to unset it."""
        from mojo.helpers.settings import settings
        from mojo.helpers import logit
        bypass = settings.get_static("AUTH_PHONE_VERIFY_DEV_BYPASS_CODE", "")
        if bypass:
            logit.warn(
                "account",
                "AUTH_PHONE_VERIFY_DEV_BYPASS_CODE is SET — phone-register "
                "verify endpoint will accept a fixed bypass code. This must "
                "ONLY be set in dev/test environments.")
