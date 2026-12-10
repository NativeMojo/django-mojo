import mojo.decorators as md
from ..services import media_projects, media_renders


@md.GET("media/render/<int:pk>")
@md.custom_security("requires an active user and exact Media Project scope")
def on_media_render(request, pk):
    media_projects.actor(request)
    return media_renders.get_render(request, pk)
