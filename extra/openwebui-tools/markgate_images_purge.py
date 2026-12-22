"""
title: MarkGate Images purge
author: runyournode
version: 1.0.0
license: Apache-2.0
required_open_webui_version: 0.14.0
description: Pipe (a "model" without LLM) that deletes the images loaded by the MarkGate Images tool more than N days ago (Open WebUI keeps one file per loaded image). Run by an Automation, or by an admin: "purge", "purge 7" (days), "purge 0" (all), with "dry-run" to only count.
"""

# How it works
# ------------
# Open WebUI stores every image returned by a tool as a file, and nothing deletes them. The
# MarkGate Images filter names the ones of our tool "markgate-image-<id>.<ext>": this Pipe deletes
# the files with such a name created more than `retention_days` ago, whatever the chat they were
# loaded in and whether or not MarkGate still has them. Other files are never touched.
#
# Chats are neither read nor modified. In a chat whose images were purged, the user sees "Image
# unavailable" in the old answers, and the MarkGate Images filter replaces the image by a note
# telling the model to call the tool again if it needs it.
#
# This Pipe shows up as a model (admins only). Schedule it with an Automation (model "MarkGate
# Images purge", prompt "purge"). Files are deleted through Open WebUI's own handler
# (DELETE /api/v1/files/{id}: storage, row, chat links, `file.deleted` event). Two purges at the
# same time are harmless: a file already gone is skipped.

import logging
import re
import time
from typing import Any

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

STORED_NAME_LIKE = "markgate-image-%"
COMMAND_RE = re.compile(
    r"purge(?:\s+(\d+(?:[.,]\d+)?)\s*(?:d|days?|j|jours?)?)?", re.IGNORECASE
)
DRY_RUN_RE = re.compile(r"\bdry[- _]?run\b", re.IGNORECASE)
USAGE = (
    'Send "purge" (images older than {days:g} days), "purge 7" (older than 7 days) or "purge 0" '
    '(all of them). Add "dry-run" to only count them.'
)


def parse_command(text: str, default_days: float) -> tuple[float, bool] | None:
    """(retention in days, dry run), or None unless the whole message is a command."""
    rest, dry_run = DRY_RUN_RE.subn(" ", text)
    command = COMMAND_RE.fullmatch(rest.strip())
    if command is None and (rest.strip() or not dry_run):
        return None
    days = command[1] if command else None
    return (float(days.replace(",", ".")) if days else default_days), bool(dry_run)


async def candidates(retention_days: float) -> list[tuple[str, int]]:
    """(file id, size) of the images to purge, oldest first."""
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.files import File
    from sqlalchemy import select

    stmt = (
        select(File.id, File.meta["size"].as_integer())
        .where(
            File.filename.like(STORED_NAME_LIKE),
            File.created_at <= int(time.time() - retention_days * 86400),
        )
        .order_by(File.created_at)
    )
    async with get_async_db_context() as db:
        return [(r[0], r[1] or 0) for r in (await db.execute(stmt)).all()]


async def purge(
    request: Any, admin: Any, retention_days: float, dry_run: bool = False
) -> dict:
    stats = {"files": 0, "bytes": 0, "errors": 0}
    for file_id, size in await candidates(retention_days):
        if not dry_run:
            from fastapi import HTTPException
            from open_webui.routers.files import delete_file_by_id

            try:
                await delete_file_by_id(
                    request=request, id=file_id, user=admin, db=None
                )
            except HTTPException as e:
                if e.status_code == 404:  # deleted meanwhile
                    continue
                log.error("MarkGate images purge: file %s: %s", file_id, e.detail)
                stats["errors"] += 1
                continue
            except Exception:
                log.exception("MarkGate images purge: file %s", file_id)
                stats["errors"] += 1
                continue
        stats["files"] += 1
        stats["bytes"] += size
    return stats


def report(stats: dict, retention_days: float, dry_run: bool, seconds: float) -> str:
    what = f"older than {retention_days:g} day(s)" if retention_days else "of any age"
    lines = [
        (
            f"**MarkGate images purge{' (dry run, nothing deleted)' if dry_run else ''}** "
            f"({seconds:.1f} s)"
        ),
        "",
        (
            f"{stats['files']} image(s) {what} {'to delete' if dry_run else 'deleted'}, "
            f"{stats['bytes'] / 1e6:.1f} MB."
        ),
    ]
    if stats["errors"]:
        lines += ["", f"{stats['errors']} error(s): see the Open WebUI log."]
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
            default=30,
            ge=0,
            description='"purge" deletes the images loaded more than this many days ago.',
        )

    def __init__(self):
        self.valves = self.Valves()

    async def pipe(
        self,
        body: dict,
        __user__: dict | None = None,
        __request__: Any = None,
        __task__: Any = None,
    ) -> str:
        if __task__:  # title / tags / follow-up generation: never purge
            return "MarkGate images purge"
        if (__user__ or {}).get("role") != "admin":
            return "Only an admin can run the MarkGate images purge."
        command = parse_command(_last_user_text(body), self.valves.retention_days)
        if command is None:
            return USAGE.format(days=self.valves.retention_days)
        retention_days, dry_run = command

        from open_webui.models.users import Users

        started = time.monotonic()
        admin = await Users.get_user_by_id(__user__["id"])
        stats = await purge(__request__, admin, retention_days, dry_run)
        log.info(
            "MarkGate images purge (%g days%s): %s",
            retention_days,
            ", dry run" if dry_run else "",
            stats,
        )
        return report(stats, retention_days, dry_run, time.monotonic() - started)
