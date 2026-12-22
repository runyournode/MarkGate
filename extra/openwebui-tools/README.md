# MarkGate images in Open WebUI

Lets a multimodal model **look at** the images of documents converted by MarkGate, then **show**
them to the user when it finds it useful. Standalone files pasted into Open WebUI: they are
**not** part of the MarkGate service or its Docker image (the image only copies `src/markgate/`),
and have their own uv project for local tests.

| File | Open WebUI type | Version | Role |
|---|---|---|---|
| `markgate_images_tool.py` | Tool | 0.12.0 | Returns the images to the model and tells it how to show them |
| `markgate_images_filter.py` | Filter (global) | 0.2.1 | Turns the links the model writes into real images; guard |
| `markgate_images_purge.py` | Pipe | 1.0.0 | Deletes old images |

Developed and tested on Open WebUI 0.14.0 (PostgreSQL, local storage); the Open WebUI internals
they use (listed at the end) are unchanged in 0.14.3. No change to Open WebUI's source code.

## How it works

MarkGate converts documents to Markdown and names each image after its content: `imgs/<id>.jpg`,
where `<id>` is the beginning (16 characters) of the image's sha256. `POST /images` serves them
back from MarkGate's cache, given the sha256 of the source document and the engine that
converted it.

```mermaid
sequenceDiagram
    actor U as User
    participant L as Model
    participant T as Tool
    participant M as MarkGate
    participant O as Open WebUI
    participant F as Filter

    U->>L: "show me the diagram…"
    L->>O: searches the knowledge bases
    O-->>L: excerpts with imgs/<id>.jpg and file_id
    L->>T: get_document_images(image_ids, file_ids)
    T->>M: POST /images
    M-->>T: images
    T-->>O: images + how to show them
    O->>O: stores each image (generated-image.jpg)
    F->>O: renames it markgate-image-<id>.jpg
    O-->>L: tool result + images
    L->>F: answer with ![caption](imgs/<id>.jpg)
    F-->>U: the same answer, with the URL of the file
```

The model alone decides whether to show an image: looking at an image does not show it to the
user. An image can only be shown once it has been loaded in this chat.

## The tool

`get_document_images(image_ids, file_ids)`

- `image_ids`: names read in the text (`imgs/<id>.jpg`), 10 at most per call.
- `file_ids`: ids of the files these names were read in. One list, in any order: one call covers
  several documents.

**Finding the source document.** MarkGate needs the sha256 of the original document: the tool
first finds the file each image was read in, step by step, and stops as soon as it has every
image:

| Step | Where | How | Depends on the corpus size? |
|---|---|---|---|
| 1. named | the `file_ids` the model gave | the database tells which of them cite which image | no (50 files at most) |
| 2. cited | the builtin tools' results of earlier turns | exact: the image and its file id in the same search result, file view or grep line; no search | no |
| 3. conversation | files attached to the chat, and every file id of an earlier message mentioning the image | the database tells which cite it (safety net for formats step 2 does not know) | no (500 ids at most, newest first) |
| 4. knowledge | every file of the knowledge this chat may use | database search, capped at `search_timeout_s` (PostgreSQL) | yes, linear |

Step 1 is the only source for the current answer: Open WebUI passes a tool the messages of
earlier turns only, not the results of the tools the model called just before in the same answer.
Steps 2 and 3 cover the files read in earlier turns.

The searches run in the database, on the stored JSON text (no parsing: about 9 times faster than
extracting the Markdown first, for the same result), and return file ids only: no document text
is loaded into Open WebUI. A file then gives its sha256 candidates: the MarkGate header at the top
of its Markdown (`<!-- markgate: source_sha256=… extraction_engine=… -->`, exact) and the sha256
Open WebUI computed at upload (`file.meta.file_hash`, engine unknown: the `engines` valve is
tried), in the order of the `hash_priority` valve. A search that found nothing, and an image
MarkGate does not have, are not tried again for 10 minutes (per Open WebUI process).

