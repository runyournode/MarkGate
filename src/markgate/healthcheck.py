"""Container healthcheck (the image's HEALTHCHECK), run from the application directory:
`python healthcheck.py`. GET /health on the API listener, at the address of server_config.toml /
the environment (listen_host, listen_port); exit status 0 if it answers 200, else 1."""

import sys
import urllib.request

from config.settings import settings

_LOOPBACK = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}
"""A wildcard listen_host is reached on the loopback."""


def main() -> int:
    host = _LOOPBACK.get(settings.listen_host, settings.listen_host)
    netloc = f"[{host}]" if ":" in host else host
    try:
        with urllib.request.urlopen(
            f"http://{netloc}:{settings.listen_port}/health", timeout=15
        ) as response:
            return 0 if response.status == 200 else 1
    except OSError as e:
        print(f"unhealthy: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
