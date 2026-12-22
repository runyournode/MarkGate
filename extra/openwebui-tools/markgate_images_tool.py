"""
title: MarkGate Images
author: runyournode
version: 0.11.0
license: Apache-2.0
required_open_webui_version: 0.14.0
description: Lets a vision model look at the images referenced in documents converted by MarkGate (imgs/<id>.<ext>), fetched from MarkGate's cache through POST /images, then tells it how to show them to the user if needed (links completed by the MarkGate Images filter).
"""

# How it works
# ------------
# MarkGate converts documents to Markdown and names their images after their content:
# "imgs/<first 16 hex of sha256(image)>.<ext>". POST /images serves them back from MarkGate's
# cache, given the sha256 of the source document and the backend ("engine") that converted it.
#
# The model passes the image names as written in the text, and the open-webui ids of the files it
# read them in (`file_ids`, given by query_knowledge_files, view_file and grep_knowledge_files).
# The source document of each image is looked for, in order, until MarkGate returns the image:
#   1. "named": among `file_ids` (primary key lookups: the cost does not depend on the corpus);
#   2. "conversation": among the attached files and the file ids seen in the messages of earlier
#      turns (same cost);
#   3. "knowledge": among every file of the conversation's knowledge bases. Linear in their size,
#      so bounded by the `search_timeout_s` valve, and a fruitless search is not repeated for
#      10 minutes.
# The database checks which texts reference the image and returns only file ids: no document text
# is ever loaded into open-webui. A file then gives its sha256 candidates: the MarkGate header at
# the top of its Markdown ("<!-- markgate: source_sha256=... extraction_engine=... -->") and the
# sha256 open-webui computed at upload (file.meta.file_hash).
#
# The images are returned as data URIs, the only way for a Python tool to return an image:
# open-webui stores each one as a file of its own ("generated-image.<ext>") and hands them to the
# model right after the tool result. The user does not see them. The result tells the model how to
# show one: ![caption](imgs/<id>.<ext>) in its answer. The MarkGate Images filter turns that link
# into the link of the file open-webui has just stored, while the answer is streamed: no second
# copy, and an image can only be shown once it has been loaded.
#
# Setup: Valves -> markgate_base_url + api_key (MarkGate's CLIENT_API_KEY_IMAGES). Enable the tool
# on the model, and the MarkGate Images filter; keep function calling "Native" (default) and the
# Vision capability on.

import asyncio
import base64
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal, NamedTuple

import aiohttp
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEADER_RE = re.compile(
    r"<!-- markgate: source_sha256=(?P<sha>[0-9a-f]{64})"
    r" extraction_engine=(?P<engine>[A-Za-z0-9._/-]+)"
)
_IMAGE_ID_RE = re.compile(
    r"^(?:.*/)?(?P<id>[0-9a-f]{16})(?:\.(?P<ext>[a-z0-9]{2,5}))?$"
)
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEADER_SCAN_CHARS = 4096
_MAX_NAMED_FILES = 50
# File ids cited in the chat: each is a primary-key lookup, then its text is scanned (within
# search_timeout_s on PostgreSQL); only the messages that mention a requested image count.
_MAX_MESSAGE_FILE_IDS = 500
_NEGATIVE_TTL_S = 600.0

# Image extensions each MarkGate engine accepts in POST /images (a single invalid name fails the
# whole request with 422, so only valid names are ever sent). Most likely extension first.
_ENGINE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "foil": ("jpg",),
    "docling": ("png", "jpg"),
}
_DEFAULT_EXTENSIONS = ("jpg", "png")


class _FileRow(NamedTuple):
    """What the tool reads of an open-webui file: never its whole text."""

    id: str
    user_id: str | None
    filename: str | None
    meta: dict | None
    head: str  # first _HEADER_SCAN_CHARS characters of the stored Markdown


class _Attempt(NamedTuple):
    """One thing to ask MarkGate for an image."""

    sha: str
    engine: str
    names: tuple[str, ...]
    document: str


class _ConfigError(Exception):
    pass


class _NegativeCache:
    """Keys known to lead nowhere, for _NEGATIVE_TTL_S: stops the model from asking in a loop."""

    def __init__(self):
        self._at: dict[tuple, float] = {}

    def add(self, key: tuple) -> None:
        self._at[key] = time.monotonic()

    def __contains__(self, key: tuple) -> bool:
        return key in self._at

    def expire(self) -> None:
        """Called at the start of each tool call."""
        oldest = time.monotonic() - _NEGATIVE_TTL_S
        self._at = {key: at for key, at in self._at.items() if at >= oldest}

    def clear(self) -> None:
        self._at.clear()


