import asyncio
import contextlib
import hashlib
import logging
import re
import time
import traceback
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum
from pathlib import Path as FilePath
from typing import Any, NamedTuple
from urllib.parse import quote, urlparse

import httpx
import redis
from fastapi import BackgroundTasks, HTTPException

import doc_header
from backends import BACKEND_HANDLERS
from backends.utils import UpstreamProcessingError
from config.loader import VERSION_CONFIGS
from config.settings import settings
from contracts import ProcessingConfig
from locking import ClientDisconnected, processing_lock, run_unless_abandoned
from media import get_mime_type, mime_to_ext
from retention import tracking
from schemas import (
    ExternalDocumentRequestHeaders,
    FailedRequestInfo,
    Metadata,
    ProcessedDocument,
    S3FileAliases,
)
from storage import (
    redis_manager,
    s3_get_content,
    s3_get_imgs,
    s3_get_pydantic,
    s3_is_active,
    s3_key_exists,
    s3_manager,
    s3_put_content,
    s3_put_imgs,
    s3_put_pydantic,
)

logger = logging.getLogger("markgate")


# ---------------------------------------------------------------------------
# Key builders — single source of truth for all S3 paths and Redis lock names
# ---------------------------------------------------------------------------


def compute_hash(content: bytes) -> str:
    """Return the SHA-256 hex digest of the given bytes."""
    return hashlib.sha256(content).hexdigest()


def get_lock_name(file_hash: str, signature: str) -> str:
    """Return the Redis lock key for a given file hash and cache signature."""
    return f"lock:processing:{file_hash}:{signature}"


def images_lock_name(images_root: str) -> str:
    """Redis lock of a shared (content-named) images folder: held while a processing writes its
    images and _images_names.txt, and by the retention purge of that folder, so the purge never
    deletes an image a processing is about to reference."""
    return f"lock:images:{images_root}"


IMAGES_LOCK_WAIT_S = 120
"""Longest a processing waits for its images folder (purged meanwhile) before giving up caching."""


def source_lock_name(file_hash: str) -> str:
    """Redis lock of a file hash's source file and _aliases.json."""
    return f"lock:uploading_source_file:{file_hash}"


class ImageKeys(NamedTuple):
    """Where a processing's images live in S3."""

    root: str
    """Prefix of the image objects; an image's key is f"{root}/{its Markdown path}"."""
    names_key: str
    """_images_names.txt: Markdown paths of this processing's images, one per line (internal)."""


def images_root(file_hash: str, signature: str, config: ProcessingConfig) -> str:
    """documents/{hash}/{backend_type} for content-named images (shared by every processing of
    the backend, see ProcessingConfig.content_addressed_images), else
    documents/{hash}/{signature}/images."""
    if config.content_addressed_images:
        return f"documents/{file_hash}/{config.backend_type}"
    return f"documents/{file_hash}/{signature}/images"


def build_s3_keys(
    file_hash: str, signature: str, config: ProcessingConfig
) -> tuple[str, str, str, ImageKeys]:
    """Returns (s3_root_key, s3_content_key, s3_metadata_key, image_keys).

    s3_root_key     : documents/{hash}/{signature}
    s3_content_key  : documents/{hash}/{signature}/content.md
    s3_metadata_key : documents/{hash}/{signature}/metadata.json   (backend metadata)
    image_keys      : see ImageKeys / images_root()

    `signature` comes from ProcessingConfig.cache_key() — see that method's docstring for what
    identifies "the same processing" across Versions and per-request overrides.
    """
    root = f"documents/{file_hash}/{signature}"
    image_keys = ImageKeys(
        root=images_root(file_hash, signature, config),
        names_key=f"{root}/_images_names.txt",
    )
    return root, f"{root}/content.md", f"{root}/metadata.json", image_keys


def build_s3_bg_keys(file_hash: str, mime: str) -> tuple[str, str]:
    """Returns (source_key, alias_key) for background S3 updates.

    source_key      : documents/{hash}/source.{ext}   (ext derived from detected MIME type)
    alias_key       : documents/{hash}/_aliases.json

    Cache hit dates and counts are not in S3 objects: they are tracked in Redis and flushed
    daily into the retention index (see retention/).
    """
    ext = mime_to_ext(mime)
    return f"documents/{file_hash}/source{ext}", f"documents/{file_hash}/_aliases.json"


