"""Storage infrastructure: S3 and Redis client lifecycle, and all S3 I/O helpers."""

import asyncio
import base64
import hashlib
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

import aioboto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from fastapi import FastAPI
from pydantic import BaseModel
from redis.asyncio import Redis

from config.settings import settings
from media import image_mime

if TYPE_CHECKING:
    from botocore.model import OperationModel
    from types_aiobotocore_s3 import S3Client
else:
    S3Client = Any

logger = logging.getLogger("markgate")


# ---------------------------------------------------------------------------
# S3 client manager
# ---------------------------------------------------------------------------


class S3Manager:
    def __init__(self):
        self._client: S3Client | None = None
        self.session = aioboto3.Session()

    @property
    def is_initialized(self) -> bool:
        return self._client is not None

    @property
    def client(self) -> S3Client:
        if self._client is None:
            raise RuntimeError("S3 client accessed before initialization.")
        return self._client

    @client.setter
    def client(self, value: S3Client):
        self._client = value


s3_manager = S3Manager()


def s3_is_active() -> bool:
    """Returns True if S3 cache is enabled and the client is initialized."""
    return settings.s3_cache_enabled and s3_manager.is_initialized


async def check_redis_health() -> tuple[str, str | None]:
    """Probe Redis connectivity. Returns (status, message).
    status: 'ok' | 'unhealthy'
    """
    try:
        ping = redis_manager.client.ping()
        from collections.abc import Awaitable

        assert isinstance(ping, Awaitable), (
            "redis.asyncio.Redis.ping() did not return an awaitable"
        )
        if not await ping:
            raise RuntimeError("Redis ping did not return PONG")
        return "ok", None
    except Exception as e:  # noqa: BLE001  # health probe: a failure is a status
        return "unhealthy", str(e)


async def check_s3_health() -> tuple[str, str | None]:
    """Probe S3 connectivity. Returns (status, message).
    status: 'ok' | 'degraded' | 'disabled'
    """
    if not settings.s3_cache_enabled:
        return "disabled", None
    if not s3_manager.is_initialized:
        return "degraded", "S3 client not initialized"
    try:
        await s3_manager.client.head_bucket(Bucket=settings.s3_bucket)
        return "ok", None
    except Exception as e:  # noqa: BLE001  # health probe: a failure is a status
        return "degraded", str(e)


# ---------------------------------------------------------------------------
# S3 I/O helpers
# ---------------------------------------------------------------------------


async def s3_key_exists(key: str) -> bool:
    """Check if a key exists in the S3 bucket."""
    try:
        await s3_manager.client.head_object(Bucket=settings.s3_bucket, Key=key)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "404":
            return False
        raise


async def s3_head_size(key: str) -> int | None:
    """An object's size, or None if it doesn't exist."""
    try:
        response = await s3_manager.client.head_object(
            Bucket=settings.s3_bucket, Key=key
        )
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return None
        raise
    return response["ContentLength"]


async def s3_get_content(key: str) -> str:
    """Retrieve a text object from S3."""
    response = await s3_manager.client.get_object(Bucket=settings.s3_bucket, Key=key)
    async with response["Body"] as stream:
        data = await stream.read()
        return data.decode("utf-8")


async def s3_put_content(
    key: str, content: str, content_type: str = "text/markdown"
) -> None:
    """Upload a text object (Markdown by default) to S3."""
    assert isinstance(content, str)
    await s3_manager.client.put_object(
        Bucket=settings.s3_bucket, Key=key, Body=content, ContentType=content_type
    )


async def _map_bounded[I, R](
    fn: Callable[[I], Awaitable[R]], items: Iterable[I], limit: int
) -> list[R]:
    """[await fn(item) for item in items], at most `limit` at a time, results in input order.
    On the first failure the other calls are cancelled and that failure is raised (not the
    TaskGroup's ExceptionGroup, so callers keep catching and logging a plain error)."""
    semaphore = asyncio.Semaphore(max(1, limit))

    async def bounded(item: I) -> R:
        async with semaphore:
            return await fn(item)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(bounded(item)) for item in items]
    except ExceptionGroup as errors:
        raise errors.exceptions[0] from errors
    return [task.result() for task in tasks]


