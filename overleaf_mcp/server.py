"""MCP server exposing an Overleaf project to an AI agent over stdio.

Tool groups: projects, read/inspect, cursor-anchored tracked edits, the task
inbox (``%%bot`` / ``%%todo``), compile/logs/screenshots, and server/help.

Run with: ``overleaf-mcp --agent-id <id>`` (or ``python -m overleaf_mcp.server``).
"""

import argparse
import asyncio
import functools
import inspect
import logging
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from mcp.server.mcpserver import Image
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .client import OverleafClient
from .config import Config
from .editor import EditorError
from .github import build_issue
from .registry import AgentConflict
from .registry import read_live_agents
from .session import AuthError
from .session import OverleafHTTPError
from .socketio import SocketIOError

_LOGGER = logging.getLogger(__name__)
# Domain and input errors whose messages are safe and actionable for the agent.
# MCP SDK v2 strips messages from non-ToolError exceptions as server crashes.
_EXPECTED_TOOL_ERRORS = (
    AgentConflict,
    AuthError,
    EditorError,
    FileNotFoundError,
    OverleafHTTPError,
    PermissionError,
    SocketIOError,
    ValueError,
)


def _tool():
    """Registers an MCP tool while translating expected errors to ToolError."""

    def decorator(fn):
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args, **kwargs):
                try:
                    return await fn(*args, **kwargs)
                except _EXPECTED_TOOL_ERRORS as error:
                    raise ToolError(str(error)) from error

            mcp.tool()(async_wrapper)
        else:

            @functools.wraps(fn)
            def sync_wrapper(*args, **kwargs):
                try:
                    return fn(*args, **kwargs)
                except _EXPECTED_TOOL_ERRORS as error:
                    raise ToolError(str(error)) from error

            mcp.tool()(sync_wrapper)
        return fn

    return decorator

# Global server instructions are repeated in every exported tool description by
# some hosts. Keep the shared workflow in the single workflow_help tool instead.
mcp = MCPServer("overleaf")

_client: OverleafClient | None = None
_config: Config | None = None  # Set by main() from CLI args; None -> defaults.
_STARTED_AT = time.time()


def client() -> OverleafClient:
    """Returns the lazily built shared client, mapping auth errors to a hint."""
    global _client
    if _client is None:
        try:
            _client = OverleafClient(_config or Config.load())
        except AuthError as error:
            raise AuthError(
                f"Overleaf auth not available: {error} "
                "Run `overleaf-mcp-login` to (re)establish the session."
            ) from error
    return _client


# ---------- projects ----------


@_tool()
def list_projects(detail: bool = False) -> list[dict]:
    """List joined projects and pending invitations. detail=True adds metadata."""
    return client().list_projects(detail)


@_tool()
def current_project() -> dict:
    """Show the selected project (id, name, access level)."""
    return client().current_project()


@_tool()
def select_project(project_id: str) -> dict:
    """Switch the active project (persisted for this agent). Ids from list_projects."""
    return client().set_project(project_id)


@_tool()
def accept_project_invite(project_id: str) -> dict:
    """Approve and join one pending project invitation by id from list_projects."""
    return client().accept_project_invite(project_id)


# ---------- read / inspect ----------


@_tool()
def list_files(detail: bool = False) -> list[dict]:
    """List project paths and types. detail=True adds internal ids and sizes."""
    return client().list_files(detail)


@_tool()
def create_file(path: str) -> dict:
    """Reviewer-safe file request. Never creates a file; tells the agent to ask
    the project owner to create it in Overleaf."""
    path = path.strip()
    if not path:
        raise ValueError("path must not be empty")
    return {
        "path": path,
        "created": False,
        "requires_owner_action": True,
        "message": (
            "Reviewer access cannot create project files. Ask the user to "
            f"create an empty file named `{path}` in Overleaf, then retry "
            "after they confirm."
        ),
    }


@_tool()
def read_file(
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int | None = None,
    page: int = 1,
    start_char: int | None = None,
) -> dict:
    """Read live text without moving the cursor. Defaults to 100-line pages;
    bounded character reads return next_char for lossless continuation."""
    return client().read_file(
        path, start_line, end_line, max_chars, page, start_char
    )


