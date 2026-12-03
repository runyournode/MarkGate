"""Access tracking (retention/tracking.py) against a real Redis: what each kind of request
records, with the Redis clock, and that tracking never fails a request."""

import asyncio
import json

from redis.asyncio import Redis

from retention import tracking
from retention_redis import needs_redis, run
from storage import redis_manager

H = "a" * 64
INFO = tracking.ProcessingInfo(
    backend="foil",
    images_root=f"documents/{H}/foil",
    content_addressed=True,
    version="foil",
    filename="report.pdf",
)


@needs_redis
def test_touch_hit_and_processed_record_what_the_index_needs():
    async def test(client: Redis):
        seconds, _ = await client.time()
        await tracking.touch(H, "foil/k=v")
        await tracking.hit(H, "foil/k=v", INFO, 12.4)
        await tracking.hit(H, "foil/k=v", INFO, 7.6)
        await tracking.processed(
            H,
            "foil",
            INFO,
            upstream_ms=1500.2,
            wall_ms=1600,
            stored_bytes=4096,
            forced=False,
        )

        member = f"{H}|foil/k=v"
        access = await client.zscore(tracking.P_ACCESS, member)
        assert access is not None and abs(access - seconds) < 5  # Redis clock
        assert await client.hget(tracking.P_HITS, member) == "2"
        assert await client.hget(tracking.P_HIT_MS, member) == "20"
        assert (
            json.loads(await client.hget(tracking.P_INFO, member))["backend"] == "foil"
        )
        assert await client.zscore(tracking.IMG_ACCESS, f"{H}|foil") is not None

        (raw,) = await client.lrange(tracking.EVENTS, 0, -1)
        event = tracking.parse_event(raw)
        assert event is not None and abs(event.ts - seconds) < 5
        assert event.data == {
            "kind": "processed",
            "member": f"{H}|foil",
            "upstream_ms": 1500,
            "wall_ms": 1600,
            "stored_bytes": 4096,
            "forced": False,
        }

    run(test)


@needs_redis
def test_last_access_never_goes_back():
    async def test(client: Redis):
        member = f"{H}|foil"
        future = 4_000_000_000
        await client.zadd(tracking.P_ACCESS, {member: future})
        await tracking.touch(H, "foil")
        assert await client.zscore(tracking.P_ACCESS, member) == future

    run(test)


@needs_redis
def test_processing_not_stored_does_not_touch_its_images_folder():
    async def test(client: Redis):
        await tracking.processed(
            H, "foil", INFO, upstream_ms=1, wall_ms=1, stored_bytes=None, forced=True
        )
        assert await client.zcard(tracking.IMG_ACCESS) == 0
        (raw,) = await client.lrange(tracking.EVENTS, 0, -1)
        event = tracking.parse_event(raw)
        assert event is not None
        assert event.data["stored_bytes"] is None and event.data["forced"] is True

    run(test)


@needs_redis
def test_images_lookup():
    async def test(client: Redis):
        await tracking.images_lookup(H, "foil", found=0, missing=3)
        assert await client.zcard(tracking.IMG_ACCESS) == 0
        await tracking.images_lookup(H, "foil", found=2, missing=0)
        assert await client.zscore(tracking.IMG_ACCESS, f"{H}|foil") is not None
        (raw,) = await client.lrange(tracking.EVENTS, 0, -1)
        event = tracking.parse_event(raw)
        assert event is not None
        assert event.data == {
            "kind": "images_missing",
            "member": f"{H}|foil",
            "names": 3,
        }

    run(test)


def test_tracking_never_fails_a_request(monkeypatch):
    class Down:
        def register_script(self, script):
            async def call(*args, **kwargs):
                raise ConnectionError("down")

            return call

    class Slow:
        def register_script(self, script):
            async def call(*args, **kwargs):
                await asyncio.sleep(10)

            return call

    monkeypatch.setattr(tracking, "TRACKING_TIMEOUT_S", 0.05)
    for client in (Down(), Slow()):
        monkeypatch.setattr(redis_manager, "_client", client)
        asyncio.run(tracking.touch(H, "foil"))
        asyncio.run(tracking.hit(H, "foil", INFO, 1))


def test_member_split_keeps_a_signature_with_bars():
    assert tracking.split_member(f"{H}|foil/a=b|c") == (H, "foil/a=b|c")


def test_requests_report_touch_then_processed_then_hit(s3, monkeypatch):
    """A miss reports the processing (with its stored size), the next request a hit; both touch
    the processing before its cache is read."""
    from contextlib import asynccontextmanager
    from enum import Enum

    from fastapi import BackgroundTasks

    import services
    from schemas import ExternalDocumentRequestHeaders, ProcessedDocument
    from test_services import make_foil_config

    calls: list[tuple] = []

    async def touch(file_hash, signature):
        calls.append(("touch", signature, "content.md" in str(s3.objects)))

    async def hit(file_hash, signature, info, duration_ms):
        calls.append(("hit", signature, info.content_addressed))

    async def processed(file_hash, signature, info, **kw):
        calls.append(("processed", signature, kw["stored_bytes"], kw["forced"]))

    async def upstream(**kwargs):
        return ProcessedDocument(
            page_content="# md", images={"imgs/0123456789abcdef.jpg": b"jpg"}
        )

    @asynccontextmanager
    async def no_lock(*args):
        yield

    async def direct(work, *args, **kwargs):
        return await work

    monkeypatch.setattr(tracking, "touch", touch)
    monkeypatch.setattr(tracking, "hit", hit)
    monkeypatch.setattr(tracking, "processed", processed)
    monkeypatch.setattr(services, "call_upstream_backend", upstream)
    monkeypatch.setattr(services, "processing_lock", no_lock)
    monkeypatch.setattr(services, "run_unless_abandoned", direct)

    async def request():
        await services.resolve_request(
            ExternalDocumentRequestHeaders.model_validate(
                {"Content-Type": "application/pdf", "X-Filename": "f.pdf"}
            ),
            Enum("V", {"V1": "foil"}).V1,
            make_foil_config(),
            BackgroundTasks(),
            "key-1234",
            b"%PDF-1.4 tracked",
            False,
        )
        await asyncio.sleep(0)  # let the spawned tracking task run

    asyncio.run(request())
    asyncio.run(request())
    stored = (
        len(b"jpg")
        + len(b"imgs/0123456789abcdef.jpg")
        + len(
            b"# md"
        )  # no metadata: call_upstream_backend (which stamps it) is replaced
    )
    assert calls == [
        ("touch", "foil", False),
        ("processed", "foil", stored, False),
        ("touch", "foil", True),
        ("hit", "foil", True),
    ]
