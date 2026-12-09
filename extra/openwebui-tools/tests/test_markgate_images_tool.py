"""Tests for markgate_images_tool.py: fake MarkGate (aiohttp server) + fake open_webui modules."""

import asyncio
import base64
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest
from aiohttp import web

TOOL_PATH = Path(__file__).resolve().parent.parent / "markgate_images_tool.py"

SHA1 = "1" * 64
SHA2 = "2" * 64
SHA_MD = "3" * 64
IMG = {i: f"{i:x}" * 16 for i in range(1, 6)}  # 16-hex ids: "1111…", "2222…"
PNG = base64.b64encode(b"\x89PNG fake").decode()


def header(sha, engine):
    return f"<!-- markgate: source_sha256={sha} extraction_engine={engine} extraction_engine_conf=x — images -->\n"


# ------------------------------------------------------------------------------------------------
# Fake open_webui
# ------------------------------------------------------------------------------------------------


USER = {"id": "u1", "role": "user"}


class FakeFile:
    def __init__(self, id, filename, content, meta=None, user_id="u1"):
        self.id, self.filename, self.data = id, filename, {"content": content}
        self.meta = meta or {}
        self.user_id = user_id


FILES: dict[str, FakeFile] = {}
KNOWLEDGE: dict[str, list[str]] = {}
READABLE: set[tuple[str, str]] = (
    set()
)  # (user id, file id) granted by open-webui's rules
CALLS: dict[str, int] = {}


def count(name):
    CALLS[name] = CALLS.get(name, 0) + 1


class FakeFiles:
    @staticmethod
    async def get_file_by_id(id):
        count("get_file_by_id")
        return FILES.get(id)


class FakeKnowledges:
    @staticmethod
    async def get_files_by_id(knowledge_id):
        count("knowledge_files")
        return [FILES[i] for i in KNOWLEDGE.get(knowledge_id, [])]

    @staticmethod
    async def has_file(knowledge_id, file_id):
        return file_id in KNOWLEDGE.get(knowledge_id, [])


class FakeUsers:
    @staticmethod
    async def get_user_by_id(id):
        return types.SimpleNamespace(id=id)


async def fake_has_access_to_file(file_id, access_type, user):
    count("has_access_to_file")
    return (user.id, file_id) in READABLE


def install_fake_open_webui():
    # No open_webui.internal.db: the tool's SQL queries fail and it uses its fallbacks through
    # open-webui's models (Files.get_file_by_id, Knowledges.get_files_by_id), faked here.
    names = [
        "open_webui",
        "open_webui.models",
        "open_webui.models.files",
        "open_webui.models.knowledge",
        "open_webui.models.users",
        "open_webui.utils",
        "open_webui.utils.access_control",
        "open_webui.utils.access_control.files",
    ]
    mods = {n: types.ModuleType(n) for n in names}
    mods["open_webui.models.files"].Files = FakeFiles
    mods["open_webui.models.knowledge"].Knowledges = FakeKnowledges
    mods["open_webui.models.users"].Users = FakeUsers
    mods[
        "open_webui.utils.access_control.files"
    ].has_access_to_file = fake_has_access_to_file
    sys.modules.update(mods)


install_fake_open_webui()
spec = importlib.util.spec_from_file_location("markgate_images_tool", TOOL_PATH)
tool_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool_module)


# ------------------------------------------------------------------------------------------------
# Fake MarkGate POST /images (same contract as src/markgate/api.py)
# ------------------------------------------------------------------------------------------------

STORE: dict[tuple[str, str], set[str]] = {}  # (sha, engine) -> stored names
REQUESTS: list[dict] = []
MODE = {"status": 200}
ENGINE_EXTS = {"foil": ("jpg",), "docling": ("png", "jpg")}


