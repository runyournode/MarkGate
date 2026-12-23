"""Retention: daily flush into the index, purge, repair — against a real Redis (database 9 of
MARKGATE_TEST_REDIS_URL) and the in-memory S3. Time passes by giving the job a later `now`
(only the purge cutoffs move; dates and clock checks keep the Redis clock)."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis

from locking import _redis_now
from retention import display, job, purge, scheduler, tracking
from retention.index import _DDL, BACKUP_PREFIX, INDEX_KEY, SCHEMA_VERSION, Index
from retention_redis import needs_redis, run

pytestmark = needs_redis

DAY = 86_400
H1, H2 = "1" * 64, "2" * 64
IMG = [
    "imgs/aaaaaaaaaaaaaaaa.jpg",
    "imgs/bbbbbbbbbbbbbbbb.jpg",
    "imgs/cccccccccccccccc.jpg",
]


async def cache(s3, file_hash: str, signature: str, images: list[str], backend="foil"):
    """Store a processing as services.update_s3_processed would, and report it as processed."""
    content_addressed = backend == "foil"
    root = f"documents/{file_hash}/{signature}"
    images_root = (
        f"documents/{file_hash}/{backend}" if content_addressed else f"{root}/images"
    )
    for name in images:
        s3.objects[f"{images_root}/{name}"] = b"jpeg-bytes"
    s3.objects[f"{root}/_images_names.txt"] = "\n".join(images).encode()
    s3.objects[f"{root}/metadata.json"] = (
        f'{{"extraction_engine":"{backend}"}}'.encode()
    )
    s3.objects[f"{root}/content.md"] = b"# markdown"
    s3.objects[f"documents/{file_hash}/source.pdf"] = b"%PDF"
    s3.objects[f"documents/{file_hash}/_aliases.json"] = b"{}"
    info = tracking.ProcessingInfo(
        backend, images_root, content_addressed, backend, "f.pdf"
    )
    await tracking.processed(
        file_hash,
        signature,
        info,
        upstream_ms=1000,
        wall_ms=1200,
        stored_bytes=100,
        forced=False,
    )
    return info


def index_of(s3) -> Index:
    return Index.from_bytes(s3.objects[INDEX_KEY])


def edit_index(s3, change: Callable[[Index], None]) -> None:
    index = index_of(s3)
    change(index)
    s3.objects[INDEX_KEY] = index.to_bytes()


def rows(index: Index, table: str) -> list[dict]:
    return [dict(row) for row in index.conn.execute(f"SELECT * FROM {table}")]


def no_grace(index: Index) -> None:
    index.set_meta("grace_from", 0)


def aged(days: float) -> Callable[[Index], None]:
    """No grace, and every entry last requested `days` earlier than recorded."""

    def change(index: Index) -> None:
        no_grace(index)
        for table in ("processings", "image_folders"):
            index.conn.execute(
                f"UPDATE {table} SET last_access = last_access - ?", (days * DAY,)
            )

    return change


async def later(days: float) -> float:
    return await _redis_now() + days * DAY


def test_flush_builds_the_index_and_empties_the_buffer(s3):
    async def test(client: Redis):
        info = await cache(s3, H1, "foil", IMG[:2])
        await tracking.hit(H1, "foil", info, 5)
        await tracking.hit(H1, "foil", info, 7)
        report = await job.run_job(purge=False)
        assert report["index"] == "rebuilt"  # first run: nothing indexed yet
        (row,) = rows(index_of(s3), "processings")
        assert row["hit_count"] == 2 and row["upstream_ms"] == 1000
        assert row["images_root"] == f"documents/{H1}/foil" and row["content_addressed"]
        (daily,) = rows(index_of(s3), "daily")
        assert (daily["hits"], daily["hit_ms"], daily["saved_upstream_ms"]) == (
            2,
            12,
            2000,
        )
        assert (daily["misses"], daily["miss_upstream_ms"]) == (1, 1000)
        assert [r["backend"] for r in rows(index_of(s3), "image_folders")] == ["foil"]
        assert sorted(await client.keys("retention:*")) == [tracking.EPOCH]
        assert any(key.startswith(BACKUP_PREFIX) for key in s3.objects)

        await tracking.hit(H1, "foil", info, 3)
        assert (await job.run_job(purge=False))["index"] == "loaded"
        (row,) = rows(index_of(s3), "processings")
        assert row["hit_count"] == 3

    run(test)


def test_documents_after_30_days_images_after_60_unless_referenced(s3):
    """Scenario: "foil" and "foil/k=v" of one file share images; k=v is in use (lock held) when
    the purges run. "foil" goes at 30 days without touching k=v's files; at 60 days only the
    image k=v doesn't reference goes."""

    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:2])  # a, b
        await cache(s3, H1, "foil/k=v", IMG[1:])  # b, c
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        busy = client.lock(f"lock:processing:{H1}:foil/k=v", timeout=60)
        assert await busy.acquire(blocking=False)

        report = (await job.run_job(purge=True, now=await later(31)))["purge_report"]
        assert report["processings_purged"] == 1
        assert report["processings_skipped_busy"] == 1
        assert f"documents/{H1}/foil/content.md" not in s3.objects
        assert f"documents/{H1}/foil/k=v/content.md" in s3.objects
        assert all(f"documents/{H1}/foil/{name}" in s3.objects for name in IMG)
        (tomb,) = rows(index_of(s3), "tombstones")
        assert (tomb["key"], tomb["kind"]) == ("foil", "processing")

        report = (await job.run_job(purge=True, now=await later(61)))["purge_report"]
        assert report["images_purged"] == 1 and report["image_folders_trimmed"] == 1
        assert f"documents/{H1}/foil/{IMG[0]}" not in s3.objects
        assert all(f"documents/{H1}/foil/{name}" in s3.objects for name in IMG[1:])
        assert f"documents/{H1}/source.pdf" in s3.objects  # k=v still there
        await busy.release()

    run(test)


