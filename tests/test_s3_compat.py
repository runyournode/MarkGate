"""S3 compatibility: the standard AWS settings, the optional Content-MD5 (checked on the request
botocore really sends: before-send, after its own checksum and the signature), and the startup
check that refuses a store mishandling what MarkGate sends."""

import asyncio
import base64
import hashlib

import aioboto3
import pytest
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

import storage
from config.settings import Settings, settings

# ---------------------------------------------------------------------------
# What botocore sends, with and without s3_content_md5
# ---------------------------------------------------------------------------


class Sent(Exception):
    """Raised by the before-send handler: the request is captured, never sent."""


def sent(
    operation: str,
    *,
    mode: str | None = None,
    md5: bool = False,
    endpoint: str = "http://s3.test",
    **params,
):
    """The request botocore would send for `operation` (mode: request_checksum_calculation)."""

    async def capture():
        config = BotoConfig(
            request_checksum_calculation=mode,  # ty: ignore[invalid-argument-type]
            retries={"total_max_attempts": 1},
        )
        async with aioboto3.Session().client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id="key",
            aws_secret_access_key="secret",
            region_name="garage",
            config=config,
        ) as client:
            if md5:
                when_required = (
                    storage.request_checksum_calculation(client) == "when_required"
                )
                client.meta.events.register(
                    "before-call.s3", storage.content_md5_handler(when_required)
                )
            requests = []

            def before_send(request, **_):
                requests.append(request)
                raise Sent

            client.meta.events.register("before-send.s3", before_send)
            with pytest.raises(Sent):
                await getattr(client, operation)(Bucket="b", **params)
            return requests[0]

    return asyncio.run(capture())


def md5_of(body: bytes) -> str:
    return base64.b64encode(hashlib.md5(body).digest()).decode()


def header(request, name: str) -> str | None:
    """A header of the prepared request (values are bytes once signed)."""
    value = request.headers.get(name)
    return value.decode() if isinstance(value, bytes) else value


def body_of(request) -> bytes:
    body = request.body
    return body if isinstance(body, bytes) else body.getvalue()


DELETE = {"Delete": {"Objects": [{"Key": "a"}, {"Key": "b"}], "Quiet": True}}


@pytest.mark.parametrize("mode", [None, "when_supported", "when_required"])
def test_deletes_carry_an_md5_when_enabled(mode):
    request = sent("delete_objects", mode=mode, md5=True, **DELETE)
    assert header(request, "Content-MD5") == md5_of(body_of(request))
    assert "x-amz-checksum-crc32" in request.headers  # botocore's own, kept
    assert "content-md5" in header(request, "Authorization")  # signed


def test_without_s3_content_md5_botocore_is_unchanged():
    request = sent("delete_objects", md5=False, **DELETE)
    assert "Content-MD5" not in request.headers
    assert "x-amz-checksum-crc32" in request.headers


@pytest.mark.parametrize("body", [b"\x00bytes\xff", "text é", b"x" * (3 * 1024 * 1024)])
def test_uploads_without_checksum_get_an_md5(body):
    request = sent("put_object", mode="when_required", md5=True, Key="k", Body=body)
    sent_body = body.encode() if isinstance(body, str) else body
    assert body_of(request) == sent_body
    assert header(request, "Content-MD5") == md5_of(sent_body)
    assert not any(h.lower().startswith("x-amz-checksum-") for h in request.headers)


def test_uploads_with_botocore_checksum_get_no_md5():
    request = sent("put_object", mode="when_supported", md5=True, Key="k", Body=b"x")
    assert "Content-MD5" not in request.headers
    assert "x-amz-checksum-crc32" in request.headers


def test_https_uploads_are_aws_chunked_unless_when_required():
    """Why aws_request_checksum_calculation exists: over HTTPS, when_supported sends the
    checksum as an aws-chunked trailer, which stores that predate it mishandle."""
    https = "https://s3.test"
    chunked = sent("put_object", endpoint=https, Key="k", Body=b"x")
    assert "aws-chunked" in header(chunked, "Content-Encoding")
    plain = sent("put_object", endpoint=https, mode="when_required", Key="k", Body=b"x")
    assert "Content-Encoding" not in plain.headers


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_aws_settings_unset_when_empty():
    unset = Settings(aws_access_key_id="", aws_default_region="")
    assert unset.aws_access_key_id is None and unset.aws_default_region is None
    # an empty checksum mode is refused: botocore would read the empty env var and fail later
    for mode in ("", "sometimes"):
        with pytest.raises(ValueError):
            Settings(aws_request_checksum_calculation=mode)


# ---------------------------------------------------------------------------
# Startup compatibility check
# ---------------------------------------------------------------------------


def client_error(status: int, code: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "op"
    )


def check() -> None:
    asyncio.run(storage.check_s3_compatibility())


def test_a_compatible_store_passes_and_keeps_nothing(s3):
    check()
    assert s3.objects == {}
    assert s3.deleted[0].startswith(storage.PROBE_PREFIX)


def test_a_store_keeping_the_aws_chunked_body_is_refused(s3, monkeypatch):
    put = s3.put_object

    async def store_framed(Bucket, Key, Body, **kwargs):
        framed = b"%x\r\n%s\r\n0\r\nx-amz-checksum-crc32:AAAAAA==\r\n\r\n" % (
            len(Body),
            Body,
        )
        await put(Bucket=Bucket, Key=Key, Body=framed, **kwargs)

    monkeypatch.setattr(s3, "put_object", store_framed)
    with pytest.raises(storage.S3Incompatible, match="when_required"):
        check()
    assert s3.objects == {}  # cleaned up


def test_a_store_wanting_an_md5_on_deletes_is_refused(s3, monkeypatch):
    async def bad_digest(Bucket, Delete):
        raise client_error(400, "BadDigest")

    monkeypatch.setattr(s3, "delete_objects", bad_digest)
    monkeypatch.setattr(settings, "s3_content_md5", False)
    with pytest.raises(storage.S3Incompatible, match="s3_content_md5 = true"):
        check()
    assert s3.objects == {}  # cleaned up with DeleteObject


def test_an_access_denied_is_refused_without_checksum_hint(s3, monkeypatch):
    async def denied(**kwargs):
        raise client_error(403, "AccessDenied")

    monkeypatch.setattr(s3, "put_object", denied)
    with pytest.raises(storage.S3Incompatible) as refused:
        check()
    assert "AccessDenied" in str(refused.value) and "when_required" not in str(
        refused.value
    )


def test_a_failing_store_is_not_called_incompatible(s3, monkeypatch):
    async def unavailable(**kwargs):
        raise client_error(503, "SlowDown")

    monkeypatch.setattr(s3, "put_object", unavailable)
    with pytest.raises(ClientError):
        check()