class Tools:
    class Valves(BaseModel):
        markgate_base_url: str = Field(
            default="http://markgate:8080",
            description="MarkGate base URL (POST {base}/images).",
        )
        api_key: str = Field(
            default="",
            description="Bearer token for POST /images (MarkGate's CLIENT_API_KEY_IMAGES).",
        )
        hash_priority: Literal["markgate", "owui"] = Field(
            default="markgate",
            description="sha256 tried first for a file: 'markgate' = the MarkGate header of its "
            "stored Markdown (exact when present), 'owui' = the hash open-webui computed at upload "
            "(wrong for an uploaded MarkGate export). The other one is tried if MarkGate does not "
            "have the image.",
        )
        engines: str = Field(
            default="foil,docling",
            description="Engines tried, in order, when a document's engine is unknown.",
        )
        max_images_per_call: int = Field(
            default=10, ge=1, le=50, description="Max images returned per call."
        )
        max_documents: int = Field(
            default=20,
            ge=1,
            description="Max files referencing an image tried as its source document.",
        )
        search_timeout_s: float = Field(
            default=2.0,
            gt=0,
            description="Max duration (s) of the last-resort search in the knowledge bases, when "
            "the model gave no usable file id (PostgreSQL).",
        )
        timeout_s: float = Field(
            default=30.0, gt=0, description="MarkGate timeout (s)."
        )
        verify_ssl: bool = Field(
            default=True, description="Verify MarkGate's TLS certificate."
        )

    # Class-level: open-webui caches the tool module, so these survive across calls.
    _missing = _NegativeCache()  # (sha256, engine, image id) MarkGate does not have
    _not_referenced = _NegativeCache()  # (knowledge base ids, image id)

    def __init__(self):
        self.valves = self.Valves()

    async def get_document_images(
        self,
        image_ids: list[str],
        file_ids: list[str] = [],  # noqa: B006 (never modified)
        __user__: dict | None = None,
        __files__: list | None = None,
        __metadata__: dict | None = None,
        __model__: dict | None = None,
        __messages__: list | None = None,
        __event_emitter__: Callable[[dict], Awaitable[None]] | None = None,
    ) -> dict:
        """
        Load images of the documents, so you can look at them.
        The text of a document references its images as `<img src="imgs/<id>.jpg">` or `![](imgs/<id>.png)`, usually followed by a caption describing the image.
        Call this tool when you must see an image to answer (the caption is not enough), or when the user should see it: an image can only be shown after being loaded here, and the result explains how to show it.
        Ask for all the images you need in ONE call: images of several documents go in the same call, with the ids of all these documents in `file_ids`.
        :param image_ids: Names of the images, exactly as written in the text: "imgs/<id>.jpg". Never invent one.
        :param file_ids: Ids (UUID) of all the files in which you read these names, in any order (no need to match `image_ids`), copied verbatim: the `file_id` field of query_knowledge_files results, the `id` field of view_file, or the first column of grep_knowledge_files lines.
        """
        started = time.monotonic()
        emit = _Emitter(__event_emitter__)

        if not self.valves.api_key or not self.valves.markgate_base_url:
            return _final(
                "config_error",
                "The images tool is not configured (Valves: markgate_base_url, api_key). Tell the "
                "user; do not call this tool again.",
            )

        # 1. Normalize the arguments.
        wanted: dict[str, str | None] = {}  # image id -> extension written by the model
        invalid: list[str] = []
        for raw in _as_list(image_ids):
            m = _IMAGE_ID_RE.match(raw.strip().lower())
            if m is None:
                invalid.append(raw)
            else:
                wanted.setdefault(m["id"], m["ext"])
        skipped = list(wanted)[self.valves.max_images_per_call :]
        for image_id in skipped:
            del wanted[image_id]
        if not wanted:
            return _final(
                "invalid",
                "No valid image name given. Copy it from the text of the document "
                '("imgs/<id>.jpg", 16 hexadecimal characters); never invent one.',
                invalid=invalid,
            )
        named = [f.strip().lower() for f in _as_list(file_ids) if f.strip()]

        # 2. Look for the source document of each image, one scope after the other, only for the
        #    images still not found.
        await emit(f"Loading {len(wanted)} image(s)…")
        attached, knowledge_ids = _scope(__files__, __metadata__, __model__)
        scopes: list[tuple[str, list[str]]] = [
            ("named", named[:_MAX_NAMED_FILES]),
            ("conversation", [*attached, *_message_file_ids(__messages__, wanted)]),
            ("knowledge", []),
        ]
        access = _Access(attached, knowledge_ids, __user__ or {})
        self._missing.expire()
        self._not_referenced.expire()

        found: dict[str, dict] = {}
        unavailable: set[str] = set()  # MarkGate did not answer
        referenced: set[str] = set()  # a source document is known
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.valves.timeout_s)
            ) as session:
                for scope, candidates in scopes:
                    pending = [
                        i for i in wanted if i not in found and i not in unavailable
                    ]
                    if not pending:
                        break
                    if scope == "knowledge":
                        hits = await self._search_knowledge(knowledge_ids, pending)
                    else:
                        hits = await _search(
                            list(dict.fromkeys(candidates)),
                            [],
                            pending,
                            self.valves.max_documents,
                            timeout_s=self.valves.search_timeout_s,
                        )
                    files = await _read_files({f for ids in hits.values() for f in ids})
                    attempts: dict[str, list[_Attempt]] = {}
                    for image_id, ids in hits.items():
                        for file_id in ids:
                            f = files.get(file_id)
                            if f is None or not (
                                scope == "knowledge" or await access.can_read(f)
                            ):
                                continue
                            attempts.setdefault(image_id, []).extend(
                                self._attempts(image_id, wanted[image_id], f)
                            )
                    referenced.update(i for i, a in attempts.items() if a)
                    await self._fetch(session, attempts, found, unavailable)
        except _ConfigError as e:
            await emit("Images tool misconfigured", done=True)
            return _final("config_error", str(e))

        # 3. Result, in the order of the request.
        images = [found[i] for i in wanted if i in found]
        rest = [i for i in wanted if i not in found]
        missing = [i for i in rest if i in referenced and i not in unavailable]
        unresolved = [i for i in rest if i not in referenced]
        down = [i for i in rest if i in unavailable]
        await emit(
            f"{len(images)} image(s) loaded"
            + (f", {len(rest)} unavailable" if rest else "")
            + f" ({time.monotonic() - started:.1f}s)",
            done=True,
        )
        from open_webui.utils.chat_id import is_saved_chat_id

        showable = is_saved_chat_id((__metadata__ or {}).get("chat_id"))
        return {
            "status": (
                "ok"
                if images and not rest and not invalid
                else "partial"
                if images
                else "temporarily_unavailable"
                if down
                else "not_found"
            ),
            "found": images,
            **{
                key: value
                for key, value in {
                    "missing": missing,
                    "unresolved": unresolved,
                    "temporarily_unavailable": down,
                    "invalid": invalid,
                    "skipped": skipped,
                }.items()
                if value
            },
            "instructions": _instructions(
                images, showable, missing, unresolved, down, skipped
            ),
        }

    # ------------------------------------------------------------------------------------------
    # Source documents
    # ------------------------------------------------------------------------------------------

    async def _search_knowledge(
        self, knowledge_ids: list[str], image_ids: list[str]
    ) -> dict[str, list[str]]:
        """The last resort: every file of the knowledge bases, within search_timeout_s."""
        scope = tuple(sorted(knowledge_ids))
        image_ids = [i for i in image_ids if (scope, i) not in self._not_referenced]
        if not scope or not image_ids:
            return {}
        log.info("MarkGate images: searching the knowledge bases for %s", image_ids)
        hits = await _search(
            [],
            knowledge_ids,
            image_ids,
            self.valves.max_documents,
            timeout_s=self.valves.search_timeout_s,
        )
        for image_id in image_ids:
            if not hits.get(image_id):
                self._not_referenced.add((scope, image_id))
        return hits

    def _attempts(self, image_id: str, ext: str | None, f: _FileRow) -> list[_Attempt]:
        """What to ask MarkGate for an image of a file: each sha256 candidate of the file, with
        the engine its header names, else every engine of the valve. The extension is the one the
        model gave (only names the engine accepts are sent), else the engine's usual ones."""
        header = _HEADER_RE.search(f.head)
        file_hash = str((f.meta or {}).get("file_hash") or "").lower()
        sources: list[tuple[str, str | None]] = []
        if header:
            sources.append((header["sha"], header["engine"].lower()))
        if _SHA256_RE.match(file_hash) and not (header and header["sha"] == file_hash):
            sources.append((file_hash, None))
        if self.valves.hash_priority == "owui":
            sources.reverse()

        ext = "jpg" if ext == "jpeg" else ext
        engines = [e.strip().lower() for e in self.valves.engines.split(",")]
        attempts = []
        for sha, engine in sources:
            for eng in [engine] if engine else [e for e in engines if e]:
                exts = _ENGINE_EXTENSIONS.get(eng, _DEFAULT_EXTENSIONS)
                if ext:
                    exts = tuple(e for e in exts if e == ext)
                if exts:
                    names = tuple(f"imgs/{image_id}.{e}" for e in exts)
                    attempts.append(_Attempt(sha, eng, names, f.filename or f.id))
        return attempts

    # ------------------------------------------------------------------------------------------
    # MarkGate
    # ------------------------------------------------------------------------------------------

    async def _fetch(
        self,
        session: aiohttp.ClientSession,
        attempts: dict[str, list[_Attempt]],
        found: dict[str, dict],
        unavailable: set[str],
    ) -> None:
        """Try the attempts of each image in order until MarkGate returns it, with one request
        per (sha256, engine) and round. Fills `found` and `unavailable`."""
        queues = {i: list(dict.fromkeys(a)) for i, a in attempts.items()}
        while True:
            groups: dict[tuple[str, str], dict[str, _Attempt]] = {}
            for image_id, queue in queues.items():
                while queue and image_id not in found and image_id not in unavailable:
                    attempt = queue.pop(0)
                    if (attempt.sha, attempt.engine, image_id) not in self._missing:
                        groups.setdefault((attempt.sha, attempt.engine), {})[
                            image_id
                        ] = attempt
                        break
            if not groups:
                return
            results = await asyncio.gather(
                *(
                    self._post_images(
                        session,
                        sha,
                        engine,
                        [n for a in group.values() for n in a.names],
                    )
                    for (sha, engine), group in groups.items()
                )
            )
            for ((sha, engine), group), images in zip(
                groups.items(), results, strict=True
            ):
                for image_id, attempt in group.items():
                    if images is None:
                        unavailable.add(image_id)
                    elif image_id in images:
                        name, data_uri = images[image_id]
                        found[image_id] = {
                            "id": name,
                            "document": attempt.document,
                            "image": data_uri,
                        }
                    else:
                        self._missing.add((sha, engine, image_id))

    async def _post_images(
        self, session: aiohttp.ClientSession, sha: str, engine: str, names: list[str]
    ) -> dict[str, tuple[str, str]] | None:
        """POST /images for one (sha256, engine): {image id: (name, data URI)}, or None when
        MarkGate or its cache is down. Raises _ConfigError when the API key is refused."""
        url = self.valves.markgate_base_url.rstrip("/") + "/images"
        try:
            async with session.post(
                url,
                json={"engine": engine, "source_sha256": sha, "names": names},
                headers={"Authorization": f"Bearer {self.valves.api_key}"},
                ssl=None if self.valves.verify_ssl else False,
            ) as resp:
                if resp.status in (401, 403):
                    log.error("MarkGate /images: API key refused (%s)", resp.status)
                    raise _ConfigError(
                        "MarkGate refused the API key of the images tool. Tell the user it is "
                        "misconfigured; do not call this tool again."
                    )
                # engine without image lookup: nothing to find there
                if resp.status == 422:
                    log.warning("MarkGate /images 422 for %s/%s", engine, sha)
                    return {}
                if resp.status != 200:
                    log.warning(
                        "MarkGate /images HTTP %s for %s/%s", resp.status, engine, sha
                    )
                    return None
                data = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            log.warning("MarkGate /images unreachable: %r", e)
            return None

        images: dict[str, tuple[str, str]] = {}
        for name, payload in (data.get("images") or {}).items():
            m = _IMAGE_ID_RE.match(name.lower())
            if m is None or not isinstance(payload, dict) or not payload.get("data"):
                continue
            try:
                base64.b64decode(payload["data"], validate=True)
            except ValueError:
                continue
            mime = payload.get("mime") or "image/jpeg"
            ext = m["ext"] or "jpg"
            images.setdefault(
                m["id"],
                (f"imgs/{m['id']}.{ext}", f"data:{mime};base64,{payload['data']}"),
            )
        return images


