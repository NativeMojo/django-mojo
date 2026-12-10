"""Screenshot walkthrough takes existing media bytes and returns a review draft."""

import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from testit import helpers as th


PREFIX = "guide13271"
API = "/api/fileman/media"


def _reply(steps):
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({"steps": steps})}]}


def _png():
    from PIL import Image

    output = io.BytesIO()
    image = Image.new("RGB", (120, 240), (18, 34, 50))
    image.putpixel((0, 0), (255, 100, 20))
    image.save(output, "PNG")
    return output.getvalue()


def _status(call, expected):
    from mojo import errors

    try:
        call()
    except errors.MojoException as exc:
        assert exc.status == expected, f"Expected HTTP {expected}, got {exc.status}: {exc.reason}"
    else:
        raise AssertionError(f"Expected HTTP {expected}, but action succeeded")


@th.django_unit_test("Walkthrough normalizes highlights onto the immutable, letterboxed screenshot")
def test_recipe_projects_original_pixels(opts):
    from mojo.apps.fileman.renderer.media_recipe import source_ids, validate_manifest
    from mojo.apps.fileman.services import media_walkthrough as guide

    original = _png()
    block, width, height = guide._screenshot(original, "image/png")
    assert base64.b64decode(block["source"]["data"]) == original, "Vision must receive the exact selected screenshot"
    assert (width, height) == (120, 240), "The selected source has portrait dimensions"
    payload = _reply([
        {"caption": "Open the workspace menu.", "highlight": [100, 200, 900, 500]},
        {"caption": "Review the settings.", "highlight": None},
    ])
    draft = guide._recipe(guide._steps(payload), 19, width, height)
    assert validate_manifest(draft, "video") == draft, "Draft must be a canonical video v1 recipe"
    assert source_ids(draft) == {19}, "The recipe must reference only the immutable original source"
    assert len(draft["segments"]) == 2, "Each reviewed step must have its own still scene"
    for scene in draft["segments"]:
        assert scene["type"] == "image" and scene["source_id"] == 19 and scene["fit"] == "contain", (
            "Every scene must preserve the original screenshot aspect without cropping"
        )
    highlight = draft["segments"][0]["layers"][-1]
    assert (highlight["x"], highlight["y"], highlight["width"], highlight["height"]) == (496, 144, 288, 216), (
        "Normalized boxes must map to the centered portrait image, excluding the letterbox"
    )


@th.django_unit_test("Walkthrough rejects malformed, unsafely targeted or overlong model outputs")
def test_reject_model_reply(opts):
    from mojo.apps.fileman.services import media_walkthrough as guide

    valid = {"caption": "Open Settings.", "highlight": [1, 1, 500, 500]}
    malformed = [
        _reply([]), _reply([valid] * 6), _reply([{**valid, "source_id": 900}]),
        _reply([{**valid, "highlight": [True, 0, 800, 1000]}]),
        _reply([{**valid, "highlight": [500, 0, 200, 1000]}]),
        _reply([{**valid, "highlight": [1, 1, 500, 1001]}]),
        _reply([{**valid, "caption": "Go to https://example.invalid"}]),
        _reply([{**valid, "caption": "Some text\u202e with hidden direction"}]),
        {"stop_reason": "max_tokens", "content": _reply([valid])["content"]},
        {"stop_reason": "end_turn", "content": [{"type": "tool_use", "text": "{}"}]},
        {"stop_reason": "end_turn", "content": [
            {"type": "text", "text": '{"steps":[],"steps":[{"caption":"Open settings.","highlight":null}]}'},
        ]},
    ]
    for index, result in enumerate(malformed):
        try:
            guide._steps(result)
        except guide.InvalidWalkthrough:
            pass
        else:
            raise AssertionError(f"Malformed reply {index} must be rejected")
    _status(lambda: guide._screenshot(b"<svg></svg>", "image/png"), 400)


@th.django_unit_test("Walkthrough capability is off by default and its route stays guarded")
def test_disabled_endpoint(opts):
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileManager
    from testit.client import RestClient

    username = PREFIX + "disabled"
    File.objects.filter(user__username=username).delete()
    FileManager.objects.filter(user__username=username).delete()
    User.objects.filter(username=username).delete()
    user = User(username=username, email=f"{username}@example.com", is_email_verified=True)
    user.save_password("Walkthrough-Test2026!")
    user.save()
    FileManager.objects.create(name=username, user=user, backend_type="file", backend_url="file://", is_default=True)
    client = RestClient(opts.client.host)
    anonymous = RestClient(opts.client.host)
    assert client.login(username, "Walkthrough-Test2026!"), "The fixture user must sign in"
    response = client.post(f"{API}/project", {"name": "A fixture walkthrough", "kind": "video"})
    assert response.status_code == 200, f"Project creation failed: {response.response}"
    pk = response.response.data.id
    opened = client.get(f"{API}/project/{pk}")
    assert opened.response.data.can_draft_walkthrough is False, "Unconfigured deployments must suppress the capability"
    action = {"source_id": 1, "consent": "screenshot-walkthrough-v1", "request_id": str(uuid4())}
    assert anonymous.post(f"{API}/walkthrough/{pk}", action).status_code in (401, 403), (
        "Anonymous callers may not invoke the route"
    )
    assert client.post(f"{API}/walkthrough/{pk}", action).status_code == 404, "Disabled walkthrough must return 404"
    assert client.post(f"{API}/walkthrough/{pk}", {**action, "url": "https://example.invalid"}).status_code == 400, (
        "The REST action must reject unknown URL arguments"
    )


