"""What the cache and its retention are worth, from the index (as of the last daily flush):

- cache: hits, and the backend time / client latency they saved (a hit saves the upstream time
  of its processing, minus its own duration for the latency);
- purge cost (regrets): re-processings of purged processings, images asked after their purge;
- purge gain: processings and image folders purged, bytes freed;
- idle percentiles of the regrets: how long a purged processing had been idle when asked
  again, i.e. which retention would have avoided that share of the re-processings.

For people to read: durations in seconds, sizes in MB (10^6 bytes), dates in ISO 8601 UTC.
"""

from retention.display import date as _date
from retention.display import mb as _mb
from retention.display import seconds as _s
from retention.index import DAILY_COUNTERS, Index, utc_day

DAY_S = 86_400


def _percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def compute(index: Index, since: float | None = None, top: int = 10) -> dict:
    conn = index.conn
    day = utc_day(since) if since is not None else "0000-00-00"
    ts = since or 0.0
    totals = dict(
        zip(
            DAILY_COUNTERS,
            conn.execute(
                f"SELECT {', '.join(f'COALESCE(SUM({c}), 0)' for c in DAILY_COUNTERS)} "
                "FROM daily WHERE day >= ?",
                (day,),
            ).fetchone(),
        )
    )
    idle = [
        row[0]
        for row in conn.execute(
            "SELECT idle_s FROM regrets WHERE kind = 'processing' AND ts >= ? "
            "AND idle_s IS NOT NULL",
            (ts,),
        )
    ]
    cached = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(stored_bytes), 0), "
        "SUM(stored_bytes IS NULL) FROM processings"
    ).fetchone()
    runs = [
        {
            "id": row[0],
            "started_at": _date(row[1]),
            "finished_at": _date(row[2]),
            "dry_run": bool(row[3]),
        }
        for row in conn.execute(
            "SELECT id, started_at, finished_at, dry_run FROM runs "
            "ORDER BY started_at DESC LIMIT 5"
        )
    ]
    return {
        "since_day": None if since is None else day,
        "last_sync_at": _date(index.last_flush_at),
        "grace_from": _date(index.grace_from),
        "cache": {
            "hits": totals["hits"],
            "saved_upstream_s": _s(totals["saved_upstream_ms"]),
            "saved_latency_s": _s(totals["saved_latency_ms"]),
            "hits_with_unknown_cost": totals["unknown_cost_hits"],
            "misses": totals["misses"],
            "miss_upstream_s": _s(totals["miss_upstream_ms"]),
        },
        "purge_cost": {
            "regrets": totals["regrets"],
            "upstream_s": _s(totals["regret_upstream_ms"]),
            "latency_s": _s(totals["regret_wall_ms"]),
            "most_reprocessed": [
                {"hash": row[0], "key": row[1], "kind": row[2], "regrets": row[3]}
                for row in conn.execute(
                    "SELECT hash, key, kind, COUNT(*) AS n FROM regrets WHERE ts >= ? "
                    "GROUP BY hash, key, kind ORDER BY n DESC LIMIT ?",
                    (ts, top),
                )
            ],
            "idle_days_percentiles": {
                f"p{int(share * 100)}": None
                if (v := _percentile(idle, share)) is None
                else round(v / DAY_S, 1)
                for share in (0.5, 0.9, 0.99)
            },
        },
        "purge_gain": {
            "processings": totals["purged_processings"],
            "image_folders": totals["purged_image_folders"],
            "sources": totals["purged_sources"],
            "failed_requests": totals["purged_failed_requests"],
            # every kind, as in the purge reports; by kind since 0.1.7 (before: the total of
            # processings and image folders only)
            "freed_mb": _mb(totals["freed_bytes"]),
            "freed_mb_by_kind": {
                "processings": _mb(totals["freed_processing_bytes"]),
                "images": _mb(totals["freed_image_bytes"]),
                "sources": _mb(totals["freed_source_bytes"]),
                "failed_requests": _mb(totals["freed_failed_request_bytes"]),
            },
        },
        "net_upstream_s": _s(
            totals["saved_upstream_ms"] - totals["regret_upstream_ms"]
        ),
        "now_cached": {
            "processings": cached[0],
            "stored_mb_known": _mb(cached[1]),
            "processings_size_unknown": cached[2] or 0,
            "image_folders": conn.execute(
                "SELECT COUNT(*) FROM image_folders"
            ).fetchone()[0],
            "tombstones": conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0],
        },
        "recent_runs": runs,
    }
