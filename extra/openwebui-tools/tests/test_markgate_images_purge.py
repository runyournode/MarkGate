"""Tests for markgate_images_purge.py: pure functions + purge runs against fake Open WebUI APIs."""

import asyncio
import copy
import importlib.util
import json
import time
import types
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "markgate_images_purge.py"
spec = importlib.util.spec_from_file_location("markgate_images_purge", PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

DAY = 86400


def img(fid):
    return {"type": "input_image", "image_url": f"/api/v1/files/{fid}/content"}


def result_text(*ids):
    found = [{"id": i, "document": "d.pdf", "image": "[image]"} for i in ids]
    return {"type": "input_text", "text": json.dumps({"status": "ok", "found": found})}


def output(tool_files=("f1", "f2"), other_files=("f3",)):
    return [
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "get_document_images",
            "arguments": "{}",
        },
        {
            "type": "function_call",
            "call_id": "c2",
            "name": "other_tool",
            "arguments": "{}",
        },
        {
            "type": "function_call_output",
            "call_id": "c1",
            "output": [
                result_text(*[f"id{f}" for f in tool_files]),
                *map(img, tool_files),
            ],
        },
        {
            "type": "function_call_output",
            "call_id": "c2",
            "output": [{"type": "input_text", "text": "x"}, *map(img, other_files)],
        },
        {"type": "message", "content": [{"type": "output_text", "text": "answer"}]},
    ]


# ------------------------------------------------------------------------------------------------
# Pure functions
# ------------------------------------------------------------------------------------------------


def test_only_images_of_the_tool_are_referenced():
    assert mod.tool_image_file_ids(output()) == {"f1", "f2"}
    assert mod.tool_image_file_ids(None) == set()


def test_expire_replaces_selected_images_with_a_note_naming_the_image():
    original = output()
    new, n = mod.expire_images(original, {"f2", "f3"})
    assert n == 1  # f3 belongs to another tool: untouched
    parts = new[2]["output"]
    assert parts[1] == img("f1")
    assert parts[2] == {"type": "input_text", "text": mod.note("idf2")}
    assert new[3] == original[3] and new[4] == original[4]
    assert original[2]["output"][2] == img("f2")  # input not mutated


def test_expire_without_parsable_result_text():
    out = output()
    out[2]["output"][0] = {"type": "input_text", "text": "truncated {"}
    new, n = mod.expire_images(out, {"f1"})
    assert n == 1
    assert new[2]["output"][1] == {"type": "input_text", "text": mod.note(None)}


def test_dict_image_url_form():
    out = output()
    out[2]["output"][1] = {
        "type": "input_image",
        "image_url": {"url": "/api/v1/files/f1/content"},
    }
    assert mod.tool_image_file_ids(out) == {"f1", "f2"}
    assert mod.expire_images(out, {"f1"})[1] == 1


# ------------------------------------------------------------------------------------------------
# Fake Open WebUI
# ------------------------------------------------------------------------------------------------


