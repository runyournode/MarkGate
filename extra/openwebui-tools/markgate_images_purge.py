"""
title: MarkGate Images purge
author: runyournode
version: 0.2.1
license: Apache-2.0
required_open_webui_version: 0.13.5
description: Pipe (a "model" without LLM) that deletes the images the MarkGate Images tool returned more than N days ago (Open WebUI keeps them as generated-image files) and repairs the chats that referenced them. Meant to be run by an Automation.
"""

# How it works
# ------------
# Open WebUI saves every image a tool returns as a file named "generated-image.<ext>", referenced
# from the stored tool result so the model sees it again on the next turns. Nothing deletes them.
# Deleting such a file alone breaks every chat that references it: on the next message Open WebUI
# sends the file's relative URL to the model provider, which rejects the request (HTTP 400).
#
# This Pipe shows up as a model (admins only). Sending it any message runs one purge and answers
# with a report; a message containing "dry-run" reports without changing anything. Schedule it
# with an Automation (Workspace > Automations, model "MarkGate Images purge", RRULE).
#
# One run:
#   1. candidates: Files.search_files("generated-image.*"), newest first, created more than
#      `retention_days` ago and at most `scan_window_days` before that;
#   2. references: every chat of each candidate's owner updated since the oldest candidate
#      (Chats.get_chats_by_user_id, history included) is searched for `get_document_images`
#      results referencing a candidate. This finds the chat the image was returned in, and its
#      clones and re-imports too (they copy the stored tool results);
#   3. kept: images never referenced by a get_document_images result (image generation, other
#      tools); images of a chat with a share link (other users may have cloned it, and their
#      chats cannot be searched) unless `purge_shared_chats`; images whose chat was deleted
#      (orphans: no longer traceable to the tool) unless `purge_orphans`;
#   4. every referencing message gets the image replaced by a note telling the model to call the
#      tool again (Chats.upsert_message_to_chat_by_id_and_message_id); a file is deleted only
#      once all its references are rewritten, through Open WebUI's DELETE /api/v1/files/{id}
#      handler (storage, database row, chat links, vectors, `file.deleted` event).
#
# One purge at a time: an Automation's scheduled run starts on one instance only, but "Run now"
# or a message to this Pipe can reach several instances at once. When Open WebUI runs with Redis
# (several instances), a Redis key shared by the instances is taken for the run, else a lock of
# this process only.
#
# Only Open WebUI's Python API is used, no SQL, on purpose: the API follows Open WebUI's schema
# changes, and every write goes through the same code paths as Open WebUI's own (message upsert,
# file delete handler with its storage/vector/event side effects). The price is step 1:
# Files.search_files pages with OFFSET over the `file` table, which has no index on created_at,
# so each page scans the table. Measured on Postgres, 1M files / 4,000 images in the window:
# about 2.8 s with pages of 1,000, against 0.16 s for one date-range query through the ORM. If
# that ever matters, only this read should move to the ORM; writes stay on the API.

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable
from typing import Any

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

TOOL_FUNCTION = "get_document_images"
STORED_IMAGES_GLOB = "generated-image.*"
FILE_URL_RE = re.compile(r"^/api/v1/files/([^/?#]+)/content(?:[?#]|$)")
DRY_RUN_RE = re.compile(r"\bdry[- _]?run\b", re.IGNORECASE)
# A chat's updated_at can lag behind the images saved in it by a few seconds; a day is plenty.
_UPDATED_AT_MARGIN_S = 86400
# Chats are paged by creation date with this overlap: a chat deleted during the scan shifts the
# next ones back, the overlap makes sure none is skipped (duplicates are ignored).
_PAGE_OVERLAP = 5

_running = asyncio.Lock()
# The Redis lock expires on its own after this: an instance that dies during a purge blocks the
# next ones for this long at most. Far above one run (seconds for a million files).
_LOCK_TTL_S = 3600
# Deletes the key only if it still holds our token (it may have expired and been taken since).
_RELEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"


