"""The retention index: one SQLite database, `_retention/index.sqlite` on S3, written once a day
by one instance (job.py, under its lock). It replaces per-object S3 bookkeeping: what is cached,
when it was last requested, what was purged, what a purge cost (regrets) and what the cache
saved (hits).

The database lives in memory (sqlite3 serialize / deserialize). Dates are epoch seconds of the
Redis server clock (see tracking.py); days are UTC.

`grace_from`: whenever access dates may have been lost (Redis data lost, index restored from a
backup or rebuilt), every entry counts as accessed then (`MAX(last_access, grace_from)`): the
purge is delayed by one retention period, nothing is purged wrongly.
"""

import json
import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from retention.tracking import Event, ProcessingInfo, split_member

logger = logging.getLogger("markgate")

SCHEMA_VERSION = "1"
INDEX_KEY = "_retention/index.sqlite"
BACKUP_PREFIX = "_retention/backup/"
BACKUPS_KEPT = 2

_DDL = """
CREATE TABLE IF NOT EXISTS processings (
    hash TEXT NOT NULL,
    signature TEXT NOT NULL,
    backend TEXT NOT NULL,
    images_root TEXT NOT NULL,
    content_addressed INTEGER NOT NULL,
    version TEXT,
    created_at REAL,
    last_access REAL NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0,
    last_filename TEXT,
    upstream_ms INTEGER,
    stored_bytes INTEGER,
    PRIMARY KEY (hash, signature)
);
CREATE INDEX IF NOT EXISTS processings_last_access ON processings (last_access);
CREATE TABLE IF NOT EXISTS image_folders (
    hash TEXT NOT NULL,
    backend TEXT NOT NULL,
    last_access REAL NOT NULL,
    PRIMARY KEY (hash, backend)
);
CREATE INDEX IF NOT EXISTS image_folders_last_access ON image_folders (last_access);
CREATE TABLE IF NOT EXISTS tombstones (
    hash TEXT NOT NULL,
    key TEXT NOT NULL,           -- signature (processing) or backend (images)
    kind TEXT NOT NULL,          -- 'processing' | 'images'
    purged_at REAL NOT NULL,
    last_access REAL,
    upstream_ms INTEGER,
    stored_bytes INTEGER,
    PRIMARY KEY (hash, key, kind)
);
CREATE TABLE IF NOT EXISTS regrets (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    hash TEXT NOT NULL,
    key TEXT NOT NULL,
    kind TEXT NOT NULL,          -- 'processing' (re-processed) | 'images' (names asked, purged)
    upstream_ms INTEGER,
    wall_ms INTEGER,
    idle_s REAL,                 -- from the last access before the purge to this request
    names INTEGER
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    finished_at REAL,
    dry_run INTEGER NOT NULL,
    report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily (
    day TEXT PRIMARY KEY,        -- YYYY-MM-DD, UTC
    hits INTEGER NOT NULL DEFAULT 0,
    hit_ms INTEGER NOT NULL DEFAULT 0,
    saved_upstream_ms INTEGER NOT NULL DEFAULT 0,  -- Σ hits × upstream_ms of their processing
    saved_latency_ms INTEGER NOT NULL DEFAULT 0,   -- the same minus those hits' own duration
    unknown_cost_hits INTEGER NOT NULL DEFAULT 0,
    misses INTEGER NOT NULL DEFAULT 0,
    miss_upstream_ms INTEGER NOT NULL DEFAULT 0,
    regrets INTEGER NOT NULL DEFAULT 0,
    regret_upstream_ms INTEGER NOT NULL DEFAULT 0,
    regret_wall_ms INTEGER NOT NULL DEFAULT 0,
    purged_processings INTEGER NOT NULL DEFAULT 0,
    purged_image_folders INTEGER NOT NULL DEFAULT 0,
    purged_sources INTEGER NOT NULL DEFAULT 0,           -- documents purged whole: source + aliases
    purged_failed_requests INTEGER NOT NULL DEFAULT 0,   -- failed_requests/ objects
    freed_bytes INTEGER NOT NULL DEFAULT 0,              -- all of them; by kind below (since 0.1.7)
    freed_processing_bytes INTEGER NOT NULL DEFAULT 0,
    freed_image_bytes INTEGER NOT NULL DEFAULT 0,
    freed_source_bytes INTEGER NOT NULL DEFAULT 0,
    freed_failed_request_bytes INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

DAILY_COUNTERS = (
    "hits",
    "hit_ms",
    "saved_upstream_ms",
    "saved_latency_ms",
    "unknown_cost_hits",
    "misses",
    "miss_upstream_ms",
    "regrets",
    "regret_upstream_ms",
    "regret_wall_ms",
    "purged_processings",
    "purged_image_folders",
    "purged_sources",
    "purged_failed_requests",
    "freed_bytes",
    "freed_processing_bytes",
    "freed_image_bytes",
    "freed_source_bytes",
    "freed_failed_request_bytes",
)


def _add_daily_columns(conn: sqlite3.Connection) -> None:
    """Counters added to `daily` after an index was created (CREATE TABLE IF NOT EXISTS leaves
    an existing table as it is): added at 0, the history kept."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(daily)")}
    for column in DAILY_COUNTERS:
        if column not in present:
            conn.execute(
                f"ALTER TABLE daily ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
            )