**Access rights: Open WebUI's own.** The tool calls the functions Open WebUI's builtin tools use,
whatever told it about a file (the model, the chat's attachments, a message):

- a file is used only if the user may read it, by the rule of `view_file` and `query_chat_files`
  (`_has_read_access_to_file`): the owner, an admin, a file attached to the model, or Open WebUI's
  sharing rules (knowledge bases, shared models, chats, channels…) — the same answer as
  `GET /api/v1/files/{id}`, which answers 404 to a leaked id the user may not read;
- a knowledge base is searched only if the user may read it (admin, owner or read grant), as
  `query_knowledge_files` does, among the knowledge Open WebUI attaches to the chat (model, folder,
  chat: `get_attached_knowledge`).

The chat's attachments (`__files__`) come from the client's request: they are candidates, never a
grant. If one of these Open WebUI functions is missing or fails (after an upgrade), the tool
refuses: no file is read, no knowledge base searched, and the error is logged.

**Answers to the model**

| Field | Meaning | What the model is told |
|---|---|---|
| `found` | image loaded | how to show it |
| `missing` | MarkGate no longer has it | final: rely on the caption |
| `temporarily_unavailable` | MarkGate does not answer | do not insist, retry later |
| `unresolved` | no document references this image | check the names |
| `invalid` / `skipped` | malformed name / over the limit | fix it / ask again if needed |

## The filter

It never adds an image to the conversation. It acts at three moments:

- **During the answer (`stream`)**: holds the text back until a `![…](imgs/<id>.jpg)` link is
  complete, then emits it with the URL of the file. The image appears during the generation and
  stays if the user clicks Stop. `outlet` does the same for answers that were not streamed.
- **Before each call of the model (`request`)**: renames the files Open WebUI created, which is how
  images are found and purged. It also prepares what the model will read, without changing the
  stored chat:
  - the links of its earlier answers become `imgs/<id>.jpg` again. Seeing the real URLs, it would
    end up inventing some;
  - images deleted since are listed after the last message of the user, so that it loads them
    again before showing them.
- **Guard (`inlet` and `request`)**: replaces by a note any image Open WebUI could not load.
  Without it, the model's provider rejects the whole request and the chat is stuck.

**What it transforms**: Markdown images of the form `imgs/<16 hex>.jpg|jpeg|png`. A badly written
link (e.g. `/api/v1/files/<id>.jpg`) is repaired when it contains the id of an image loaded in
this chat.

**What it leaves alone**: other images, external URLs, code blocks and any other text. The only
exception is the guard: it handles any image that cannot be loaded, whatever its origin. On an
error, the text is left as it was.

The emitted URL carries the name of the image (`/api/v1/files/<uuid>/content#<id>.jpg`): this is
what gets `imgs/<id>.jpg` back later, even after a purge.

**Cost**: one indexed query per call of the model, only in chats where the tool was used.

## The purge

The pipe shows up as a model, for admins only. It reacts to the message it receives:

| Message | Effect |
|---|---|
| `purge` | deletes the images older than `retention_days` days (30) |
| `purge 7` | deletes those older than 7 days |
| `purge 0` | deletes every MarkGate image, all chats and users |
| `purge 0 dry-run` | only counts them |

Any other message shows the help. An Open WebUI automation sends it `purge` every night.

It deletes only the files named `markgate-image-*`, through Open WebUI's own handler (storage,
row, chat links, vectors, event), without reading or changing the chats and without asking
MarkGate. Two purges at the same time (several Open WebUI instances) are harmless: a file already
gone is skipped. Afterwards:

| Situation | User | Model |
|---|---|---|
| MarkGate still has the image | "Image unavailable" in the old answer | told by the filter, loads it again if asked |
| MarkGate no longer has it | same | the tool answers `missing`; it relies on the caption |

## Design choices

| Choice | Reason | Alternative left out |
|---|---|---|
| The tool returns the image itself | the normal way of a tool call | a filter injecting the images |
| Show only after looking | the model knows what it shows | show from the caption alone |
| The model writes `imgs/<id>.jpg` | short name, already read in the document | have it copy a URL with a UUID |
| Hide the real URLs from the model | it imitates the formats it sees in the history | leave it its answers as displayed |
| Replace the links during the stream | image visible at once, kept after a Stop | replace at the end of the answer |
| Reuse the file Open WebUI created | no second copy for display | store a dedicated copy |
| Rename these files | the purge only targets ours | go through every chat |
| Purge independent of MarkGate | simple and predictable | check first that MarkGate has the image |

## Setup

1. **MarkGate**: set `CLIENT_API_KEY_IMAGES`. Open WebUI must reach `POST /images`.
2. **Tool**: import it in Workspace > Tools, then set its valves `markgate_base_url` and `api_key`
   (the key above).
3. **Filter**: import it in Admin > Functions, enable it and make it **global**.
4. **Purge**: import the pipe in Admin > Functions and enable it. Create a daily automation with
   this model and the message `purge`.