def _lock_key() -> str:
    try:
        from open_webui.env import REDIS_KEY_PREFIX
    except ImportError:  # outside Open WebUI (tests)
        REDIS_KEY_PREFIX = "open-webui"
    return f"{REDIS_KEY_PREFIX}:markgate_images_purge:lock"


@contextlib.asynccontextmanager
async def exclusive(request: Any) -> AsyncIterator[bool]:
    """Hold the purge lock: True when taken, False when another purge runs.

    This process's lock, plus Open WebUI's Redis (`app.state.redis`, set when Open WebUI runs
    with REDIS_URL) shared by every instance. Redis failing to answer does not block the purge:
    a second concurrent purge only repeats the same rewrites and finds the files already gone.
    """
    if _running.locked():
        yield False
        return
    async with _running:
        redis = getattr(
            getattr(getattr(request, "app", None), "state", None), "redis", None
        )
        token = uuid.uuid4().hex if redis is not None else None
        if token is not None:
            try:
                if not await redis.set(_lock_key(), token, nx=True, ex=_LOCK_TTL_S):
                    yield False
                    return
            except Exception as e:  # noqa: BLE001  # no lock service: the purge goes on, unlocked
                log.warning(
                    "MarkGate images purge: Redis lock unavailable, going on: %s", e
                )
                token = None
        try:
            yield True
        finally:
            if token is not None:
                try:
                    await redis.eval(_RELEASE_SCRIPT, 1, _lock_key(), token)
                except Exception as e:  # noqa: BLE001  # expires on its own after _LOCK_TTL_S
                    log.warning("MarkGate images purge: Redis lock not released: %s", e)


# ------------------------------------------------------------------------------------------------
# Stored tool results (pure functions)
# ------------------------------------------------------------------------------------------------


def _file_id(part: Any) -> str | None:
    if not isinstance(part, dict) or part.get("type") != "input_image":
        return None
    url = part.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    m = FILE_URL_RE.match(url) if isinstance(url, str) else None
    return m[1] if m else None


def _tool_results(output: Any) -> Iterable[dict]:
    """The `function_call_output` items of a message output answering a get_document_images call."""
    if not isinstance(output, list):
        return
    calls = {
        item.get("call_id")
        for item in output
        if isinstance(item, dict)
        and item.get("type") == "function_call"
        and item.get("name") == TOOL_FUNCTION
    }
    for item in output:
        if (
            isinstance(item, dict)
            and item.get("type") == "function_call_output"
            and item.get("call_id") in calls
            and isinstance(item.get("output"), list)
        ):
            yield item


def tool_image_file_ids(output: Any) -> set[str]:
    """Ids of the stored files holding the images of the get_document_images results of a message."""
    return {
        fid
        for item in _tool_results(output)
        for part in item["output"]
        if (fid := _file_id(part))
    }


def _found_ids(parts: list) -> list[str]:
    """MarkGate image ids of a tool result, in the order of its images."""
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "input_text":
            try:
                found = json.loads(part.get("text") or "").get("found") or []
            except (ValueError, AttributeError):
                return []
            return [
                str(f.get("id"))
                for f in found
                if isinstance(f, dict) and f.get("image")
            ]
    return []


def note(image_id: str | None) -> str:
    image = f"image {image_id}" if image_id else "this image"
    return f"[{image} is no longer stored: call {TOOL_FUNCTION} again to see it]"


def expire_images(output: list, purge: set[str]) -> tuple[list, int]:
    """Copy of a message output where every get_document_images image whose file id is in `purge`
    is replaced by a text note. Returns the new output and the number of images replaced."""
    replaced = 0
    results = {id(item) for item in _tool_results(output)}
    new_output = []
    for item in output:
        if id(item) not in results:
            new_output.append(item)
            continue
        image_ids = _found_ids(item["output"])
        parts, n = [], 0
        for part in item["output"]:
            fid = _file_id(part)
            if fid is None:
                parts.append(part)
                continue
            if fid in purge:
                image_id = image_ids[n] if n < len(image_ids) else None
                parts.append({"type": "input_text", "text": note(image_id)})
                replaced += 1
            else:
                parts.append(part)
            n += 1
        new_output.append({**item, "output": parts})
    return new_output, replaced


