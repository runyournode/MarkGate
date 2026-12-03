"""Shared harness of the retention tests that need a real Redis: they use database 9 of
MARKGATE_TEST_REDIS_URL (the retention keys have fixed names), flushed around each test."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

import pytest
from redis.asyncio import Redis

from storage import redis_manager

REDIS_URL = os.environ.get("MARKGATE_TEST_REDIS_URL")
needs_redis = pytest.mark.skipif(
    not REDIS_URL, reason="MARKGATE_TEST_REDIS_URL not set (see tests/test_locking.py)"
)


def retention_db_url() -> str:
    assert REDIS_URL
    return urlunsplit(urlsplit(REDIS_URL)._replace(path="/9"))


def run(test: Callable[[Redis], Awaitable[None]]) -> None:
    """Run `test` in a fresh event loop, redis_manager on a flushed database 9."""

    async def main() -> None:
        client = Redis.from_url(retention_db_url(), decode_responses=True)
        redis_manager.client = client
        await client.flushdb()
        try:
            await test(client)
        finally:
            await client.flushdb()
            await client.aclose()

    asyncio.run(main())
