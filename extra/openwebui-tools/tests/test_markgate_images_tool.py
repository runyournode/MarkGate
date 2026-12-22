"""markgate_images_tool.py against a fake MarkGate (aiohttp server) and open-webui's tables in a
real database (see conftest.py)."""

import asyncio
import base64
import json
import uuid

import pytest
from aiohttp import web
from conftest import PG_URL, STATE, load

tool_module = load("markgate_images_tool.py")

SHA1, SHA2, SHA_OWUI = "1" * 64, "2" * 64, "3" * 64
IMG = {i: f"{i:x}" * 16 for i in range(1, 9)}  # 16-hex ids: "1111…", "2222…"
JPG = base64.b64encode(b"\xff\xd8 fake jpeg").decode()
USER = {"id": "u1", "role": "user"}


def header(sha, engine):
    return f"<!-- markgate: source_sha256={sha} extraction_engine={engine} extraction_engine_conf=x -->\n"


def link(image_id, ext="jpg"):
    return f'<img src="imgs/{image_id}.{ext}">'


# ------------------------------------------------------------------------------------------------
# Fake MarkGate
# ------------------------------------------------------------------------------------------------

STORE: dict[tuple[str, str], set[str]] = {}  # (sha256, engine) -> image names it has
REQUESTS: list[dict] = []
MODE = {"status": 200}
VALID_EXT = {"foil": ("jpg",), "docling": ("png", "jpg")}


async def images_handler(request: web.Request) -> web.Response:
    body = await request.json()
    REQUESTS.append(body)
    if request.headers.get("Authorization") != "Bearer k":
        return web.json_response({"detail": "bad key"}, status=403)
    if MODE["status"] != 200:
        return web.json_response({"detail": "down"}, status=MODE["status"])
    engine = body["engine"]
    if any(not n.endswith(VALID_EXT.get(engine, ("jpg",))) for n in body["names"]):
        return web.json_response({"detail": "invalid name"}, status=422)
    stored = STORE.get((body["source_sha256"], engine), set())
    found = {
        n: {"mime": "image/jpeg", "data": JPG} for n in body["names"] if n in stored
    }
    return web.json_response(
        {"images": found, "missing": [n for n in body["names"] if n not in found]}
    )


def call(
    image_ids,
    file_ids=(),
    files=None,
    model=None,
    user=None,
    messages=None,
    chat_id="c1",
    valves=None,
    api_key="k",
):
    async def go():
        app = web.Application()
        app.router.add_post("/images", images_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            t = tool_module.Tools()
            t.valves.markgate_base_url = f"http://127.0.0.1:{port}"
            t.valves.api_key = api_key
            for k, v in (valves or {}).items():
                setattr(t.valves, k, v)
            events = []

            async def emitter(e):
                events.append(e)

            result = await t.get_document_images(
                image_ids=list(image_ids),
                file_ids=list(file_ids),
                __user__=user or USER,
                __files__=files or [],
                __metadata__={"chat_id": chat_id},
                __model__=model,
                __messages__=messages or [],
                __event_emitter__=emitter,
            )
            return result, events
        finally:
            await runner.cleanup()

    return asyncio.run(go())


@pytest.fixture(autouse=True)
def reset(owui):
    STORE.clear()
    REQUESTS.clear()
    MODE["status"] = 200
    tool_module.Tools._missing.clear()
    tool_module.Tools._not_referenced.clear()


def ids(result, key="found"):
    return [x["id"] if isinstance(x, dict) else x for x in result.get(key, [])]


# ------------------------------------------------------------------------------------------------
# Sources
# ------------------------------------------------------------------------------------------------


def test_named_file_with_a_markgate_header(owui):
    owui.add_file("f1", "report.pdf", header(SHA1, "foil") + f"# R\n{link(IMG[1])}")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, events = call([f"imgs/{IMG[1]}.jpg"], ["f1"])
    assert result["status"] == "ok"
    assert ids(result) == [f"imgs/{IMG[1]}.jpg"]
    assert result["found"][0]["document"] == "report.pdf"
    assert result["found"][0]["image"].startswith("data:image/jpeg;base64,")
    assert REQUESTS == [
        {"engine": "foil", "source_sha256": SHA1, "names": [f"imgs/{IMG[1]}.jpg"]}
    ]
    assert f"![short caption](imgs/{IMG[1]}.jpg)" in result["instructions"]
    assert events[-1]["data"]["done"] is True


def test_the_database_returns_file_ids_not_texts(owui):
    owui.add_file("f1", "big.pdf", header(SHA1, "foil") + "x" * 50_000 + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    call([IMG[1]], ["f1"])
    selects = [s for s in STATE.statements if s.lstrip().upper().startswith("SELECT")]
    # one search, one read of the files found (the beginning of their text only)
    assert len(selects) == 2
    assert "substr" in selects[1].lower()


def test_without_header_the_hash_open_webui_computed_with_every_engine(owui):
    owui.add_file("f1", "scan.pdf", link(IMG[1]), meta={"file_hash": SHA_OWUI})
    STORE[(SHA_OWUI, "docling")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1]], ["f1"])
    assert ids(result) == [f"imgs/{IMG[1]}.jpg"]
    assert [(r["engine"], r["source_sha256"]) for r in REQUESTS] == [
        ("foil", SHA_OWUI),
        ("docling", SHA_OWUI),
    ]


