"""Several listeners in one process: requests told apart by port (listeners.ByPort), sockets
bound up front (listeners.bind), the apps main.build_apps() assembles for them."""

import importlib
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import listeners
from config.settings import Settings, settings


def app_named(name: str, started: list[str] | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app):
        if started is not None:
            started.append(name)
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/who")
    async def who():
        return name

    return app


def test_requests_go_to_the_app_of_their_port():
    started: list[str] = []
    by_port = listeners.ByPort(
        app_named("api", started), {8081: app_named("admin", started)}
    )
    with TestClient(by_port, base_url="http://testserver:8081") as admin:
        assert admin.get("/who").json() == "admin"
    assert started == ["api"]  # the lifespan is the API app's only
    for base_url in ("http://testserver:8080", "http://testserver"):
        assert TestClient(by_port, base_url=base_url).get("/who").json() == "api"


def test_bind_fails_fast_on_a_taken_port():
    sock = listeners.bind("127.0.0.1", 0)
    try:
        port = sock.getsockname()[1]
        sock.listen()
        with pytest.raises(SystemExit, match=f"Cannot listen on 127.0.0.1:{port}"):
            # no SO_REUSEPORT: a listening socket keeps its port
            listeners.bind("127.0.0.1", port)
    finally:
        sock.close()
    assert listeners.url("::", 8081) == "http://[::]:8081"
    assert listeners.url("0.0.0.0", 8080) == "http://0.0.0.0:8080"


def test_admin_and_api_ports_must_differ():
    with pytest.raises(ValidationError, match="admin_listen_port must differ"):
        Settings(listen_port=8080, admin_listen_port=8080)
    assert Settings(listen_port=8080, admin_listen_port=0).admin_listen_port == 0
    with pytest.raises(ValidationError):
        Settings(admin_listen_port=70000)


@pytest.fixture
def main(monkeypatch):
    """main.py, imported with no log file and no auto routes (whose selector path is relative to
    src/markgate/), so build_apps() can be called again under other settings."""
    monkeypatch.setattr(settings, "log_file", None)
    monkeypatch.setattr(settings, "auto_route_enabled", False)
    monkeypatch.setattr(settings, "client_api_key_admin", "k")
    monkeypatch.setattr(listeners, "launched", False)
    return importlib.import_module("main")


def paths(app: FastAPI) -> set[str]:
    """The app's documented routes (FastAPI >= 0.137: app.routes is no longer a flat list)."""
    return set(app.openapi()["paths"])


def test_admin_on_the_api_listener_by_default(main, monkeypatch):
    monkeypatch.setattr(settings, "admin_listen_port", 0)
    app, admin_app = main.build_apps()
    assert admin_app is None
    assert "/admin/retention/stats" in paths(app) and "/health" in paths(app)


def test_admin_on_a_listener_of_its_own(main, monkeypatch):
    monkeypatch.setattr(settings, "admin_listen_port", 8081)
    app, admin_app = main.build_apps()
    assert admin_app is not None
    assert not any(path.startswith("/admin") for path in paths(app))
    assert {"/admin/retention/stats", "/health"} <= paths(admin_app)
    assert TestClient(admin_app).get("/docs").status_code == 200
    assert not any(path.startswith("/md") for path in paths(admin_app))
    # run by `uvicorn main:app` (not serve.py): nothing would serve the admin app
    with pytest.raises(RuntimeError, match="python serve.py"):
        with TestClient(app):
            pass


def test_disabled_admin_has_no_listener(main, monkeypatch):
    monkeypatch.setattr(settings, "admin_routes_enabled", False)
    monkeypatch.setattr(settings, "admin_listen_port", 8081)
    app, admin_app = main.build_apps()
    assert admin_app is None
    assert not any(path.startswith("/admin") for path in paths(app))