def test_a_manual_purge_with_its_own_periods(s3):
    """A purge given doc_days=7 / image_days=14 purges at 10 / 20 days what the settings
    (30 / 60) keep; the report says which periods applied."""

    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:1])
        await job.run_job(purge=False)
        edit_index(s3, aged(10))
        report = (await job.run_job(purge=True, dry_run=True))["purge_report"]
        assert report["periods"] == {
            "doc_days": 30,
            "image_days": 60,
            "failed_days": 30,
        }
        assert report["processing_candidates"] == 0

        short = purge.Periods.of(doc_days=7, image_days=14)
        report = (await job.run_job(purge=True, periods=short))["purge_report"]
        assert report["periods"] == {"doc_days": 7, "image_days": 14, "failed_days": 30}
        assert (
            report["processings_purged"] == 1 and report["image_folder_candidates"] == 0
        )
        assert f"documents/{H1}/foil/content.md" not in s3.objects

        edit_index(s3, aged(10))  # the images folder: 20 days
        report = (await job.run_job(purge=True, periods=short))["purge_report"]
        assert report["image_folders_purged"] == 1
        assert f"documents/{H1}/foil/{IMG[0]}" not in s3.objects

    run(test)


def test_a_file_purged_whole_loses_its_source_too(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:1])
        await cache(s3, H2, "xberg", ["page1.png"], backend="xberg")
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        report = (await job.run_job(purge=True, now=await later(61)))["purge_report"]
        assert report["processings_purged"] == 2
        assert report["image_folders_purged"] == 1
        assert report["sources_purged"] == 2
        assert not [k for k in s3.objects if k.startswith("documents/")]
        assert {(r["key"], r["kind"]) for r in rows(index_of(s3), "tombstones")} == {
            ("foil", "processing"),
            ("xberg", "processing"),
            ("foil", "images"),
        }

    run(test)


def test_a_manual_purge_of_0_days_purges_everything(s3):
    """0 days: every processing, image folder and source requested before the purge started, at
    once (no waiting a day). A request arriving during the purge itself is kept, as always (see
    test_requested_since_the_flush_is_kept)."""

    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:1])
        await cache(s3, H2, "xberg", ["page1.png"], backend="xberg")
        await job.run_job(purge=False)
        await tracking.touch(
            H2, "xberg"
        )  # requested again just before: flushed by the purge
        report = (
            await job.run_job(purge=True, periods=job.purge_module.Periods(0, 0, 0))
        )["purge_report"]  # no force: 0 days asks for all of them
        assert report["periods"] == {"doc_days": 0, "image_days": 0, "failed_days": 0}
        assert (report["processings_purged"], report["image_folders_purged"]) == (2, 1)
        assert report["sources_purged"] == 2
        assert not [k for k in s3.objects if k.startswith("documents/")]

    run(test)


