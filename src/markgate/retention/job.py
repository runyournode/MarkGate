"""The retention job — daily (scheduler.py), or on demand (admin routes, CLI: sync / purge /
rebuild) — run by one instance at a time (lock `lock:retention:run`):

1. load the index from S3 — or repair it: newest sound backup, else rebuild from S3;
2. detect a Redis data loss (`retention:epoch` gone or changed) → grace period;
3. flush the Redis buffer into the index: its keys are renamed atomically (new accesses go to
   fresh keys), merged, and deleted only once the index is safely written — a flush cut short is
   merged again next time (dates by MAX: exact; hit counters: possibly counted twice);
4. purge (purge.py) when asked: the daily job per retention_enabled / retention_dry_run;
5. write the index and today's backup (BACKUPS_KEPT kept), unless the lock was lost meanwhile.
"""

import asyncio
import inspect
import json
import logging
import uuid
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import cast

import redis

from config.settings import settings
from locking import _redis_now, try_lock
from retention import display, tracking
from retention import purge as purge_module
from retention.index import (
    BACKUP_PREFIX,
    BACKUPS_KEPT,
    INDEX_KEY,
    Buffer,
    CorruptIndex,
    Index,
)
from retention.rebuild import rebuild
from storage import redis_manager, s3_delete_keys, s3_get_bytes, s3_list, s3_put_bytes

logger = logging.getLogger("markgate")

JOB_LOCK = "lock:retention:run"
FLUSH_PREFIX = tracking.PREFIX + "flush:"

# KEYS: the live buffer keys; ARGV[1]: prefix of their flush names. Atomic: no access is lost
# between two renames.
_TAKE_BUFFER_LUA = """
for _, key in ipairs(KEYS) do
  if redis.call('EXISTS', key) == 1 then redis.call('RENAME', key, ARGV[1] .. key) end
end
return 1
"""


class JobBusy(Exception):
    """Another instance (or request) is running the retention job."""


class JobAborted(Exception):
    """The job stopped before writing the index (lock lost)."""


async def _take_buffer(run_id: str) -> None:
    script = redis_manager.client.register_script(_TAKE_BUFFER_LUA)
    await script(keys=list(tracking.BUFFER_KEYS), args=[f"{FLUSH_PREFIX}{run_id}:"])


async def _value[T](result: Awaitable[T] | T) -> T:
    """redis-py types some async commands as `Awaitable[T] | T`."""
    return await result if inspect.isawaitable(result) else result  # type: ignore[return-value]


async def _read_buffers() -> tuple[Buffer, list[str]]:
    """Every flush taken and not yet deleted (this run's, and any left by a run cut short).
    The client decodes responses (decode_responses=True): str, though redis-py types them
    `bytes | str` (cast)."""
    client = redis_manager.client
    keys = [key async for key in client.scan_iter(match=FLUSH_PREFIX + "*", count=1000)]
    buffer = Buffer()
    for key in keys:
        name = key.split(":", 3)[3]  # retention:flush:<run id>:<live key name>
        if name in (tracking.P_ACCESS, tracking.IMG_ACCESS):
            target = buffer.access if name == tracking.P_ACCESS else buffer.img_access
            scores = await client.zrange(key, 0, -1, withscores=True)
            for member, score in cast(list[tuple[str, float]], scores):
                target[member] = max(score, target.get(member, 0.0))
        elif name in (tracking.P_HITS, tracking.P_HIT_MS):
            counter = buffer.hits if name == tracking.P_HITS else buffer.hit_ms
            values = cast(dict[str, str], await _value(client.hgetall(key)))
            for member, value in values.items():
                counter[member] += int(value)
        elif name == tracking.P_INFO:
            buffer.info.update(cast(dict[str, str], await _value(client.hgetall(key))))
        elif name == tracking.EVENTS:
            for raw in cast(list[str], await _value(client.lrange(key, 0, -1))):
                if event := tracking.parse_event(raw):
                    buffer.events.append(event)
    return buffer, keys


async def _load_backup() -> Index | None:
    keys = sorted(
        [obj.key async for obj in s3_list(BACKUP_PREFIX)], reverse=True
    )  # index-YYYY-MM-DD.sqlite: newest first
    for key in keys:
        data = await s3_get_bytes(key)
        if data is None:
            continue
        try:
            index = await asyncio.to_thread(Index.from_bytes, data)
        except CorruptIndex as e:
            logger.error(f"RETENTION | backup {key} unusable: {e}")
            continue
        logger.warning(f"RETENTION | index restored from {key}")
        return index
    return None


async def load_index(now: float, report: dict, force_rebuild: bool = False) -> Index:
    """The index from S3, repaired if needed (see module docstring). `report["index"]` says
    which: loaded | restored | rebuilt."""
    index: Index | None = None
    data = await s3_get_bytes(INDEX_KEY)
    if data is not None:
        try:
            index = await asyncio.to_thread(Index.from_bytes, data)
        except CorruptIndex as e:
            logger.error(f"RETENTION | index unusable, repairing: {e}")
            report["errors"].append(f"index unusable: {e}")
    if index is not None and not force_rebuild:
        report["index"] = "loaded"
        return index

    backup = index or await _load_backup()
    if backup is not None and not force_rebuild:
        backup.start_grace(now)
        report["index"] = "restored"
        if data is not None or await redis_manager.client.exists(tracking.EPOCH):
            logger.error("RETENTION | index lost: restored from backup, purge delayed")
        return backup

    index, report["rebuild"] = await rebuild(
        now, backup, settings.retention_concurrency
    )
    report["index"] = "rebuilt"
    return index


