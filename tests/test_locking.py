"""Processing lock, waiters registry and client-disconnect handling, against a real Redis.

Skipped unless MARKGATE_TEST_REDIS_URL points to a disposable Redis / Valkey, e.g.:

    docker run -d --rm --name mg-test-valkey -p 127.0.0.1:16379:6379 valkey/valkey:9.0.1-alpine3.23
    MARKGATE_TEST_REDIS_URL=redis://127.0.0.1:16379/0 uv run pytest tests/test_locking.py

Every test uses its own lock names. Two Redis clients stand for two MarkGate instances where
the point is that they share nothing but Redis.
"""

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from enum import Enum

import httpx
import pytest
from redis.asyncio import Redis

import locking
import services
from backends.foil import FoilConfig
from locking import (
    ClientDisconnected,
    count_waiters,
    processing_lock,
    run_unless_abandoned,
    waiters_key,
)
from schemas import Metadata, ProcessedDocument
from storage import redis_manager

REDIS_URL = os.environ.get("MARKGATE_TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(
    not REDIS_URL, reason="MARKGATE_TEST_REDIS_URL not set (disposable Redis needed)"
)

V1 = Enum("V", {"V1": "v1"}).V1


@pytest.fixture(autouse=True)
def fast_timings(monkeypatch):
    monkeypatch.setattr(locking, "LOCK_POLL_S", 0.02)
    monkeypatch.setattr(locking, "WAITER_REFRESH_S", 0.5)
    monkeypatch.setattr(locking, "ORPHAN_CHECK_S", 0.1)
    monkeypatch.setattr(locking, "RENEW_RETRY_S", 0.2)
    monkeypatch.setattr(locking.settings, "redis_lock_timeout", 30)
    monkeypatch.setattr(locking.settings, "redis_blocking_timeout", 30)
    monkeypatch.setattr(locking.settings, "cancel_upstream_on_client_disconnect", True)


@pytest.fixture(autouse=True)
def clean_test_keys():
    """Leave nothing behind in the shared Redis (every key here contains ":test-")."""
    yield
    import redis

    assert REDIS_URL
    client = redis.Redis.from_url(REDIS_URL)
    try:
        for key in client.scan_iter("*:test-*"):
            client.delete(key)
    finally:
        client.close()


def run(test: Callable[[Redis], Awaitable[None]]) -> None:
    """Run `test` in a fresh event loop with redis_manager pointing at the test Redis."""

    async def main() -> None:
        assert REDIS_URL
        client = Redis.from_url(REDIS_URL, decode_responses=True)
        redis_manager.client = client
        try:
            await test(client)
        finally:
            await client.aclose()

    asyncio.run(main())


def run_ttl_sensitive(
    test: Callable[[Redis], Awaitable[None]], margin_s: float
) -> None:
    """run(), for a test whose lock must outlive TTLs renewed with `margin_s` to spare.

    Redis (and Valkey) expire keys on the wall clock, which a VM may step forward at once (WSL2
    resyncing with the host: +1.8 s seen): a TTL then runs out early, through no fault of the
    lock. A failure that comes with a step larger than the margin is skipped, not failed."""
    wall, mono = time.time(), time.monotonic()
    try:
        run(test)
    except AssertionError:
        step = (time.time() - wall) - (time.monotonic() - mono)
        if abs(step) >= margin_s:
            pytest.skip(
                f"wall clock stepped {step:+.1f} s: Redis expired the TTL early"
            )
        raise


def lock_name() -> str:
    return f"lock:processing:test-{uuid.uuid4().hex}:foil"


