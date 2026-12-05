from django.apps import AppConfig


class FilemanSearchConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'mojo.apps.fileman_search'
    verbose_name = 'File Search'

    def ready(self):
        # A changed summary, state or tags re-makes the file's fingerprint; a
        # renamed or deleted tag marks fingerprints stale (maestro #12683).
        # Receivers only publish; the work runs on the `reading` channel.
        from mojo.apps.fileman import signals
        from mojo.apps.fileman_search.services import fingerprints
        signals.file_described.connect(
            fingerprints.on_file_described, dispatch_uid="fileman_search.described")
        signals.file_tag_changed.connect(
            fingerprints.on_tag_changed, dispatch_uid="fileman_search.tag_changed")
