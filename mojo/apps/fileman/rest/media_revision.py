import mojo.decorators as md
from ..services import media_projects


@md.GET("media/revision")
@md.GET("media/revision/<int:pk>")
@md.custom_security("requires an active user and exact Media Project scope")
def on_media_revision(request, pk=None):
    media_projects.actor(request)
    return media_projects.list_revisions(request) if pk is None else media_projects.get_revision(request, pk)
