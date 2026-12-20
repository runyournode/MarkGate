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
from datetime import UTC, datetime, timedelta  # noqa: E402
from email.utils import format_datetime  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from types import SimpleNamespace  # noqa: E402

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
        self.mtimes: dict[str, datetime] = {}
        self.puts: list[str] = []
        self.deleted: list[str] = []
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0
        self.page_size = 1000
        self.clock_offset_s = 0.0
        """The S3 server clock's offset from ours (HeadBucket's Date header)."""
        self.meta = SimpleNamespace(
            config=SimpleNamespace(request_checksum_calculation="when_supported")
        )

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
            self.mtimes[Key] = datetime.now(UTC)
            self.puts.append(Key)

    async def head_object(self, Bucket, Key):
        async with self._call():
            if Key not in self.objects:
                raise self._missing("404")
            return {"ContentLength": len(self.objects[Key])}

    async def head_bucket(self, Bucket):
        now = datetime.now(UTC) + timedelta(seconds=self.clock_offset_s)
        return {
            "ResponseMetadata": {
                "HTTPHeaders": {"date": format_datetime(now, usegmt=True)}
            }
        }

    async def list_objects_v2(
        self, Bucket, Prefix="", ContinuationToken=None, **kwargs
    ):
        async with self._call():
            keys = sorted(
                k
                for k in self.objects
                if k.startswith(Prefix) and k > (ContinuationToken or "")
            )
            page, more = keys[: self.page_size], len(keys) > self.page_size
            response = {
                "Contents": [
                    {
                        "Key": k,
                        "Size": len(self.objects[k]),
                        "LastModified": self.mtimes.get(k, datetime.now(UTC)),
                    }
                    for k in page
                ],
                "IsTruncated": more,
            }
            if more:
                response["NextContinuationToken"] = page[-1]
            return response

    async def delete_objects(self, Bucket, Delete):
        async with self._call():
            assert len(Delete["Objects"]) <= 1000
            for item in Delete["Objects"]:
                if self.objects.pop(item["Key"], None) is not None:
                    self.deleted.append(item["Key"])
                self.mtimes.pop(item["Key"], None)
            return {}

    async def delete_object(self, Bucket, Key):
        async with self._call():
            if self.objects.pop(Key, None) is not None:
                self.deleted.append(Key)
            self.mtimes.pop(Key, None)
            return {}

    async def get_object(self, Bucket, Key):
        async with self._call():
            if Key not in self.objects:
                raise self._missing("NoSuchKey")

        @asynccontextmanager
        async def body():
            yield _Body(self.objects[Key])

        return {"Body": body()}


class _NoopLock:
    async def acquire(self, *args, **kwargs):
        return True

    async def release(self):
        pass

    async def owned(self):
        return True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class NoopRedis:
    """Stands for Redis where a test doesn't exercise it: locks always free, tracking dropped,
    any other command answers None."""

    def lock(self, *args, **kwargs):
        return _NoopLock()

    def register_script(self, script):
        async def call(*args, **kwargs):
            return None

        return call

    def __getattr__(self, name):
        async def command(*args, **kwargs):
            return None

        return command


@pytest.fixture
def s3(monkeypatch) -> FakeS3Client:
    """In-memory S3, with a no-op Redis (tests needing Redis replace it after this fixture)."""
    import storage

    client = FakeS3Client()
    monkeypatch.setattr(storage.s3_manager, "_client", client)
    monkeypatch.setattr(storage.redis_manager, "_client", NoopRedis())
    return client
