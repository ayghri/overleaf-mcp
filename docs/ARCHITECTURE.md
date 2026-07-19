# OverleafMCP — Architecture

An MCP server that lets an AI agent operate on an Overleaf project as a live
collaborator: browse projects, read files, edit them (as reviewable tracked
changes), compile, read logs, capture page images, and pick up tasks assigned in
the document.

## Auth constraint (overleaf.com)

Login is captcha-gated and the account's password is on a breach list, so
Overleaf refuses headless/new-device login. Everything is also session-gated
(`/project/:id`, compile, the websocket all need a session). So auth is a
**one-time headed login** (a human solves the captcha) whose cookies are saved
to `storage_state.json` and reused headlessly thereafter. Playwright is used
*only* for that login; nothing else needs a browser.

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
  compile (`POST /project/:id/compile`), and fetching compile outputs
  (`.log`, `output.pdf`) from the CLSI domain with a `clsiserverid` param. A CSRF
  token is scraped from the dashboard when needed.
- **Realtime websocket (`editor.py`)** — the legacy **Socket.IO 0.9** protocol
  for the file tree, document content, and edits. `python-socketio` cannot speak
  this v0.9 dialect, so a raw `websocket-client` is driven with a small frame
  parser (`<type>:<id>:<endpoint>:<data>`; 1 connect, 2 heartbeat, 5 event,
  6 ack) plus an ack registry. Flow: HTTP handshake → wss connect (server pushes
  `joinProjectResponse` = file tree + `permissionsLevel`) → `joinDoc`
  (lines + version + ranges) → `applyOtUpdate`.

## Live state (always current)

The websocket connection keeps the bot's in-memory copy of the project matching
Overleaf without any tool call:

- On connect, a **background worker subscribes to every document**. Each doc is
  joined **once** (joins + edits are serialized under `_doc_lock` to respect
  Overleaf's `joinLeaveEpoch`), then served from the cache.
- The receive thread applies `otUpdateApplied` broadcasts (from anyone) to the
  cached doc in version order. On a version gap it flags the doc; the worker
  **re-joins it authoritatively** in the background.
- File-tree events (create/rename/delete) update the cached tree.

## Editing (review mode + anchored cursor)

Every edit is submitted as a **tracked change** by attaching a random `meta.tc`
id, so Overleaf records it as a suggestion for the owner to accept/reject —
nothing is ever applied directly. This is a **hard invariant**: `apply_op` always
attaches `meta.tc` and the code never branches on the account's permission level.
The bot account is `review` (where a plain op is rejected `not authorized`
anyway), but even an account that *could* write directly would still only
suggest. Review-only editing is an intentional safety constraint.

Edits are expressed relative to a **cursor**, never line numbers:

- The cursor is a character **offset** (with a selection anchor). It is
  **OT-transformed on every incoming edit** (`_transform_offset`), so it stays
  pinned to its logical spot even while a human types above it.
- Placement is content-based (`goto_text` finds text; `goto_file` for a line).
  `select_to_text` extends the selection to another piece of text, searching
  **forward from the cursor** (`_find_nth_from`) — so a repeated anchor (e.g.
  `\end{proof}`) can't resolve an earlier occurrence and select *backward* over
  unrelated text. Backward selection needs an explicit `allow_backward`, and
  `max_chars` caps the size; the call returns `start`/`end`/`direction`.
  `insert_at_cursor` and `delete_selection` act on the anchored position.
- `delete_selection` deletes an exact character span, which can merge the two
  lines at its boundary; `delete_line_offset` / `replace_line_offset` operate on
  whole lines relative to the cursor's line, preserving line structure.
- `edit_file` rewrites a whole document as a minimal character-level diff
  (`_diff_to_ops`, fuzz-tested) so it becomes tight, reviewable suggestions.
- Overleaf's server-side OT also transforms concurrent ops, so a suggestion
  lands correctly rather than clobbering.
- Withdrawing a suggestion (`undo_change`) reverses its op. Because Overleaf
  **merges adjacent same-author tracked ranges**, a change's live length can grow
  after a neighbouring undo; `undo_change` takes an `expect_chars` assertion so it
  refuses to remove a larger merged span rather than what was intended.

## Multi-agent task inbox

Several server instances can run at once — each an independent live connection,
each with its own **bot id** (`OVERLEAF_BOT_ID`, else a random name). Work is
assigned in `%%bot:`/`%%todo:` comment blocks that route only to the named bot
(the README documents that format and workflow); `commands.py` parses them.

The design point is that watching is **server-side**: `wait_for_command` blocks
on the live subscription and returns the instant a new `%%todo:` for this bot
appears, so any client (Claude Code, OpenCode, Codex) watches by calling it in a
loop — no client-side polling. `claim_command`/`complete_command` flip the
block's marker (`%%todo:`→`%%doing:`→`%%done:`) by editing it as a tracked change.

## Compile & screenshots

`compile_project` POSTs a draft compile (auto-compile on); outputs are fetched
from `pdfDownloadDomain` with `clsiserverid`. `get_logs` parses the LaTeX log;
`screenshot` renders a page of `output.pdf` with PyMuPDF (crisp, page-addressable
— no browser).

## Tools

The tools fall into five groups: **projects** (list/select), **read/inspect**
(`list_files`, `search`, `read_file`, `list_changes`), **cursor-anchored tracked
edits** (`goto_*`, `select_to_text`, `insert_at_cursor`, delete/replace,
`edit_file`, `undo_change`/`revise_change`), the **task inbox** (`whoami`,
`wait_for_command`, claim/complete), **compile/output** (`compile_project`,
`get_logs`, `get_page_count`, `screenshot`), and **help** (`report_issue`, which
formats a GitHub issue with non-sensitive diagnostics but never submits it — no
credentials or network to GitHub from the server). The README's *Tools* tables
are the authoritative list of every tool and its signature.

## Threads & locks (per connection)

- **receive thread** — parses frames, resolves acks, applies subscription
  updates, transforms the cursor.
- **sync worker thread** — initial subscribe-all + background re-join of drifted
  docs; also the wake source for `wait_for_command`.
- `_send_lock` serializes websocket sends; `_doc_lock` serializes
  joinDoc/applyOtUpdate; `_change_cond` signals long-poll waiters.

## Session lifecycle

1. `overleaf-mcp-login` (headed) → `storage_state.json` under the state dir.
2. `overleaf-mcp --agent-id <id>` starts; it eagerly claims its agent id (failing
   fast on a conflict), loads the shared session, and on the first tool opens the
   websocket and subscribes to all docs (the agent appears as a collaborator).
3. On a redirect to `/login` or 401, tools raise an "auth expired" error telling
   the operator to re-run the login. On exit the agent deregisters.