# ------------------------------------------------------------------------------------------------
# Purge (Open WebUI API)
# ------------------------------------------------------------------------------------------------


def _open_webui_api() -> dict:
    from open_webui.models.chats import Chats
    from open_webui.models.files import Files
    from open_webui.models.users import Users
    from open_webui.routers.files import delete_file_by_id

    return {"files": Files, "chats": Chats, "users": Users, "delete": delete_file_by_id}


async def _candidates(
    files_api, cutoff: float, floor: float, page_size: int
) -> list[Any]:
    """Stored images created in [floor, cutoff), walking Files.search_files newest first."""
    found, skip = [], 0
    while True:
        page = await files_api.search_files(
            filename=STORED_IMAGES_GLOB, skip=skip, limit=page_size
        )
        for f in page:
            created = f.created_at or 0
            if created < floor:
                return found
            if created < cutoff:
                found.append(f)
        if len(page) < page_size:
            return found
        skip += page_size


async def _references(
    chats, owner_id: str, file_ids: set[str], since: float, page_size: int
) -> tuple[dict[str, set], dict[tuple[str, str], dict], dict[str, Any]]:
    """get_document_images results of `owner_id`'s chats updated since `since` that reference
    `file_ids`: (file id -> {(chat id, message id)}, (chat id, message id) -> message, chat id -> chat)."""
    refs: dict[str, set] = defaultdict(set)
    messages: dict[tuple[str, str], dict] = {}
    seen: dict[str, Any] = {}
    skip = 0
    step = max(1, page_size - _PAGE_OVERLAP)
    while True:
        page = await chats.get_chats_by_user_id(
            owner_id,
            filter={
                "updated_at": int(since),
                "order_by": "created_at",
                "direction": "asc",
            },
            skip=skip,
            limit=page_size,
        )
        items = list(page.items)
        for chat in items:
            if chat.id in seen:
                continue
            seen[chat.id] = chat
            history = (chat.chat or {}).get("history") or {}
            for message_id, message in (history.get("messages") or {}).items():
                hit = tool_image_file_ids((message or {}).get("output")) & file_ids
                if hit:
                    messages[(chat.id, message_id)] = message
                    for fid in hit:
                        refs[fid].add((chat.id, message_id))
        if len(items) < page_size:
            return refs, messages, seen
        skip += step


