"""Content-Disposition is signed into uploads and links (maestro #12345).

A store that accepts every file type must be able to make a file download
instead of render, whichever link reaches it. These tests sign real presigned
PUT / POST / GET requests with static fake keys — boto3 signs offline, so no
AWS call and no mocks are involved.
"""
import base64
import json
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from testit import helpers as th
from testit.helpers import assert_eq, assert_true

PREFIX = "fm_disp_"


@th.django_unit_setup()
def setup_content_disposition(opts):
    from mojo.apps.fileman.models import FileManager

    FileManager.objects.filter(name__startswith=PREFIX).delete()

    def _make(name, **settings):
        fm = FileManager(
            name=PREFIX + name,
            backend_type="s3",
            backend_url="s3://disp-bucket/fileman/disp",
            is_active=True,
        )
        fm.save()
        fm.set_secret("aws_key", "AKIADISPOSITION")
        fm.set_secret("aws_secret", "disposition-secret")
        fm.set_secret("aws_region", "us-west-1")
        for key, value in settings.items():
            fm.set_secret(key, value)
        fm.save()
        return fm.pk

    opts.plain_fm_id = _make("plain")
    opts.policy_fm_id = _make("policy", force_download_unless_inline_safe=True)
    opts.sse_fm_id = _make("sse", server_side_encryption="AES256",
                           force_download_unless_inline_safe=True)


def _backend(fm_id):
    from mojo.apps.fileman.models import FileManager
    from mojo.apps.fileman.backends.s3 import S3StorageBackend
    backend = S3StorageBackend(FileManager.objects.get(pk=fm_id))
    backend.endpoint_url = f"https://{uuid4().hex}.example.test"
    return backend


def _file(fm_id, filename, content_type):
    from mojo.apps.fileman.models import File, FileManager
    fm = FileManager.objects.get(pk=fm_id)
    fm._backend = _backend(fm_id)
    return File(
        filename=filename,
        content_type=content_type,
        file_size=1234,
        file_manager=fm,
        storage_file_path="fileman/disp/" + filename,
        upload_status=File.PENDING,
    )


def _signed_headers(url):
    query = parse_qs(urlparse(url).query)
    return (query.get("X-Amz-SignedHeaders") or [""])[0].split(";")


def _post_conditions(fields):
    policy = json.loads(base64.b64decode(fields["policy"]))
    return policy["conditions"]


@th.django_unit_test("disposition: encoder builds RFC 6266/5987 values and strips injection")
def test_encoder(opts):
    from mojo.apps.fileman.utils.disposition import content_disposition, is_inline_safe

    assert_eq(content_disposition("report.html"), 'attachment; filename="report.html"',
              "an ASCII name is a plain quoted filename")
    value = content_disposition("résumé.html")
    assert_true(value.startswith('attachment; filename="r_sum_.html"'),
                f"a non-ASCII name gets an ASCII fallback, got {value!r}")
    assert_true("filename*=UTF-8''r%C3%A9sum%C3%A9.html" in value,
                f"a non-ASCII name gets the RFC 5987 form, got {value!r}")
    value = content_disposition('a"b\r\nSet-Cookie: x.html')
    assert_true("\r" not in value and "\n" not in value,
                f"CR/LF can never reach the header, got {value!r}")
    assert_true('filename="a_bSet-Cookie: x.html"' in value,
                f"a quote never reaches the quoted fallback, got {value!r}")
    assert_true("filename*=UTF-8''a%22bSet-Cookie%3A%20x.html" in value,
                f"the exact name survives in the encoded form, got {value!r}")
    assert_eq(content_disposition("../../etc/x.svg"), 'attachment; filename="x.svg"',
              "a path never survives into the download name")
    assert_eq(content_disposition(""), "attachment", "no name is a bare attachment")
    assert_true(value.isascii(), "the header value is always ASCII")

    assert_true(is_inline_safe("image/PNG; charset=binary"),
                "PNG is inline-safe regardless of case and parameters")
    for bad in ("image/svg+xml", "text/html", "application/javascript", "", None,
                "application/octet-stream"):
        assert_true(not is_inline_safe(bad), f"{bad!r} must not be inline-safe")