async def background_update_s3(
    file_hash: str,
    version: Enum,
    filename: str,
    content: bytes,
    mime: str,
) -> None:
    """Upload the source file if new, and add `filename` to _aliases.json, under the source
    lock of the file hash. The processed document is out of scope (see update_s3_processed)."""
    if not settings.s3_cache_enabled:
        return

    source_key, alias_key = build_s3_bg_keys(file_hash, mime)
    try:
        async with redis_manager.client.lock(
            source_lock_name(file_hash),
            timeout=settings.redis_lock_timeout,
            blocking_timeout=settings.redis_blocking_timeout,
        ):
            step = "unknown"
            try:
                step = "source upload"
                if not await s3_key_exists(source_key):
                    start_time = time.perf_counter()
                    logger.info(
                        f"BG [{version.value}] | Uploading source file: {filename} | Hash: {file_hash}"
                    )
                    await s3_manager.client.put_object(
                        Bucket=settings.s3_bucket,
                        Key=source_key,
                        Body=content,
                        ContentType=mime,
                        Metadata={"original_name": quote(filename)},
                        ContentDisposition=f"attachment; filename*=UTF-8''{quote(filename)}",
                    )
                    duration = (time.perf_counter() - start_time) * 1000
                    logger.info(
                        f"BG [{version.value}] | Uploaded to S3 | Duration: {duration:.2f}ms | File: {filename} | Hash: {file_hash}"
                    )

                step = "aliases update"
                if await s3_key_exists(alias_key):
                    aliases = await s3_get_pydantic(alias_key, S3FileAliases)
                    if filename not in aliases.filenames:
                        logger.debug(
                            f"BG [{version.value}] | Adding alias | File: {filename}"
                        )
                        aliases.filenames.append(filename)
                        await s3_put_pydantic(alias_key, aliases)
                else:
                    logger.debug(
                        f"BG [{version.value}] | Creating new alias file | File: {filename}"
                    )
                    await s3_put_pydantic(
                        alias_key,
                        S3FileAliases(file_hash=file_hash, filenames=[filename]),
                    )
            except Exception as e:  # noqa: BLE001  # background S3 write: logged, never raised
                logger.error(
                    f"BG [{version.value}] | ERROR during {step} | Hash: {file_hash} | File: {filename} | Error: {e}"
                )
    except (
        redis.exceptions.RedisError
    ) as e:  # lock unavailable: nothing written, no harm
        logger.warning(
            f"BG [{version.value}] | SKIPPED - Redis unavailable | Hash: {file_hash} | File: {filename} | Error: {e}"
        )


async def update_s3_processed(
    processed_document: ProcessedDocument,
    config: ProcessingConfig,
    s3_content_key: str,
    s3_metadata_key: str,
    image_keys: ImageKeys,
    version: Enum,
    filename: str,
) -> int:
    """Upload the processed document (images, image names, metadata, Markdown) to S3 and return
    its size in bytes (shared images included, whether written now or already there).

    content.md is written last: its presence is what makes a cache hit, so an interrupted write
    never yields a hit with missing images or metadata.
    Must be called within the versioned Redis lock, not as a background task. Shared images and
    their names file are written under the folder's lock too (images_lock_name).
    """
    images = processed_document.images
    names = "\n".join(images)
    metadata_json = (
        processed_document.metadata.model_dump_json()
        if processed_document.metadata
        else None
    )
    stored_bytes = (
        sum(len(data) for data in images.values())
        + len(names.encode())
        + len(processed_document.page_content.encode())
        + len((metadata_json or "").encode())
    )
    async with (
        redis_manager.client.lock(
            images_lock_name(image_keys.root),
            timeout=settings.redis_lock_timeout,
            blocking_timeout=IMAGES_LOCK_WAIT_S,
        )
        if config.content_addressed_images
        else contextlib.nullcontext()
    ):
        if images:
            start = time.perf_counter()
            written = await s3_put_imgs(
                image_keys.root, images, skip_existing=config.content_addressed_images
            )
            logger.info(
                f"CACHE [{version.value}] | WRITE images ({written} new / {len(images)}) | {(time.perf_counter() - start) * 1000:.0f} ms | File: {filename}"
            )
        await s3_put_content(image_keys.names_key, names, content_type="text/plain")

    if metadata_json is not None:
        start = time.perf_counter()
        await s3_put_content(
            s3_metadata_key, metadata_json, content_type="application/json"
        )
        logger.debug(
            f"CACHE [{version.value}] | WRITE metadata.json | {(time.perf_counter() - start) * 1000:.0f} ms | File: {filename}"
        )

    start = time.perf_counter()
    await s3_put_content(s3_content_key, processed_document.page_content)
    logger.info(
        f"CACHE [{version.value}] | WRITE content.md | {(time.perf_counter() - start) * 1000:.0f} ms | File: {filename}"
    )
    return stored_bytes