class CorruptIndex(Exception):
    """The bytes are not a readable retention index."""


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


@dataclass
class Buffer:
    """The Redis buffer read by the job (see tracking.py), several flushes merged."""

    access: dict[str, float] = field(default_factory=dict)
    hits: Counter[str] = field(default_factory=Counter)
    hit_ms: Counter[str] = field(default_factory=Counter)
    info: dict[str, str] = field(default_factory=dict)
    img_access: dict[str, float] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)


class Index:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        conn.row_factory = sqlite3.Row

    @classmethod
    def new(cls) -> Index:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.executescript(_DDL)
        index = cls(conn)
        index.set_meta("schema_version", SCHEMA_VERSION)
        index.conn.commit()
        return index

    @classmethod
    def from_bytes(cls, data: bytes) -> Index:
        """Load an index; raises CorruptIndex if it isn't a sound one."""
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            conn.deserialize(data)
            (check,) = conn.execute("PRAGMA integrity_check").fetchone()
            if check != "ok":
                raise CorruptIndex(f"integrity check: {check}")
            conn.executescript(_DDL)  # tables added by a later schema, if any
            _add_daily_columns(conn)  # and counters
            index = cls(conn)
            if index.meta("schema_version") != SCHEMA_VERSION:
                raise CorruptIndex(
                    f"schema version {index.meta('schema_version')!r}, expected {SCHEMA_VERSION}"
                )
            return index
        except sqlite3.DatabaseError as e:
            conn.close()
            raise CorruptIndex(str(e)) from e

    def to_bytes(self) -> bytes:
        self.conn.commit()
        return self.conn.serialize()

    def close(self) -> None:
        self.conn.close()

    # --- meta -------------------------------------------------------------------------------

    def meta(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str | float) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    @property
    def grace_from(self) -> float:
        value = self.meta("grace_from")
        return float(value) if value else 0.0

    def start_grace(self, now: float) -> None:
        """Every entry counts as accessed at `now` (access dates may have been lost)."""
        self.set_meta("grace_from", now)

    @property
    def last_flush_at(self) -> float | None:
        value = self.meta("last_flush_at")
        return float(value) if value else None

    # --- daily counters ---------------------------------------------------------------------

    def add_daily(self, ts: float, **counts: int) -> None:
        unknown = set(counts) - set(DAILY_COUNTERS)
        assert not unknown, unknown
        columns = ", ".join(counts)
        updates = ", ".join(f"{name} = {name} + excluded.{name}" for name in counts)
        self.conn.execute(
            f"INSERT INTO daily (day, {columns}) VALUES (?{', ?' * len(counts)}) "
            f"ON CONFLICT (day) DO UPDATE SET {updates}",
            (utc_day(ts), *counts.values()),
        )

    # --- flush ------------------------------------------------------------------------------

    def merge(self, buffer: Buffer, now: float) -> dict[str, int]:
        """Fold a Redis buffer into the index (one transaction). Dates after `now` are taken as
        `now`. Returns counters for the run report."""
        report: Counter[str] = Counter()
        with self.conn:
            for event in sorted(buffer.events, key=lambda e: e.ts):
                self._merge_event(event, buffer, now, report)
            for member, ts in buffer.access.items():
                self._merge_access(member, min(ts, now), buffer, report)
            for member, ts in buffer.img_access.items():
                file_hash, backend = split_member(member)
                self.conn.execute(
                    "INSERT INTO image_folders (hash, backend, last_access) VALUES (?, ?, ?) "
                    "ON CONFLICT (hash, backend) DO UPDATE SET "
                    "last_access = MAX(last_access, excluded.last_access)",
                    (file_hash, backend, min(ts, now)),
                )
                self.conn.execute(  # a folder written again is no longer purged
                    "DELETE FROM tombstones WHERE hash = ? AND key = ? AND kind = 'images'",
                    (file_hash, backend),
                )
                report["image_folders"] += 1
            self.set_meta("last_flush_at", now)
        return dict(report)

    def _info(self, member: str, buffer: Buffer) -> ProcessingInfo | None:
        raw = buffer.info.get(member)
        if raw is None:
            return None
        try:
            return ProcessingInfo(**json.loads(raw))
        except TypeError, ValueError:
            logger.warning(f"RETENTION | unreadable processing info dropped: {member}")
            return None

    def _merge_event(
        self, event: Event, buffer: Buffer, now: float, report: Counter[str]
    ) -> None:
        ts, data = min(event.ts, now), event.data
        kind = data.get("kind")
        if kind == "processed":
            member = data["member"]
            file_hash, signature = split_member(member)
            upstream_ms, wall_ms = data.get("upstream_ms"), data.get("wall_ms")
            self.add_daily(ts, misses=1, miss_upstream_ms=upstream_ms or 0)
            report["processed"] += 1
            tomb = self.conn.execute(
                "SELECT last_access FROM tombstones "
                "WHERE hash = ? AND key = ? AND kind = 'processing'",
                (file_hash, signature),
            ).fetchone()
            if tomb is not None:
                if not data.get("forced"):
                    self.conn.execute(
                        "INSERT INTO regrets (ts, hash, key, kind, upstream_ms, wall_ms, idle_s) "
                        "VALUES (?, ?, ?, 'processing', ?, ?, ?)",
                        (
                            ts,
                            file_hash,
                            signature,
                            upstream_ms,
                            wall_ms,
                            ts - tomb[0] if tomb[0] else None,
                        ),
                    )
                    self.add_daily(
                        ts,
                        regrets=1,
                        regret_upstream_ms=upstream_ms or 0,
                        regret_wall_ms=wall_ms or 0,
                    )
                    report["regrets"] += 1
                self.conn.execute(
                    "DELETE FROM tombstones WHERE hash = ? AND key = ? AND kind = 'processing'",
                    (file_hash, signature),
                )
            if data.get("stored_bytes") is None:
                return  # not cached (S3 down): nothing to retain
            info = self._info(member, buffer)
            if info is None:
                report["processed_without_info"] += 1
                return
            self.conn.execute(
                "INSERT INTO processings (hash, signature, backend, images_root, "
                "content_addressed, version, created_at, last_access, hit_count, last_filename, "
                "upstream_ms, stored_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?) "
                "ON CONFLICT (hash, signature) DO UPDATE SET backend = excluded.backend, "
                "images_root = excluded.images_root, "
                "content_addressed = excluded.content_addressed, version = excluded.version, "
                "last_access = MAX(last_access, excluded.last_access), "
                "last_filename = excluded.last_filename, upstream_ms = excluded.upstream_ms, "
                "stored_bytes = excluded.stored_bytes",
                (
                    file_hash,
                    signature,
                    info.backend,
                    info.images_root,
                    info.content_addressed,
                    info.version,
                    ts,
                    ts,
                    info.filename,
                    upstream_ms,
                    data["stored_bytes"],
                ),
            )
        elif kind == "images_missing":
            file_hash, backend = split_member(data["member"])
            tomb = self.conn.execute(
                "SELECT last_access FROM tombstones "
                "WHERE hash = ? AND key = ? AND kind = 'images'",
                (file_hash, backend),
            ).fetchone()
            if tomb is not None:
                self.conn.execute(
                    "INSERT INTO regrets (ts, hash, key, kind, idle_s, names) "
                    "VALUES (?, ?, ?, 'images', ?, ?)",
                    (
                        ts,
                        file_hash,
                        backend,
                        ts - tomb[0] if tomb[0] else None,
                        data.get("names"),
                    ),
                )
                self.add_daily(ts, regrets=1)
                report["regrets"] += 1
        else:
            report["unknown_events"] += 1

    def _merge_access(
        self, member: str, ts: float, buffer: Buffer, report: Counter[str]
    ) -> None:
        file_hash, signature = split_member(member)
        hits, hit_ms = buffer.hits.get(member, 0), buffer.hit_ms.get(member, 0)
        info = self._info(member, buffer)
        row = self.conn.execute(
            "SELECT upstream_ms FROM processings WHERE hash = ? AND signature = ?",
            (file_hash, signature),
        ).fetchone()
        if row is None:
            if not hits or info is None:
                # requested but not (yet) cached: a miss still processing, or failed
                report["accesses_not_cached"] += 1
                return
            # cached before the index knew it (older MarkGate, index rebuilt meanwhile…)
            self.conn.execute(
                "INSERT INTO processings (hash, signature, backend, images_root, "
                "content_addressed, version, last_access, hit_count, last_filename) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_hash,
                    signature,
                    info.backend,
                    info.images_root,
                    info.content_addressed,
                    info.version,
                    ts,
                    hits,
                    info.filename,
                ),
            )
            upstream_ms = None
            report["processings_discovered"] += 1
        else:
            upstream_ms = row[0]
            self.conn.execute(
                "UPDATE processings SET last_access = MAX(last_access, ?), "
                "hit_count = hit_count + ?, "
                "last_filename = COALESCE(?, last_filename) "
                "WHERE hash = ? AND signature = ?",
                (ts, hits, info.filename if info else None, file_hash, signature),
            )
            report["processings_accessed"] += 1
        if hits:
            if upstream_ms is None:
                self.add_daily(ts, hits=hits, hit_ms=hit_ms, unknown_cost_hits=hits)
            else:
                self.add_daily(
                    ts,
                    hits=hits,
                    hit_ms=hit_ms,
                    saved_upstream_ms=hits * upstream_ms,
                    saved_latency_ms=hits * upstream_ms - hit_ms,
                )
            report["hits"] += hits

    # --- runs -------------------------------------------------------------------------------

    def record_run(self, report: dict) -> None:
        self.conn.execute(
            "INSERT INTO runs (id, started_at, finished_at, dry_run, report) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
            "finished_at = excluded.finished_at, report = excluded.report",
            (
                report["id"],
                report["started_at"],
                report.get("finished_at"),
                bool(report.get("dry_run")),
                json.dumps(report),
            ),
        )
        self.conn.commit()
