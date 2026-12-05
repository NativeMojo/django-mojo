from mojo import decorators as md
from mojo.apps.fileman.models import File, FileManager, FileRendition, FileTag


@md.URL('manager')
@md.URL('manager/<int:pk>')
@md.uses_model_security(FileManager)
def on_filemanager(request, pk=None):
    return FileManager.on_rest_request(request, pk)

@md.GET('file/search')
@md.uses_model_security(File)
def on_file_search(request):
    # Search by words and meaning (maestro #12683). It runs through the
    # file list's own entry point, so the caller gets exactly the files the
    # list would show them; File.on_rest_list_response hands that queryset
    # to services.search.
    from mojo import errors as me
    if "search" in request.DATA:
        raise me.ValueException("use q")
    if request.DATA.get("_mode") or request.DATA.get("_stats"):
        raise me.ValueException("_mode and _stats are not available on search")
    if request.DATA.get("download_format", "json") != "json":
        raise me.ValueException("search answers in json only")
    request.fileman_search = True
    return File.on_rest_handle_list(request)

@md.URL('file')
@md.URL('file/<int:pk>')
@md.uses_model_security(File)
def on_file(request, pk=None):
    return File.on_rest_request(request, pk)

@md.URL('tag')
@md.URL('tag/<int:pk>')
@md.uses_model_security(FileTag)
def on_file_tag(request, pk=None):
    # A group's tags (maestro #12676). Files carry them through the File
    # `edit_tags` action; the link rows have no route of their own.
    return FileTag.on_rest_request(request, pk)

@md.URL('rendition')
@md.URL('rendition/<int:pk>')
@md.uses_model_security(FileRendition)
def on_rendition(request, pk=None):
    # Renditions are read-only for create/delete (RestMeta.CAN_CREATE=False,
    # CAN_DELETE=False). GET and the `share` POST_SAVE_ACTION remain usable.
    return FileRendition.on_rest_request(request, pk)