async def s3_put_imgs(
    root_img_key: str, images: dict[str, bytes], skip_existing: bool = False
) -> int:
    """Upload images as-is under root_img_key, keyed by their Markdown path, s3_image_concurrency
    at a time. With skip_existing, keys already present are left untouched (write-once, for
    content-named images). Returns the number of images actually written. Returns once every
    image is written: a caller writing content.md afterwards never exposes a missing image."""

    async def put(item: tuple[str, bytes]) -> bool:
        name, data = item
        key = f"{root_img_key}/{name}"
        if skip_existing and await s3_key_exists(key):
            return False
        await s3_manager.client.put_object(
            Bucket=settings.s3_bucket, Key=key, Body=data, ContentType=image_mime(name)
        )
        return True

    written = await _map_bounded(put, images.items(), settings.s3_image_concurrency)
    return sum(written)


async def s3_get_imgs(root_img_key: str, names: list[str]) -> dict[str, bytes]:
    """Retrieve the named images stored under root_img_key, s3_image_concurrency at a time, in
    the order of `names`. Names not found are left out."""

    async def get(name: str) -> bytes | None:
        try:
            response = await s3_manager.client.get_object(
                Bucket=settings.s3_bucket, Key=f"{root_img_key}/{name}"
            )
        except ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None
            raise
        async with response["Body"] as stream:
            return await stream.read()

    found = await _map_bounded(get, names, settings.s3_image_concurrency)
    return {name: data for name, data in zip(names, found) if data is not None}


async def s3_get_pydantic[T: BaseModel](key: str, base_model: type[T]) -> T:
    """Retrieve an S3 object and deserialize it as a Pydantic model."""
    response = await s3_manager.client.get_object(Bucket=settings.s3_bucket, Key=key)
    async with response["Body"] as stream:
        data = await stream.read()
        return base_model.model_validate_json(data)


async def s3_put_pydantic(key: str, model_item: BaseModel) -> None:
    """Upload a Pydantic model as JSON to S3."""
    await s3_manager.client.put_object(
        Bucket=settings.s3_bucket,
        Key=key,
        Body=model_item.model_dump_json(),
        ContentType="application/json",
    )


@dataclass(frozen=True)
class S3Object:
    key: str
    size: int
    last_modified: datetime


async def s3_list(prefix: str) -> AsyncIterator[S3Object]:
    """Every object under `prefix`, in key order (ListObjectsV2, 1000 per call)."""
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"Bucket": settings.s3_bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        page = await s3_manager.client.list_objects_v2(**kwargs)
        for item in page.get("Contents", []):
            yield S3Object(item["Key"], item["Size"], item["LastModified"])
        if not page.get("IsTruncated"):
            return
        token = page["NextContinuationToken"]


S3_DELETE_BATCH = 1000
"""Most keys of one DeleteObjects call (S3 limit)."""


async def s3_delete_keys(keys: Iterable[str]) -> int:
    """Delete `keys` (missing ones are no error), S3_DELETE_BATCH per call. Returns the number
    of keys sent. Raises on the first key S3 failed to delete."""
    pending = list(dict.fromkeys(keys))
    for start in range(0, len(pending), S3_DELETE_BATCH):
        batch = pending[start : start + S3_DELETE_BATCH]
        response = await s3_manager.client.delete_objects(
            Bucket=settings.s3_bucket,
            Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
        )
        if errors := response.get("Errors"):
            first = errors[0]
            raise RuntimeError(
                f"S3 delete failed for {len(errors)} key(s), e.g. {first.get('Key')}: "
                f"{first.get('Code')} {first.get('Message')}"
            )
    return len(pending)


async def s3_get_bytes(key: str) -> bytes | None:
    """An object's bytes, or None if it doesn't exist."""
    try:
        response = await s3_manager.client.get_object(
            Bucket=settings.s3_bucket, Key=key
        )
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise
    async with response["Body"] as stream:
        return await stream.read()


async def s3_put_bytes(key: str, data: bytes, content_type: str) -> None:
    await s3_manager.client.put_object(
        Bucket=settings.s3_bucket, Key=key, Body=data, ContentType=content_type
    )


async def s3_server_time() -> datetime:
    """The S3 server's clock (Date header of a HeadBucket response), to check ours against."""
    response = await s3_manager.client.head_bucket(Bucket=settings.s3_bucket)
    return parsedate_to_datetime(response["ResponseMetadata"]["HTTPHeaders"]["date"])


# ---------------------------------------------------------------------------
# Content-MD5, startup compatibility check
# ---------------------------------------------------------------------------


def _content_md5(body: Any) -> str | None:
    """Base64 MD5 of what a request body sends: bytes, or a seekable stream, read then rewound
    (botocore turns PutObject bodies into BytesIO before before-call); None for anything else."""
    if isinstance(body, (bytes, bytearray)):
        data = body
    elif all(hasattr(body, name) for name in ("read", "seek", "tell")):
        position = body.tell()
        try:
            data = body.read()
        finally:
            body.seek(position)
    else:
        return None
    digest = hashlib.md5(data, usedforsecurity=False).digest()
    return base64.b64encode(digest).decode("ascii")


