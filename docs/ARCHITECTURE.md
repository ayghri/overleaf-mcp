# OverleafMCP — Architecture

An MCP server that lets an AI agent operate on an Overleaf project as a live
collaborator: browse projects, read files, edit them (as reviewable tracked
changes), compile, read logs, capture page images, and pick up tasks assigned in
the document.

## Auth constraint (overleaf.com)

Login is captcha-gated and Overleaf blocks headless/new-device sign-in.
Everything is also session-gated (`/project/:id`, compile, and the WebSocket all
need a session). So auth is a **one-time headed login** (a human signs in once)
whose cookies are saved with `0600` permissions to `storage_state.json` and
reused headlessly thereafter. Playwright is an **optional `login` extra** used
*only* for that login (`auth.py`, which imports it lazily); the server never
imports it, so a plain install and the Docker image ship no browser at all.

## Config & identity (per-agent)

Config lives in XDG dirs, not the repo, so a pip/uvx install works from anywhere
(`config.py`). `~/.config/overleaf-mcp/config.toml` holds account settings;
an optional `agents/<id>.toml` can pin a *default* project for a named agent.
Values resolve **flag > env > agent file > global file > default**. Session cookie
and runtime state live under `~/.local/state/overleaf-mcp/`.

**One running server is one agent**, identified by `--agent-id` (auto-assigned a
free name if omitted). The server is **project-agnostic**: an agent picks its
project at runtime with `select_project` (a default pin just saves the first
call). Each agent is an independent websocket connection, so it appears as its own
Overleaf collaborator with its own cursor — which is what makes actions
attributable. On startup the agent claims its id in a **live registry**
(`state/run/<agent_id>.json` = agent_id → project, pruned by liveness, rewritten
on each `select_project`); a second server claiming an id whose process is still
alive is **refused** (`AgentConflict`), so two agents can never share one
identity. The registry backs `overleaf-mcp --list-agents` and `whoami`.

## Two transports

Once authenticated, the bot uses the session cookies over two channels — no
browser:

- **HTTP (`httpx`, `session.py`)** — the dashboard/project list (`/api/project`),
  pending invitation notifications and explicit acceptance, compile
  (`POST /project/:id/compile`), and fetching compile outputs
  (`.log`, `output.pdf`) from the CLSI domain with a `clsiserverid` param. A CSRF
  token is scraped from the dashboard when needed.
- **Realtime websocket** — the legacy **Socket.IO 0.9** protocol for the file
  tree, document content, and edits. `python-socketio` cannot speak this v0.9
  dialect, so a raw `websocket-client` is driven directly. This splits into two
  layers:
  - **`socketio.py`** — the transport: a `SocketIOClient` that owns the HTTP
    handshake, the websocket, a receive thread, a small frame parser
    (`<type>:<id>:<endpoint>:<data>`; 1 connect, 2 heartbeat, 5 event, 6 ack), an
    ack registry (so an emitted event blocks for its reply), and heartbeats. It
    knows nothing about documents; it hands inbound events to a subclass via
    `_on_event` and wakes pending callers immediately on disconnect. After JSON
    parsing, `decode_legacy_payload` decodes Overleaf's legacy UTF-8-as-Latin-1
    application strings so character offsets stay aligned with ShareJS.
  - **`editor.py`** — the application layer, an `OverleafEditor(SocketIOClient)`.
    Flow: handshake → wss connect (server pushes `joinProjectResponse` = file tree)
    → `joinDoc` (lines + version + ranges) → `applyOtUpdate`.

## Live state (always current)

The websocket connection keeps the bot's in-memory copy of the project matching
Overleaf without any tool call:

