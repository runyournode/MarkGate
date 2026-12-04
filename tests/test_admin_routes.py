"""Admin routes: fail closed without CLIENT_API_KEY_ADMIN, start a retention run (one at a
time), report runs and statistics."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import admin_routes
from retention import job
from retention.index import INDEX_KEY, Index
from retention.purge import Periods

KEY = "admin-key-1234"


@pytest.fixture
def client(s3, monkeypatch) -> TestClient:
    monkeypatch.setattr(
        admin_routes.verify_api_key_admin.__globals__["settings"],
        "client_api_key_admin",
        KEY,
    )

    async def redis_now():
        return 1_800_000_000.0

    monkeypatch.setattr(admin_routes, "_redis_now", redis_now)
    app = FastAPI()
    app.include_router(admin_routes.router)
    return TestClient(app, headers={"Authorization": f"Bearer {KEY}"})


def test_without_the_admin_key_everything_is_refused(s3, monkeypatch):
    app = FastAPI()
    app.include_router(admin_routes.router)
    anonymous = TestClient(app)
    assert anonymous.get("/admin/retention/stats").status_code == 403
    monkeypatch.setattr(
        admin_routes.verify_api_key_admin.__globals__["settings"],
        "client_api_key_admin",
        "",
    )
    refused = TestClient(app, headers={"Authorization": "Bearer anything"})
    assert refused.post("/admin/retention/purge").status_code == 403


def test_run_starts_the_job_in_the_background(client, monkeypatch):
    started = []

    async def run_job(**kwargs):
        started.append(kwargs)
        return {}

    monkeypatch.setattr(job, "run_job", run_job)
    response = client.post("/admin/retention/purge?dry_run=true&force=true")
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    assert run_id.startswith("20270115T")
    assert started == [
        {
            "run_id": run_id,
            "purge": True,
            "dry_run": True,
            "force": True,
            "periods": Periods(30, 60, 30),
        }
    ]
    assert client.post("/admin/retention/purge").status_code == 202
    assert started[-1] | {"run_id": None} == {
        "run_id": None,
        "purge": True,
        "dry_run": False,
        "force": False,
        "periods": Periods(30, 60, 30),
    }
    client.post("/admin/retention/purge?doc_days=7&failed_days=3")
    assert started[-1]["periods"] == Periods(7, 60, 3)
    assert client.post("/admin/retention/purge?doc_days=0").status_code == 422
    assert client.post("/admin/retention/sync").status_code == 202
    assert started[-1]["purge"] is False
    response = client.post("/admin/retention/rebuild")
    assert response.status_code == 202
    assert started[-1]["rebuild_index"] is True and started[-1]["purge"] is False


def test_one_run_at_a_time(client, monkeypatch):
    async def exists(key):
        return 1

    monkeypatch.setattr(admin_routes.redis_manager.client, "exists", exists)
    assert client.post("/admin/retention/sync").status_code == 409


def test_runs_and_stats_read_the_index(client, s3):
    assert client.get("/admin/retention/stats").status_code == 404
    assert client.get("/admin/retention/runs/nope").status_code == 404
    index = Index.new()
    index.record_run(
        {"id": "r1", "started_at": 1.0, "finished_at": 2.0, "dry_run": True}
    )
    s3.objects[INDEX_KEY] = index.to_bytes()
    assert client.get("/admin/retention/runs/r1").json()["dry_run"] is True
    stats = client.get("/admin/retention/stats?since=2027-01-01").json()
    assert stats["since_day"] == "2027-01-01" and stats["cache"]["hits"] == 0