def test_hash_priority(owui):
    content = header(SHA1, "foil") + link(IMG[1])
    owui.add_file("f1", "export.md", content, meta={"file_hash": SHA_OWUI})
    STORE[(SHA_OWUI, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    # markgate first: the header misses, open-webui's hash then
    result, _ = call([IMG[1]], ["f1"])
    assert ids(result) == [f"imgs/{IMG[1]}.jpg"]
    assert [r["source_sha256"] for r in REQUESTS] == [SHA1, SHA_OWUI]
    REQUESTS.clear()
    tool_module.Tools._missing.clear()
    result, _ = call([IMG[1]], ["f1"], valves={"hash_priority": "owui"})
    assert [r["source_sha256"] for r in REQUESTS] == [SHA_OWUI]


def test_images_of_several_documents_in_one_call(owui):
    owui.add_file("f1", "a.pdf", header(SHA1, "foil") + link(IMG[1]) + link(IMG[2]))
    owui.add_file("f2", "b.pdf", header(SHA2, "docling") + link(IMG[3], "png"))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg", f"imgs/{IMG[2]}.jpg"}
    STORE[(SHA2, "docling")] = {f"imgs/{IMG[3]}.png"}
    result, _ = call(
        [f"imgs/{IMG[3]}.png", f"imgs/{IMG[1]}.jpg", f"imgs/{IMG[2]}.jpg"], ["f2", "f1"]
    )
    assert result["status"] == "ok"
    assert ids(result) == [
        f"imgs/{IMG[3]}.png",
        f"imgs/{IMG[1]}.jpg",
        f"imgs/{IMG[2]}.jpg",
    ]
    assert len(REQUESTS) == 2  # one per (sha256, engine)


def test_only_names_the_engine_accepts_are_sent(owui):
    owui.add_file("f1", "a.pdf", link(IMG[1], "png"), meta={"file_hash": SHA1})
    STORE[(SHA1, "docling")] = {f"imgs/{IMG[1]}.png"}
    result, _ = call([f"imgs/{IMG[1]}.png"], ["f1"])
    assert ids(result) == [f"imgs/{IMG[1]}.png"]
    # foil takes .jpg only: never asked for a .png (MarkGate would refuse the request, 422)
    assert [r["engine"] for r in REQUESTS] == ["docling"]


# ------------------------------------------------------------------------------------------------
# Scopes and access
# ------------------------------------------------------------------------------------------------


def test_a_named_file_the_user_may_not_read_is_ignored(owui):
    owui.add_file("f9", "secret.pdf", header(SHA1, "foil") + link(IMG[1]), user_id="u2")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1]], ["f9"])
    assert result["status"] == "not_found" and ids(result, "unresolved") == [IMG[1]]
    assert REQUESTS == []
    STATE.readable.add(("u1", "f9"))  # open-webui's own rules grant it
    result, _ = call([IMG[1]], ["f9"])
    assert result["status"] == "ok"