_MAX_ERROR_BODY_CHARS = 20_000


def upstream_error_details(error: Exception) -> dict[str, Any] | None:
    """What the backend said about a failure: UpstreamProcessingError's payload, or a non-2xx
    response's status and body (parsed JSON when possible — foil-serve answers {"detail": ...})."""
    if isinstance(error, UpstreamProcessingError):
        return error.details
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        try:
            body: Any = response.json()
        except ValueError:
            body = response.text[:_MAX_ERROR_BODY_CHARS]
        return {
            "status_code": response.status_code,
            "url": str(response.request.url),
            "body": body,
        }
    return None


# Backend 4xx about the document itself, relayed as is: retrying is pointless, it's not an outage.
# 503 (backend busy or a worker crashed) and 504 (backend timeout) are relayed too, 503 with the
# backend's Retry-After. Any other backend status (500/502, and 401/403/404 = MarkGate's own
# credentials/URL) becomes a 502.
_RELAYED_UPSTREAM_STATUSES = frozenset({400, 413, 415, 422, 503, 504})
_MAX_CLIENT_REASON_CHARS = 500
_URL = re.compile(r"https?://\S+")


def _redact(reason: str) -> str:
    """Strip what the client mustn't see from a backend message: URLs (an httpx error quoted by
    the backend carries the URL it called). Truncated to _MAX_CLIENT_REASON_CHARS."""
    reason = _URL.sub("<upstream>", reason)
    if len(reason) > _MAX_CLIENT_REASON_CHARS:
        reason = reason[:_MAX_CLIENT_REASON_CHARS] + "…"
    return reason


def _http_error_reason(response: httpx.Response) -> str:
    """The backend's own `detail` (foil-serve / FastAPI: {"detail": "<str>"}) for a 4xx/5xx,
    else just its status."""
    if response.status_code not in (401, 403, 404):
        try:
            detail = response.json().get("detail")
        except ValueError, AttributeError:
            detail = None
        if isinstance(detail, str) and detail:
            return detail
    return f"the backend answered HTTP {response.status_code}"


def classify_upstream_error(error: Exception) -> tuple[int, str]:
    """(HTTP status for the client, reason) of an upstream failure. The reason is the backend's
    own explanation when there is one, redacted (no URL); never a raw body or a traceback."""
    if isinstance(error, UpstreamProcessingError):
        return error.status_code, _redact(error.client_reason)
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        status = code if code in _RELAYED_UPSTREAM_STATUSES else 502
        return status, _redact(_http_error_reason(error.response))
    if isinstance(error, httpx.ConnectTimeout):
        return 504, "the backend is unreachable (connection timed out)"
    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
        return 504, "the backend timed out"
    if isinstance(error, httpx.TransportError):
        return 502, "the backend is unreachable"
    return 502, "internal error"


def upstream_retry_after(error: Exception) -> str | None:
    """The backend's Retry-After of a 503 (delay in seconds or HTTP date), else None."""
    if not (
        isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 503
    ):
        return None
    value = error.response.headers.get("retry-after", "").strip()
    if value.isdigit():
        return value
    try:
        parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    return value


def document_not_involved(error: Exception) -> str | None:
    """Why a failure owes nothing to the document (then it isn't archived), else None.

    Only two cases are certain: the backend refused for load (foil-serve's upload budget: 503
    *with* Retry-After), or was never reached. A 503 without Retry-After (worker / LibreOffice
    crash) or a 504 (timeout) may come from the document itself: archived.
    """
    if upstream_retry_after(error) is not None:
        return "backend busy (503 + Retry-After)"
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "backend unreachable"
    return None


def error_text(error: BaseException) -> str:
    """An error's message, or its type when it has none (httpx's ConnectTimeout, ReadTimeout…)."""
    return str(error) or type(error).__name__


