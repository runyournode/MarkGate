# Open WebUI tools for MarkGate

Standalone files meant to be pasted into Open WebUI (Workspace → Tools). They are **not** part of
the MarkGate service or its Docker image (the image only copies `src/markgate/`), and have their
own uv project for local tests.

## `markgate_images_tool.py` — MarkGate Images

Lets a vision model look at the images referenced in documents converted by MarkGate
(`![](imgs/<16 hex>.<ext>)` links), fetched from MarkGate's cache with `POST /images`.

- The model only passes image ids. For each id the tool finds the conversation document that
  references it (chat files, folder knowledge, model knowledge bases) and that document's
  `source_sha256` / `extraction_engine`: from the MarkGate header at the top of its stored Markdown
  (`<!-- markgate: source_sha256=… extraction_engine=… -->`), else from the MarkGate metadata
  Open WebUI stored on its vector-DB chunks. The model may also pass `source_sha256` itself.
- Ids from several documents in one call → one `POST /images` per (sha256, engine).
- An image no longer in MarkGate's cache is reported as final (`missing`), with instructions not to
  ask again; repeated requests within 10 minutes don't reach MarkGate.
- Open WebUI only talks to MarkGate, never to S3, and never re-reads uploaded files.

### Deployment

Requires Open WebUI ≥ 0.13.5 and MarkGate ≥ 0.1.7 (Markdown header).

1. MarkGate: set `CLIENT_API_KEY_IMAGES` in `.env_secret`.
2. Open WebUI → Workspace → Tools → new tool, paste `markgate_images_tool.py`.
3. Tool Valves: `markgate_base_url` (as reachable from the Open WebUI container) and `api_key`
   (`CLIENT_API_KEY_IMAGES`).
4. Enable the tool on the model. Keep function calling **Native** (the default in 0.13.5; with
   `legacy`, tool images never reach the model) and the **Vision** capability on.
5. Optional: `RAG_SOURCE_METADATA_KEYS=source_sha256,extraction_engine` (Open WebUI environment)
   shows the sha256/engine to the model on every retrieved `<source>` tag. The tool does not need it.

Documents ingested before MarkGate 0.1.7 must be re-processed to get the header.

### Tests

```bash
cd extra/openwebui-tools
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

The tests run the tool against a fake MarkGate `POST /images` (local aiohttp server) and fake
`open_webui` modules — no Open WebUI install needed.
