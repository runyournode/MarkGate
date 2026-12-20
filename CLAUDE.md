# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What MarkGate Is

MarkGate is a FastAPI proxy gateway between open-webui (ExternalDocumentLoader) and document-to-Markdown backends (foil-serve, docling-serve, xberg; marker and chandra are stubs), declared in `backend_config.toml`. It caches results persistently in S3 using content-based SHA256 hashing and prevents duplicate processing with Redis distributed locks.

Main endpoint: `PUT /md/{backend}/process` — accepts raw file bytes, returns Markdown + metadata (what open-webui calls). Also `PUT /{backend}/process` (+ base64 images), `PUT /{backend}/process/download` (tar.zst), static route aliases, optional `/auto/*` (backend chosen by a selector), `POST /images`, `/health`, `/admin/retention/*` (optionally on a listener of its own), and a WebUI on `/ui`.

## Commands

### Development Setup
```bash
uv venv && uv sync   # Install all dependencies including dev
```

### Linting and Type Checking
```bash
uv run ruff check src/          # Lint
uv run ruff format src/         # Format
uv run ty check src/            # Type check
```

### Running Locally
```bash
# From src/markgate/, with config/backend_config.toml, config/server_config.toml, config/.env.secret
cd src/markgate
uv run uvicorn main:app --host 0.0.0.0 --port 8080 --reload   # only while admin_listen_port = 0
uv run python serve.py   # the image's entry point: API + admin listener (admin_listen_port)
```

### Docker
```bash
docker build -f Dockerfile -t markgate:<tag> .
docker compose -f docker/compose.yaml up          # Production stack
```

## Architecture

### Request Flow
1. Client sends `PUT /md/{backend}/process` with file bytes + `Content-Type` + `X-Filename` headers
2. `verify_api_key()` validates the Bearer token against the backend's key (constant-time)
3. SHA256 hash and MIME type (libmagic) computed from the file bytes; the cache key is the backend's resolved-params signature (`ProcessingConfig.cache_key()`)
4. S3 checked for `documents/{hash}/{signature}/content.md` — **cache hit**: answered at once, no lock
5. Otherwise a Redis lock on hash + signature (no concurrent duplicate processing), S3 checked again, then the upstream backend is called and its result stored in S3 (`update_s3_processed()`: images, metadata, then content.md)
6. Background task uploads the source file and filename aliases (`background_update_s3()`); the access is recorded in a Redis buffer, flushed daily into the retention index (`retention/`)

### Module Responsibilities
- **`serve.py`**: entry point (`python serve.py`) — binds the API listener and, when `admin_listen_port` is set, the admin one, and runs one uvicorn server for both
- **`listeners.py`**: `ByPort` (each request to the app of the port it arrived on), socket binding
- **`main.py`**: builds the FastAPI apps (`build_apps()`: API app, admin app when it has its own listener), lifespan wiring
- **`api.py`** / **`alias_routes.py`** / **`auto_routes.py`** / **`admin_routes.py`**: routes (static, generated from aliases, optional `/auto/*`, `/admin/retention/*`); **`responders.py`**: the shared run + response shaping
- **`config/settings.py`**: `Settings` (pydantic-settings: environment > `.env.secret` > `server_config.toml`); **`config/loader.py`**: the dynamic `Version` enum and `VERSION_CONFIGS` built from `backend_config.toml`
- **`backends/`**: one module per engine (`ProcessingConfig` subclass + handler), registered in `backends/__init__.py`
- **`services.py`**: hashing, cache resolution, upstream call, S3 writes, failed-request archiving
- **`storage.py`**: `S3Manager` + `RedisManager` lifecycle (`lifespan`), S3 I/O helpers, optional Content-MD5, startup S3 compatibility check
- **`locking.py`**: Redis processing lock, registry of waiting requests, client-disconnect handling
- **`retention/`**: access tracking, SQLite index on S3, daily job, purge, stats, CLI (`python -m retention`)
- **`security.py`**: Bearer key checks; **`schemas.py`**: Pydantic v2 models; **`webui/`**: optional browser UI

### S3 Layout
```
documents/{sha256_hash}/
  source.{ext}           # Original file
  _aliases.json          # Known filenames for this content
  foil/imgs/             # Content-named images, shared by every foil processing
  {signature}/           # e.g. foil or foil/k=v,...
    content.md           # Converted Markdown (written last: its presence = cache hit)
    metadata.json        # Backend-provided metadata
    _images_names.txt    # Images of this processing (internal)
    images/              # Images of backends without content-named images
_markgate/probe/         # Startup compatibility check (deleted at once)
_retention/index.sqlite  # Retention index (SQLite), written daily by one instance; backup/ the two latest
failed_requests/         # Archives of failed processings
```

### Key Design Constraints (from AGENTS.md)
- **Redis holds locks, short-lived coordination state, and a write-back buffer of access dates flushed daily to S3** (cache retention, `retention/`) — every key either expires or is flushed; losing Redis loses at most the access dates since the last flush, never a wrong result. Requires `maxmemory-policy noeviction`. Not for caching or persistence
- **S3 is the single source of truth** for all cached results
- The proxy must be stateless except for the S3Manager/RedisManager singletons initialized at lifespan
- Fail fast: propagate upstream errors without swallowing them

## Configuration

Infrastructure settings come from the environment, `.env.secret` and `server_config.toml` (in that order of precedence, loaded by pydantic-settings; see the commented `server_config.toml` and `.env.secret.example` in `src/markgate/config/` and `docker/mounts_config/markgate/config/`). Backends are declared in `backend_config.toml`, which references secrets as `${VAR}`. Key groups:
- `listen_*` / `admin_listen_*` — listener addresses (read by `serve.py`)
- `CLIENT_API_KEY_*` — client Bearer tokens: per backend (through `backend_config.toml`), `_AUTO`, `_IMAGES`, `_ADMIN`
- `AWS_*` / `aws_*` — S3 endpoint, credentials, region and checksum modes, under their standard AWS names (unset: botocore's own resolution); `s3_*` — MarkGate's own S3 settings (bucket, `s3_content_md5`…). Tested with Garage
- `REDIS_*` — Redis/Valkey connection and lock timeouts
- `retention_*` — cache retention; `admin_routes_enabled`, `enable_ui`, `auto_route_enabled` — optional features
- `UPSTREAM_*_API_KEY` — backend credentials, referenced from `backend_config.toml`

## Python Version

Requires exactly Python 3.14 (pinned in `.python-version`). Uses `uv` for dependency management.
