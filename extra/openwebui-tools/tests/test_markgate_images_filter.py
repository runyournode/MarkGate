"""markgate_images_filter.py: links rewritten while streaming, tool images named and found in a
chat (open-webui's tables in a real database, see conftest.py), guard."""

import asyncio
import json

import pytest
from conftest import load

f = load("markgate_images_filter.py")

ID1, ID2, ID3 = "a" * 16, "b" * 16, "c" * 16
URL1 = f"/api/v1/files/file-1/content#{ID1}.jpg"


async def complete_known(caption, target):
    """Like the filter's completer, for the pure rewrite tests: ID1 is loaded."""
    if target == f"imgs/{ID1}.jpg":
        return f"![{caption}]({URL1})"
    return None


def rewrite_pieces(pieces, complete=complete_known):
    async def go():
        state = f.new_text_state()
        out = [await f.rewrite(state, p, complete) for p in pieces]
        out.append(await f.rewrite(state, "", complete, final=True))
        return out

    return asyncio.run(go())


# ------------------------------------------------------------------------------------------------
# 1. Links
# ------------------------------------------------------------------------------------------------


def test_a_link_in_one_piece():
    out = rewrite_pieces([f"See ![wiring](imgs/{ID1}.jpg) here."])
    assert "".join(out) == f"See ![wiring]({URL1}) here."


def test_a_link_split_across_pieces_is_held_until_complete():
    pieces = ["See !", "[wir", "ing](imgs/", f"{ID1}.j", "pg) here."]
    out = rewrite_pieces(pieces)
    assert out[:4] == [
        "See ",
        "",
        "",
        "",
    ]  # nothing of the link shown before it is whole
    assert "".join(out) == f"See ![wiring]({URL1}) here."


def test_code_and_other_images_go_through_unchanged():
    text = (
        f"`![x](imgs/{ID1}.jpg)`\n```\n![y](imgs/{ID1}.jpg)\n```\n"
        "![logo](https://example.com/a.png) ![other](imgs/zzzz.jpg)"
    )
    assert "".join(rewrite_pieces([text])) == text


def test_an_incomplete_link_is_released_at_the_end():
    assert (
        "".join(rewrite_pieces(["Look: ![unfinished caption"]))
        == "Look: ![unfinished caption"
    )


def test_an_overlong_beginning_is_not_held():
    text = "![" + "x" * (f.MAX_HELD_CHARS + 10)
    out = rewrite_pieces([text])
    assert out[0] == text


def test_restore_names_gives_the_model_its_links_as_written():
    messages = [
        {
            "role": "assistant",
            "content": f"Here: ![wiring]({URL1}) and ![old](/api/v1/files/file-2/content)",
        },
        {"role": "user", "content": f"![mine]({URL1})"},
    ]
    f.restore_names(messages, {ID2: f"/api/v1/files/file-2/content#{ID2}.png"})
    assert (
        messages[0]["content"]
        == f"Here: ![wiring](imgs/{ID1}.jpg) and ![old](imgs/{ID2}.png)"
    )
    assert messages[1]["content"] == f"![mine]({URL1})"  # only the model's answers


def test_loaded_names_reads_the_results_of_the_tool_only():
    result = json.dumps(
        {"found": [{"id": f"imgs/{ID1}.jpg"}, {"id": f"imgs/{ID2}.png"}]}
    )
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "t1", "function": {"name": "get_document_images"}},
                {"id": "t2", "function": {"name": "other_tool"}},
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": result},
        {
            "role": "tool",
            "tool_call_id": "t2",
            "content": json.dumps({"id": f"imgs/{ID3}.jpg"}),
        },
    ]
    assert f.loaded_names(messages) == [f"{ID1}.jpg", f"{ID2}.png"]


# ------------------------------------------------------------------------------------------------
# 3. Guard
# ------------------------------------------------------------------------------------------------


def test_replace_missing_images():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hi"},
                {
                    "type": "image_url",
                    "image_url": {"url": "/api/v1/files/gone/content"},
                },
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
                {
                    "type": "image_url",
                    "image_url": {"url": "https://example.com/a.png"},
                },
                {"type": "input_image", "image_url": "/api/v1/files/gone2/content"},
            ],
        },
        {"role": "assistant", "content": "plain text"},
    ]
    assert f.replace_missing_images(messages) == 2
    parts = messages[0]["content"]
    assert parts[1] == {"type": "text", "text": f.GUARD_NOTE}
    assert parts[4] == {"type": "input_text", "text": f.GUARD_NOTE}
    assert parts[2]["image_url"]["url"].startswith("data:") and parts[3]["image_url"][
        "url"
    ].startswith("https:")


def test_note_deleted_images_replaces_the_previous_note():
    messages = [
        {"role": "user", "content": "first"},
        {"role": "user", "content": "show the wiring"},
    ]
    f.note_deleted_images(messages, [f"{ID1}.jpg"])
    f.note_deleted_images(messages, [f"{ID2}.jpg"])
    text = messages[1]["content"]
    assert text.startswith("show the wiring") and text.count("<deleted_images") == 1
    assert f"imgs/{ID2}.jpg" in text and ID1 not in text
    f.note_deleted_images(messages, [])
    assert messages[1]["content"] == "show the wiring"


# ------------------------------------------------------------------------------------------------
# 2. Stored files, and the hooks
# ------------------------------------------------------------------------------------------------


