"""Pytest-wide setup.

config/loader.py builds Version/VERSION_CONFIGS from backend_config.toml at *module import time*
(not lazily), so any test file that imports config.loader (directly or transitively, e.g. via
security.py or auto_routes.py) needs a resolvable backend_config.toml before that first import
happens. Point BACKEND_CONFIG_PATH at a small fixture file here, at conftest collection time —
before any test module has imported anything from markgate — so it's in place session-wide.

setdefault: a BACKEND_CONFIG_PATH already set in the environment (e.g. to test against a real
config) is left alone.
"""

import os
from pathlib import Path

_FIXTURE_BACKEND_CONFIG = Path(__file__).parent / "fixtures" / "backend_config.toml"
os.environ.setdefault("BACKEND_CONFIG_PATH", str(_FIXTURE_BACKEND_CONFIG))


# ---------------------------------------------------------------------------
# In-memory S3 (the `s3` fixture), shared by the storage / services / locking tests
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402

import pytest  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402


class _Body:
    def __init__(self, data: bytes):
        self._data = data

    async def read(self) -> bytes:
        return self._data


class FakeS3Client:
    """In-memory stand-in for the aiobotocore S3 client, recording write order. `delay` makes
    every call take that long; `max_in_flight` records the highest number of calls at once."""

    def __init__(self, delay: float = 0.0):
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0

    @asynccontextmanager
    async def _call(self):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield
        finally:
            self.in_flight -= 1

    @staticmethod
    def _missing(code: str) -> ClientError:
        return ClientError({"Error": {"Code": code}}, "op")

    async def put_object(self, Bucket, Key, Body, **kwargs):
        async with self._call():
            self.objects[Key] = Body.encode() if isinstance(Body, str) else Body
            self.puts.append(Key)

    async def head_object(self, Bucket, Key):
        async with self._call():
            if Key not in self.objects:
                raise self._missing("404")

    async def get_object(self, Bucket, Key):
        async with self._call():
            if Key not in self.objects:
                raise self._missing("NoSuchKey")

        @asynccontextmanager
        async def body():
            yield _Body(self.objects[Key])

        return {"Body": body()}


@pytest.fixture
def s3(monkeypatch) -> FakeS3Client:
    import storage

    client = FakeS3Client()
    monkeypatch.setattr(storage.s3_manager, "_client", client)
    return client