def test_the_daily_purge_with_0_day_settings_empties_the_cache(s3, monkeypatch):
    """retention_*_days = 0: the daily purge empties the cache, the 50 % breaker aside (it is
    about clocks and wrong settings, and 0 asks for all) — even with more than 10 items."""

    async def test(client: Redis):
        hashes = [f"{n:064x}" for n in range(12)]
        for file_hash in hashes:
            await cache(s3, file_hash, "foil", [])
        await job.run_job(purge=False)
        for setting in (
            "retention_doc_days",
            "retention_image_days",
            "retention_failed_days",
        ):
            monkeypatch.setattr(job.purge_module.settings, setting, 0)
        report = (await job.run_job(purge=True))[
            "purge_report"
        ]  # as the daily job runs it
        assert "refused" not in report
        assert report["processings_purged"] == len(hashes)
        assert not [k for k in s3.objects if k.startswith("documents/")]

    run(test)


def test_retention_periods_are_0_days_or_more():
    from config.settings import Settings

    assert (
        Settings(retention_doc_days=0, retention_image_days=0).retention_doc_days == 0
    )
    for setting in (
        "retention_doc_days",
        "retention_image_days",
        "retention_failed_days",
    ):
        with pytest.raises(ValueError):
            Settings(**{setting: -1})


def test_requested_since_the_flush_is_kept(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", [])
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        await tracking.touch(H1, "foil")  # after the flush, before the purge's check
        script = client.register_script(
            "redis.call('RENAME', KEYS[1], KEYS[2]) return 1"
        )  # the job's own flush would merge it: keep it live, as if it came meanwhile

        original_take = job._take_buffer

        async def take_but_keep_access(run_id: str) -> None:
            await script(keys=[tracking.P_ACCESS, "kept"])
            await original_take(run_id)
            await script(keys=["kept", tracking.P_ACCESS])

        job._take_buffer = take_but_keep_access
        try:
            report = (await job.run_job(purge=True, now=await later(31)))[
                "purge_report"
            ]
        finally:
            job._take_buffer = original_take
        assert report["processings_skipped_requested"] == 1
        assert f"documents/{H1}/foil/content.md" in s3.objects

    run(test)


def test_dry_run_deletes_nothing(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:1])
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        before = dict(s3.objects)
        report = (await job.run_job(purge=True, dry_run=True, now=await later(61)))[
            "purge_report"
        ]
        assert (
            report["processings_purged"] == 1
        )  # sources are not evaluated in a dry run
        assert {k: v for k, v in s3.objects.items() if k.startswith("documents/")} == {
            k: v for k, v in before.items() if k.startswith("documents/")
        }
        assert len(rows(index_of(s3), "processings")) == 1
        assert not rows(index_of(s3), "tombstones")

    run(test)


def test_max_deletions_per_run(s3, monkeypatch):
    async def test(client: Redis):
        for i in range(3):
            await cache(s3, H1, f"foil/n={i}", [])
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        monkeypatch.setattr(
            job.purge_module.settings, "retention_max_deletions_per_run", 1
        )
        report = (await job.run_job(purge=True, now=await later(31)))["purge_report"]
        assert report["processings_purged"] == 1
        assert report["stopped_by_max_deletions"] == 1

    run(test)


def test_breakers_refuse_a_suspect_purge(s3):
    async def test(client: Redis):
        for i in range(12):
            await cache(s3, H1, f"foil/n={i}", [])
        await job.run_job(purge=False)

        def old(index: Index) -> None:
            no_grace(index)
            index.conn.execute(  # 7 of 12 not requested for 40 days
                "UPDATE processings SET last_access = last_access - ? "
                "WHERE signature IN (SELECT signature FROM processings LIMIT 7)",
                (40 * DAY,),
            )

        edit_index(s3, old)
        report = (await job.run_job(purge=True))["purge_report"]
        assert "refused" in report and "7 of 12 processings" in report["refused"]
        report = (await job.run_job(purge=True, force=True))["purge_report"]
        assert report["processings_purged"] == 7

        s3.clock_offset_s = 3600
        report = (await job.run_job(purge=True))["purge_report"]
        assert "clocks disagree" in report["refused"]
        s3.clock_offset_s = 0

        edit_index(s3, lambda index: index.set_meta("last_flush_at", 4e9))
        report = (await job.run_job(purge=True))["purge_report"]
        assert "clock went back" in report["refused"]

    run(test)