def tool_turn(names):
    result = json.dumps({"status": "ok", "found": [{"id": f"imgs/{n}"} for n in names]})
    return [
        {"role": "user", "content": "show me the wiring"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "t1", "function": {"name": "get_document_images"}}],
        },
        {"role": "tool", "tool_call_id": "t1", "content": result},
    ]


def store_tool_image(
    owui, file_id, image_id, ext="jpg", chat_id="c1", name=None, created_at=None
):
    """What open-webui does with an image a tool returned: a file in the chat, its sha256 in
    meta.file_hash (the image id is its first 16 characters)."""
    owui.add_file(
        file_id,
        name or f"generated-image.{ext}",
        meta={"file_hash": image_id + "0" * 48},
        created_at=created_at,
    )
    owui.add_to_chat(chat_id, file_id)


@pytest.fixture
def flt(owui):
    return f.Filter()


def test_request_names_the_new_tool_images_and_restores_the_links(owui, flt):
    store_tool_image(owui, "file-1", ID1)
    store_tool_image(owui, "file-x", "d" * 16)  # another tool's image: left alone
    messages = tool_turn([f"{ID1}.jpg"])
    messages.append({"role": "assistant", "content": f"Earlier: ![w]({URL1})"})
    metadata = {"chat_id": "c1"}
    body = asyncio.run(flt.request({"messages": messages}, metadata))
    assert owui.files() == {
        "file-1": f"markgate-image-{ID1}.jpg",
        "file-x": "generated-image.jpg",
    }
    assert metadata[f.STATE_KEY]["urls"] == {ID1: URL1}
    assert body["messages"][-1]["content"] == f"Earlier: ![w](imgs/{ID1}.jpg)"
    assert "<deleted_images" not in json.dumps(body["messages"])


def test_request_lists_the_tool_images_deleted_since(owui, flt):
    messages = tool_turn([f"{ID1}.jpg"])  # loaded earlier, file purged since
    body = asyncio.run(flt.request({"messages": messages}, {"chat_id": "c1"}))
    assert f"imgs/{ID1}.jpg" in body["messages"][0]["content"]


def test_stream_shows_a_loaded_image_and_a_note_for_another(owui, flt):
    store_tool_image(owui, "file-1", ID1, name=f"markgate-image-{ID1}.jpg")
    metadata = {"chat_id": "c1"}

    def event(content, finish=None):
        return {"choices": [{"delta": {"content": content}, "finish_reason": finish}]}

    async def go():
        await flt.request({"messages": tool_turn([f"{ID1}.jpg"])}, metadata)
        out = []
        for piece in [
            "Here ![wir",
            f"ing](imgs/{ID1}.jpg) and ![x](imgs/",
            f"{ID2}.jpg).",
        ]:
            out.append(
                (await flt.stream(event(piece), metadata))["choices"][0]["delta"][
                    "content"
                ]
            )
        out.append(
            (await flt.stream(event("", "stop"), metadata))["choices"][0]["delta"][
                "content"
            ]
        )
        return "".join(out)

    shown = asyncio.run(go())
    assert shown == f"Here ![wiring]({URL1}) and _(image non disponible : x)_."


def test_stream_repairs_a_link_with_the_id_of_a_loaded_image(owui, flt):
    store_tool_image(owui, "file-1", ID1, name=f"markgate-image-{ID1}.jpg")
    metadata = {"chat_id": "c1"}

    async def go():
        await flt.request({"messages": tool_turn([f"{ID1}.jpg"])}, metadata)
        e = {
            "choices": [
                {
                    "delta": {"content": f"![w](/api/v1/files/{ID1}.jpg)"},
                    "finish_reason": "stop",
                }
            ]
        }
        return (await flt.stream(e, metadata))["choices"][0]["delta"]["content"]

    assert asyncio.run(go()) == f"![w]({URL1})"


def test_outlet_for_an_answer_that_was_not_streamed(owui, flt):
    store_tool_image(owui, "file-1", ID1, name=f"markgate-image-{ID1}.jpg")
    body = {
        "id": "m2",
        "chat_id": "c1",
        "messages": [
            {
                "id": "m2",
                "role": "assistant",
                "content": f"![w](imgs/{ID1}.jpg)",
                "output": [
                    {"type": "message", "content": [{"text": f"![w](imgs/{ID1}.jpg)"}]}
                ],
            }
        ],
    }
    body = asyncio.run(flt.outlet(body, {"chat_id": "c1"}))
    assert body["messages"][0]["content"] == f"![w]({URL1})"
    assert body["messages"][0]["output"][0]["content"][0]["text"] == f"![w]({URL1})"


def test_the_newest_copy_of_an_image_is_shown(owui):
    store_tool_image(
        owui, "old", ID1, name=f"markgate-image-{ID1}.jpg", created_at=1000
    )
    store_tool_image(
        owui, "new", ID1, name=f"markgate-image-{ID1}.jpg", created_at=2000
    )
    urls = asyncio.run(f.stored_images("c1"))
    assert urls == {ID1: f"/api/v1/files/new/content#{ID1}.jpg"}


def test_inlet_guard(flt):
    body = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "/api/v1/files/gone/content"},
                    }
                ],
            }
        ]
    }
    body = asyncio.run(flt.inlet(body))
    assert body["messages"][0]["content"][0] == {"type": "text", "text": f.GUARD_NOTE}


def test_a_hook_error_leaves_the_request_as_it_was(flt, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(f, "stored_images", broken)
    messages = tool_turn([f"{ID1}.jpg"])
    before = json.dumps(messages)
    body = asyncio.run(flt.request({"messages": messages}, {"chat_id": "c1"}))
    assert json.dumps(body["messages"]) == before