async def images_handler(request):
    body = await request.json()
    REQUESTS.append(body)
    if request.headers.get("Authorization") != "Bearer k":
        return web.json_response({"detail": "Invalid API key"}, status=403)
    if MODE["status"] != 200:
        return web.json_response({"detail": "boom"}, status=MODE["status"])
    engine = body["engine"]
    if engine not in ENGINE_EXTS:
        return web.json_response(
            {"detail": f"Engine '{engine}' does not support image lookup."}, status=422
        )
    for n in body["names"]:
        base = n.removeprefix("imgs/")
        stem, _, ext = base.partition(".")
        if ext not in ENGINE_EXTS[engine] or not re.fullmatch(r"[0-9a-f]{16}", stem):
            return web.json_response(
                {"detail": f"Invalid image name {n!r}"}, status=422
            )
    stored = STORE.get((body["source_sha256"], engine), set())
    names = ["imgs/" + n.removeprefix("imgs/") for n in body["names"]]
    found = {
        n: {"mime": "image/png" if n.endswith("png") else "image/jpeg", "data": PNG}
        for n in names
        if n in stored
    }
    return web.json_response(
        {"images": found, "missing": [n for n in names if n not in found]}
    )


async def run(coro_factory):
    app = web.Application()
    app.router.add_post("/images", images_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        return await coro_factory(f"http://127.0.0.1:{port}")
    finally:
        await runner.cleanup()


def call(files=None, model=None, user=None, messages=None, valves=None, **kwargs):
    async def go(base):
        t = tool_module.Tools()
        t.valves.markgate_base_url = base
        t.valves.api_key = kwargs.pop("api_key", "k")
        for k, v in (valves or {}).items():
            setattr(t.valves, k, v)
        events = []

        async def emitter(e):
            events.append(e)

        res = await t.get_document_images(
            __user__=user or USER,
            __files__=files or [],
            __metadata__={},
            __model__=model,
            __messages__=messages or [],
            __event_emitter__=emitter,
            **kwargs,
        )
        return res, events

    return asyncio.run(run(go))


@pytest.fixture(autouse=True)
def reset():
    FILES.clear()
    KNOWLEDGE.clear()
    READABLE.clear()
    CALLS.clear()
    STORE.clear()
    REQUESTS.clear()
    MODE["status"] = 200
    tool_module.Tools._missing_cache.clear()


def add_file(id, name, content, meta=None, user_id="u1"):
    FILES[id] = FakeFile(id, name, content, meta, user_id)
    return {"type": "file", "id": id}


# Copy of open-webui 0.13.5 utils/middleware.py extract_base64_images (lines 728-744)
BASE64_IMAGE_DATA_URI_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/]+={0,2}", re.IGNORECASE
)


def extract_base64_images(value, files):
    if isinstance(value, str):
        if BASE64_IMAGE_DATA_URI_RE.fullmatch(value):
            files.append({"type": "image", "url": value})
            return "[image]"
        return value
    if isinstance(value, dict):
        return {k: extract_base64_images(v, files) for k, v in value.items()}
    if isinstance(value, list):
        return [extract_base64_images(v, files) for v in value]
    return value


# ------------------------------------------------------------------------------------------------
# Tests
# ------------------------------------------------------------------------------------------------


def test_single_document_header():
    f = add_file(
        "f1", "report.pdf", header(SHA1, "foil") + f"# R\n![](imgs/{IMG[1]}.jpg)"
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, events = call([f], image_ids=[IMG[1]])
    assert res["status"] == "ok"
    assert [x["id"] for x in res["found"]] == [IMG[1]]
    assert res["found"][0]["document"] == "report.pdf"
    assert REQUESTS == [
        {"engine": "foil", "source_sha256": SHA1, "names": [f"imgs/{IMG[1]}.jpg"]}
    ]
    attached = []
    clean = extract_base64_images(res, attached)
    assert len(attached) == 1 and clean["found"][0]["image"] == "[image]"
    assert "base64" not in json.dumps(clean)
    assert events[-1]["data"]["done"] is True


def test_images_in_two_documents_two_requests_in_order():
    f1 = add_file(
        "f1",
        "a.pdf",
        header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg) ![](imgs/{IMG[2]}.jpg)",
    )
    f2 = add_file("f2", "b.pdf", header(SHA2, "docling") + f"![](imgs/{IMG[3]}.png)")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg", f"imgs/{IMG[2]}.jpg"}
    STORE[(SHA2, "docling")] = {f"imgs/{IMG[3]}.png"}
    res, _ = call([f1, f2], image_ids=[f"imgs/{IMG[3]}.png", IMG[1], f"{IMG[2]}.jpg"])
    assert res["status"] == "ok"
    assert [x["id"] for x in res["found"]] == [IMG[3], IMG[1], IMG[2]]
    assert [x["document"] for x in res["found"]] == ["b.pdf", "a.pdf", "a.pdf"]
    assert len(REQUESTS) == 2
    by_sha = {r["source_sha256"]: r for r in REQUESTS}
    assert sorted(by_sha[SHA1]["names"]) == sorted(
        [f"imgs/{IMG[1]}.jpg", f"imgs/{IMG[2]}.jpg"]
    )
    assert by_sha[SHA2] == {
        "engine": "docling",
        "source_sha256": SHA2,
        "names": [f"imgs/{IMG[3]}.png"],
    }


