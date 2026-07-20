<p align="center">
  <img src="docs/overleafmcp-logo.png" alt="OverleafMCP" width="220">
</p>

# OverleafMCP

An **MCP server** that lets an AI agent operate on your [Overleaf](https://overleaf.com)
projects: browse projects, list and read files, edit them (as reviewable
tracked-change suggestions), trigger compiles, read error logs, and capture
rendered page images.

> [!IMPORTANT]
> **Requires an Overleaf paid plan (Pro).** The whole safety model relies on the
> agent editing as **tracked-change suggestions** ("review mode"), and Overleaf's
> track-changes feature is only available on paid plans — the project owner must
> be on a plan that enables track changes for the bot's edits to be suggestions
> the owner accepts or rejects. On a free project the agent cannot suggest, so it
> would have nothing safe to do. See [Review mode](#review-mode-safety--a-hard-invariant).

---

## 1. Install

```bash
# The server (no browser dependency) — run without installing, once on PyPI:
uvx overleaf-mcp --agent-id fox
# ...or install it as a tool:
pipx install overleaf-mcp            # or: pip install overleaf-mcp

# The one-time login needs a browser (Playwright) — an OPTIONAL extra:
pipx install "overleaf-mcp[login]"   # or: pip install "overleaf-mcp[login]"
python -m playwright install chromium

# From a clone during development:
pip install -e ".[login]"
```

The console scripts are `overleaf-mcp` (the server) and `overleaf-mcp-login`
(login only). **Playwright is an optional `login` extra** — the server never
imports it, so a plain `overleaf-mcp` install (and the Docker image) has no
browser stack.

## 2. Configure (`~/.config/overleaf-mcp/`)

Config lives in your XDG config dir, not the repo — so an installed copy works
from anywhere. Create `~/.config/overleaf-mcp/config.toml` (account-wide):

```toml
# ~/.config/overleaf-mcp/config.toml
base_url = "https://www.overleaf.com"   # or a self-hosted URL
email    = "bot@example.com"
password = "…"                          # only pre-fills the login form
```

That's all you need to configure. The server is **project-agnostic** — an agent
picks its project at runtime with `select_project` (by id). *Optionally*, give a
named agent a **default** project so it boots straight into one, via a per-agent
file:

```toml
# ~/.config/overleaf-mcp/agents/writer.toml   (optional)
project_id = "<your-project-id>"   # from the project URL, or list_projects
```

Any setting can be overridden by an env var (`OVERLEAF_BASE_URL`,
`OVERLEAF_EMAIL`, `OVERLEAF_PASSWORD`, `OVERLEAF_PROJECT_ID`, `OVERLEAF_AGENT_ID`)
or a CLI flag. Precedence: **flag > env > agent file > global file > default**.

## 3. Authenticate (one-time, headed browser required)

overleaf.com guards `/login` with a **reCAPTCHA** and blocks breached passwords
from new devices, so login **cannot** be automated. You sign in once in a real
browser; the session cookie is then reused headlessly by every agent.

```bash
overleaf-mcp-login
```

This opens a Chromium window with the form pre-filled — **solve the captcha and
sign in**. On success it saves the session and closes. Run it where there's a
display; the saved session file is portable if the host is headless.

## 4. Where things are stored

| Path | Purpose |
|------|---------|
| `~/.config/overleaf-mcp/config.toml` | Account-wide settings |
| `~/.config/overleaf-mcp/agents/<id>.toml` | Optional per-agent default project |
| `~/.local/state/overleaf-mcp/auth/storage_state.json` | Session cookie (~8-day `overleaf_session2`; re-run login when it expires) |
| `~/.local/state/overleaf-mcp/run/<id>.json` | Live registry: agent_id → project (+ pid) |
| `~/.local/state/overleaf-mcp/agents/<id>.project` | An agent's last runtime `select_project` |

(Override the roots with `OVERLEAF_CONFIG_DIR` / `OVERLEAF_STATE_DIR`.)

## 5. Register with your MCP client

Standard stdio MCP server — any MCP-compatible client works. It is **not tied to a
project**: register it once, and the agent picks its project at runtime with
`select_project`. Give it a unique `--agent-id` (identifies who did what and routes
tasks); omit it and one is auto-assigned. A second server claiming a live id is
refused.

**Claude Code**
```bash
claude mcp add overleaf -s user -- overleaf-mcp --agent-id writer
claude mcp list        # -> overleaf ... ✔ Connected
```
Restart Claude Code (servers load at session start).

**OpenCode** — `opencode.json` (or `~/.config/opencode/opencode.json`)
```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "overleaf": {
      "type": "local",
      "command": ["overleaf-mcp", "--agent-id", "writer"],
      "enabled": true
    }
  }
}
```

**OpenAI Codex CLI** — `~/.codex/config.toml`
```toml
[mcp_servers.overleaf]
command = "overleaf-mcp"
args = ["--agent-id", "writer"]
```

**Claude Desktop / Cursor / Cline / Windsurf** — JSON config
```json
{
  "mcpServers": {
    "overleaf": { "command": "overleaf-mcp", "args": ["--agent-id", "writer"] }
  }
}
```

Point at a non-default session file with `--auth-file <path>` (falls back to the
XDG default when omitted); pass the same path to `overleaf-mcp-login --auth-file`
so login writes where the server reads.

The client launches the server as a subprocess on demand. `overleaf-mcp
--list-agents` shows the live agents (pid, id, project); `whoami` returns this
agent's id and pid. The server ships **usage guidance in its MCP `instructions`**
(edit style, review-mode/tracked-change behavior, presence), so any client that
surfaces them gets the working rules without extra prompting.

### Multiple agents (multi-agent)

For concurrent work, run one server per agent, each with its own `--agent-id`.
Each is an independent live connection and **picks its own project** (via
`select_project`, or a default pin), so each shows up as a **distinct collaborator
with its own cursor** — that's what makes actions attributable. The state registry
tracks the **agent_id → project** mapping (`--list-agents`). Agent ids are
**unique among live instances**: a second server with an id already running is
rejected, so two agents never silently share one identity. They all share the one
saved session.

## Run in Docker

The server runs headless in a container; only the **one-time login stays on your
host** (it needs a real browser for the captcha). The image ships **no browser
engine** — it just reuses the session cookie you mount in.

```bash
# 1. Log in once on a machine with a display (writes the session file):
overleaf-mcp-login

# 2. Build the image (from this repo):
docker build -t overleaf-mcp .
```

Register it with your MCP client as a `docker run` command — stdio passes through
with `-i`. Config and the session are mounted **read-only**; runtime state is
ephemeral (in the container's `/tmp`):

```bash
claude mcp add overleaf -s user -- \
  docker run -i --rm \
    -v ~/.config/overleaf-mcp:/config:ro \
    -v ~/.local/state/overleaf-mcp/auth:/session:ro \
    overleaf-mcp --agent-id writer
```

The same `docker run …` line is what you put as the `command`/`args` in any MCP
client config (OpenCode, Codex, Claude Desktop, …).

- **Credentials**: read from the mounted `config.toml`. Instead of mounting
  `/config` you can pass `-e OVERLEAF_EMAIL=… -e OVERLEAF_PASSWORD=… -e
  OVERLEAF_BASE_URL=…`.
- **Paths**: `~` is expanded by your shell when you run `claude mcp add`; in a
  hand-edited JSON config use **absolute** paths for the `-v` mounts.
- **User**: runs as **root** by default so it can read your `600`-permission
  session/config and writes nothing to the host. To run non-root, add
  `--user <uid>:<gid>` (a literal uid — `$(id -u)` won't expand inside a client
  config) and ensure the mounted files are readable by it.
- **Expiry**: when the session lapses (~8 days), re-run `overleaf-mcp-login` on
  the host — no rebuild needed.

## Task inbox (assigning work in the document)

Each agent has an **agent id** (`--agent-id`, or a random free name; ask via
`whoami`). You assign work by dropping a block into the LaTeX source as `%%`
comments (invisible in the PDF), addressed to an agent by that id:

```latex
%%bot: writer
%%todo: rewrite this paragraph to be punchier
Old paragraph text that the writer agent should work on...
%%end bot: writer
```

The workflow:
1. The agent calls **`wait_for_command`** — a *server-side long-poll* that blocks
   until a new `%%todo:` for its id appears (or times out). Because the watching
   lives in the server, **any MCP client (Claude Code, OpenCode, Codex) drives it
   the same way** — just call it in a loop; no client-specific polling feature
   needed. (`get_commands` lists tasks without blocking.)
2. It **claims** the task with `claim_command` — flipping `%%todo:` → `%%doing:`
   so other agents and you can see who owns it.
3. It applies its edits (tracked suggestions) inside the block's region.
4. It marks it finished with `complete_command` — `%%doing:` → `%%done:`.

With several agents running, a block only routes to the agent whose id it names,
so tasks fan out cleanly.

| Tool | Description |
|------|-------------|
| `whoami` | This agent's id, pid, and project |
| `wait_for_command(timeout_seconds=30)` | Block until a new task for this agent arrives (long-poll) |
| `get_commands(status?)` | List task blocks addressed to this agent (no wait) |
| `claim_command(doc, task_contains?)` | Claim a task (`%%todo:` → `%%doing:`) |
| `complete_command(doc, task_contains?)` | Finish a task (`%%doing:` → `%%done:`) |

---

## Tools

**Projects**

| Tool | Description |
|------|-------------|
| `list_projects` | List account projects (id, name, access_level, last_updated, active) |
| `current_project` | Show the currently selected project |
| `select_project(project_id)` | Switch the active project (persisted) |

**Read / inspect** (files/reads over the live channel; compile/logs/images over HTTP)

| Tool | Description |
|------|-------------|
| `list_files` | List project files from the live file tree (path, type) |
| `search(query, path?, regex?, ignore_case?, context?, max_results?)` | Find text across docs — matching lines (doc + line), not whole files. `path` accepts a single doc or a directory prefix (e.g. `sections`) |
| `read_file(path, start_line?, end_line?, max_chars?)` | Read a doc live (does not move the cursor); `max_chars` caps output |
| `download_file(path, max_bytes?)` | Download a binary file to a local path (returns the path, not bytes) |
| `compile_project(root_doc_id?, draft?, clean?, detail?)` | Compile → status, pages, error/warning counts. `clean` forces a full rebuild; `detail` adds build id + output files |
| `get_logs(kind=errors\|all\|raw)` | Parsed compile errors/warnings |
| `get_page_count()` | Pages in the last compiled PDF |
| `screenshot(page=1, dpi=130, save_to_path?)` | Rendered PDF page as an image; `save_to_path` writes it to a file (≈0 context) instead |
| `list_changes(path)` | Pending tracked-change suggestions + comments |

**Edit** — cursor-based, anchored to content (submitted as tracked-change suggestions):

| Tool | Description |
|------|-------------|
| `goto_text(path, find, at=after\|before, nth=1)` | Move the cursor before/after a piece of text |
| `goto_file(path, line=1, column=0)` | Move the cursor to a line/column |
| `select_to_text(find, at=before\|after, nth=1, allow_backward=false, max_chars?)` | Extend the selection to text **found forward from the cursor** (never an earlier occurrence); returns start/end/direction. `allow_backward`/`max_chars` are safety controls |
| `insert_at_cursor(text)` | Paste at the cursor (replacing any selection) |
| `delete_selection()` | Delete the selected character span |
| `delete_line_offset(first=0, last=0)` | Delete whole lines relative to the cursor (keeps line structure) |
| `replace_line_offset(first=0, last=0, text)` | Replace whole lines relative to the cursor |
| `edit_file(path, new_content)` | Rewrite a whole document (minimal diff) |
| `undo_change(path, change_id, expect_chars?)` | Withdraw one of the bot's own suggestions. Pass `expect_chars` (from `list_changes`) to refuse if the range grew by merging with an adjacent change |
| `revise_change(path, change_id, new_text)` | Rewrite an insertion suggestion in place |

**Help**

| Tool | Description |
|------|-------------|
| `server_info()` | Version, git commit, runtime, and live tool set of this server (confirm what's loaded without restarting) |
| `report_issue(title, body, kind=bug\|feature\|question, labels?)` | Prepare a GitHub issue for [ayghri/overleaf-mcp](https://github.com/ayghri/overleaf-mcp) with diagnostics — returns a prefilled `url` + `gh_command`; **does not submit** (no doc content or project id included) |

## Typical workflow

1. *"List my Overleaf projects"* → `list_projects`
2. *"Work on KATA"* → `select_project`
3. *"Show file list / find the intro / read paper.tex"* → `list_files`, `search`, `read_file`
4. *"Add a sentence after the intro"* → `goto_text` then `insert_at_cursor`
5. *"Clear the Experiments section"* → `goto_text` + `select_to_text` + `delete_selection`
6. *"Compile and show page 1 + any errors"* → `compile_project`, `screenshot`, `get_logs`
7. Review the suggestions in Overleaf and accept/reject them.

## Live presence & subscription

The bot works as a real-time collaborator. The first file/read/edit tool opens a
persistent websocket, so **the bot appears as an active user** in the project's
collaborator list and stays there while the server runs. Its **cursor follows
what it edits** — the editing tools move the cursor to where they act, so a
person watching in Overleaf can follow along (reads do *not* move it; `goto_file`
and `goto_text` move it explicitly).

The connection also **subscribes to live changes asynchronously**, so the bot's
in-memory state always matches Overleaf without a tool call: a background worker
subscribes to every document on connect and applies everyone's edits to its copy
in real time, so reads reflect your latest typing instantly (from cache, no
re-fetch), and file-tree changes flow into `list_files`. (Mechanics — join
serialization, drift re-join — are in `docs/ARCHITECTURE.md`.)

## Review mode (safety) — a hard invariant

Every edit is submitted as a **tracked-change suggestion**, so the project owner
accepts/rejects each one — nothing is ever applied directly, and any change can be
reverted. This is enforced in code, not by the account's role: `apply_op` always
attaches a `meta.tc` id and **never branches on permission level**, so even if the
bot account were promoted to full editor, the MCP would *still* only suggest. The
bot may revise or withdraw its own suggestions (`undo_change` / `revise_change`),
but it can never accept/reject or edit directly. Use `list_changes` to see what
is pending.

> **Requires Overleaf Pro.** Tracked changes ("track changes" / review mode) are a
> **paid** Overleaf feature: the project owner must be on a plan that enables track
> changes so the bot's edits register as suggestions. Without it, Overleaf rejects
> a tracked-change op (`not authorized`) and the agent has no safe way to edit —
> this MCP does not fall back to writing directly, by design. (Reviewer-level
> accounts also cannot accept/reject or create files; those need editor access,
> which the review-only model intentionally forgoes.)

## Concurrent-edit safety

Edits are safe to apply while a human types in the same project — by design, not
by conflict-detection ceremony:

- **Work by the cursor, anchored to content.** `goto_text` places the cursor at a
  piece of text; the cursor is then **transformed through concurrent edits** — if
  someone inserts a line above it, the cursor moves with the content — so
  `insert_at_cursor` / `delete_selection` always act on the intended spot.
  (Verified: a second connection inserting text above the cursor shifted it by
  exactly that many characters, and the paste still landed correctly.)
- **Never delete/replace by line number** while a human may be editing: a
  concurrent insert shifts the lines and the edit lands wrong. Use
  `goto_text` + `select_to_text` + `delete_selection` instead.
- **Selections extend forward from the cursor.** `select_to_text` finds its target
  at/after the cursor, so when the anchor text repeats (e.g. `\end{proof}`) the
  selection can't silently resolve an *earlier* occurrence and grow backward over
  unrelated text. A would-be backward selection raises unless `allow_backward=true`,
  and `max_chars` caps the size — so a mis-anchored select fails loudly instead of
  deleting the wrong span.
- **Server-side OT** transforms concurrent ops, and **everything is a suggestion**
  (review mode), so the worst case is a misplaced suggestion you reject.

## Layout

```
overleaf_mcp/
  config.py    XDG config/state, global + per-agent files, agent-id resolution
  auth.py      One-time headed login -> state auth/storage_state.json
  session.py   Cookie-backed HTTP session + CSRF handling
  socketio.py  Legacy Socket.IO 0.9 transport (handshake, frames, acks, emit)
  textops.py   Pure text/OT/cursor helpers (apply/transform ops, offsets, diff)
  editor.py    Live subscription, content-anchored cursor, tracked edits (on socketio + textops)
  commands.py  Parse %%bot / %%todo task blocks from the document
  registry.py  Live agent registry (who's running, on what project; conflict guard)
  github.py    Prepare (not submit) a GitHub issue for report_issue
  client.py    Projects, files, search, compile/logs/screenshot, editing facade, inbox
  server.py    FastMCP server (stdio): tools + CLI (--agent-id / --project / --auth-file / --list-agents)
tests/         Offline unit suite (pytest)
docs/ARCHITECTURE.md
```

## Development

```bash
pip install -e .            # includes the dev group (pytest)
python -m pytest -q         # offline unit suite (no Overleaf session needed)
ruff check overleaf_mcp/ tests/
```

Contribution guidance — code style, the hard invariants (review-mode,
cursor-anchored edits, the ~50ms latency budget for interactive actions), how to
add a tool, and how to run the tests — lives in the **`contributing` skill**
(`.claude/skills/contributing/SKILL.md`).

## Troubleshooting

- **Tools error with "auth expired" / "No session"** → the cookie lapsed; re-run
  `overleaf-mcp-login` (headed).
- **"No Overleaf project selected"** → set `project_id` in the agent's config file,
  pass `--project`, or call `select_project`.
- **"agent-id … is already running"** → another server holds that id; pick a
  different `--agent-id`, or check `overleaf-mcp --list-agents`.
- **`claude mcp list` shows ✗** → run `overleaf-mcp --agent-id test` in a terminal
  to see startup errors (auth, config).