@_tool()
def search(
    query: str,
    path: str | None = None,
    regex: bool = False,
    ignore_case: bool = False,
    context: int = 0,
    max_results: int = 20,
    line_chars: int = 200,
) -> dict:
    """Find text across docs — returns matching lines (doc + line), not whole files.
    path may be one doc or a directory prefix; each line is capped at line_chars,
    up to max_results hits (raise them if 'truncated')."""
    return client().search(
        query, path, regex, ignore_case, context, max_results, line_chars
    )


@_tool()
def download_file(path: str, max_bytes: int = 10_485_760) -> dict:
    """Download a binary project file to a local path (returns where it saved, not
    the bytes). Use read_file for text docs."""
    return client().download_file(path, max_bytes)


@_tool()
def list_changes(path: str, full: bool = False) -> dict:
    """List pending tracked-change suggestions on a doc (id, type, line, author, mine,
    length, text preview), fetched fresh. full=True adds complete text + position/
    author_id/ts. Use one of your own ids with undo/revise_change."""
    return client().editor().list_changes(path, full)


@_tool()
def list_comments(
    path: str | None = None,
    author: str | None = None,
    include_resolved: bool = False,
    full: bool = False,
    max_results: int = 100,
) -> dict:
    """Read review comments with document anchors and thread text. Omit path to
    scan all text documents; author filters by name, email, or user id. Resolved
    threads are hidden unless include_resolved=True; full=True adds ids and times."""
    return client().list_comments(
        path, author, include_resolved, full, max_results
    )


# ---------- cursor-anchored tracked edits ----------


@_tool()
def goto_file(path: str, line: int = 1, column: int = 0) -> dict:
    """Move the cursor to a file/line/column (prefer goto_text). Reads don't move it."""
    return client().editor().focus(path, line, column)


@_tool()
def goto_text(path: str, find: str, at: str = "after", nth: int = 1) -> dict:
    """Move the cursor before/after a piece of text (content-anchored, line-shift
    safe). at='after'|'before'; nth picks the occurrence."""
    return client().editor().goto_text(path, find, at, nth)


@_tool()
def select_to_text(
    find: str,
    at: str = "before",
    nth: int = 1,
    allow_backward: bool = False,
    max_chars: int | None = None,
) -> dict:
    """Extend the selection from the cursor to `find`, searching FORWARD (won't jump
    to an earlier match). Returns start/end/direction; allow_backward/max_chars guard."""
    return client().editor().select_to_text(
        find, at, nth, allow_backward, max_chars
    )


@_tool()
def insert_at_cursor(text: str, base_version: int | None = None) -> dict:
    """Insert text at the cursor; over a selection, replace it — only words that
    differ become suggestions. Set the cursor first with goto_text."""
    return client().editor().insert_at_cursor(text, base_version)


@_tool()
def delete_selection(base_version: int | None = None) -> dict:
    """Delete the selected span (goto_text + select_to_text). Tracked suggestion;
    the safe way to clear a region — never delete by line number."""
    return client().editor().delete_selection(base_version)


@_tool()
def delete_line_offset(
    first: int = 0, last: int = 0, base_version: int | None = None
) -> dict:
    """Delete whole lines relative to the cursor's line (offsets, not line numbers),
    keeping neighbours intact. Defaults to the cursor's line. Tracked suggestion."""
    return client().editor().delete_line_offset(first, last, base_version)


@_tool()
def replace_line_offset(
    first: int = 0,
    last: int = 0,
    text: str = "",
    base_version: int | None = None,
) -> dict:
    """Replace whole lines relative to the cursor's line with text, preserving line
    structure; only words that differ become suggestions."""
    return client().editor().replace_line_offset(
        first, last, text, base_version
    )


@_tool()
def edit_file(
    path: str, new_content: str, base_version: int | None = None
) -> dict:
    """Rewrite a document's ENTIRE content; only changed words become suggestions.
    For partial edits use the cursor tools instead."""
    return client().editor().set_content(path, new_content, base_version)


@_tool()
def undo_change(
    path: str, change_id: str, expect_chars: int | None = None
) -> dict:
    """Withdraw one of your own pending suggestions (id from list_changes). Pass
    expect_chars (its length) to refuse if the range grew by merging."""
    return client().editor().undo_change(path, change_id, expect_chars)


