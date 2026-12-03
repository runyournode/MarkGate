"""
title: Missing images guard
author: runyournode
version: 0.1.0
license: Apache-2.0
required_open_webui_version: 0.13.5
description: Safety net: replaces, in the request sent to the model, every image whose Open WebUI file no longer exists by a short note, instead of letting the provider reject the whole request (HTTP 400 "Invalid URL format").
"""

# Why
# ---
# Open WebUI keeps the images a tool returned (and the images users attached) as files, and
# replays them to the model on every later turn of the chat. Right before calling the provider it
# turns each "/api/v1/files/<id>/content" image into base64; when the file is gone (deleted by
# hand, purged, chat cloned before a purge…) it leaves the relative URL as is, and the provider
# rejects the whole request: the chat can no longer be continued.
#
# The MarkGate Images purge repairs the chats it knows of. This filter is only a safety net for
# the rest: any image still pointing at "/api/v1/files/<id>/content" when the filter runs could
# not be loaded, and is replaced by a note. Both hooks run after Open WebUI's base64 conversion:
# `inlet` once per turn, `request` before each further call of a tool loop.
#
# Setup: Admin Panel -> Functions -> import, enable, and make it global (or attach it to models).

import logging
import re
from typing import Any

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

FILE_URL_RE = re.compile(r"^/api/v1/files/([^/?#]+)/content(?:[?#]|$)")
NOTE = (
    "[an image of this conversation is no longer stored. If it came from get_document_images, "
    "call that tool again to see it]"
)
_TEXT_TYPE = {"image_url": "text", "input_image": "input_text"}


def _url(part: dict) -> Any:
    url = part.get("image_url")
    return url.get("url") if isinstance(url, dict) else url


def replace_missing_images(messages: Any) -> int:
    """Replace, in place, every image part still pointing at an Open WebUI file URL. Returns the
    number of parts replaced."""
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
                content[i] = {"type": _TEXT_TYPE[part["type"]], "text": NOTE}
                replaced += 1
    return replaced


class Filter:
    class Valves(BaseModel):
        priority: int = Field(default=0, description="Filter order (lower runs first).")

    def __init__(self):
        self.valves = self.Valves()

    def _guard(self, body: dict, hook: str) -> dict:
        n = replace_missing_images(body.get("messages"))
        if n:
            log.warning(
                "Missing images guard (%s): %d image(s) no longer stored replaced by a note",
                hook,
                n,
            )
        return body

    async def inlet(self, body: dict) -> dict:
        return self._guard(body, "inlet")

    async def request(self, body: dict) -> dict:
        return self._guard(body, "request")
