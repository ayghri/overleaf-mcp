"""High-level Overleaf project client: files, search, compile, and task inbox.

HTTP operations (project list, invitations, compile, logs, PDFs, binary
downloads) use the cookie-backed session in ``session.py``. Live document
mirroring and tracked-change editing are delegated to ``editor.py``.
"""

import atexit
import contextlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from urllib.parse import quote

import httpx
import pymupdf

from .commands import find_status_keyword_span
from .commands import parse_command_blocks
from .config import Config
from .editor import OverleafEditor
from .editor import display_name
from .livedoc import LiveDoc
from .registry import claim_agent_id
from .registry import release_registration
from .registry import update_registration
from .session import AuthError
from .session import OverleafHTTPError
from .session import OverleafSession
from .textops import clip
from .textops import line_number
from .textops import rowcol_to_offset

# Page size (lines) for an unbounded read_file, to bound per-call context.
_LOGGER = logging.getLogger(__name__)
_READ_PAGE_LINES = 100
_VALID_LOG_KINDS = frozenset({"errors", "all", "raw"})

# Matches TeX `-file-line-error` diagnostics emitted by Overleaf's CLSI, e.g.
# `./main.tex:42: Undefined control sequence.`
_FILE_LINE_ERROR_RE = re.compile(
    r"^(?P<file>(?:\./|/)?[^:\s][^:]*\.(?:tex|sty|cls|bib|bbl|aux|dtx|ins)):"
    r"(?P<line>\d+):\s+(?P<message>.+)$"
)
_WARNING_CONTINUATION_RE = re.compile(
    r"^(?:\([A-Za-z0-9_.-]+\)\s{2,}|\s{2,})\S"
)


@dataclass
class CompileResult:
    """Result metadata from one Overleaf CLSI compilation."""

    status: str
    build_id: str | None
    output_files: list[dict] = field(default_factory=list)
    pdf_download_domain: str = ""
    clsi_server_id: str = ""


@dataclass(frozen=True)
class ProjectInvite:
    """Pending project invitation discovered in dashboard notifications."""

    project_id: str
    name: str | None
    invited_by: str | None
    expires: str | None
    token: str