- On connect, a **background worker subscribes to every document**. Each doc is
  joined **once** (joins + edits are serialized under `_doc_lock` to respect
  Overleaf's `joinLeaveEpoch`), then served from the cache.
- The receive thread applies `otUpdateApplied` broadcasts (from anyone) to the
  mirrored doc (`livedoc.py`) in Overleaf's version order, keeping a short log of
  recent ops (who, when). Broadcasts that race a join are buffered and replayed.
  On a version gap or mismatch the doc is dropped and the worker **re-joins it
  authoritatively** in the background.
- `applyOtUpdate`'s ack only means "received". Overleaf confirms an edit by
  echoing `otUpdateApplied {v, doc}` without the op; an edit waits for that echo
  and only then applies its op to the mirror, transformed past any concurrent
  ops exactly as ShareJS transforms it on the server (`textops.transform_ops`).
- Tracked changes and comments are fetched fresh from Overleaf when needed
  (`list_changes`, `list_comments`, `undo_change`, `revise_change`).
- File-tree events (create/move/rename/delete) update the cached tree.
- WebSocket frames are decoded from raw bytes as strict UTF-8. After JSON
  parsing, the Socket.IO 0.9 codec decodes Overleaf's application strings, which
  represent UTF-8 bytes as Latin-1 code points. Outbound JSON uses real UTF-8
  rather than escaped surrogate pairs.

## Editing (review mode + anchored cursor)

Every edit is submitted as a **tracked change** by attaching a random `meta.tc`
id, so Overleaf records it as a suggestion for the owner to accept/reject —
nothing is ever applied directly. This is a **hard invariant**: `_submit` always
attaches `meta.tc` and the code never branches on the account's permission level.
The bot account is `review` (where a plain op is rejected `not authorized`
anyway), but even an account that *could* write directly would still only
suggest. Review-only editing is an intentional safety constraint.

Edits are expressed relative to a **cursor**, never line numbers. The pure
offset/OT/diff math lives in **`textops.py`** (shared and side-effect-free):

- The cursor is a character **offset** (with a selection anchor). It is
  **OT-transformed on every incoming edit** (`transform_offset`), so it stays
  pinned to its logical spot even while a human types above it.
- Editor/search/diff offsets are Python code-point indices. The ShareJS boundary
  converts operation positions to and from JavaScript UTF-16 code units using
  Python's UTF-16 codec; malformed mid-surrogate positions fail instead of
  shifting an edit.
- The legacy Overleaf endpoint replaces non-BMP insertion text, so source
  mutations reject astral characters before sending them instead of allowing
  silent corruption. BMP Unicode, including accented text, CJK, and smart
  punctuation, remains supported.
- Placement is content-based (`goto_text` finds text; `goto_file` for a line).
  `select_to_text` extends the selection to another piece of text, searching
  **forward from the cursor** (`find_nth_from`) — so a repeated anchor (e.g.
  `\end{proof}`) can't resolve an earlier occurrence and select *backward* over
  unrelated text. Backward selection needs an explicit `allow_backward`, and
  `max_chars` caps the size; the call returns `start`/`end`/`direction`.
  `insert_at_cursor` and `delete_selection` act on the anchored position.
- `delete_selection` deletes an exact character span, which can merge the two
  lines at its boundary; `delete_line_offset` / `replace_line_offset` operate on
  whole lines relative to the cursor's line, preserving line structure.
- **Every edit is a word-level diff** (`diff_to_ops`): replacing a selection or
  lines, revising a suggestion, or rewriting a doc with `edit_file` sends only the
  words that differ, so a one-word change is a one-word suggestion.
- **Edits are based on the live version.** An edit has a base version: the
  `base_version` argument, else the version of the agent's last `read_file` /
  `search` / `get_commands` of that doc. Before sending, the editor checks the op
  log: if anyone else changed the spans the edit replaces since that version, it
  sends nothing and returns `conflict` (who, when); the agent re-reads and redoes
  the edit. Changes elsewhere in the doc do not block it.
- Overleaf's server-side OT also transforms concurrent ops, so a suggestion
  lands correctly rather than clobbering.
- Withdrawing a suggestion (`undo_change`, own changes only) reverses its op. Because Overleaf
  **merges adjacent same-author tracked ranges**, a change's live length can grow
  after a neighbouring undo; `undo_change` takes an `expect_chars` assertion so it
  refuses to remove a larger merged span rather than what was intended.

## Multi-agent task inbox

Several server instances can run at once — each an independent live connection,
each with its own **agent id** (`--agent-id`, else a random free name; unique
among live agents — see the registry above). Work is assigned in
`%%bot:`/`%%todo:` comment blocks that route only to the named agent (the README
documents that format and workflow); `commands.py` parses them.

The design point is that watching is **server-side**: `wait_for_command` blocks
on the live subscription and returns the instant a new `%%todo:` for this agent
appears, so any client (Claude Code, OpenCode, Codex) watches by calling it in a
loop — no client-side polling. `claim_command`/`complete_command` flip the
block's marker (`%%todo:`→`%%doing:`→`%%done:`) by editing it as a tracked change.

## Compile, screenshots & binaries

`compile_project` POSTs a compile (draft + auto-compile by default; `clean=True`
forces a full rebuild of aux/BibTeX by disabling incremental compiles). Its
response is **compact by default** — status, page count, and error/warning counts
(folded in so a separate `get_logs` isn't needed) — with build id and output-file
list only under `detail=True`. Outputs are fetched from `pdfDownloadDomain` with
`clsiserverid`. `get_logs` parses the LaTeX log; `screenshot` renders a page of
`output.pdf` with PyMuPDF (page-addressable, no browser) and returns an image, or
writes it to a file with `save_to_path=True` (≈0 context when viewing isn't
needed). `download_file` fetches an uploaded binary via `/project/:id/file/:id`
and writes it under the state dir — returning the path, never bytes in context.

## Tools

The tools fall into groups: **projects** (list/accept invitation/select), **read/inspect**
(`list_files`, `create_file`, `search`, `read_file`, `download_file`, `list_changes`,
`list_comments`),
**cursor-anchored tracked edits** (`goto_*`, `select_to_text`, `insert_at_cursor`,
delete/replace, `edit_file`, `undo_change`/`revise_change`), the **task inbox**
(`whoami`, `wait_for_command`, claim/complete), **compile/output**
(`compile_project`, `get_logs`, `get_page_count`, `screenshot`), and
**server/help** (`workflow_help` for the shared reviewer contract; `server_info`
for the running build/version/tool set;
`report_issue`, which formats a GitHub issue with non-sensitive diagnostics via
`github.py` but never submits it — no credentials or network to GitHub). The
`@mcp.tool()` definitions in `overleaf_mcp/server.py` are the authoritative list
of every tool and signature.

### Context budget

Tool metadata and responses are kept small so the agent has room for the
manuscript. There are no global MCP server instructions because some hosts repeat
them in every tool description. The shared contract lives once in
`workflow_help`, and each tool has a short local description. Responses are
bounded by default: `read_file` serves 100-line **pages** or returns `next_char`
for a bounded character window, `search` caps hits and line lengths,
`list_changes` uses previews unless `full=True`, and binaries/large PDFs are
returned as file paths rather than base64.

## Components (layering)

Each module owns one concern; the arrows are the dependency direction:

```
server.py      MCP tools (thin) + CLI
   │
client.py      facade: projects, files, search, compile/logs/screenshot, inbox
   │  ├── registry.py   live agent registry + conflict guard (no client needed)
   │  ├── github.py      report_issue builder (pure, no network)
   │  ├── session.py     cookie-backed httpx + CSRF
   │  └── editor.py      subscription, cursor, tracked edits   ── app layer
   │          ├── socketio.py   Socket.IO 0.9 transport         ── base class
   │          ├── livedoc.py    one doc's mirror + recent ops   ── pure
   │          └── textops.py    pure text/OT/cursor helpers     ── shared, tested
   config.py    XDG config/state, agent-id resolution      auth.py   headed login
```

The split that matters most: `editor.py` is the **application** layer and
subclasses the `socketio.py` **transport**, while both lean on the pure,
side-effect-free `textops.py` — so the wire protocol, the OT math, and the
document logic can each be read (and tested) in isolation.

## Threads & locks (per connection)

- **receive thread** (`socketio.py`) — parses frames, resolves acks, and calls the
  editor's `_on_event`, which applies subscription updates and transforms the
  cursor.
- **sync worker thread** (`editor.py`) — initial subscribe-all + background re-join
  of drifted docs; also the wake source for `wait_for_command`.
- `_send_lock` (transport) serializes websocket sends and `_lock` guards the ack
  registry; `_doc_lock` serializes joinDoc/applyOtUpdate (an edit holds it until
  Overleaf's echo); `_state` guards the mirror, file tree, cursor, and resync
  set shared with the receive thread; `_change_cond` signals long-poll waiters.

## Session lifecycle

1. `overleaf-mcp-login` (headed) → `storage_state.json` under the state dir.
2. `overleaf-mcp --agent-id <id>` starts; it eagerly claims its agent id (failing
   fast on a conflict), loads the shared session, and on the first tool opens the
   websocket and subscribes to all docs (the agent appears as a collaborator).
3. On a redirect to `/login` or 401, tools raise an "auth expired" error telling
   the operator to re-run the login. On exit the agent deregisters.