def test_regrets_accumulate_over_purge_and_reprocess_cycles(s3):
    async def test(client: Redis):
        for cycle in range(3):
            await cache(s3, H1, "foil", [])
            await job.run_job(purge=False)
            edit_index(s3, no_grace)
            report = (await job.run_job(purge=True, now=await later(31)))[
                "purge_report"
            ]
            assert report["processings_purged"] == 1
        await cache(s3, H1, "foil", [])  # asked again after the third purge
        await job.run_job(purge=False)
        index = index_of(s3)
        regrets = rows(index, "regrets")
        assert len(regrets) == 3
        assert all(r["upstream_ms"] == 1000 and r["wall_ms"] == 1200 for r in regrets)
        (daily,) = rows(index, "daily")
        assert (daily["regrets"], daily["regret_upstream_ms"]) == (3, 3000)
        assert daily["purged_processings"] == 3
        assert not rows(index, "tombstones")  # back in the cache

    run(test)


def test_forced_reprocessing_is_no_regret(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", [])
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        await job.run_job(purge=True, now=await later(31))
        info = tracking.ProcessingInfo(
            "foil", f"documents/{H1}/foil", True, "foil", "f"
        )
        await tracking.processed(
            H1, "foil", info, upstream_ms=5, wall_ms=5, stored_bytes=1, forced=True
        )
        await job.run_job(purge=False)
        assert not rows(index_of(s3), "regrets")

    run(test)


def test_redis_data_lost_delays_the_purge(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", [])
        await job.run_job(purge=False)
        edit_index(s3, aged(40))
        await client.flushdb()  # Redis restarted without its data
        report = await job.run_job(purge=True)
        assert report["redis_data_lost"]
        assert report["purge_report"]["processing_candidates"] == 0
        assert f"documents/{H1}/foil/content.md" in s3.objects

    run(test)


def test_corrupt_index_restored_from_backup_then_rebuilt(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:1])
        await job.run_job(purge=False)
        edit_index(s3, aged(40))
        await job.run_job(purge=False)  # the aged index is now today's backup too
        s3.objects[INDEX_KEY] = b"not a database"
        report = await job.run_job(purge=True)
        assert report["index"] == "restored" and report["errors"]
        assert report["purge_report"]["processing_candidates"] == 0  # grace
        assert len(rows(index_of(s3), "processings")) == 1

        for key in [k for k in s3.objects if k.startswith("_retention/")]:
            del s3.objects[key]
        report = await job.run_job(purge=True)
        assert report["index"] == "rebuilt"
        assert report["rebuild"] == {
            "processings": 1,
            "image_folders": 1,
            "unknown_backend": 0,
        }
        assert report["purge_report"]["processing_candidates"] == 0  # grace

    run(test)


def test_rebuild_reads_backends_and_image_places(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:1])
        await cache(s3, H1, "foil/k=v", IMG[1:2])
        await cache(s3, H2, "xberg", ["p.png"], backend="xberg")
        await job.run_job(purge=False)
        report = await job.run_job(purge=False, rebuild_index=True)
        assert report["rebuild"]["processings"] == 3
        by_sig = {r["signature"]: r for r in rows(index_of(s3), "processings")}
        assert by_sig["foil/k=v"]["images_root"] == f"documents/{H1}/foil"
        assert by_sig["xberg"]["images_root"] == f"documents/{H2}/xberg/images"
        assert not by_sig["xberg"]["content_addressed"]
        assert by_sig["xberg"]["stored_bytes"] == sum(
            len(v)
            for k, v in s3.objects.items()
            if k.startswith(f"documents/{H2}/xberg/")
        )
        assert [
            (r["hash"], r["backend"]) for r in rows(index_of(s3), "image_folders")
        ] == [(H1, "foil")]

    run(test)


