# TODO / Known issues to revisit

## Cache retention — follow-ups

Implemented (see README's "Cache retention", `src/markgate/retention/`). Left for later:

- Retention per backend / Version (keep costly VLM processings longer): global in v1.
- Start without Redis (today `lifespan` refuses): cached documents could be served from startup.
- Above ~10M indexed items, the daily index (one SQLite object rewritten whole) may need splitting
  (one database per hash prefix).
- Images asked through `POST /images` after their purge are regrets with no cost figure: the
  client only loses the image, nothing is re-processed.

## Retry a busy backend instead of relaying its 503

A foil-serve 503 + `Retry-After` (upload budget full) is now relayed with its `Retry-After`
(`services.upstream_retry_after()`), and not archived. That helps clients that retry, but
open-webui's `ExternalDocumentLoader` doesn't: `requests.put()` with no timeout and no retry,
any non-200 is an error for the user. Checked on the real stack (2026-12-03, foil with a 3 MB upload
budget): MarkGate relays foil's 503 with `Retry-After: 30`, doesn't archive it, and the same
document goes through once the budget is free.
Direction: retry upstream inside the lock, honouring `Retry-After`, bounded by a total wait
setting (e.g. `upstream_busy_max_wait_s`); relay the 503 only once that budget is spent.

## Decided: the S3 result write stays on the response path

Measured on the dev/prod logs (local Garage): writing the images takes 0.07–0.6 s for backend
calls of 12–116 s (< 1–3 % of the latency), and the writes are now parallel
(`s3_image_concurrency`: 124 images ≈ 780 → 270 ms on MinIO). Answering before the write while
keeping the lock (needed: no partial images, no concurrent force_reprocess) would mean handing the
lock over to another task. Not worth it unless S3 becomes remote / slow. (`background_update_s3`
only takes the source lock since the retention work, so it no longer contends with the
processing lock.)
