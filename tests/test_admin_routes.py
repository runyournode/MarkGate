"""Admin routes: fail closed without CLIENT_API_KEY_ADMIN, start a retention run (one at a
time), report runs and statistics; admin_routes_enabled; the CLI's `runs`."""

import asyncio
import contextlib
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import admin_routes
from retention import __main__ as cli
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


def test_without_s3_every_route_is_a_503(monkeypatch):
    import storage

    monkeypatch.setattr(storage.s3_manager, "_client", None)
    monkeypatch.setattr(admin_routes.settings, "client_api_key_admin", KEY)
    app = FastAPI()
    app.include_router(admin_routes.router)
    admin = TestClient(app, headers={"Authorization": f"Bearer {KEY}"})
    for method, path in (
        ("GET", "/admin/retention/stats"),
        ("GET", "/admin/retention/runs"),
        ("GET", "/admin/retention/runs/r1"),
        ("POST", "/admin/retention/sync"),
    ):
        assert admin.request(method, path).status_code == 503
    assert TestClient(app).get("/admin/retention/stats").status_code == 403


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
    client.post("/admin/retention/purge?doc_days=0&image_days=0&failed_days=0")
    assert started[-1]["periods"] == Periods(0, 0, 0)  # a manual purge of everything
    assert client.post("/admin/retention/purge?doc_days=-1").status_code == 422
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


def index_with_runs() -> bytes:
    index = Index.new()
    index.record_run(
        {"id": "old", "started_at": 1_800_000_000.0, "finished_at": 1_800_000_060.0}
    )
    index.record_run(
        {
            "id": "new",
            "started_at": 1_800_086_400.0,
            "finished_at": 1_800_086_401.0,
            "purge": True,
            "dry_run": True,
            "index": "loaded",
            "errors": ["boom"],
            "warnings": [],
        }
    )
    return index.to_bytes()


def test_runs_are_listed_newest_first(client, s3):
    assert client.get("/admin/retention/runs").status_code == 404
    s3.objects[INDEX_KEY] = index_with_runs()
    runs = client.get("/admin/retention/runs").json()
    assert [run["id"] for run in runs] == ["new", "old"]
    assert runs[0] == {
        "id": "new",
        "started_at": "2027-01-16T08:00:00Z",
        "finished_at": "2027-01-16T08:00:01Z",
        "purge": True,
        "dry_run": True,
        "index": "loaded",
        "errors": 1,
        "warnings": 0,
    }
    assert [
        run["id"] for run in client.get("/admin/retention/runs?limit=1").json()
    ] == ["new"]
    assert client.get("/admin/retention/runs?limit=0").status_code == 422


def test_disabled_admin_routes_do_not_exist(monkeypatch):
    settings = admin_routes.settings
    monkeypatch.setattr(settings, "admin_routes_enabled", False)
    assert admin_routes.build_router() is None
    monkeypatch.setattr(settings, "admin_routes_enabled", True)
    assert admin_routes.build_router() is admin_routes.router


def test_admin_routes_without_a_key_are_warned_about(monkeypatch, caplog):
    monkeypatch.setattr(admin_routes.settings, "admin_routes_enabled", True)
    monkeypatch.setattr(admin_routes.settings, "client_api_key_admin", "")
    with caplog.at_level(logging.WARNING, logger="markgate"):
        assert admin_routes.build_router() is admin_routes.router
    assert "CLIENT_API_KEY_ADMIN is empty" in caplog.text


@pytest.fixture
def cli_storage(s3, monkeypatch):
    """The CLI's storage lifespan replaced by the in-memory S3 of the `s3` fixture."""

    @contextlib.asynccontextmanager
    async def lifespan(_app=None):
        yield

    monkeypatch.setattr(cli, "lifespan", lifespan)
    return s3


def run_cli(*argv: str) -> int:
    return asyncio.run(cli._main(cli.build_parser().parse_args(argv)))


def test_cli_without_s3_says_so(cli_storage, monkeypatch, capsys):
    import storage

    monkeypatch.setattr(storage.s3_manager, "_client", None)
    assert run_cli("stats") == 1
    assert "S3 cache disabled" in capsys.readouterr().err


def test_cli_purge_periods_from_0_days():
    args = cli.build_parser().parse_args(
        ["purge", "--doc-days", "0", "--image-days", "0"]
    )
    assert (args.doc_days, args.image_days, args.failed_days) == (0, 0, None)
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["purge", "--doc-days", "-1"])


def test_cli_lists_runs_and_prints_one(cli_storage, capsys):
    assert run_cli("runs") == 1
    assert "No retention index yet." in capsys.readouterr().err
    cli_storage.objects[INDEX_KEY] = index_with_runs()
    assert run_cli("runs", "--limit", "1") == 0
    runs = json.loads(capsys.readouterr().out)
    assert [run["id"] for run in runs] == ["new"]
    assert runs[0]["started_at"] == "2027-01-16T08:00:00Z"
    assert run_cli("runs", "new") == 0
    assert json.loads(capsys.readouterr().out)["errors"] == ["boom"]
    assert run_cli("runs", "nope") == 1
    assert "No run 'nope'." in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["runs", "--limit", "0"])
