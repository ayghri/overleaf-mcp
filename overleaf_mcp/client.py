"""Read, compile, inspect, and edit an Overleaf project.

Files, compiles, logs, and page images go over HTTP with the persisted session
(see session.py). Live document editing is delegated to the websocket editor
(see editor.py).
"""

import atexit
import contextlib
import json
import os
import platform
import random
import re
import time
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from urllib.parse import quote

import fitz  # PyMuPDF

from . import __version__
from .commands import parse_command_blocks
from .config import Config
from .editor import OverleafEditor
from .github import build_issue
from .registry import BOT_NAMES
from .registry import AgentConflict
from .registry import read_live_agents
from .session import AuthError
from .session import OverleafSession
from .textops import utf16_index_to_py

# Page size (lines) for an unbounded read_file, to bound per-call context.
_READ_PAGE_LINES = 100

@dataclass
class CompileResult:
    status: str
    build_id: str | None
    output_files: list[dict] = field(default_factory=list)
    pdf_download_domain: str = ""
    clsi_server_id: str = ""


@dataclass(frozen=True)
class ProjectInvite:
    """A pending project invitation discovered in dashboard notifications."""

    project_id: str
    name: str | None
    invited_by: str | None
    expires: str | None
    token: str


class OverleafClient:
    """High-level operations on the currently selected Overleaf project."""

    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or Config.from_env()
        self.session = OverleafSession(self.cfg)
        # One agent per running server. A given agent_id must be unique among live
        # instances, so actions can be attributed and %%bot tasks routed cleanly.
        self.agent_id = self._claim_agent_id(self.cfg.agent_id)
        self._delivered: set[tuple[str, str]] = (
            set()
        )  # (doc, task) already handed out
        self._active_project_file = (
            self.cfg.state_dir / "agents" / f"{self.agent_id}.project"
        )
        self._project_id = self._load_active_project()

        self._last_compile: CompileResult | None = None
        self._pdf_cache: tuple[str, bytes] | None = (
            None  # (build_id, pdf bytes)
        )
        self._editor: OverleafEditor | None = None
        # id -> {name, access_level}, filled by list_projects so current_project
        # stays local (no per-call HTTP, which also risks a 429).
        self._project_meta: dict[str, dict] = {}

        self._register()
        atexit.register(self._deregister)

    def _claim_agent_id(self, requested: str) -> str:
        """Resolve this server's agent id, refusing to collide with a live one."""
        live = {a["agent_id"] for a in read_live_agents(self.cfg.state_dir)}
        if requested:
            if requested in live:
                raise AgentConflict(
                    f"agent-id {requested!r} is already running. Pass a different "
                    f"--agent-id, or stop the other instance (overleaf-mcp "
                    f"--list-agents)."
                )
            return requested
        # No id given: pick a free friendly name so instances stay distinguishable.
        for name in random.sample(BOT_NAMES, len(BOT_NAMES)):
            if name not in live:
                return name
        return f"agent-{os.getpid()}"

    @property
    def _run_file(self) -> Path:
        return self.cfg.state_dir / "run" / f"{self.agent_id}.json"

    def _register(self) -> None:
        with contextlib.suppress(OSError):
            self._run_file.parent.mkdir(parents=True, exist_ok=True)
            self._run_file.write_text(
                json.dumps(
                    {
                        "agent_id": self.agent_id,
                        "pid": os.getpid(),
                        "project_id": self._project_id,
                    }
                )
            )

    def _deregister(self) -> None:
        with contextlib.suppress(OSError):
            self._run_file.unlink()

    def close(self) -> None:
        if self._editor is not None:
            self._editor.close()
        self.session.close()
        self._deregister()

    # ---------- project selection ----------

    @property
    def project_id(self) -> str:
        return self._project_id

    def list_projects(self, detail: bool = False) -> list[dict]:
        """List joined projects and pending invitations."""
        response = self.session.post_json("/api/project", {})
        if response.status_code != 200:
            raise AuthError(
                f"list projects failed: HTTP {response.status_code}"
            )
        joined: list[tuple[str, dict]] = []
        joined_ids: set[str] = set()
        for project in response.json().get("projects", []):
            project_id = project.get("id") or project.get("_id")
            item = {
                "id": project_id,
                "name": project.get("name"),
                "access_level": project.get("accessLevel"),
                "active": project_id == self._project_id,
                "status": "joined",
            }
            if detail:
                item.update(
                    last_updated=project.get("lastUpdated"),
                    archived=project.get("archived", False),
                    trashed=project.get("trashed", False),
                )
            joined.append((project.get("lastUpdated") or "", item))
            if project_id:
                joined_ids.add(project_id)
                self._project_meta[project_id] = {
                    "name": project.get("name"),
                    "access_level": project.get("accessLevel"),
                }

        pending = []
        for invitation in self._pending_project_invites():
            if invitation.project_id in joined_ids:
                continue
            item = {
                "id": invitation.project_id,
                "name": invitation.name,
                "access_level": None,
                "active": False,
                "status": "pending",
            }
            if detail:
                item.update(
                    invited_by=invitation.invited_by,
                    expires=invitation.expires,
                )
            pending.append(item)
        pending.sort(key=lambda item: (item["name"] or "").casefold())
        recent_joined = [
            item
            for _, item in sorted(joined, reverse=True, key=lambda pair: pair[0])
        ]
        return pending + recent_joined

    def _pending_project_invites(self) -> list[ProjectInvite]:
        """Read pending project invitations embedded in dashboard notifications."""
        notifications = self.session.dashboard_json("ol-notifications") or []
        if not isinstance(notifications, list):
            raise RuntimeError("Overleaf dashboard notifications were not a list")

        invitations = []
        for notification in notifications:
            if not isinstance(notification, dict):
                continue
            if notification.get("templateKey") != "notification_project_invite":
                continue
            options = notification.get("messageOpts")
            if not isinstance(options, dict):
                continue
            project_id = options.get("projectId")
            token = options.get("token")
            if not isinstance(project_id, str) or not isinstance(token, str):
                continue
            invitations.append(
                ProjectInvite(
                    project_id=project_id,
                    name=options.get("projectName"),
                    invited_by=options.get("userName"),
                    expires=notification.get("expires"),
                    token=token,
                )
            )
        return invitations

    def accept_project_invite(self, project_id: str) -> dict:
        """Accept one pending invitation and confirm the project is joined."""
        project_id = project_id.strip()
        if not project_id:
            raise ValueError("project_id must not be empty")

        invitation = next(
            (
                invitation
                for invitation in self._pending_project_invites()
                if invitation.project_id == project_id
            ),
            None,
        )
        if invitation is None:
            joined = next(
                (
                    project
                    for project in self.list_projects()
                    if project["id"] == project_id and project["status"] == "joined"
                ),
                None,
            )
            if joined is not None:
                return {**joined, "accepted": False, "already_joined": True}
            raise FileNotFoundError(
                f"No pending invitation for project {project_id!r}. "
                "Use list_projects to see pending ids."
            )

        endpoint = (
            f"/project/{quote(invitation.project_id, safe='')}/invite/token/"
            f"{quote(invitation.token, safe='')}/accept"
        )
        response = self.session.post_json(endpoint, {})
        # overleaf.com currently completes the join with a 302 to the project;
        # the session layer has already rejected redirects back to login.
        if not (200 <= response.status_code < 300 or response.status_code in (302, 303)):
            raise RuntimeError(
                f"accept project invitation failed: HTTP {response.status_code}"
            )

        joined = next(
            (
                project
                for project in self.list_projects()
                if project["id"] == project_id and project["status"] == "joined"
            ),
            None,
        )
        if joined is None:
            raise RuntimeError(
                "Overleaf accepted the invitation but did not list the project as joined"
            )
        return {**joined, "accepted": True, "already_joined": False}

    def current_project(self) -> dict:
        """Return the active project's id, plus name/access (from a cached lookup).

        Metadata is cached from list_projects so this stays a local call; it does
        at most one HTTP fetch per session (the first time the id is unknown).
        """
        info = {"id": self._project_id, "name": None, "access_level": None}
        meta = self._project_meta.get(self._project_id)
        if meta is None:
            try:
                self.list_projects()  # one HTTP call fills the cache for the session
                meta = self._project_meta.get(self._project_id)
            except Exception:
                meta = None  # Best-effort enrichment; the id alone is still useful.
        if meta:
            info.update(name=meta["name"], access_level=meta["access_level"])
        return info

    def set_project(self, project_id: str) -> dict:
        """Switch the active project, resetting caches and the editor connection."""
        project_id = project_id.strip()
        name = access_level = None
        try:
            by_id = {p["id"]: p for p in self.list_projects()}
            if project_id not in by_id:
                raise FileNotFoundError(
                    f"Project {project_id!r} not found. Use list_projects to see ids."
                )
            if by_id[project_id]["status"] == "pending":
                raise PermissionError(
                    f"Project {project_id!r} is pending. Call accept_project_invite first."
                )
            name = by_id[project_id]["name"]
            access_level = by_id[project_id]["access_level"]
        except (FileNotFoundError, PermissionError):
            raise
        except Exception:
            pass  # Validation is best-effort; still allow the switch.

        self._project_id = project_id
        self._persist_active_project()
        self._register()  # keep the live registry's project in sync
        self._last_compile = None
        self._pdf_cache = None
        if self._editor is not None:
            self._editor.close()
            self._editor = None
        return {
            "id": project_id,
            "name": name,
            "access_level": access_level,
            "selected": True,
        }

    def _load_active_project(self) -> str:
        """Resolve the project id at startup.

        A project pinned via --project / OVERLEAF_PROJECT_ID / the agent's config
        file wins (Config.project_id); otherwise fall back to this agent's last
        runtime selection persisted by select_project.
        """
        if self.cfg.project_id:
            return self.cfg.project_id
        try:
            if self._active_project_file.exists():
                saved = self._active_project_file.read_text().strip()
                if saved:
                    return saved
        except OSError:
            pass
        return ""

    def _persist_active_project(self) -> None:
        # Atomic write (temp + rename) so concurrent instances never read a
        # half-written file.
        try:
            self._active_project_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._active_project_file.with_suffix(".tmp")
            tmp.write_text(self._project_id)
            tmp.replace(self._active_project_file)
        except OSError:
            pass

    def _require_project(self) -> str:
        if not self._project_id:
            raise AuthError(
                "No Overleaf project selected. Call list_projects, then "
                "select_project(<id>) (or set OVERLEAF_PROJECT_ID)."
            )
        return self._project_id

    # ---------- live editing (websocket, tracked changes) ----------

    def editor(self) -> OverleafEditor:
        """Return a connected editor, (re)connecting if the socket is gone."""
        self._require_project()
        current = self._editor
        alive = (
            current is not None
            and current.ws is not None
            and not current._closed
            and current._recv_thread is not None
            and current._recv_thread.is_alive()
        )
        if not alive:
            if current is not None:
                current.close()
            current = OverleafEditor(
                self.session, self.cfg, project_id=self._project_id
            )
            current.connect()
            self._editor = current
        return current

    def ensure_present(self) -> None:
        """Best-effort: open the live connection so the bot shows as active."""
        with contextlib.suppress(Exception):
            self.editor()

    def edit_file(self, path: str, new_content: str) -> dict:
        return self.editor().set_content(path, new_content)

    def list_changes(self, path: str, full: bool = False) -> dict:
        return self.editor().list_changes(path, full)

    def list_comments(
        self,
        path: str | None = None,
        author: str | None = None,
        include_resolved: bool = False,
        full: bool = False,
        max_results: int = 100,
    ) -> dict:
        """Read Overleaf review comment threads and their source anchors.

        Comment ranges arrive with the live document state, while message text
        is served by the project threads endpoint.  Joining the two here keeps
        the MCP response document-aware and avoids exposing unrelated threads.
        """
        self._require_project()
        if max_results < 1:
            raise ValueError("max_results must be at least 1")

        editor = self.editor()
        if path is not None:
            if not editor.is_doc(path):
                raise FileNotFoundError(f"Document {path!r} not found")
            paths = [path]
        else:
            paths = [entry["path"] for entry in editor.entries() if entry["type"] == "doc"]

        response = self.session.get(f"/project/{self._project_id}/threads")
        response.raise_for_status()
        threads = response.json()
        if not isinstance(threads, dict):
            raise ValueError("Overleaf returned an invalid comment-thread payload")

        author_query = author.casefold().strip() if author else None
        comments: list[dict] = []
        total_matches = 0
        unresolved_count = 0

        for doc_path in paths:
            _, lines, version, ranges = editor.doc_state(doc_path, with_ranges=True)
            text = "\n".join(lines)
            for comment_range in ranges.get("comments", []):
                op = comment_range.get("op", {})
                # op.t is the canonical thread id; fall back to the range id.
                comment_id = op.get("t") or comment_range.get("id")
                thread = threads.get(comment_id, {})
                messages = thread.get("messages", [])
                resolved = bool(thread.get("resolved", False))
                if resolved and not include_resolved:
                    continue

                if author_query:
                    authors = []
                    for message in messages:
                        user = message.get("user") or {}
                        authors.append(
                            " ".join(
                                str(value)
                                for value in (
                                    user.get("first_name"),
                                    user.get("last_name"),
                                    user.get("email"),
                                    message.get("user_id"),
                                )
                                if value
                            ).casefold()
                        )
                    if not any(author_query in value for value in authors):
                        continue

                total_matches += 1
                if not resolved:
                    unresolved_count += 1
                if len(comments) >= max_results:
                    continue

                wire_position = op.get("p", 0)
                position = utf16_index_to_py(text, wire_position)
                anchor = op.get("c", "")
                if not full and len(anchor) > 160:
                    anchor = anchor[:160] + "…"

                message_entries = []
                for message in messages:
                    user = message.get("user") or {}
                    name = " ".join(
                        str(value)
                        for value in (user.get("first_name"), user.get("last_name"))
                        if value
                    ) or None
                    content = message.get("content", "")
                    if not full and len(content) > 500:
                        content = content[:500] + "…"
                    entry = {"author": name, "content": content}
                    if full:
                        entry.update(
                            id=message.get("id"),
                            author_id=message.get("user_id"),
                            timestamp=message.get("timestamp"),
                        )
                    message_entries.append(entry)

                entry = {
                    "id": comment_id,
                    "doc": doc_path,
                    "line": text.count("\n", 0, min(position, len(text))) + 1,
                    "anchor": anchor,
                    "resolved": resolved,
                    "messages": message_entries,
                }
                if full:
                    entry.update(
                        position=position,
                        wire_position=wire_position,
                        document_version=version,
                        resolved_at=thread.get("resolved_at"),
                        resolved_by_user_id=thread.get("resolved_by_user_id"),
                    )
                comments.append(entry)

        return {
            "path": path,
            "author": author,
            "include_resolved": include_resolved,
            "count": len(comments),
            "total_matches": total_matches,
            "unresolved_count": unresolved_count,
            "truncated": total_matches > len(comments),
            "comments": comments,
        }

    def undo_change(
        self, path: str, change_id: str, expect_chars: int | None = None
    ) -> dict:
        return self.editor().undo_change(path, change_id, expect_chars)

    def revise_change(self, path: str, change_id: str, new_text: str) -> dict:
        return self.editor().revise_change(path, change_id, new_text)

    def focus(self, path: str, line: int = 1, column: int = 0) -> dict:
        """Move the bot's live cursor to a file/line/column without returning content."""
        return self.editor().focus(path, line, column)

    def goto_text(
        self, path: str, find: str, at: str = "after", nth: int = 1
    ) -> dict:
        return self.editor().goto_text(path, find, at, nth)

    def select_to_text(
        self,
        find: str,
        at: str = "before",
        nth: int = 1,
        allow_backward: bool = False,
        max_chars: int | None = None,
    ) -> dict:
        return self.editor().select_to_text(
            find, at, nth, allow_backward, max_chars
        )

    def insert_at_cursor(self, text: str) -> dict:
        return self.editor().insert_at_cursor(text)

    def delete_selection(self) -> dict:
        return self.editor().delete_selection()

    def delete_line_offset(self, first: int = 0, last: int = 0) -> dict:
        return self.editor().delete_line_offset(first, last)

    def replace_line_offset(
        self, first: int = 0, last: int = 0, text: str = ""
    ) -> dict:
        return self.editor().replace_line_offset(first, last, text)

    # ---------- task commands (multi-agent inbox) ----------

    def whoami(self) -> dict:
        """This instance's bot id, process pid, and active project."""
        return {
            "agent_id": self.agent_id,
            "pid": os.getpid(),
            "project_id": self._project_id,
        }

    def report_issue(
        self,
        title: str,
        body: str,
        kind: str = "bug",
        labels: list[str] | None = None,
    ) -> dict:
        """Prepare a GitHub issue for the overleaf-mcp repo (does not submit it).

        Needs no project or session — it only formats an issue and attaches
        non-sensitive diagnostics.
        """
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

    def get_commands(self, status: str | None = None) -> dict:
        """Scan the project's documents for task blocks addressed to this bot.

        Returns blocks written as `%%bot: <id> / %%todo: <task> ... %%end bot: <id>`,
        each with its status (todo/doing/done), task, document, and the region the
        change should be applied to. Optionally filter by status.
        """
        editor = self.editor()
        commands = []
        for entry in editor.entries():
            if entry["type"] != "doc":
                continue
            cached = editor.live_doc(entry["path"])
            lines = cached[0] if cached else editor.doc_state(entry["path"])[1]
            for block in parse_command_blocks(lines, self.agent_id):
                if status is None or block["status"] == status:
                    commands.append({"doc": entry["path"], **block})
        return {"agent_id": self.agent_id, "commands": commands}

    def wait_for_command(self, timeout_seconds: float = 30.0) -> dict:
        """Block until a new open task addressed to this bot appears, or timeout.

        Server-side long-poll: waits on the live subscription (no network in the
        loop) and returns as soon as an unseen `%%todo:` for this bot shows up.
        Any MCP client can drive a watch loop just by calling this repeatedly.
        """
        editor = self.editor()
        deadline = time.monotonic() + timeout_seconds
        seq = editor.change_seq
        while True:
            fresh = [
                command
                for command in self.get_commands("todo")["commands"]
                if (command["doc"], command["task"]) not in self._delivered
            ]
            if fresh:
                self._delivered.update((c["doc"], c["task"]) for c in fresh)
                return {"agent_id": self.agent_id, "commands": fresh}
            remaining = deadline - time.monotonic()
            if remaining <= 0 or editor._closed:
                return {
                    "agent_id": self.agent_id,
                    "commands": [],
                    "timed_out": True,
                }
            seq = editor.wait_for_change(seq, remaining)

    def claim_command(self, doc: str, task_contains: str | None = None) -> dict:
        """Claim an open task: flip its `%%todo:` marker to `%%doing:`."""
        return self._flip_status(doc, "todo", "doing", task_contains)

    def complete_command(
        self, doc: str, task_contains: str | None = None
    ) -> dict:
        """Mark a task done: flip its `%%doing:` marker to `%%done:`."""
        return self._flip_status(doc, "doing", "done", task_contains)

    def _flip_status(
        self,
        doc: str,
        from_status: str,
        to_status: str,
        task_contains: str | None,
    ) -> dict:
        editor = self.editor()
        doc_id, lines, version, _ = editor.doc_state(doc)
        target = next(
            (
                b
                for b in parse_command_blocks(lines, self.agent_id)
                if b["status"] == from_status
                and b["status_line"]
                and (
                    task_contains is None or task_contains in (b["task"] or "")
                )
            ),
            None,
        )
        if target is None:
            raise FileNotFoundError(
                f"No '{from_status}' task for agent {self.agent_id!r} in {doc}"
                + (f" matching {task_contains!r}" if task_contains else "")
            )
        line_index = target["status_line"] - 1
        line_text = lines[line_index]
        match = re.search(from_status, line_text, re.IGNORECASE)
        pos = _line_char_offset(lines, line_index) + match.start()
        # Minimal tracked edit: swap just the keyword so the change reads cleanly.
        editor.apply_op(
            doc_id,
            [
                {"p": pos, "d": line_text[match.start() : match.end()]},
                {"p": pos, "i": to_status},
            ],
            version,
        )
        editor.update_position(doc_id, row=line_index)
        return {
            "doc": doc,
            "agent_id": self.agent_id,
            "task": target["task"],
            "status": to_status,
            "line": target["status_line"],
        }

    # ---------- files (over the live realtime channel) ----------

    def list_files(self, detail: bool = False) -> list[dict]:
        """List project files without internal ids unless detail is requested."""
        entries = sorted(self.editor().entries(), key=lambda entry: entry["path"])
        if detail:
            return entries
        return [
            {
                key: entry[key]
                for key in ("path", "type", "size")
                if key in entry
            }
            for entry in entries
        ]

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        max_chars: int | None = None,
        page: int = 1,
        start_char: int | None = None,
    ) -> dict:
        """Read a document over the live channel (does not move the bot's cursor).

        With no explicit start_line/end_line/max_chars, the doc is paged in
        100-line pages: `page` selects which one, and the result carries page,
        total_pages, and next_page (with truncated) when more remain. An explicit
        range or max_chars bypasses paging. A max_chars window returns next_char,
        which can be passed as start_char to continue without losing a partial line.
        Binary files return metadata only.
        """
        editor = self.editor()
        if not editor.is_doc(path):
            match = next(
                (e for e in editor.entries() if e["path"] == path), None
            )
            if match is None:
                available = sorted(e["path"] for e in editor.entries())
                raise FileNotFoundError(
                    f"{path!r} not in project. Available: {available}"
                )
            return {"path": path, "binary": True, "size": match.get("size"),
                    "hint": "binary file — use download_file to fetch its bytes"}
        # Serve from the live subscription if it's tracking this doc; otherwise
        # re-join to fetch (and subscribe to) the authoritative state. Reading does
        # NOT move the bot's cursor — only goto_file and edits do — so background
        # reads never yank the visible cursor around.
        cached = editor.live_doc(path)
        if cached is not None:
            lines, version = cached
        else:
            _, lines, version, _ = editor.doc_state(path)
        result = {"path": path, "binary": False, "version": version}
        if start_char is not None and (start_line is not None or end_line is not None):
            raise ValueError("start_char cannot be combined with start_line/end_line")
        char_window = max_chars is not None or start_char is not None
        if char_window:
            full_text = "\n".join(lines)
            first_char = max(0, min(start_char or 0, len(full_text)))
            budget = len(full_text) - first_char if max_chars is None else max(0, max_chars)
            last_char = min(len(full_text), first_char + budget)
            result.update(
                total_lines=len(lines),
                start_char=first_char,
                end_char=last_char,
                content=full_text[first_char:last_char],
            )
            if last_char < len(full_text):
                result["truncated"] = True
                result["next_char"] = last_char
            return result
        paged = start_line is None and end_line is None
        if paged:
            # An unbounded whole-file read is the biggest context drain: serve it
            # one 100-line page at a time (page num provided by the caller).
            total_pages = max(1, -(-len(lines) // _READ_PAGE_LINES))  # ceil div
            page = max(1, min(page, total_pages))
            first = (page - 1) * _READ_PAGE_LINES + 1
            result.update(_select_lines(lines, first, page * _READ_PAGE_LINES))
            result["page"] = page
            result["total_pages"] = total_pages
            if page < total_pages:
                result["truncated"] = True
                result["next_page"] = page + 1
        else:
            result.update(_select_lines(lines, start_line, end_line))
        return result

    def download_file(self, path: str, max_bytes: int = 10_485_760) -> dict:
        """Download a binary project file to a local path (returns metadata, not bytes).

        Writes the file under the state dir's downloads/ and returns where it
        landed, so bytes never enter the model context. For text docs use read_file.
        """
        editor = self.editor()
        match = next((e for e in editor.entries() if e["path"] == path), None)
        if match is None:
            available = sorted(e["path"] for e in editor.entries())
            raise FileNotFoundError(f"{path!r} not in project. Available: {available}")
        if match.get("type") == "doc":
            raise ValueError(f"{path!r} is a text document; use read_file, not download_file.")
        response = self.session.get(
            f"/project/{self._require_project()}/file/{match['id']}"
        )
        if response.status_code != 200:
            raise FileNotFoundError(
                f"download {path!r} failed: HTTP {response.status_code}"
            )
        data = response.content
        truncated = len(data) > max_bytes
        dest = self.cfg.state_dir / "downloads" / Path(path).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data[:max_bytes])
        return {
            "path": path,
            "saved_to": str(dest),
            "bytes": min(len(data), max_bytes),
            "total_bytes": len(data),
            "truncated": truncated,
            "content_type": response.headers.get("content-type"),
        }

    def search(
        self,
        query: str,
        path: str | None = None,
        regex: bool = False,
        ignore_case: bool = False,
        context: int = 0,
        max_results: int = 20,
        line_chars: int = 200,
    ) -> dict:
        """Search documents for text and return matching lines, not whole files.

        Scans the live in-memory copy of each document (no download), so hits
        reflect the current state including concurrent edits. Each hit carries the
        doc, 1-based line number, and the matching line — enough to jump there
        with goto_text or pull a range with read_file, instead of reading a whole
        file into context. Reading via search does not move the bot's cursor.

        Args:
            query: Substring to find, or a regular expression if regex=True.
            path: Restrict to one document; None searches every document.
            regex: Treat query as a Python regular expression.
            ignore_case: Case-insensitive match.
            context: Include this many lines on each side of a hit.
            max_results: Cap on hits returned (the scan stops once reached).
            line_chars: Truncate each matching line to this many characters.
        """
        editor = self.editor()
        if regex:
            matcher = re.compile(
                query, re.IGNORECASE if ignore_case else 0
            ).search
        elif ignore_case:
            needle = query.lower()
            matcher = lambda line: needle in line.lower()  # noqa: E731
        else:
            matcher = lambda line: query in line  # noqa: E731

        if path is not None:
            if editor.is_doc(path):
                docs = [path]
            else:  # directory prefix (e.g. "sections") -> every doc under it
                prefix = path.rstrip("/") + "/"
                docs = sorted(
                    e["path"]
                    for e in editor.entries()
                    if e["type"] == "doc" and e["path"].startswith(prefix)
                )
                if not docs:
                    raise FileNotFoundError(
                        f"{path!r} is not a document or a directory containing documents"
                    )
        else:
            docs = sorted(
                e["path"] for e in editor.entries() if e["type"] == "doc"
            )

        results: list[dict] = []
        truncated = False
        for doc in docs:
            cached = editor.live_doc(doc)
            lines = cached[0] if cached else editor.doc_state(doc)[1]
            for index, line in enumerate(lines):
                if not matcher(line):
                    continue
                text = line if len(line) <= line_chars else line[:line_chars] + "…"
                hit = {"doc": doc, "line": index + 1, "text": text}
                if context > 0:
                    hit["before"] = lines[max(0, index - context) : index]
                    hit["after"] = lines[index + 1 : index + 1 + context]
                results.append(hit)
                if len(results) >= max_results:
                    truncated = True
                    break
            if truncated:
                break
        return {
            "query": query,
            "count": len(results),
            "truncated": truncated,
            "results": results,
        }

    # ---------- compile ----------

    def compile(
        self, root_doc_id: str | None = None, draft: bool = True, clean: bool = False
    ) -> CompileResult:
        # Draft mode (fast; images drawn as boxes) with auto-compile enabled, per
        # project convention. Pass draft=False for a full-fidelity render, or
        # clean=True to force a full rebuild of aux files (BibTeX/refs) instead of
        # an incremental compile.
        self.ensure_present()  # show the bot as active while it compiles
        payload = {
            "rootDoc_id": root_doc_id,
            "draft": draft,
            "check": "silent",
            "incrementalCompilesEnabled": not clean,
            "stopOnFirstError": False,
        }
        response = self.session.post_json(
            f"/project/{self._require_project()}/compile?auto_compile=true",
            payload,
        )
        if response.status_code != 200:
            raise AuthError(f"compile failed: HTTP {response.status_code}")
        data = response.json()
        output_files = data.get("outputFiles", [])
        self._last_compile = CompileResult(
            status=data.get("status", "unknown"),
            build_id=output_files[0]["build"] if output_files else None,
            output_files=output_files,
            pdf_download_domain=data.get("pdfDownloadDomain", ""),
            clsi_server_id=data.get("clsiServerId", ""),
        )
        self._pdf_cache = None
        return self._last_compile

    def _ensure_compiled(self) -> CompileResult:
        if self._last_compile is None:
            return self.compile()
        return self._last_compile

    def _output_url(self, path: str) -> str | None:
        compile_result = self._last_compile
        if not compile_result:
            return None
        for output in compile_result.output_files:
            if output["path"] == path:
                return (
                    f"{compile_result.pdf_download_domain}{output['url']}"
                    f"?clsiserverid={compile_result.clsi_server_id}"
                )
        return None

    def _fetch_output(self, path: str) -> bytes:
        self._ensure_compiled()
        url = self._output_url(path)
        if not url:
            raise FileNotFoundError(f"No output file {path!r} in last compile.")
        response = self.session.get(url)
        if response.status_code != 200:
            raise FileNotFoundError(
                f"Output {path} fetch failed: HTTP {response.status_code}"
            )
        return response.content

    # ---------- logs ----------

    def get_raw_log(self) -> str:
        return self._fetch_output("output.log").decode("utf-8", "replace")

    def get_logs(self, kind: str = "errors") -> dict:
        """Parse the LaTeX log; kind is 'errors', 'all', or 'raw'."""
        raw = self.get_raw_log()
        if kind == "raw":
            return {"raw": raw}
        errors, warnings = _parse_latex_log(raw)
        summary = {"error_count": len(errors), "warning_count": len(warnings)}
        if kind == "errors":
            return {"errors": errors, **summary}
        return {"errors": errors, "warnings": warnings, **summary}

    # ---------- page images ----------

    def _pdf_bytes(self) -> bytes:
        compile_result = self._ensure_compiled()
        if self._pdf_cache and self._pdf_cache[0] == compile_result.build_id:
            return self._pdf_cache[1]
        data = self._fetch_output("output.pdf")
        self._pdf_cache = (compile_result.build_id or "", data)
        return data

    def page_count(self) -> int:
        with fitz.open(stream=self._pdf_bytes(), filetype="pdf") as pdf:
            return pdf.page_count

    def screenshot(self, page: int = 1, dpi: int = 130) -> bytes:
        """Render a 1-indexed PDF page to PNG bytes."""
        with fitz.open(stream=self._pdf_bytes(), filetype="pdf") as pdf:
            if page < 1 or page > pdf.page_count:
                raise ValueError(
                    f"page {page} out of range 1..{pdf.page_count}"
                )
            return pdf[page - 1].get_pixmap(dpi=dpi).tobytes("png")


def _line_char_offset(lines: list[str], line_index: int) -> int:
    """Character offset where 0-indexed line_index starts in "\n".join(lines)."""
    return sum(len(lines[i]) for i in range(line_index)) + line_index


def _select_lines(
    lines: list[str], start_line: int | None, end_line: int | None
) -> dict:
    """Return a whole-file or line-range slice with matching metadata."""
    total = len(lines)
    if start_line is None and end_line is None:
        return {"total_lines": total, "content": "\n".join(lines)}
    first = max(1, start_line or 1)
    last = min(total, end_line or total)
    return {
        "total_lines": total,
        "start_line": first,
        "end_line": last,
        "content": "\n".join(lines[first - 1 : last]),
    }


def _parse_latex_log(raw: str) -> tuple[list[dict], list[dict]]:
    """Best-effort split of a LaTeX log into (errors, warnings)."""
    errors: list[dict] = []
    warnings: list[dict] = []
    lines = raw.split("\n")
    for index, line in enumerate(lines):
        if line.startswith("!"):
            context = "\n".join(lines[index : index + 4]).strip()
            errors.append({"message": line[1:].strip(), "context": context})
        elif (
            "LaTeX Warning:" in line
            or ("Package" in line and "Warning:" in line)
            or line.startswith(("Overfull", "Underfull"))
        ):
            warnings.append({"message": line.strip()})
    return errors, warnings
