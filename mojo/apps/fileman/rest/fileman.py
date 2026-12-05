from mojo import decorators as md
from mojo.apps.fileman.models import File, FileManager, FileRendition, FileTag


@md.URL('manager')
@md.URL('manager/<int:pk>')
@md.uses_model_security(FileManager)
def on_filemanager(request, pk=None):
    return FileManager.on_rest_request(request, pk)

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
