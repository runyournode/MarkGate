<div align="center">
<img height="200" src="src/markgate/statics/markgate_banner.jpg" title="MarkGate Banner"/>
</div>

# MarkGate

**MarkGate** is a proxy gateway between any HTTP client and document-to-Markdown conversion backends.

It provides persistent, content-addressed caching via S3 and prevents duplicate processing with Redis distributed locks.   
MarkGate is compatible with the [Open WebUI](https://github.com/open-webui/open-webui) `ExternalDocumentLoader` format.

---

## For Users & Operators

### What it does

- Accepts a raw file over HTTP and routes it to the appropriate backend converter
- Returns the converted Markdown (and optionally a tar.zst archive with images and metadata)
- Caches results in S3 by content hash — sending the same file twice never re-processes it
- Optionally purges what hasn't been requested for a while, and measures what the cache saves
  and what the purge costs (see [Cache retention](#cache-retention))
- Exposes named backend endpoints, so you can run multiple backends or configurations in parallel

### Supported backends

Backends are declared in `backend_config.toml` — the list below reflects the default config.

| Backend name          | Underlying service                                              | Notes                     |
|-----------------------|-----------------------------------------------------------------|---------------------------|
| `foil`                | [Foil Serve](https://github.com/RunYourNode/foil-serve)        | Production-ready          |
| `foil-ministral-3-3b` | Foil Serve + Ministral-3B VLM image description                | Production-ready     |
| `foil-qwen-3.5-27b`   | Foil Serve + Qwen-3.5-27B VLM image description                | Production-ready |
| `docling-standard`    | [docling-serve-plus](https://github.com/runyournode/docling-serve-plus) air-gap deployment — heron-101 + nemotron OCR + CodeFormula + image description | Tested in early stages    |
| `docling-vlm`         | Same deployment — dots.mocr VLM pipeline + image description    | Tested in early stages    |

Adding a new instance of an existing engine requires editing `backend_config.toml`. Adding a new engine type requires Python code (see developer section below).

### Endpoints

`{backend}` is the backend name as declared in `backend_config.toml` (e.g. `foil`, `docling`).

| Route | Images | Response |
|---|---|---|
| `PUT /md/{backend}/process` | no | `{ "page_content": "...", "metadata": { ... } }` |
| `PUT /{backend}/process` | yes (base64) | `{ "page_content": "...", "images": { "name": "b64..." }, "metadata": { ... } }` |
| `PUT /{backend}/process/download` | yes (files) | tar.zst archive (content.md + images + metadata.json) |

**Optional** — only present when auto backend selection is enabled (see below): `PUT
/md/auto/process`, `PUT /auto/process`, `PUT /auto/process/download`. Same request/response shapes
as the three routes above, but `{backend}` is picked automatically instead of named in the URL.

- **Body**: raw file bytes (`application/octet-stream`)
- **Headers**:
  - `Authorization: Bearer <authorized_api_key>` — key specific to the backend (see `backend_config.toml`)
  - `Content-Type` — declared MIME type (the app always re-detects from bytes; this is informational only)
  - `X-Filename` — URL-encoded original filename (e.g. `my%20report.pdf`)

Force re-processing (bypass cache), on any of the three routes:

```
PUT /md/{backend}/process?force_reprocess=true
```

Every response's `metadata` also carries what a client needs to fetch images later with
`POST /images`:

- `source_sha256` — sha256 of the source document (the uploaded file);
- `extraction_engine` — backend type, e.g. `foil`, `docling`;
- `extraction_engine_conf` — the Version that processed it, e.g. `foil-qwen-3.5-27b`;
- `input_sha256` — only for a re-ingested MarkGate export (see below): sha256 of the bytes
  actually received, while `source_sha256` / `extraction_engine` / `extraction_engine_conf` point
  at the original document.

#### Markdown header

When the backend supports `POST /images` (`foil`, `docling`) and the Markdown references images,
the returned `page_content` starts with one line carrying the same information, so that whoever
only has the Markdown (an LLM, an exported `.md`) can still fetch its images:

```
<!-- markgate: source_sha256=<64 hex> extraction_engine=foil extraction_engine_conf=foil-qwen-3.5-27b — images imgs/<id> referenced below can be fetched from MarkGate (POST /images, or the open-webui MarkGate images tool) -->
```

- Added at response time, never stored in the S3 cache (`content.md` stays the backend's output).
- A Markdown file exported from MarkGate and sent back to it (e.g. a `.md` uploaded to Open WebUI)
  keeps its header: MarkGate reads it from the upload and reports the original document in the
  metadata and the header, never a second header.
- `markdown_header = false` in `server_config.toml` disables it.

#### Image lookup — `POST /images`

Returns images of an already processed document from the cache, by the names written in its
Markdown — e.g. for a chatbot tool that only has the text. Only backends whose images are named
after their content support it: `foil` (`imgs/<first 16 hex of sha256>.jpg`) and `docling`
(same naming, `.png`; with `image_export_mode = "embedded"`, the pictures docling inlines are
extracted and renamed that way).

```
POST /images
Authorization: Bearer <client_api_key_images>

{"engine": "foil", "source_sha256": "<64 hex>", "names": ["imgs/6f715daebc26828f.jpg", "0a1b2c3d4e5f6a7b.jpg"]}
```

- `engine` / `source_sha256`: the `extraction_engine` / `source_sha256` response metadata.
- `names`: required, 1 to 50; the `imgs/` prefix is optional. An invalid name → `422`.
- Response: `{"images": {"imgs/6f715daebc26828f.jpg": {"mime": "image/jpeg", "data": "<base64>"}}, "missing": ["imgs/0a1b2c3d4e5f6a7b.jpg"]}`
- Auth: dedicated `client_api_key_images` (`.env_secret`); empty → always `403`.

In Open WebUI, the metadata of a file processed through MarkGate is stored on each of its
vector-DB chunks (not on the file record). Setting Open WebUI's
`RAG_SOURCE_METADATA_KEYS=source_sha256,extraction_engine` (global environment variable) shows
them to the LLM as attributes of every retrieved `<source>` tag. From an Open WebUI tool:

```python
from open_webui.retrieval.vector.factory import VECTOR_DB_CLIENT

result = VECTOR_DB_CLIENT.get(collection_name=f"file-{file_id}")
metadata = result.metadatas[0][0]  # {"source_sha256": "...", "extraction_engine": "foil", ...}
```

(Not available when `BYPASS_EMBEDDING_AND_RETRIEVAL` is enabled: nothing is written to the vector DB.)

A ready-made Open WebUI tool that does all of this (it hands the images to a vision model, and a
filter shows the ones it chooses to the user) lives in
[`extra/openwebui-tools/`](extra/openwebui-tools/README.md) — not part of the MarkGate image.

#### Per-request overrides (`foil` backends only)

Foil-backed Versions also accept two optional query params, forwarded to Foil-Serve, on all three
routes above. FastAPI accepts these query params on every Version regardless of `backend_type`
(they're declared once, unconditionally, on the process routes), but they only have an effect on
`foil`-backed Versions — sent to a `docling`, `xberg`, or any other non-foil Version, they're
**silently discarded**: no error, no effect, nothing forwarded upstream.

| Param | Values | Effect |
|---|---|---|
| `spreadsheet_mode` | `auto` (default) / `pandas` / `ocr` / `both` | Spreadsheet conversion strategy. No-op for non-spreadsheet files. |
| `excel_min_output_ratio` | float ≥ 0 | Overrides the sparse-output threshold that triggers PDF+OCR fallback in `auto` mode. No-op outside `auto` mode. |

```
PUT /md/foil/process?spreadsheet_mode=ocr
```

#### Static route aliases

Some clients can't set query params at all. Any `foil`-backed entry in `backend_config.toml` can
declare static route aliases — each one pins a preset of the overrides above and exposes it under
`/alias/...`, with the alias name inserted between the backend name and `process` so every route
still ends in `/process` (or `/process/download`):

```toml
[backends.foil]
...

[[backends.foil.aliases]]
name = "spreadsheet_ocr"
query_params = { spreadsheet_mode = "ocr" }
```

exposes, in addition to the three routes above:

| Route |
|---|
| `PUT /alias/md/foil/spreadsheet_ocr/process` |
| `PUT /alias/foil/spreadsheet_ocr/process` |
| `PUT /alias/foil/spreadsheet_ocr/process/download` |

each identical to calling `foil` with `?spreadsheet_mode=ocr` — same upstream call, same API key.
**An alias route and the equivalent query-param call share the same S3 cache entry and the same
processing lock** — there's no manual mapping to keep in sync: both resolve to the exact same
params sent to Foil-Serve, and the cache/lock key is derived from those resolved params rather
than from the Version name (see `ProcessingConfig.cache_key()` / `FoilConfig.cache_key()` in
`contracts.py` / `backends/foil.py`). Alias declarations are validated at startup — the app
refuses to start if an alias's `query_params` don't validate, or if two aliases on the same
backend share a `name`.

### Auto backend selection (optional)

Instead of naming a backend in the URL, `PUT /md/auto/process` (and its `/auto/process` /
`/auto/process/download` counterparts) let MarkGate pick one itself, based on properties of the
uploaded file (extension, size, …). **Off by default** — the routes don't exist at all unless
explicitly enabled — and the decision logic lives in a Python file you supply, outside MarkGate's
own code, so it can be changed without touching or redeploying the app.

Enable it with:

| Variable / key         | Default | Description                                                              |
|-------------------------|---------|---------------------------------------------------------------------------|
| `auto_route_enabled`    | `false` | Registers the 3 `/auto/*` routes when `true`.                            |
| `auto_selector_path`    | —       | Filesystem path to the `.py` file implementing `select()` (below).       |
| `client_api_key_auto`   | —       | Bearer token for `/auto/*`. Independent of any backend's own key, since the backend isn't known until after the file is inspected. Empty = always rejected. |
| `max_upload_size_bytes` | none    | Reject uploads over this size with `413` *before* running any selection logic. |

The selector file must define a module-level function:

```python
async def select(ctx: BackendSelectionContext) -> BackendSelection: ...
```

`BackendSelectionContext` (input) carries `file_content`, `filename`, `extension`,
`declared_content_type`, `sniffed_mime`, `size_bytes`, and `available_versions` (the live
`VERSION_CONFIGS`, so the file can reference real backend names and introspect what's actually
declared). `BackendSelection` (output) carries a `version` and optional `overrides` — the same
`overrides` mechanism the query-param overrides and static aliases above already use — so a
selector can pick a different backend outright, or tweak an existing one's params, but never
fabricate an ad-hoc config. Raise `NoSuitableBackendError` for a file that legitimately can't be
routed (→ `422`); any other exception propagates as a `500` (fail fast, not swallowed).

A working example ships at `src/markgate/config/auto_selector_demo.py`:

```python
async def select(ctx: BackendSelectionContext) -> BackendSelection:
    if ctx.size_bytes < 10 * 1024 * 1024:
        return BackendSelection(version=Version("foil-ministral-3-3b"))
    return BackendSelection(
        version=Version("foil"),
        overrides=SpreadsheetOverrides(spreadsheet_mode=SpreadsheetMode.AUTO, excel_min_output_ratio=0.99),
    )
```

If a custom selector needs its own dependencies (e.g. a PDF-parsing library for a page-count-based
policy), add them to the `auto-routing` dependency group in `pyproject.toml` rather than MarkGate's
core dependencies — that group is empty by default.

**Cache/lock coherence**: selection is a pure, local, in-memory decision that runs before any
Redis/S3/upstream-backend activity — resolving a `Version` (+ optional overrides) hands off to the
exact same cache/lock pipeline the explicit routes use. Two requests that resolve to the same
`(Version, overrides)` pair for the same file content always share the same S3 cache entry and
Redis lock, whether they came in via `/auto/*`, an explicit route, a query-param override, or a
static alias — auto-selection never causes duplicate upstream processing.

### Health endpoints

| Route | Description |
|---|---|
| `GET /health` | Liveness — always 200 if the app is up |
| `GET /health/dependencies` | Redis, S3, and upstream backend status: 200 all healthy; 207 degraded but serving (S3 unreachable: cache bypassed; or Redis unreachable: cached documents served, new processings refused); 503 Redis unreachable with no S3 cache |
| `/admin/retention/*` | Retention sync / purge / rebuild / runs / stats — see [Cache retention](#cache-retention); on the admin listener when `admin_listen_port` is set (which has its own `GET /health`) |

### WebUI

A browser UI is served at **`/ui/`** (link also shown on `/docs`). Pick a file and a processing (backend, static alias or `auto`), click *Convert*:
the rendered Markdown (with images), raw Markdown and metadata are displayed, and the `.tar.zst` archive can be downloaded in one click.

- `X-Filename` defaults to the selected file name and `Content-Type` to `application/octet-stream`.
- API keys: one global key and/or one key per backend (aliases use their backend's key, `auto` its own), kept for the tab session or remembered in the browser (`localStorage`, unencrypted).
- The UI is generated from `/openapi.json`: new backends, aliases or query parameters appear without touching it. Parameters that would be ignored for the current choice (e.g. `spreadsheet_mode` for a non-foil backend or a non-spreadsheet file, `excel_min_output_ratio` outside `auto` mode) are hidden, following `webui/static/param-rules.js`.
- Disable it with `enable_ui = false` (default `true`).

See [`src/markgate/webui/README.md`](src/markgate/webui/README.md) for details.

### Running with Docker

```bash
# Production stack (MarkGate + Valkey/Redis)
docker compose -f docker/compose.yaml up
```

The API is published on port **8080** and `/admin/*` on port **8081** (`admin_listen_port`, see
[Listeners](#configuration-reference)): one process serves both (`python serve.py`, the image's
entry point). The compose file publishes 8081 on every host interface — restrict it to one with
`"<host IP>:8081:8081"`; it is plain HTTP, so keep it on a trusted network (VPN, admin LAN) or put
a TLS reverse proxy in front.

Upstream backends run in their own stacks and are reached through the host (`extra_hosts`):
foil-serve, xberg, and docling-serve — the latter from the docling-serve-plus air-gap deployment
(`deploiement-airgap/`, port 5001), used by the `docling-standard` and `docling-vlm` backends.

Configuration lives in `docker/mounts_config/markgate/config/`:

| File                | Purpose                                                   |
|---------------------|-----------------------------------------------------------|
| `backend_config.toml` | Backend declarations (URLs, API keys via `${VAR}`)      |
| `server_config.toml`  | Infrastructure settings (S3, Redis, logging, timeouts)  |
| `.env.secret`         | Secrets (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`, API keys) — never committed |

### Configuration reference

**Infrastructure settings** (`server_config.toml` or environment variables):

All keys are case-insensitive. Environment variables take precedence over the TOML file. No key is
mandatory (a key left out takes the default below), but the shipped `server_config.toml` files list
every one with the value in force — `src/markgate/config/` for local development and
`docker/mounts_config/` for the containers, alike but for `admin_listen_port`, `verbose_errors` and
`auto_route_enabled` (`tests/test_config_files.py` keeps them so). TOML has no null: to let botocore
resolve an `aws_*` key itself (e.g. the endpoint, on AWS), comment it out.

**Listeners** (read by `serve.py`, the image's entry point — it takes no arguments):

| Variable / key      | Default   | Description                                                   |
|---------------------|-----------|---------------------------------------------------------------|
| `listen_host` / `listen_port` | `0.0.0.0` / `8080` | API listener: every route, but `/admin/*` when `admin_listen_port` is set |
| `admin_listen_host` | `0.0.0.0` | Admin listener address                                        |
| `admin_listen_port` | `0`       | Serve `/admin/*` on a listener of its own, on this port, and nowhere else (own `/docs` and `/health`). `0` = on the API listener |

Both listeners belong to one uvicorn server, in one process: one lifespan, one graceful shutdown.
Requests are told apart by the port they arrive on — in a container, the container's port (8081
even when published as `9443:8081`): which host interfaces reach it is set by the port publishing.
`uvicorn main:app` listens on a single address: fine while `admin_listen_port = 0` (e.g. with
`--reload`), refused at startup otherwise.

**S3 cache** (any S3-compatible storage, tested with [Garage](https://garagehq.deuxfleurs.fr/)):

Keys with a standard AWS name keep it — the same environment variable as every AWS tool. Unset,
they aren't passed to botocore, which resolves them as usual: `AWS_*` environment variables,
`~/.aws` files, IAM role, its own defaults.

| Variable / key                    | Default                 | Description                             |
|-----------------------------------|-------------------------|-----------------------------------------|
| `aws_endpoint_url_s3`             | botocore's              | S3 endpoint URL, e.g. `http://garage:3900` |
| `aws_access_key_id` / `aws_secret_access_key` | botocore's  | Credentials — set in `.env_secret`      |
| `aws_default_region`              | botocore's              | Region (Garage: its `s3_region`, e.g. `garage`) |
| `aws_request_checksum_calculation` | `when_supported` (botocore's) | `when_required`: no checksum on uploads — hence no aws-chunked upload over HTTPS, which stores predating it reject, or keep in the object (see below) |
| `aws_response_checksum_validation` | `when_supported` (botocore's) | `when_required`: response checksums checked only where required |
| `s3_content_md5`                  | `false`                 | Add a Content-MD5 like the S3 SDKs before 2025: on DeleteObjects (the retention purge) and, under `when_required`, on uploads. For stores that want one there; not for S3 Express directory buckets |
| `s3_bucket`                       | `markgate-cache`        | Bucket name                             |
| `s3_cache_enabled`                | `true`                  | Set `false` to disable caching entirely |
| `s3_image_concurrency`            | `16`                    | Images of one document transferred to / from S3 in parallel |
| `s3_max_pool_connections`         | `64`                    | S3 client connection pool, shared by all requests |

**S3 compatibility check**: at startup, MarkGate writes an object under `_markgate/probe/`,
reads it back and deletes it with DeleteObjects (the call of the retention purge). A store that
refuses one of these calls (4xx, 501) or alters the object makes the startup fail, with the
setting to change — e.g. a Scality 8.x over HTTPS keeps the aws-chunked encoding of uploads in the
objects (`aws_request_checksum_calculation = "when_required"`) and answers BadDigest to a
DeleteObjects without Content-MD5 (`s3_content_md5 = true`). A store that can't be reached only
logs a warning, as before (cache bypassed until it recovers).

**Redis / Valkey**:

| Variable / key              | Default              | Description                                           |
|-----------------------------|----------------------|-------------------------------------------------------|
| `redis_host` / `redis_port` | `localhost` / `6379` | Connection                                            |
| `redis_lock_timeout`        | `300`                | Lock TTL in seconds, renewed every third of it while held (the lock of a dead instance expires on its own) |
| `redis_blocking_timeout`    | `9999999`            | Max wait for a lock before returning 504              |
| `upstream_timeout`          | `9999999`            | Max wait for the backend's answer (s)                 |
| `upstream_connect_timeout`  | `10`                 | Max wait to connect to the backend (s): an unreachable host fails fast (504, not archived) instead of hanging |
| `cancel_upstream_on_client_disconnect` | `true`           | Client gone and no other request waiting for the same document: cancel the backend call (see below) |

**Redis unavailable**: a document already cached is still served (the cache is read before any
lock); a document to process is refused with **503** `Lock service (Redis) unavailable` and
`Retry-After: 5` (not archived as a failed request), until Redis is back. Redis holds no cached
data: losing its data costs at most duplicate processings and the access dates of the current day
(see [Cache retention](#cache-retention)). Run it with `maxmemory-policy noeviction`.

**Client disconnects**: when a client leaves before its answer, MarkGate cancels the backend call
(closing the connection, so foil-serve cancels its own work), logged as 499 — unless another
request, on any instance, waits for the same processing: it then goes on and its result reaches
them through the cache. Waiting requests register in Redis (`waiters:<lock name>`, entries with
their own expiry); a request that leaves while waiting just gives up. The result write to S3 is
never cancelled, and an abandoned request is never archived.
Set `cancel_upstream_on_client_disconnect = false` when clients may leave and retry (e.g. a proxy
timeout shorter than the processing): each retry would otherwise cancel the previous attempt and
a long document never completes; the processing then always finishes and fills the cache.

**Error reporting**:

| Variable / key   | Default | Description                                                                   |
|------------------|---------|-------------------------------------------------------------------------------|
| `verbose_errors` | `false` | Append the raw upstream error and response body to the client message. When `false`, the client still gets the backend's reason (URLs redacted) and the short hash of the `failed_requests/` archive  |

Upstream failures: a backend 400/413/415/422 (the document is at fault) is relayed with the same status,
and so are 503 (backend busy, with its `Retry-After`, or a worker crashed) and 504 (backend timeout);
an empty document is a 422; any other backend error is a 502 (504 on timeout). Whatever `verbose_errors`
says, the full details (backend payload or response body, traceback, what the client got) are archived
in `failed_requests/<timestamp>_<hash12>_<version>/error.json` — except when the document is not
involved: a 503 *with* `Retry-After` (foil-serve's upload budget is full) or a backend never reached.
A 0-byte upload is rejected (422) before any backend call.

**Image lookup** (`POST /images`):

| Variable / key          | Default | Description                                                        |
|-------------------------|---------|--------------------------------------------------------------------|
| `client_api_key_images` | —       | Bearer token for `POST /images` — set in `.env_secret`. Empty = always rejected. |

**Admin** (`/admin/*`):

| Variable / key         | Default | Description                                                        |
|------------------------|---------|--------------------------------------------------------------------|
| `admin_routes_enabled` | `true`  | Serve `/admin/*`. `false` = the routes don't exist (404, absent from `/docs`); the daily job and the CLI (`python -m retention`) are unaffected |
| `client_api_key_admin` | —       | Bearer token for `/admin/*` — set in `.env_secret`. Empty = always rejected (warned at startup). |

**Cache retention**: see [Cache retention](#cache-retention) for the `retention_*` keys.

**WebUI**:

| Variable / key | Default | Description                         |
|----------------|---------|-------------------------------------|
| `enable_ui`    | `true`  | Serve the browser UI on `/ui/`      |

**Config paths**:

| Variable / key        | Default                   | Description                              |
|-----------------------|---------------------------|------------------------------------------|
| `backend_config_path` | `backend_config.toml`     | Path to `backend_config.toml` (relative to CWD or absolute) |

**Backend configuration** (`backend_config.toml`):

Each `[backends.<name>]` section declares one endpoint. The shipped files list every key of each backend's type, commented when unset (with its type or values, and what leaving it out means: a query param left out is not sent, the backend applies its own default); `tests/test_config_files.py` keeps them complete. API keys are referenced as `${VAR_NAME}` and resolved from `.env_secret` or the environment. The application refuses to start if any referenced variable is missing.

```toml
[backends.foil]
backend_type = "foil"
description  = "Foil-serve — no image description"
upstream_url = "http://foil-serve:8081/v1/process"
authorized_api_key = "${CLIENT_API_KEY_FOIL}"   # client → MarkGate

[backends.foil.custom_headers]
Authorization = "Bearer ${UPSTREAM_FOIL_API_KEY}"  # MarkGate → backend
```

`cache_id` (optional): stable S3 path key — set to the old name when renaming a backend to preserve existing cache.

### Cache retention

MarkGate can purge what hasn't been requested for a while, and tells what that costs. Off by
default (`retention_enabled = false`); the access tracking and the daily index run anyway, so the
statistics are there before you decide.

**How it works**

- Each request records, in Redis, the last access of its processing and of its shared images
  folder, hit counts and durations, and (on a miss) the backend time and stored size. Nothing is
  written to S3 on a hit. Dates come from the Redis server clock, the same for every instance.
- Once a day (from `retention_run_hour_utc`, UTC), one instance — whichever claims the day first —
  flushes that buffer into the index `_retention/index.sqlite` (SQLite, on S3, two daily backups
  kept), then purges if enabled:
  - a **processing** not requested for `retention_doc_days` (default 30): `content.md` first (the
    hits stop at once), then its other files and its own images;
  - **shared images** (content-named: foil, docling) not requested for `retention_image_days`
    (default 60) — a document request counts as a request of its images. An image a cached
    processing still references is **never** deleted;
  - the **source** and `_aliases.json` of a file left with nothing else;
  - `failed_requests/` archives older than `retention_failed_days`.
- An item is only a candidate: it is skipped if its lock is held (in use) or if it was requested
  since the flush. Several instances are fine: one job at a time (`lock:retention:run`).

**Safety**

| Risk | Guard |
|---|---|
| Wrong clock on an instance | All dates are the Redis clock; the purge also checks it against the S3 server's (`retention_max_clock_skew_s`) and that it never went back |
| Clock jump, wrong setting | No purge when more than `retention_max_purge_fraction` (50 %) of the index would go (from 10 items; `force` lifts it, e.g. after a long idle period; not for a 0-day period, which asks for all); at most `retention_max_deletions_per_run` per run |
| Redis loses its data | Detected (`retention:epoch`): every entry then counts as accessed at that moment — the purge is delayed by one period, nothing is purged early |
| Index deleted or corrupt | Restored from the newest sound backup, else rebuilt from a full listing of the cache — with the same delay |
| Mistake in the settings | `retention_dry_run = true`: the job only reports what it would delete |

**Settings** (`server_config.toml` or environment):

| Key | Default | Description |
|---|---|---|
| `retention_enabled` | `false` | The daily job also purges (admin / CLI purges are on demand) |
| `retention_dry_run` | `false` | The daily purge only reports |
| `retention_doc_days` | `30` | Processing not requested for this long → purged; `0`: all, every day (without the 50 % safety stop) |
| `retention_image_days` | `60` | Shared images not requested for this long → purged (unless referenced); `0`: all those |
| `retention_failed_days` | `30` | `failed_requests/` archives older than this → purged; `0`: all |
| `retention_tombstone_days` | `365` | How long a purged processing is remembered (to count its re-processing) |
| `retention_run_hour_utc` | `3` | The daily job runs at the first check from this hour (UTC) |
| `retention_check_interval_s` | `3600` | How often each instance checks whether the job is due |
| `retention_max_deletions_per_run` | `10000` | Circuit breaker |
| `retention_max_purge_fraction` | `0.5` | Circuit breaker (see above) |
| `retention_max_clock_skew_s` | `300` | Redis / S3 clock agreement required to purge |
| `retention_concurrency` | `8` | Items purged in parallel |

**Statistics**: `GET /admin/retention/stats[?since=2026-12-01]` (from that UTC day on), or the CLI
below, as of the last sync (daily, or `POST /admin/retention/sync`); durations in seconds, sizes in
MB, dates in UTC:

- **cache gain**: hits, the backend time they saved (each hit saves the upstream time of its
  processing) and the client latency (the same, minus the hit's own duration);
- **purge cost**: *regrets* — every re-processing of a purged processing (backend time, client
  latency, most re-processed documents) and every image asked after its purge;
- **purge gain**: processings, image folders, sources (documents purged whole) and failed-request
  archives purged, and the space freed: in all (`freed_mb`, as the purge reports add up) and by
  kind (`freed_mb_by_kind`, counted since 0.1.7);
- how long purged processings had been idle when asked again (percentiles): the retention that
  would have avoided that share of the re-processings.

**Admin** (Bearer `CLIENT_API_KEY_ADMIN`):

| Route | Description |
|---|---|
| `POST /admin/retention/sync` | Merge the access buffer (Redis) into the index: statistics up to date; deletes nothing |
| `POST /admin/retention/purge[?dry_run=true][&force=true][&doc_days=&image_days=&failed_days=]` | Sync, then purge (whatever `retention_enabled` says); `dry_run`: report only (same report: its counts are what would be deleted); `force`: lift the circuit breaker; `*_days`: this purge's retention periods (default: the settings; `0`: all that was requested before the purge, without the 50 % safety stop) |
| `POST /admin/retention/rebuild` | Rebuild the index from a full listing of the cache (history kept), then sync — deletes nothing |
| `GET /admin/retention/runs[?limit=20]` | The latest runs (daily, admin or CLI), newest first: dates, purge / dry run, error and warning counts |
| `GET /admin/retention/runs/{run_id}` | A run's report (`{"status": "running"}` meanwhile) |
| `GET /admin/retention/stats?since=` | Statistics (dates without offset are UTC) |

The three `POST` answer 202 with a `run_id` at once (409 if a run is in progress). Or from the
container: `python -m retention sync`, `python -m retention purge [--dry-run] [--force] [--doc-days N] [--image-days N] [--failed-days N]`
(`N` from 0: all), `python -m retention rebuild`, `python -m retention runs [RUN_ID] [--limit N]`, `python -m retention stats [--since DATE]`
(the CLI waits for the run and prints its report). With `admin_routes_enabled = false`, the CLI is
the only way in.

The first run (no index yet) builds the index from the existing cache — deploying the retention
on a filled cache needs nothing else.

### S3 bucket layout

```
📂 S3 Bucket
├── 📂 documents/
│   └── 📂 {sha256}/
│       ├── 📄 source.{ext}          # Original file (extension from detected MIME type)
│       ├── 📄 _aliases.json         # All filenames seen for this content
│       ├── 📂 foil/imgs/            # Content-named images, shared by every foil processing (written once)
│       └── 📂 {signature}/          # resolved processing (ProcessingConfig.cache_key(), e.g. `foil` or `foil/k=v,...`)
│           ├── 📄 content.md        # Converted Markdown (written last: its presence = cache hit)
│           ├── 📄 metadata.json     # Backend-provided metadata
│           ├── 📄 _images_names.txt # Images of this processing, as written in content.md (internal)
│           └── 📂 images/           # Images of backends without content-named images
├── 📂 _markgate/probe/             # Startup compatibility check: one object per start, deleted at once
├── 📂 _retention/
│   ├── 📄 index.sqlite              # Retention index (see Cache retention), written daily
│   └── 📂 backup/                   # index-YYYY-MM-DD.sqlite, the two latest
└── 📂 failed_requests/
    └── 📂 {timestamp}_{hash}_{backend}/
        ├── 📄 source.{ext}          # File that failed
        └── 📄 error.json            # Error message, upstream duration, context
```

---

## For Developers

### Architecture

```
Client (e.g., Open WebUI)
        │  PUT /md/{backend}/process  (or /{backend}/process[/download])
        ▼
   [ MarkGate ]
        │
        ├── verify_api_key()                    — check client Bearer token for this backend
        ├── config.with_overrides(overrides)    — apply per-request query-param overrides, if any
        ├── compute_hash() + get_mime_type()    — parallel, from raw bytes
        ├── config.cache_key(version, mime)     — resolved-params signature (see below)
        ├── tracking.touch()                    — last access, in the Redis buffer (retention)
        ├── S3 cache hit?  ──yes──►  return cached content.md (no lock needed)
        ├── Redis lock (hash + signature)       — prevent concurrent duplicate processing
        ├── S3 cache hit?  ──yes──►  (the request we waited for cached it)
        │
        └── no ──► call_upstream_backend()
                        │
                        ├── BACKEND_HANDLERS[config.backend_type]  — dispatch to backend module
                        ├── _merge_headers()   — strip client auth, merge with config.custom_headers
                        └── POST to backend    — foil / docling / …
                                │
                                ▼
                        update_s3_processed()  — write images, metadata, then content.md
                        background_update_s3() — write source file, _aliases

   [ daily, one instance ] retention job — flush the Redis buffer into _retention/index.sqlite,
                           purge if enabled (retention/)
```

`config.cache_key(version, mime)` — default: the Version's `cache_id` (or its name), same as today.
`FoilConfig` overrides it to key on the *resolved* query params instead, so a preset Version, a
route alias, and an equivalent per-request override (see "Per-request overrides" above) all
converge on one cache entry.

### Module responsibilities

| Module                   | Role                                                                                                  |
|--------------------------|-------------------------------------------------------------------------------------------------------|
| `main.py`                | Builds the FastAPI apps (API, and admin when it has its own listener), lifespan wiring               |
| `serve.py`               | Entry point (`python serve.py`): binds the listeners, runs one uvicorn server for them               |
| `listeners.py`           | `ByPort` (request → app of the port it arrived on), socket binding                                    |
| `healthcheck.py`         | Container healthcheck: `GET /health` on the API listener                                              |
| `config/settings.py`     | `Settings` (pydantic-settings) — infrastructure env vars (S3, Redis, logging, paths)                 |
| `config/loader.py`       | Builds the dynamic `Version` enum, `VERSION_CONFIGS`, and resolves/validates route aliases (`ALIAS_ROUTES`) from `backend_config.toml` at startup |
| `contracts.py`           | `ProcessingConfig` base class (`extra="forbid"`, `with_overrides()`, `cache_key()` extension points), `resolve_env_placeholders()` — shared between `config/` and `backends/` |
| `backends/__init__.py`   | `BACKEND_HANDLERS` registry, `BackendConfig` root TOML schema, `AnyProcessingConfig` union           |
| `backends/foil.py`       | Foil-serve handler + `FoilConfig` + `FoilRouteAlias` (static route aliases)                          |
| `backends/docling.py`    | Docling-serve handler + `DoclingConfig`                                                               |
| `backends/marker.py`     | Marker handler stub                                                                                   |
| `backends/chandra.py`    | Chandra handler stub                                                                                  |
| `schemas.py`             | Pydantic v2 models: request headers, `ProcessedDocument` (internal, raw image bytes), `ProcessedDocumentOut` (public, base64 images), `ResponseDocument`, `Metadata`, `ImagesRequest`/`ImagesResponse` |
| `services.py`            | Core logic: hash + MIME detection, cache resolution, upstream call, S3 writes, header merging        |
| `storage.py`             | `S3Manager` + `RedisManager` lifecycle, all S3 I/O helpers, `lifespan` context manager               |
| `locking.py`             | Redis processing lock (cooperative wait, TTL renewal), registry of waiting requests, client-disconnect handling, `try_lock()` |
| `retention/`             | Cache retention: `tracking.py` (Redis buffer of accesses), `index.py` (SQLite index), `job.py` (daily flush + repair), `purge.py`, `rebuild.py`, `stats.py`, `scheduler.py` (daily trigger), `__main__.py` (CLI) |
| `admin_routes.py`        | `/admin/retention/*` (Bearer `CLIENT_API_KEY_ADMIN`)                                                  |
| `security.py`            | `verify_api_key()` FastAPI dependency, `make_alias_api_key_verifier()` for route alias routes, `verify_api_key_auto()` for `/auto/*` |
| `media.py`               | libmagic MIME detection, `image_mime()`, `mime_to_ext()`, tar.zst builder                            |
| `routing.py`             | Optional auto backend selection: `BackendSelectionContext`/`BackendSelection` contract, `load_selector()` |
| `auto_routes.py`         | Optional `/auto/*` routes — built only when `auto_route_enabled` is true (see `routing.py`)          |
| `webui/`                 | Optional WebUI on `/ui` (`enable_ui`): static app in `webui/static/` + `GET /ui/backends.json`       |

### Key design decisions

- **MIME type is always detected from bytes** via libmagic — the client-declared `Content-Type` is never trusted. The detected MIME is used for the S3 `ContentType`, the S3 key extension, and the upstream `Content-Type` header.
- **Redis holds coordination state only** — distributed locks, the registry of requests waiting for them (`locking.py`), and the buffer of cache accesses flushed daily to S3 (`retention/tracking.py`): every key either expires or is flushed, and losing Redis's data costs at most duplicate processings and a day of access dates (detected; the purge is then delayed) — never a wrong result. No cached data in Redis: S3 is the single source of truth. Everything is shared through Redis, so several MarkGate instances can run side by side.
- **Client auth headers are never forwarded** to upstream backends (`Authorization` is stripped). Each backend has its own credentials in `custom_headers`.
- **Header consolidation**: upstream headers (with detected MIME overriding Content-Type) are merged with `config.custom_headers`; the config always wins on conflicts.
- **The proxy is stateless** except for the `S3Manager`/`RedisManager` singletons initialized at lifespan.
- **Fail fast**: upstream errors are propagated to the client (see "Upstream failures"), artifacts saved to `failed_requests/` for debugging.
- **Backends are TOML-driven**: `Version` enum and `VERSION_CONFIGS` are built dynamically at startup from `backend_config.toml` — no code change needed to add or rename a backend.

### Adding a new backend

There are two distinct cases depending on whether the underlying **engine** already exists.

---

**Case 1 — new configuration for an existing engine** (TOML only, no code)

Use this when the engine is already supported (e.g. a new Foil instance with a different VLM model,
or a Docling variant with different OCR settings).

Add a `[backends.<name>]` section in `backend_config.toml`:

```toml
[backends.foil-my-model]
backend_type = "foil"                              # must match an existing BACKEND_HANDLERS key
description  = "Foil with my custom model"
upstream_url = "http://foil-serve:8081/v1/process"
authorized_api_key = "${CLIENT_API_KEY_MY_MODEL}"

[backends.foil-my-model.custom_headers]
Authorization = "Bearer ${UPSTREAM_FOIL_API_KEY}"

[backends.foil-my-model.query_params]
image_description_model_name = "my-model"
```

Add the referenced env vars to `.env_secret` and restart — the new endpoint
`PUT /md/foil-my-model/process` is live.

Currently supported engines (valid `backend_type` values): `foil`, `docling`, `marker`, `chandra`,
`xberg`.

> **Production readiness**: `foil` is battle-tested in production. `docling` is functional but
> tested only in early stages. `xberg` is new and untested in production. `marker` and `chandra`
> are stubs (not implemented).

---

**Case 2 — new backend engine** (Python code required)

Use this when you need to integrate a new HTTP service that has its own API contract.

1. Create `src/markgate/backends/myengine.py` with:
   - A `MyEngineConfig(ProcessingConfig)` subclass (declare typed `query_params` if needed).
     If the engine names its images after their content (same image → same name in every
     processing), set `content_addressed_images = True` and implement `normalize_image_name()`:
     images are then stored once per engine and served by `POST /images`.
   - An `async def call(config, file_content, headers, filename, client) -> ProcessedDocument` coroutine
2. Register it in `backends/__init__.py`:
   - Add `"myengine": myengine.call` to `BACKEND_HANDLERS`
   - Add `MyEngineConfig` to the `AnyProcessingConfig` union
3. Declare at least one instance in `backend_config.toml` with `backend_type = "myengine"` (Case 1 above).

### Development setup

Requires Python 3.14 and `uv`.

```bash
uv venv && uv sync          # install all dependencies including dev

# Run locally, from src/markgate/ (requires config/backend_config.toml, config/server_config.toml
# and config/.env.secret there)
cd src/markgate
uv run uvicorn main:app --host 0.0.0.0 --port 8080 --reload   # admin_listen_port = 0
uv run python serve.py                                         # as in the image: both listeners
cd ../..

# Lint / format / type check
uv run ruff check src/
uv run ruff format src/
uv run ty check src/
```