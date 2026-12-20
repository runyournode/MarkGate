"""Redis-backed coordination of the processings of one document (file hash + cache signature).

The Redis lock is the only guarantee of exclusion — across tasks, workers and MarkGate
instances: one processing per lock name at a time; the others wait, then read the cache.
Around it:

- Waiting is cooperative: the lock is tried with one non-blocking SET NX at a time, never
  interrupted mid-command, so a request that gives up (client gone) cannot leave behind a lock
  it doesn't know it holds.
- The lock TTL is renewed for as long as the lock is held (`_keep_alive`, retried after a Redis
  hiccup) and runs out on its own if the instance dies.
- Requests waiting for a lock register in the sorted set `waiters:<lock name>`, each with its own
  expiry (Redis server time), renewed while it waits: an instance that dies leaves no entry
  behind for more than WAITER_TTL_S.
- A processing whose client is gone goes on only while some request waits for the same lock
  (`run_unless_abandoned`): its result reaches them through the cache. Otherwise it is
  cancelled, which closes the connection to the backend (foil-serve then cancels its own work).

The waiters registry only decides whether going on is worth it: a wrong count costs at most a
processing for nobody or a processing done again, never a wrong result.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager, suppress
from typing import Any

from redis.asyncio.lock import Lock
from redis.exceptions import LockError
from starlette.requests import Request

from config.settings import settings
from storage import redis_manager

logger = logging.getLogger("markgate")

LOCK_POLL_S = 0.1
"""Delay between two attempts to take a busy lock."""
WAITER_TTL_S = 30
"""A waiter not renewed for this long no longer counts (its instance died)."""
WAITER_REFRESH_S = 10
"""How often a waiting request renews its registration."""
ORPHAN_CHECK_S = 5
"""How often a processing whose client is gone checks whether someone still waits for it."""
RENEW_RETRY_S = 5
"""Delay before retrying a failed lock renewal."""


class ClientDisconnected(Exception):
    """The client left before its answer: the request is abandoned (499, never archived)."""


def waiters_key(lock_name: str) -> str:
    return f"waiters:{lock_name}"


@asynccontextmanager
async def watch_disconnect(request: Request | None) -> AsyncGenerator[asyncio.Event]:
    """An Event set as soon as the client of `request` disconnects (never set without request).

    Must be entered once the body is read: the next ASGI message is then the disconnect.
    """
    disconnected = asyncio.Event()
    if request is None:
        yield disconnected
        return

    async def watch() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        disconnected.set()

    watcher = asyncio.create_task(watch())
    try:
        yield disconnected
    finally:
        watcher.cancel()
        await asyncio.wait({watcher})
        if not watcher.cancelled() and (error := watcher.exception()):
            logger.debug(f"Disconnect watch ended with an error: {error!r}")


async def _redis_now() -> float:
    """Redis server time: the one clock every MarkGate instance shares."""
    seconds, micros = await redis_manager.client.time()
    return seconds + micros / 1_000_000


async def _register_waiter(lock_name: str, member: str) -> None:
    key = waiters_key(lock_name)
    expires_at = await _redis_now() + WAITER_TTL_S
    async with redis_manager.client.pipeline(transaction=True) as pipe:
        pipe.zadd(key, {member: expires_at})
        pipe.expire(key, WAITER_TTL_S * 2)  # the key itself goes once nobody renews
        await pipe.execute()


async def count_waiters(lock_name: str) -> int:
    """Requests currently waiting for `lock_name`, on any instance (expired entries dropped)."""
    key = waiters_key(lock_name)
    now = await _redis_now()
    async with redis_manager.client.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(key, "-inf", now)
        pipe.zcard(key)
        _, count = await pipe.execute()
    return count


async def _acquire(lock: Lock, lock_name: str, disconnected: asyncio.Event) -> None:
    """Take `lock`, registered as a waiter while it is busy.

    Raises ClientDisconnected if the client leaves first, LockError after
    redis_blocking_timeout (answered 504).
    """
    if await lock.acquire(blocking=False):
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.redis_blocking_timeout
    member = uuid.uuid4().hex
    renew_at = loop.time()
    try:
        while True:
            if loop.time() >= renew_at:
                await _register_waiter(lock_name, member)
                renew_at = loop.time() + WAITER_REFRESH_S
            if disconnected.is_set():
                raise ClientDisconnected
            if await lock.acquire(blocking=False):
                return
            if loop.time() >= deadline:
                raise LockError(f"Timed out waiting for lock '{lock_name}'")
            with suppress(TimeoutError):
                async with asyncio.timeout(LOCK_POLL_S):
                    await disconnected.wait()
    finally:
        try:
            await redis_manager.client.zrem(waiters_key(lock_name), member)
        except Exception as e:  # noqa: BLE001  # expires on its own after WAITER_TTL_S
            logger.warning(f"LOCK | Could not unregister waiter | {lock_name} | {e}")


async def _keep_alive(lock: Lock, lock_name: str) -> None:
    """Renew the lock TTL every third of it while the lock is held. A failed renewal (Redis
    hiccup) is retried after RENEW_RETRY_S; only a lock really lost stops it."""
    ttl = settings.redis_lock_timeout
    interval = max(1.0, ttl / 3)
    delay = interval
    while True:
        await asyncio.sleep(delay)
        try:
            await lock.extend(ttl, replace_ttl=True)
            delay = interval
        except LockError:  # LockNotOwnedError included: expired, maybe taken by another
            logger.error(
                f"LOCK | LOST before renewal (TTL {ttl}s ran out) | {lock_name}"
            )
            return
        except Exception as e:  # noqa: BLE001  # Redis hiccup: retried, the lock is only given up once lost
            delay = min(RENEW_RETRY_S, interval)
            logger.warning(
                f"LOCK | Renewal failed, retry in {delay:.0f}s | {lock_name} | {e}"
            )


@asynccontextmanager
async def processing_lock(
    lock_name: str, disconnected: asyncio.Event
) -> AsyncGenerator[None]:
    """Hold the Redis lock `lock_name` for the block, its TTL renewed meanwhile.

    Raises ClientDisconnected if the client leaves while waiting, LockError on
    redis_blocking_timeout.
    """
    lock = redis_manager.client.lock(lock_name, timeout=settings.redis_lock_timeout)
    await _acquire(lock, lock_name, disconnected)
    keep_alive = asyncio.create_task(_keep_alive(lock, lock_name))
    try:
        yield
    finally:
        keep_alive.cancel()
        await asyncio.wait({keep_alive})
        try:
            await lock.release()
        except Exception as e:  # noqa: BLE001  # lost (LockNotOwnedError) or Redis down: the TTL frees it
            logger.warning(f"LOCK | Release failed | {lock_name} | {e!r}")


@asynccontextmanager
async def try_lock(lock_name: str) -> AsyncGenerator[Lock | None]:
    """Take the Redis lock `lock_name` if free (one SET NX, no wait) and hold it for the block,
    its TTL renewed meanwhile. Yields the lock (check `await lock.owned()` before an action that
    must not run twice), or None when someone else holds it."""
    lock = redis_manager.client.lock(lock_name, timeout=settings.redis_lock_timeout)
    if not await lock.acquire(blocking=False):
        yield None
        return
    keep_alive = asyncio.create_task(_keep_alive(lock, lock_name))
    try:
        yield lock
    finally:
        keep_alive.cancel()
        await asyncio.wait({keep_alive})
        try:
            await lock.release()
        except Exception as e:  # noqa: BLE001  # lost or Redis down: the TTL frees it
            logger.warning(f"LOCK | Release failed | {lock_name} | {e!r}")


async def run_unless_abandoned[T](
    work: Coroutine[Any, Any, T],
    lock_name: str,
    disconnected: asyncio.Event,
    label: str,
) -> T:
    """Await `work` (run within the lock `lock_name`).

    If the client disconnects meanwhile, `work` goes on only while some request waits for the
    same lock (checked every ORPHAN_CHECK_S): they will read its result from the cache.
    Otherwise it is cancelled and ClientDisconnected is raised. With
    cancel_upstream_on_client_disconnect off, `work` always goes to the end.
    """
    task = asyncio.ensure_future(work)
    try:
        gone = asyncio.ensure_future(disconnected.wait())
        try:
            await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            gone.cancel()

        reported = None
        while not task.done() and settings.cancel_upstream_on_client_disconnect:
            try:
                waiting = await count_waiters(lock_name)
            except Exception as e:  # noqa: BLE001  # can't tell: keep going, the safe side
                logger.warning(f"PROC {label} | CLIENT GONE | waiters unknown | {e}")
                waiting = None
            if waiting == 0:
                logger.warning(
                    f"PROC {label} | CLIENT GONE | nobody waits: backend call cancelled"
                )
                task.cancel()
                break
            if waiting is not None and waiting != reported:
                logger.info(
                    f"PROC {label} | CLIENT GONE | {waiting} request(s) wait: processing goes on"
                )
                reported = waiting
            await asyncio.wait({task}, timeout=ORPHAN_CHECK_S)

        try:
            return await task  # also when it finished just before being cancelled
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # we are being cancelled ourselves (shutdown)
            raise ClientDisconnected from None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
