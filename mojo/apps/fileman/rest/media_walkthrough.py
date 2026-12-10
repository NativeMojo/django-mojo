"""One explicitly authorized, review-only screenshot walkthrough draft."""

import mojo.decorators as md
from mojo import errors
from ..services import media_projects, media_walkthrough


@md.POST("media/walkthrough/<int:pk>")
@md.custom_security("requires an active user, Media Project write access and walkthrough entitlement")
def on_media_walkthrough(request, pk=None):
    media_projects.actor(request)
    if request.DATA.keys() != {"source_id", "consent", "request_id"}:
        raise errors.ValueException("Use source_id, consent and request_id")
    return media_walkthrough.draft_walkthrough(
        request, pk, source_id=request.DATA["source_id"], consent=request.DATA["consent"],
        request_id=request.DATA["request_id"],
    )
