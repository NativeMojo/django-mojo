from datetime import timedelta

from django.db import migrations
from django.utils import timezone


def track_existing_media(apps, schema_editor):
    database = schema_editor.connection.alias
    File = apps.get_model("fileman", "File")
    MediaSource = apps.get_model("fileman", "MediaSource")
    MediaRender = apps.get_model("fileman", "MediaRender")
    MediaBlobLease = apps.get_model("fileman", "MediaBlobLease")
    MediaBlobDeletion = apps.get_model("fileman", "MediaBlobDeletion")
    renders = MediaRender.objects.using(database)
    leases = MediaBlobLease.objects.using(database)
    deletions = MediaBlobDeletion.objects.using(database)

    # Rows claimed by an older render worker have a key but no independent
    # lease. Give that worker time to stop before the cleanup job may erase it.
    expires = timezone.now() + timedelta(hours=2)
    rendering = renders.exclude(state="ready").exclude(key__isnull=True)
    for key in rendering.values_list("key", flat=True).iterator(chunk_size=100):
        if key:
            leases.get_or_create(
                key=key, defaults={"purpose": "export", "expires": expires},
            )

    # A previous account deletion may have anonymized a personal marker.
    # Record physical cleanup before removing these inaccessible projects.
    markers = File.objects.using(database).filter(
        category="media_project", group__isnull=True, user__isnull=True,
    )
    while ids := list(markers.order_by("pk").values_list("pk", flat=True)[:50]):
        pinned = set(MediaSource.objects.using(database).filter(
            project_id__in=ids,
        ).values_list("key", flat=True))
        pinned.update(renders.filter(revision__project_id__in=ids).exclude(
            key__isnull=True,
        ).values_list("key", flat=True))
        pinned.difference_update(leases.filter(key__in=pinned).values_list("key", flat=True))
        deletions.bulk_create(
            [MediaBlobDeletion(key=key) for key in pinned if key], ignore_conflicts=True,
        )
        markers.filter(pk__in=ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("fileman", "0024_mediabloblease"),
    ]

    operations = [
        migrations.RunPython(track_existing_media, migrations.RunPython.noop),
    ]
