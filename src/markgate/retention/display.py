"""What people read (admin routes, CLI, logs): durations in seconds, sizes in MB (10^6 bytes),
dates in ISO 8601 UTC. The index keeps the exact values (ms, bytes, epoch seconds)."""

from datetime import UTC, datetime
from typing import Any


def seconds(ms: float) -> float:
    return round(ms / 1000, 1)


def mb(size: float) -> float:
    return round(size / 1_000_000, 2)


def date(ts: float | None) -> str | None:
    if not ts:
        return None
    moment = datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")
    return moment.replace("+00:00", "Z")


def _is_date(key: str) -> bool:
    return key == "now" or key == "grace_from" or key.endswith("_at")


def readable(value: Any) -> Any:
    """A run report for people: `*_ms` → `*_s`, `*_bytes` → `*_mb`, epoch dates (`now`,
    `grace_from`, `*_at`) → ISO UTC; nested dicts and lists too."""
    if isinstance(value, list):
        return [readable(v) for v in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, v in value.items():
        number = isinstance(v, (int, float)) and not isinstance(v, bool)
        if number and key.endswith("_ms"):
            out[key.removesuffix("_ms") + "_s"] = seconds(v)
        elif number and key.endswith("_bytes"):
            out[key.removesuffix("_bytes") + "_mb"] = mb(v)
        elif number and _is_date(key):
            out[key] = date(v)
        else:
            out[key] = readable(v)
    return out
