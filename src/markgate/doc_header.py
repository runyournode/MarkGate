"""MarkGate document header: one HTML comment at the top of the returned Markdown.

    <!-- markgate: source_sha256=<64 hex> extraction_engine=foil extraction_engine_conf=foil-qwen-3.5-27b — ... -->

It tells a reader of the Markdown alone (an LLM, an open-webui tool) which source document and
which backend produced it — exactly what POST /images needs to serve the `imgs/<sha16>.<ext>`
images the Markdown references.

Built at response time from what the request already knows (hash, backend type, Version), never
stored in S3: content.md stays the raw backend output, and the header's wording can change without
touching the cache.

A Markdown file exported from MarkGate and sent back to it (e.g. ingested by open-webui) carries
its header: `parse()` reads it from the uploaded bytes so the response points at the *original*
document — the one its images are stored under — instead of the Markdown file itself.
"""

import re
from typing import NamedTuple

_SHA256 = r"[0-9a-f]{64}"
_TOKEN = r"[A-Za-z0-9._/-]+"

_HEADER_RE = re.compile(
    rf"<!-- markgate: source_sha256=(?P<sha>{_SHA256})"
    rf" extraction_engine=(?P<engine>{_TOKEN})"
    rf"(?: extraction_engine_conf=(?P<conf>{_TOKEN}))?"
    r"[^\n]*?-->[ \t]*(?:\r?\n)?"
)
"""Strict on the fields a client relies on (64-hex sha, single-token engine/conf), lenient on the
free text after them, so the human-readable part can be reworded without breaking old exports."""

_IMAGE_REF_RE = re.compile(r"imgs/[0-9a-f]{16}\.[a-z]+")

_SCAN_BYTES = 4096
"""Only the start of an uploaded file is decoded to look for a header."""


class DocHeader(NamedTuple):
    source_sha256: str
    extraction_engine: str
    extraction_engine_conf: str | None = None


def build(header: DocHeader) -> str:
    """Return the header line (with its trailing newline)."""
    conf = (
        f" extraction_engine_conf={header.extraction_engine_conf}"
        if header.extraction_engine_conf
        else ""
    )
    return (
        f"<!-- markgate: source_sha256={header.source_sha256}"
        f" extraction_engine={header.extraction_engine}{conf}"
        " — images imgs/<id> referenced below can be fetched from MarkGate"
        " (POST /images, or the open-webui MarkGate images tool) -->\n"
    )


def _match_at_start(text: str) -> re.Match[str] | None:
    """Match a header at the very start of `text` (a BOM and leading blank lines are allowed)."""
    start = len(text) - len(text.lstrip("\ufeff \t\r\n"))
    return _HEADER_RE.match(text, start)


def parse(text: str) -> DocHeader | None:
    """Return the header at the start of `text`, or None."""
    m = _match_at_start(text)
    if m is None:
        return None
    return DocHeader(m["sha"], m["engine"], m["conf"])


def parse_upload(file_content: bytes, mime: str) -> DocHeader | None:
    """Return the header of an uploaded text file (a re-ingested MarkGate export), or None.
    Binary uploads are never decoded."""
    if not mime.startswith("text/"):
        return None
    head = file_content[:_SCAN_BYTES].decode("utf-8", errors="ignore")
    return parse(head)


def strip(text: str) -> str:
    """Remove a header from the start of `text`, if any."""
    m = _match_at_start(text)
    return text[m.end() :] if m else text


def has_image_refs(text: str) -> bool:
    """True when `text` references at least one content-named image (imgs/<sha16>.<ext>)."""
    return _IMAGE_REF_RE.search(text) is not None


def apply(text: str, header: DocHeader) -> str:
    """Return `text` starting with exactly one header — `header` — whatever it started with."""
    return build(header) + strip(text)
