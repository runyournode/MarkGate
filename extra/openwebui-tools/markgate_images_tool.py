"""
title: MarkGate Images
author: runyournode
version: 0.4.0
license: Apache-2.0
required_open_webui_version: 0.13.5
description: Lets a vision model look at the images referenced in documents converted by MarkGate (imgs/<id>.<ext> links), fetched from MarkGate's cache through POST /images.
"""

# How it works
# ------------
# MarkGate converts documents to Markdown and names their images after their content:
# "imgs/<first 16 hex of sha256(image)>.<ext>". POST /images serves them back from MarkGate's
# cache given the source document's sha256 and the backend ("engine") that produced them.
#
# The model passes the image ids as written in the links (with their extension) and the
# open-webui id of the file it read them in (`file_id`: every built-in tool that shows document
# text gives it: query_knowledge_files, view_file, grep_knowledge_files). For each image the tool
# tries, in order, until MarkGate returns it:
#   1. the sha256 the model gave (`source_sha256`), if any;
#   2. the file named by `file_id`, if the user may read it: its sha256 candidates, in the order
#      of the `hash_priority` valve:
#        - "markgate": the MarkGate header at the top of its stored Markdown
#          ("<!-- markgate: source_sha256=... extraction_engine=... -->"), exact when present;
#        - "owui": the sha256 open-webui computed at upload (file.meta.file_hash): right for a
#          document converted by MarkGate at upload, wrong for an uploaded MarkGate export (.md);
#   3. no usable file_id, or MarkGate has nothing for it: a search for the files whose text
#      references the image, first among the conversation's own files (attached ones, and those
#      whose id appears in the messages: results of tools called in earlier turns; those of the
#      current turn are not passed to tools), then among all the files of its knowledge bases
#      (folder and model). The database checks the texts and returns only file ids; the hits are
#      resolved one at a time as above.
# Each step is only computed if the previous ones failed. Requests are grouped per
# (sha256, engine): one POST /images each. The images are returned as data URIs: open-webui
# (>= 0.13.5, native function calling, model with Vision) hands them to the model right after the
# tool result.
#
# The sha256 is read from open-webui's database (file row), never recomputed: the uploaded file
# itself is never read, so a purged upload storage has no effect. open-webui only ever talks to
# MarkGate (never to S3).
#
# Setup: Valves -> markgate_base_url + api_key (MarkGate's CLIENT_API_KEY_IMAGES). Enable the
# tool on the model; keep function calling "Native" (default) and the Vision capability on.

import asyncio
import base64
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar, Literal, NamedTuple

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
_HEADER_SCAN_CHARS = 4096

# Image extensions each MarkGate engine accepts in POST /images (a single invalid name fails the
# whole request with 422, so only valid names are ever sent). Most likely extension first.
_ENGINE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "foil": ("jpg",),
    "docling": ("png", "jpg"),
}
_DEFAULT_EXTENSIONS = ("jpg", "png")

_MISSING_TTL_S = 600.0
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MAX_MESSAGE_FILE_IDS = 100


class _Source(NamedTuple):
    """A candidate source document: its sha256, engine if known, open-webui file name."""

    sha: str
    engine: str | None
    document: str | None


class _File(NamedTuple):
    """An open-webui file to resolve into _Source's when its turn comes."""

    id: str
    check_access: bool


class _Search(NamedTuple):
    """Marker: search files for the image when its turn comes: "conversation" (attached files,
    file ids seen in the messages) or "knowledge" (every file of the knowledge bases)."""

    scope: str


class _FileRow(NamedTuple):
    """What the tool reads of an open-webui file: never its whole text."""

    id: str
    user_id: str | None
    filename: str | None
    meta: dict | None
    head: str  # first _HEADER_SCAN_CHARS characters of the stored Markdown


class _Attempt(NamedTuple):
    sha: str
    engine: str
    names: tuple[str, ...]
    document: str | None


