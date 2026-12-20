"""Application assembly: logging, the FastAPI apps, static file mount, and router inclusion.
Mirrors foil-serve's main.py — no routes and no response shaping live here; the HTTP surface
lives in api.py (static routes) and alias_routes.py (routes generated from backend_config.toml
aliases), and the shared run()/response-shaping pipeline they both use lives in responders.py.

Two apps when /admin/* has a listener of its own (admin_listen_port): `app` (the API) and
`admin_app`, served together by serve.py (listeners.py). Otherwise `admin_app` is None and
/admin/* (when enabled) is part of `app`, which `uvicorn main:app` can then serve alone.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi_offline import FastAPIOffline

import admin_routes
import alias_routes
import api
import auto_routes
import listeners
from config.settings import settings, setup_logging
from retention import scheduler
from storage import lifespan as storage_lifespan

setup_logging()
logger = logging.getLogger("markgate")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """S3 / Redis clients (storage.lifespan), then the daily retention trigger. The only
    lifespan: the admin app has none and uses the clients started here (same process)."""
    if app.state.admin_app is not None and not listeners.launched:
        raise RuntimeError(
            "admin_listen_port is set: start MarkGate with `python serve.py` — "
            "`uvicorn main:app` listens on a single address, /admin/* would be unreachable"
        )
    async with storage_lifespan(app), scheduler.running():
        yield


def _build_api_app() -> FastAPI:
    app = FastAPIOffline(
        title="MarkGate",
        description=f"""
<div align="center">
    <img src="/statics/markgate_banner.jpg" alt="MarkGate Banner" width="500" />
    </br>
    <b>MarkGate</b>, a proxy for Markdown converter backends with persistent and versioned cache.
    {'</br><a href="/ui/">Open the WebUI</a>' if settings.enable_ui else ""}
</div>
    """,
        favicon_url="/favicon.ico",
        lifespan=lifespan,
    )

    app.mount("/statics", StaticFiles(directory=api.STATICS_DIR), name="statics")

    # WebUI (webui/ package): its JSON route must be registered before the /ui static mount
    if settings.enable_ui:
        import webui

        app.include_router(webui.router)
        app.mount(
            "/ui", StaticFiles(directory=webui.STATIC_DIR, html=True), name="webui"
        )

    # auto_routes must be included before api.router: /md/auto/process etc. are literal paths
    # that would otherwise be shadowed by api.router's /md/{version}/process — Starlette matches
    # routes by path shape in registration order and doesn't fall through to a later route once
    # one has matched, so "auto" would be rejected as an invalid Version instead of ever reaching
    # auto_routes' route. See auto_routes.py's module docstring. build_router() returns None when
    # AUTO_ROUTE_ENABLED is false, in which case the routes simply don't exist.
    if auto_router := auto_routes.build_router():
        app.include_router(auto_router)
    app.include_router(api.router)
    app.include_router(alias_routes.build_router())
    return app


def _build_admin_app() -> FastAPI:
    """/admin/* alone, for the admin listener: its own /docs, a /health of the listener, no
    lifespan (it shares the API app's)."""
    admin_app = FastAPIOffline(
        title="MarkGate admin",
        description="Retention sync / purge / rebuild / runs / stats "
        "(Bearer `CLIENT_API_KEY_ADMIN`).",
        favicon_url="/favicon.ico",
    )
    admin_app.add_api_route(
        "/favicon.ico", api.favicon, methods=["GET"], include_in_schema=False
    )
    admin_app.add_api_route("/health", api.health, methods=["GET"], tags=["Health"])
    return admin_app


def build_apps() -> tuple[FastAPI, FastAPI | None]:
    """The API app, and the admin app when /admin/* is enabled and has a listener of its own
    (admin_listen_port), else None — /admin/* (when enabled) is then served by the API app."""
    app = _build_api_app()
    admin_app = None
    if admin_router := admin_routes.build_router():
        if settings.admin_listen_port:
            admin_app = _build_admin_app()
            admin_app.include_router(admin_router)
        else:
            app.include_router(admin_router)
    elif settings.admin_listen_port:
        logger.info("ADMIN | admin_listen_port ignored: /admin/* is disabled")
    app.state.admin_app = admin_app
    return app, admin_app


app, admin_app = build_apps()
