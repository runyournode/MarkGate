"""Several listening addresses in one uvicorn process: the API on listen_host:listen_port and,
when admin_listen_port is set, /admin/* on admin_listen_host:admin_listen_port.

`uvicorn main:app` listens on a single address. serve.py binds the sockets itself and hands
them all to one uvicorn server (`Server.run(sockets=...)`, uvicorn's public API, the one used for
gunicorn workers): one process, one lifespan (S3 / Redis clients, daily retention trigger), one
signal handling and one graceful shutdown for every listener, which only accept connections once
the lifespan has started. uvicorn puts the local address of each connection in the ASGI scope
(`scope["server"]`), so ByPort hands each request to the app of the port it arrived on.

Inside a container that port is the container's own (8081 even if the host publishes 9443:8081):
which host interfaces reach the admin listener is decided by the port publishing (compose
`ports:`), not here.
"""

import logging
import socket

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("markgate")

launched: bool = False
"""Set by serve.py once the listeners are bound: main.py's lifespan refuses to start an admin app
that no listener serves (admin_listen_port set, but run by `uvicorn main:app`)."""


class ByPort:
    """ASGI app passing each request to the app of the port it arrived on (`by_port`), every
    other request to `default` — the API app, which also gets the lifespan events (it starts
    the clients the admin app shares). A request whose port is unknown (no `server` in the
    scope, e.g. a unix socket) therefore never reaches the admin app."""

    def __init__(self, default: ASGIApp, by_port: dict[int, ASGIApp]):
        self.default = default
        self.by_port = by_port

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        app = self.default
        if scope["type"] != "lifespan" and (server := scope.get("server")):
            app = self.by_port.get(server[1], self.default)
        await app(scope, receive, send)


def bind(host: str, port: int) -> socket.socket:
    """A socket bound to host:port, as uvicorn binds its own (SO_REUSEADDR, IPv6 when the host
    has a ':'). Exits with the reason when the address can't be used (port taken, unknown
    interface): fail fast, before anything starts."""
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as e:
        sock.close()
        raise SystemExit(f"Cannot listen on {host}:{port}: {e}") from e
    return sock


def url(host: str, port: int) -> str:
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