class World:
    def __init__(self):
        self.now = time.time()
        self.files: dict[str, types.SimpleNamespace] = {}
        self.chats: dict[
            str, dict
        ] = {}  # id -> {user_id, created_at, updated_at, share_id, messages}
        self.deleted: list[str] = []
        self.searches = 0
        self.chat_pages = 0
        self.fail_upsert: set[tuple[str, str]] = set()

    def add_file(
        self, fid, age_days, chat="A", msg="m1", user="u1", name="generated-image.jpg"
    ):
        data = {"chat_id": chat, "message_id": msg, "session_id": "s"} if chat else {}
        self.files[fid] = types.SimpleNamespace(
            id=fid,
            user_id=user,
            filename=name,
            created_at=int(self.now - age_days * DAY),
            meta={"size": 100, "data": data},
        )

    def add_chat(self, cid, messages, age_days=0, user="u1", share_id=None):
        t = int(self.now - age_days * DAY)
        self.chats[cid] = {
            "user_id": user,
            "created_at": t,
            "updated_at": t,
            "share_id": share_id,
            "messages": {
                mid: {"id": mid, "content": f"c-{mid}", "output": out}
                for mid, out in messages.items()
            },
        }

    def api(self):
        world = self

        class Files:
            @staticmethod
            async def search_files(filename, skip, limit):
                world.searches += 1
                assert filename == "generated-image.*"
                hits = [
                    f
                    for f in world.files.values()
                    if f.filename.startswith("generated-image.")
                ]
                hits.sort(key=lambda f: -f.created_at)
                return hits[skip : skip + limit]

        class Chats:
            @staticmethod
            async def get_chats_by_user_id(user_id, filter, skip, limit):
                world.chat_pages += 1
                assert (
                    filter["order_by"] == "created_at" and filter["direction"] == "asc"
                )
                rows = [
                    (cid, c)
                    for cid, c in world.chats.items()
                    if c["user_id"] == user_id
                    and c["updated_at"] > filter["updated_at"]
                ]
                rows.sort(key=lambda r: (r[1]["created_at"], r[0]))
                items = [
                    types.SimpleNamespace(
                        id=cid,
                        share_id=c["share_id"],
                        chat={"history": {"messages": copy.deepcopy(c["messages"])}},
                    )
                    for cid, c in rows[skip : skip + limit]
                ]
                return types.SimpleNamespace(items=items, total=len(rows))

            @staticmethod
            async def get_message_by_id_and_message_id(chat_id, message_id):
                m = world.chats.get(chat_id, {}).get("messages", {}).get(message_id)
                return copy.deepcopy(m) if m else None

            @staticmethod
            async def upsert_message_to_chat_by_id_and_message_id(
                chat_id, message_id, message, touch=True
            ):
                if (chat_id, message_id) in world.fail_upsert:
                    return None
                assert touch is False and message["content"] == f"c-{message_id}"
                world.chats[chat_id]["messages"][message_id].update(message)
                return object()

        class Users:
            @staticmethod
            async def get_user_by_id(user_id):
                return types.SimpleNamespace(id=user_id, role="user")

        async def delete(request, id, user, db):
            assert user.id == world.files[id].user_id and db is None
            world.deleted.append(id)
            del world.files[id]

        return {"files": Files, "chats": Chats, "users": Users, "delete": delete}

    def out(self, cid, mid):
        return self.chats[cid]["messages"][mid]["output"]


def run(world, **kw):
    params = {"retention_days": 7, "scan_window_days": 30, "chat_page_size": 50} | kw
    return asyncio.run(mod.purge(None, api=world.api(), **params))


def notes(world, cid, mid):
    return [
        p["text"] for p in world.out(cid, mid)[2]["output"] if p["type"] == "input_text"
    ][1:]


# ------------------------------------------------------------------------------------------------
# Purge runs
# ------------------------------------------------------------------------------------------------


def test_purges_old_tool_images_repairs_the_chat_and_keeps_the_rest():
    w = World()
    w.add_file("f1", 10)
    w.add_file("f2", 10)
    w.add_file("f3", 10)  # other tool, same message
    w.add_file("f4", 1, msg="m2")  # too recent
    w.add_chat("A", {"m1": output(), "m2": output(("f4",), ())}, age_days=10)

    stats = run(w)

    assert sorted(w.deleted) == ["f1", "f2"]
    assert notes(w, "A", "m1") == [mod.note("idf1"), mod.note("idf2")]
    assert w.out("A", "m1")[3]["output"][1] == img("f3")
    assert w.out("A", "m2") == output(("f4",), ())
    assert stats["candidates"] == 3 and stats["tool_images"] == 2
    assert stats["files_deleted"] == 2 and stats["bytes_deleted"] == 200
    assert stats["messages_repaired"] == 1 and stats["copies_repaired"] == 0
    assert stats["kept_other"] == 1 and stats["errors"] == 0


def test_clones_are_repaired_too():
    w = World()
    w.add_file("f1", 10)
    w.add_chat("A", {"m1": output(("f1",), ())}, age_days=10)
    w.add_chat("A-clone", {"m1": output(("f1",), ())}, age_days=2)
    w.add_chat("A-clone-of-clone", {"m1": output(("f1",), ())}, age_days=1)

    stats = run(w)

    assert w.deleted == ["f1"]
    for cid in ("A", "A-clone", "A-clone-of-clone"):
        assert notes(w, cid, "m1") == [mod.note("idf1")]
    assert stats["messages_repaired"] == 1 and stats["copies_repaired"] == 2


