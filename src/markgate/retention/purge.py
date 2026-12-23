"""The purge: delete what has not been requested for the configured periods.

Order and guards — an index entry is only a candidate, S3 and Redis are checked before deleting:

0. Safety first, else no purge at all:
   - the Redis clock (all access dates) agrees with the S3 server's within
     retention_max_clock_skew_s, and has not gone back since the previous flush;
   - at most retention_max_purge_fraction of the indexed processings (and of the image folders)
     are candidates — what a clock jump or a wrong setting would look like otherwise (from
     FRACTION_MIN_TOTAL items; lifted by `force`, e.g. after a long idle period, and for a kind
     whose period is 0 days: that asks for all of them).
1. Processings whose `MAX(last_access, grace_from)` is older than retention_doc_days (or a
   manual purge's doc_days; 0: all, but those the checks below keep): under their
   processing lock taken without waiting (busy → skipped), not requested since the flush (live
   Redis access → skipped); content.md deleted first (the hits stop at once), then the other own
   files and its own images; a tombstone is kept to count a later re-processing as a regret.
2. Content-named image folders older than retention_image_days: under the folder's lock, every
   image no _images_names.txt of the file hash still lists is deleted — an image a cached
   processing references is never deleted. A folder emptied gets a tombstone.
3. Source file and _aliases.json of a file hash left with nothing else.
4. failed_requests/ archives older than retention_failed_days, tombstones older than
   retention_tombstone_days.

retention_max_deletions_per_run caps 1 + 2. dry_run reports 1, 2 and 4, deletes nothing (sources,
which depend on what 1 and 2 really delete, are not evaluated). Per item errors are
logged and reported, the run goes on (a run is idempotent: the next one resumes).
"""

import asyncio
import logging
from collections import Counter
from dataclasses import asdict, dataclass

from config.settings import settings
from locking import try_lock
from retention import display, layout, tracking
from retention.index import Index
from services import get_lock_name, images_lock_name, source_lock_name
from storage import (
    _map_bounded,
    redis_manager,
    s3_delete_keys,
    s3_get_content,
    s3_head_size,
    s3_list,
    s3_server_time,
)

logger = logging.getLogger("markgate")

DAY_S = 86_400
MAX_REPORTED_ERRORS = 50
FRACTION_MIN_TOTAL = 10
"""The max-fraction breaker only applies from this many indexed items (a tiny cache may well
expire whole)."""


@dataclass(frozen=True)
class Periods:
    """Retention periods of one purge, in days: the settings, or a manual purge's own."""

    doc_days: int
    image_days: int
    failed_days: int

    @classmethod
    def of(
        cls,
        doc_days: int | None = None,
        image_days: int | None = None,
        failed_days: int | None = None,
    ) -> Periods:
        """The given periods, the settings' for those not given."""
        return cls(
            settings.retention_doc_days if doc_days is None else doc_days,
            settings.retention_image_days if image_days is None else image_days,
            settings.retention_failed_days if failed_days is None else failed_days,
        )


