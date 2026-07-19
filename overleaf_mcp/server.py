"""MCP server exposing an Overleaf project to an AI agent over stdio.

Groups of tools: project selection, read/inspect, cursor-based editing (as
tracked-change suggestions), compile/logs/screenshots, and a multi-agent task
inbox (%%bot / %%todo blocks in the document).

Run with:  overleaf-mcp --agent-id <id>    (or  python -m overleaf_mcp.server)
"""

import argparse
import asyncio
import sys

from mcp.server.fastmcp import FastMCP, Image

from .client import AgentConflict, OverleafClient, read_live_agents
from .config import Config
from .session import AuthError

INSTRUCTIONS = """\
Operate an Overleaf (LaTeX) project as a live collaborator.

Working style:
- Select a project first (list_projects, select_project) unless one is preset.
- To find something, use search (returns matching lines, not whole files) rather
  than reading files in full; then read_file a range or goto_text to the hit.
- Read a file before rewriting part of it so line numbers are current.

Identity & task inbox (multi-agent):
- You have an agent id (call whoami); tell the user so they can address you.
  It is unique among running agents, so it identifies you specifically.
- Humans assign work in `%%` comments in the document:
      %%bot: <your id>
      %%todo: <task>
      ... region the change applies to ...
      %%end bot: <your id>
- To watch for work, call wait_for_command in a loop: it blocks until a new
  `%%todo:` for you appears (a server-side long-poll, so it works from any
  client with no client-side loop). Then claim_command (flips
  `%%todo:`->`%%doing:`) so others don't duplicate it, apply your edits inside
  that block's region, and complete_command (`%%doing:`->`%%done:`).
  get_commands lists tasks without blocking. Only act on blocks for your own id.

Editing (the bot is a reviewer; every edit is a tracked-change SUGGESTION the
project owner accepts or rejects, so nothing is ever destructive). Work by the
CURSOR anchored to CONTENT, never by line numbers -- the cursor is transformed
through concurrent edits, so it never slips even while a human types:
- ADD content: goto_text to place the cursor (before/after some text), then
  insert_at_cursor -- like paste.
- CLEAR or REPLACE a character span: goto_text to the start, select_to_text to
  the end, then delete_selection (or insert_at_cursor to replace). Anchor both
  ends to content (e.g. surrounding \\section{...} headings), never line numbers.
- CLEAR or REPLACE whole LINES (without merging neighbours): goto_text to a line,
  then delete_line_offset / replace_line_offset with offsets relative to the
  cursor. delete_selection deletes an exact character range, which can join two
  lines at its boundary; the line-offset ops keep line structure intact.
- edit_file rewrites a whole document (minimal diff); use it only for a wholesale
  rewrite, not to change part of one.
- REVISE your own earlier suggestions: list_changes gives each change an id; then
  undo_change withdraws it cleanly or revise_change rewrites an insertion's text.
  You cannot accept/reject changes (that needs editor permission, not review).
- Don't run defensive checks mid-task; the anchored cursor and change tracking
  are the safety net.

Presence: edits and goto_file move the bot's cursor to what it touches so a
watching collaborator can follow along; plain reads do NOT move the cursor.

Compile/inspect: compile_project runs in draft mode with auto-compile; get_logs
returns errors/warnings; screenshot renders a PDF page to an image.

Multiple server instances may run at once (multi-agent); each is an independent
live connection.\
"""

mcp = FastMCP("overleaf", instructions=INSTRUCTIONS)

_client: OverleafClient | None = None
_config: Config | None = None  # set by main() from CLI args; None -> env defaults


def client() -> OverleafClient:
    """Return the lazily built shared client, mapping auth failures to a hint."""
    global _client
    if _client is None:
        try:
            _client = OverleafClient(_config or Config.load())
        except AuthError as error:
            raise RuntimeError(
                f"Overleaf auth not available: {error} "
                f"Run `overleaf-mcp-login` to (re)establish the session."
            ) from error
    return _client


@mcp.tool()
def list_projects() -> list[dict]:
    """List the Overleaf projects on the account.

    Each entry has id, name, access_level (e.g. 'review', 'owner', 'readOnly'),
    last_updated, and 'active' (whether it is the currently selected project).
    """
    return client().list_projects()


@mcp.tool()
def current_project() -> dict:
    """Show the currently selected project (id, name, access level)."""
    return client().current_project()