@th.django_unit_test("disposition: presigned PUT signs the header and returns it to send")
def test_put_signs_disposition(opts):
    backend = _backend(opts.plain_fm_id)
    value = 'attachment; filename="page.html"'
    target = backend.generate_upload_url("fileman/disp/page.html", "text/html", 100,
                                         content_disposition=value)
    assert_eq(target["method"], "PUT", f"no SSE means a presigned PUT, got {target!r}")
    assert_true("content-disposition" in _signed_headers(target["upload_url"]),
                f"Content-Disposition must be a signed header, got {target['upload_url']}")
    assert_eq(target["headers"].get("Content-Disposition"), value,
              "the client is told to send exactly the signed value")

    legacy = backend.generate_upload_url("fileman/disp/page.html", "text/html", 100)
    assert_true(isinstance(legacy, str),
                "without content_disposition the PUT return shape is unchanged (a bare URL)")
    assert_true("content-disposition" not in _signed_headers(legacy),
                "without content_disposition nothing extra is signed")


@th.django_unit_test("disposition: presigned POST carries the field and an exact policy condition")
def test_post_signs_disposition(opts):
    backend = _backend(opts.sse_fm_id)
    value = 'attachment; filename="page.html"'
    target = backend.generate_upload_url("fileman/disp/page.html", "text/html", 100,
                                         content_disposition=value)
    assert_eq(target["method"], "POST", f"SSE means a presigned POST, got {target!r}")
    assert_eq(target["fields"].get("Content-Disposition"), value,
              "the form field carries the disposition")
    assert_true({"Content-Disposition": value} in _post_conditions(target["fields"]),
                "the POST policy pins the exact disposition value")

    legacy = backend.generate_upload_url("fileman/disp/page.html", "text/html", 100)
    assert_true("Content-Disposition" not in legacy["fields"],
                "without content_disposition the POST is unchanged")


@th.django_unit_test("disposition: presigned GET applies response overrides; default URL unchanged")
def test_get_url_overrides(opts):
    backend = _backend(opts.plain_fm_id)
    url = backend.get_url("fileman/disp/page.html", expires_in=600,
                          response_content_disposition='attachment; filename="page.html"',
                          response_content_type="application/octet-stream")
    query = parse_qs(urlparse(url).query)
    assert_eq(query.get("response-content-disposition"), ['attachment; filename="page.html"'],
              f"the disposition override is signed into the link, got {url}")
    assert_eq(query.get("response-content-type"), ["application/octet-stream"],
              f"the type override is signed into the link, got {url}")

    plain = parse_qs(urlparse(backend.get_url("fileman/disp/page.html", expires_in=600)).query)
    assert_true("response-content-disposition" not in plain and "response-content-type" not in plain,
                "a link without overrides carries none")


@th.django_unit_test("disposition: the manager policy forces download for non-inline-safe types only")
def test_policy_flag(opts):
    html = _file(opts.policy_fm_id, "page.html", "text/html")
    assert_eq(html.upload_content_disposition(), 'attachment; filename="page.html"',
              "the policy stamps attachment on HTML")
    png = _file(opts.policy_fm_id, "pic.png", "image/png")
    assert_eq(png.upload_content_disposition(), None, "an inline-safe type is left alone")
    assert_eq(png.upload_content_disposition("attachment"), "attachment",
              "an explicit value always wins")
    plain = _file(opts.plain_fm_id, "page.html", "text/html")
    assert_eq(plain.upload_content_disposition(), None,
              "a manager without the policy changes nothing")

    target = html.request_upload_target()
    assert_true("content-disposition" in _signed_headers(target["upload_url"]),
                f"the policy reaches the presigned PUT, got {target!r}")
    assert_eq(target["headers"].get("Content-Disposition"), 'attachment; filename="page.html"',
              "the upload target tells the client which header to send")

    plain_target = plain.request_upload_target()
    assert_eq(plain_target["headers"], {"Content-Type": "text/html"},
              "an existing caller's upload target is unchanged")
    assert_true("content-disposition" not in _signed_headers(plain_target["upload_url"]),
                "an existing caller signs nothing extra")

    explicit = plain.request_upload_target(content_disposition='attachment; filename="x.html"')
    assert_eq(explicit["headers"].get("Content-Disposition"), 'attachment; filename="x.html"',
              "request_upload_target accepts an explicit disposition")