def upstream_failure_detail(
    error: Exception, version: Enum, filename: str, file_hash: str
) -> tuple[int, str]:
    """(HTTP status, message) returned to the client for an upstream failure. The message names
    the hash under which the full details are archived (failed_requests/*_{hash[:12]}_*);
    verbose_errors appends the raw error and upstream response body."""
    status, reason = classify_upstream_error(error)
    detail = f"[{version.value}] Processing failed for '{filename}': {reason} (sha256: {file_hash[:12]})"
    if settings.verbose_errors:
        detail += f"\nUpstream error: {error_text(error)}"
        if isinstance(error, httpx.HTTPStatusError):
            detail += f"\nUpstream response body: {error.response.text}"
    return status, detail


async def save_failed_request(
    file_content: bytes,
    filename: str,
    file_hash: str,
    version: Enum,
    error: Exception,
    upstream_duration_ms: float,
) -> None:
    """Fire-and-forget: save failed request artifacts for debugging.
    Tries S3 first (if enabled), then falls back to FAILED_REQUESTS_LOCAL_DIR.
    """
    now = datetime.now(tz=UTC)
    prefix = f"{settings.failed_requests_s3_prefix}/{now.strftime('%Y%m%dT%H%M%S')}_{file_hash[:12]}_{version.value}"
    mime = await asyncio.to_thread(get_mime_type, file_content)
    ext = mime_to_ext(mime)
    client_status_code, client_message = upstream_failure_detail(
        error, version, filename, file_hash
    )
    info = FailedRequestInfo(
        timestamp=now,
        version=version.value,
        filename=filename,
        file_hash=file_hash,
        error_type=type(error).__name__,
        error_message=str(error),
        upstream_duration_ms=upstream_duration_ms,
        upstream_details=upstream_error_details(error),
        traceback="".join(traceback.format_exception(error)),
        client_status_code=client_status_code,
        client_message=client_message,
    )

    if s3_is_active():
        try:
            await s3_manager.client.put_object(
                Bucket=settings.s3_bucket,
                Key=f"{prefix}/source{ext}",
                Body=file_content,
                ContentType=mime,
            )
            await s3_put_pydantic(f"{prefix}/error.json", info)
            logger.info(
                f"FAIL [{version.value}] | Saved failed request to S3 | Hash: {file_hash}"
            )
            return
        except Exception as e:  # noqa: BLE001  # S3 archive failed: local fallback
            logger.warning(
                f"FAIL [{version.value}] | Could not save failed request to S3, trying local fallback | Error: {e}"
            )

    if settings.failed_requests_local_dir:
        try:
            local_dir = FilePath(settings.failed_requests_local_dir) / prefix
            local_dir.mkdir(parents=True, exist_ok=True)
            (local_dir / f"source{ext}").write_bytes(file_content)
            (local_dir / "error.json").write_text(info.model_dump_json())
            logger.info(
                f"FAIL [{version.value}] | Saved failed request locally | Path: {local_dir} | Hash: {file_hash}"
            )
        except Exception as e:  # noqa: BLE001  # fallback failed too: logged, the error answer goes out
            logger.error(
                f"FAIL [{version.value}] | Could not save failed request locally | Error: {e}"
            )
    else:
        logger.warning(
            f"FAIL [{version.value}] | Failed request not archived: S3 unavailable and FAILED_REQUESTS_LOCAL_DIR not set | Hash: {file_hash}"
        )


async def gather_images(
    processed_document: ProcessedDocument,
    from_cache: bool,
    image_keys: ImageKeys,
    version: Enum,
    filename: str,
) -> dict[str, bytes]:
    """Return this document's images (raw bytes, keyed by Markdown path).

    On a fresh upstream call, `processed_document.images` already carries them — no IO. On a cache
    hit, `_resolve_document()` always returns `images={}` (cache reads skip S3 image retrieval
    unless needed) — this reads the processing's _images_names.txt and fetches exactly those
    images, so only images of this processing are served even from a shared images folder.
    """
    if not from_cache:
        return processed_document.images

    start = time.perf_counter()
    if not await s3_key_exists(image_keys.names_key):
        logger.warning(
            f"CACHE [{version.value}] | _images_names.txt missing, serving no image | File: {filename}"
        )
        return {}
    names = [
        name
        for name in (await s3_get_content(image_keys.names_key)).splitlines()
        if name
    ]
    images = await s3_get_imgs(image_keys.root, names)
    if missing := [name for name in names if name not in images]:
        logger.warning(
            f"CACHE [{version.value}] | {len(missing)} image(s) listed but not in S3: {missing} | File: {filename}"
        )
    logger.info(
        f"CACHE [{version.value}] | READ images ({len(images)}) | "
        f"{(time.perf_counter() - start) * 1000:.0f} ms | File: {filename}"
    )
    return images