@mcp.tool()
def select_project(project_id: str) -> dict:
    """Switch the active Overleaf project that all other tools operate on.

    The selection is persisted, so it survives server restarts. Use
    list_projects to discover ids.
    """
    return client().set_project(project_id)


@mcp.tool()
def list_files() -> list[dict]:
    """List all files in the Overleaf project (from the live file tree).

    Returns one entry per file with its path and type ('doc' for editable text
    or 'binary'). Opening this connection makes the bot appear as active in the
    project's collaborator list.
    """
    return client().list_files()


@mcp.tool()
def read_file(path: str, start_line: int | None = None, end_line: int | None = None) -> dict:
    """Read a document over the live channel (does NOT move the bot's cursor).

    Reads reflect the current document state (including pending tracked changes).
    Reading never moves the cursor — only goto_file/goto_text and edits do — so
    background reads don't yank the visible cursor around. Binary files return
    metadata only.

    Args:
        path: File path as shown by list_files (e.g. 'paper.tex').
        start_line: First line to return (1-indexed). Omit for start of file.
        end_line: Last line to return (inclusive). Omit for end of file.
    """
    return client().read_file(path, start_line, end_line)


@mcp.tool()
def search(
    query: str,
    path: str | None = None,
    regex: bool = False,
    ignore_case: bool = False,
    context: int = 0,
    max_results: int = 50,
) -> dict:
    """Search the project for text and get back only the matching lines.

    Use this to locate something without reading whole files into context: each
    hit gives the doc, 1-indexed line, and the matching line. Jump to a hit with
    goto_text, or read around it with read_file(path, start_line, end_line).
    Matches the current live document state (including pending edits).

    Args:
        query: Substring to find, or a regular expression if regex=True.
        path: Restrict to one document, or a directory prefix (e.g. "sections")
            to search every doc under it; omit to search all docs.
        regex: Treat query as a Python regular expression.
        ignore_case: Case-insensitive match.
        context: Include this many surrounding lines on each side of a hit.
        max_results: Cap on hits returned (scan stops once reached; 'truncated' flags it).
    """
    return client().search(query, path, regex, ignore_case, context, max_results)


@mcp.tool()
def goto_file(path: str, line: int = 1, column: int = 0) -> dict:
    """Move the bot's cursor to a file/line/column (does not read content).

    Reading a file does NOT move the cursor; only this and edits do. Use this to
    place the cursor where you want to paste, then call insert_at_cursor.
    """
    return client().focus(path, line, column)


@mcp.tool()
def goto_text(path: str, find: str, at: str = "after", nth: int = 1) -> dict:
    """Move the cursor to just before/after a piece of text (content-anchored).

    Robust to line shifts — prefer this over goto_file's line numbers. `at` is
    'after' (default) or 'before'; `nth` picks which occurrence. The cursor then
    stays anchored even if a human edits elsewhere (it moves with the text).
    """
    return client().goto_text(path, find, at, nth)


@mcp.tool()
def select_to_text(
    find: str,
    at: str = "before",
    nth: int = 1,
    allow_backward: bool = False,
    max_chars: int | None = None,
) -> dict:
    """Extend the selection from the cursor to a piece of text (searches FORWARD).

    Together with goto_text this selects a range by its boundaries' content:
    goto_text(start) then select_to_text(end). Both ends stay anchored through
    concurrent edits. Then delete_selection or insert_at_cursor acts on it.

    The match is found at/after the cursor, so when `find` (e.g. `\\end{proof}`)
    occurs many times the selection can't silently jump to an earlier one and grow
    backward. Returns start/end/direction. Pass allow_backward=True to select an
    earlier occurrence, or max_chars to cap the selection size as a safety guard.
    """
    return client().select_to_text(find, at, nth, allow_backward, max_chars)


@mcp.tool()
def insert_at_cursor(text: str) -> dict:
    """Paste text at the cursor (replacing any selection), like copy/paste.

    Set the cursor first with goto_text (or goto_file). The cursor is anchored
    through concurrent edits, so this never lands on the wrong spot — no line
    numbers to re-check. Submitted as a tracked-change suggestion.
    """
    return client().insert_at_cursor(text)


@mcp.tool()
def delete_selection() -> dict:
    """Delete the selected span (set via goto_text + select_to_text).

    The selection is anchored through concurrent edits, so it deletes exactly the
    intended range even while a human types. Submitted as a tracked-change
    suggestion. This is the safe way to clear a region — never delete by line.
    """
    return client().delete_selection()


