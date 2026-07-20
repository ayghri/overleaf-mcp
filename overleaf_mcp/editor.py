"""Live document editing over Overleaf's real-time channel.

Overleaf uses the legacy Socket.IO 0.9 wire protocol, where each frame is

    <type>:<id>:<endpoint>:<data>

with frame types 1=connect, 2=heartbeat, 5=event, 6=ack. A session looks like:

  1. HTTP handshake  GET /socket.io/1/?projectId=<pid>  -> "<sid>:<hb>:<c>:<tr>"
  2. wss connect     /socket.io/1/websocket/<sid>?projectId=<pid>
     -> server pushes {"name": "joinProjectResponse", ...} (the file tree)
  3. joinDoc(doc_id) -> ack [null, lines, version, ...]
  4. applyOtUpdate(doc_id, {doc, op, v}) -> ack [null] on success

A document is edited as one big string (its lines joined by "\n"); ShareJS text
ops are inserts {"p": pos, "i": str} and deletes {"p": pos, "d": str}.
"""

import contextlib
import secrets
import threading

from .config import Config
from .session import OverleafSession
from .socketio import SocketIOClient
from .socketio import wire_json
from .textops import apply_text_ops
from .textops import clamp_span
from .textops import diff_to_ops
from .textops import find_nth
from .textops import find_nth_from
from .textops import offset_to_rowcol
from .textops import ops_from_utf16
from .textops import ops_to_utf16
from .textops import py_index_to_utf16
from .textops import rowcol_to_offset
from .textops import transform_offset
from .textops import utf16_index_to_py

# File-tree mutation broadcasts we track to keep list_files current.
_FILETREE_EVENTS = frozenset(
    {
        "reciveNewDoc",
        "reciveNewFile",
        "reciveNewFolder",
        "reciveEntityRename",
        "removeEntity",
    }
)


class EditorError(RuntimeError):
    """A real-time operation failed or timed out."""


