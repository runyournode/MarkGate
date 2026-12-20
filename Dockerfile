# Build with python3.14 on trixie
# (match the tag with version in pyproject.toml)
# from root folder:  `docker build -f Dockerfile -t ghcr.io/runyournode/markgate:<tag> .`

FROM python:3.14-slim-trixie AS builder

COPY --from=ghcr.io/astral-sh/uv:0.10.12-python3.14-trixie-slim /usr/local/bin/uv /bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN echo "# placeholder" > README.md

# --locked: exactly the versions of uv.lock (universal: x86_64 and aarch64 alike), the ones the
# tests ran with; fails if pyproject.toml and uv.lock disagree. Upgrades are commits (uv lock --upgrade).
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv \
    && uv sync --locked --no-dev

FROM python:3.14-slim-trixie

RUN groupadd -g 1000 app && \
    useradd -u 1000 -g app -m -s /bin/bash app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt update -y \
    && apt upgrade -y \
    && apt install -y --no-install-recommends \
        libmagic1t64 \
    && apt autoremove -y \
    && apt clean \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app src/markgate/ /app/

# The venv's python first in path
ENV PATH="/app/.venv/bin:${PATH}"

# Running the app as non root
USER app
WORKDIR /app

# Listening addresses come from server_config.toml (listen_host / listen_port, and
# admin_listen_host / admin_listen_port for /admin/*) or the matching environment variables:
# serve.py takes no arguments.
ENTRYPOINT ["python", "serve.py"]
EXPOSE 8080 8081

HEALTHCHECK --interval=120s --timeout=15s --start-period=60s \
  CMD python healthcheck.py || exit 1