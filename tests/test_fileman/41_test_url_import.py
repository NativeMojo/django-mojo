"""Fileman worker and HTTP contract. No outbound network or live buckets."""
import io
import json
import tempfile
from contextlib import contextmanager
from types import SimpleNamespace
from testit import helpers as th

TESTIT_TIER = "framework"

URL = "https://attachments.example.org/files/sample.txt?temporary=private-value"


class Response(io.BytesIO):
    def __init__(self, data=b"hello world!", status=200, **headers):
        super().__init__(data)
        self.status = status
        self.headers = headers

    def getheader(self, key, default=None):
        return self.headers.get(key, default)


def source(response):
    from mojo.apps.fileman.services.remote_source import target

    @contextmanager
    def fetch(url):
        yield target(url), response, response.getbuffer().nbytes
    return fetch


def refused(fn):
    from mojo.apps.fileman.services.remote_source import ImportErrorCode
    try:
        fn()
    except ImportErrorCode:
        return
    raise AssertionError("Expected a bounded source rejection")


@th.django_unit_test()
def test_checked_source(opts):
    from mojo.apps.fileman.services import remote_source as remote
    from mojo.helpers.request import sensitive_body_label, is_host_sensitive
    for url in ("file:///tmp/local", "http://example.com", "https://localhost/", "https://[::1]",
                "https://127.0.0.1/", "https://user@example.org/", "https://example.org:1234/"):
        refused(lambda: remote.target(url))
    refused(lambda: remote.public_addresses("example.org", 1, lambda *a: ["1.1.1.1", "127.0.0.1"]))
    calls = []

    @contextmanager
    def opener(parts, deadline):
        calls.append((parts.hostname, deadline))
        yield Response(status=302, Location="https://127.0.0.1/no")

    def read():
        with remote.download(URL, opener=opener):
            raise AssertionError("Private redirect accepted")
    refused(read)
    assert len(calls) == 1, "A denied hop must never reach the transport"
    req = SimpleNamespace(path="/api/fileman/upload/initiate", method="POST")
    assert is_host_sensitive(req), "Incident reporting must mask signed uploads"
    assert sensitive_body_label(req) == "fileman_upload", "Import request needs body masking"


@th.django_unit_setup()
def setup_import(opts):
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileManager
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1")
    File.objects.filter(file_manager__name="url_import_test_manager").delete()
    FileManager.objects.filter(name="url_import_test_manager").delete()
    User.objects.filter(username__in=["fm_import_test", "fm_import_other"]).delete()
    for name in ["fm_import_other", "fm_import_test"]:
        user = User.objects.create(username=name, email=name + "@example.com", is_email_verified=True)
        user.save_password("url-import-test-pw")
        user.save()
    opts.import_tmp = tempfile.TemporaryDirectory()
    manager = FileManager.objects.create(name="url_import_test_manager", backend_type="file", backend_url="file://",
        is_active=True, is_public=False, user=user, max_file_size=64, allowed_mime_types=["text/*"],
        allowed_extensions=["txt"])
    manager.set_setting("base_path", opts.import_tmp.name)
    manager.save(update_fields=["mojo_secrets", "modified"])
    opts.import_manager = manager.pk


def pending(opts, size=None):
    from mojo.apps.fileman.models import File, FileManager
    fm = FileManager.objects.get(pk=opts.import_manager)
    file = File(file_manager=fm, user=fm.user, filename="sample.txt", content_type="text/plain", file_size=size)
    file.on_rest_pre_save({}, True)
    file.save()
    return file


@th.django_unit_test()
def test_import_rest(opts):
    path = "/api/fileman/upload/initiate"
    data = dict(file_manager=opts.import_manager, source_url=URL, idempotency_key="from_chat")
    assert opts.client.login("fm_import_other", "url-import-test-pw"), "Other user login"
    assert opts.client.post(path, data).status_code == 403, "Cross-owner request"
    assert opts.client.login("fm_import_test", "url-import-test-pw"), "Owner login"
    for changes in [dict(file_size=100), dict(source_url=None), dict(source_url="http://invalid")]:
        assert opts.client.post(path, dict(data, **changes)).status_code == 400, "Invalid source admitted"
    first = opts.client.post(path, data)
    assert first.status_code == 200, "Remote initiation failed"
    receipt = first.response.data
    assert receipt.filename == "sample.txt" and receipt.content_type == "text/plain", "Inference"
    assert not any(x in str(receipt) for x in ["temporary", "upload_url", "upload_token", "source_url"]), "Disclosure"
    repeat = opts.client.post(path, data)
    assert repeat.response.data.id == receipt.id, "Duplicate import"
    assert opts.client.post(path, dict(data, source_url=URL + "2")).status_code == 409, "Source changed"
    local = dict(file_manager=opts.import_manager, filename="sample.txt", content_type="text/plain", file_size=12)
    assert opts.client.post(path, local).response.data.upload_url, "Direct uploads must retain their target"