async def purge(
    request: Any,
    *,
    retention_days: float,
    scan_window_days: float,
    purge_orphans: bool = False,
    purge_shared_chats: bool = False,
    dry_run: bool = False,
    page_size: int = 1000,  # Files.search_files pages; each one scans the file table (see README)
    chat_page_size: int = 50,
    api: dict | None = None,
) -> dict:
    """Run one purge (see the module comment). `api` replaces Open WebUI's modules in tests."""
    api = api or _open_webui_api()
    files_api, chats, users, delete = (
        api["files"],
        api["chats"],
        api["users"],
        api["delete"],
    )

    cutoff = time.time() - retention_days * 86400
    floor = cutoff - scan_window_days * 86400
    stats = {
        "candidates": 0,
        "tool_images": 0,
        "messages_repaired": 0,
        "copies_repaired": 0,  # messages of clones / re-imports
        "images_replaced": 0,
        "files_deleted": 0,
        "bytes_deleted": 0,
        "orphans_deleted": 0,
        "kept_shared": 0,
        "kept_orphans": 0,
        "kept_other": 0,
        "errors": 0,
    }

    candidates = await _candidates(files_api, cutoff, floor, page_size)
    stats["candidates"] = len(candidates)
    by_owner: dict[str, dict[str, Any]] = defaultdict(dict)
    for f in candidates:
        by_owner[f.user_id][f.id] = f

    to_delete: dict[str, Any] = {}
    rewrites: dict[tuple[str, str], set[str]] = defaultdict(
        set
    )  # message -> file ids to replace
    all_messages: dict[tuple[str, str], dict] = {}
    for owner_id, files in by_owner.items():
        since = min(f.created_at or 0 for f in files.values()) - _UPDATED_AT_MARGIN_S
        refs, messages, owner_chats = await _references(
            chats, owner_id, set(files), since, chat_page_size
        )
        all_messages.update(messages)
        for fid, f in files.items():
            data = (f.meta or {}).get("data") or {}
            origin = (data.get("chat_id"), data.get("message_id"))
            if fid in refs:
                stats["tool_images"] += 1
                shared = [
                    cid
                    for cid in {cid for cid, _ in refs[fid]}
                    if getattr(owner_chats.get(cid), "share_id", None)
                ]
                if shared and not purge_shared_chats:
                    stats["kept_shared"] += 1
                    continue
                to_delete[fid] = f
                for key in refs[fid]:
                    rewrites[key].add(fid)
                continue
            if not all(origin):
                stats["kept_other"] += 1
                continue
            if (
                origin[0] in owner_chats
            ):  # its chat exists: not a get_document_images image
                stats["kept_other"] += 1
                continue
            if await chats.get_message_by_id_and_message_id(*origin) is not None:
                stats["kept_other"] += 1  # chat not updated since: not ours either
                continue
            if purge_orphans:
                stats["orphans_deleted"] += 1
                to_delete[fid] = f
            else:
                stats["kept_orphans"] += 1

    # rewrite every reference first; a file is deleted only if all its references were rewritten
    failed: set[str] = set()
    for (chat_id, message_id), fids in rewrites.items():
        message = all_messages[(chat_id, message_id)]
        new_output, replaced = expire_images(message.get("output"), fids)
        if not dry_run:
            # `content` is passed back: without it the upsert rebuilds it from the output text
            saved = await chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id,
                message_id,
                {"output": new_output, "content": message.get("content") or ""},
                touch=False,
            )
            if saved is None:
                log.error(
                    "MarkGate images purge: could not update message %s of chat %s",
                    message_id,
                    chat_id,
                )
                stats["errors"] += 1
                failed |= fids
                continue
        origin_chats = {
            ((to_delete[fid].meta or {}).get("data") or {}).get("chat_id")
            for fid in fids
        }
        stats[
            "copies_repaired" if chat_id not in origin_chats else "messages_repaired"
        ] += 1
        stats["images_replaced"] += replaced

    owners: dict[str, Any] = {}
    for fid, f in to_delete.items():
        if fid in failed:
            continue
        if not dry_run:
            if f.user_id not in owners:
                owners[f.user_id] = await users.get_user_by_id(f.user_id)
            if owners[f.user_id] is None:
                stats["errors"] += 1
                continue
            try:
                # Open WebUI's DELETE /api/v1/files/{id}: storage, row, chat links, vectors, event
                await delete(request=request, id=fid, user=owners[f.user_id], db=None)
            except Exception as e:  # noqa: BLE001  # one file's failure is counted, the purge goes on
                log.error("MarkGate images purge: could not delete file %s: %s", fid, e)
                stats["errors"] += 1
                continue
        stats["files_deleted"] += 1
        stats["bytes_deleted"] += int((f.meta or {}).get("size") or 0)
    return stats


# ------------------------------------------------------------------------------------------------
# Open WebUI Pipe
# ------------------------------------------------------------------------------------------------

