"""MarkGate with its Redis unreachable: cached documents are still served (no lock needed), a
document to process gets a clear 503 + Retry-After (not a misleading "upstream" error, never
archived as a failed request), and the background S3 update gives up quietly."""

import asyncio
from enum import Enum

import pytest
import redis
from fastapi import BackgroundTasks, HTTPException

import services
from schemas import ExternalDocumentRequestHeaders
from storage import redis_manager
from test_services import make_foil_config

V1 = Enum("V", {"V1": "v1"}).V1
PDF = b"%PDF-1.4 redis down"


class _DownLock:
    async def acquire(self, *args, **kwargs):
        raise redis.exceptions.ConnectionError("Error -2 connecting to valkey:6379")

    async def __aenter__(self):
        return await self.acquire()

    async def __aexit__(self, *exc):
        return False


class _DownRedis:
    def lock(self, *args, **kwargs):
        return _DownLock()

    def register_script(self, script):
        async def down(*args, **kwargs):
            raise redis.exceptions.ConnectionError("Error -2 connecting to valkey:6379")

        return down

    def __getattr__(self, name):
        async def down(*args, **kwargs):
            raise redis.exceptions.ConnectionError("Error -2 connecting to valkey:6379")

        return down


@pytest.fixture
def redis_down(monkeypatch):
    monkeypatch.setattr(redis_manager, "_client", _DownRedis())


def _resolve(file_content: bytes = PDF):
    headers = ExternalDocumentRequestHeaders.model_validate(
        {"Content-Type": "application/pdf", "X-Filename": "f.pdf"}
    )
    return asyncio.run(
        services.resolve_request(
            headers,
            V1,
            make_foil_config(),
            BackgroundTasks(),
            "key-1234",
            file_content,
            False,
        )
    )


def _cache(s3, file_content: bytes) -> None:
    config = make_foil_config()
    signature = config.cache_key(V1.value, "application/pdf")
    _, content_key, _, _ = services.build_s3_keys(
        services.compute_hash(file_content), signature, config
    )
    s3.objects[content_key] = b"# cached"


def test_cached_document_served_without_redis(s3, redis_down):
    _cache(s3, PDF)
    document, from_cache, *_ = _resolve()
    assert from_cache
    assert document.page_content.endswith("# cached")


def test_document_to_process_gets_503_with_retry_after(s3, redis_down, monkeypatch):
    async def must_not_run(**kwargs):
        raise AssertionError("no backend call without the lock")

    archived = []
    monkeypatch.setattr(services, "call_upstream_backend", must_not_run)
    monkeypatch.setattr(services, "save_failed_request", archived.append)
    with pytest.raises(HTTPException) as caught:
        _resolve()
    assert caught.value.status_code == 503
    assert caught.value.headers == {"Retry-After": services.REDIS_DOWN_RETRY_AFTER}
    assert "Redis" in caught.value.detail and "Upstream" not in caught.value.detail
    assert not archived


def test_lock_timeout_is_still_504(s3, monkeypatch):
    async def timeout(**kwargs):
        raise redis.exceptions.LockError("Timed out waiting for lock")

    monkeypatch.setattr(services, "_resolve_document", timeout)
    with pytest.raises(HTTPException) as caught:
        _resolve()
    assert caught.value.status_code == 504


def test_background_update_gives_up_quietly(s3, redis_down):
    asyncio.run(
        services.background_update_s3(
            services.compute_hash(PDF), V1, "f.pdf", PDF, "application/pdf"
        )
    )
    assert not s3.puts
