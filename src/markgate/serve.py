"""Entry point (the image's ENTRYPOINT), run from the application directory: `python serve.py`.

Serves the API on listen_host:listen_port and, when admin_listen_port is set, /admin/* on
admin_listen_host:admin_listen_port: one uvicorn server for both (see listeners.py). The
addresses come from server_config.toml or the environment (LISTEN_PORT, ADMIN_LISTEN_PORT...):
no command-line arguments.

`uvicorn main:app` still works while /admin/* stays on the API listener (admin_listen_port = 0),
e.g. with --reload during development.
"""

import sys

import uvicorn


def serve() -> None:
    if len(sys.argv) > 1:
        sys.exit(
            "serve.py takes no arguments: the listening addresses come from server_config.toml "
            "(listen_host / listen_port, admin_listen_host / admin_listen_port) or the matching "
            "environment variables."
        )
    import listeners
    import main  # builds the apps and sets the logging up
    from config.settings import settings

    sockets = [listeners.bind(settings.listen_host, settings.listen_port)]
    app = main.app
    main.logger.info(
        f"LISTEN | API on {listeners.url(settings.listen_host, settings.listen_port)}"
    )
    if main.admin_app is not None:
        sockets.append(
            listeners.bind(settings.admin_listen_host, settings.admin_listen_port)
        )
        app = listeners.ByPort(main.app, {settings.admin_listen_port: main.admin_app})
        main.logger.info(
            "LISTEN | /admin/* on "
            f"{listeners.url(settings.admin_listen_host, settings.admin_listen_port)}"
        )
    listeners.launched = True
    uvicorn.Server(uvicorn.Config(app)).run(sockets=sockets)


if __name__ == "__main__":
    serve()
