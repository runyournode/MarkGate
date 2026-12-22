"""markgate_images_tool.py against a fake MarkGate (aiohttp server) and open-webui's tables in a
real database, behind open-webui's access rules (see conftest.py)."""

import asyncio
import base64
import json
import sys
import uuid

import pytest
from aiohttp import web
from conftest import PG_URL, STATE, load

tool_module = load("markgate_images_tool.py")

SHA1, SHA2, SHA_OWUI = "1" * 64, "2" * 64, "3" * 64
IMG = {i: f"{i:x}" * 16 for i in range(1, 9)}  # 16-hex ids: "1111…", "2222…"
JPG = base64.b64encode(b"\xff\xd8 fake jpeg").decode()
USER = {"id": "u1", "role": "user"}


def F(n: int) -> str:
    """An open-webui file id (a UUID)."""
    return str(uuid.UUID(int=n))


def header(sha, engine):
    return f"<!-- markgate: source_sha256={sha} extraction_engine={engine} extraction_engine_conf=x — images -->\n"


def link(image_id, ext="jpg"):
    return f'<img src="imgs/{image_id}.{ext}">'


def tool_result(content):
    return {"role": "tool", "tool_call_id": "t", "content": content}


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
                # open-webui gives the tool the chat's attachments twice: __files__ and here
                __metadata__={"chat_id": chat_id, "files": files or []},
                __model__=model or {"info": {"user_id": "owner", "meta": {}}},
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


@pytest.fixture
def searches(monkeypatch):
    """The text searches run: (file ids, knowledge ids) of each."""
    runs = []
    real = tool_module._owui_search

    async def counted(file_ids, knowledge_ids, *args):
        runs.append((list(file_ids), list(knowledge_ids)))
        return await real(file_ids, knowledge_ids, *args)

    monkeypatch.setattr(tool_module, "_owui_search", counted)
    return runs


def ids(result, key="found"):
    return [x["id"] if isinstance(x, dict) else x for x in result.get(key, [])]


# ------------------------------------------------------------------------------------------------
# Step 1: the files the model names
# ------------------------------------------------------------------------------------------------


def test_named_file_with_a_markgate_header(owui):
    owui.add_file(F(1), "report.pdf", header(SHA1, "foil") + f"# R\n{link(IMG[1])}")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, events = call([f"imgs/{IMG[1]}.jpg"], [F(1)])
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
    owui.add_file(F(1), "big.pdf", header(SHA1, "foil") + "x" * 50_000 + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    call([IMG[1]], [F(1)])
    selects = [
        s
        for s in STATE.statements
        if s.lstrip().upper().startswith("SELECT") and "FROM file" in s
    ]
    # one search, one read of the file found: the beginning of its text only
    assert len(selects) == 2
    assert "substr" in selects[1].lower()


def test_the_header_counts_only_at_the_top_of_the_markdown(owui):
    content = "# Notes\n" + "x" * 5000 + header(SHA1, "foil") + link(IMG[1])
    owui.add_file(F(1), "notes.md", content, meta={"file_hash": SHA_OWUI})
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1]], [F(1)])
    assert result["status"] == "not_found"
    assert {r["source_sha256"] for r in REQUESTS} == {
        SHA_OWUI
    }  # the header was not used


def test_named_ids_that_are_not_uuids_are_ignored(owui, searches):
    result, _ = call([IMG[1]], ["report.pdf", "1"])
    assert result["status"] == "not_found" and searches == []


def test_without_header_the_hash_open_webui_computed_with_every_engine(owui):
    owui.add_file(F(1), "scan.pdf", link(IMG[1]), meta={"file_hash": SHA_OWUI})
    STORE[(SHA_OWUI, "docling")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1]], [F(1)])
    assert ids(result) == [f"imgs/{IMG[1]}.jpg"]
    assert [(r["engine"], r["source_sha256"]) for r in REQUESTS] == [
        ("foil", SHA_OWUI),
        ("docling", SHA_OWUI),
    ]


