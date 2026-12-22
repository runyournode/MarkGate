"""
title: MarkGate Images
author: runyournode
version: 0.2.1
license: Apache-2.0
required_open_webui_version: 0.14.0
description: Completes the MarkGate Images tool: turns the ![caption](imgs/<id>.jpg) links the model writes into links of the files Open WebUI stored, while the answer is streamed; names these files so the purge can find them; replaces images that are no longer stored by a note, instead of letting the provider reject the whole request.
"""

# What it does (it never gives an image to the model: the tool does)
# ------------------------------------------------------------------
# 1. Links. The get_document_images tool returns images that Open WebUI stores as files right
#    after the tool returns, and tells the model to write ![caption](imgs/<id>.<ext>) to show one.
#    The `stream` hook holds such a link back while it is being written, and emits it with the
#    address of the file: the user sees the image during the generation, and it stays if they stop
#    it. `outlet` does the same for answers that were not streamed.
#    Only images loaded by the tool in this chat can be shown; another imgs/<id> link becomes a
#    short note. A badly written link (/api/v1/files/<id>.jpg...) is repaired when it contains the
#    id of an image loaded in this chat. Any other text goes through unchanged: other images,
#    other links, code.
#    The other way round, the `request` hook gives the model its earlier answers with the links as
#    it wrote them: seeing the addresses of the files, it ends up inventing some. The emitted URL
#    carries the name of the image for that (".../content#<id>.<ext>").
#
# 2. Names. Open WebUI names every tool image "generated-image.<ext>". The `request` hook (before
#    each call of the model) renames the ones our tool returned "markgate-image-<id>.<ext>": this
#    is how the links are resolved and what the MarkGate Images purge deletes.
#
# 3. Guard. Open WebUI replays the images of a chat to the model on every later turn. Right before
#    calling the provider it turns each "/api/v1/files/<id>/content" image into base64; when the
#    file is gone (purged, deleted by hand...) it leaves the relative URL as is, the provider
#    rejects the whole request and the chat can no longer be continued. Such an image, whatever
#    its origin, is replaced by a note. The earlier results and answers still make the model
#    believe it can show the images of our tool that were deleted: their names are listed after the
#    last message of the user, in the request only, so that it loads them again first.
#
# Cost: one indexed query (chat_file.chat_id) per call of the model, only in chats where the tool
# was used.
#
# An error in a hook is logged and leaves the text or the request as it was.
#
# Setup: Admin Panel -> Functions -> import, enable, and make it global (or attach it to the
# models that use the MarkGate Images tool).

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

TOOL_FUNCTION = "get_document_images"
STATE_KEY = "_markgate_images"  # in __metadata__, which lives as long as the turn

# --- stored files ---
STORED_NAME = "markgate-image-{id}.{ext}"
STORED_NAME_RE = re.compile(r"^markgate-image-([0-9a-f]{16})\.(\w+)$")
UNNAMED_RE = re.compile(r"^generated-image\.(\w+)$")
# names of the images returned by the tool, in the JSON of its result
RESULT_NAME_RE = re.compile(r'"id"\s*:\s*"imgs/([0-9a-f]{16}\.\w+)"')

# --- links written by the model ---
_ALT = r"(?:[^\[\]\n]|\[[^\[\]\n]*\])*"
LINK_RE = re.compile(rf"!\[({_ALT})\]\(\s*([^\s()]*)\s*\)")
# Any beginning of a Markdown image: what has to be held back while streaming.
LINK_START_RE = re.compile(rf"!\[{_ALT}(?:\[[^\[\]\n]*|\](?:\(\s*[^\s()]*\s*)?)?")
MAX_HELD_CHARS = 1500
# Where it points: the name of an image as told to the model, else anything containing an id.
NAME_RE = re.compile(r"imgs/([0-9a-f]{16})\.(?:jpe?g|png)")
ID_RE = re.compile(r"(?<![0-9a-f])([0-9a-f]{16})(?![0-9a-f])")
# The links this filter emits, in earlier answers.
EMITTED_RE = re.compile(
    rf"(!\[{_ALT}\]\()/api/v1/files/([^/\s()]+)/content(?:#([0-9a-f]{{16}}\.\w+))?\)"
)