5. **Model**: enable the tool and the Vision capability, and keep function calling in native mode.

The tool and the filter go together: without the filter, links are not shown and images are never
purged.

### Valves

| Item | Valve | Default | Role |
|---|---|---|---|
| Tool | `markgate_base_url` | `http://markgate:8080` | MarkGate's address |
| Tool | `api_key` | empty | key of `POST /images` |
| Tool | `engines` | `foil,docling` | engines tried when the document's is unknown |
| Tool | `hash_priority` | `markgate` | sha256 tried first (MarkGate header or Open WebUI's hash) |
| Tool | `max_images_per_call` | 10 | images per call |
| Tool | `max_documents` | 20 | documents tried per image |
| Tool | `search_timeout_s` | 2 | maximum duration of the search in the knowledge bases |
| Tool | `timeout_s` | 30 | MarkGate timeout |
| Tool | `verify_ssl` | yes | verify MarkGate's certificate |
| Filter | `unavailable_note` | `image non disponible` | text shown for an image not loaded |
| Filter | `priority` | 0 | filter order |
| Purge | `retention_days` | 30 | age from which `purge` deletes |

**Logs.** Each call logs, at INFO, the step that found each image (`named`, `cited`,
`conversation` or `knowledge`) and the images missing, unresolved or unavailable.

## Known limits

- **One copy per load.** Open WebUI creates a file for every image a tool returns. The same image
  loaded in two chats is stored twice, until the purge.
- **Temporary chats**: the model sees the images, but they cannot be shown.
- **Stop before the model answers**: if the user stops right after the tool and never comes back
  to the chat, the image keeps the name `generated-image.*` and is never purged.
- **MarkGate retention**: when enabled, MarkGate may delete images of documents the knowledge
  bases still cite. Only a re-processing of the document brings them back.
- **SQLite**: no time limit on the searches (`statement_timeout` is PostgreSQL's).
- **Same answer**: an image read by the model just before in the same answer is found only through
  the `file_ids` it passes (Open WebUI does not give a tool the current turn's tool results).
- **sha256 as a key**: MarkGate serves the images of a document to whoever gives its sha256. A user
  who uploads a Markdown file whose header names the sha256 of another document (one they may not
  read) gets its images, if they know that sha256 and the image names: knowing the sha256 of a
  document means having had it.

## Before upgrading Open WebUI

These files rely on Open WebUI internals, which may change:

- the filter hooks `inlet`, `request`, `stream` and `outlet`;
- tool images stored as `generated-image.<ext>`, with their sha256 in `file.meta.file_hash` and a
  row in the `chat_file` table; an image file that cannot be loaded left as its URL in the request;
- the tables `file` (`data` a `json` column holding the Markdown in `data["content"]`), `chat_file`
  and `knowledge_file`;
- the tool's access rules: `open_webui.tools.builtin._has_read_access_to_file`,
  `Knowledges.check_access_by_user_id`, `open_webui.utils.tools.get_attached_knowledge`
  (all in the `_owui_*` functions of the tool);
- the filter's and purge's functions: `Files.update_file_name_by_id`, `Users.get_user_by_id`,
  `is_saved_chat_id` and `delete_file_by_id`;
- the builtin tools that give the model the file ids, and the format of their results read by step
  2 (`_citations`): `query_knowledge_files` / `query_chat_files` (JSON chunks with `file_id`),
  `view_file` (JSON with `id` and `content`), `grep_knowledge_files` / `grep_chat_files`
  (`<file id>  <filename>:<line>: <text>` lines). Open WebUI 0.14.3 appends its citation
  instructions after these results and puts `[1#3]` markers before the paragraphs: the tool reads
  the JSON value a result starts with, whatever follows.

Quick check after the upgrade:

1. ask "show me a diagram…": the image must appear during the generation;
2. send `purge 0 dry-run` to the pipe: the number of images must be above zero.

## Tests

```bash
cd extra/openwebui-tools
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

The tests run the files against a fake MarkGate `POST /images` (local aiohttp server) and a fake
`open_webui` package (`tests/conftest.py`) whose tables (`file`, `knowledge_file`, `chat_file`)
are real, with the columns of Open WebUI 0.14.3: SQLite by default, PostgreSQL (Open WebUI's
production database: `strpos`, `statement_timeout`) with
`OWUI_TEST_PG_URL=postgresql+psycopg://user:password@host:port/db`.