def content_md5_handler(
    uploads_without_checksum: bool,
) -> Callable[..., Awaitable[None]]:
    """A `before-call.s3` handler (s3_content_md5) adding the Content-MD5 the S3 SDKs sent
    before 2025, for S3-compatible stores that predate the flexible checksums:

    - to the operations S3 requires a checksum for (DeleteObjects): botocore sends a CRC32 there
      now, never an MD5, and such stores answer BadDigest without it (Scality 8.x);
    - when botocore sends no checksum on uploads (`uploads_without_checksum`:
      request_checksum_calculation = when_required), to the operations that take one (PutObject),
      so the store still checks what it received. Under when_supported, uploads keep botocore's
      CRC32 alone.

    Runs before botocore adds its own checksum and signs the request. Hashed in a thread (MD5:
    about 1 GB/s, a source file can weigh 100 MB), off the event loop."""

    async def add_content_md5(
        model: OperationModel, params: dict[str, Any], **_: Any
    ) -> None:
        checksum = model.http_checksum
        required = model.http_checksum_required or checksum.get(
            "requestChecksumRequired"
        )
        if not required and not (
            uploads_without_checksum and checksum.get("requestAlgorithmMember")
        ):
            return
        headers = params["headers"]
        if any(name.lower() == "content-md5" for name in headers):
            return
        if md5 := await asyncio.to_thread(_content_md5, params["body"]):
            headers["Content-MD5"] = md5

    return add_content_md5


def request_checksum_calculation(client: S3Client) -> str:
    """The client's effective mode: the setting, else botocore's (AWS_REQUEST_CHECKSUM_CALCULATION,
    ~/.aws/config, when_supported)."""
    # untyped in the stubs; botocore resolves it when the client is created (args.py)
    mode = getattr(client.meta.config, "request_checksum_calculation", None)
    return mode or "when_supported"


PROBE_PREFIX = "_markgate/probe/"
"""Objects of the startup compatibility check, deleted right after (one per start)."""
_PROBE_BODY = b"MarkGate S3 compatibility check\n" * 40


class S3Incompatible(RuntimeError):
    """The S3 store mishandles what MarkGate sends (check_s3_compatibility)."""


async def check_s3_compatibility() -> None:
    """Write an object, read it back, delete it with DeleteObjects (the retention purge's call).
    A store that alters uploads (e.g. keeps an aws-chunked body as is) or refuses the deletes is
    found at startup, not in the cache or at the daily purge. Raises S3Incompatible, saying
    what to set, when the store refuses a call (4xx, or 501 Not Implemented) or alters the
    object; any other error (store unreachable, 5xx) is raised as is."""
    key = f"{PROBE_PREFIX}{uuid.uuid4().hex}"
    step = "upload (PutObject)"
    written = deleted = False
    try:
        await s3_put_bytes(key, _PROBE_BODY, "text/plain")
        written = True
        step = "read back (GetObject)"
        if (stored := await s3_get_bytes(key)) != _PROBE_BODY:
            raise S3Incompatible(_altered(stored))
        step = "delete (DeleteObjects)"
        try:
            await s3_delete_keys([key])
        except RuntimeError as e:  # the answer lists a key S3 failed to delete
            raise S3Incompatible(f"{step} failed: {e}") from e
        deleted = True
    except ClientError as e:
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if 400 <= status < 500 or status == 501:
            raise S3Incompatible(f"{step} refused: {e}{_hint(step, status)}") from e
        raise
    finally:
        # left behind by a failed check: DeleteObject requires no checksum, works anywhere
        if written and not deleted:
            try:
                await s3_manager.client.delete_object(
                    Bucket=settings.s3_bucket, Key=key
                )
            except Exception as e:  # noqa: BLE001  # cleanup only
                logger.warning(f"S3 | probe object {key} left behind: {e!r}")


def _altered(stored: bytes | None) -> str:
    if stored is None:
        return "the object just written can't be read back"
    if (
        stored.startswith(f"{len(_PROBE_BODY):x}\r\n".encode())
        and b"\r\n0\r\n" in stored
    ):
        return (
            "the store kept the aws-chunked encoding of the upload in the object: it doesn't "
            "support the trailing checksums botocore sends over HTTPS. Set "
            'aws_request_checksum_calculation = "when_required"'
        )
    return (
        f"the object read back differs from the one written ({len(stored)} bytes instead "
        f"of {len(_PROBE_BODY)})"
    )