def test_same_image_in_two_documents_falls_back():
    f1 = add_file("f1", "a.pdf", header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)")
    f2 = add_file("f2", "b.pdf", header(SHA2, "foil") + f"![](imgs/{IMG[1]}.jpg)")
    STORE[(SHA2, "foil")] = {f"imgs/{IMG[1]}.jpg"}  # purged under SHA1 only
    res, _ = call([f1, f2], image_ids=[IMG[1]])
    assert res["status"] == "ok" and res["found"][0]["source_sha256"] == SHA2
    assert [r["source_sha256"] for r in REQUESTS] == [SHA1, SHA2]


def test_missing_is_final_and_cached():
    f = add_file(
        "f1",
        "a.pdf",
        header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg) ![](imgs/{IMG[2]}.jpg)",
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call([f], image_ids=[IMG[1], IMG[2]])
    assert (
        res["status"] == "partial"
        and res["missing"] == [IMG[2]]
        and res["retry"] is False
    )
    assert "do not request" in res["instructions"]
    REQUESTS.clear()
    res, _ = call([f], image_ids=[IMG[2]])
    assert res["status"] == "not_found" and res["missing"] == [IMG[2]]
    assert REQUESTS == []  # negative cache: MarkGate not asked again


def test_unresolved_id_others_still_served():
    f = add_file("f1", "a.pdf", header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call([f], image_ids=[IMG[1], IMG[4], "not-an-id"])
    assert [x["id"] for x in res["found"]] == [IMG[1]]
    assert res["unresolved"] == [IMG[4]] and res["invalid"] == ["not-an-id"]
    assert res["status"] == "partial"


def test_sha_given_by_model_first_then_fallback():
    f = add_file(
        "f1",
        "a.pdf",
        header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg) ![](imgs/{IMG[2]}.jpg)",
    )
    STORE[(SHA2, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[2]}.jpg"}
    res, _ = call(
        [f], image_ids=[IMG[1], IMG[2]], source_sha256=SHA2.upper(), engine="foil"
    )
    assert {x["id"]: x["source_sha256"] for x in res["found"]} == {
        IMG[1]: SHA2,
        IMG[2]: SHA1,
    }


def test_sha_given_without_documents_tries_valve_engines():
    STORE[(SHA1, "docling")] = {f"imgs/{IMG[1]}.png"}
    res, _ = call([], image_ids=[IMG[1]], source_sha256=SHA1)
    assert res["status"] == "ok" and res["found"][0]["mime"] == "image/png"
    assert [r["engine"] for r in REQUESTS] == ["foil", "docling"]
    assert REQUESTS[1]["names"] == [f"imgs/{IMG[1]}.png", f"imgs/{IMG[1]}.jpg"]


def test_invalid_sha():
    res, _ = call([], image_ids=[IMG[1]], source_sha256="abc")
    assert res["status"] == "invalid_sha" and REQUESTS == []


def test_reingested_markdown_header_first():
    # .md exported from MarkGate then uploaded: the header carries the PDF's sha, file_hash the .md's
    f = add_file(
        "f1",
        "export.md",
        header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)",
        meta={"file_hash": SHA_MD, "content_type": "text/markdown"},
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call([f], image_ids=[IMG[1]], file_id="f1")
    assert res["status"] == "ok" and [r["source_sha256"] for r in REQUESTS] == [SHA1]


def test_hash_priority_owui_falls_back_to_header():
    f = add_file(
        "f1",
        "export.md",
        header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)",
        meta={"file_hash": SHA_MD, "content_type": "text/markdown"},
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call(
        [f], image_ids=[f"{IMG[1]}.jpg"], file_id="f1", valves={"hash_priority": "owui"}
    )
    # open-webui's hash first (the .md's own here), with every valve engine accepting .jpg
    assert res["status"] == "ok" and res["found"][0]["source_sha256"] == SHA1
    assert [(r["source_sha256"], r["engine"]) for r in REQUESTS] == [
        (SHA_MD, "foil"),
        (SHA_MD, "docling"),
        (SHA1, "foil"),
    ]


def test_hash_priority_markgate_falls_back_to_file_hash():
    # The header names a sha MarkGate does not have: open-webui's hash is tried next
    f = add_file(
        "f1",
        "report.pdf",
        header(SHA2, "foil") + f"![](imgs/{IMG[1]}.jpg)",
        meta={"file_hash": SHA1},
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call([f], image_ids=[f"{IMG[1]}.jpg"], file_id="f1")
    assert res["status"] == "ok" and res["found"][0]["source_sha256"] == SHA1
    assert [r["source_sha256"] for r in REQUESTS] == [SHA2, SHA1]


def test_markdown_without_markgate_info_is_unresolved():
    f = add_file("f1", "notes.md", f"![](imgs/{IMG[1]}.jpg)")
    res, _ = call([f], image_ids=[IMG[1]])
    assert (
        res["status"] == "not_found"
        and res["unresolved"] == [IMG[1]]
        and REQUESTS == []
    )


def test_file_hash_without_header():
    # No MarkGate header (document ingested before it existed): the sha256 open-webui computed at
    # upload (file.meta.file_hash). Engine unknown: the valve engines are tried.
    f = add_file(
        "f1",
        "report.pdf",
        f"# R\n![](imgs/{IMG[1]}.jpg)",
        meta={"file_hash": SHA1.upper(), "content_type": "application/pdf"},
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call([f], image_ids=[IMG[1]])
    assert res["status"] == "ok" and res["found"][0]["source_sha256"] == SHA1
    # .jpg: docling could also hold it, foil (first valve engine) is tried first
    assert [r["engine"] for r in REQUESTS] == ["foil"]


def test_text_upload_without_header_is_missing():
    # A MarkGate export uploaded without its header: only its own file_hash, unknown to MarkGate.
    # Tried (MarkGate is the judge), then reported missing.
    f = add_file(
        "f1",
        "export.md",
        f"![](imgs/{IMG[1]}.jpg)",
        meta={"file_hash": SHA_MD, "content_type": "text/markdown"},
    )
    res, _ = call([f], image_ids=[f"{IMG[1]}.jpg"])
    assert res["missing"] == [IMG[1]] and res["unresolved"] == []
    assert {r["source_sha256"] for r in REQUESTS} == {SHA_MD}


def test_knowledge_collection_from_model():
    FILES["k1"] = FakeFile(
        "k1", "kb.pdf", header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)"
    )
    KNOWLEDGE["kb"] = ["k1"]
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    model = {"info": {"meta": {"knowledge": [{"type": "collection", "id": "kb"}]}}}
    res, _ = call([], model=model, image_ids=[IMG[1]])
    assert res["status"] == "ok"


def test_auth_error_is_config_error():
    f = add_file("f1", "a.pdf", header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)")
    res, _ = call([f], image_ids=[IMG[1]], api_key="wrong")
    assert res["status"] == "config_error" and res["retry"] is False


def test_s3_down_is_unavailable():
    f = add_file("f1", "a.pdf", header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)")
    MODE["status"] = 503
    res, _ = call([f], image_ids=[IMG[1]])
    assert res["status"] == "cache_unavailable" and res["unavailable"] == [IMG[1]]


def test_unsupported_engine_goes_to_next():
    # engine unknown (file_hash) -> valve engines; the model gives the extension
    f = add_file("f1", "a.pdf", f"![](imgs/{IMG[1]}.png)", meta={"file_hash": SHA1})
    STORE[(SHA1, "docling")] = {f"imgs/{IMG[1]}.png"}
    res, _ = call([f], image_ids=[f"imgs/{IMG[1]}.png"])
    # foil only accepts .jpg: the .png id is never sent to foil (would be a 422 for the request)
    assert res["status"] == "ok" and [r["engine"] for r in REQUESTS] == ["docling"]


def test_limit_skips_extra_ids():
    res, _ = call([], image_ids=[IMG[i] for i in range(1, 6)] + ["a" * 16, "b" * 16])
    assert len(res["skipped"]) == 1


def test_tool_spec_like_open_webui():
    """Mimic open-webui's get_functions_from_tool + docstring parsing: one public tool, params documented."""
    t = tool_module.Tools()
    public = [
        n
        for n in dir(t)
        if callable(getattr(t, n))
        and not n.startswith("_")
        and not isinstance(getattr(t, n), type)
    ]
    assert public == ["get_document_images"]
    doc = t.get_document_images.__doc__
    for p in ("image_ids", "file_id", "source_sha256", "engine"):
        assert f":param {p}:" in doc


def test_retry_flag_only_for_skipped():
    f = add_file(
        "f1",
        "a.pdf",
        header(SHA1, "foil")
        + " ".join(f"![](imgs/{IMG[i]}.jpg)" for i in range(1, 6))
        + f" ![](imgs/{'a' * 16}.jpg) ![](imgs/{'b' * 16}.jpg)",
    )
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[i]}.jpg" for i in range(1, 6)} | {
        f"imgs/{'a' * 16}.jpg"
    }
    res, _ = call([f], image_ids=[IMG[i] for i in range(1, 6)] + ["a" * 16, "b" * 16])
    assert (
        res["retry"] is True and res["skipped"] == ["b" * 16] and len(res["found"]) == 6
    )
    res, _ = call([f], image_ids=["b" * 16])
    assert res["retry"] is False and res["missing"] == ["b" * 16]