# ----------------------------------------------------------------------------------------------
# Scope of the conversation
# ----------------------------------------------------------------------------------------------


def _as_list(value: Any) -> list[str]:
    """The model may send a bare string for a list of one."""
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value or []]


def _scope(
    files: list | None, metadata: dict | None, model: dict | None
) -> tuple[list[str], list[str]]:
    """(file ids, knowledge base ids) of the conversation: attached files, folder knowledge,
    model knowledge."""
    file_ids: list[str] = []
    knowledge_ids: list[str] = []

    def collect(items: Any) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "file" or (kind is None and item.get("file")):
                file_id = item.get("id") or (item.get("file") or {}).get("id")
                if file_id:
                    file_ids.append(file_id)
            elif kind == "collection" and item.get("id") and not item.get("legacy"):
                knowledge_ids.append(item["id"])
            if isinstance(item.get("files"), list):
                collect(item["files"])

    metadata = metadata or {}
    collect(files)
    collect(metadata.get("files"))
    collect(metadata.get("folder_knowledge"))
    collect(((model or {}).get("info") or {}).get("meta", {}).get("knowledge"))
    return list(dict.fromkeys(file_ids)), list(dict.fromkeys(knowledge_ids))


def _message_file_ids(messages: list | None, image_ids: Any) -> list[str]:
    """UUIDs written in the messages that mention a requested image: file ids shown by tools such
    as query_knowledge_files in earlier turns (open-webui does not pass a tool the results of the
    current turn). UUIDs of other things match no file: harmless. Newest messages first: the
    files of the latest answers are the likeliest sources, and are kept when there are too many."""
    ids: list[str] = []
    for message in reversed(messages or []):
        text = _flatten(message)
        if any(i in text for i in image_ids):
            ids.extend(_UUID_RE.findall(text.lower()))
    return list(dict.fromkeys(ids))[:_MAX_MESSAGE_FILE_IDS]