class OverleafClient:
    """High-level operations on the currently selected Overleaf project."""

    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or Config.load()
        self.session = OverleafSession(self.cfg)
        # Claim a unique agent id atomically before loading per-agent state.
        self.agent_id = claim_agent_id(self.cfg.state_dir, self.cfg.agent_id)
        self._delivered: set[tuple[str, str, str]] = set()
        self._active_project_file = (
            self.cfg.state_dir / "agents" / f"{self.agent_id}.project"
        )
        self._project_id = self._load_active_project()

        self._editor_lock = threading.Lock()
        self._read_versions: dict[str, int] = {}
        self._last_compile: CompileResult | None = None
        self._pdf_cache: tuple[str, bytes] | None = None
        self._editor: OverleafEditor | None = None
        # id -> {name, access_level}, populated by list_projects so
        # current_project stays local (avoiding per-call HTTP and 429s).
        self._project_meta: dict[str, dict] = {}

        update_registration(
            self.cfg.state_dir, self.agent_id, self._project_id
        )
        atexit.register(self._deregister)

    def _deregister(self) -> None:
        release_registration(self.cfg.state_dir, self.agent_id)

    def close(self) -> None:
        """Closes editor and HTTP connections and releases the agent claim."""
        with self._editor_lock:
            if self._editor is not None:
                self._editor.close()
                self._editor = None
        self.session.close()
        self._deregister()

    # ---------- project selection ----------

    @property
    def project_id(self) -> str:
        return self._project_id

    def list_projects(self, detail: bool = False) -> list[dict]:
        """Lists joined projects and pending invitations."""
        # Read invitations first: that dashboard fetch also refreshes the CSRF
        # token so the POST below needs no second dashboard round-trip.
        invitations = self._pending_project_invites()
        response = self.session.post_json("/api/project", {})
        if response.status_code != 200:
            raise OverleafHTTPError(
                f"list projects failed: HTTP {response.status_code}",
                response.status_code,
            )
        joined: list[tuple[str, dict]] = []
        joined_ids: set[str] = set()
        for project in response.json().get("projects", []):
            project_id = project.get("id") or project.get("_id")
            item: dict = {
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

        pending: list[dict] = []
        for invitation in invitations:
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
            for _, item in sorted(
                joined, reverse=True, key=lambda pair: pair[0]
            )
        ]
        return pending + recent_joined

    def _pending_project_invites(self) -> list[ProjectInvite]:
        """Reads pending project invitations from dashboard notifications."""
        notifications = self.session.dashboard_json("ol-notifications") or []
        if not isinstance(notifications, list):
            raise TypeError(
                "Overleaf dashboard notifications were not a list"
            )

        invitations: list[ProjectInvite] = []
        for notification in notifications:
            if not isinstance(notification, dict):
                continue
            if (
                notification.get("templateKey")
                != "notification_project_invite"
            ):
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
        """Accepts one pending invitation and confirms the project is joined."""
        project_id = project_id.strip()
        if not project_id:
            raise ValueError("project_id must not be empty")

        invitation = next(
            (
                item
                for item in self._pending_project_invites()
                if item.project_id == project_id
            ),
            None,
        )
        if invitation is None:
            joined = self._joined_project(project_id)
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
        # the session layer already rejects redirects back to /login.
        if not (
            200 <= response.status_code < 300
            or response.status_code in (302, 303)
        ):
            raise OverleafHTTPError(
                f"accept project invitation failed: HTTP {response.status_code}",
                response.status_code,
            )

        joined = self._joined_project(project_id)
        if joined is None:
            raise RuntimeError(
                "Overleaf accepted the invitation but did not list the "
                "project as joined"
            )
        return {**joined, "accepted": True, "already_joined": False}

    def _joined_project(self, project_id: str) -> dict | None:
        return next(
            (
                project
                for project in self.list_projects()
                if project["id"] == project_id
                and project["status"] == "joined"
            ),
            None,
        )

    def current_project(self) -> dict:
        """Returns the active project's id, name, and access level."""
        info: dict = {
            "id": self._project_id,
            "name": None,
            "access_level": None,
        }
        meta = self._project_meta.get(self._project_id)
        if meta is None and self._project_id:
            try:
                self.list_projects()
                meta = self._project_meta.get(self._project_id)
            except (
                AuthError,
                OverleafHTTPError,
                httpx.HTTPError,
                OSError,
                ValueError,
                TypeError,
            ):
                meta = None  # Best-effort enrichment; id alone is still useful.
        if meta:
            info.update(name=meta["name"], access_level=meta["access_level"])
        return info

    def set_project(self, project_id: str) -> dict:
        """Switches the active project, resetting caches and live connection."""
        project_id = project_id.strip()
        if not project_id:
            raise ValueError("project_id must not be empty")
        name = access_level = None
        try:
            by_id = {project["id"]: project for project in self.list_projects()}
            if project_id not in by_id:
                raise FileNotFoundError(
                    f"Project {project_id!r} not found. "
                    "Use list_projects to see ids."
                )
            if by_id[project_id]["status"] == "pending":
                raise PermissionError(
                    f"Project {project_id!r} is pending. "
                    "Call accept_project_invite first."
                )
            name = by_id[project_id]["name"]
            access_level = by_id[project_id]["access_level"]
        except (FileNotFoundError, PermissionError, AuthError):
            raise
        except (
            OverleafHTTPError,
            httpx.HTTPError,
            OSError,
            ValueError,
            TypeError,
        ) as error:
            _LOGGER.debug("Best-effort project validation skipped: %s", error)

        self._project_id = project_id
        self._persist_active_project()
        update_registration(
            self.cfg.state_dir, self.agent_id, self._project_id
        )
        self._delivered.clear()
        self._read_versions.clear()
        self._last_compile = None
        self._pdf_cache = None
        with self._editor_lock:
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
        """Resolves the initial project id from config or persisted state."""
        if self.cfg.project_id:
            return self.cfg.project_id
        try:
            if self._active_project_file.exists():
                saved = self._active_project_file.read_text(
                    encoding="utf-8"
                ).strip()
                if saved:
                    return saved
        except OSError:
            pass
        return ""

    def _persist_active_project(self) -> None:
        # Atomic temp + replace so concurrent processes never see partial text.
        try:
            self._active_project_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._active_project_file.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(self._project_id, encoding="utf-8")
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
        """Returns a connected editor, reconnecting thread-safely if needed."""
        self._require_project()
        with self._editor_lock:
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
                    self.session,
                    self.cfg,
                    project_id=self._project_id,
                    read_versions=self._read_versions,
                )
                current.connect()
                self._editor = current
            return current

    def ensure_present(self) -> None:
        """Best-effort: opens the live connection so the bot appears active."""
        with contextlib.suppress(Exception):
            self.editor()

    def list_comments(
        self,
        path: str | None = None,
        author: str | None = None,
        include_resolved: bool = False,
        full: bool = False,
        max_results: int = 100,
    ) -> dict:
        """Reads Overleaf review comment threads with their source anchors.

        Fetches project threads first and short-circuits when no threads match
        the filter, avoiding unnecessary per-document ``joinDoc`` round-trips.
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
            paths = [
                entry["path"]
                for entry in editor.entries()
                if entry["type"] == "doc"
            ]

        response = self.session.get(f"/project/{self._project_id}/threads")
        if response.status_code != 200:
            raise OverleafHTTPError(
                f"list comments failed: HTTP {response.status_code}",
                response.status_code,
            )
        threads = response.json()
        if not isinstance(threads, dict):
            raise TypeError(
                "Overleaf returned an invalid comment-thread payload"
            )

        author_query = author.casefold().strip() if author else None
        matching_thread_ids = _filter_thread_ids(
            threads, author_query, include_resolved
        )

        comments: list[dict] = []
        total_matches = 0
        unresolved_count = 0

        if not matching_thread_ids:
            return {
                "path": path,
                "author": author,
                "include_resolved": include_resolved,
                "count": 0,
                "total_matches": 0,
                "unresolved_count": 0,
                "truncated": False,
                "comments": [],
            }

        seen_matching_ids: set[str] = set()
        for doc_path in paths:
            text, version, ranges = editor.ranges_state(doc_path)
            for comment_range in ranges["comments"]:
                op = comment_range.get("op", {})
                comment_id = op.get("t") or comment_range.get("id")
                if comment_id not in matching_thread_ids:
                    continue
                seen_matching_ids.add(comment_id)
                thread = threads.get(comment_id, {})
                messages = thread.get("messages", [])
                resolved = bool(thread.get("resolved", False))

                total_matches += 1
                if not resolved:
                    unresolved_count += 1
                if len(comments) >= max_results:
                    continue

                comments.append(
                    _format_comment_entry(
                        comment_id=comment_id,
                        doc_path=doc_path,
                        text=text,
                        version=version,
                        op=op,
                        thread=thread,
                        messages=messages,
                        resolved=resolved,
                        full=full,
                    )
                )
            if seen_matching_ids >= matching_thread_ids:
                break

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

    # ---------- task commands (multi-agent inbox) ----------

    def whoami(self) -> dict:
        """Returns this instance's agent id, process pid, and active project."""
        return {
            "agent_id": self.agent_id,
            "pid": os.getpid(),
            "project_id": self._project_id,
        }

    def get_commands(self, status: str | None = None) -> dict:
        """Scans project documents for ``%%bot`` task blocks for this agent."""
        editor = self.editor()
        commands: list[dict] = []
        for entry in editor.entries():
            if entry["type"] != "doc":
                continue
            _, lines, version = editor.doc_state(entry["path"])
            blocks = [
                block
                for block in parse_command_blocks(lines, self.agent_id)
                if status is None or block["status"] == status
            ]
            commands.extend({"doc": entry["path"], **block} for block in blocks)
            if blocks:
                editor.note_read(entry["path"], version)
        return {"agent_id": self.agent_id, "commands": commands}

    def wait_for_command(self, timeout_seconds: float = 30.0) -> dict:
        """Blocks until a new ``%%todo:`` for this agent appears or timeout."""
        editor = self.editor()
        deadline = time.monotonic() + timeout_seconds
        seq = editor.change_seq
        while True:
            current_todos = self.get_commands("todo")["commands"]
            active_keys = {_command_key(command) for command in current_todos}
            # Prune completed/claimed/removed tasks so the same task text can
            # be re-issued later in the session.
            self._delivered &= active_keys
            fresh = [
                command
                for command in current_todos
                if _command_key(command) not in self._delivered
            ]
            if fresh:
                self._delivered.update(_command_key(cmd) for cmd in fresh)
                return {"agent_id": self.agent_id, "commands": fresh}
            remaining = deadline - time.monotonic()
            if remaining <= 0 or editor._closed:
                return {
                    "agent_id": self.agent_id,
                    "commands": [],
                    "timed_out": True,
                }
            seq = editor.wait_for_change(seq, remaining)

    def claim_command(
        self, doc: str, task_contains: str | None = None
    ) -> dict:
        """Claims an open task by flipping its ``%%todo:`` to ``%%doing:``."""
        return self._flip_status(doc, "todo", "doing", task_contains)

    def complete_command(
        self, doc: str, task_contains: str | None = None
    ) -> dict:
        """Marks a claimed task finished by flipping ``%%doing:`` to ``%%done:``."""
        return self._flip_status(doc, "doing", "done", task_contains)

    def _flip_status(
        self,
        doc: str,
        from_status: str,
        to_status: str,
        task_contains: str | None,
    ) -> dict:
        editor = self.editor()
        matched: dict = {}

        def build(live_doc: LiveDoc):
            lines = live_doc.lines
            target = next(
                (
                    block
                    for block in parse_command_blocks(lines, self.agent_id)
                    if block["status"] == from_status
                    and block["status_line"]
                    and (
                        task_contains is None
                        or task_contains in (block["task"] or "")
                    )
                ),
                None,
            )
            if target is None:
                suffix = f" matching {task_contains!r}" if task_contains else ""
                raise FileNotFoundError(
                    f"No '{from_status}' task for agent {self.agent_id!r} "
                    f"in {doc}{suffix}"
                )
            line_index = target["status_line"] - 1
            span = find_status_keyword_span(lines[line_index], from_status)
            if span is None:
                raise FileNotFoundError(
                    f"No '%%{from_status}:' directive on line "
                    f"{target['status_line']} of {doc}"
                )
            kw_start, kw_end = span
            pos = rowcol_to_offset(lines, line_index, kw_start)
            old_keyword = live_doc.text[pos : pos + kw_end - kw_start]
            matched.update(
                task=target["task"],
                line=target["status_line"],
            )
            ops = [
                {"p": pos, "d": old_keyword},
                {"p": pos, "i": to_status},
            ]
            return ops, [(pos, pos + len(old_keyword))]

        edit = editor.submit_edit(doc, build)
        if edit.get("conflict"):
            return edit
        return {
            "doc": doc,
            "agent_id": self.agent_id,
            "task": matched["task"],
            "status": to_status,
            "line": matched["line"],
        }

    # ---------- files (over the live realtime channel) ----------

    def list_files(self, detail: bool = False) -> list[dict]:
        """Lists project files without internal ids unless ``detail=True``."""
        entries = sorted(
            self.editor().entries(), key=lambda entry: entry["path"]
        )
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
        """Reads live text without moving the cursor.

        Defaults to 100-line pages; explicit line ranges or character budgets
        bypass paging. Binary files return metadata only.
        """
        if start_char is not None and (
            start_line is not None or end_line is not None
        ):
            raise ValueError(
                "start_char cannot be combined with start_line/end_line"
            )
        editor = self.editor()
        entry = self._entry(editor, path)
        if entry["type"] != "doc":
            return {
                "path": path,
                "binary": True,
                "size": entry.get("size"),
                "hint": "binary file — use download_file to fetch its bytes",
            }
        _, lines, version = editor.doc_state(path)
        editor.note_read(path, version)
        result: dict = {"path": path, "binary": False, "version": version}
        char_window = max_chars is not None or start_char is not None
        if char_window:
            full_text = "\n".join(lines)
            first_char = max(0, min(start_char or 0, len(full_text)))
            budget = (
                len(full_text) - first_char
                if max_chars is None
                else max(0, max_chars)
            )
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
            total_pages = max(1, -(-len(lines) // _READ_PAGE_LINES))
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
        """Streams a binary project file to a project-scoped local path."""
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        match = self._entry(self.editor(), path)
        if match["type"] == "doc":
            raise ValueError(
                f"{path!r} is a text document; use read_file, not download_file."
            )
        project_id = self._require_project()
        dest = _safe_artifact_path(
            self.cfg.state_dir / "downloads" / project_id, path
        )
        url = f"/project/{project_id}/file/{match['id']}"
        with self.session.stream_get(url) as response:
            if response.status_code == 404:
                raise FileNotFoundError(
                    f"download {path!r} failed: HTTP {response.status_code}"
                )
            if response.status_code != 200:
                raise OverleafHTTPError(
                    f"download {path!r} failed: HTTP {response.status_code}",
                    response.status_code,
                )
            content_type = response.headers.get("content-type")
            content_length = _parse_content_length(
                response.headers.get("content-length")
            )
            dest.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            truncated = False
            with open(dest, "wb") as handle:
                for chunk in response.iter_bytes():
                    if not chunk:
                        continue
                    remaining = max_bytes - written
                    if remaining <= 0:
                        truncated = True
                        break
                    if len(chunk) > remaining:
                        handle.write(chunk[:remaining])
                        written += remaining
                        truncated = True
                        break
                    handle.write(chunk)
                    written += len(chunk)
        total_bytes = (
            content_length
            if content_length is not None
            else (None if truncated else written)
        )
        return {
            "path": path,
            "saved_to": str(dest),
            "bytes": written,
            "total_bytes": total_bytes,
            "truncated": truncated,
            "content_type": content_type,
        }

    @staticmethod
    def _entry(editor: OverleafEditor, path: str) -> dict:
        """Returns the file-tree entry at ``path`` or raises FileNotFoundError."""
        entries = editor.entries()
        match = next((entry for entry in entries if entry["path"] == path), None)
        if match is None:
            available = sorted(entry["path"] for entry in entries)
            raise FileNotFoundError(
                f"{path!r} not in project. Available: {available}"
            )
        return match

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
        """Searches live in-memory documents and returns matching lines."""
        if max_results < 1:
            raise ValueError("max_results must be at least 1")
        if line_chars < 1:
            raise ValueError("line_chars must be at least 1")
        if context < 0:
            raise ValueError("context must be non-negative")

        editor = self.editor()
        if regex:
            matcher = re.compile(
                query, re.IGNORECASE if ignore_case else 0
            ).search
        elif ignore_case:
            needle = query.lower()

            def matcher(line: str) -> bool:
                return needle in line.lower()
        else:

            def matcher(line: str) -> bool:
                return query in line

        if path is not None:
            if editor.is_doc(path):
                docs = [path]
            else:
                prefix = path.rstrip("/") + "/"
                docs = sorted(
                    entry["path"]
                    for entry in editor.entries()
                    if entry["type"] == "doc"
                    and entry["path"].startswith(prefix)
                )
                if not docs:
                    raise FileNotFoundError(
                        f"{path!r} is not a document or a directory "
                        "containing documents"
                    )
        else:
            docs = sorted(
                entry["path"]
                for entry in editor.entries()
                if entry["type"] == "doc"
            )

        results: list[dict] = []
        truncated = False
        for doc in docs:
            _, lines, version = editor.doc_state(doc)
            hits_before = len(results)
            for index, line in enumerate(lines):
                if not matcher(line):
                    continue
                if len(results) >= max_results:
                    truncated = True
                    break
                hit: dict = {
                    "doc": doc,
                    "line": index + 1,
                    "text": clip(line, line_chars),
                }
                if context > 0:
                    hit["before"] = [
                        clip(ctx, line_chars)
                        for ctx in lines[max(0, index - context) : index]
                    ]
                    hit["after"] = [
                        clip(ctx, line_chars)
                        for ctx in lines[index + 1 : index + 1 + context]
                    ]
                hit["version"] = version
                results.append(hit)
            if len(results) > hits_before:
                editor.note_read(doc, version)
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
        self,
        root_doc_id: str | None = None,
        draft: bool = True,
        clean: bool = False,
    ) -> CompileResult:
        """Triggers an Overleaf compilation and caches build metadata."""
        self.ensure_present()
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
            raise OverleafHTTPError(
                f"compile failed: HTTP {response.status_code}",
                response.status_code,
            )
        data = response.json()
        output_files = data.get("outputFiles", [])
        self._last_compile = CompileResult(
            status=data.get("status", "unknown"),
            build_id=output_files[0].get("build") if output_files else None,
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
            if output.get("path") == path:
                base = f"{compile_result.pdf_download_domain}{output['url']}"
                if not compile_result.clsi_server_id:
                    return base
                separator = "&" if "?" in base else "?"
                return (
                    f"{base}{separator}"
                    f"clsiserverid={compile_result.clsi_server_id}"
                )
        return None

    def _fetch_output(self, path: str) -> bytes:
        self._ensure_compiled()
        url = self._output_url(path)
        if not url:
            raise FileNotFoundError(f"No output file {path!r} in last compile.")
        response = self.session.get(url)
        if response.status_code == 404:
            raise FileNotFoundError(
                f"Output {path} fetch failed: HTTP {response.status_code}"
            )
        if response.status_code != 200:
            raise OverleafHTTPError(
                f"Output {path} fetch failed: HTTP {response.status_code}",
                response.status_code,
            )
        return response.content

    # ---------- logs ----------

    def get_logs(self, kind: str = "errors") -> dict:
        """Parses the LaTeX compile log; ``kind`` is errors, all, or raw."""
        if kind not in _VALID_LOG_KINDS:
            raise ValueError(
                f"Invalid log kind {kind!r}; expected one of 'errors', 'all', 'raw'"
            )
        raw = self._fetch_output("output.log").decode("utf-8", "replace")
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
        """Returns the number of pages in the latest compiled PDF."""
        with pymupdf.open(stream=self._pdf_bytes(), filetype="pdf") as pdf:
            return pdf.page_count

    def screenshot(self, page: int = 1, dpi: int = 130) -> bytes:
        """Renders a 1-indexed PDF page to PNG bytes."""
        with pymupdf.open(stream=self._pdf_bytes(), filetype="pdf") as pdf:
            if page < 1 or page > pdf.page_count:
                raise ValueError(
                    f"page {page} out of range 1..{pdf.page_count}"
                )
            return pdf[page - 1].get_pixmap(dpi=dpi).tobytes("png")


def _command_key(command: dict) -> tuple[str, str, str]:
    """Stable identity key for an active command block."""
    return (
        command.get("doc") or "",
        command.get("task") or "",
        command.get("region_text") or "",
    )


def _filter_thread_ids(
    threads: dict, author_query: str | None, include_resolved: bool
) -> set[str]:
    """Returns thread ids matching ``include_resolved`` and ``author_query``."""
    matched: set[str] = set()
    for thread_id, thread in threads.items():
        if not isinstance(thread, dict):
            continue
        if bool(thread.get("resolved", False)) and not include_resolved:
            continue
        messages = thread.get("messages", [])
        if author_query and not any(
            author_query in _author_key(message) for message in messages
        ):
            continue
        matched.add(thread_id)
    return matched


def _format_comment_entry(
    *,
    comment_id: str,
    doc_path: str,
    text: str,
    version: int,
    op: dict,
    thread: dict,
    messages: list[dict],
    resolved: bool,
    full: bool,
) -> dict:
    """Formats one comment thread and source anchor for MCP output."""
    position = op.get("p", 0)
    anchor = op.get("c", "")
    if not full:
        anchor = clip(anchor, 160)

    message_entries: list[dict] = []
    for message in messages:
        content = message.get("content", "")
        if not full:
            content = clip(content, 500)
        msg_entry: dict = {
            "author": display_name(message.get("user") or {}) or None,
            "content": content,
        }
        if full:
            msg_entry.update(
                id=message.get("id"),
                author_id=message.get("user_id"),
                timestamp=message.get("timestamp"),
            )
        message_entries.append(msg_entry)

    entry: dict = {
        "id": comment_id,
        "doc": doc_path,
        "line": line_number(text, position),
        "anchor": anchor,
        "resolved": resolved,
        "messages": message_entries,
    }
    if full:
        entry.update(
            position=position,
            document_version=version,
            resolved_at=thread.get("resolved_at"),
            resolved_by_user_id=thread.get("resolved_by_user_id"),
        )
    return entry


def _safe_artifact_path(base_dir: Path, rel_path: str) -> Path:
    """Resolves ``rel_path`` safely inside ``base_dir`` without collisions."""
    parts = [
        part
        for part in Path(rel_path).parts
        if part not in ("", ".", "/", "\\", "..")
    ]
    if not parts:
        raise ValueError(f"Invalid artifact path: {rel_path!r}")
    root = base_dir.resolve()
    candidate = root.joinpath(*parts).resolve()
    if root not in candidate.parents:
        raise ValueError(f"Artifact path escapes base directory: {rel_path!r}")
    return candidate


def _parse_content_length(header_value: str | None) -> int | None:
    if header_value is None:
        return None
    try:
        parsed = int(header_value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _author_key(message: dict) -> str:
    """Casefolded name, email, and id of a comment's author, for filtering."""
    user = message.get("user") or {}
    parts = (display_name(user), user.get("email"), message.get("user_id"))
    return " ".join(str(part) for part in parts if part).casefold()


def _select_lines(
    lines: list[str], start_line: int | None, end_line: int | None
) -> dict:
    """Returns an inclusive 1-indexed line-range slice with metadata."""
    total = len(lines)
    first = max(1, start_line if start_line is not None else 1)
    last = min(total, end_line if end_line is not None else total)
    content = "\n".join(lines[first - 1 : last]) if first <= last else ""
    return {
        "total_lines": total,
        "start_line": first,
        "end_line": last,
        "content": content,
    }


def _is_warning_start(line: str) -> bool:
    return (
        "LaTeX Warning:" in line
        or ("Package" in line and "Warning:" in line)
        or ("Class" in line and "Warning:" in line)
    )


def _parse_latex_log(raw: str) -> tuple[list[dict], list[dict]]:
    """Splits a LaTeX compile log into ``(errors, warnings)``.

    Handles traditional ``!`` TeX errors, CLSI ``-file-line-error`` lines
    (``./file.tex:42: Error``), wrapped multi-line package/LaTeX warnings,
    and Overfull/Underfull box warnings.
    """
    errors: list[dict] = []
    warnings: list[dict] = []
    lines = raw.split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("!"):
            context = "\n".join(lines[index : index + 4]).strip()
            errors.append({"message": line[1:].strip(), "context": context})
            index += 1
            continue
        if match := _FILE_LINE_ERROR_RE.match(line):
            message = match.group("message").strip()
            if not _is_warning_start(message):
                context = "\n".join(lines[index : index + 4]).strip()
                errors.append(
                    {
                        "file": match.group("file"),
                        "line": int(match.group("line")),
                        "message": message,
                        "context": context,
                    }
                )
                index += 1
                continue
        if _is_warning_start(line):
            parts = [line.strip()]
            cursor = index + 1
            while cursor < len(lines) and _WARNING_CONTINUATION_RE.match(
                lines[cursor]
            ):
                parts.append(lines[cursor].strip())
                cursor += 1
            warnings.append({"message": " ".join(parts)})
            index = cursor
            continue
        if line.startswith(("Overfull", "Underfull")):
            warnings.append({"message": line.strip()})
        index += 1
    return errors, warnings