@_tool()
def revise_change(path: str, change_id: str, new_text: str) -> dict:
    """Rewrite one of your own insertion suggestions in place, as a word diff.
    Returns the live change_id (input echoed as previous_change_id)."""
    return client().editor().revise_change(path, change_id, new_text)


# ---------- task inbox (multi-agent) ----------


@_tool()
def whoami() -> dict:
    """This agent's id (for %%bot: <id> tasks), pid, and project. Unique among live
    agents; `overleaf-mcp --list-agents` lists them all."""
    return client().whoami()


@_tool()
def get_commands(status: str | None = None) -> dict:
    """List %%bot/%%todo task blocks addressed to THIS agent (status, task, doc,
    region). Optional status filter (todo/doing/done). Non-blocking."""
    return client().get_commands(status)


@_tool()
async def wait_for_command(timeout_seconds: int = 30) -> dict:
    """Block (server-side long-poll) until a new %%todo: for this agent appears, or
    time out. Loop it: wait -> claim_command -> edit -> complete_command."""
    timeout = max(1, min(int(timeout_seconds), 120))
    return await asyncio.to_thread(client().wait_for_command, timeout)


@_tool()
def claim_command(doc: str, task_contains: str | None = None) -> dict:
    """Claim an open task before starting: flip its %%todo: to %%doing:.
    task_contains disambiguates multiple tasks in one doc."""
    return client().claim_command(doc, task_contains)


@_tool()
def complete_command(doc: str, task_contains: str | None = None) -> dict:
    """Mark a claimed task finished: flip its %%doing: to %%done:."""
    return client().complete_command(doc, task_contains)


# ---------- compile / logs / images ----------


@_tool()
def compile_project(
    root_doc_id: str | None = None,
    draft: bool = True,
    clean: bool = False,
    detail: bool = False,
) -> dict:
    """Compile and return status, pages, and error/warning counts. draft=fast
    (images as boxes); clean=full rebuild of aux/BibTeX; detail adds build id,
    output files, and the error list."""
    active_client = client()
    res = active_client.compile(
        root_doc_id=root_doc_id, draft=draft, clean=clean
    )
    ok = res.status == "success"
    pages = None
    if ok:
        try:
            pages = active_client.page_count()
        except (
            FileNotFoundError,
            OverleafHTTPError,
            AuthError,
            OSError,
            RuntimeError,
            ValueError,
        ) as error:
            _LOGGER.debug("Could not count pages after compile: %s", error)
            pages = None
    out: dict = {
        "status": res.status,
        "incremental": not clean,
        "pages": pages,
    }
    try:  # Fold in diagnostics so a separate get_logs call isn't needed.
        logs = active_client.get_logs("errors")
        out["error_count"] = logs.get("error_count", 0)
        out["warning_count"] = logs.get("warning_count", 0)
        if detail or out["error_count"]:
            out["errors"] = logs.get("errors", [])
    except (
        FileNotFoundError,
        OverleafHTTPError,
        AuthError,
        OSError,
        RuntimeError,
        ValueError,
    ) as error:
        _LOGGER.debug("Could not fetch compile logs: %s", error)
    if detail:
        out["build_id"] = res.build_id
        out["output_files"] = [output["path"] for output in res.output_files]
    return out


@_tool()
def get_logs(kind: str = "errors") -> dict:
    """Parsed compile logs. kind: 'errors' | 'all' (errors+warnings) | 'raw'."""
    return client().get_logs(kind)


@_tool()
def get_page_count() -> int:
    """Pages in the most recently compiled PDF."""
    return client().page_count()