@th.django_unit_test("Walkthrough authorizes the source and host entitlement before and after mocked vision")
def test_draft_walkthrough(opts):
    from mojo.apps.account.models import Group, User
    from mojo.apps.fileman.models import File, FileManager, MediaProject, MediaRender, MediaRevision, MediaSource
    from mojo.apps.fileman.services import media_projects, media_walkthrough as guide
    from mojo.helpers import llm

    File.objects.filter(group__name=PREFIX).delete()
    FileManager.objects.filter(group__name=PREFIX).delete()
    Group.objects.filter(name=PREFIX).delete()
    User.objects.filter(username__startswith=PREFIX + "test").delete()
    owner = User.objects.create(username=PREFIX + "test-owner")
    guest = User.objects.create(username=PREFIX + "test-guest")
    group = Group.objects.create(name=PREFIX)
    owner_membership = group.add_member(owner)
    guest_membership = group.add_member(guest)
    guest_membership.add_permission("guest")
    guest_membership.save()
    FileManager.objects.create(name=PREFIX, group=group, is_default=True, backend_type="file", backend_url="file://")
    request = SimpleNamespace(user=owner)
    guest_request = SimpleNamespace(user=guest)
    project = media_projects.create_project(request, name="Independent draft", kind="video", group_id=group.pk)
    other = media_projects.create_project(request, name="An unrelated group project", kind="video", group_id=group.pk)
    pk = project["id"]
    shot = _png()
    source = media_projects.import_source(request, pk, io.BytesIO(shot), name="product.png", content_type="image/png")
    other_source = media_projects.import_source(request, other["id"], io.BytesIO(shot), name="other.png", content_type="image/png")
    consent = guide.CONSENT
    valid = _reply([{"caption": "Open the account menu.", "highlight": [0, 100, 500, 200]}])
    calls = []

    def request_draft(actor=request, source_id=source["id"], approval=consent, identifier=None,
                      read_source=media_projects.read_source_bytes):
        return guide._draft(
            actor, pk, source_id=source_id, consent=approval, request_id=identifier or str(uuid4()),
            feature_reader=feature, entitled=entitlement, call_vision=provider, read_source=read_source,
        )

    def vision(messages, **options):
        image = messages[0]["content"][0]
        assert base64.b64decode(image["source"]["data"]) == shot, "No other source can reach the provider"
        assert options["feature"] == "product_walkthrough" and options["max_tokens"] == 900, (
            "Paid work must use the separately governed feature and bounded output"
        )
        assert options["context"]["file_id"] == pk and options["context"]["group_id"] == group.pk, (
            "Ledger attribution must use authorized server-derived project and scope"
        )
        calls.append(options)
        return valid

    project_row = MediaProject.objects.get(pk=pk)
    feature = lambda: "product_walkthrough"
    entitlement = Mock(return_value=False)
    provider = Mock(side_effect=vision)
    assert guide._can_draft(request, project_row, True, feature, entitlement) is False, "Host entitlement may hide the capability"
    _status(request_draft, 404)
    entitlement.return_value = True
    assert guide._can_draft(request, project_row, True, feature, entitlement) is True, "Enabled writers receive the capability"
    assert guide._can_draft(guest_request, project_row, False, feature, entitlement) is False, "Read-only users cannot draft"
    _status(lambda: request_draft(guest_request), 404)
    _status(lambda: request_draft(source_id=other_source["id"]), 404)
    _status(lambda: request_draft(approval="not-consent"), 400)
    _status(lambda: request_draft(identifier="non-uuid"), 400)
    assert provider.call_count == 0, "Invalid or unauthorized requests must never dispatch"

    def deactivate_during_read(*args, **kwargs):
        result = media_projects.read_source_bytes(*args, **kwargs)
        User.objects.filter(pk=owner.pk).update(is_active=False)
        return result

    try:
        _status(lambda: request_draft(read_source=deactivate_during_read), 404)
        assert request.user.is_active, "The in-memory actor should remain stale in the race fixture"
        assert provider.call_count == 0, "A deactivated actor must not send screenshot bytes to the provider"
    finally:
        User.objects.filter(pk=owner.pk).update(is_active=True)

    receipt = str(uuid4())
    result = request_draft(identifier=receipt)
    assert result["manifest"]["segments"][0]["source_id"] == source["id"], "Draft must retain the selected source"
    assert result["source_id"] == source["id"] and result["project_id"] == pk, "Draft must retain its exact scope"
    assert not MediaRevision.objects.filter(project_id=pk).exists(), "A proposed walkthrough must not create a revision"
    assert not MediaRender.objects.filter(revision__project_id=pk).exists(), "A proposed walkthrough must not render"
    assert MediaSource.objects.filter(project_id=pk).count() == 1, "No generated files or source copies should be written"
    _status(lambda: request_draft(identifier=receipt), 409)
    assert len(calls) == 1, "Duplicate submission may not charge or resend the image"

    provider.side_effect = llm.LLMExecutionError("provider_timeout")
    _status(request_draft, 503)
    provider.side_effect = None
    provider.return_value = _reply([])
    _status(request_draft, 502)

    def revoke_during_call(*args, **kwargs):
        owner_membership.is_active = False
        owner_membership.save(update_fields=["is_active"])
        return valid

    provider.side_effect = revoke_during_call
    _status(request_draft, 404)
    assert not MediaRevision.objects.filter(project_id=pk).exists(), "Revoked requests must leave no saved draft"