class _Run:
    def __init__(
        self,
        index: Index,
        now: float,
        real_now: float,
        dry_run: bool,
        periods: Periods,
    ):
        self.index, self.now, self.real_now, self.dry_run = (
            index,
            now,
            real_now,
            dry_run,
        )
        self.periods = periods
        self.counts: Counter[str] = Counter()
        self.errors: list[str] = []
        self.budget = settings.retention_max_deletions_per_run
        self.touched_hashes: set[str] = set()

    def error(self, what: str, e: Exception) -> None:
        logger.error(f"RETENTION | purge: {what} | {e!r}")
        self.counts["errors"] += 1
        if len(self.errors) < MAX_REPORTED_ERRORS:
            self.errors.append(f"{what}: {e!r}")

    def take_budget(self) -> bool:
        if self.budget <= 0:
            self.counts["stopped_by_max_deletions"] = 1
            return False
        self.budget -= 1
        return True

    # --- 1. processings ---------------------------------------------------------------------

    async def processing(self, row) -> None:
        file_hash, signature = row["hash"], row["signature"]
        member = tracking.processing_member(file_hash, signature)
        try:
            async with try_lock(get_lock_name(file_hash, signature)) as lock:
                if lock is None:
                    self.counts["processings_skipped_busy"] += 1
                    return
                if (
                    await redis_manager.client.zscore(tracking.P_ACCESS, member)
                    is not None
                ):
                    self.counts["processings_skipped_requested"] += 1
                    return
                if not self.take_budget():
                    return
                own = layout.processing_keys(file_hash, signature)
                sizes = await asyncio.gather(*(s3_head_size(key) for key in own))
                keys = [key for key, size in zip(own, sizes) if size is not None]
                freed = sum(size for size in sizes if size is not None)
                if not row["content_addressed"]:
                    async for obj in s3_list(row["images_root"] + "/"):
                        keys.append(obj.key)
                        freed += obj.size
                self.counts["processings_purged"] += 1
                self.counts["processings_freed_bytes"] += freed
                if self.dry_run:
                    return
                content = layout.processing_keys(file_hash, signature)[0]
                if content in keys:  # first: no hit on a half-deleted processing
                    await s3_delete_keys([content])
                await s3_delete_keys([key for key in keys if key != content])
                with self.index.conn:
                    self.index.conn.execute(
                        "INSERT OR REPLACE INTO tombstones (hash, key, kind, purged_at, "
                        "last_access, upstream_ms, stored_bytes) "
                        "VALUES (?, ?, 'processing', ?, ?, ?, ?)",
                        (
                            file_hash,
                            signature,
                            self.real_now,
                            row["last_access"],
                            row["upstream_ms"],
                            freed,
                        ),
                    )
                    self.index.conn.execute(
                        "DELETE FROM processings WHERE hash = ? AND signature = ?",
                        (file_hash, signature),
                    )
                    self.index.add_daily(
                        self.real_now,
                        purged_processings=1,
                        freed_bytes=freed,
                        freed_processing_bytes=freed,
                    )
                self.touched_hashes.add(file_hash)
        except Exception as e:  # noqa: BLE001  # one item's failure is reported, the purge goes on
            self.error(f"processing {member}", e)

    # --- 2. image folders -------------------------------------------------------------------

    async def image_folder(self, row) -> None:
        file_hash, backend = row["hash"], row["backend"]
        member = tracking.images_member(file_hash, backend)
        folder = layout.images_folder(file_hash, backend)
        try:
            async with try_lock(images_lock_name(folder)) as lock:
                if lock is None:
                    self.counts["image_folders_skipped_busy"] += 1
                    return
                if (
                    await redis_manager.client.zscore(tracking.IMG_ACCESS, member)
                    is not None
                ):
                    self.counts["image_folders_skipped_requested"] += 1
                    return
                objects = [obj async for obj in s3_list(layout.hash_prefix(file_hash))]
                referenced: set[str] = set()
                for obj in objects:
                    if obj.key.endswith("/" + layout.NAMES_FILE):
                        referenced.update(
                            name
                            for name in (await s3_get_content(obj.key)).splitlines()
                            if name
                        )
                prefix = folder + "/"
                images = [
                    obj
                    for obj in objects
                    if obj.key.startswith(prefix)
                    and layout.folder_image_name(backend, obj.key[len(prefix) :])
                ]
                unreferenced = [
                    obj for obj in images if obj.key[len(prefix) :] not in referenced
                ]
                emptied = len(unreferenced) == len(images)
                if not unreferenced and not emptied:
                    self.counts["image_folders_kept_referenced"] += 1
                    return
                if not self.take_budget():
                    return
                freed = sum(obj.size for obj in unreferenced)
                self.counts["images_purged"] += len(unreferenced)
                self.counts["images_freed_bytes"] += freed
                self.counts[
                    "image_folders_purged" if emptied else "image_folders_trimmed"
                ] += 1
                if self.dry_run:
                    return
                await s3_delete_keys(obj.key for obj in unreferenced)
                with self.index.conn:
                    if emptied:
                        self.index.conn.execute(
                            "INSERT OR REPLACE INTO tombstones (hash, key, kind, purged_at, "
                            "last_access, stored_bytes) VALUES (?, ?, 'images', ?, ?, ?)",
                            (
                                file_hash,
                                backend,
                                self.real_now,
                                row["last_access"],
                                freed,
                            ),
                        )
                        self.index.conn.execute(
                            "DELETE FROM image_folders WHERE hash = ? AND backend = ?",
                            (file_hash, backend),
                        )
                    self.index.add_daily(
                        self.real_now,
                        purged_image_folders=int(emptied),
                        freed_bytes=freed,
                        freed_image_bytes=freed,
                    )
                self.touched_hashes.add(file_hash)
        except Exception as e:  # noqa: BLE001  # one item's failure is reported, the purge goes on
            self.error(f"images {member}", e)

    # --- 3. sources -------------------------------------------------------------------------

    async def source(self, file_hash: str) -> None:
        still = self.index.conn.execute(
            "SELECT (SELECT COUNT(*) FROM processings WHERE hash = ?) "
            "+ (SELECT COUNT(*) FROM image_folders WHERE hash = ?)",
            (file_hash, file_hash),
        ).fetchone()[0]
        if still:
            return
        try:
            async with try_lock(source_lock_name(file_hash)) as lock:
                if lock is None:
                    return
                async for _ in redis_manager.client.zscan_iter(
                    tracking.P_ACCESS, match=f"{file_hash}|*"
                ):
                    return  # requested since the flush
                prefix = layout.hash_prefix(file_hash)
                objects = [obj async for obj in s3_list(prefix)]
                if any(
                    not (
                        obj.key[len(prefix) :].startswith("source")
                        or obj.key[len(prefix) :] == "_aliases.json"
                    )
                    or "/" in obj.key[len(prefix) :]
                    for obj in objects
                ):
                    self.counts["sources_kept_other_files"] += 1
                    return
                freed = sum(obj.size for obj in objects)
                self.counts["sources_purged"] += 1
                self.counts["sources_freed_bytes"] += freed
                if not self.dry_run:
                    await s3_delete_keys(obj.key for obj in objects)
                    with self.index.conn:
                        self.index.add_daily(
                            self.real_now,
                            purged_sources=1,
                            freed_bytes=freed,
                            freed_source_bytes=freed,
                        )
        except Exception as e:  # noqa: BLE001  # one item's failure is reported, the purge goes on
            self.error(f"source {file_hash}", e)

    # --- 4. failed requests, tombstones -----------------------------------------------------

    async def failed_requests(self) -> None:
        cutoff = self.now - self.periods.failed_days * DAY_S
        try:
            old = [
                obj
                async for obj in s3_list(settings.failed_requests_s3_prefix + "/")
                if obj.last_modified.timestamp() < cutoff
            ]
            freed = sum(obj.size for obj in old)
            self.counts["failed_requests_purged"] = len(old)
            self.counts["failed_requests_freed_bytes"] = freed
            if old and not self.dry_run:
                await s3_delete_keys(obj.key for obj in old)
                with self.index.conn:
                    self.index.add_daily(
                        self.real_now,
                        purged_failed_requests=len(old),
                        freed_bytes=freed,
                        freed_failed_request_bytes=freed,
                    )
        except Exception as e:  # noqa: BLE001  # one item's failure is reported, the purge goes on
            self.error("failed_requests", e)

    def tombstones(self) -> None:
        cutoff = self.now - settings.retention_tombstone_days * DAY_S
        if self.dry_run:
            return
        with self.index.conn:
            deleted = self.index.conn.execute(
                "DELETE FROM tombstones WHERE purged_at < ?", (cutoff,)
            ).rowcount
        self.counts["tombstones_forgotten"] = deleted


