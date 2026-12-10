import mojo.decorators as md
from mojo import errors
from ..services import media_projects


@md.URL("media/source-content/<int:pk>")
@md.custom_security("requires an active user and exact Media Project scope")
def on_media_source_content(request, pk):
    media_projects.actor(request)
    if request.method not in ("GET", "HEAD"):
        raise errors.ValueException("Method not allowed", 405, 405)
    return media_projects.source_content(request, pk)