async def _check_epoch(index: Index, now: float, report: dict) -> None:
    """A changed or missing `retention:epoch` means Redis lost its data, hence the accesses
    since the last flush: start a grace period. Then (re)write the epoch."""
    client = redis_manager.client
    epoch = await client.get(tracking.EPOCH)
    known = index.meta("redis_epoch")
    if known is not None and epoch != known:
        logger.error(
            "RETENTION | Redis lost its data (epoch changed): accesses since the last flush "
            "are lost, purge delayed by one retention period"
        )
        index.start_grace(now)
        report["redis_data_lost"] = True
    if epoch is None or epoch != known:
        epoch = uuid.uuid4().hex
        await client.set(tracking.EPOCH, epoch)
        index.set_meta("redis_epoch", epoch)


async def _warn_eviction(report: dict) -> None:
    try:
        policy = (await redis_manager.client.config_get("maxmemory-policy")).get(
            "maxmemory-policy"
        )
    except redis.exceptions.RedisError:  # CONFIG may be disabled (managed Redis)
        return
    if policy and policy != "noeviction":
        message = (
            f"Redis maxmemory-policy is {policy!r}: buffered accesses may be evicted "
            "(use noeviction)"
        )
        logger.warning(f"RETENTION | {message}")
        report["warnings"].append(message)


async def save_index(index: Index, now: float) -> None:
    data = await asyncio.to_thread(index.to_bytes)
    await s3_put_bytes(INDEX_KEY, data, "application/vnd.sqlite3")
    day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
    await s3_put_bytes(
        f"{BACKUP_PREFIX}index-{day}.sqlite", data, "application/vnd.sqlite3"
    )
    backups = sorted([obj.key async for obj in s3_list(BACKUP_PREFIX)], reverse=True)
    if old := backups[BACKUPS_KEPT:]:
        await s3_delete_keys(old)


def new_run_id(now: float) -> str:
    return (
        datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%SZ-")
        + uuid.uuid4().hex[:6]
    )


async def read_index() -> Index | None:
    """The index as last written (read only: no repair, no flush), or None if absent."""
    data = await s3_get_bytes(INDEX_KEY)
    return None if data is None else await asyncio.to_thread(Index.from_bytes, data)


async def get_run(run_id: str) -> dict | None:
    """A finished run's report, from the index."""
    index = await read_index()
    if index is None:
        return None
    try:
        row = index.conn.execute(
            "SELECT report FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
    finally:
        index.close()
    return None if row is None else json.loads(row[0])


async def list_runs(limit: int = 20) -> list[dict] | None:
    """The latest runs, newest first, summed up (id, dates, purge / dry run, how the index was
    loaded, how many errors / warnings), or None if there is no index yet."""
    index = await read_index()
    if index is None:
        return None
    try:
        rows = index.conn.execute(
            "SELECT report FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
    finally:
        index.close()
    return [_run_summary(json.loads(row[0])) for row in rows]


def _run_summary(report: dict) -> dict:
    return {
        "id": report["id"],
        "started_at": report["started_at"],
        "finished_at": report.get("finished_at"),
        "purge": report.get("purge", False),
        "dry_run": report.get("dry_run", False),
        "index": report.get("index"),
        "errors": len(report.get("errors", [])),
        "warnings": len(report.get("warnings", [])),
    }


async def run_job(
    *,
    purge: bool = False,
    dry_run: bool = False,
    rebuild_index: bool = False,
    now: float | None = None,
    force: bool = False,
    periods: purge_module.Periods | None = None,
    run_id: str | None = None,
) -> dict:
    """Run the job now: sync (load, flush), then purge if `purge`. `now` (tests, e2e) shifts
    the purge's notion of the current time only — flush dates and clock checks keep the Redis
    clock. `force` lifts the purge's max-fraction breaker (not the clock checks). Returns the run
    report. Raises JobBusy if a run is in progress."""
    async with try_lock(JOB_LOCK) as lock:
        if lock is None:
            raise JobBusy
        redis_now = await _redis_now()
        run_id = run_id or new_run_id(redis_now)
        report: dict = {
            "id": run_id,
            "started_at": redis_now,
            "purge": purge,
            "dry_run": dry_run,
            "errors": [],
            "warnings": [],
        }
        logger.info(f"RETENTION | run {run_id} | purge={purge} dry_run={dry_run}")
        await _warn_eviction(report)

        index = await load_index(redis_now, report, force_rebuild=rebuild_index)
        try:
            await _check_epoch(index, redis_now, report)
            previous_flush = index.last_flush_at
            await _take_buffer(run_id)
            buffer, flush_keys = await _read_buffers()
            report["flush"] = await asyncio.to_thread(index.merge, buffer, redis_now)

            if purge:
                report["purge_report"] = await purge_module.run(
                    index,
                    now=now or redis_now,
                    real_now=redis_now,
                    dry_run=dry_run,
                    previous_flush=previous_flush,
                    force=force,
                    periods=periods,
                )

            report["finished_at"] = await _redis_now()
            index.record_run(report)
            if not await lock.owned():
                raise JobAborted(
                    "job lock lost: index not written (another run may write it)"
                )
            await save_index(index, redis_now)
            if flush_keys:
                await redis_manager.client.delete(*flush_keys)
        finally:
            index.close()
    logger.info(f"RETENTION | run {run_id} done | {display.readable(report)}")
    return report