async def get_images_by_name(
    file_hash: str, config: ProcessingConfig, names: list[str]
) -> tuple[dict[str, bytes], list[str]]:
    """Fetch content-named images of a document by Markdown path (POST /images).
    Returns (found images, missing names). `config` only needs to be of the images' backend."""
    images = await s3_get_imgs(images_root(file_hash, "", config), names)
    return images, [name for name in names if name not in images]


# ---------------------------------------------------------------------------
# Core document resolution (cache or upstream)
# ---------------------------------------------------------------------------


_background_tasks: set[asyncio.Task] = set()

REDIS_DOWN_RETRY_AFTER = "5"
"""Retry-After (s) of the 503 answered when a processing can't take its lock (Redis down)."""


def _spawn(coro) -> None:
    """Fire-and-forget `coro`, keeping a reference until it ends (asyncio only keeps weak ones:
    an unreferenced task can be garbage-collected before it finishes)."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _read_cached(
    s3_content_key: str, s3_metadata_key: str
) -> ProcessedDocument | None:
    """The cached processing (Markdown + backend metadata, no images), or None on a miss.
    Raises on an S3 error."""
    if not await s3_key_exists(s3_content_key):
        return None
    page_content = await s3_get_content(s3_content_key)
    metadata = (
        await s3_get_pydantic(s3_metadata_key, Metadata)
        if await s3_key_exists(s3_metadata_key)
        else None
    )
    return ProcessedDocument(page_content=page_content, metadata=metadata, images={})


async def _resolve_document(
    config: ProcessingConfig,
    version: Enum,
    file_hash: str,
    filename: str,
    file_content: bytes,
    upstream_headers: dict[str, str],
    s3_content_key: str,
    s3_metadata_key: str,
    image_keys: ImageKeys,
    lock_name: str,
    force_reprocess: bool,
    disconnected: asyncio.Event | None = None,
    signature: str = "",
    info: tracking.ProcessingInfo | None = None,
) -> tuple[ProcessedDocument, bool]:
    """Resolve a document from cache or by calling the upstream backend.

    The cache is read first without lock, then again within the processing lock (see
    locking.py), which is held until the result is written to S3.

    Returns (ProcessedDocument, from_cache).
    On cache hit, ProcessedDocument.images is always empty — use gather_images() if images are needed.
    On upstream failure, saves artifacts to failed_requests/ in S3 (unless the document isn't
    involved, see document_not_involved) then re-raises.
    Raises ClientDisconnected when `disconnected` is set and nobody else waits for this
    processing (see locking.run_unless_abandoned); the S3 write itself is never cancelled.
    A processing done is reported to the retention tracking when `info` is given.
    """
    resolve_start = time.perf_counter()
    disconnected = disconnected or asyncio.Event()
    s3_ok = s3_is_active()

    async def look_up(when: str) -> ProcessedDocument | None:
        """The cached result, or None (miss, or S3 failing: s3_ok is then cleared)."""
        nonlocal s3_ok
        if not s3_ok or force_reprocess:
            return None
        start = time.perf_counter()
        try:
            cached = await _read_cached(s3_content_key, s3_metadata_key)
        except Exception as e:  # noqa: BLE001  # cache read failure: the cache is bypassed
            logger.warning(
                f"CACHE [{version.value}] | READ ERROR - bypassing cache | File: {filename} | Error: {e}"
            )
            s3_ok = False
            return None
        if cached is not None:
            logger.info(
                f"CACHE [{version.value}] | HIT{when} | S3 read: {(time.perf_counter() - start) * 1000:.0f} ms | File: {filename}"
            )
        return cached

    # Lock-free first look: content.md is written last, so its presence means a complete result.
    # A hit is thus served without Redis (only a processing needs the lock).
    if cached := await look_up(""):
        return cached, True

    async with processing_lock(lock_name, disconnected):
        # Again under the lock: the processing we waited for has just cached it.
        if cached := await look_up(" (after wait)"):
            return cached, True

        if force_reprocess:
            log_prefix = "FORCED REPROCESS"
        elif not settings.s3_cache_enabled:
            log_prefix = "CACHE DISABLED"
        elif not s3_ok:
            log_prefix = "CACHE NOT REACHEABLE"
        else:
            log_prefix = "CACHE MISS"
        logger.info(
            f"PROC [{version.value}] | {log_prefix} | Calling upstream backend | File: {filename}"
        )

        upstream_start = time.perf_counter()
        try:
            processed_document = await run_unless_abandoned(
                call_upstream_backend(
                    config=config,
                    file_content=file_content,
                    headers=upstream_headers,
                    filename=filename,
                ),
                lock_name,
                disconnected,
                label=f"[{version.value}] | File: {filename}",
            )
        except ClientDisconnected:
            raise
        except Exception as e:
            if reason := document_not_involved(e):
                logger.info(
                    f"FAIL [{version.value}] | Not archived: {reason} | File: {filename}"
                )
            else:
                _spawn(
                    save_failed_request(
                        file_content=file_content,
                        filename=filename,
                        file_hash=file_hash,
                        version=version,
                        error=e,
                        upstream_duration_ms=(time.perf_counter() - upstream_start)
                        * 1000,
                    )
                )
            raise

        upstream_duration = (time.perf_counter() - upstream_start) * 1000

        stored_bytes: int | None = None
        if not s3_ok:
            logger.warning(
                f"CACHE [{version.value}] | WRITE SKIPPED - S3 unreachable (read failed earlier) - result not cached | File: {filename}"
            )
        else:
            try:
                stored_bytes = await update_s3_processed(
                    processed_document,
                    config,
                    s3_content_key,
                    s3_metadata_key,
                    image_keys,
                    version,
                    filename,
                )
            except Exception as e:  # noqa: BLE001  # cache write failure: answered, not cached
                logger.warning(
                    f"CACHE [{version.value}] | WRITE ERROR - result not cached | File: {filename} | Error: {e}"
                )

        if info is not None and settings.s3_cache_enabled:
            _spawn(
                tracking.processed(
                    file_hash,
                    signature,
                    info,
                    upstream_ms=upstream_duration,
                    wall_ms=(time.perf_counter() - resolve_start) * 1000,
                    stored_bytes=stored_bytes,
                    forced=force_reprocess,
                )
            )
        logger.info(
            f"PROC [{version.value}] | OK | Upstream: {upstream_duration:.0f} ms | File: {filename}"
        )
        return processed_document, False


def upstream_timeouts() -> httpx.Timeout:
    """The backend call's timeouts: upstream_timeout for the processing, but a short
    upstream_connect_timeout to open the connection."""
    return httpx.Timeout(
        settings.upstream_timeout, connect=settings.upstream_connect_timeout
    )


async def call_upstream_backend(
    config: ProcessingConfig,
    file_content: bytes,
    headers: dict[str, str],
    filename: str,
) -> ProcessedDocument:
    """Send the file to the appropriate upstream backend and return a ProcessedDocument.

    `config` must already reflect any per-request overrides (see ProcessingConfig.with_overrides).
    Routing is backend_type-based. Raises on unknown backend, non-2xx HTTP status, or empty
    page_content. Stamps `extraction_engine` (backend_type, e.g. "foil"/"xberg") onto the result's
    metadata here, once, rather than in every backend module.
    """
    handler = BACKEND_HANDLERS.get(config.backend_type)
    if handler is None:
        raise NotImplementedError(
            f"No backend handler registered for backend_type='{config.backend_type}'. "
            f"Available: {list(BACKEND_HANDLERS)}"
        )
    async with httpx.AsyncClient(timeout=upstream_timeouts()) as async_client:
        result = await handler(config, file_content, headers, filename, async_client)
    existing = result.metadata.root if result.metadata else {}
    result.metadata = Metadata({**existing, "extraction_engine": config.backend_type})
    return result


async def resolve_request(
    headers_data: ExternalDocumentRequestHeaders,
    version: Enum,
    config: ProcessingConfig,
    background_tasks: BackgroundTasks,
    api_key: str,
    file_content: bytes,
    force_reprocess: bool,
    route: str = "",
    disconnected: asyncio.Event | None = None,
) -> tuple[ProcessedDocument, bool, str, str, ImageKeys, float]:
    """Shared preamble for all process routes.

    `config` is the Version's ProcessingConfig with any per-request overrides already applied
    (see ProcessingConfig.with_overrides) — callers look it up once and pass it down here.

    Computes the hash, logs the incoming request, schedules the S3 background
    update, and resolves the document (cache or upstream).

    The response is completed by _stamp_source() with `source_sha256`, `extraction_engine` and
    `extraction_engine_conf` metadata and a doc_header line (not stored: all known from the
    request), which a client needs to call POST /images.

    Returns (processed_document, from_cache, filename, file_hash, image_keys, start_time).
    Raises HTTPException on an empty file (422, before anything else), Redis unreachable for a
    document not cached (503 + Retry-After), lock timeout (504),
    upstream failure (status from classify_upstream_error, with the backend's Retry-After) or
    client gone (499, see locking.run_unless_abandoned; `disconnected` is set by the caller).
    """
    start_time = time.perf_counter()

    if not file_content:
        logger.warning(
            f"REQ [{version.value}] | EMPTY FILE rejected | File: {headers_data.filename}"
        )
        raise HTTPException(
            status_code=422,
            detail=f"[{version.value}] '{headers_data.filename}' is empty (0 bytes).",
        )

    file_hash, mime = await asyncio.gather(
        asyncio.to_thread(compute_hash, file_content),
        asyncio.to_thread(get_mime_type, file_content),
    )
    filename = headers_data.filename
    signature = config.cache_key(version.value, mime)

    label = f" | {route}" if route else ""
    logger.info(
        f"REQ [{version.value}]{label} | File: {filename} | Hash: {file_hash} | MIME: {mime} | Key: {signature} | ClientKey: {api_key[:4]}***"
    )

    _, s3_content_key, s3_metadata_key, image_keys = build_s3_keys(
        file_hash, signature, config
    )
    lock_name = get_lock_name(file_hash, signature)

    info = tracking.ProcessingInfo(
        backend=config.backend_type,
        images_root=image_keys.root,
        content_addressed=config.content_addressed_images,
        version=version.value,
        filename=filename,
    )
    if s3_is_active():
        background_tasks.add_task(
            background_update_s3, file_hash, version, filename, file_content, mime
        )
        await tracking.touch(file_hash, signature)

    try:
        processed_document, from_cache = await _resolve_document(
            config=config,
            version=version,
            file_hash=file_hash,
            filename=filename,
            file_content=file_content,
            upstream_headers={
                "Content-Type": mime,
                "X-Filename": headers_data.x_filename,
            },
            s3_content_key=s3_content_key,
            s3_metadata_key=s3_metadata_key,
            image_keys=image_keys,
            lock_name=lock_name,
            force_reprocess=force_reprocess,
            disconnected=disconnected,
            signature=signature,
            info=info,
        )
    except ClientDisconnected:
        duration = (time.perf_counter() - start_time) * 1000
        logger.warning(
            f"REQ [{version.value}]{label} | CLIENT DISCONNECTED - abandoned | File: {filename} | Hash: {file_hash} | Duration: {duration:.0f} ms"
        )
        raise HTTPException(status_code=499, detail="Client closed the request")
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as e:
        # Only a processing needs Redis (its lock): a cached document is served without it.
        duration = (time.perf_counter() - start_time) * 1000
        logger.error(
            f"LOCK [{version.value}]{label} | REDIS DOWN - processing refused | File: {filename} | Hash: {file_hash} | Duration: {duration:.0f} ms | Error: {error_text(e)}"
        )
        detail = f"[{version.value}] Lock service (Redis) unavailable: '{filename}' is not cached and cannot be processed now — retry shortly."
        if settings.verbose_errors and str(e):
            detail += f"\nRedis error: {e}"
        raise HTTPException(
            status_code=503,
            detail=detail,
            headers={"Retry-After": REDIS_DOWN_RETRY_AFTER},
        )
    except redis.exceptions.LockError as e:
        duration = (time.perf_counter() - start_time) * 1000
        logger.error(
            f"LOCK [{version.value}]{label} | TIMEOUT | File: {filename} | Hash: {file_hash} | Duration: {duration:.0f} ms"
        )
        detail = f"[{version.value}] Lock timeout while processing '{filename}'. The file may already be queued — retry shortly."
        if settings.verbose_errors and str(e):
            detail += f"\nRedis error: {e}"
        raise HTTPException(status_code=504, detail=detail)
    except Exception as e:  # noqa: BLE001  # any backend failure becomes an HTTP error (upstream_failure_detail)
        duration = (time.perf_counter() - start_time) * 1000
        status, detail = upstream_failure_detail(e, version, filename, file_hash)
        logger.error(
            f"PROC [{version.value}]{label} | UPSTREAM FAIL | HTTP {status} | File: {filename} | Hash: {file_hash} | Duration: {duration:.0f} ms | Error: {error_text(e)}"
            + (
                f" | Upstream body: {e.response.text[:500]}"
                if isinstance(e, httpx.HTTPStatusError)
                else ""
            )
        )
        retry_after = upstream_retry_after(e)
        raise HTTPException(
            status_code=status,
            detail=detail,
            headers={"Retry-After": retry_after} if retry_after else None,
        )

    if from_cache:
        _spawn(
            tracking.hit(
                file_hash,
                signature,
                info,
                (time.perf_counter() - start_time) * 1000,
            )
        )
    _stamp_source(processed_document, file_hash, mime, file_content, config, version)

    return processed_document, from_cache, filename, file_hash, image_keys, start_time


def _supports_image_lookup(backend_type: str) -> bool:
    """True when a configured backend of this type serves its images through POST /images."""
    return any(
        cfg.backend_type == backend_type and cfg.content_addressed_images
        for cfg in VERSION_CONFIGS.values()
    )


def _stamp_source(
    processed_document: ProcessedDocument,
    file_hash: str,
    mime: str,
    file_content: bytes,
    config: ProcessingConfig,
    version: Enum,
) -> None:
    """Complete the response (never the S3 cache, already written) with what identifies the
    source document — what a client needs to call POST /images:

    - metadata `source_sha256` / `extraction_engine` / `extraction_engine_conf`;
    - a doc_header line at the top of page_content (when enabled and the Markdown references
      content-named images).

    Normally these describe this request (uploaded file's hash, this Version's backend). When the
    upload is a Markdown file exported from MarkGate (it starts with a doc_header), they describe
    the original document instead — its images are stored under the original's hash — and
    `input_sha256` keeps the hash of the bytes actually received.
    """
    upload_header = doc_header.parse_upload(file_content, mime)
    source = upload_header or doc_header.DocHeader(
        file_hash, config.backend_type, version.value
    )

    existing = processed_document.metadata.root if processed_document.metadata else {}
    metadata = {
        **existing,
        "source_sha256": source.source_sha256,
        "extraction_engine": source.extraction_engine,
    }
    if source.extraction_engine_conf:
        metadata["extraction_engine_conf"] = source.extraction_engine_conf
    if source.source_sha256 != file_hash:
        metadata["input_sha256"] = file_hash
    processed_document.metadata = Metadata(metadata)

    if (
        settings.markdown_header
        and _supports_image_lookup(source.extraction_engine)
        and doc_header.has_image_refs(processed_document.page_content)
    ):
        processed_document.page_content = doc_header.apply(
            processed_document.page_content, source
        )


async def check_backends_health() -> dict[str, tuple[str, str | None]]:
    """Probe all upstream backends. Deduplicates by base URL.
    Returns {version_value: (status, message|None)}.
    status: 'ok' | 'degraded' | 'unhealthy'
    """
    base_url_to_versions: dict[str, list[str]] = {}
    for ver, cfg in VERSION_CONFIGS.items():
        parsed = urlparse(cfg.upstream_url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        base_url_to_versions.setdefault(base, []).append(ver.value)

    base_results: dict[str, tuple[str, str | None]] = {}
    async with httpx.AsyncClient(timeout=3.0) as client:
        for base_url in base_url_to_versions:
            try:
                resp = await client.get(f"{base_url}/health")
                if resp.is_success:
                    base_results[base_url] = ("ok", None)
                else:
                    base_results[base_url] = ("degraded", f"HTTP {resp.status_code}")
            except Exception as e:  # noqa: BLE001  # health probe: a failure is a status
                base_results[base_url] = ("unhealthy", str(e))

    result: dict[str, tuple[str, str | None]] = {}
    for ver, cfg in VERSION_CONFIGS.items():
        parsed = urlparse(cfg.upstream_url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        result[ver.value] = base_results[base]
    return result