# --- guard ---
FILE_URL_RE = re.compile(r"^/api/v1/files/([^/?#]+)/content(?:[?#]|$)")
GUARD_NOTE = (
    "[an image of this conversation is no longer stored. If it came from get_document_images, "
    "call that tool again to see it or show it]"
)
DELETED_NOTE = (
    '\n\n<deleted_images source="automatic filter">\n'
    "This block was added by the system, not by the user. These images were deleted from the "
    "storage since they were loaded: {names}\n"
    "You can no longer see them, and a link to one of them written now would be broken. If your "
    "answer needs one, first call get_document_images again with its name.\n"
    "</deleted_images>"
)
DELETED_NOTE_RE = re.compile(r"\n*<deleted_images .*?</deleted_images>", re.DOTALL)
MAX_DELETED_NAMES = 50
# The message Open WebUI adds after a tool result to pass its images.
TOOL_IMAGES_TEXT = "Here are the images from the tool results above"
_TEXT_TYPE = {"image_url": "text", "input_image": "input_text"}

# Markdown image (caption, target) -> what to show instead, or None to leave it as written
Complete = Callable[[str, str], Awaitable[str | None]]


# ------------------------------------------------------------------------------------------------
# 1. Links
# ------------------------------------------------------------------------------------------------


def new_text_state() -> dict:
    """JSON-safe, kept in __metadata__. `held`: text not emitted yet. `line`: the current line as
    written by the model, to tell code from text. `fence`: inside a fenced code block."""
    return {"held": "", "line": "", "fence": False}


def _advance(state: dict, text: str) -> None:
    *complete, state["line"] = (state["line"] + text).split("\n")
    for line in complete:
        if line.lstrip().startswith(("```", "~~~")):
            state["fence"] = not state["fence"]


def _in_code(state: dict) -> bool:
    line = state["line"]
    return (
        state["fence"]
        or line.lstrip().startswith(("```", "~~~"))
        or line.count("`") % 2 == 1
    )


async def rewrite(
    state: dict, text: str, complete: Complete, final: bool = False
) -> str:
    """The text to emit for `text`, the next piece of an answer: the links of MarkGate images
    with the URL of their file, the rest unchanged. A link still incomplete at the end of `text`
    is kept in `state` for the next piece, unless `final`."""
    text = state["held"] + text
    state["held"] = ""
    out: list[str] = []

    def emit(written: str, shown: str | None = None) -> None:
        _advance(state, written)
        out.append(written if shown is None else shown)

    while text:
        start = text.find("![")
        if start < 0:
            # a "!" at the very end may open a link with the next piece
            if text.endswith("!") and not final:
                text, state["held"] = text[:-1], "!"
            emit(text)
            break
        emit(text[:start])
        text = text[start:]
        if not _in_code(state):
            link = LINK_RE.match(text)
            if link:
                emit(link[0], await complete(link[1], link[2]))
                text = text[link.end() :]
                continue
            if (
                not final
                and len(text) <= MAX_HELD_CHARS
                and LINK_START_RE.fullmatch(text)
            ):
                state["held"] = text
                break
        emit("![")
        text = text[2:]
    return "".join(out)


def restore_names(messages: Any, urls: dict[str, str]) -> None:
    """Give the model its earlier answers with the links as it wrote them (imgs/<id>.<ext>)."""
    names = {url.split("/")[4]: url.rpartition("#")[2] for url in urls.values()}

    def name(m: re.Match) -> str:
        image = m[3] or names.get(m[2])
        return f"{m[1]}imgs/{image})" if image else m[0]

    for message in messages if isinstance(messages, list) else []:
        if isinstance(message, dict) and message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, str) and "/api/v1/files/" in content:
                message["content"] = EMITTED_RE.sub(name, content)


# ------------------------------------------------------------------------------------------------
# 2. Stored files
# ------------------------------------------------------------------------------------------------


