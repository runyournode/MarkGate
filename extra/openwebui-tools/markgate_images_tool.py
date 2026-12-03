"""
title: MarkGate Images
author: runyournode
version: 0.1.0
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
# This tool finds, for each requested image id, which document of the conversation references it
# and which sha256/engine that document has — from the MarkGate header at the top of the stored
# Markdown ("<!-- markgate: source_sha256=... extraction_engine=... -->"), else from the
# MarkGate metadata open-webui stored on the document's chunks, else (non-text uploads) from the
# sha256 open-webui computed itself at upload (file.meta.file_hash). Ids are grouped per document, one
# POST /images per (sha256, engine), and the images are returned as data URIs: open-webui
# (>= 0.13.5, native function calling, model with Vision) hands them to the model right after the
# tool result.
#
# open-webui only ever talks to MarkGate (never to S3), and never re-reads uploaded files: a purged
# upload directory has no effect.
#
# Setup: Valves -> markgate_base_url + api_key (MarkGate's CLIENT_API_KEY_IMAGES). Enable the
# tool on the model; keep function calling "Native" (default) and the Vision capability on.

import asyncio
import base64
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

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


class _Doc(NamedTuple):
    name: str
    sha: str
    engine: str | None
    text: str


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
        engines: str = Field(
            default="foil,docling",
            description="Engines tried, in order, when a document's engine is unknown.",
        )
        max_images_per_call: int = Field(
            default=6, ge=1, le=50, description="Max images returned per call."
        )
        max_documents: int = Field(
            default=200,
            ge=1,
            description="Max conversation/knowledge documents scanned to locate images.",
        )
        timeout_s: float = Field(default=30.0, gt=0, description="HTTP timeout (s).")
        verify_ssl: bool = Field(
            default=True, description="Verify MarkGate's TLS certificate."
        )

    # (sha256, engine, image id) -> time it was reported missing. Class-level: the tool module is cached by
    # open-webui, so this survives across calls and stops the model from asking again in a loop.
    _missing_cache: dict[tuple[str, str, str], float] = {}

    def __init__(self):
        self.valves = self.Valves()

    async def get_document_images(
        self,
        image_ids: list[str],
        source_sha256: str = "",
        engine: str = "",
        __files__: list | None = None,
        __metadata__: dict | None = None,
        __model__: dict | None = None,
        __event_emitter__: Callable[[dict], Awaitable[None]] | None = None,
    ) -> dict:
        """
        Fetch images referenced in documents converted by MarkGate, so you can look at them.
        Documents converted by MarkGate reference their images as Markdown links like
        `![](imgs/6f715daebc26828f.jpg)`; the 16 hex characters are the image id.
        Call this ONLY when answering the user requires the visual content of such an image (a chart, diagram, photo, scanned table, figure...) and the surrounding text is not enough. Do not call it "just in case".
        Images from several documents can be requested in one call: the tool finds the right document for each image.
        The images you get are attached right after this tool's result, in the order of the `found` list.
        `missing`, `unresolved` and `invalid` are FINAL: those images are not available (no longer in MarkGate's cache, or not referenced by any document of this conversation). Never call the tool again for them: answer from the text and tell the user the image is unavailable (re-processing the source document makes it available again). If `retry` is false, do not call this tool again for these images in this answer (only `skipped` ids may be requested in a new call).
        :param image_ids: Image ids exactly as written in the Markdown links: the 16 hex characters, with or without the `imgs/` prefix and extension (e.g. "6f715daebc26828f" or "imgs/6f715daebc26828f.jpg"). Never invent an id. At most a few per call.
        :param source_sha256: Optional. Leave empty: the tool finds the source document itself. Only set it if you read it verbatim (64 hex characters) from a `source_sha256` attribute of a <source> tag or from a `<!-- markgate: source_sha256=... -->` header at the top of the document. Never guess it.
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

        # 2. Locate the documents that reference each id.
        await emit(f"Locating {len(ids)} image(s)…")
        docs = await self._conversation_documents(__files__, __metadata__, __model__)
        plans = {
            image_id: self._attempts(image_id, ext, sha, engine, docs)
            for image_id, ext in ids
        }
        unresolved = [i for i, attempts in plans.items() if not attempts]

        # 3. Query MarkGate, one request per (sha, engine), falling back to the next candidate
        #    document/engine for ids still missing.
        found: dict[str, dict] = {}
        missing: list[str] = []
        unavailable: list[str] = []
        pending = {i: list(a) for i, a in plans.items() if a}
        now = time.monotonic()
        self._expire_missing_cache(now)
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.valves.timeout_s)
            ) as session:
                while pending:
                    groups: dict[tuple[str, str], list[tuple[str, _Attempt]]] = {}
                    for image_id in list(pending):
                        attempt = self._next_attempt(image_id, pending)
                        if attempt is None:
                            missing.append(image_id)
                            del pending[image_id]
                            continue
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
                                del pending[image_id]
                            elif outcome == "unavailable":
                                unavailable.append(image_id)
                                del pending[image_id]
                            elif outcome == "ok":
                                self._missing_cache[
                                    (group_sha, attempt.engine, image_id)
                                ] = now
                            # "unsupported" or missing: next attempt on the next round
        except _FatalError as e:
            await emit(e.message, done=True)
            return _final(e.status, e.message)

        # 4. Result, in the requested order.
        ordered_found = [found[i] for i, _ in ids if i in found]
        missing = [i for i, _ in ids if i in missing]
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

    def _attempts(
        self,
        image_id: str,
        ext: str | None,
        sha: str,
        engine: str | None,
        docs: list[_Doc],
    ) -> list[_Attempt]:
        """Ordered (sha, engine, names) to try for one image id: the sha given by the model first,
        then each conversation document whose Markdown references the id, then documents whose
        text is unknown. Several documents may hold the same image (content-named): any works."""
        attempts: list[_Attempt] = []
        seen: set[tuple[str, str]] = set()

        def add(
            doc_sha: str, doc_engine: str | None, doc_ext: str | None, name: str | None
        ):
            for eng in self._engines(engine or doc_engine):
                if (doc_sha, eng) in seen:
                    continue
                exts = _ENGINE_EXTENSIONS.get(eng, _DEFAULT_EXTENSIONS)
                wanted = doc_ext or ext
                if wanted:
                    if wanted == "jpeg":
                        wanted = "jpg"
                    if wanted not in exts:
                        continue
                    exts = (wanted,)
                seen.add((doc_sha, eng))
                attempts.append(
                    _Attempt(
                        doc_sha, eng, tuple(f"imgs/{image_id}.{e}" for e in exts), name
                    )
                )

        if sha:
            doc = next((d for d in docs if d.sha == sha), None)
            add(
                sha,
                doc.engine if doc else None,
                _ext_in(doc.text, image_id) if doc else None,
                doc.name if doc else None,
            )
        for doc in docs:
            if doc.text and image_id in doc.text:
                add(doc.sha, doc.engine, _ext_in(doc.text, image_id), doc.name)
        for doc in docs:
            if not doc.text:
                add(doc.sha, doc.engine, None, doc.name)
        return attempts

    def _next_attempt(
        self, image_id: str, pending: dict[str, list[_Attempt]]
    ) -> _Attempt | None:
        """Pop the next attempt not already known to miss this image."""
        attempts = pending[image_id]
        while attempts:
            attempt = attempts.pop(0)
            if (attempt.sha, attempt.engine, image_id) not in self._missing_cache:
                return attempt
        return None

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
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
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

    # ------------------------------------------------------------------------------------------
    # Conversation documents (read-only, open-webui database and vector DB; never uploads or S3)
    # ------------------------------------------------------------------------------------------

    async def _conversation_documents(
        self, files: list | None, metadata: dict | None, model: dict | None
    ) -> list[_Doc]:
        try:
            from open_webui.models.files import Files
        except Exception as e:  # not running inside open-webui
            log.warning("open-webui Files model unavailable: %s", e)
            return []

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

        file_models: dict[str, Any] = {}
        if knowledge_ids:
            try:
                from open_webui.models.knowledge import Knowledges

                for knowledge_id in dict.fromkeys(knowledge_ids):
                    for f in await Knowledges.get_files_by_id(knowledge_id) or []:
                        file_models.setdefault(f.id, f)
            except Exception as e:
                log.warning("Knowledge files unavailable: %s", e)

        docs: list[_Doc] = []
        for file_id in dict.fromkeys([*file_ids, *file_models]):
            if len(docs) >= self.valves.max_documents:
                break
            try:
                f = file_models.get(file_id) or await Files.get_file_by_id(file_id)
            except Exception as e:
                log.warning("File %s unavailable: %s", file_id, e)
                continue
            if f is None:
                continue
            doc = await self._document(f)
            if doc is not None:
                docs.append(doc)
        return docs

    async def _document(self, f: Any) -> _Doc | None:
        """sha/engine of one open-webui file, first found of:

        1. the MarkGate header of its stored Markdown;
        2. the MarkGate metadata on its vector-DB chunks (lost when open-webui re-indexes from the
           stored text: content edited in the UI, or a knowledge re-index whose re-extraction
           failed);
        3. the sha256 open-webui computed itself at upload (`file.meta.file_hash`), engine unknown
           (the valve engines are tried). Only for non-text files: a text upload may be a
           re-ingested MarkGate export, whose own hash is not the source document's.

        None if none applies (not converted by MarkGate, or nothing left to identify it)."""
        text = ((getattr(f, "data", None) or {}).get("content")) or ""
        name = getattr(f, "filename", None) or getattr(f, "id", "?")
        m = _HEADER_RE.search(text[:_HEADER_SCAN_CHARS])
        if m:
            return _Doc(name, m["sha"], m["engine"].lower(), text)
        meta = await _chunk_metadata(f.id)
        sha = str(meta.get("source_sha256") or "").lower()
        if _SHA256_RE.match(sha):
            engine = str(meta.get("extraction_engine") or "").lower() or None
            return _Doc(name, sha, engine, text)
        file_meta = getattr(f, "meta", None) or {}
        file_hash = str(file_meta.get("file_hash") or "").lower()
        content_type = str(file_meta.get("content_type") or "").lower()
        if _SHA256_RE.match(file_hash) and not content_type.startswith("text/"):
            return _Doc(name, file_hash, None, text)
        return None


async def _chunk_metadata(file_id: str) -> dict:
    try:
        from open_webui.retrieval.vector import factory

        client = (
            factory.get_vector_db_client()
            if hasattr(factory, "get_vector_db_client")
            else factory.VECTOR_DB_CLIENT
        )
        result = await asyncio.to_thread(
            client.query,
            collection_name=f"file-{file_id}",
            filter={"file_id": file_id},
            limit=1,
        )
        if result and result.metadatas and result.metadatas[0]:
            return dict(result.metadatas[0][0] or {})
    except Exception as e:
        log.debug("No chunk metadata for file %s: %s", file_id, e)
    return {}


def _ext_in(text: str, image_id: str) -> str | None:
    m = re.search(rf"imgs/{image_id}\.([a-z0-9]{{2,5}})", text) if text else None
    return m.group(1) if m else None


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
        except Exception:
            pass
