"""Project list, scoped lookup and editing actions."""

from django.core.files.uploadedfile import UploadedFile

import mojo.decorators as md
from mojo import errors
from ..models import MediaProject
from ..services import media_projects, media_renders


ACTIONS = {
    "add_source": (media_projects.add_file_source, ("file_id",)),
    "save_revision": (media_projects.save_revision, ("base_revision_id", "manifest")),
    "copy_revision": (media_projects.copy_revision, ("revision_id", "name", "group_id")),
    "request_render": (media_renders.request_render, ("revision_id", "preset")),
    "rename": (media_projects.rename_project, ("name",)),
}


@md.URL("media/project")
@md.URL("media/project/<int:pk>")
@md.custom_security("requires an active user and exact Media Project scope")
def on_media_project(request, pk=None):
    media_projects.actor(request)
    if request.method == "GET":
        return media_projects.list_projects(request) if pk is None else media_projects.get_project(request, pk)
    if request.method != "POST":
        raise errors.ValueException("Method not allowed", 405, 405)

    data = request.DATA
    if pk is None:
        if not {"name", "kind"} <= data.keys() or data.keys() - {"name", "kind", "group_id"}:
            raise errors.ValueException("Use name, kind and optional group_id")
        return media_projects.create_project(
            request, name=data["name"], kind=data["kind"], group_id=data.get("group_id"),
        )
    if "upload_source" in data:
        files = data.get("files", {})
        upload = files.get("file") if isinstance(files, dict) else None
        if (data.keys() != {"upload_source", "files"} or not isinstance(files, dict)
                or files.keys() != {"file"} or not isinstance(upload, UploadedFile)):
            raise errors.ValueException("A single multipart file is required")
        return media_projects.import_source(
            request, pk, upload, name=upload.name, content_type=upload.content_type,
        )
    if len(data) != 1:
        raise errors.ValueException("Send one Media Project action")
    action = next(iter(data))
    if action == "delete" and data[action] is True:
        return media_projects.delete_project(request, pk)
    for_action = ACTIONS.get(action)
    if for_action is None:
        raise errors.ValueException("Unsupported Media Project action")
    handler, fields = for_action
    value = data[action]
    if not isinstance(value, dict) or value.keys() - set(fields):
        raise errors.ValueException("Invalid Media Project action parameters")
    required = set(fields) - ({"group_id"} if action == "copy_revision" else set())
    if not required <= value.keys():
        raise errors.ValueException("Missing Media Project action parameters")
    try:
        return handler(request, pk, **value)
    except media_projects.RevisionConflict as conflict:
        return MediaProject.rest_error_response(
            request, 409, error="revision_conflict", head_revision_id=conflict.head_revision_id,
        )