async def _chat_images(chat_id: str) -> list[tuple[str, str, str]]:
    """(file id, name, sha256) of the tool images stored in a chat, newest first."""
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.chats import ChatFile
    from open_webui.models.files import File
    from sqlalchemy import or_, select

    stmt = (
        select(File.id, File.filename, File.meta["file_hash"].as_string())
        .join(ChatFile, ChatFile.file_id == File.id)
        .where(
            ChatFile.chat_id == chat_id,
            or_(
                File.filename.like("markgate-image-%"),
                File.filename.like("generated-image.%"),
            ),
        )
        .order_by(File.created_at.desc())
    )
    async with get_async_db_context() as db:
        return [(r[0], r[1] or "", r[2] or "") for r in (await db.execute(stmt)).all()]


async def stored_images(
    chat_id: str, to_name: set[str] = frozenset()
) -> dict[str, str]:
    """{image id: URL} of the images of our tool stored in a chat (the newest copy of each).
    The files Open WebUI has just created for the images `to_name` get their name first."""
    from open_webui.models.files import Files

    urls: dict[str, str] = {}
    for file_id, name, sha256 in await _chat_images(chat_id):
        named, unnamed = STORED_NAME_RE.match(name), UNNAMED_RE.match(name)
        if named:
            image_id, ext = named[1], named[2]
        elif unnamed and sha256[:16] in to_name:
            image_id, ext = sha256[:16], unnamed[1]
            new_name = STORED_NAME.format(id=image_id, ext=ext)
            await Files.update_file_name_by_id(file_id, new_name)
        else:
            continue
        url = f"/api/v1/files/{file_id}/content#{image_id}.{ext}"
        urls.setdefault(image_id, url)
    return urls


def loaded_names(messages: Any) -> list[str]:
    """Names (<id>.<ext>) of the images returned by get_document_images in a request."""
    calls: set[str] = set()
    names: dict[str, None] = {}
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            if (call.get("function") or {}).get("name") == TOOL_FUNCTION:
                calls.add(call.get("id"))
        if message.get("role") == "tool" and message.get("tool_call_id") in calls:
            content = message.get("content")
            if isinstance(content, str):
                names.update(dict.fromkeys(RESULT_NAME_RE.findall(content)))
    return list(names)


# ------------------------------------------------------------------------------------------------
# 3. Guard
# ------------------------------------------------------------------------------------------------


def _url(part: dict) -> Any:
    url = part.get("image_url")
    return url.get("url") if isinstance(url, dict) else url


def replace_missing_images(messages: Any) -> int:
    """Replace, in place, every image part still pointing at an Open WebUI file URL: it could not
    be loaded. Returns the number of parts replaced."""
    replaced = 0
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for i, part in enumerate(content):
            if not isinstance(part, dict) or part.get("type") not in _TEXT_TYPE:
                continue
            url = _url(part)
            if isinstance(url, str) and FILE_URL_RE.match(url):
                content[i] = {"type": _TEXT_TYPE[part["type"]], "text": GUARD_NOTE}
                replaced += 1
    return replaced