@_tool()
def screenshot(page: int = 1, dpi: int = 130, save_to_path: bool = False):
    """Render a page of the compiled PDF to a PNG (page: 1-indexed; dpi resolution).
    Returns an image to view (~2k vision tokens); save_to_path=True writes it to a
    local file and returns the path instead (~0 context) when you don't need to look."""
    active_client = client()
    png = active_client.screenshot(page=page, dpi=dpi)
    if save_to_path:
        scope = active_client.project_id or "default"
        dest = (
            active_client.cfg.state_dir / "downloads" / scope / f"page{page}.png"
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(png)
        return {
            "saved_to": str(dest),
            "bytes": len(png),
            "page": page,
            "dpi": dpi,
        }
    return Image(data=png, format="png")


# ---------- server / help ----------


@_tool()
def workflow_help() -> dict:
    """Read once before editing: reviewer-mode safety and the recommended workflow."""
    return {
        "mode": "review",
        "rules": [
            "Every source edit is a tracked suggestion pending owner acceptance.",
            "Find text with search, read only the needed range, and anchor edits with goto_text.",
            "Edits send only the words that differ.",
            (
                "Edits are checked against the version your text is based on "
                "(base_version, default: your last read_file/search of that doc). "
                "If someone changed the replaced text since, nothing is sent and "
                "conflict is returned: re-read, retry."
            ),
            "Use list_changes with undo_change or revise_change to manage suggestions.",
            "Reviewers cannot create files; call create_file to get the owner-action request.",
            "For assigned task blocks: wait_for_command, claim_command, edit, complete_command.",
            (
                "Use clean=True for a full reference rebuild and detail=True "
                "only when diagnostics are needed."
            ),
        ],
    }


@_tool()
def server_info() -> dict:
    """Version, build, runtime, and tool set of THIS running server — so you can
    confirm what is loaded without restarting to guess."""
    try:
        commit = (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(Path(__file__).parent),
                    "rev-parse",
                    "--short",
                    "HEAD",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=2,
            ).stdout.strip()
            or None
        )
    except (OSError, subprocess.SubprocessError):
        commit = None
    try:
        tools = sorted(tool.name for tool in mcp._tool_manager.list_tools())
    except (AttributeError, TypeError, RuntimeError):
        tools = None
    info: dict = {
        "version": __version__,
        "git_commit": commit,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "executable": sys.executable,
        "pid": os.getpid(),
        "uptime_seconds": round(time.time() - _STARTED_AT, 1),
        "tools": tools,
    }
    try:
        info["agent"] = client().whoami()
    except (AuthError, RuntimeError, OSError, ValueError):
        info["agent"] = None
    return info


@_tool()
def report_issue(
    title: str,
    body: str,
    kind: str = "bug",
    labels: list[str] | None = None,
) -> dict:
    """Prepare (not submit) a GitHub issue for ayghri/overleaf-mcp with non-sensitive
    diagnostics. Returns a gh_command + url; confirm with the user before filing.
    kind: bug | feature | question."""
    if not title.strip() or not body.strip():
        raise ValueError("report_issue needs a non-empty title and body")
    return build_issue(
        title.strip(),
        body,
        kind,
        __version__,
        platform.python_version(),
        platform.platform(),
        labels,
    )


def _print_agents() -> None:
    """Lists live agents (pid, agent id, project) from the state registry."""
    agents = read_live_agents(Config.load().state_dir)
    if not agents:
        print("no overleaf-mcp agents running")
        return
    print("running overleaf-mcp agents (pid  agent-id  project):")
    for agent in agents:
        print(
            f"  {agent.get('pid'):<7} "
            f"{agent.get('agent_id', '?'):<16} "
            f"{agent.get('project_id') or '-'}"
        )


def main() -> None:
    """CLI entry point for ``overleaf-mcp``."""
    parser = argparse.ArgumentParser(
        prog="overleaf-mcp",
        description=(
            "MCP server driving an Overleaf project as one identified agent."
        ),
    )
    parser.add_argument(
        "-a",
        "--agent-id",
        default=None,
        help=(
            "unique id for this agent (routes %%bot tasks, presence, registry). "
            "Must not collide with another running agent."
        ),
    )
    parser.add_argument(
        "-p",
        "--project",
        default=None,
        help=(
            "Overleaf project id to pin this agent to (else the agent's "
            "config file or a runtime select_project)."
        ),
    )
    parser.add_argument(
        "--auth-file",
        default=None,
        help=(
            "path to the session file from overleaf-mcp-login; defaults to "
            "the XDG state dir (~/.local/state/overleaf-mcp/auth/storage_state.json)."
        ),
    )
    parser.add_argument(
        "--list-agents",
        action="store_true",
        help="list running agents and exit",
    )
    args = parser.parse_args()

    if args.list_agents:
        _print_agents()
        return

    global _config
    try:
        _config = Config.load(
            agent_id=args.agent_id,
            project_id=args.project,
            storage_state=args.auth_file,
        )
        client()  # Eager: claims the agent-id now so conflicts fail fast.
    except (AgentConflict, AuthError, ValueError, RuntimeError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from error

    mcp.run()


if __name__ == "__main__":
    main()
