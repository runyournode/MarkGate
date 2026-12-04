"""Daily trigger of the retention job, on every instance: each one checks every
retention_check_interval_s whether today's job (UTC, Redis clock) is due — from
retention_run_hour_utc on — and the first to claim the day with `SET retention:done:<day> NX`
runs it: a sync, then a purge if retention_enabled (a report only if retention_dry_run). A
failed job gives the day back, so another check (any instance) retries it."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from config.settings import settings
from locking import _redis_now
from retention import tracking
from retention.job import JobBusy, run_job
from storage import redis_manager, s3_is_active

logger = logging.getLogger("markgate")

DONE_TTL_S = 2 * 86_400


def done_key(day: str) -> str:
    return f"{tracking.PREFIX}done:{day}"


async def tick() -> bool:
    """Run today's job if due and not claimed yet. Returns True if it ran here."""
    if not s3_is_active():
        return False
    now = datetime.fromtimestamp(await _redis_now(), UTC)
    if now.hour < settings.retention_run_hour_utc:
        return False
    key = done_key(now.strftime("%Y-%m-%d"))
    if not await redis_manager.client.set(key, "1", nx=True, ex=DONE_TTL_S):
        return False
    try:
        await run_job(
            purge=settings.retention_enabled, dry_run=settings.retention_dry_run
        )
    except JobBusy:
        logger.info("RETENTION | daily job skipped: a run is already in progress")
    except Exception:
        await redis_manager.client.delete(key)  # let a later check retry today
        raise
    return True


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception as e:
            logger.error(f"RETENTION | daily job failed: {e!r}", exc_info=True)
        await asyncio.sleep(settings.retention_check_interval_s)


@asynccontextmanager
async def running() -> AsyncIterator[None]:
    """Run the daily trigger for the app's lifetime (only with the S3 cache enabled)."""
    task = asyncio.create_task(_loop()) if settings.s3_cache_enabled else None
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            await asyncio.wait({task})