# ------------------------------------------------------------------------------------------------
# file_id given by the model
# ------------------------------------------------------------------------------------------------


def kb_model(*knowledge_ids):
    return {
        "info": {
            "meta": {
                "knowledge": [{"type": "collection", "id": k} for k in knowledge_ids]
            }
        }
    }


def test_file_id_is_used_without_search():
    FILES["k1"] = FakeFile(
        "k1", "a.pdf", f"![](imgs/{IMG[1]}.jpg)", {"file_hash": SHA1}
    )
    FILES["k2"] = FakeFile(
        "k2", "b.pdf", f"![](imgs/{IMG[1]}.jpg)", {"file_hash": SHA2}
    )
    KNOWLEDGE["kb"] = ["k1", "k2"]
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    STORE[(SHA2, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call(model=kb_model("kb"), image_ids=[f"imgs/{IMG[1]}.jpg"], file_id="k2")
    assert res["status"] == "ok" and res["found"][0]["document"] == "b.pdf"
    assert [r["source_sha256"] for r in REQUESTS] == [SHA2]
    assert "knowledge_files" not in CALLS  # no search
    assert "has_access_to_file" not in CALLS  # in a knowledge base of the conversation


def test_file_id_outside_conversation_needs_read_access():
    add_file("x1", "other.pdf", "", meta={"file_hash": SHA1}, user_id="someone")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call(image_ids=[f"{IMG[1]}.jpg"], file_id="x1")
    assert res["unresolved"] == [IMG[1]] and REQUESTS == []
    READABLE.add(("u1", "x1"))  # shared with the user (open-webui's access rules)
    res, _ = call(image_ids=[f"{IMG[1]}.jpg"], file_id="x1")
    assert res["status"] == "ok"


def test_file_id_access_checked_once():
    add_file("x1", "other.pdf", "", meta={"file_hash": SHA1}, user_id="someone")
    READABLE.add(("u1", "x1"))
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg", f"imgs/{IMG[2]}.jpg"}
    res, _ = call(image_ids=[f"{IMG[1]}.jpg", f"{IMG[2]}.jpg"], file_id="x1")
    assert res["status"] == "ok" and len(REQUESTS) == 1
    assert CALLS["has_access_to_file"] == 1 and CALLS["get_file_by_id"] == 1


def test_wrong_file_id_falls_back_to_search():
    named = add_file("f2", "b.pdf", "no image here", meta={"file_hash": SHA2})
    f1 = add_file("f1", "a.pdf", f"![](imgs/{IMG[1]}.jpg)", meta={"file_hash": SHA1})
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call([named, f1], image_ids=[f"{IMG[1]}.jpg"], file_id="f2")
    assert res["status"] == "ok" and res["found"][0]["document"] == "a.pdf"
    # the named file first (engine unknown: every valve engine), then the search's hit
    assert [(r["source_sha256"], r["engine"]) for r in REQUESTS] == [
        (SHA2, "foil"),
        (SHA2, "docling"),
        (SHA1, "foil"),
    ]


def test_unknown_file_id_falls_back_to_search():
    f = add_file("f1", "a.pdf", header(SHA1, "foil") + f"![](imgs/{IMG[1]}.jpg)")
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call([f], image_ids=[IMG[1]], file_id="does-not-exist")
    assert res["status"] == "ok"


# ------------------------------------------------------------------------------------------------
# Search: conversation first (attached files, file ids seen in the messages), knowledge last
# ------------------------------------------------------------------------------------------------

M1 = "11111111-2222-3333-4444-555555555555"


def tool_messages(file_id, text):
    return [
        {"role": "user", "content": "question"},
        {
            "role": "assistant",
            "tool_calls": [{"function": {"name": "view_file", "arguments": "{}"}}],
        },
        {"role": "tool", "content": json.dumps({"id": file_id, "content": text})},
        {"role": "user", "content": "show me the picture"},
    ]


def test_file_seen_in_messages_before_knowledge():
    add_file(M1, "seen.pdf", f"![](imgs/{IMG[1]}.jpg)", meta={"file_hash": SHA1})
    FILES["k1"] = FakeFile(
        "k1", "kb.pdf", f"![](imgs/{IMG[1]}.jpg)", {"file_hash": SHA2}
    )
    KNOWLEDGE["kb"] = ["k1"]
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    STORE[(SHA2, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call(
        model=kb_model("kb"),
        image_ids=[f"{IMG[1]}.jpg"],
        messages=tool_messages(M1, f"... ![](imgs/{IMG[1]}.jpg) ..."),
    )
    assert res["status"] == "ok" and res["found"][0]["document"] == "seen.pdf"
    assert "knowledge_files" not in CALLS  # knowledge bases never scanned


def test_file_seen_in_messages_not_readable_is_skipped():
    add_file(
        M1, "seen.pdf", f"![](imgs/{IMG[1]}.jpg)", {"file_hash": SHA1}, user_id="other"
    )
    FILES["k1"] = FakeFile(
        "k1", "kb.pdf", f"![](imgs/{IMG[1]}.jpg)", {"file_hash": SHA2}
    )
    KNOWLEDGE["kb"] = ["k1"]
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    STORE[(SHA2, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call(
        model=kb_model("kb"),
        image_ids=[f"{IMG[1]}.jpg"],
        messages=tool_messages(M1, f"![](imgs/{IMG[1]}.jpg)"),
    )
    assert res["status"] == "ok" and res["found"][0]["document"] == "kb.pdf"
    assert [r["source_sha256"] for r in REQUESTS] == [SHA2]


def test_one_hit_is_enough():
    for i in range(1, 5):
        FILES[f"k{i}"] = FakeFile(
            f"k{i}", f"{i}.pdf", f"![](imgs/{IMG[1]}.jpg)", {"file_hash": f"{i}" * 64}
        )
    KNOWLEDGE["kb"] = [f"k{i}" for i in range(1, 5)]
    STORE[(SHA1, "foil")] = {f"imgs/{IMG[1]}.jpg"}
    res, _ = call(model=kb_model("kb"), image_ids=[f"{IMG[1]}.jpg"])
    assert res["status"] == "ok" and len(REQUESTS) == 1