@mcp.tool()
def delete_line_offset(first: int = 0, last: int = 0) -> dict:
    """Delete whole lines relative to the cursor's line (offsets, not line numbers).

    Deletes lines cursor-row+first .. cursor-row+last inclusive, in full (with
    their newlines), so neighbouring lines keep their own lines — unlike a
    character selection, this never merges two lines. Offsets are relative to the
    content-anchored cursor (place it with goto_text). Defaults delete the
    cursor's own line. Tracked-change suggestion.
    """
    return client().delete_line_offset(first, last)


@mcp.tool()
def replace_line_offset(first: int = 0, last: int = 0, text: str = "") -> dict:
    """Replace whole lines relative to the cursor's line with text.

    Replaces the content of lines cursor-row+first .. cursor-row+last with `text`,
    keeping the surrounding line structure. Offsets are relative to the
    content-anchored cursor. Tracked-change suggestion.
    """
    return client().replace_line_offset(first, last, text)


@mcp.tool()
def edit_file(path: str, new_content: str) -> dict:
    """Rewrite a document's ENTIRE content with new_content, as a minimal diff.

    Only for a wholesale rewrite of a document. To add or change part of one, use
    the cursor tools (goto_text + insert_at_cursor / select_to_text +
    delete_selection). Submitted as tracked-change suggestions; nothing is applied
    destructively.
    """
    return client().edit_file(path, new_content)


@mcp.tool()
def list_changes(path: str) -> dict:
    """List pending tracked-change suggestions on a document.

    Each entry has an `id`, `type` (insert/delete), `position`, `length`, `text`,
    and `author_id`. Use the id with undo_change / revise_change to revise your
    own earlier suggestions.
    """
    return client().list_changes(path)


@mcp.tool()
def undo_change(path: str, change_id: str, expect_chars: int | None = None) -> dict:
    """Withdraw one of the bot's own pending suggestions (from list_changes).

    Cancels an insertion (deletes exactly what was inserted) or restores a
    suggested deletion. This is how to revise/retract an edit you already made.
    (Reviewers cannot accept/reject changes; that needs editor permission.)

    Caveat: Overleaf merges adjacent same-author tracked ranges, so a change's live
    length can grow (e.g. after undoing a neighbouring deletion). Pass expect_chars
    (the 'length' from list_changes you intend to undo) to make the undo refuse if
    the range no longer matches, instead of removing a larger merged span. Returns
    the affected start/end so you can confirm.
    """
    return client().undo_change(path, change_id, expect_chars)


@mcp.tool()
def revise_change(path: str, change_id: str, new_text: str) -> dict:
    """Rewrite the text of one of the bot's own pending insertion suggestions.

    Replaces the inserted text in place so it stays one clean suggestion instead
    of stacking nested changes. `change_id` comes from list_changes. For deletions
    use undo_change.
    """
    return client().revise_change(path, change_id, new_text)


@mcp.tool()
def whoami() -> dict:
    """This agent's id (for `%%bot: <id>` tasks), process pid, and project.

    The agent id is unique among running agents, so it identifies you; tell the
    user so they can route tasks to you and see which agent did what. `overleaf-mcp
    --list-agents` shows all live agents. Each running server is one agent.
    """
    return client().whoami()


@mcp.tool()
def report_issue(
    title: str, body: str, kind: str = "bug", labels: list[str] | None = None
) -> dict:
    """Prepare a GitHub issue for the overleaf-mcp project (ayghri/overleaf-mcp).

    Use when the user hits a bug in, or wants a feature for, the MCP server itself
    (not their document). It formats the report and attaches non-sensitive
    diagnostics (version, python, platform) — it never includes the project id or
    any document content.

    It does NOT submit the issue. To file it, submit on the user's behalf with the
    returned `gh_command` via the GitHub CLI or a GitHub agent/MCP if one is
    available, otherwise give the user the `url` to open and submit. Confirm with
    the user before submitting. kind is 'bug' | 'feature' | 'question'.
    """
    return client().report_issue(title, body, kind, labels)


@mcp.tool()
def get_commands(status: str | None = None) -> dict:
    """Fetch task blocks in the document addressed to THIS bot (see whoami).

    Humans write, in `%%` comments:
        %%bot: <your id>
        %%todo: <task>
        ... region the change applies to ...
        %%end bot: <your id>
    Returns each block's status (todo/doing/done), task text, document, and the
    region line range to work in. Optionally filter by status (e.g. 'todo').
    """
    return client().get_commands(status)


