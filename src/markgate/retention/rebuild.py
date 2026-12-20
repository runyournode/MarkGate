"""Rebuild the index's view of the cache from S3: one full listing of documents/, plus the
metadata.json of each processing (its extraction_engine tells the backend, hence where its images
are). Used on the first run (a cache filled before the retention existed), when the index is
lost or corrupt with no usable backup, and on demand (POST /admin/retention/rebuild, CLI).

Everything found counts as accessed now (grace_from): a rebuilt index never purges early. What
the cache cannot tell is left unknown: upstream_ms (so hits on those processings have no known
saving), version, last filename. History (tombstones, regrets, runs, daily) is kept from `base`.
"""

import json
import logging
from collections import defaultdict

from config.loader import VERSION_CONFIGS
from retention import layout
from retention.index import Index
from storage import S3Object, _map_bounded, s3_get_bytes, s3_list

logger = logging.getLogger("markgate")

_CONTENT = "/content.md"


def _backend_from_signature(signature: str) -> str | None:
    """The backend of a configured Version whose cache id / name starts the signature."""
    head = signature.split("/", 1)[0]
    for version, config in VERSION_CONFIGS.items():
        if (config.cache_id or version.value) == head:
            return config.backend_type
    return None


async def _engine(root: str, objects: dict[str, S3Object]) -> str | None:
    key = f"{root}/metadata.json"
    if key not in objects:
        return None
    try:
        data = await s3_get_bytes(key)
        engine = json.loads(data or b"{}").get("extraction_engine")
        return engine if isinstance(engine, str) else None
    except Exception as e:  # noqa: BLE001  # an unreadable object is skipped, the rebuild goes on
        logger.warning(f"RETENTION | rebuild: unreadable {key}: {e}")
        return None


async def rebuild(
    now: float, base: Index | None, concurrency: int
) -> tuple[Index, dict]:
    """A new index with the cache as found in S3, history from `base` (consumed). Returns it
    with counters for the run report."""
    index = base or Index.new()
    with index.conn:
        index.conn.execute("DELETE FROM processings")
        index.conn.execute("DELETE FROM image_folders")

    by_hash: dict[str, dict[str, S3Object]] = defaultdict(dict)
    async for obj in s3_list(layout.DOCUMENTS):
        parts = obj.key.split("/", 2)
        if len(parts) == 3:
            by_hash[parts[1]][obj.key] = obj

    roots = [
        (file_hash, key[: -len(_CONTENT)])
        for file_hash, objects in by_hash.items()
        for key in objects
        if key.endswith(_CONTENT)
    ]
    engines = await _map_bounded(
        lambda item: _engine(item[1], by_hash[item[0]]), roots, concurrency
    )

    report = {"processings": 0, "image_folders": 0, "unknown_backend": 0}
    with index.conn:
        for (file_hash, root), engine in zip(roots, engines):
            objects = by_hash[file_hash]
            signature = root[len(layout.hash_prefix(file_hash)) :]
            backend = engine or _backend_from_signature(signature)
            if backend is None:
                backend = "unknown"
                report["unknown_backend"] += 1
            content_addressed = backend in layout.CONTENT_ADDRESSED
            images_root = (
                layout.images_folder(file_hash, backend)
                if content_addressed
                else f"{root}/images"
            )
            own = {f"{root}/{name}" for name in layout.OWN_FILES}
            stored_bytes = sum(
                obj.size
                for key, obj in objects.items()
                if key in own
                or (not content_addressed and key.startswith(f"{images_root}/"))
            )
            index.conn.execute(
                "INSERT INTO processings (hash, signature, backend, images_root, "
                "content_addressed, created_at, last_access, stored_bytes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_hash,
                    signature,
                    backend,
                    images_root,
                    content_addressed,
                    objects[root + _CONTENT].last_modified.timestamp(),
                    now,
                    stored_bytes,
                ),
            )
            report["processings"] += 1

        for file_hash, objects in by_hash.items():
            for backend in layout.CONTENT_ADDRESSED:
                folder = layout.images_folder(file_hash, backend) + "/"
                if any(
                    key.startswith(folder)
                    and layout.folder_image_name(backend, key[len(folder) :])
                    for key in objects
                ):
                    index.conn.execute(
                        "INSERT INTO image_folders (hash, backend, last_access) VALUES (?, ?, ?)",
                        (file_hash, backend, now),
                    )
                    report["image_folders"] += 1
        index.start_grace(now)
    logger.warning(
        f"RETENTION | index rebuilt from S3 | {report['processings']} processings, "
        f"{report['image_folders']} image folders, {report['unknown_backend']} unknown backend"
    )
    return index, report
