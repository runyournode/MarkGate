"""Admin routes (Bearer CLIENT_API_KEY_ADMIN, always rejected when unset): run the retention job
now, rebuild its index, follow a run, read the statistics. A run started here is the same job
as the daily one (retention/job.py), under the same lock: one at a time, on any instance."""

import logging
from datetime import UTC, datetime
from typing import Annotated, Any

import redis
from fastapi import APIRouter, Depends, HTTPException, Query

from locking import _redis_now
from retention import job, stats
from security import verify_api_key_admin
from services import _spawn
from storage import redis_manager, s3_is_active

logger = logging.getLogger("markgate")

router = APIRouter(
    prefix="/admin/retention",
    tags=["Admin"],
    dependencies=[Depends(verify_api_key_admin)],
)


async def _logged(run_id: str, **kwargs: Any) -> None:
    try:
        await job.run_job(run_id=run_id, **kwargs)
    except job.JobBusy:
        logger.warning(
            f"RETENTION | run {run_id} not started: another run is in progress"
        )
    except Exception as e:
        logger.error(f"RETENTION | run {run_id} failed: {e!r}", exc_info=True)


async def _start(**kwargs: Any) -> dict:
    if not s3_is_active():
        raise HTTPException(status_code=503, detail="S3 cache not available.")
    try:
        if await redis_manager.client.exists(job.JOB_LOCK):
            raise HTTPException(
                status_code=409, detail="A retention run is in progress."
            )
        run_id = job.new_run_id(await _redis_now())
    except redis.exceptions.RedisError as e:
        raise HTTPException(status_code=503, detail=f"Redis unavailable: {e}")
    _spawn(_logged(run_id, **kwargs))
    return {"run_id": run_id, "status": "started"}


@router.post("/run", status_code=202)
async def run(
    dry_run: Annotated[
        bool | None, Query(description="Default: RETENTION_DRY_RUN")
    ] = None,
    purge: Annotated[
        bool | None, Query(description="Default: RETENTION_ENABLED")
    ] = None,
    force: Annotated[
        bool,
        Query(description="Lift the max-purge-fraction breaker (not the clock checks)"),
    ] = False,
) -> dict:
    """Run the retention job now (flush, then purge per `purge`). Follow it with GET runs/{id}."""
    return await _start(purge=purge, dry_run=dry_run, force=force)


@router.post("/rebuild", status_code=202)
async def rebuild() -> dict:
    """Rebuild the index from a full listing of the cache (history kept), then flush. Nothing is
    purged, and the next purges count everything as requested now (grace period)."""
    return await _start(purge=False, rebuild_index=True)


@router.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict:
    """A run's report once finished; {"status": "running"} while a run is in progress."""
    if report := await job.get_run(run_id):
        return report
    if await redis_manager.client.exists(job.JOB_LOCK):
        return {"id": run_id, "status": "running"}
    raise HTTPException(
        status_code=404, detail=f"No run {run_id!r} (it may have failed: see logs)."
    )


@router.get("/stats")
async def get_stats(
    since: Annotated[
        datetime | None, Query(description="ISO date, UTC if no offset")
    ] = None,
) -> dict:
    """Cache gain, purge cost and gain, as of the last daily flush (see retention/stats.py)."""
    index = await job.read_index()
    if index is None:
        raise HTTPException(status_code=404, detail="No retention index yet.")
    try:
        if since is not None and since.tzinfo is None:
            since = since.replace(
                tzinfo=UTC
            )  # UTC everywhere, never the server's local time
        return stats.compute(index, since.timestamp() if since else None)
    finally:
        index.close()