class _FatalError(Exception):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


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
            default=6, ge=1, le=50, description="Max images returned per call."
        )
        max_documents: int = Field(
            default=20,
            ge=1,
            description="Last-resort search (no usable file_id): max files referencing an image "
            "kept as candidates; they are resolved one at a time, only while MarkGate misses.",
        )
        timeout_s: float = Field(default=30.0, gt=0, description="HTTP timeout (s).")
        verify_ssl: bool = Field(
            default=True, description="Verify MarkGate's TLS certificate."
        )

    # (sha256, engine, image id) -> time it was reported missing. Class-level: the tool module is cached by
    # open-webui, so this survives across calls and stops the model from asking again in a loop.
    _missing_cache: ClassVar[dict[tuple[str, str, str], float]] = {}

    def __init__(self):
        self.valves = self.Valves()

    async def get_document_images(
        self,
        image_ids: list[str],
        file_id: str = "",
        source_sha256: str = "",
        engine: str = "",
        __user__: dict | None = None,
        __files__: list | None = None,
        __metadata__: dict | None = None,
        __model__: dict | None = None,
        __messages__: list | None = None,
        __event_emitter__: Callable[[dict], Awaitable[None]] | None = None,
    ) -> dict:
        """
        Fetch images referenced in documents converted by MarkGate, so you can look at them.
        Documents converted by MarkGate reference their images as Markdown links like
        `![](imgs/6f715daebc26828f.jpg)`; the 16 hex characters are the image id.
        Call this ONLY when answering the user requires the visual content of such an image (a chart, diagram, photo, scanned table, figure...) and the surrounding text is not enough. Do not call it "just in case".
        Always pass `file_id`: the id of the file in which you read the image links (images from several files: one call per file).
        The images you get are attached right after this tool's result, in the order of the `found` list.
        `missing`, `unresolved` and `invalid` are FINAL: those images are not available (no longer in MarkGate's cache, or not referenced by any document of this conversation). Never call the tool again for them: answer from the text and tell the user the image is unavailable (re-processing the source document makes it available again). If `retry` is false, do not call this tool again for these images in this answer (only `skipped` ids may be requested in a new call).
        :param image_ids: Image file names exactly as written in the Markdown links, with their extension: "<id>.<ext>" or "imgs/<id>.<ext>" (e.g. "imgs/6f715daebc26828f.jpg"). Never invent an id. At most a few per call.
        :param file_id: The open-webui id (a UUID) of the file whose text contains the `imgs/<id>` links, copied verbatim from the tool result you read them in: the `file_id` field of query_knowledge_files results, the `id` field of view_file, or the first column of grep_knowledge_files lines. Leave it empty only if you do not have it.
        :param source_sha256: Optional. Leave empty. Only set it if you read it verbatim (64 hex characters) from a `source_sha256` attribute of a <source> tag or from a `<!-- markgate: source_sha256=... -->` header at the top of the document. Never guess it.
        :param engine: Optional. Leave empty unless you read it verbatim as `extraction_engine` next to the sha256 (e.g. "foil", "docling").
        """
        started = time.monotonic()
        emit = _Emitter(__event_emitter__)

        if not self.valves.api_key or not self.valves.markgate_base_url:
            return _final(
                "config_error",
                "The MarkGate images tool is not configured (Valves: markgate_base_url, api_key). "
                "Tell the user; do not call this tool again.",
            )

        # 1. Normalize the requested ids.
        ids: list[tuple[str, str | None]] = []
        invalid: list[str] = []
        for raw in image_ids or []:
            m = _IMAGE_ID_RE.match(str(raw).strip().lower())
            if m is None:
                invalid.append(str(raw))
            elif m["id"] not in [i for i, _ in ids]:
                ids.append((m["id"], m["ext"]))
        limit = self.valves.max_images_per_call
        skipped = [i for i, _ in ids[limit:]]
        ids = ids[:limit]
        if not ids:
            return _final(
                "invalid",
                "No valid image id given. An image id is the 16 hex characters of an "
                "`imgs/<id>.<ext>` link written in the document. Do not call again without one.",
                invalid=invalid,
            )

        sha = (source_sha256 or "").strip().lower()
        if sha and not _SHA256_RE.match(sha):
            return _final(
                "invalid_sha",
                "source_sha256 must be 64 hex characters read verbatim from the document; it is "
                "optional: call again with it left empty to let the tool find the document.",
            )
        engine = (engine or "").strip().lower() or None

        # 2. Per image, a queue of candidates, resolved lazily (only when the previous ones
        #    missed): the sha the model gave, the file it named, then the last-resort search.
        await emit(f"Locating {len(ids)} image(s)…")
        wanted = [i for i, _ in ids]
        resolver = _Resolver(
            self.valves,
            _scope(__files__, __metadata__, __model__),
            _message_file_ids(__messages__, wanted),
            __user__ or {},
            wanted,
        )
        head: list[Any] = []
        if sha:
            head.append(_Source(sha, engine, None))
        file_id = (file_id or "").strip()
        if file_id:
            head.append(_File(file_id, True))
        head += [_Search("conversation"), _Search("knowledge")]
        queues = {i: list(head) for i, _ in ids}
        exts = dict(ids)
        seen: dict[str, set[tuple[str, str]]] = {i: set() for i, _ in ids}
        attempted: set[str] = set()

        # 3. Query MarkGate, one request per (sha, engine) per round; ids still missing move on
        #    to their next candidate.
        found: dict[str, dict] = {}
        missing: list[str] = []
        unresolved: list[str] = []
        unavailable: list[str] = []
        pending = [i for i, _ in ids]
        now = time.monotonic()
        self._expire_missing_cache(now)
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.valves.timeout_s)
            ) as session:
                while pending:
                    groups: dict[tuple[str, str], list[tuple[str, _Attempt]]] = {}
                    for image_id in list(pending):
                        attempt = await self._next_attempt(
                            image_id,
                            exts[image_id],
                            engine,
                            queues[image_id],
                            seen[image_id],
                            resolver,
                            attempted,
                        )
                        if attempt is None:
                            (missing if image_id in attempted else unresolved).append(
                                image_id
                            )
                            pending.remove(image_id)
                            continue
                        attempted.add(image_id)
                        groups.setdefault((attempt.sha, attempt.engine), []).append(
                            (image_id, attempt)
                        )
                    if not groups:
                        break
                    await emit(
                        f"Fetching {sum(len(g) for g in groups.values())} image(s) from MarkGate…"
                    )
                    results = await asyncio.gather(
                        *(
                            self._post_images(session, group_sha, group_engine, entries)
                            for (group_sha, group_engine), entries in groups.items()
                        )
                    )
                    for ((group_sha, _), entries), result in zip(
                        groups.items(), results
                    ):
                        outcome, payload = result
                        for image_id, attempt in entries:
                            if outcome == "ok" and image_id in payload:
                                found[image_id] = {
                                    "id": image_id,
                                    "source_sha256": group_sha,
                                    "document": attempt.document,
                                    **payload[image_id],
                                }
                                pending.remove(image_id)
                            elif outcome == "unavailable":
                                unavailable.append(image_id)
                                pending.remove(image_id)
                            elif outcome == "ok":
                                self._missing_cache[
                                    (group_sha, attempt.engine, image_id)
                                ] = now
                            # "unsupported" or missing: next candidate on the next round
        except _FatalError as e:
            await emit(e.message, done=True)
            return _final(e.status, e.message)

        # 4. Result, in the requested order.
        ordered_found = [found[i] for i, _ in ids if i in found]
        missing = [i for i, _ in ids if i in missing]
        unresolved = [i for i, _ in ids if i in unresolved]
        status = (
            "ok"
            if len(ordered_found) == len(ids) and not invalid
            else "partial"
            if ordered_found
            else "cache_unavailable"
            if unavailable
            else "not_found"
        )
        await emit(
            f"{len(ordered_found)} image(s) retrieved"
            + (
                f", {len(ids) - len(ordered_found)} unavailable"
                if len(ordered_found) < len(ids)
                else ""
            )
            + f" ({time.monotonic() - started:.1f}s)",
            done=True,
        )
        return {
            "status": status,
            "retry": bool(skipped),
            "found": [
                {
                    "id": f["id"],
                    "document": f["document"],
                    "source_sha256": f["source_sha256"],
                    "mime": f["mime"],
                    "image": f["image"],
                }
                for f in ordered_found
            ],
            "missing": missing,
            "unresolved": unresolved,
            "unavailable": unavailable,
            "invalid": invalid,
            "skipped": skipped,
            "instructions": _instructions(
                ordered_found, missing, unresolved, unavailable, skipped
            ),
        }

    # ------------------------------------------------------------------------------------------
    # Attempts
    # ------------------------------------------------------------------------------------------

    def _engines(self, engine: str | None) -> list[str]:
        if engine:
            return [engine]
        return [e.strip().lower() for e in self.valves.engines.split(",") if e.strip()]

    async def _next_attempt(
        self,
        image_id: str,
        ext: str | None,
        engine: str | None,
        queue: list[Any],
        seen: set[tuple[str, str]],
        resolver: "_Resolver",
        attempted: set[str],
    ) -> _Attempt | None:
        """Pop the next attempt for one image, resolving candidates (file, search) only when
        their turn comes. Skips (sha, engine) already tried for this image or known to miss it;
        a skip for a known miss counts as an attempt (the image is then `missing`, not
        `unresolved`)."""
        while queue:
            item = queue.pop(0)
            if isinstance(item, _Attempt):
                if (item.sha, item.engine, image_id) not in self._missing_cache:
                    return item
                attempted.add(image_id)
            elif isinstance(item, _Source):
                queue[:0] = self._expand(image_id, ext, engine, item, seen)
            elif isinstance(item, _File):
                queue[:0] = await resolver.file_sources(item)
            elif isinstance(item, _Search):
                queue[:0] = await resolver.search(item.scope, image_id)
        return None

    def _expand(
        self,
        image_id: str,
        ext: str | None,
        engine: str | None,
        source: _Source,
        seen: set[tuple[str, str]],
    ) -> list[_Attempt]:
        """One attempt per engine for a source: the engine given by the model, else the one the
        source names, else the valve engines. The extension is the one the model gave (only names
        the engine accepts are sent), else the engine's usual extensions."""
        if ext == "jpeg":
            ext = "jpg"
        attempts = []
        for eng in self._engines(engine or source.engine):
            if (source.sha, eng) in seen:
                continue
            exts = _ENGINE_EXTENSIONS.get(eng, _DEFAULT_EXTENSIONS)
            if ext:
                if ext not in exts:
                    continue
                exts = (ext,)
            seen.add((source.sha, eng))
            attempts.append(
                _Attempt(
                    source.sha,
                    eng,
                    tuple(f"imgs/{image_id}.{e}" for e in exts),
                    source.document,
                )
            )
        return attempts

    def _expire_missing_cache(self, now: float) -> None:
        for key, at in list(self._missing_cache.items()):
            if now - at > _MISSING_TTL_S:
                self._missing_cache.pop(key, None)

    # ------------------------------------------------------------------------------------------
    # MarkGate
    # ------------------------------------------------------------------------------------------

    async def _post_images(
        self,
        session: aiohttp.ClientSession,
        sha: str,
        engine: str,
        entries: list[tuple[str, _Attempt]],
    ) -> tuple[str, dict[str, dict]]:
        """POST /images for one (sha, engine). Returns ("ok", {id: {mime, image}}),
        ("unsupported", {}) or ("unavailable", {}); raises _FatalError on auth errors."""
        names = list(dict.fromkeys(n for _, a in entries for n in a.names))
        url = self.valves.markgate_base_url.rstrip("/") + "/images"
        try:
            async with session.post(
                url,
                json={"engine": engine, "source_sha256": sha, "names": names},
                headers={"Authorization": f"Bearer {self.valves.api_key}"},
                ssl=None if self.valves.verify_ssl else False,
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                elif resp.status in (401, 403):
                    raise _FatalError(
                        "config_error",
                        "MarkGate rejected the images API key. Tell the user the MarkGate images "
                        "tool is misconfigured; do not call this tool again.",
                    )
                elif resp.status == 422:
                    detail = await resp.text()
                    if "does not support" in detail:
                        return "unsupported", {}
                    log.warning(
                        "MarkGate /images 422 for %s/%s: %s", engine, sha, detail[:300]
                    )
                    return "unsupported", {}
                else:
                    log.warning(
                        "MarkGate /images HTTP %s for %s/%s", resp.status, engine, sha
                    )
                    return "unavailable", {}
        except _FatalError:
            raise
        except (TimeoutError, aiohttp.ClientError) as e:
            log.warning("MarkGate /images unreachable: %s", e)
            return "unavailable", {}

        out: dict[str, dict] = {}
        for name, payload in (data.get("images") or {}).items():
            m = _IMAGE_ID_RE.match(name.lower())
            if m is None or not isinstance(payload, dict) or not payload.get("data"):
                continue
            mime = payload.get("mime") or "image/jpeg"
            try:
                base64.b64decode(payload["data"], validate=True)
            except ValueError:
                continue
            out.setdefault(
                m["id"],
                {"mime": mime, "image": f"data:{mime};base64,{payload['data']}"},
            )
        return "ok", out


# ----------------------------------------------------------------------------------------------
# Candidate sources (read-only: open-webui's database through its models; never uploads or S3)
# ----------------------------------------------------------------------------------------------


class _Resolver:
    """Resolves the candidates of one call lazily, each at most once (shared by its images)."""

    def __init__(
        self,
        valves: Any,
        scope: tuple[list[str], list[str]],
        message_file_ids: list[str],
        user: dict,
        image_ids: list[str],
    ):
        self._valves = valves
        self._file_ids, self._knowledge_ids = scope
        self._message_file_ids = message_file_ids
        self._user = user
        self._image_ids = image_ids
        self._files: dict[str, list[_Source]] = {}
        self._hits: dict[str, dict[str, list[str]]] = {}

    async def file_sources(self, item: _File) -> list[_Source]:
        if item.id not in self._files:
            self._files[item.id] = await self._file_sources(item)
        return list(self._files[item.id])

    async def _file_sources(self, item: _File) -> list[_Source]:
        """sha256 candidates of one open-webui file, in the valve's priority order: one read of
        its row by primary key (owner, meta, start of the text)."""
        try:
            f = await _read_file(item.id)
        except Exception as e:  # noqa: BLE001  # unreadable file: no images from it
            log.warning("MarkGate images: file %s unavailable: %s", item.id, e)
            return []
        if f is None:
            log.info("MarkGate images: no file %r", item.id)
            return []
        if item.check_access and not await _can_read(
            f, self._file_ids, self._knowledge_ids, self._user
        ):
            log.warning("MarkGate images: file %s not readable by the user", item.id)
            return []

        name = f.filename or f.id
        sources: dict[str, _Source] = {}
        m = _HEADER_RE.search(f.head)
        if m:
            sources["markgate"] = _Source(m["sha"], m["engine"].lower(), name)
        file_hash = str((f.meta or {}).get("file_hash") or "").lower()
        if _SHA256_RE.match(file_hash):
            same = "markgate" in sources and sources["markgate"].sha == file_hash
            if not same:  # same sha: keep the header's, which names the engine
                sources["owui"] = _Source(file_hash, None, name)
        order = (
            ("owui", "markgate")
            if self._valves.hash_priority == "owui"
            else ("markgate", "owui")
        )
        return [sources[k] for k in order if k in sources]

    async def search(self, scope: str, image_id: str) -> list[_File]:
        """Files of `scope` whose text references the image, as candidates. One search per scope
        for all the images of the call, run only if some image gets this far.

        - "conversation": the attached files and the file ids seen in the messages; those come
          from tool results the user saw, their access is checked when resolved;
        - "knowledge": every file of the conversation's knowledge bases (folder, model)."""
        if scope not in self._hits:
            if scope == "conversation":
                file_ids = list(
                    dict.fromkeys([*self._file_ids, *self._message_file_ids])
                )
                knowledge_ids: list[str] = []
            else:
                file_ids, knowledge_ids = [], self._knowledge_ids
            self._hits[scope] = await _search(
                file_ids, knowledge_ids, self._image_ids, self._valves.max_documents
            )
        checked = scope == "conversation"
        return [
            _File(f, checked and f not in self._file_ids)
            for f in self._hits[scope].get(image_id, [])
        ]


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


def _message_file_ids(messages: list | None, image_ids: list[str]) -> list[str]:
    """UUIDs written in the messages (file ids shown by tools such as query_knowledge_files,
    view_file, grep_knowledge_files in earlier turns), those of messages that mention a
    requested image first. Other UUIDs (chats, knowledge bases...) match no file: harmless."""
    first: list[str] = []
    rest: list[str] = []
    for message in messages or []:
        text = _flatten(message)
        found = _UUID_RE.findall(text.lower())
        (first if any(i in text for i in image_ids) else rest).extend(found)
    ids = list(dict.fromkeys([*first, *rest]))[:_MAX_MESSAGE_FILE_IDS]
    log.debug(
        "MarkGate images: %d messages, %d uuid(s), %d in messages mentioning the image(s)",
        len(messages or []),
        len(ids),
        len(dict.fromkeys(first)),
    )
    return ids


def _flatten(value: Any) -> str:
    """All the text of a message (content as a string or parts, tool calls...)."""
    if isinstance(value, str):
        return "" if value.startswith("data:") else value  # skip inline images
    if isinstance(value, dict):
        return "\n".join(_flatten(v) for v in value.values())
    if isinstance(value, list):
        return "\n".join(_flatten(v) for v in value)
    return ""


async def _read_file(file_id: str) -> _FileRow | None:
    """Owner, name, meta and the first characters of the text of one file. A targeted query:
    open-webui's Files.get_file_by_id would load the whole text (up to several MB) for a
    header that sits at the top. Falls back to it if the query fails (schema changed)."""
    try:
        from open_webui.internal.db import get_async_db_context
        from open_webui.models.files import File
        from sqlalchemy import func, select

        stmt = select(
            File.id,
            File.user_id,
            File.filename,
            File.meta,
            func.substr(File.data["content"].as_string(), 1, _HEADER_SCAN_CHARS),
        ).where(File.id == file_id)
        async with get_async_db_context() as db:
            row = (await db.execute(stmt)).first()
        return _FileRow(row[0], row[1], row[2], row[3], row[4] or "") if row else None
    except Exception as e:  # noqa: BLE001  # targeted read failed: full read
        log.warning("MarkGate images: targeted file read failed (%s), full read", e)
    from open_webui.models.files import Files

    f = await Files.get_file_by_id(file_id)
    if f is None:
        return None
    text = ((f.data or {}).get("content")) or ""
    return _FileRow(f.id, f.user_id, f.filename, f.meta, text[:_HEADER_SCAN_CHARS])


async def _search(
    file_ids: list[str], knowledge_ids: list[str], image_ids: list[str], limit: int
) -> dict[str, list[str]]:
    if not (file_ids or knowledge_ids):
        return {}
    try:
        return await _search_sql(file_ids, knowledge_ids, image_ids, limit)
    except Exception as e:  # noqa: BLE001  # not PostgreSQL, or open-webui's schema changed
        log.warning("MarkGate images: SQL search failed (%s), scanning", e)
    try:
        return await _search_scan(file_ids, knowledge_ids, image_ids, limit)
    except Exception as e:  # noqa: BLE001  # not running inside open-webui
        log.warning("MarkGate images: files unavailable: %s", e)
        return {}


async def _can_read(
    f: Any, file_ids: list[str], knowledge_ids: list[str], user: dict
) -> bool:
    """A file named by the model is used only if it belongs to the conversation (attached, or in
    one of its knowledge bases) or the user may read it in open-webui (its own access rules)."""
    user_id = user.get("id")
    if (
        f.id in file_ids
        or (user_id and f.user_id == user_id)
        or user.get("role") == "admin"
    ):
        return True
    try:
        from open_webui.models.knowledge import Knowledges

        for knowledge_id in knowledge_ids:
            if await Knowledges.has_file(knowledge_id, f.id):
                return True
    except Exception as e:  # noqa: BLE001  # membership unknown: access check next
        log.debug("Knowledge membership check failed: %s", e)
    try:
        from open_webui.models.users import Users
        from open_webui.utils.access_control.files import has_access_to_file

        u = await Users.get_user_by_id(user_id) if user_id else None
        return bool(u) and await has_access_to_file(f.id, "read", u)
    except Exception as e:  # noqa: BLE001  # access unknown: refused
        log.debug("Access check failed for file %s: %s", f.id, e)
        return False


async def _search_sql(
    file_ids: list[str], knowledge_ids: list[str], image_ids: list[str], limit: int
) -> dict[str, list[str]]:
    """{image id: ids of the files in scope whose stored text references it}, attached files
    first, at most `limit` per image. Done in PostgreSQL rather than through open-webui's models:
    those would load every text of the knowledge bases into open-webui (tens of MB, CPU and
    event loop); here only file ids come back.

    The scope is selected first, behind an `OFFSET 0` fence, so that `data->>'content'` is decoded
    once per file in scope rather than once per condition on every file of the instance."""
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.files import File
    from open_webui.models.knowledge import KnowledgeFile
    from sqlalchemy import case, func, or_, select

    scope = []
    if file_ids:
        scope.append(File.id.in_(file_ids))
    if knowledge_ids:
        scope.append(
            File.id.in_(
                select(KnowledgeFile.file_id).where(
                    KnowledgeFile.knowledge_id.in_(knowledge_ids)
                )
            )
        )
    files = (
        select(
            File.id.label("id"),
            File.data["content"].as_string().label("content"),
        )
        .where(or_(*scope))
        .offset(0)
        .subquery()
    )
    refs = [func.strpos(files.c.content, i) > 0 for i in image_ids]
    stmt = select(files.c.id, *refs).where(or_(*refs)).limit(limit * len(image_ids))
    if file_ids:
        stmt = stmt.order_by(case((files.c.id.in_(file_ids), 0), else_=1))
    async with get_async_db_context() as db:
        if db.get_bind().dialect.name != "postgresql":
            raise RuntimeError("not PostgreSQL")
        rows = (await db.execute(stmt)).all()

    hits: dict[str, list[str]] = {i: [] for i in image_ids}
    for row in rows:
        for image_id, hit in zip(image_ids, row[1:]):
            if hit and len(hits[image_id]) < limit:
                hits[image_id].append(row[0])
    return hits


async def _search_scan(
    file_ids: list[str], knowledge_ids: list[str], image_ids: list[str], limit: int
) -> dict[str, list[str]]:
    """Same as _search_sql through open-webui's models: fallback for another database or if the
    query no longer matches open-webui's schema. Loads every file of the knowledge bases (CPU,
    RAM); the text scan runs in a thread so it does not block the event loop."""
    from open_webui.models.files import Files
    from open_webui.models.knowledge import Knowledges

    models: dict[str, Any] = {}
    for file_id in file_ids:
        f = await Files.get_file_by_id(file_id)
        if f is not None:
            models.setdefault(f.id, f)
    for knowledge_id in knowledge_ids:
        for f in await Knowledges.get_files_by_id(knowledge_id) or []:
            models.setdefault(f.id, f)

    def scan() -> dict[str, list[str]]:
        hits: dict[str, list[str]] = {i: [] for i in image_ids}
        for f in models.values():
            text = ((f.data or {}).get("content")) or ""
            for image_id in image_ids:
                if image_id in text and len(hits[image_id]) < limit:
                    hits[image_id].append(f.id)
        return hits

    return await asyncio.to_thread(scan)


def _final(status: str, message: str, **extra: Any) -> dict:
    return {
        "status": status,
        "retry": False,
        "found": [],
        **extra,
        "instructions": message,
    }


def _instructions(
    found: list, missing: list, unresolved: list, unavailable: list, skipped: list
) -> str:
    parts = []
    if found:
        parts.append(
            f"{len(found)} image(s) attached after this result, in the order of `found`: "
            "look at them to answer."
        )
    if missing:
        parts.append(
            "`missing` images are no longer in MarkGate's cache: this is final, do not request "
            "them again; answer from the text and tell the user the image is unavailable (it "
            "comes back if the source document is re-processed)."
        )
    if unresolved:
        parts.append(
            "`unresolved` ids are not referenced by any MarkGate document of this conversation: "
            "check the id against the `imgs/<id>` links of the document; never invent ids."
        )
    if unavailable:
        parts.append(
            "MarkGate's image cache is temporarily unavailable for `unavailable` images: do not "
            "retry in this answer, tell the user."
        )
    if skipped:
        parts.append(
            "`skipped` ids exceeded the per-call limit; request them in a later call only if needed."
        )
    return " ".join(parts) or "Nothing to return."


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