def test_clone_of_a_deleted_chat_is_repaired_not_orphaned():
    w = World()
    w.add_file("f1", 10)
    w.add_chat("A-clone", {"m1": output(("f1",), ())}, age_days=2)  # "A" was deleted
    stats = run(w)
    assert w.deleted == ["f1"] and notes(w, "A-clone", "m1") == [mod.note("idf1")]
    assert stats["copies_repaired"] == 1 and stats["kept_orphans"] == 0


def test_chats_of_other_users_and_old_chats_are_not_scanned():
    w = World()
    w.add_file("f1", 10)
    w.add_chat("A", {"m1": output(("f1",), ())}, age_days=10)
    w.add_chat(
        "B", {"m1": output(("f1",), ())}, user="u2"
    )  # cannot happen without a share
    w.chats["old"] = {
        **copy.deepcopy(w.chats["A"]),
        "updated_at": int(w.now - 50 * DAY),
    }
    run(w)
    assert w.out("B", "m1") == output(("f1",), ())
    assert w.out("old", "m1") == output(("f1",), ())


def test_shared_chat_images_kept_unless_enabled():
    w = World()
    w.add_file("f1", 10)
    w.add_chat("A", {"m1": output(("f1",), ())}, age_days=10, share_id="s1")
    stats = run(w)
    assert (
        stats["kept_shared"] == 1
        and not w.deleted
        and w.out("A", "m1") == output(("f1",), ())
    )
    stats = run(w, purge_shared_chats=True)
    assert w.deleted == ["f1"] and stats["files_deleted"] == 1


def test_orphans_kept_unless_enabled():
    w = World()
    w.add_file("f1", 10, chat="gone")
    assert run(w)["kept_orphans"] == 1 and not w.deleted
    stats = run(w, purge_orphans=True)
    assert stats["orphans_deleted"] == 1 and w.deleted == ["f1"]


def test_other_tools_images_kept_even_with_orphans_enabled():
    w = World()
    w.add_file("gen", 10, msg="m9")  # image generation in chat A
    w.add_file("loose", 10, chat=None)  # no chat metadata
    w.add_file(
        "stale", 10, chat="C", msg="m1"
    )  # chat exists but not updated since: still not ours
    w.add_chat("A", {"m9": [{"type": "message", "content": []}]}, age_days=10)
    w.add_chat("C", {"m1": [{"type": "message", "content": []}]}, age_days=60)
    stats = run(w, purge_orphans=True)
    assert stats["kept_other"] == 3 and not w.deleted


def test_dry_run_changes_nothing():
    w = World()
    w.add_file("f1", 10)
    w.add_file("o1", 10, chat="gone")
    w.add_chat("A", {"m1": output(("f1",), ())}, age_days=10)
    before = copy.deepcopy(w.chats)
    stats = run(w, dry_run=True, purge_orphans=True)
    assert w.chats == before and not w.deleted
    assert stats["files_deleted"] == 2 and stats["messages_repaired"] == 1


def test_failed_rewrite_keeps_the_file_referenced_by_it():
    w = World()
    w.add_file("f1", 10)
    w.add_file("f2", 10, msg="m2")
    w.add_chat("A", {"m1": output(("f1",), ()), "m2": output(("f2",), ())}, age_days=10)
    w.add_chat("A-clone", {"m1": output(("f1",), ())}, age_days=2)
    w.fail_upsert = {("A-clone", "m1")}
    stats = run(w)
    assert w.deleted == ["f2"] and stats["errors"] == 1


def test_scan_window_and_paging():
    w = World()
    for i in range(5):
        w.add_file(f"new{i}", 1, msg=f"n{i}")
    w.add_file("f1", 10)
    w.add_file("ancient", 100, msg="old")
    w.add_chat("A", {"m1": output(("f1",), ())}, age_days=10)
    for i in range(12):  # enough chats for several overlapping pages
        w.add_chat(f"Z{i:02d}", {"m": []}, age_days=5 - i * 0.1)
    w.add_chat("A-clone", {"m1": output(("f1",), ())}, age_days=0)  # last page
    stats = run(w, page_size=2, chat_page_size=6)
    assert w.deleted == ["f1"]  # "ancient" is before the scan window
    assert stats["candidates"] == 1 and stats["copies_repaired"] == 1
    assert w.searches == 4