class OverleafEditor(SocketIOClient):
    """A single real-time connection to a project that can edit its documents.

    The Socket.IO 0.9 transport (connection, frames, acks, emit) lives in the
    SocketIOClient base; this class adds the application layer — joining and
    subscribing to documents, the content-anchored cursor, and tracked edits.
    """

    def __init__(
        self,
        session: OverleafSession,
        cfg: Config,
        project_id: str | None = None,
    ):
        super().__init__(session, cfg.base_url)
        self.cfg = cfg
        self.project_id = project_id or cfg.project_id
        self.project: dict | None = None

        self._doc_lock = threading.Lock()  # serialize joinDoc/applyOtUpdate (epoch)
        # Background sync: subscribe to every doc and re-join any that desync.
        self._sync_thread: threading.Thread | None = None
        self._resync: set[str] = set()
        self._resync_wake = threading.Event()
        # Change signal for long-polling waiters (bumped on any doc/tree change).
        self._change_cond = threading.Condition()
        self._change_seq = 0
        self._joined = threading.Event()
        self._doc_id_by_path: dict[str, str] = {}
        self._path_by_doc_id: dict[str, str] = {}
        self._folder_path_by_id: dict[str, str] = {}
        self._entries: list[dict] = []
        self._cursor: dict | None = (
            None  # last placed {"doc_id","row","column"}
        )
        # Live subscription: doc_id -> {"path", "lines", "version"} kept current
        # by otUpdateApplied broadcasts. Dropped on any desync so the next read
        # re-joins fresh.
        self._live_docs: dict[str, dict] = {}

    # ---------- connection ----------

    def connect(self, timeout: float = 20.0) -> None:
        self._open(self.project_id)  # handshake + websocket + receive thread
        if not self._joined.wait(timeout):
            raise EditorError("Timed out waiting for joinProjectResponse")
        self._sync_thread = threading.Thread(target=self._sync_loop, daemon=True)
        self._sync_thread.start()

    def _before_close(self) -> None:
        # Base close() sets _closed and shuts the socket; wake our sync worker too.
        self._resync_wake.set()

    def _sync_loop(self) -> None:
        """Keep every document mirrored: subscribe to all, re-join any that drift."""
        for path in list(self._doc_id_by_path):
            if self._closed:
                return
            with contextlib.suppress(Exception):
                self.doc_state(
                    path
                )  # join -> live cache, kept current by events
        while not self._closed:
            self._resync_wake.wait(timeout=30)
            self._resync_wake.clear()
            if self._closed:
                return
            with self._lock:
                stale = list(self._resync)
                self._resync.clear()
            for doc_id in stale:
                path = self._path_by_doc_id.get(doc_id)
                if path:
                    with contextlib.suppress(Exception):
                        self.doc_state(
                            path
                        )  # authoritative re-fetch after a gap
                        self._notify_change()

    def _on_event(self, name: str | None, args: list) -> None:
        """Handle an inbound Socket.IO event (the transport calls this)."""
        if name == "joinProjectResponse":
            self.project = args[0]["project"]
            self._index_documents()
            self._joined.set()
        elif name == "otUpdateApplied" and args:
            self._on_ot_update(args[0])
        elif name in _FILETREE_EVENTS:
            with contextlib.suppress(Exception):
                self._on_filetree_event(name, args)
            self._notify_change()

    def _on_ot_update(self, update: dict) -> None:
        """Keep a joined doc current as edits (from anyone) stream in."""
        doc_id = update.get("doc")
        cache = self._live_docs.get(doc_id)
        if cache is None:
            return
        # Apply strictly in version order; on any gap or failure, flag the doc for
        # an asynchronous authoritative re-join by the sync worker.
        if update.get("v") != cache["version"]:
            self._flag_resync(doc_id)
            return
        try:
            old_text = "\n".join(cache["lines"])
            local_ops = ops_from_utf16(old_text, update.get("op", []))
            text = apply_text_ops(old_text, local_ops)
        except Exception:
            self._flag_resync(doc_id)
            return
        cache["lines"] = text.split("\n")
        cache["version"] += 1
        self._transform_cursor(doc_id, local_ops)
        self._notify_change()

    def _flag_resync(self, doc_id: str) -> None:
        self._live_docs.pop(doc_id, None)
        with self._lock:
            self._resync.add(doc_id)
        self._resync_wake.set()

    def _notify_change(self) -> None:
        """Wake long-poll waiters after a document or file-tree change."""
        with self._change_cond:
            self._change_seq += 1
            self._change_cond.notify_all()

    def wait_for_change(self, last_seq: int, timeout: float) -> int:
        """Block until the change counter moves past last_seq (or timeout/close)."""
        with self._change_cond:
            self._change_cond.wait_for(
                lambda: self._change_seq != last_seq or self._closed,
                timeout=timeout,
            )
            return self._change_seq

    @property
    def change_seq(self) -> int:
        return self._change_seq

    def _on_filetree_event(self, name: str, args: list) -> None:
        """Keep the file tree current as docs/files are added, renamed, removed."""
        if name in ("reciveNewDoc", "reciveNewFile"):
            parent_path = self._folder_path_by_id.get(args[0], "")
            entity = args[1]
            path = f"{parent_path}/{entity['name']}".lstrip("/")
            kind = "doc" if name == "reciveNewDoc" else "binary"
            self._entries.append(
                {"path": path, "type": kind, "id": entity["_id"]}
            )
            if (
                kind == "doc"
            ):  # keep BOTH directions in sync, as _index_documents does
                self._doc_id_by_path[path] = entity["_id"]
                self._path_by_doc_id[entity["_id"]] = path
        elif name == "reciveNewFolder":
            parent_path = self._folder_path_by_id.get(args[0], "")
            folder = args[1]
            self._folder_path_by_id[folder["_id"]] = (
                f"{parent_path}/{folder['name']}".lstrip("/")
            )
        elif name == "reciveEntityRename":
            self._rename_entity(args[0], args[1])
        elif name == "removeEntity":
            self._remove_entity(args[0])

    def _rename_entity(self, entity_id: str, new_name: str) -> None:
        for entry in self._entries:
            if entry["id"] == entity_id:
                parent = (
                    entry["path"].rsplit("/", 1)[0]
                    if "/" in entry["path"]
                    else ""
                )
                old_path = entry["path"]
                entry["path"] = f"{parent}/{new_name}".lstrip("/")
                if old_path in self._doc_id_by_path:
                    self._doc_id_by_path.pop(old_path)
                    self._doc_id_by_path[entry["path"]] = entity_id
                    self._path_by_doc_id[entity_id] = entry[
                        "path"
                    ]  # keep reverse in sync
                break

    def _remove_entity(self, entity_id: str) -> None:
        self._entries = [e for e in self._entries if e["id"] != entity_id]
        self._doc_id_by_path = {
            path: doc_id
            for path, doc_id in self._doc_id_by_path.items()
            if doc_id != entity_id
        }
        self._path_by_doc_id.pop(entity_id, None)  # keep reverse in sync
        self._live_docs.pop(entity_id, None)

    def _index_documents(self) -> None:
        self._doc_id_by_path.clear()
        self._path_by_doc_id.clear()
        self._folder_path_by_id.clear()
        self._entries = []

        def walk(folder: dict, prefix: str) -> None:
            self._folder_path_by_id[folder["_id"]] = prefix
            for doc in folder.get("docs", []):
                path = f"{prefix}/{doc['name']}".lstrip("/")
                self._doc_id_by_path[path] = doc["_id"]
                self._path_by_doc_id[doc["_id"]] = path
                self._entries.append(
                    {"path": path, "type": "doc", "id": doc["_id"]}
                )
            for ref in folder.get("fileRefs", []):
                path = f"{prefix}/{ref['name']}".lstrip("/")
                entry = {"path": path, "type": "binary", "id": ref["_id"]}
                if ref.get("size") is not None:
                    entry["size"] = ref["size"]
                self._entries.append(entry)
            for subfolder in folder.get("folders", []):
                walk(subfolder, f"{prefix}/{subfolder['name']}".lstrip("/"))

        if self.project:
            walk(self.project["rootFolder"][0], "")

    def entries(self) -> list[dict]:
        """All files in the project (path, type, id) from the live file tree."""
        return list(self._entries)

    def is_doc(self, path: str) -> bool:
        return path in self._doc_id_by_path

    def live_doc(self, path: str) -> tuple[list[str], int] | None:
        """Return (lines, version) from the live cache if the doc is subscribed."""
        cache = self._live_docs.get(self._doc_id_by_path.get(path))
        return (list(cache["lines"]), cache["version"]) if cache else None

    # ---------- messaging ----------

    def _lines_for(self, doc_id: str) -> list[str] | None:
        cache = self._live_docs.get(doc_id)
        return cache["lines"] if cache else None

    def _set_cursor(
        self, doc_id: str, head: int, tail: int | None = None
    ) -> None:
        """Set the cursor (head) and selection anchor (tail) as character offsets."""
        head = max(0, head)
        tail = head if tail is None else max(0, tail)
        self._cursor = {"doc_id": doc_id, "head": head, "tail": tail}
        self._broadcast_cursor()

    def _broadcast_cursor(self) -> None:
        """Announce the cursor's (row, column) as presence so collaborators see it."""
        cursor = self._cursor
        if not cursor:
            return
        lines = self._lines_for(cursor["doc_id"])
        if lines is None:
            return
        row, column = offset_to_rowcol(lines, cursor["head"])
        wire_column = py_index_to_utf16(lines[row], column)
        self._send_raw(
            "5:::"
            + wire_json(
                {
                    "name": "clientTracking.updatePosition",
                    "args": [
                        {
                            "row": row,
                            "column": wire_column,
                            "doc_id": cursor["doc_id"],
                        }
                    ],
                }
            )
        )

    def update_position(
        self, doc_id: str, row: int = 0, column: int = 0
    ) -> None:
        """Move the cursor to a (row, column) and broadcast presence."""
        lines = self._lines_for(doc_id)
        if lines is None:
            self._cursor = {"doc_id": doc_id, "head": 0, "tail": 0}
            return
        row = max(0, min(int(row), max(0, len(lines) - 1)))
        column = min(int(column), len(lines[row]) if row < len(lines) else 0)
        self._set_cursor(doc_id, rowcol_to_offset(lines, row, column))

    def _transform_cursor(self, doc_id: str, ops: list[dict]) -> None:
        """Move the cursor/selection with concurrent edits so it stays anchored."""
        cursor = self._cursor
        if not cursor or cursor["doc_id"] != doc_id:
            return
        cursor["head"] = transform_offset(cursor["head"], ops)
        cursor["tail"] = transform_offset(cursor["tail"], ops)

    # ---------- document access ----------

    def doc_id_for(self, path: str) -> str:
        doc_id = self._doc_id_by_path.get(path)
        if not doc_id:
            raise FileNotFoundError(
                f"No doc {path!r}. Known docs: {sorted(self._doc_id_by_path)}"
            )
        return doc_id

    def join_doc(self, path: str) -> tuple[str, list[str], int]:
        """Return (doc_id, lines, version) for a document."""
        doc_id, lines, version, _ = self.doc_state(path)
        return doc_id, lines, version

    def doc_state(
        self, path: str, with_ranges: bool = False
    ) -> tuple[str, list[str], int, dict]:
        """Return (doc_id, lines, version, ranges) for a document.

        Served from the live cache when the doc is already subscribed, so we join
        each doc only once and the subscription keeps it current. Pass with_ranges
        to force an authoritative re-join that also returns tracked changes.
        """
        doc_id = self.doc_id_for(path)
        cached = self._live_docs.get(doc_id)
        if cached is not None and not with_ranges:
            return doc_id, list(cached["lines"]), cached["version"], {}
        with self._doc_lock:  # one join in flight at a time (joinLeaveEpoch)
            ack = self._emit("joinDoc", [doc_id, {"encodeRanges": True}])
        if ack and ack[0]:
            raise EditorError(f"joinDoc error: {ack[0]}")
        lines = ack[1] if len(ack) > 1 else []
        version = ack[2] if len(ack) > 2 else 0
        ranges = ack[4] if len(ack) > 4 else (ack[3] if len(ack) > 3 else {})
        if not isinstance(ranges, dict):
            ranges = {}
        # Subscribe: future otUpdateApplied broadcasts keep this cache current.
        self._live_docs[doc_id] = {
            "path": path,
            "lines": list(lines),
            "version": version,
        }
        return doc_id, lines, version, ranges

    def member_names(self) -> dict[str, str]:
        """Map collaborator user_id -> display name (from joinProjectResponse)."""
        project = self.project or {}
        people = list(project.get("members", []))
        if project.get("owner"):
            people.append(project["owner"])
        names: dict[str, str] = {}
        for person in people:
            user_id = person.get("_id")
            if not user_id:
                continue
            full_name = " ".join(
                str(part)
                for part in (person.get("first_name"), person.get("last_name"))
                if part
            )
            names[user_id] = full_name or person.get("email") or user_id
        return names

    def list_changes(self, path: str, full: bool = False) -> dict:
        """Summarize the pending tracked changes and comments on a document.

        Each change carries the suggesting collaborator's `author` name (so you can
        see who reviewed). Compact by default (id, type, line, author, length, short
        text preview); full=True adds the complete text plus position/author_id/ts.
        """
        _, lines, version, ranges = self.doc_state(path, with_ranges=True)
        text = "\n".join(lines)
        names = self.member_names()

        def summarize(change: dict) -> dict:
            op = change.get("op", {})
            wire_position = op.get("p", 0)
            position = utf16_index_to_py(text, wire_position)
            if "i" in op:
                kind, content = "insert", op["i"]
            elif "d" in op:
                kind, content = "delete", op["d"]
            else:
                kind, content = "unknown", ""
            metadata = change.get("metadata", {})
            entry = {
                "id": change.get("id"),
                "type": kind,
                "line": text.count("\n", 0, min(position, len(text))) + 1,
                "author": names.get(metadata.get("user_id")),
                "length": len(content),
                "text": content if full or len(content) <= 80 else content[:80] + "…",
            }
            if full:
                entry["position"] = position
                entry["wire_position"] = wire_position
                entry["author_id"] = metadata.get("user_id")
                entry["ts"] = metadata.get("ts")
            return entry

        changes = [summarize(change) for change in ranges.get("changes", [])]
        return {
            "path": path,
            "version": version,
            "change_count": len(changes),
            "changes": changes,
            "comment_count": len(ranges.get("comments", [])),
        }

    def _change_op(self, path: str, change_id: str) -> tuple[str, int, dict]:
        """Return (doc_id, version, op) for a pending change, or raise if missing."""
        doc_id, lines, version, ranges = self.doc_state(path, with_ranges=True)
        change = next(
            (c for c in ranges.get("changes", []) if c.get("id") == change_id),
            None,
        )
        if change is None:
            raise EditorError(f"no pending change {change_id!r} in {path}")
        op = dict(change.get("op", {}))
        op["p"] = utf16_index_to_py("\n".join(lines), op.get("p", 0))
        return doc_id, version, op

    def undo_change(
        self, path: str, change_id: str, expect_chars: int | None = None
    ) -> dict:
        """Withdraw one of the bot's own pending suggestions, cleanly.

        An insertion is cancelled by deleting exactly the inserted text (leaving no
        residual change); a suggested deletion is undone by restoring the text.
        Works only on the bot's own not-yet-accepted changes (reviewers cannot
        accept/reject others' changes).

        Guarded against tracked-range MERGING: Overleaf fuses adjacent same-author
        ranges, so a change's live length can exceed what you originally made (e.g.
        after undoing a neighbouring deletion re-inserts text next to an insertion).
        Undoing then would remove the whole merged span. Pass expect_chars to assert
        the length first; the undo raises rather than deleting more than you meant.
        """
        doc_id, version, op = self._change_op(path, change_id)
        position = op.get("p", 0)
        if "i" in op:
            payload, kind = op["i"], "insert"
        elif "d" in op:
            payload, kind = op["d"], "delete"
        else:
            raise EditorError(f"change {change_id!r} has no op to undo")
        length = len(payload)
        if expect_chars is not None and length != expect_chars:
            raise EditorError(
                f"refusing to undo {change_id!r}: its live range is {length} chars, "
                f"not the expected {expect_chars} — it likely merged with an adjacent "
                f"change. Re-check list_changes before undoing."
            )
        reverse = (
            {"p": position, "d": payload}
            if kind == "insert"
            else {"p": position, "i": payload}
        )
        self.apply_op(doc_id, [reverse], version)
        self._set_cursor(doc_id, position)
        return {
            "path": path,
            "change_id": change_id,
            "version": version + 1,
            "undone": kind,
            "chars": length,
            "start": position,
            "end": position + length,
        }

    def revise_change(self, path: str, change_id: str, new_text: str) -> dict:
        """Rewrite the text of one of the bot's own pending insertion suggestions.

        Replaces the inserted text with new_text in place, so it stays a single
        clean suggestion rather than piling up nested changes.
        """
        doc_id, version, op = self._change_op(path, change_id)
        if "i" not in op:
            raise EditorError(
                f"revise_change edits insertion suggestions only; {change_id!r} is a "
                f"{'deletion' if 'd' in op else 'non-insertion'} (use undo_change)"
            )
        position = op.get("p", 0)
        ops = [{"p": position, "d": op["i"]}]
        if new_text:
            ops.append({"p": position, "i": new_text})
        self.apply_op(doc_id, ops, version)
        self._set_cursor(doc_id, position + len(new_text))
        # The revision consumed the old suggestion and produced a NEW tracked
        # insertion with its own id; return that live id (not the input id, which
        # no longer exists) so the caller can undo/revise it again.
        new_id = self._find_insertion_id(path, position, new_text) if new_text else None
        return {
            "path": path,
            "change_id": new_id,
            "previous_change_id": change_id,
            "version": version + 1,
            "new_length": len(new_text),
        }

    def _find_insertion_id(self, path: str, position: int, text: str) -> str | None:
        """Live change id of the tracked insertion of `text` at `position`."""
        _, lines, _, ranges = self.doc_state(path, with_ranges=True)
        doc_text = "\n".join(lines or [])
        changes = ranges.get("changes", [])
        for change in changes:  # prefer an exact position + text match
            op = change.get("op", {})
            live_position = utf16_index_to_py(doc_text, op.get("p", 0))
            if op.get("i") == text and live_position == position:
                return change.get("id")
        for change in changes:  # fall back to text (position may have drifted)
            if change.get("op", {}).get("i") == text:
                return change.get("id")
        return None

    def focus(self, path: str, line: int = 1, column: int = 0) -> dict:
        """Move the cursor to (line, column) in a doc, collapsing any selection."""
        doc_id, lines, version, _ = self.doc_state(path)
        row = max(0, min(line - 1, max(0, len(lines) - 1)))
        col = min(column, len(lines[row]) if row < len(lines) else 0)
        self._set_cursor(doc_id, rowcol_to_offset(lines, row, col))
        return {
            "path": path,
            "line": row + 1,
            "column": col,
            "version": version,
        }

    def goto_text(
        self, path: str, find: str, at: str = "after", nth: int = 1
    ) -> dict:
        """Move the cursor to just before/after the nth occurrence of `find`.

        Content-anchored, so it lands on the right spot regardless of line shifts.
        """
        doc_id, lines, version, _ = self.doc_state(path)
        index = find_nth("\n".join(lines), find, nth)
        if index < 0:
            raise EditorError(f"text not found in {path}: {find!r}")
        offset = index + (len(find) if at == "after" else 0)
        self._set_cursor(doc_id, offset)
        row, column = offset_to_rowcol(lines, offset)
        return {
            "path": path,
            "line": row + 1,
            "column": column,
            "version": version,
        }

    def select_to_text(
        self,
        find: str,
        at: str = "before",
        nth: int = 1,
        allow_backward: bool = False,
        max_chars: int | None = None,
    ) -> dict:
        """Extend the selection from the cursor to `find`, searching FORWARD.

        The match is found at/after the cursor's anchor, so the selection never
        silently jumps to an earlier occurrence and grows backward (a data-loss
        hazard when the same text — e.g. `\\end{proof}` — appears many times).

        Args:
            find: Text to extend the selection to.
            at: Put the far end 'before' (default) or 'after' the match.
            nth: Which occurrence at/after the cursor (1-based).
            allow_backward: Permit selecting an earlier occurrence (backward). Off
                by default; a would-be backward selection raises instead.
            max_chars: Refuse a selection larger than this many characters.
        """
        cursor = self._require_cursor()
        path = self._path_by_doc_id.get(cursor["doc_id"])
        _, lines, version, _ = self.doc_state(path)
        text = "\n".join(lines)
        anchor = cursor["tail"]

        index = find_nth_from(text, find, nth, anchor)
        if index < 0 and allow_backward:
            index = find_nth(text, find, nth)
        if index < 0:
            scope = "in" if allow_backward else "at/after the cursor in"
            raise EditorError(f"text not found {scope} {path}: {find!r}")

        head = max(0, index + (len(find) if at == "after" else 0))
        direction = "forward" if head >= anchor else "backward"
        if direction == "backward" and not allow_backward:
            raise EditorError(
                f"select_to_text would select backward ({anchor - head} chars) to an "
                f"earlier {find!r}; move the cursor before the target, or pass "
                f"allow_backward=True to force it"
            )
        lo, hi = sorted((anchor, head))
        if max_chars is not None and hi - lo > max_chars:
            raise EditorError(
                f"selection of {hi - lo} chars exceeds max_chars={max_chars}"
            )

        cursor["head"] = head
        self._broadcast_cursor()
        return {
            "path": path,
            "selected_chars": hi - lo,
            "start": lo,
            "end": hi,
            "direction": direction,
            "version": version,
        }

    def insert_at_cursor(self, text: str) -> dict:
        """Insert text at the cursor (replacing any selection), like paste."""
        cursor = self._require_cursor()
        doc_id = cursor["doc_id"]
        path = self._path_by_doc_id.get(doc_id)
        _, lines, version, _ = self.doc_state(path)
        doc_text = "\n".join(lines)
        lo, hi = clamp_span(cursor["head"], cursor["tail"], len(doc_text))
        ops = []
        if hi > lo:
            ops.append({"p": lo, "d": doc_text[lo:hi]})
        ops.append({"p": lo, "i": text})
        self.apply_op(doc_id, ops, version)
        self._set_cursor(doc_id, lo + len(text))
        return {
            "path": path,
            "inserted_chars": len(text),
            "replaced_chars": hi - lo,
            "version": version + 1,
            **_SUGGESTION_META,
        }

    def delete_selection(self) -> dict:
        """Delete the currently selected span (between cursor head and anchor)."""
        cursor = self._require_cursor()
        doc_id = cursor["doc_id"]
        path = self._path_by_doc_id.get(doc_id)
        _, lines, version, _ = self.doc_state(path)
        doc_text = "\n".join(lines)
        lo, hi = clamp_span(cursor["head"], cursor["tail"], len(doc_text))
        if hi <= lo:
            return {"path": path, "deleted_chars": 0, "version": version}
        self.apply_op(doc_id, [{"p": lo, "d": doc_text[lo:hi]}], version)
        self._set_cursor(doc_id, lo)
        return {"path": path, "deleted_chars": hi - lo, "version": version + 1,
                **_SUGGESTION_META}

    def delete_line_offset(self, first: int = 0, last: int = 0) -> dict:
        """Delete whole lines relative to the cursor's line, preserving structure.

        Deletes the lines at cursor-row+first .. cursor-row+last (inclusive) in
        full, including their newlines, so surrounding lines keep their own lines.
        Offsets are relative to the (content-anchored) cursor, so no line numbers.
        """
        cursor, lines, doc_id, path, version = self._cursor_lines()
        lo_row, hi_row = self._offset_rows(cursor, lines, first, last)
        doc_text = "\n".join(lines)
        start = rowcol_to_offset(lines, lo_row, 0)
        if hi_row + 1 < len(lines):
            end = rowcol_to_offset(
                lines, hi_row + 1, 0
            )  # eat the deleted lines' newlines
        else:
            end = len(doc_text)
            start = max(
                0, start - 1
            )  # deleting through the last line: eat the leading newline
        if end <= start:
            return {"path": path, "deleted_lines": 0, "version": version}
        self.apply_op(doc_id, [{"p": start, "d": doc_text[start:end]}], version)
        self._set_cursor(doc_id, start)
        return {
            "path": path,
            "deleted_lines": hi_row - lo_row + 1,
            "version": version + 1,
            **_SUGGESTION_META,
        }

    def replace_line_offset(
        self, first: int = 0, last: int = 0, text: str = ""
    ) -> dict:
        """Replace whole lines relative to the cursor's line with text.

        Replaces the content of lines cursor-row+first .. cursor-row+last with
        `text`, keeping the trailing newline so the line structure is preserved.
        """
        cursor, lines, doc_id, path, version = self._cursor_lines()
        lo_row, hi_row = self._offset_rows(cursor, lines, first, last)
        doc_text = "\n".join(lines)
        start = rowcol_to_offset(lines, lo_row, 0)
        end = rowcol_to_offset(
            lines, hi_row, len(lines[hi_row])
        )  # end of content, keep newline
        old = doc_text[start:end]
        ops = []
        if old:
            ops.append({"p": start, "d": old})
        if text:
            ops.append({"p": start, "i": text})
        if not ops:
            return {"path": path, "changed": False, "version": version}
        self.apply_op(doc_id, ops, version)
        self._set_cursor(doc_id, start + len(text))
        return {
            "path": path,
            "changed": True,
            "replaced_lines": hi_row - lo_row + 1,
            "version": version + 1,
            **_SUGGESTION_META,
        }

    def _cursor_lines(self) -> tuple[dict, list[str], str, str, int]:
        cursor = self._require_cursor()
        doc_id = cursor["doc_id"]
        path = self._path_by_doc_id.get(doc_id)
        _, lines, version, _ = self.doc_state(path)
        return cursor, lines, doc_id, path, version

    @staticmethod
    def _offset_rows(
        cursor: dict, lines: list[str], first: int, last: int
    ) -> tuple[int, int]:
        row, _ = offset_to_rowcol(lines, cursor["head"])
        last_index = len(lines) - 1
        lo = max(0, min(row + first, last_index))
        hi = max(0, min(row + last, last_index))
        return (lo, hi) if lo <= hi else (hi, lo)

    def _require_cursor(self) -> dict:
        if (
            not self._cursor
            or self._cursor["doc_id"] not in self._path_by_doc_id
        ):
            raise EditorError(
                "no cursor set; call goto_file or goto_text first"
            )
        return self._cursor

    # ---------- document edits (all optionally as tracked changes) ----------

    def apply_op(self, doc_id: str, ops: list[dict], version: int) -> None:
        """Submit a ShareJS op ALWAYS as a tracked change — never a direct edit.

        Every edit is a suggestion attributed to the bot for the owner to accept or
        reject. This is a hard safety invariant: we attach a random `meta.tc` id to
        make the op tracked regardless of the account's permission level, so even
        an account that *could* write directly still only ever suggests.
        """
        for op in ops:
            inserted = op.get("i", "")
            if any(ord(char) > 0xFFFF for char in inserted):
                raise EditorError(
                    "Overleaf's legacy ShareJS endpoint cannot preserve non-BMP "
                    "characters such as emoji in source edits. Remove or replace "
                    "the character before retrying."
                )
        lines = self._lines_for(doc_id)
        if lines is None:
            raise EditorError(f"document {doc_id!r} is not joined")
        wire_ops = ops_to_utf16("\n".join(lines), ops)
        update = {
            "doc": doc_id,
            "op": wire_ops,
            "v": version,
            "meta": {"tc": secrets.token_hex(9)},
        }
        with self._doc_lock:  # serialize with joins to respect joinLeaveEpoch
            ack = self._emit("applyOtUpdate", [doc_id, update])
        if ack and ack[0]:
            raise EditorError(f"applyOtUpdate error: {ack[0]}")
        # Our own change: re-sync this doc from the authoritative server state
        # (async, via the sync worker) so the cache reflects the applied op and
        # its ranges without risking a double-apply of an echoed update.
        self._flag_resync(doc_id)

    def set_content(self, path: str, new_text: str) -> dict:
        """Rewrite a document's full content, sent as a minimal character-level diff.

        A whole-doc replace would produce one enormous suggestion, so we emit only
        the changed spans. Use this only to rewrite a document wholesale; to add
        content, prefer goto_text + insert_at_cursor.
        """
        doc_id, lines, version = self.join_doc(path)
        old_text = "\n".join(lines)
        ops = diff_to_ops(old_text, new_text)
        if not ops:
            return {"path": path, "changed": False, "version": version}
        self.update_position(doc_id, row=old_text.count("\n", 0, ops[0]["p"]))
        self.apply_op(doc_id, ops, version)
        return {
            "path": path,
            "changed": True,
            "version": version + 1,
            "ops": len(ops),
            "old_lines": len(lines),
            "new_lines": new_text.count("\n") + 1,
            **_SUGGESTION_META,
        }


# Attached to successful edit responses so a client cannot mistake a tracked
# suggestion for a committed edit — in review mode the owner must still accept it.
_SUGGESTION_META = {"applied_as": "tracked_suggestion", "pending_owner_acceptance": True}