@pytest.mark.parametrize("how", ["attached", "admin", "knowledge_of_the_chat"])
def test_files_the_conversation_gives_access_to(owui, how):
    owui.add_file("f9", "shared.pdf", header(SHA1, "foil") + link(IMG[1]), user_id="u2")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    files, user = [], USER
    if how == "attached":
        files = [{"type": "file", "id": "f9"}]
    elif how == "admin":
        user = {"id": "u1", "role": "admin"}
    else:
        owui.add_to_knowledge("kb1", "f9")
        files = [{"type": "collection", "id": "kb1"}]
    result, _ = call([IMG[1]], ["f9"], files=files, user=user)
    assert result["status"] == "ok"


def test_without_file_ids_the_files_cited_in_earlier_turns(owui):
    owui.add_file(
        "0c8a8f0e-1b2c-4d5e-8f90-123456789abc",
        "doc.pdf",
        header(SHA1, "foil") + link(IMG[1]),
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    earlier = json.dumps(
        {
            "file_id": "0c8a8f0e-1b2c-4d5e-8f90-123456789abc",
            "content": f"… {link(IMG[1])} a wiring diagram …",
        }
    )
    messages = [
        {"role": "tool", "content": earlier},
        {"role": "user", "content": "show it"},
    ]
    result, _ = call([IMG[1]], messages=messages)
    assert result["status"] == "ok"


def test_in_a_long_chat_the_files_of_the_latest_messages_come_first(owui):
    """Over the limit, the oldest file ids are the ones left out."""
    real = "0c8a8f0e-1b2c-4d5e-8f90-123456789abc"
    owui.add_file(real, "doc.pdf", header(SHA1, "foil") + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    old = [
        {"role": "tool", "content": f"{uuid.UUID(int=n)} cites {link(IMG[1])}"}
        for n in range(tool_module._MAX_MESSAGE_FILE_IDS + 50)
    ]
    latest = {"role": "tool", "content": f"{real} cites {link(IMG[1])}"}
    result, _ = call(
        [IMG[1]], messages=[*old, latest, {"role": "user", "content": "show"}]
    )
    assert result["status"] == "ok"


def test_last_resort_every_file_of_the_knowledge_bases(owui):
    for n in range(5):
        owui.add_file(f"k{n}", f"other{n}.pdf", header(SHA2, "foil") + "nothing here")
        owui.add_to_knowledge("kb1", f"k{n}")
    owui.add_file("k9", "manual.pdf", header(SHA1, "foil") + link(IMG[1]), user_id="u2")
    owui.add_to_knowledge("kb1", "k9")
    owui.add_file(
        "x1", "elsewhere.pdf", header(SHA2, "foil") + link(IMG[1])
    )  # not in kb1
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    model = {"info": {"meta": {"knowledge": [{"type": "collection", "id": "kb1"}]}}}
    result, _ = call([IMG[1]], model=model)
    assert result["status"] == "ok" and result["found"][0]["document"] == "manual.pdf"
    assert {r["source_sha256"] for r in REQUESTS} == {SHA1}


def test_a_knowledge_search_that_found_nothing_is_not_run_again(owui, monkeypatch):
    owui.add_file("k1", "doc.pdf", header(SHA1, "foil") + "no images")
    owui.add_to_knowledge("kb1", "k1")
    files = [{"type": "collection", "id": "kb1"}]
    searches = []
    real_search = tool_module._search

    async def counted(*args, **kwargs):
        searches.append(args[1])  # knowledge ids: [] for the other scopes
        return await real_search(*args, **kwargs)

    monkeypatch.setattr(tool_module, "_search", counted)
    for _ in range(2):
        result, _ = call([IMG[1]], files=files)
        assert ids(result, "unresolved") == [IMG[1]]
    assert searches.count(["kb1"]) == 1


@pytest.mark.skipif(not PG_URL, reason="PostgreSQL only (statement_timeout)")
def test_the_knowledge_search_is_cut_after_search_timeout_s(owui):
    # 200 files of 500 kB, the image cited by the last one only: far more than 20 ms of scanning
    owui.execute(
        "INSERT INTO file (id, user_id, filename, data, meta, created_at, updated_at) "
        "SELECT 'k' || n, 'u1', 'doc' || n || '.pdf', json_build_object('content', "
        f"'{header(SHA1, 'foil')}' || repeat('lorem ipsum ', 42000) "
        f"|| CASE WHEN n = 200 THEN '{link(IMG[1])}' ELSE '' END), '{{}}'::json, 0, 0 "
        "FROM generate_series(1, 200) AS n"
    )
    owui.execute(
        "INSERT INTO knowledge_file (id, knowledge_id, file_id, user_id, created_at, updated_at) "
        "SELECT 'l' || n, 'kb1', 'k' || n, 'u1', 0, 0 FROM generate_series(1, 200) AS n"
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    files = [{"type": "collection", "id": "kb1"}]
    result, _ = call([IMG[1]], files=files, valves={"search_timeout_s": 0.02})
    assert ids(result, "unresolved") == [IMG[1]]
    assert any("statement_timeout = 20" in s for s in STATE.statements)
    tool_module.Tools._not_referenced.clear()
    result, _ = call([IMG[1]], files=files, valves={"search_timeout_s": 30})
    assert result["status"] == "ok"  # the same search, given the time, finds it


# ------------------------------------------------------------------------------------------------
# What the model is told
# ------------------------------------------------------------------------------------------------


def test_missing_is_final_and_not_asked_again(owui):
    owui.add_file("f1", "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    result, _ = call([IMG[1]], ["f1"])
    assert result["status"] == "not_found" and ids(result, "missing") == [IMG[1]]
    assert "do not request them again" in result["instructions"]
    call([IMG[1]], ["f1"])
    assert len(REQUESTS) == 1  # the second call did not ask MarkGate again


def test_markgate_down(owui):
    owui.add_file("f1", "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    MODE["status"] = 503
    result, _ = call([IMG[1]], ["f1"])
    assert result["status"] == "temporarily_unavailable"
    assert ids(result, "temporarily_unavailable") == [IMG[1]]
    MODE["status"] = 200
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1]], ["f1"])  # not cached as missing
    assert result["status"] == "ok"


def test_partial(owui):
    owui.add_file("f1", "a.pdf", header(SHA1, "foil") + link(IMG[1]) + link(IMG[2]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1], IMG[2]], ["f1"])
    assert result["status"] == "partial"
    assert ids(result) == [f"imgs/{IMG[1]}.jpg"] and ids(result, "missing") == [IMG[2]]


def test_invalid_names_and_the_limit_per_call(owui):
    owui.add_file(
        "f1", "a.pdf", header(SHA1, "foil") + "".join(link(IMG[i]) for i in IMG)
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[i]}.jpg" for i in IMG}
    result, _ = call(
        ["imgs/nothex.jpg", *IMG.values()], ["f1"], valves={"max_images_per_call": 3}
    )
    assert result["invalid"] == ["imgs/nothex.jpg"]
    assert len(result["found"]) == 3 and len(result["skipped"]) == 5
    result, _ = call(["not an image"], ["f1"])
    assert result["status"] == "invalid"


def test_misconfigured(owui):
    owui.add_file("f1", "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    result, _ = call([IMG[1]], ["f1"], api_key="")
    assert result["status"] == "config_error"
    result, _ = call([IMG[1]], ["f1"], api_key="wrong")
    assert (
        result["status"] == "config_error"
        and "refused the API key" in result["instructions"]
    )


def test_a_temporary_chat_cannot_show_the_images(owui):
    owui.add_file("f1", "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1]], ["f1"], chat_id="temporary:abc")
    assert result["status"] == "ok"
    assert "cannot be shown" in result["instructions"]