def _flatten(value: Any) -> str:
    """All the text of a message (content as a string or parts, tool calls...)."""
    if isinstance(value, str):
        return "" if value.startswith("data:") else value  # skip inline images
    if isinstance(value, dict):
        return "\n".join(_flatten(v) for v in value.values())
    if isinstance(value, list):
        return "\n".join(_flatten(v) for v in value)
    return ""


class _Access:
    """A file named by the model is used only if it belongs to the conversation (attached, or in
    one of its knowledge bases) or the user may read it in open-webui (its own access rules)."""

    def __init__(self, attached: list[str], knowledge_ids: list[str], user: dict):
        self._attached, self._knowledge_ids, self._user = attached, knowledge_ids, user
        self._known: dict[str, bool] = {}

    async def can_read(self, f: _FileRow) -> bool:
        if f.id not in self._known:
            self._known[f.id] = await self._check(f)
            if not self._known[f.id]:
                log.warning("MarkGate images: file %s not readable by the user", f.id)
        return self._known[f.id]

    async def _check(self, f: _FileRow) -> bool:
        user_id = self._user.get("id")
        if (
            f.id in self._attached
            or (user_id and f.user_id == user_id)
            or self._user.get("role") == "admin"
        ):
            return True
        try:
            from open_webui.models.knowledge import Knowledges
            from open_webui.models.users import Users
            from open_webui.utils.access_control.files import has_access_to_file

            for knowledge_id in self._knowledge_ids:
                if await Knowledges.has_file(knowledge_id, f.id):
                    return True
            u = await Users.get_user_by_id(user_id) if user_id else None
            return bool(u) and await has_access_to_file(f.id, "read", u)
        except Exception as e:  # noqa: BLE001  # open-webui internals changed: refused
            log.warning("MarkGate images: access check failed for %s: %s", f.id, e)
            return False