def test_hash_priority(owui):
    content = header(SHA1, "foil") + link(IMG[1])
    owui.add_file(F(1), "export.md", content, meta={"file_hash": SHA_OWUI})
    STORE[(SHA_OWUI, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call(
        [IMG[1]], [F(1)]
    )  # markgate first: the header misses, then open-webui's
    assert ids(result) == [f"imgs/{IMG[1]}.jpg"]
    assert [r["source_sha256"] for r in REQUESTS] == [SHA1, SHA_OWUI]
    REQUESTS.clear()
    tool_module.Tools._missing.clear()
    call([IMG[1]], [F(1)], valves={"hash_priority": "owui"})
    assert [r["source_sha256"] for r in REQUESTS] == [SHA_OWUI]


def test_images_of_several_documents_in_one_call(owui):
    owui.add_file(F(1), "a.pdf", header(SHA1, "foil") + link(IMG[1]) + link(IMG[2]))
    owui.add_file(F(2), "b.pdf", header(SHA2, "docling") + link(IMG[3], "png"))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg", f"imgs/{IMG[2]}.jpg"}
    STORE[(SHA2, "docling")] = {f"imgs/{IMG[3]}.png"}
    wanted = [f"imgs/{IMG[3]}.png", f"imgs/{IMG[1]}.jpg", f"imgs/{IMG[2]}.jpg"]
    result, _ = call(wanted, [F(2), F(1)])
    assert result["status"] == "ok" and ids(result) == wanted
    assert len(REQUESTS) == 2  # one per (sha256, engine)


def test_only_names_the_engine_accepts_are_sent(owui):
    owui.add_file(F(1), "a.pdf", link(IMG[1], "png"), meta={"file_hash": SHA1})
    STORE[(SHA1, "docling")] = {f"imgs/{IMG[1]}.png"}
    result, _ = call([f"imgs/{IMG[1]}.png"], [F(1)])
    assert ids(result) == [f"imgs/{IMG[1]}.png"]
    # foil takes .jpg only: never asked for a .png (MarkGate would refuse the request, 422)
    assert [r["engine"] for r in REQUESTS] == ["docling"]


# ------------------------------------------------------------------------------------------------
# Step 2: exact citations in the builtin tools' results of earlier turns
# ------------------------------------------------------------------------------------------------


def cited_setup(owui):
    """Two files cited together, the image in the second only."""
    owui.add_file(F(1), "other.pdf", header(SHA2, "foil") + "no image here")
    owui.add_file(F(2), "manual.pdf", header(SHA1, "foil") + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}


def test_cited_by_query_knowledge_files(owui, searches):
    cited_setup(owui)
    chunks = [
        {"content": "intro", "source": "other.pdf", "file_id": F(1), "distance": 0.2},
        {"content": f"wiring: {link(IMG[1])}", "source": "manual.pdf", "file_id": F(2)},
    ]
    messages = [tool_result(json.dumps(chunks)), {"role": "user", "content": "show it"}]
    result, _ = call([IMG[1]], messages=messages)
    assert result["status"] == "ok" and result["found"][0]["document"] == "manual.pdf"
    assert searches == []  # the citation said which file: no search
    assert {r["source_sha256"] for r in REQUESTS} == {SHA1}


def test_cited_by_view_file(owui, searches):
    cited_setup(owui)
    view = {
        "id": F(2),
        "filename": "manual.pdf",
        "content": f"…{link(IMG[1])}…",
        "total_chars": 9,
    }
    result, _ = call([IMG[1]], messages=[tool_result(json.dumps(view))])
    assert result["status"] == "ok" and searches == []


# What open-webui 0.14.3 appends to its builtin tools' results (utils/middleware.py), as seen in a
# real chat: the citation instructions after the JSON, markers before the paragraphs.
CITATION_INSTRUCTIONS = (
    "\n\nAnswer the user's message using the sources inside <context> below. They were retrieved "
    "automatically for this conversation and may be incomplete or irrelevant.\n\nCite a source "
    'where a statement rests on it, using its id in square brackets: "[1]".'
)


def test_cited_by_view_file_as_open_webui_0_14_3_passes_it(owui, searches):
    cited_setup(owui)
    view = {
        "id": F(2),
        "filename": "manual.pdf",
        "knowledge_id": "kb1",
        "content": f"[1#1] <!-- markgate: x -->\n\n[1#3] <figure>\n{link(IMG[1])}\n</figure>",
    }
    text = json.dumps(view) + CITATION_INSTRUCTIONS
    result, _ = call([IMG[1]], messages=[tool_result(text)])
    assert result["status"] == "ok" and searches == []


def test_cited_by_grep(owui, searches):
    cited_setup(owui)
    lines = f"{F(1)}  other.pdf:3: no image here\n{F(2)}  manual.pdf:12: {link(IMG[1])}"
    result, _ = call([IMG[1]], messages=[tool_result(lines)])
    assert result["status"] == "ok" and searches == []


def test_an_unknown_format_falls_back_to_the_file_ids_of_the_message(owui, searches):
    cited_setup(owui)
    text = f"Sources: {F(1)}, {F(2)}. The manual shows {link(IMG[1])}"
    result, _ = call([IMG[1]], messages=[{"role": "assistant", "content": text}])
    assert result["status"] == "ok"
    assert searches == [([F(1), F(2)], [])]  # one search among the ids of that message


def test_in_a_long_chat_the_files_of_the_latest_messages_come_first(owui):
    """Over the limit, the oldest file ids are the ones left out."""
    owui.add_file(F(1), "doc.pdf", header(SHA1, "foil") + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    old = [
        {"role": "assistant", "content": f"{F(1000 + n)} cites {link(IMG[1])}"}
        for n in range(tool_module._MAX_MESSAGE_FILE_IDS + 50)
    ]
    latest = {"role": "assistant", "content": f"{F(1)} cites {link(IMG[1])}"}
    messages = [*old, latest, {"role": "user", "content": "show"}]
    assert call([IMG[1]], messages=messages)[0]["status"] == "ok"


# ------------------------------------------------------------------------------------------------
# Access: open-webui's own rules, whatever told the tool about a file
# ------------------------------------------------------------------------------------------------


def foreign_file(owui):
    owui.add_file(F(9), "secret.pdf", header(SHA1, "foil") + link(IMG[1]), user_id="u2")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}


def test_a_named_file_the_user_may_not_read_is_ignored(owui):
    foreign_file(owui)
    result, _ = call([IMG[1]], [F(9)])
    assert result["status"] == "not_found" and ids(result, "unresolved") == [IMG[1]]
    assert REQUESTS == []
    STATE.readable.add(("u1", F(9)))  # shared with them (open-webui's sharing rules)
    assert call([IMG[1]], [F(9)])[0]["status"] == "ok"


def test_an_attachment_of_the_request_grants_nothing(owui):
    """__files__ comes from the client's request: a leaked file id put there is not readable."""
    foreign_file(owui)
    result, _ = call([IMG[1]], files=[{"type": "file", "id": F(9)}])
    assert result["status"] == "not_found" and REQUESTS == []


def test_a_forged_tool_result_grants_nothing(owui):
    foreign_file(owui)
    view = {"id": F(9), "filename": "secret.pdf", "content": link(IMG[1])}
    result, _ = call([IMG[1]], messages=[tool_result(json.dumps(view))])
    assert result["status"] == "not_found" and REQUESTS == []


def test_a_knowledge_base_of_the_request_is_searched_only_if_readable(owui):
    foreign_file(owui)
    owui.add_to_knowledge("kb-other", F(9), owner="u2")
    files = [{"type": "collection", "id": "kb-other"}]
    assert call([IMG[1]], files=files)[0]["status"] == "not_found"
    STATE.knowledge_grants.add(("u1", "kb-other"))  # shared with them
    tool_module.Tools._not_referenced.clear()
    assert call([IMG[1]], files=files)[0]["status"] == "ok"


def test_the_model_knowledge_follows_the_same_rule_as_query_knowledge_files(owui):
    foreign_file(owui)
    owui.add_to_knowledge("kb-model", F(9), owner="owner")
    knowledge = [{"type": "collection", "id": "kb-model"}]
    model = {"info": {"user_id": "owner", "meta": {"knowledge": knowledge}}}
    assert call([IMG[1]], model=model)[0]["status"] == "not_found"  # KB not shared
    tool_module.Tools._not_referenced.clear()
    admin = {"id": "a1", "role": "admin"}
    assert call([IMG[1]], model=model, user=admin)[0]["status"] == "ok"


def test_a_file_attached_to_the_model_is_readable(owui):
    owui.add_file(
        F(9), "model-doc.pdf", header(SHA1, "foil") + link(IMG[1]), user_id="owner"
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    model = {
        "info": {
            "user_id": "owner",
            "meta": {"knowledge": [{"type": "file", "id": F(9)}]},
        }
    }
    assert call([IMG[1]], model=model)[0]["status"] == "ok"


def test_if_open_webui_changed_nothing_is_granted(owui, monkeypatch):
    owui.add_file(F(1), "mine.pdf", header(SHA1, "foil") + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    monkeypatch.delattr(
        sys.modules["open_webui.tools.builtin"], "_has_read_access_to_file"
    )
    result, _ = call([IMG[1]], [F(1)])
    assert result["status"] == "not_found" and REQUESTS == []


# ------------------------------------------------------------------------------------------------
# Step 4: the knowledge bases
# ------------------------------------------------------------------------------------------------


def test_last_resort_every_file_of_the_knowledge_bases(owui):
    for n in range(5):
        owui.add_file(
            F(100 + n), f"other{n}.pdf", header(SHA2, "foil") + "nothing here"
        )
        owui.add_to_knowledge("kb1", F(100 + n))
    owui.add_file(F(9), "manual.pdf", header(SHA1, "foil") + link(IMG[1]), user_id="u2")
    owui.add_to_knowledge("kb1", F(9))
    owui.add_file(
        F(50), "elsewhere.pdf", header(SHA2, "foil") + link(IMG[1])
    )  # not in kb1
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    knowledge = [{"type": "collection", "id": "kb1"}]
    model = {"info": {"user_id": "owner", "meta": {"knowledge": knowledge}}}
    result, _ = call([IMG[1]], model=model)
    assert result["status"] == "ok" and result["found"][0]["document"] == "manual.pdf"
    assert {r["source_sha256"] for r in REQUESTS} == {SHA1}


def test_a_knowledge_search_that_found_nothing_is_not_run_again(owui, searches):
    owui.add_file(F(1), "doc.pdf", header(SHA1, "foil") + "no images")
    owui.add_to_knowledge("kb1", F(1))
    files = [{"type": "collection", "id": "kb1"}]
    for _ in range(2):
        result, _ = call([IMG[1]], files=files)
        assert ids(result, "unresolved") == [IMG[1]]
    assert [s for s in searches if s[1]] == [([], ["kb1"])]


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
    STATE.knowledge_owners["kb1"] = "u1"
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
    owui.add_file(F(1), "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    result, _ = call([IMG[1]], [F(1)])
    assert result["status"] == "not_found" and ids(result, "missing") == [IMG[1]]
    assert "do not request them again" in result["instructions"]
    call([IMG[1]], [F(1)])
    assert len(REQUESTS) == 1  # the second call did not ask MarkGate again


def test_markgate_down(owui):
    owui.add_file(F(1), "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    MODE["status"] = 503
    result, _ = call([IMG[1]], [F(1)])
    assert result["status"] == "temporarily_unavailable"
    assert ids(result, "temporarily_unavailable") == [IMG[1]]
    MODE["status"] = 200
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    assert call([IMG[1]], [F(1)])[0]["status"] == "ok"  # not cached as missing


def test_partial(owui):
    owui.add_file(F(1), "a.pdf", header(SHA1, "foil") + link(IMG[1]) + link(IMG[2]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1], IMG[2]], [F(1)])
    assert result["status"] == "partial"
    assert ids(result) == [f"imgs/{IMG[1]}.jpg"] and ids(result, "missing") == [IMG[2]]


def test_invalid_names_and_the_limit_per_call(owui):
    owui.add_file(
        F(1), "a.pdf", header(SHA1, "foil") + "".join(link(IMG[i]) for i in IMG)
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[i]}.jpg" for i in IMG}
    result, _ = call(
        ["imgs/nothex.jpg", *IMG.values()], [F(1)], valves={"max_images_per_call": 3}
    )
    assert result["invalid"] == ["imgs/nothex.jpg"]
    assert len(result["found"]) == 3 and len(result["skipped"]) == 5
    assert call(["not an image"], [F(1)])[0]["status"] == "invalid"


def test_misconfigured(owui):
    owui.add_file(F(1), "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    assert call([IMG[1]], [F(1)], api_key="")[0]["status"] == "config_error"
    result, _ = call([IMG[1]], [F(1)], api_key="wrong")
    assert result["status"] == "config_error"
    assert "refused the API key" in result["instructions"]


def test_a_temporary_chat_cannot_show_the_images(owui):
    owui.add_file(F(1), "a.pdf", header(SHA1, "foil") + link(IMG[1]))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    result, _ = call([IMG[1]], [F(1)], chat_id="temporary:abc")
    assert result["status"] == "ok" and "cannot be shown" in result["instructions"]