def _hint(step: str, status: int) -> str:
    """What to set, for the refusals (400 Bad Request / BadDigest, 501 Not Implemented) that
    the checksums MarkGate sends can explain — not for an access denied."""
    if status not in (400, 501):
        return ""
    if step.startswith("upload") and (
        request_checksum_calculation(s3_manager.client) == "when_supported"
    ):
        return (
            ". If the store doesn't support the trailing checksums botocore sends over HTTPS "
            '(aws-chunked), set aws_request_checksum_calculation = "when_required"'
        )
    if step.startswith("delete") and not settings.s3_content_md5:
        return (
            ". If the store wants a Content-MD5 on DeleteObjects (e.g. BadDigest), set "
            "s3_content_md5 = true"
        )
    return ""


# ---------------------------------------------------------------------------
# Redis client manager
# ---------------------------------------------------------------------------


class RedisManager:
    def __init__(self):
        self._client: Redis | None = None

    @property
    def client(self) -> Redis:
        if self._client is None:
            raise RuntimeError("Redis client is not initialized. Check lifespan.")
        return self._client

    @client.setter
    def client(self, value: Redis):
        self._client = value


redis_manager = RedisManager()


# ---------------------------------------------------------------------------
# App lifespan: initialize and teardown S3 + Redis clients
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_app: FastAPI | None = None):
    """Start and stop S3 and Redis clients.
    S3 is only initialized when S3_CACHE_ENABLED=True.
    """
    # noinspection PyAbstractClass
    async with AsyncExitStack() as stack:
        redis_c = await stack.enter_async_context(
            Redis(
                host=settings.redis_host,
                port=settings.redis_port,
                db=0,
                decode_responses=True,
                socket_timeout=settings.redis_socket_timeout,
            )
        )
        redis_manager.client = redis_c

        # Redis startup check — mandatory: app cannot function without it
        redis_status, redis_msg = await check_redis_health()
        if redis_status != "ok":
            raise RuntimeError(f"Redis unreachable at startup: {redis_msg}")
        logger.info(f"Redis OK ({settings.redis_host}:{settings.redis_port})")

        if settings.s3_cache_enabled:
            s3_c = await stack.enter_async_context(
                s3_manager.session.client(
                    service_name="s3",
                    # None (unset) = botocore resolves it as usual: AWS_* environment
                    # variables, ~/.aws files, IAM role, its own defaults
                    endpoint_url=settings.aws_endpoint_url_s3,
                    aws_access_key_id=settings.aws_access_key_id,
                    aws_secret_access_key=settings.aws_secret_access_key,
                    region_name=settings.aws_default_region,
                    config=BotoConfig(
                        max_pool_connections=settings.s3_max_pool_connections,
                        request_checksum_calculation=settings.aws_request_checksum_calculation,
                        response_checksum_validation=settings.aws_response_checksum_validation,
                    ),
                )
            )
            s3_manager.client = s3_c
            if settings.s3_content_md5:
                s3_c.meta.events.register(
                    "before-call.s3",
                    content_md5_handler(
                        request_checksum_calculation(s3_c) == "when_required"
                    ),
                )
            options = (
                f"{s3_c.meta.endpoint_url}, bucket: {settings.s3_bucket}, request checksums: "
                f"{request_checksum_calculation(s3_c)}, content-md5: "
                f"{'on' if settings.s3_content_md5 else 'off'}"
            )

            # S3 startup check — non-blocking: app runs in cache-bypass mode if unreachable.
            # Reachable, it must also handle what MarkGate sends, or the app refuses to start.
            s3_status, s3_msg = await check_s3_health()
            if s3_status != "ok":
                logger.warning(
                    f"S3 unreachable at startup ({s3_msg}) — cache bypassed until S3 recovers"
                )
            else:
                try:
                    await check_s3_compatibility()
                except S3Incompatible as e:
                    raise RuntimeError(
                        f"S3 compatibility check failed ({options}): {e}"
                    ) from e
                except Exception as e:  # noqa: BLE001  # check could not run (S3 unreachable): degraded, as before
                    logger.warning(
                        f"S3 OK ({options}), but its compatibility check could not run: {e!r}"
                    )
                else:
                    logger.info(f"S3 OK ({options})")
        else:
            logger.info(
                "S3 cache disabled (S3_CACHE_ENABLED=False) — all requests forwarded to upstream"
            )

        yield