_REPORT_ROWS = [
    ("candidates", "generated-image files in the scanned window"),
    ("tool_images", "… returned by get_document_images"),
    ("files_deleted", "files deleted"),
    ("bytes_deleted", "bytes deleted"),
    ("messages_repaired", "messages repaired"),
    ("copies_repaired", "… of which in clones / re-imports"),
    ("images_replaced", "image references replaced by a note"),
    ("orphans_deleted", "orphans deleted (chat deleted)"),
    ("kept_shared", "kept: chat has a share link"),
    ("kept_orphans", "kept: orphans (purge_orphans off)"),
    ("kept_other", "kept: image generation / other tools"),
    ("errors", "errors (see the Open WebUI log)"),
]


def report(stats: dict, *, dry_run: bool, valves: Any, seconds: float) -> str:
    title = (
        "MarkGate images purge — dry run, nothing changed"
        if dry_run
        else "MarkGate images purge"
    )
    lines = [
        f"**{title}** ({seconds:.1f} s)",
        "",
        (
            f"Images returned more than {valves.retention_days:g} days ago, "
            f"at most {valves.scan_window_days:g} days before that."
        ),
        "",
        "| | |",
        "|---|---:|",
    ]
    would = {
        "files_deleted": "files that would be deleted",
        "bytes_deleted": "bytes that would be deleted",
    }
    for key, label in _REPORT_ROWS:
        label = would.get(key, label) if dry_run else label
        lines.append(f"| {label} | {stats.get(key, 0)} |")
    return "\n".join(lines)


def _last_user_text(body: dict) -> str:
    for message in reversed(body.get("messages") or []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            return " ".join(
                p.get("text", "")
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            )
        return str(content or "")
    return ""


class Pipe:
    class Valves(BaseModel):
        retention_days: float = Field(
            default=7,
            ge=0,
            description="Purge the images returned more than this many days ago.",
        )
        scan_window_days: float = Field(
            default=30,
            gt=0,
            description="Only look at images created at most this many days before the retention "
            "cutoff (bounds each run; raise it once to catch up on an older backlog).",
        )
        purge_orphans: bool = Field(
            default=False,
            description="Also delete old generated-image files whose chat was deleted (they cannot "
            "be traced to this tool any more, and no chat uses them).",
        )
        purge_shared_chats: bool = Field(
            default=False,
            description="Also purge the images of chats with a share link (clones made by other "
            "users from the link cannot be found and repaired, and would break).",
        )

    def __init__(self):
        self.valves = self.Valves()

    async def pipe(
        self,
        body: dict,
        __user__: dict | None = None,
        __request__: Any = None,
        __task__: Any = None,
        __event_emitter__: Any = None,
    ) -> str:
        if __task__:  # title / tags / follow-up generation: never purge
            return "MarkGate images purge"
        if (__user__ or {}).get("role") != "admin":
            return "Only an admin can run the MarkGate images purge."
        dry_run = bool(DRY_RUN_RE.search(_last_user_text(body)))
        valves = self.valves.model_copy()
        async with exclusive(__request__) as acquired:
            if not acquired:
                return "A MarkGate images purge is already running."
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": "Purging…", "done": False},
                    }
                )
            started = time.monotonic()
            try:
                stats = await purge(
                    __request__,
                    retention_days=valves.retention_days,
                    scan_window_days=valves.scan_window_days,
                    purge_orphans=valves.purge_orphans,
                    purge_shared_chats=valves.purge_shared_chats,
                    dry_run=dry_run,
                )
            except Exception as e:
                log.exception("MarkGate images purge failed")
                if __event_emitter__:
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": "Failed", "done": True},
                        }
                    )
                raise RuntimeError(f"MarkGate images purge failed: {e}") from e
            seconds = time.monotonic() - started
            log.info(
                "MarkGate images purge%s: %s",
                " (dry run)" if dry_run else "",
                json.dumps(stats),
            )
            if __event_emitter__:
                await __event_emitter__(
                    {"type": "status", "data": {"description": "Done", "done": True}}
                )
            return report(stats, dry_run=dry_run, valves=valves, seconds=seconds)