@mcp.tool()
async def wait_for_command(timeout_seconds: int = 30) -> dict:
    """Block until a new task addressed to THIS bot appears, then return it.

    A server-side long-poll: it waits on the live document subscription and
    returns as soon as an unseen `%%todo:` block for your id shows up, or an empty
    result on timeout. Call it in a loop to watch for work — this is how to watch
    from any client (Claude Code, OpenCode, Codex) without a client-side loop:
    wait_for_command -> claim_command -> do the edits -> complete_command -> repeat.
    """
    timeout = max(1, min(int(timeout_seconds), 120))
    return await asyncio.to_thread(client().wait_for_command, timeout)


@mcp.tool()
def claim_command(doc: str, task_contains: str | None = None) -> dict:
    """Claim an open task before starting it: flip its `%%todo:` to `%%doing:`.

    Do this first so other agents and the human see you own it. `task_contains`
    disambiguates when a document has several tasks for you.
    """
    return client().claim_command(doc, task_contains)


@mcp.tool()
def complete_command(doc: str, task_contains: str | None = None) -> dict:
    """Mark a claimed task finished: flip its `%%doing:` to `%%done:`."""
    return client().complete_command(doc, task_contains)


@mcp.tool()
def compile_project(root_doc_id: str | None = None, draft: bool = True) -> dict:
    """Trigger a LaTeX compile of the project and return a status summary.

    Compiles run in draft mode with auto-compile enabled by default. Draft mode
    is fast but draws images as empty boxes; pass draft=False for a full-fidelity
    render (e.g. before screenshotting figures).

    Args:
        root_doc_id: Optional doc id to compile as root; defaults to the
            project's configured root document.
        draft: Draft mode (fast, images as boxes) when True (default).
    """
    res = client().compile(root_doc_id=root_doc_id, draft=draft)
    return {
        "status": res.status,
        "build_id": res.build_id,
        "pages": client().page_count() if res.status == "success" else None,
        "output_files": [o["path"] for o in res.output_files],
    }


@mcp.tool()
def get_logs(kind: str = "errors") -> dict:
    """Return parsed compile logs.

    Args:
        kind: 'errors' for errors only, 'all' for errors + warnings, or 'raw'
            for the unparsed LaTeX log text.
    """
    return client().get_logs(kind)


@mcp.tool()
def get_page_count() -> int:
    """Return the number of pages in the most recently compiled PDF."""
    return client().page_count()


@mcp.tool()
def screenshot(page: int = 1, dpi: int = 130) -> Image:
    """Render a page of the compiled PDF to a PNG image.

    Args:
        page: 1-indexed page number.
        dpi: Render resolution (higher = sharper/larger). Default 130.
    """
    png = client().screenshot(page=page, dpi=dpi)
    return Image(data=png, format="png")


def _print_agents() -> None:
    """List live agents (pid, agent id, project) from the state registry."""
    agents = read_live_agents(Config.load().state_dir)
    if not agents:
        print("no overleaf-mcp agents running")
        return
    print("running overleaf-mcp agents (pid  agent-id  project):")
    for a in agents:
        print(f"  {a.get('pid'):<7} {a.get('agent_id', '?'):<16} {a.get('project_id') or '-'}")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="overleaf-mcp",
        description="MCP server driving an Overleaf project as one identified agent.",
    )
    parser.add_argument(
        "-a", "--agent-id", default=None,
        help="unique id for this agent (routes %%bot tasks, presence, registry). "
             "Must not collide with another running agent.",
    )
    parser.add_argument(
        "-p", "--project", default=None,
        help="Overleaf project id to pin this agent to (else the agent's config "
             "file or a runtime select_project).",
    )
    parser.add_argument(
        "--auth-file", default=None,
        help="path to the session file from overleaf-mcp-login; defaults to the "
             "XDG state dir (~/.local/state/overleaf-mcp/auth/storage_state.json).",
    )
    parser.add_argument(
        "--list-agents", action="store_true", help="list running agents and exit",
    )
    args = parser.parse_args()

    if args.list_agents:
        _print_agents()
        return

    global _config
    _config = Config.load(
        agent_id=args.agent_id, project_id=args.project, storage_state=args.auth_file
    )
    try:
        client()  # eager: claims the agent-id now so a conflict fails fast
    except AgentConflict as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from error

    mcp.run()


if __name__ == "__main__":
    main()
