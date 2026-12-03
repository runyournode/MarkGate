"""Storage infrastructure: S3 and Redis client lifecycle, and all S3 I/O helpers."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from contextlib import asynccontextmanager, AsyncExitStack
from typing import TYPE_CHECKING, TypeVar, Type, Any

import aioboto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from fastapi import FastAPI
from pydantic import BaseModel
from redis.asyncio import Redis

from config.settings import settings
from media import image_mime

if TYPE_CHECKING:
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
    except Exception as e:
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
    except Exception as e:
        return "degraded", str(e)


# ---------------------------------------------------------------------------
# S3 I/O helpers
# ---------------------------------------------------------------------------

T = TypeVar("T", bound=BaseModel)


async def s3_key_exists(key: str) -> bool:
    """Check if a key exists in the S3 bucket."""
    try:
        await s3_manager.client.head_object(Bucket=settings.s3_bucket, Key=key)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "404":
            return False
        raise e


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


async def s3_get_pydantic(key: str, base_model: Type[T]) -> T:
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
async def lifespan(_app: FastAPI):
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
                    endpoint_url=settings.s3_endpoint,
                    aws_access_key_id=settings.s3_access_key,
                    aws_secret_access_key=settings.s3_secret_key,
                    region_name=settings.s3_region,
                    config=BotoConfig(
                        max_pool_connections=settings.s3_max_pool_connections
                    ),
                )
            )
            s3_manager.client = s3_c

            # S3 startup check — non-blocking: app runs in cache-bypass mode if unreachable
            s3_status, s3_msg = await check_s3_health()
            if s3_status == "ok":
                logger.info(
                    f"S3 OK ({settings.s3_endpoint}, bucket: {settings.s3_bucket})"
                )
            else:
                logger.warning(
                    f"S3 unreachable at startup ({s3_msg}) — cache bypassed until S3 recovers"
                )
        else:
            logger.info(
                "S3 cache disabled (S3_CACHE_ENABLED=False) — all requests forwarded to upstream"
            )

        yield
