"""Admin routes (Bearer CLIENT_API_KEY_ADMIN, always rejected when unset): sync the Redis access
buffer into the retention index, purge, rebuild the index, list and follow runs, read the
statistics. Sync, purge and rebuild are runs of the same job as the daily one (retention/job.py),
under the same lock: one at a time, on any instance; each answers 202 with a run id at once.
Served only when admin_routes_enabled (build_router()); the CLI (python -m retention) does the
same from the container."""

import logging
from datetime import UTC, datetime
from typing import Annotated, Any

import redis
from fastapi import APIRouter, Depends, HTTPException, Query

from config.settings import settings
from locking import _redis_now
from retention import display, job, stats
from retention.purge import Periods
from security import verify_api_key_admin
from services import _spawn
from storage import redis_manager, s3_is_active

logger = logging.getLogger("markgate")


def _require_s3() -> None:
    """Every admin route works on the retention index, which lives on S3."""
    if not s3_is_active():
        raise HTTPException(status_code=503, detail="S3 cache not available.")


router = APIRouter(
    prefix="/admin/retention",
    tags=["Admin"],
    # in this order: an unauthenticated caller gets a 403, never news of the S3 state
    dependencies=[Depends(verify_api_key_admin), Depends(_require_s3)],
)


async def _logged(run_id: str, **kwargs: Any) -> None:
    try:
        await job.run_job(run_id=run_id, **kwargs)
    except job.JobBusy:
        logger.warning(
            f"RETENTION | run {run_id} not started: another run is in progress"
        )
    except Exception:
        logger.exception(f"RETENTION | run {run_id} failed")


async def _start(**kwargs: Any) -> dict:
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


@router.post("/sync", status_code=202)
async def sync() -> dict:
    """Merge the access buffer (Redis) into the index (S3): the statistics are then up to date.
    Deletes nothing. Follow it with GET runs/{run_id}."""
    return await _start(purge=False)


@router.post("/purge", status_code=202)
async def purge(
    dry_run: Annotated[
        bool,
        Query(
            description="Report what would be deleted, delete nothing: same report, its "
            "*_purged / *_freed_mb counting what a real purge would delete."
        ),
    ] = False,
    force: Annotated[
        bool,
        Query(
            description="Purge even when more than retention_max_purge_fraction (50 % by "
            "default) of the cache is expired. That safety stop is there for a clock gone "
            "wrong; force it when most of the cache really expired (e.g. after weeks "
            "without traffic)."
        ),
    ] = False,
    doc_days: Annotated[
        int | None,
        Query(
            ge=0,
            description="Purge processings not requested for this many days (0: all those requested before "
            "the purge, without the 50 % safety stop). Empty: the "
            f"setting retention_doc_days (here {settings.retention_doc_days}).",
        ),
    ] = None,
    image_days: Annotated[
        int | None,
        Query(
            ge=0,
            description="Purge shared image folders not requested for this many days (0: all; images "
            "a cached Markdown still references are kept). Empty: the setting "
            f"retention_image_days (here {settings.retention_image_days}).",
        ),
    ] = None,
    failed_days: Annotated[
        int | None,
        Query(
            ge=0,
            description="Purge failed_requests/ archives older than this many days (0: all). Empty: "
            f"the setting retention_failed_days (here {settings.retention_failed_days}).",
        ),
    ] = None,
) -> dict:
    """Sync first, then delete what hasn't been requested for the retention periods: the
    settings', or those given here (try them with dry_run first). Runs whatever
    retention_enabled / retention_dry_run say (they drive the daily job only). The grace period
    and the clock checks apply as always; the 50 % breaker too, unless force. Follow it with
    GET runs/{run_id}: the report gives the periods used and what was (or would be) deleted."""
    periods = Periods.of(doc_days, image_days, failed_days)
    return await _start(purge=True, dry_run=dry_run, force=force, periods=periods)


@router.post("/rebuild", status_code=202)
async def rebuild() -> dict:
    """Rebuild the index from a full listing of the cache (history kept), then sync. Deletes
    nothing; the next purges count everything as requested now (grace period). Only needed if
    the index is wrong: a lost or corrupt index is repaired by itself."""
    return await _start(purge=False, rebuild_index=True)


@router.get("/runs")
async def list_runs(
    limit: Annotated[int, Query(ge=1, le=1000, description="How many runs.")] = 20,
) -> list[dict]:
    """The latest runs, newest first (daily, admin or CLI): id, dates, purge / dry run, how the
    index was loaded, how many errors / warnings. A run's report: GET runs/{run_id}."""
    runs = await job.list_runs(limit)
    if runs is None:
        raise HTTPException(status_code=404, detail="No retention index yet.")
    return display.readable(runs)


@router.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict:
    """A run's report once finished ({"status": "running"} while a run is in progress):
    durations in seconds, sizes in MB (10^6 bytes), dates in UTC."""
    if report := await job.get_run(run_id):
        return display.readable(report)
    if await redis_manager.client.exists(job.JOB_LOCK):
        return {"id": run_id, "status": "running"}
    raise HTTPException(
        status_code=404, detail=f"No run {run_id!r} (it may have failed: see logs)."
    )


@router.get("/stats")
async def get_stats(
    since: Annotated[
        datetime | None,
        Query(
            description="Count from this UTC day on, e.g. 2026-12-01 (a full ISO date-time "
            "such as 2026-12-01T08:00:00+01:00 is accepted too; without an offset it is UTC). "
            "Empty: everything since the index exists.",
            examples=["2026-12-01"],
        ),
    ] = None,
) -> dict:
    """Cache gain, purge cost and gain, as of the last sync (daily, or POST sync): see
    retention/stats.py. Durations in seconds, sizes in MB (10^6 bytes), dates in UTC."""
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


def build_router() -> APIRouter | None:
    """The /admin/retention/* routes, or None when admin_routes_enabled is false (the routes then
    don't exist). Warns when they are served without CLIENT_API_KEY_ADMIN: they would refuse
    everything."""
    if not settings.admin_routes_enabled:
        logger.info("ADMIN | /admin/* disabled (admin_routes_enabled = false)")
        return None
    if not settings.client_api_key_admin:
        logger.warning(
            "ADMIN | /admin/* served but CLIENT_API_KEY_ADMIN is empty: every call is refused (403)"
        )
    return router
