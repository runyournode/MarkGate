"""Access tracking: what the retention needs to know about each request, buffered in Redis.

Nothing is written to S3 on a request: one Lua call per request records, under keys `retention:*`,
the last access of a processing (`{hash}|{signature}`) and of a content-named images folder
(`{hash}|{backend}`), hit counters and processing events. The daily job (job.py) flushes them
into the index (index.py) on S3 and deletes them, so Redis only ever holds a day of accesses.

- Dates are the Redis server time (`TIME` in the script): one clock for every MarkGate instance,
  so an instance with a wrong clock cannot record a wrong access date.
- Tracking never fails a request: errors are logged, and each call is bounded by
  TRACKING_TIMEOUT_S (Redis down must not slow cached answers down).
- Losing these keys loses at most the accesses since the last flush: the job detects it
  (`retention:epoch`) and then delays any purge by one retention period (index.grace_from).
"""

import asyncio
import json
import logging
from dataclasses import asdict, dataclass

from redis.commands.core import AsyncScript

from storage import redis_manager

logger = logging.getLogger("markgate")

TRACKING_TIMEOUT_S = 0.5
"""Longest a request waits for its tracking call."""
EVENTS_CAP = 1_000_000
"""Most events kept between two flushes (the oldest are dropped beyond)."""

PREFIX = "retention:"
P_ACCESS = PREFIX + "p:access"
"""ZSET processing member → last access (epoch s, Redis time)."""
P_HITS = PREFIX + "p:hits"
"""HASH processing member → cache hits since the last flush."""
P_HIT_MS = PREFIX + "p:hit_ms"
"""HASH processing member → total duration (ms) of those hits."""
P_INFO = PREFIX + "p:info"
"""HASH processing member → ProcessingInfo JSON (latest)."""
IMG_ACCESS = PREFIX + "img:access"
"""ZSET images folder member → last access."""
EVENTS = PREFIX + "events"
"""LIST of "<epoch s>|<event JSON>": processings done, image names missing."""
EPOCH = PREFIX + "epoch"
"""Random id written by the job: gone = Redis lost its data (see job.py)."""

BUFFER_KEYS = (P_ACCESS, P_HITS, P_HIT_MS, P_INFO, IMG_ACCESS, EVENTS)
"""Keys renamed then flushed by the daily job."""

# KEYS: P_ACCESS P_HITS P_HIT_MS P_INFO IMG_ACCESS EVENTS
# ARGV: processing member | images member | info JSON | hit (0/1) | hit ms | event JSON | events cap
# An empty argument skips its part.
_RECORD_LUA = """
local t = redis.call('TIME')
local now = string.format('%d.%06d', t[1], t[2])
if ARGV[1] ~= '' then
  redis.call('ZADD', KEYS[1], 'GT', now, ARGV[1])
  if ARGV[3] ~= '' then redis.call('HSET', KEYS[4], ARGV[1], ARGV[3]) end
  if ARGV[4] == '1' then
    redis.call('HINCRBY', KEYS[2], ARGV[1], 1)
    redis.call('HINCRBY', KEYS[3], ARGV[1], ARGV[5])
  end
end
if ARGV[2] ~= '' then redis.call('ZADD', KEYS[5], 'GT', now, ARGV[2]) end
if ARGV[6] ~= '' then
  redis.call('RPUSH', KEYS[6], now .. '|' .. ARGV[6])
  redis.call('LTRIM', KEYS[6], -tonumber(ARGV[7]), -1)
end
return now
"""


@dataclass(frozen=True)
class ProcessingInfo:
    """What the index keeps about a processing, besides its dates and counters."""

    backend: str
    """backend_type (foil, docling, …)."""
    images_root: str
    """Prefix of its images (shared folder for content-named images, see services.images_root)."""
    content_addressed: bool
    """Its images are in the shared folder `{hash}|{backend}`, tracked on their own."""
    version: str
    filename: str
    """Last filename it was requested under."""


def processing_member(file_hash: str, signature: str) -> str:
    return f"{file_hash}|{signature}"


def images_member(file_hash: str, backend: str) -> str:
    return f"{file_hash}|{backend}"


def split_member(member: str) -> tuple[str, str]:
    """(hash, signature or backend) — a hash never contains '|', a signature may."""
    file_hash, rest = member.split("|", 1)
    return file_hash, rest


_script: AsyncScript | None = None
_script_client = None


async def _record(
    *,
    processing: str = "",
    images: str = "",
    info: ProcessingInfo | None = None,
    hit_ms: float | None = None,
    event: dict | None = None,
) -> None:
    global _script, _script_client
    try:
        client = redis_manager.client
        if _script is None or _script_client is not client:
            _script, _script_client = client.register_script(_RECORD_LUA), client
        async with asyncio.timeout(TRACKING_TIMEOUT_S):
            await _script(
                keys=list(BUFFER_KEYS),
                args=[
                    processing,
                    images,
                    json.dumps(asdict(info)) if info else "",
                    "1" if hit_ms is not None else "0",
                    round(hit_ms or 0),
                    json.dumps(event, separators=(",", ":")) if event else "",
                    EVENTS_CAP,
                ],
            )
    except Exception as e:  # noqa: BLE001  # never fails a request: at worst an access date is missed
        logger.warning(
            f"RETENTION | access not recorded | {processing or images} | {e!r}"
        )


async def touch(file_hash: str, signature: str) -> None:
    """A processing is requested: bump its last access, before its cache is read, so that a
    purge running meanwhile sees it (purge.py re-checks the live access before deleting)."""
    await _record(processing=processing_member(file_hash, signature))


async def hit(
    file_hash: str, signature: str, info: ProcessingInfo, duration_ms: float
) -> None:
    """A processing was served from the cache in `duration_ms` (its images folder counts as
    accessed too)."""
    await _record(
        processing=processing_member(file_hash, signature),
        images=images_member(file_hash, info.backend) if info.content_addressed else "",
        info=info,
        hit_ms=duration_ms,
    )


async def processed(
    file_hash: str,
    signature: str,
    info: ProcessingInfo,
    *,
    upstream_ms: float,
    wall_ms: float,
    stored_bytes: int | None,
    forced: bool,
) -> None:
    """The backend processed it (`stored_bytes` None: result not cached, e.g. S3 down). A
    processing of something the purge removed becomes a regret in the index."""
    stored = stored_bytes is not None
    await _record(
        processing=processing_member(file_hash, signature),
        images=(
            images_member(file_hash, info.backend)
            if stored and info.content_addressed
            else ""
        ),
        info=info,
        event={
            "kind": "processed",
            "member": processing_member(file_hash, signature),
            "upstream_ms": round(upstream_ms),
            "wall_ms": round(wall_ms),
            "stored_bytes": stored_bytes,
            "forced": forced,
        },
    )


async def images_lookup(file_hash: str, backend: str, found: int, missing: int) -> None:
    """POST /images: found images count as an access of their folder; missing ones are recorded
    (a regret when the purge removed them)."""
    member = images_member(file_hash, backend)
    await _record(
        images=member if found else "",
        event=(
            {"kind": "images_missing", "member": member, "names": missing}
            if missing
            else None
        ),
    )


@dataclass(frozen=True)
class Event:
    ts: float
    data: dict


def parse_event(raw: str) -> Event | None:
    """An EVENTS entry, or None if unreadable."""
    try:
        ts, payload = raw.split("|", 1)
        return Event(float(ts), json.loads(payload))
    except ValueError, json.JSONDecodeError:
        logger.warning(f"RETENTION | unreadable event dropped: {raw[:200]!r}")
        return None
