from django.apps import AppConfig


class BillingConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'mojo.apps.billing'
    verbose_name = 'Billing'

    def ready(self):
        self._warn_request_bodies()
        from .services import notices
        notices.listen()

    def _warn_request_bodies(self):
        """Without this setting a failed request files its body in an incident,
        which the customer's own group can read."""
        from mojo.helpers import logit, request
        path = f"{request.API_ROOT}/billing"
        if not request.host_label(path, request.host_sensitive_paths()):
            logit.warn("billing", f"add '{path}' to MOJO_SENSITIVE_BODY_PATHS")