def note_deleted_images(messages: Any, names: list[str]) -> None:
    """List the deleted images after the text of the last message of the user, in place of the
    list of the previous call of the model, if any."""
    for message in reversed(messages if isinstance(messages, list) else []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        parts = content if isinstance(content, list) else [message]
        key = "text" if isinstance(content, list) else "content"
        part = next((p for p in parts if isinstance(p.get(key), str)), None)
        if part is None or part[key].startswith(TOOL_IMAGES_TEXT):
            continue
        text = DELETED_NOTE_RE.sub("", part[key])
        if names:
            listed = ", ".join(f"imgs/{n}" for n in names[-MAX_DELETED_NAMES:])
            text += DELETED_NOTE.format(names=listed)
        part[key] = text
        return


# ------------------------------------------------------------------------------------------------
# Open WebUI Filter
# ------------------------------------------------------------------------------------------------


class Filter:
    class Valves(BaseModel):
        priority: int = Field(default=0, description="Filter order (lower runs first).")
        unavailable_note: str = Field(
            default="image non disponible",
            description="Shown to the user in place of an image that was not loaded in the chat.",
        )

    def __init__(self):
        self.valves = self.Valves()

    # --- before a call of the model ---

    def _guard(self, body: dict, hook: str) -> None:
        n = replace_missing_images(body.get("messages"))
        if n:
            log.warning(
                "MarkGate images (%s): %d image(s) no longer stored, replaced by a note",
                hook,
                n,
            )

    async def inlet(self, body: dict) -> dict:
        self._guard(body, "inlet")
        return body

    async def request(self, body: dict, __metadata__: dict | None = None) -> dict:
        self._guard(body, "request")
        if __metadata__ is None:
            return body
        try:
            state = __metadata__.setdefault(STATE_KEY, {})
            # a new answer (or the next part of it, after a tool call) starts
            state["text"], state["urls"] = new_text_state(), None
            from open_webui.utils.chat_id import is_saved_chat_id

            messages = body.get("messages")
            names = loaded_names(messages)
            chat_id = __metadata__.get("chat_id")
            if names and is_saved_chat_id(chat_id):  # else nothing is stored
                state["urls"] = await stored_images(chat_id, {n[:16] for n in names})
                deleted = [n for n in names if n[:16] not in state["urls"]]
                note_deleted_images(messages, deleted)
            restore_names(messages, state["urls"] or {})
        except Exception:
            log.exception("MarkGate images: request left as it was")
        return body

    # --- the answer ---

    def _completer(self, state: dict, chat_id: str | None) -> Complete:
        async def complete(caption: str, target: str) -> str | None:
            name = NAME_RE.fullmatch(target)
            if name and state.get("urls") is None:
                # the tool was not used, or long ago (compaction)
                state["urls"] = await stored_images(chat_id) if chat_id else {}
            urls = state.get("urls") or {}
            for image_id in [name[1]] if name else ID_RE.findall(target):
                if image_id in urls:
                    if not name:
                        log.info("MarkGate images: link repaired: %s", target[:200])
                    return f"![{caption}]({urls[image_id]})"
            if not name:
                return None
            log.info("MarkGate images: %s not loaded in chat %s", name[1], chat_id)
            note = self.valves.unavailable_note
            return f"_({note} : {caption})_" if caption.strip() else f"_({note})_"

        return complete

    async def stream(self, event: dict, __metadata__: dict | None = None) -> dict:
        choices = event.get("choices") if isinstance(event, dict) else None
        if not choices or __metadata__ is None or not isinstance(choices[0], dict):
            return event
        choice = choices[0]
        delta = choice.get("delta") or {}
        content = delta.get("content")
        final = bool(choice.get("finish_reason"))
        if not content and not final:
            return event
        state = __metadata__.setdefault(STATE_KEY, {})
        text = state.setdefault("text", new_text_state())
        held = text["held"]
        if not content and not held:
            return event
        try:
            complete = self._completer(state, __metadata__.get("chat_id"))
            new = await rewrite(text, content or "", complete, final)
        except Exception:
            log.exception("MarkGate images: link left as written")
            state["text"] = new_text_state()
            new = held + (content or "")
        choice["delta"] = {**delta, "content": new}
        return event

    async def outlet(self, body: dict, __metadata__: dict | None = None) -> dict:
        """Links of an answer that was not streamed. Nothing is left to do for the others."""
        try:
            message = next(
                (
                    m
                    for m in reversed(body.get("messages") or [])
                    if m.get("id") == body.get("id") and m.get("role") == "assistant"
                ),
                None,
            )
            if message is None:
                return body
            chat_id = body.get("chat_id") or (__metadata__ or {}).get("chat_id")
            state: dict = {}
            complete_link = self._completer(state, chat_id)

            async def complete(text: Any) -> Any:
                targets = LINK_RE.findall(text) if isinstance(text, str) else []
                if not any(ID_RE.search(t) and "#" not in t for _, t in targets):
                    return text
                if state.get("urls") is None:
                    state["urls"] = await stored_images(chat_id) if chat_id else {}
                return await rewrite(new_text_state(), text, complete_link, True)

            content = await complete(message.get("content"))
            parts = [
                part
                for item in message.get("output") or []
                if isinstance(item, dict) and item.get("type") == "message"
                for part in item.get("content") or []
                if isinstance(part, dict) and "text" in part
            ]
            texts = [await complete(part["text"]) for part in parts]
            message["content"] = content
            for part, text in zip(parts, texts, strict=True):
                part["text"] = text
        except Exception:
            log.exception("MarkGate images: links left as written")
        return body
