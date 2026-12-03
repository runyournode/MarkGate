"""Tests for markgate_images_filter.py."""

import asyncio
import importlib.util
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "markgate_images_filter.py"
spec = importlib.util.spec_from_file_location("markgate_images_filter", PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

B64 = "data:image/jpeg;base64,AAAA"


def messages():
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": '{"found": []}'},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": B64}},
                {
                    "type": "image_url",
                    "image_url": {"url": "/api/v1/files/gone/content"},
                },
                {"type": "input_image", "image_url": "/api/v1/files/gone2/content"},
                {
                    "type": "image_url",
                    "image_url": {"url": "https://example.org/x.png"},
                },
                {"type": "text", "text": "hi"},
            ],
        },
    ]


def test_only_unloaded_file_images_are_replaced():
    msgs = messages()
    assert mod.replace_missing_images(msgs) == 2
    parts = msgs[4]["content"]
    assert parts[0]["image_url"]["url"] == B64
    assert parts[1] == {"type": "text", "text": mod.NOTE}
    assert parts[2] == {"type": "input_text", "text": mod.NOTE}
    assert parts[3]["image_url"]["url"].startswith("https://")
    assert msgs[:4] == messages()[:4]


def test_hooks_return_the_body():
    f = mod.Filter()
    for hook in (f.inlet, f.request):
        body = {"messages": messages()}
        out = asyncio.run(hook(body))
        assert out is body and out["messages"][4]["content"][1]["text"] == mod.NOTE
    assert asyncio.run(f.inlet({})) == {}