# ----------------------------------------------------------------------------------------------
# open-webui's database (read-only). Targeted queries rather than open-webui's models: those load
# the whole text of every file they return (up to several MB each).
# ----------------------------------------------------------------------------------------------


async def _read_files(file_ids: set[str]) -> dict[str, _FileRow]:
    """Owner, name, meta and the first characters of the text of files, in one query."""
    if not file_ids:
        return {}
    try:
        from open_webui.internal.db import get_async_db_context
        from open_webui.models.files import File
        from sqlalchemy import func, select

        head = func.substr(File.data["content"].as_string(), 1, _HEADER_SCAN_CHARS)
        stmt = select(File.id, File.user_id, File.filename, File.meta, head).where(
            File.id.in_(file_ids)
        )
        async with get_async_db_context() as db:
            rows = (await db.execute(stmt)).all()
        return {r[0]: _FileRow(r[0], r[1], r[2], r[3], r[4] or "") for r in rows}
    except Exception as e:  # noqa: BLE001  # open-webui's schema changed: nothing found
        log.warning("MarkGate images: could not read files: %s", e)
        return {}


async def _search(
    file_ids: list[str],
    knowledge_ids: list[str],
    image_ids: list[str],
    limit: int,
    timeout_s: float | None = None,
) -> dict[str, list[str]]:
    """{image id: ids of the files in scope whose stored text references it}, in the order of
    `file_ids`, at most `limit` per image.

    The scope is selected first, behind an `OFFSET 0` fence, so that the text is decoded once per
    file in scope rather than once per condition on every file of the instance."""
    if not (file_ids or knowledge_ids):
        return {}
    try:
        from open_webui.internal.db import get_async_db_context
        from open_webui.models.files import File
        from open_webui.models.knowledge import KnowledgeFile
        from sqlalchemy import func, or_, select, text

        scope = []
        if file_ids:
            scope.append(File.id.in_(file_ids))
        if knowledge_ids:
            in_knowledge = KnowledgeFile.knowledge_id.in_(knowledge_ids)
            scope.append(File.id.in_(select(KnowledgeFile.file_id).where(in_knowledge)))
        async with get_async_db_context() as db:
            postgres = db.get_bind().dialect.name == "postgresql"
            position = func.strpos if postgres else func.instr
            files = (
                select(File.id, File.data["content"].as_string().label("content"))
                .where(or_(*scope))
                .offset(0)
                .subquery()
            )
            refs = [position(files.c.content, f"imgs/{i}.") > 0 for i in image_ids]
            stmt = select(files.c.id, *refs).where(or_(*refs))
            stmt = stmt.limit(limit * len(image_ids))
            if postgres and timeout_s:
                await db.execute(
                    text(f"SET LOCAL statement_timeout = {int(timeout_s * 1000)}")
                )
            rows = (await db.execute(stmt)).all()
    except Exception as e:  # noqa: BLE001  # timeout, or open-webui's schema changed
        log.warning("MarkGate images: file search failed: %s", str(e)[:300])
        return {}

    order = {f: n for n, f in enumerate(file_ids)}
    rows = sorted(rows, key=lambda row: order.get(row[0], len(order)))
    return {
        image_id: [row[0] for row in rows if row[n]][:limit]
        for n, image_id in enumerate(image_ids, start=1)
    }