@th.django_unit_test()
def test_worker_lifecycle(opts):
    from mojo.apps.fileman.services import url_import as imp
    payloads = []
    file = pending(opts)
    imp.schedule(file, URL, publisher=lambda name, payload, **kw: payloads.append(payload))
    assert len(payloads) == 1 and "private-value" not in json.dumps(payloads), "Source in queue"
    assert file.request_upload_target() is None, "An import cannot also issue a direct write target"
    assert imp.run(dict(payloads[0], reference=4), fetch=None) == "invalid_ticket", "Ticket retargeted"
    assert imp.run(payloads[0], fetch=source(Response())) == "completed", "Expected completed import"
    file.refresh_from_db()
    assert file.is_completed and file.file_size == 12, "Missing native completion"
    assert imp.run(payloads[0], fetch=None) == "skipped", "A completed import ran again"
    from datetime import timedelta
    from django.utils import timezone
    from mojo.apps.fileman.models import File
    orphan = pending(opts)
    imp.schedule(orphan, URL, publisher=lambda name, payload, **kw: payloads.append(payload))
    File.objects.filter(pk=orphan.pk).update(upload_status=File.UPLOADING, modified=timezone.now())
    assert imp.run(payloads[-1], fetch=None) == "skipped", "Concurrent transfer"
    File.objects.filter(pk=orphan.pk).update(modified=timezone.now() - timedelta(minutes=8))
    assert imp.run(payloads[-1], fetch=source(Response())) == "completed", "Stale claim recovery"
    revoked = pending(opts)
    imp.schedule(revoked, URL, publisher=lambda name, payload, **kw: payloads.append(payload))
    File.objects.filter(pk=revoked.pk).update(storage_file_path="other-path")
    assert imp.run(payloads[-1], fetch=None) == "destination_changed", "Worker followed destination change"
    for size, body in [(10, b"hello world!"), (None, b"x" * 66), (None, b"")]:
        bad = pending(opts, size)
        imp.schedule(bad, URL, publisher=lambda name, payload, **kw: payloads.append(payload))
        assert imp.run(payloads[-1], fetch=source(Response(body))) == "invalid_size", "Size enforcement"
        bad.refresh_from_db()
        assert bad.is_failed and not bad.file_manager.backend.exists(bad.storage_file_path), "Residual failed file"
    bad = pending(opts)
    imp.schedule(bad, URL, publisher=lambda name, payload, **kw: payloads.append(payload))
    def fail(url):
        raise OSError(url)
    assert imp.run(payloads[-1], fetch=fail) == "import_failed", "Provider details escaped"
    bad = pending(opts)
    imp.schedule(bad, URL, publisher=lambda *a, **kw: fail(URL))
    bad.refresh_from_db()
    assert bad.is_failed, "A missed job must not look queued"


@th.django_unit_test()
def test_private_copy_and_stream(opts):
    from botocore.exceptions import ClientError
    from mojo.apps.fileman.backends.s3 import S3StorageBackend
    from mojo.apps.fileman.services import url_import as imp
    calls = []

    class Client:
        allow = True
        def copy_object(self, **kw):
            assert kw["CopySource"]["VersionId"] == "v1", "Copy lost version binding"
            assert kw["ServerSideEncryption"] == "AES256", "Copy skipped encryption"
            if not self.allow:
                raise ClientError({"Error": {"Code": "AccessDenied"}}, "CopyObject")
            calls.append("copy")

        def upload_fileobj(self, stream, bucket, key, ExtraArgs, Config):
            assert ExtraArgs["ServerSideEncryption"] == "AES256", "Missing stream encryption"
            assert b"".join(iter(lambda: stream.read(3), b"")) == b"hello world!", "Sample lost"
            calls.append("stream")

    backend = SimpleNamespace(client=Client(), bucket_name="dest", server_side_encryption="AES256", kms_key_id=None,
            region_name="us-east-1", endpoint_url="https://s3.us-east-1.amazonaws.com")
    backend._upload_options = S3StorageBackend._upload_options.__get__(backend)
    backend.save_import = S3StorageBackend.save_import.__get__(backend)
    file = pending(opts)
    fm = file.file_manager
    upload = SimpleNamespace(user=file.user, file_manager=SimpleNamespace(
        backend=backend, backend_type="s3", is_active=True, is_public=False, max_file_size=64,
        can_upload_file=fm.can_upload_file, normalize_upload_mime_type=fm.normalize_upload_mime_type,
        can_upload_mime_type=fm.can_upload_mime_type), is_active=True, is_public=False,
        file_size=12, filename=file.filename, content_type=file.content_type,
        upload_content_disposition=lambda: None, storage_file_path="dest/sample")
    url = "https://source.s3.us-east-1.amazonaws.com/file.txt"
    for allow in (True, False):
        backend.client.allow = allow
        imp.transfer(upload, url, fetch=source(Response(**{"x-amz-version-id": "v1"})))
    imp.transfer(upload, URL, fetch=source(Response()))
    assert calls == ["copy", "stream", "stream"], "Unexpected transport choice"