async def wait_until(predicate: Callable[[], Awaitable[bool]], timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while not await predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


async def wait_held_then_waiting(client: Redis, name: str, waiters: int | None = None):
    """Wait until `name` is held (or, with `waiters`, until that many requests wait for it):
    the order of concurrent requests is waited for, never assumed after a fixed sleep (a slow
    first Redis round trip would let the second request take the lock first)."""

    async def reached() -> bool:
        if waiters is None:
            return bool(await client.exists(name))
        return await client.zcard(waiters_key(name)) == waiters

    await wait_until(reached)


# ---------------------------------------------------------------------------
# The lock itself
# ---------------------------------------------------------------------------


class TestProcessingLock:
    def test_one_holder_at_a_time_across_instances(self):
        """20 holders over two independent Redis clients (two instances): never two inside."""
        name = lock_name()
        inside = 0
        max_inside = 0
        done = 0

        async def holder(client: Redis):
            nonlocal inside, max_inside, done
            # The module-level client is swapped per call: each lock object carries its own
            # client from creation, so alternating them mimics separate instances.
            redis_manager.client = client
            async with processing_lock(name, asyncio.Event()):
                inside += 1
                max_inside = max(max_inside, inside)
                await asyncio.sleep(0.01)
                inside -= 1
            done += 1

        async def test(client_a: Redis):
            assert REDIS_URL
            client_b = Redis.from_url(REDIS_URL, decode_responses=True)
            try:
                await asyncio.gather(
                    *(holder(client_a if i % 2 else client_b) for i in range(20))
                )
            finally:
                redis_manager.client = client_a
                await client_b.aclose()
            assert await client_a.exists(name) == 0
            assert await client_a.exists(waiters_key(name)) == 0

        run(test)
        assert (max_inside, done) == (1, 20)

    def test_ttl_renewed_while_held(self, monkeypatch):
        """A 5 s TTL (renewed every 1.7 s) held for 6 s: renewed, never taken by another
        meanwhile, released at the end."""
        monkeypatch.setattr(locking.settings, "redis_lock_timeout", 5)
        name = lock_name()

        async def test(client: Redis):
            async with processing_lock(name, asyncio.Event()):
                for _ in range(12):
                    await asyncio.sleep(0.5)
                    assert await client.pttl(name) > 0
                    intruder = client.lock(name, timeout=5)
                    assert not await intruder.acquire(blocking=False)
            assert await client.exists(name) == 0

        run_ttl_sensitive(test, margin_s=3.3)

    def test_renewal_survives_a_redis_hiccup(self, monkeypatch):
        """The first two renewals fail (connection error): retried 0.2 s later, the lock is
        kept (5 s TTL: renewed after 1.7 + 0.2 + 0.2 s)."""
        monkeypatch.setattr(locking.settings, "redis_lock_timeout", 5)
        name = lock_name()
        failures = 0
        real_extend = locking.Lock.extend

        async def flaky_extend(self, *args, **kwargs):
            nonlocal failures
            if failures < 2:
                failures += 1
                raise ConnectionError("Redis hiccup")
            return await real_extend(self, *args, **kwargs)

        monkeypatch.setattr(locking.Lock, "extend", flaky_extend)

        async def test(client: Redis):
            async with processing_lock(name, asyncio.Event()):
                await asyncio.sleep(6)  # beyond the 5 s TTL
                assert await client.pttl(name) > 0
            assert await client.exists(name) == 0

        run_ttl_sensitive(test, margin_s=2.9)
        assert failures == 2

    def test_blocking_timeout_raises_lock_error(self, monkeypatch):
        from redis.exceptions import LockError

        monkeypatch.setattr(locking.settings, "redis_blocking_timeout", 0.3)
        name = lock_name()

        async def test(client: Redis):
            async with processing_lock(name, asyncio.Event()):
                with pytest.raises(LockError):
                    async with processing_lock(name, asyncio.Event()):
                        pass
            assert await client.zcard(waiters_key(name)) == 0

        run(test)


# ---------------------------------------------------------------------------
# Waiters registry
# ---------------------------------------------------------------------------


class TestWaiters:
    def test_a_waiter_is_counted_then_unregistered_once_it_holds(self):
        name = lock_name()

        async def test(client: Redis):
            release = asyncio.Event()

            async def owner():
                async with processing_lock(name, asyncio.Event()):
                    await release.wait()

            async def waiter():
                async with processing_lock(name, asyncio.Event()):
                    assert await count_waiters(name) == 0

            owner_task = asyncio.create_task(owner())
            await wait_held_then_waiting(client, name)
            waiter_task = asyncio.create_task(waiter())
            await wait_until(lambda: _count_is(name, 1))
            release.set()
            await asyncio.gather(owner_task, waiter_task)
            assert await count_waiters(name) == 0

        run(test)

    def test_a_waiter_whose_client_leaves_gives_up_without_the_lock(self):
        name = lock_name()

        async def test(client: Redis):
            async with processing_lock(name, asyncio.Event()):
                owner_token = await client.get(name)
                gone = asyncio.Event()
                waiter = asyncio.create_task(_hold(name, gone))
                await wait_until(lambda: _count_is(name, 1))
                started = time.monotonic()
                gone.set()
                with pytest.raises(ClientDisconnected):
                    await waiter
                assert time.monotonic() - started < 0.5
                assert await count_waiters(name) == 0
                assert await client.get(name) == owner_token  # untouched

        run(test)

    def test_an_entry_not_renewed_in_time_no_longer_counts(self):
        """An instance that died while waiting: its entry expires (Redis server time)."""
        name = lock_name()

        async def test(client: Redis):
            seconds, _ = await client.time()
            await client.zadd(waiters_key(name), {"dead-instance": seconds - 1})
            await client.zadd(waiters_key(name), {"alive": seconds + 30})
            assert await count_waiters(name) == 1
            assert await client.zrange(waiters_key(name), 0, -1) == ["alive"]

        run(test)

    def test_a_long_wait_keeps_its_entry_alive(self, monkeypatch):
        monkeypatch.setattr(locking, "WAITER_TTL_S", 1)
        monkeypatch.setattr(locking, "WAITER_REFRESH_S", 0.3)
        name = lock_name()

        async def test(client: Redis):
            async with processing_lock(name, asyncio.Event()):
                waiter = asyncio.create_task(_hold(name, asyncio.Event()))
                for _ in range(6):  # 3 s: three times the entry's TTL
                    await asyncio.sleep(0.5)
                    assert await count_waiters(name) == 1
            await waiter
            assert await count_waiters(name) == 0

        run(test)


async def _count_is(name: str, expected: int) -> bool:
    return await count_waiters(name) == expected


async def _hold(name: str, disconnected: asyncio.Event, seconds: float = 0.0) -> None:
    async with processing_lock(name, disconnected):
        await asyncio.sleep(seconds)


# ---------------------------------------------------------------------------
# Work whose client is gone
# ---------------------------------------------------------------------------


class _Backend:
    """A slow backend call recording whether it ran to the end or was cancelled."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.calls = 0
        self.cancelled = 0
        self.finished = 0

    async def __call__(self, **kwargs) -> ProcessedDocument:
        self.calls += 1
        try:
            await asyncio.sleep(self.seconds)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.finished += 1
        return ProcessedDocument(page_content="# done", metadata=Metadata({"k": 1}))


class TestRunUnlessAbandoned:
    def test_client_still_there(self):
        backend = _Backend(0.1)

        async def test(client: Redis):
            result = await run_unless_abandoned(
                backend(), lock_name(), asyncio.Event(), "t"
            )
            assert result.page_content == "# done"

        run(test)
        assert (backend.finished, backend.cancelled) == (1, 0)

    def test_client_gone_and_nobody_waits_cancels(self):
        backend = _Backend(10)

        async def test(client: Redis):
            gone = asyncio.Event()
            asyncio.get_running_loop().call_later(0.2, gone.set)
            started = time.monotonic()
            with pytest.raises(ClientDisconnected):
                await run_unless_abandoned(backend(), lock_name(), gone, "t")
            assert time.monotonic() - started < 1

        run(test)
        assert (backend.finished, backend.cancelled) == (0, 1)

    def test_client_gone_but_someone_waits_goes_on_then_cancels_when_they_leave(self):
        backend = _Backend(10)
        name = lock_name()

        async def test(client: Redis):
            seconds, _ = await client.time()
            await client.zadd(waiters_key(name), {"other-instance": seconds + 30})
            gone = asyncio.Event()
            gone.set()
            work = asyncio.create_task(run_unless_abandoned(backend(), name, gone, "t"))
            await asyncio.sleep(0.5)
            assert not work.done()  # someone waits: goes on
            await client.zrem(waiters_key(name), "other-instance")
            with pytest.raises(ClientDisconnected):
                await asyncio.wait_for(work, 1)

        run(test)
        assert (backend.finished, backend.cancelled) == (0, 1)

    def test_client_gone_with_a_waiter_until_the_end(self):
        backend = _Backend(0.5)
        name = lock_name()

        async def test(client: Redis):
            seconds, _ = await client.time()
            await client.zadd(waiters_key(name), {"other-instance": seconds + 30})
            gone = asyncio.Event()
            gone.set()
            result = await run_unless_abandoned(backend(), name, gone, "t")
            assert result.page_content == "# done"

        run(test)
        assert (backend.finished, backend.cancelled) == (1, 0)

    def test_setting_off_always_goes_to_the_end(self, monkeypatch):
        monkeypatch.setattr(
            locking.settings, "cancel_upstream_on_client_disconnect", False
        )
        backend = _Backend(0.5)

        async def test(client: Redis):
            gone = asyncio.Event()
            gone.set()
            await run_unless_abandoned(backend(), lock_name(), gone, "t")

        run(test)
        assert (backend.finished, backend.cancelled) == (1, 0)

    def test_redis_down_while_checking_goes_on(self, monkeypatch):
        backend = _Backend(0.5)

        async def broken(name):
            raise ConnectionError("Redis down")

        monkeypatch.setattr(locking, "count_waiters", broken)

        async def test(client: Redis):
            gone = asyncio.Event()
            gone.set()
            await run_unless_abandoned(backend(), lock_name(), gone, "t")

        run(test)
        assert (backend.finished, backend.cancelled) == (1, 0)

    def test_our_own_cancellation_is_not_a_disconnect(self):
        backend = _Backend(10)

        async def test(client: Redis):
            work = asyncio.create_task(
                run_unless_abandoned(backend(), lock_name(), asyncio.Event(), "t")
            )
            await asyncio.sleep(0.1)
            work.cancel()  # e.g. server shutdown
            with pytest.raises(asyncio.CancelledError):
                await work

        run(test)
        assert backend.cancelled == 1


# ---------------------------------------------------------------------------
# _resolve_document end to end (fake S3, fake backend, real Redis)
# ---------------------------------------------------------------------------


def _foil_config() -> FoilConfig:
    return FoilConfig(
        backend_type="foil",
        description="test",
        upstream_url="http://foil-serve:8081/v1/process",
        authorized_api_key="key",
    )


def _resolve(file_hash: str, disconnected: asyncio.Event | None = None):
    signature = "foil"
    config = _foil_config()
    _, content_key, metadata_key, image_keys = services.build_s3_keys(
        file_hash, signature, config
    )
    return services._resolve_document(
        config=config,
        version=V1,
        file_hash=file_hash,
        filename="f.pdf",
        file_content=b"%PDF-1.4",
        upstream_headers={"Content-Type": "application/pdf"},
        s3_content_key=content_key,
        s3_metadata_key=metadata_key,
        image_keys=image_keys,
        lock_name=services.get_lock_name(file_hash, signature),
        force_reprocess=False,
        disconnected=disconnected,
    )


@pytest.fixture
def archived(monkeypatch) -> list[Exception]:
    errors: list[Exception] = []

    async def record(**kwargs):
        errors.append(kwargs["error"])

    monkeypatch.setattr(services, "save_failed_request", record)
    return errors


class TestResolveDocument:
    @pytest.fixture(autouse=True)
    def s3_on(self, s3, monkeypatch):
        monkeypatch.setattr(services, "s3_is_active", lambda: True)
        monkeypatch.setattr(services.settings, "s3_cache_enabled", True)
        return s3

    def test_concurrent_identical_requests_call_the_backend_once(self, monkeypatch):
        backend = _Backend(0.3)
        monkeypatch.setattr(services, "call_upstream_backend", backend)
        file_hash = f"test-{uuid.uuid4().hex}"

        async def test(client: Redis):
            results = await asyncio.gather(*(_resolve(file_hash) for _ in range(8)))
            assert (
                sorted(from_cache for _, from_cache in results) == [False] + [True] * 7
            )
            assert {doc.page_content for doc, _ in results} == {"# done"}

        run(test)
        assert backend.calls == 1

    def test_owner_gone_with_a_waiter_finishes_and_feeds_the_cache(
        self, monkeypatch, archived
    ):
        backend = _Backend(0.5)
        monkeypatch.setattr(services, "call_upstream_backend", backend)
        file_hash = f"test-{uuid.uuid4().hex}"

        async def test(client: Redis):
            name = services.get_lock_name(file_hash, "foil")
            gone = asyncio.Event()
            owner = asyncio.create_task(_resolve(file_hash, gone))
            await wait_held_then_waiting(client, name)
            waiter = asyncio.create_task(_resolve(file_hash))
            await wait_held_then_waiting(client, name, waiters=1)
            gone.set()
            (_, owner_cached), (doc, waiter_cached) = await asyncio.gather(
                owner, waiter
            )
            assert (owner_cached, waiter_cached) == (False, True)
            assert doc.page_content == "# done"

        run(test)
        assert (backend.calls, backend.cancelled, archived) == (1, 0, [])

    def test_owner_gone_alone_cancels_frees_the_lock_and_archives_nothing(
        self, monkeypatch, archived, s3_on
    ):
        backend = _Backend(10)
        monkeypatch.setattr(services, "call_upstream_backend", backend)
        file_hash = f"test-{uuid.uuid4().hex}"

        async def test(client: Redis):
            gone = asyncio.Event()
            asyncio.get_running_loop().call_later(0.2, gone.set)
            with pytest.raises(ClientDisconnected):
                await _resolve(file_hash, gone)
            assert await client.exists(services.get_lock_name(file_hash, "foil")) == 0

        run(test)
        assert (backend.cancelled, archived) == (1, [])
        assert not any(key.endswith("content.md") for key in s3_on.objects)

    def test_waiter_gone_leaves_the_owner_alone(self, monkeypatch, archived):
        backend = _Backend(0.6)
        monkeypatch.setattr(services, "call_upstream_backend", backend)
        file_hash = f"test-{uuid.uuid4().hex}"

        async def test(client: Redis):
            name = services.get_lock_name(file_hash, "foil")
            owner = asyncio.create_task(_resolve(file_hash))
            await wait_held_then_waiting(client, name)
            gone = asyncio.Event()
            waiter = asyncio.create_task(_resolve(file_hash, gone))
            await wait_held_then_waiting(client, name, waiters=1)
            gone.set()
            with pytest.raises(ClientDisconnected):
                await waiter
            doc, from_cache = await owner
            assert (doc.page_content, from_cache) == ("# done", False)

        run(test)
        assert (backend.calls, backend.finished) == (1, 1)

    def test_s3_write_not_cancelled_by_a_late_disconnect(
        self, monkeypatch, archived, s3_on
    ):
        """Client leaves right as the backend answers, before the (slow) cache write: the
        result is written all the same, content.md last."""
        backend = _Backend(0.05)
        gone = asyncio.Event()

        async def answers_then_client_leaves(**kwargs):
            document = await backend(**kwargs)
            gone.set()
            s3_on.delay = 0.1
            return document

        monkeypatch.setattr(
            services, "call_upstream_backend", answers_then_client_leaves
        )
        file_hash = f"test-{uuid.uuid4().hex}"

        async def test(client: Redis):
            doc, from_cache = await _resolve(file_hash, gone)
            assert (doc.page_content, from_cache) == ("# done", False)

        run(test)
        assert gone.is_set()
        assert s3_on.puts[-1].endswith(f"{file_hash}/foil/content.md")

    @pytest.mark.parametrize(
        "headers, archived_expected",
        [({"Retry-After": "30"}, False), ({}, True)],
        ids=["busy", "crash"],
    )
    def test_503_archived_only_without_retry_after(
        self, monkeypatch, archived, headers, archived_expected
    ):
        async def busy(**kwargs):
            request = httpx.Request("POST", "http://foil-serve:8081/v1/process")
            response = httpx.Response(
                503, json={"detail": "busy"}, headers=headers, request=request
            )
            raise httpx.HTTPStatusError("503", request=request, response=response)

        monkeypatch.setattr(services, "call_upstream_backend", busy)
        file_hash = f"test-{uuid.uuid4().hex}"

        async def test(client: Redis):
            with pytest.raises(httpx.HTTPStatusError):
                await _resolve(file_hash)
            await asyncio.sleep(0.05)  # the archive is fire-and-forget
            assert await client.exists(services.get_lock_name(file_hash, "foil")) == 0

        run(test)
        assert bool(archived) is archived_expected
