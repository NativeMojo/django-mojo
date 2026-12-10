"""Opt-in image and short-video generation with guarded Google transport."""

from mojo.apps.account.services.llm_safety import LLMSafetyError as MediaExecutionError


def generate_image(prompt, *, feature, context=None, transparent=False):
    from mojo.apps.account.services.llm_google_media import invoke

    return invoke("generate_image", prompt, feature=feature, context=context, transparent=transparent)


def edit_image(prompt, data, mime_type, *, feature, context=None, transparent=False):
    from mojo.apps.account.services.llm_google_media import invoke

    return invoke("edit_image", prompt, (mime_type, data), feature=feature, context=context,
                  transparent=transparent)


def generate_video(prompt, *, feature, context=None, duration=5, reference=None):
    from mojo.apps.account.services.llm_google_media import invoke

    return invoke("generate_video", prompt, reference, feature=feature, context=context, duration=duration)


def edit_video(prompt, data, mime_type, *, feature, context=None, duration=5):
    from mojo.apps.account.services.llm_google_media import invoke

    return invoke("edit_video", prompt, (mime_type, data), feature=feature, context=context, duration=duration)