def test_a_flush_cut_short_is_merged_next_time(s3):
    async def test(client: Redis):
        await cache(s3, H1, "foil", [])
        await job._take_buffer("crashed")  # taken, never written
        await cache(s3, H2, "foil", [])
        await job.run_job(purge=False)
        assert {r["hash"] for r in rows(index_of(s3), "processings")} == {H1, H2}
        assert sorted(await client.keys("retention:*")) == [tracking.EPOCH]

    run(test)


def test_failed_requests_and_old_tombstones(s3):
    async def test(client: Redis):
        s3.objects["failed_requests/20200101_x/error.json"] = b"{}"
        s3.mtimes["failed_requests/20200101_x/error.json"] = datetime.now(
            UTC
        ) - timedelta(days=40)
        s3.objects["failed_requests/new/error.json"] = b"{}"
        await job.run_job(purge=False)
        edit_index(
            s3,
            lambda index: index.conn.execute(
                "INSERT INTO tombstones (hash, key, kind, purged_at) "
                "VALUES ('x', 'foil', 'processing', 0)"
            ),
        )
        report = (await job.run_job(purge=True))["purge_report"]
        assert report["failed_requests_purged"] == 1
        assert [k for k in s3.objects if k.startswith("failed_requests/")] == [
            "failed_requests/new/error.json"
        ]
        assert report["tombstones_forgotten"] == 1

    run(test)


def test_one_run_at_a_time(s3):
    async def test(client: Redis):
        async with job.try_lock(job.JOB_LOCK):
            with pytest.raises(job.JobBusy):
                await job.run_job(purge=False)

    run(test)


def test_daily_trigger_runs_once_per_utc_day(s3, monkeypatch):
    async def test(client: Redis):
        monkeypatch.setattr(scheduler.settings, "retention_run_hour_utc", 0)
        assert await scheduler.tick()
        assert not await scheduler.tick()
        today = datetime.fromtimestamp(await _redis_now(), UTC).strftime("%Y-%m-%d")
        assert await client.exists(scheduler.done_key(today))

    run(test)


def test_the_settings_drive_the_daily_job_only(s3, monkeypatch):
    async def test(client: Redis):
        monkeypatch.setattr(scheduler.settings, "retention_run_hour_utc", 0)
        monkeypatch.setattr(scheduler.settings, "retention_enabled", True)
        monkeypatch.setattr(scheduler.settings, "retention_dry_run", True)
        calls = []

        async def run_job(**kwargs):
            calls.append(kwargs)
            return {}

        monkeypatch.setattr(scheduler, "run_job", run_job)
        assert await scheduler.tick()
        assert calls == [{"purge": True, "dry_run": True}]

    run(test)


def test_a_failed_daily_job_gives_the_day_back(s3, monkeypatch):
    async def test(client: Redis):
        monkeypatch.setattr(scheduler.settings, "retention_run_hour_utc", 0)

        async def boom(**kwargs):
            raise RuntimeError("S3 down")

        monkeypatch.setattr(scheduler, "run_job", boom)
        with pytest.raises(RuntimeError):
            await scheduler.tick()
        assert not await client.keys(scheduler.done_key("*"))

    run(test)


def test_the_index_survives_its_round_trip():
    index = Index.new()
    index.set_meta("grace_from", 12)
    again = Index.from_bytes(index.to_bytes())
    assert again.grace_from == 12.0
    asyncio.run(asyncio.sleep(0))


def test_stats_weigh_the_cache_gain_against_the_purge_cost(s3):
    async def test(client: Redis):
        from retention import stats

        info = await cache(s3, H1, "foil", [])
        for duration in (10, 20, 30):
            await tracking.hit(H1, "foil", info, duration)
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        await job.run_job(purge=True, now=await later(31))
        await cache(s3, H1, "foil", [])  # asked again: a regret
        await job.run_job(purge=False)

        result = stats.compute(index_of(s3))
        assert result["cache"]["hits"] == 3
        assert result["cache"]["saved_upstream_s"] == 3.0
        assert result["cache"]["saved_latency_s"] == 2.9
        assert result["cache"]["misses"] == 2
        assert result["purge_cost"]["regrets"] == 1
        assert result["purge_cost"]["upstream_s"] == 1.0
        assert result["purge_cost"]["most_reprocessed"] == [
            {"hash": H1, "key": "foil", "kind": "processing", "regrets": 1}
        ]
        assert result["purge_cost"]["idle_days_percentiles"]["p50"] is not None
        assert result["purge_gain"]["processings"] == 1
        freed = (
            index_of(s3).conn.execute("SELECT SUM(freed_bytes) FROM daily").fetchone()
        )
        assert freed[0] > 0  # bytes in the index; MB rounded for people
        assert result["purge_gain"]["freed_mb"] == round(freed[0] / 1_000_000, 2)
        assert result["net_upstream_s"] == 2.0
        assert result["now_cached"]["processings"] == 1
        assert len(result["recent_runs"]) == 3
        assert result["last_sync_at"].endswith("Z")  # ISO 8601 UTC

        tomorrow = await later(1)
        assert stats.compute(index_of(s3), since=tomorrow)["cache"]["hits"] == 0

    run(test)