# ----------------------------------------------------------------------------------------------
# What the model reads
# ----------------------------------------------------------------------------------------------


def _final(status: str, message: str, **extra: Any) -> dict:
    return {
        "status": status,
        "found": [],
        **{k: v for k, v in extra.items() if v},
        "instructions": message,
    }


def _instructions(
    found: list[dict],
    showable: bool,
    missing: list[str],
    unresolved: list[str],
    down: list[str],
    skipped: list[str],
) -> str:
    parts = []
    if found:
        parts.append(
            "The images are attached right after this result, in the order of `found`. Only you "
            "see them."
        )
        parts.append(
            "To show one to the user, if it is useful to them, write this in your answer, where "
            f"the image should appear: ![short caption]({found[0]['id']}) — with the `id` of the "
            "image, unchanged. Only images listed in `found` can be shown."
            if showable
            else "They cannot be shown to the user in a temporary chat: describe them."
        )
    if missing:
        parts.append(
            "`missing`: these images are no longer stored. This is final, do not request them "
            "again: rely on their caption in the document and tell the user they are unavailable."
        )
    if unresolved:
        parts.append(
            "`unresolved`: no document of this conversation references these images. Check the "
            "names and file_ids you copied; never invent one."
        )
    if down:
        parts.append(
            "`temporarily_unavailable`: the image storage does not answer. Do not retry in this "
            "answer; tell the user to ask again later."
        )
    if skipped:
        parts.append(
            "`skipped`: over the limit per call. Request them in another call only if needed."
        )
    return " ".join(parts)


class _Emitter:
    def __init__(self, emitter: Callable[[dict], Awaitable[None]] | None):
        self._emitter = emitter

    async def __call__(self, description: str, done: bool = False) -> None:
        if self._emitter is None:
            return
        try:
            await self._emitter(
                {"type": "status", "data": {"description": description, "done": done}}
            )
        except Exception as e:  # noqa: BLE001  # a status update never breaks the tool
            log.debug("MarkGate images: status not emitted: %s", e)