async def _clock_guard(
    index: Index, real_now: float, previous_flush: float | None
) -> str | None:
    """Why the purge must not run, or None."""
    s3_now = (await s3_server_time()).timestamp()
    if abs(real_now - s3_now) > settings.retention_max_clock_skew_s:
        return (
            f"clocks disagree: Redis {display.date(real_now)} vs S3 {display.date(s3_now)} "
            f"(> {settings.retention_max_clock_skew_s}s)"
        )
    if previous_flush is not None and real_now < previous_flush:
        return (
            f"clock went back: now {display.date(real_now)} < previous sync "
            f"{display.date(previous_flush)}"
        )
    return None


def _candidates(index: Index, table: str, cutoff: float) -> tuple[list, int]:
    rows = index.conn.execute(
        f"SELECT * FROM {table} WHERE MAX(last_access, ?) < ? ORDER BY last_access",
        (index.grace_from, cutoff),
    ).fetchall()
    (total,) = index.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return rows, total


async def run(
    index: Index,
    *,
    now: float,
    real_now: float,
    dry_run: bool,
    previous_flush: float | None,
    force: bool = False,
    periods: Periods | None = None,
) -> dict:
    """Purge per `periods` (default: the settings'). The tombstones keep the settings' period. `now` sets the cutoffs (= `real_now`, the Redis clock, except in
    tests / e2e); `real_now` dates the tombstones and is the one checked against S3. `force` lifts
    the max-fraction breaker, e.g. after a long idle period (the clock checks still apply)."""
    periods = periods or Periods.of()
    report: dict = {"dry_run": dry_run, "now": now, "periods": asdict(periods)}
    if reason := await _clock_guard(index, real_now, previous_flush):
        logger.error(f"RETENTION | purge refused: {reason}")
        return report | {"refused": reason}

    processings, total_p = _candidates(
        index, "processings", now - periods.doc_days * DAY_S
    )
    folders, total_f = _candidates(
        index, "image_folders", now - periods.image_days * DAY_S
    )
    fraction = settings.retention_max_purge_fraction
    for name, rows, total, days in (
        ("processings", processings, total_p, periods.doc_days),
        ("image folders", folders, total_f, periods.image_days),
    ):
        # a 0-day period asks for all of them: nothing suspect in purging most of the cache
        if (
            days
            and not force
            and total >= FRACTION_MIN_TOTAL
            and len(rows) / total > fraction
        ):
            reason = (
                f"{len(rows)} of {total} {name} would be purged "
                f"(> {fraction:.0%}): clock or settings suspect"
            )
            logger.error(f"RETENTION | purge refused: {reason}")
            return report | {"refused": reason}

    purge = _Run(index, now, real_now, dry_run, periods)
    purge.counts["processing_candidates"] = len(processings)
    purge.counts["image_folder_candidates"] = len(folders)
    concurrency = settings.retention_concurrency
    await _map_bounded(purge.processing, processings, concurrency)
    # image folders after processings: those just purged no longer protect their images
    await _map_bounded(purge.image_folder, folders, concurrency)
    await _map_bounded(purge.source, sorted(purge.touched_hashes), concurrency)
    await purge.failed_requests()
    purge.tombstones()

    report |= dict(purge.counts)
    report["errors"] = purge.errors
    logger.info(f"RETENTION | purge {'(dry run) ' if dry_run else ''}| {report}")
    return report