def test_the_purge_gain_matches_the_purge_reports(s3):
    """Every kind the purge deletes counts in the stats, as in its report: processings, images,
    and the sources and failed-request archives too."""

    async def test(client: Redis):
        await cache(s3, H1, "foil", IMG[:1])
        await cache(s3, H2, "xberg", ["page1.png"], backend="xberg")
        old = "failed_requests/20200101_x/error.json"
        s3.objects[old] = b"x" * 1000
        s3.mtimes[old] = datetime.now(UTC) - timedelta(days=40)
        await job.run_job(purge=False)
        edit_index(s3, no_grace)
        report = (await job.run_job(purge=True, now=await later(61)))["purge_report"]
        assert report["sources_purged"] == 2 and report["failed_requests_purged"] == 1

        gain = stats.compute(index_of(s3))["purge_gain"]
        assert (gain["processings"], gain["image_folders"]) == (2, 1)
        assert (gain["sources"], gain["failed_requests"]) == (2, 1)
        daily = (
            index_of(s3)
            .conn.execute(
                "SELECT SUM(freed_bytes), SUM(freed_processing_bytes), SUM(freed_image_bytes), "
                "SUM(freed_source_bytes), SUM(freed_failed_request_bytes) FROM daily"
            )
            .fetchone()
        )
        by_kind = [
            report["processings_freed_bytes"],
            report["images_freed_bytes"],
            report["sources_freed_bytes"],
            report["failed_requests_freed_bytes"],
        ]
        assert list(daily[1:]) == by_kind and all(by_kind)
        assert daily[0] == sum(by_kind)  # the total: every kind
        assert gain["freed_mb"] == round(sum(by_kind) / 1_000_000, 2)
        assert gain["freed_mb_by_kind"] == {
            kind: round(size / 1_000_000, 2)
            for kind, size in zip(
                ("processings", "images", "sources", "failed_requests"), by_kind
            )
        }

    from retention import stats

    run(test)


def test_an_index_of_an_earlier_schema_gets_the_new_counters():
    """daily of an index created before the counters by kind: they are added, the history kept."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        _DDL.replace(
            _DDL[_DDL.index("CREATE TABLE IF NOT EXISTS daily") :].split(");")[0]
            + ");",
            "CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, "
            "purged_processings INTEGER NOT NULL DEFAULT 0, "
            "freed_bytes INTEGER NOT NULL DEFAULT 0);",
        )
    )
    conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    conn.execute("INSERT INTO daily VALUES ('2026-12-01', 3, 4000)")
    conn.commit()
    index = Index.from_bytes(conn.serialize())
    row = index.conn.execute(
        "SELECT purged_processings, freed_bytes, purged_sources, freed_source_bytes "
        "FROM daily"
    ).fetchone()
    assert tuple(row) == (3, 4000, 0, 0)
    index.add_daily(0, purged_sources=1, freed_source_bytes=10)  # writable


def test_reports_are_readable():
    report = {
        "started_at": 1796369956.6,
        "dry_run": False,
        "purge_report": {
            "now": 1796369956.6,
            "failed_requests_purged": 26,
            "failed_requests_freed_bytes": 5_867_275,
            "skipped": [{"upstream_ms": 12_345}],
        },
    }
    assert display.readable(report) == {
        "started_at": "2026-12-04T07:39:16Z",
        "dry_run": False,
        "purge_report": {
            "now": "2026-12-04T07:39:16Z",
            "failed_requests_purged": 26,
            "failed_requests_freed_mb": 5.87,
            "skipped": [{"upstream_s": 12.3}],
        },
    }