# ------------------------------------------------------------------------------------------------
# Pipe
# ------------------------------------------------------------------------------------------------


def body(text):
    return {"messages": [{"role": "user", "content": text}]}


def test_pipe_runs_a_purge_and_reports(monkeypatch):
    calls = []

    async def fake_purge(request, **kw):
        calls.append(kw)
        return {"files_deleted": 3, "bytes_deleted": 300}

    monkeypatch.setattr(mod, "purge", fake_purge)
    pipe = mod.Pipe()
    pipe.valves.retention_days = 3
    out = asyncio.run(pipe.pipe(body("purge"), __user__={"role": "admin"}))
    assert calls[0]["retention_days"] == 3 and calls[0]["dry_run"] is False
    assert "| files deleted | 3 |" in out

    out = asyncio.run(
        pipe.pipe(
            body([{"type": "text", "text": "please DRY-RUN"}]),
            __user__={"role": "admin"},
        )
    )
    assert calls[1]["dry_run"] is True and "| files that would be deleted | 3 |" in out


class FakeRedis:
    """The two calls the lock makes, on one shared dict (= one Redis for every instance)."""

    def __init__(self, store=None, fail=False):
        self.store = {} if store is None else store
        self.fail = fail

    async def set(self, key, value, nx=False, ex=None):
        if self.fail:
            raise ConnectionError("redis down")
        assert nx and ex == mod._LOCK_TTL_S
        if key in self.store:
            return None
        self.store[key] = value
        return True

    async def eval(self, script, numkeys, key, token):
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0


def instance(redis):
    """A request of an Open WebUI instance whose app.state.redis is `redis`."""
    return types.SimpleNamespace(
        app=types.SimpleNamespace(state=types.SimpleNamespace(redis=redis))
    )


def test_one_purge_at_a_time_across_instances(monkeypatch):
    shared: dict = {}
    seen = []

    async def scenario():
        async with mod.exclusive(instance(FakeRedis(shared))) as first:
            seen.append(first)
            # another instance: its own process lock is free, the Redis key is not
            mod._running = asyncio.Lock()
            async with mod.exclusive(instance(FakeRedis(shared))) as second:
                seen.append(second)
        seen.append(shared == {})

    monkeypatch.setattr(mod, "_running", asyncio.Lock())
    asyncio.run(scenario())
    assert seen == [True, False, True], "second refused, key released after the first"


def test_the_lock_does_not_release_a_key_taken_by_someone_else():
    shared: dict = {}

    async def scenario():
        async with mod.exclusive(instance(FakeRedis(shared))):
            shared[mod._lock_key()] = "expired-then-taken-by-another-instance"
        return dict(shared)

    assert asyncio.run(scenario()) == {
        mod._lock_key(): "expired-then-taken-by-another-instance"
    }


def test_without_redis_or_redis_down_the_process_lock_still_holds():
    async def scenario(request):
        out = []
        async with mod.exclusive(request) as a:
            out.append(a)
            async with mod.exclusive(request) as b:  # same process
                out.append(b)
        return out

    for request in (None, instance(None), instance(FakeRedis(fail=True))):
        assert asyncio.run(scenario(request)) == [True, False]


def test_pipe_refuses_while_another_instance_purges(monkeypatch):
    async def fake_purge(request, **kw):
        raise AssertionError("must not run")

    monkeypatch.setattr(mod, "purge", fake_purge)
    busy = FakeRedis({mod._lock_key(): "other-instance"})
    out = asyncio.run(
        mod.Pipe().pipe(
            body("purge"), __user__={"role": "admin"}, __request__=instance(busy)
        )
    )
    assert out == "A MarkGate images purge is already running."


def test_pipe_never_purges_for_tasks_or_non_admins(monkeypatch):
    async def fake_purge(request, **kw):
        raise AssertionError("must not run")

    monkeypatch.setattr(mod, "purge", fake_purge)
    pipe = mod.Pipe()
    assert asyncio.run(
        pipe.pipe(body("x"), __user__={"role": "admin"}, __task__="title_generation")
    )
    assert "Only an admin" in asyncio.run(
        pipe.pipe(body("x"), __user__={"role": "user"})
    )
    assert "Only an admin" in asyncio.run(pipe.pipe(body("x")))
