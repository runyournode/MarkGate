# Open WebUI tools for MarkGate

Standalone files meant to be pasted into Open WebUI (Workspace → Tools). They are **not** part of
the MarkGate service or its Docker image (the image only copies `src/markgate/`), and have their
own uv project for local tests.

## `markgate_images_tool.py` — MarkGate Images

Lets a vision model look at the images referenced in documents converted by MarkGate
(`![](imgs/<16 hex>.<ext>)` links), fetched from MarkGate's cache with `POST /images`.

- The model passes the image names as written in the links (`imgs/<id>.<ext>`) and `file_id`:
  the Open WebUI id of the file it read them in, which every builtin tool showing document text
  gives (`query_knowledge_files`, `view_file`, `grep_knowledge_files`). For each image the tool
  tries, in order, until MarkGate returns it (each step only if the previous ones missed):
  1. the `source_sha256` the model passed, if any;
  2. the file named by `file_id`, if the user may read it (attached to the chat, in one of its
     knowledge bases, or Open WebUI's own access rules): its sha256 candidates, in the order of
     the `hash_priority` valve:
     - `markgate` (default): the MarkGate header at the top of its stored Markdown
       (`<!-- markgate: source_sha256=… extraction_engine=… -->`), exact when present;
     - `owui`: the sha256 Open WebUI computed at upload (`file.meta.file_hash`), engine unknown
       (the `engines` valve is tried): right for a document converted by MarkGate at upload,
       wrong for an uploaded MarkGate export (`.md`);
  3. no usable `file_id`, or MarkGate has nothing for it: the files whose text references the
     image, first among the chat's own files (attached, and those whose id appears in the
     messages: tool results of earlier turns; Open WebUI does not pass a tool the results of the
     current turn), then among every file of its knowledge bases (folder, model). The database
     checks the texts and returns only file ids; hits are tried one at a time.

  A file is read once per call, without its text (owner, `meta`, first 4 KB of the Markdown for
  the header); the uploaded file itself is never read. The text search is one PostgreSQL query
  (Open WebUI's models would load every text of the knowledge bases); on another database, or if
  Open WebUI's schema changes, the tool falls back to its models, scanning in a thread.
- Images of one source in one call → one `POST /images` per (sha256, engine).
- An image no longer in MarkGate's cache is reported as final (`missing`), with instructions not to
  ask again; repeated requests within 10 minutes don't reach MarkGate.
- Open WebUI only talks to MarkGate, never to S3, and never re-reads uploaded files.

### Deployment

Requires Open WebUI ≥ 0.13.5 (tested on 0.14.0, Postgres + pgvector) and MarkGate ≥ 0.1.7 (Markdown header).

1. MarkGate: set `CLIENT_API_KEY_IMAGES` in `.env_secret`.
2. Open WebUI → Workspace → Tools → new tool, paste `markgate_images_tool.py`.
3. Tool Valves: `markgate_base_url` (as reachable from the Open WebUI container) and `api_key`
   (`CLIENT_API_KEY_IMAGES`).
4. Enable the tool on the model. Keep function calling **Native** (the default in 0.13.5; with
   `legacy`, tool images never reach the model) and the **Vision** capability on. Keep the
   **Builtin Tools** capability on too: with native function calling, Open WebUI 0.13.5 no longer
   injects a model's knowledge as RAG context — the model reads it through the builtin tools
   (`list_knowledge`, `view_knowledge_file`, …), and only for requests from the UI. In that set,
   chat history / notes / memory tools let the model copy an answer from an earlier chat: turn
   them off (model → Builtin Tools) when evaluating the tool.
5. Optional: `RAG_SOURCE_METADATA_KEYS=source_sha256,extraction_engine` (Open WebUI environment)
   shows the sha256/engine to the model on every retrieved `<source>` tag. The tool does not need it.

Documents ingested before MarkGate 0.1.7 have no header: the tool uses the sha256 Open WebUI
computed at upload (`file.meta.file_hash`), which is the same as MarkGate's for a document
converted at upload. Re-processing them adds the header.

### Images stored by Open WebUI

The tool returns the images as base64 data URIs: the only form Open WebUI 0.13.5 hands to the
model in the same turn for a Python tool. Open WebUI then saves each one as a file named
`generated-image.<ext>` (`meta.data` = `{chat_id, message_id, session_id}`), referenced from the
stored tool result, so the model sees it again on the next turns. These images are shown to the
model only, not in the chat. The tool cannot choose their name or metadata, and nothing deletes
them (not even deleting the chat).

## `markgate_images_purge.py` — MarkGate Images purge (Pipe, run by an Automation)

A **Pipe** function: it shows up as a model ("MarkGate Images purge", admins only) that runs no
LLM. Any message sent to it runs one purge and gets a report back; a message containing `dry-run`
reports without changing anything. An Open WebUI **Automation** runs it on a schedule.

One run:

1. **candidates**: `Files.search_files("generated-image.*")`, newest first, images created more
   than `retention_days` ago and at most `scan_window_days` before that;
2. **references**: each candidate owner's chats updated since the oldest candidate
   (`Chats.get_chats_by_user_id`, history included) are searched for `get_document_images`
   results referencing a candidate. This finds the chat the image was returned in, and also its
   clones and re-imports, which copy the stored tool results;
3. **kept**:
   - images never referenced by a `get_document_images` result (image generation, other tools);
   - images of a chat with a share link (other users may have cloned it, and their chats are not
     searched), unless `purge_shared_chats`;
   - images whose chat was deleted (orphans, no longer traceable to the tool), unless
     `purge_orphans`;
4. **repair, then delete**: every referencing message gets the image replaced by a note telling
   the model to call the tool again (`Chats.upsert_message_to_chat_by_id_and_message_id`). Only
   then is the file deleted, through Open WebUI's own `DELETE /api/v1/files/{id}` handler
   (storage, local or object; database row; chat links; vectors; `file.deleted` event). If a
   message cannot be rewritten, the files it references are kept.

Only Open WebUI's Python API is used, no SQL. Background tasks (title, tags…) never trigger a
purge, and a non-admin calling the model gets a refusal.

One purge at a time, also with several Open WebUI instances: a scheduled run starts on one
instance only (Open WebUI claims it), and for "Run now" or a message to the model, the purge
takes a key in Open WebUI's Redis (`REDIS_URL`) shared by the instances; a second purge answers
"already running". Without Redis (single instance), a lock of the process does the same.
Tested with 2 instances on Postgres + pgvector + Valkey, files on S3.

Setup:

1. Admin Panel → Functions → import `markgate_images_purge.py`, enable it, set its Valves:
   `retention_days` (7), `scan_window_days` (30, raise it once to catch up on an older backlog),
   `purge_orphans` (off), `purge_shared_chats` (off).
2. Workspace → Automations (`ENABLE_AUTOMATIONS`, on by default) → new automation, as an admin:
   model "MarkGate Images purge", any prompt (for instance `purge`), schedule for instance every
   day at 3:00. With "continue the same chat", every report lands in one chat. The automation's
   run history shows each run's status; the report is also logged (`MarkGate images purge: …`).

Cost of a run:
- The `file` table has no index on `created_at` (Open WebUI's model declares one, its migrations
  do not create it), so every `search_files` page scans that table. Measured on Postgres with
  1 million files including 50,000 images, for 4,000 images in the window: 6 pages of 1,000,
  about 2.8 s (12 s with pages of 200; 0.16 s for a single date-range SQL query, which this
  function does not use on purpose).
- The chat search loads the full history of the chats each affected owner updated since the
  oldest candidate (index on `(user_id, updated_at)`). It grows with recent activity, not with the
  size of the database.

## `markgate_images_filter.py` — Missing images guard (Filter, optional)

A safety net, not a replacement for the purge. When a chat references an image whose file no
longer exists (deleted by hand, a copy the purge could not find…), Open WebUI sends its relative
URL to the provider, which rejects the whole request (HTTP 400): the chat can no longer be
continued. This filter replaces, in the request only, every image still pointing at
`/api/v1/files/<id>/content` by a note. It runs in `inlet` (once per turn) and in `request`
(before each further call of a tool loop), both after Open WebUI's base64 conversion, so it only
sees the images Open WebUI could not load. Enable it and make it global (or attach it to models).

## Tests

```bash
cd extra/openwebui-tools
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

The tests run the tool against a fake MarkGate `POST /images` (local aiohttp server) and fake
`open_webui` modules, the purge against fake Open WebUI APIs, and the filter on sample requests —
no Open WebUI install needed.
