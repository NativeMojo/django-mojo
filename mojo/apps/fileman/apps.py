from django.apps import AppConfig


class FilemanConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'mojo.apps.fileman'
    verbose_name = 'File Manager'

    def ready(self):
        """
        Perform initialization tasks when the app is ready
        """
        # Write-time validation for the admin-configurable rendition options
        # (global and per group), on REST and Setting.set alike. The schema
        # lives in renderer/config.py; the renderer modules are imported
        # lazily inside the validators, after every app is loaded.
        from mojo.apps.account.models import Setting
        from mojo.apps.fileman.renderer import config
        Setting.register_validator(
            config.CATEGORY_KEYS["image"], config.validate_image, global_only=False)
        Setting.register_validator(
            config.CATEGORY_KEYS["video"], config.validate_video, global_only=False)
        Setting.register_validator(
            config.CATEGORY_KEYS["document"], config.validate_document, global_only=False)
        Setting.register_validator(
            config.VIDEO_ENGINE_KEY, config.validate_engine, global_only=True)
        # The platform cap on a CDN signed link's lifetime (maestro #8250).
        from mojo.apps.fileman.services import cdn
        Setting.register_validator(
            cdn.MAX_EXPIRES_IN_KEY, cdn.validate_max_expires_in, global_only=True)
        # One distribution serves every group on a bucket, so the CORS
        # response headers policy is global only (maestro #8286).
        Setting.register_validator(
            cdn.RESPONSE_HEADERS_POLICY_KEY, cdn.validate_response_headers_policy,
            global_only=True)
        # Each finished upload in a group with reading on is queued for the
        # reading job (maestro #12682).
        from mojo.apps.fileman import signals
        from mojo.apps.fileman.services import reading
        signals.file_completed.connect(
            reading.on_file_completed, dispatch_uid="fileman.reading")

        from django.db.models.signals import post_delete, pre_delete
        from mojo.apps.fileman.models import MediaSource, MediaRender
        from mojo.apps.fileman.services.media_storage import remember_deleted_object
        for model in (MediaSource, MediaRender):
            post_delete.connect(
                remember_deleted_object, sender=model,
                dispatch_uid=f"fileman.private-media-delete.{model._meta.label_lower}",
            )

        from mojo.apps.account.models import User
        from mojo.apps.fileman.services.media_projects import remove_personal_projects
        pre_delete.connect(
            remove_personal_projects, sender=User,
            dispatch_uid="fileman.remove-personal-projects",
        )
