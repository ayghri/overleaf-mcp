"""Live project state and tracked edits over Overleaf's real-time channel.

The Socket.IO 0.9 transport lives in socketio.py. On top of it:

  1. connect   -> server pushes joinProjectResponse (the file tree)
  2. joinDoc   -> ack [null, lines, version, ..., ranges]; the doc is mirrored
                  from then on by otUpdateApplied broadcasts (livedoc.py)
  3. applyOtUpdate -> ack only means "received"; Overleaf confirms by echoing
                  otUpdateApplied {v, doc} (without the op) once it is applied

Overleaf is the source of truth: versions are Overleaf's, and an edit is
refused when anyone else changed the text it replaces after the version the
agent based it on. Every edit is a word-level diff sent as a tracked change.
"""

import contextlib
import secrets
import threading
import time
from collections.abc import Callable

from .config import Config
from .livedoc import LiveDoc
from .livedoc import OpRecord
from .livedoc import StaleBase
from .session import OverleafSession
from .socketio import SocketIOClient
from .socketio import wire_json
from .textops import clamp_span
from .textops import clip
from .textops import diff_to_ops
from .textops import find_nth_from
from .textops import line_number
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
        "reciveEntityMove",
        "reciveEntityRename",
        "removeEntity",
    }
)
_ECHO_TIMEOUT = 20.0  # seconds to wait for Overleaf to confirm our edit


class EditorError(RuntimeError):
    """A real-time operation failed or timed out."""


def display_name(person: dict) -> str:
    """'First Last' from an Overleaf user record, or '' if it has neither."""
    return " ".join(
        str(part) for part in (person.get("first_name"), person.get("last_name")) if part
    )


def _join_path(parent: str, name: str) -> str:
    return f"{parent}/{name}".lstrip("/")


def _shift(ops: list[dict], offset: int) -> list[dict]:
    return [{**op, "p": op["p"] + offset} for op in ops]


def _spans_before(ops: list[dict]) -> list[tuple[int, int]]:
    """Pre-edit spans that left-to-right (diff-ordered) ops replace."""
    spans, net = [], 0
    for op in ops:
        start = op["p"] - net
        if "d" in op:
            spans.append((start, start + len(op["d"])))
            net -= len(op["d"])
        else:
            spans.append((start, start))
            net += len(op["i"])
    return spans


class OverleafEditor(SocketIOClient):
    """One real-time connection to a project: its live mirror and tracked edits."""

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
        self.user_id: str | None = None

        # _doc_lock serializes joinDoc/applyOtUpdate (Overleaf's joinLeaveEpoch)
        # and is held by an edit until Overleaf confirms it; _state guards the
        # mirror, which the receive thread updates.
        self._doc_lock = threading.Lock()
        self._state = threading.RLock()
        self._docs: dict[str, LiveDoc] = {}
        self._joining: dict[str, list[dict]] = {}  # doc_id -> broadcasts buffered mid-join
        self._waiters: dict[str, dict] = {}  # doc_id -> our in-flight edit's outcome
        self._read_version: dict[str, int] = {}  # doc_id -> version of the agent's last read
        self._cursor: dict | None = None  # {"doc_id", "head", "tail"} char offsets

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

    # ---------- connection ----------

    def connect(self, timeout: float = 20.0) -> None:
        self.user_id = self.session.user_id()  # to recognize our own suggestions
        self._open(self.project_id)  # handshake + websocket + receive thread
        if not self._joined.wait(timeout):
            raise EditorError("Timed out waiting for joinProjectResponse")
        self._sync_thread = threading.Thread(target=self._sync_loop, daemon=True)
        self._sync_thread.start()

    def _before_close(self) -> None:
        # Base close() sets _closed and shuts the socket; wake our workers too.
        self._resync_wake.set()
        with self._state:
            for waiter in self._waiters.values():
                waiter["error"] = "connection closed before Overleaf confirmed the edit"
                waiter["event"].set()

    def _sync_loop(self) -> None:
        """Keep every document mirrored: subscribe to all, re-join any that drift."""
        for path in list(self._doc_id_by_path):
            if self._closed:
                return
            with contextlib.suppress(Exception):
                self._doc(path)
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
                        self._doc(path)
                        self._notify_change()

    # ---------- inbound events ----------

    def _on_event(self, name: str | None, args: list) -> None:
        """Handle an inbound Socket.IO event (the transport calls this)."""
        if name == "joinProjectResponse":
            self.project = args[0]["project"]
            self._index_documents()
            self._joined.set()
        elif name == "otUpdateApplied" and args:
            self._on_ot_update(args[0])
        elif name == "otUpdateError":
            self._on_ot_error(args)
        elif name in _FILETREE_EVENTS:
            with contextlib.suppress(Exception):
                self._on_filetree_event(name, args)
            self._notify_change()

    def _on_ot_update(self, update: dict) -> None:
        doc_id = update.get("doc")
        with self._state:
            if doc_id in self._joining:
                self._joining[doc_id].append(update)
                return
            doc = self._docs.get(doc_id)
            if doc is not None:
                self._apply_update(doc, update)

    def _apply_update(self, doc: LiveDoc, update: dict) -> None:
        """Apply one broadcast to a mirrored doc, strictly in version order."""
        version = update.get("v")
        if version is not None and version < doc.version:
            return  # already in the joined snapshot
        if version != doc.version:
            self._drop(doc.doc_id)
            return
        if "op" not in update:  # Overleaf's echo: our pending edit is applied
            waiter = self._waiters.get(doc.doc_id)
            if doc.pending is None or waiter is None:
                self._drop(doc.doc_id)
                return
            ops, doc.pending = doc.pending, None
            try:
                record = doc.apply(ops, own=True, user_id=self.user_id)
            except ValueError:
                self._drop(doc.doc_id)
                return
            self._transform_cursor(doc.doc_id, record.ops)
            if record.ops:  # leave the cursor just after what we wrote
                last = record.ops[-1]
                self._set_cursor(doc.doc_id, last["p"] + len(last.get("i", "")))
            waiter["record"] = record
            waiter["event"].set()
        else:
            try:
                ops = ops_from_utf16(doc.text, update["op"])
                user_id = (update.get("meta") or {}).get("user_id")
                record = doc.apply(ops, own=False, user_id=user_id)
            except (ValueError, KeyError, TypeError):
                self._drop(doc.doc_id)
                return
            self._transform_cursor(doc.doc_id, record.ops)
        self._notify_change()

    def _on_ot_error(self, args: list) -> None:
        """Overleaf rejected an update (and will disconnect us)."""
        update = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
        message = str(args[0]) if args else "otUpdateError"
        with self._state:
            for doc_id in [update["doc"]] if update.get("doc") else list(self._waiters):
                waiter = self._waiters.get(doc_id)
                if waiter is not None:
                    waiter["error"] = f"Overleaf rejected the edit: {message}"
                    waiter["event"].set()
                self._drop(doc_id)

    def _drop(self, doc_id: str) -> None:
        """Forget a doc's mirror and schedule an authoritative re-join (state lock held)."""
        doc = self._docs.pop(doc_id, None)
        waiter = self._waiters.get(doc_id)
        if doc is not None and doc.pending is not None and waiter is not None:
            waiter["error"] = (
                "the document re-synced before Overleaf confirmed the edit; "
                "re-read it to see whether the edit landed"
            )
            waiter["event"].set()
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

    # ---------- file tree ----------

    def _on_filetree_event(self, name: str, args: list) -> None:
        """Keep the file tree current as docs/files are added, moved, renamed, removed."""
        if name in ("reciveNewDoc", "reciveNewFile"):
            entity = args[1]
            path = _join_path(self._folder_path_by_id.get(args[0], ""), entity["name"])
            if name == "reciveNewDoc":
                self._add_doc(path, entity["_id"])
            else:
                self._entries.append({"path": path, "type": "binary", "id": entity["_id"]})
        elif name == "reciveNewFolder":
            folder = args[1]
            self._folder_path_by_id[folder["_id"]] = _join_path(
                self._folder_path_by_id.get(args[0], ""), folder["name"]
            )
        elif name == "reciveEntityRename":
            self._move_entity(args[0], new_name=args[1])
        elif name == "reciveEntityMove":
            self._move_entity(args[0], folder_id=args[1])
        elif name == "removeEntity":
            self._remove_entity(args[0])

    def _add_doc(self, path: str, doc_id: str) -> None:
        """Register a doc in the entry list and BOTH path<->id maps."""
        self._doc_id_by_path[path] = doc_id
        self._path_by_doc_id[doc_id] = path
        self._entries.append({"path": path, "type": "doc", "id": doc_id})

    def _move_entity(
        self, entity_id: str, new_name: str | None = None, folder_id: str | None = None
    ) -> None:
        """Rename an entity and/or move it to another folder (a folder moves its contents)."""
        if entity_id in self._folder_path_by_id:
            old = self._folder_path_by_id[entity_id]
            parent, _, name = old.rpartition("/")
            if folder_id is not None:
                parent = self._folder_path_by_id.get(folder_id, "")
            new = _join_path(parent, new_name or name)
            for key, path in list(self._folder_path_by_id.items()):
                if path == old or path.startswith(old + "/"):
                    self._folder_path_by_id[key] = new + path[len(old):]
            renames = {e["path"]: new + e["path"][len(old):]
                       for e in self._entries if e["path"].startswith(old + "/")}
        else:
            entry = next((e for e in self._entries if e["id"] == entity_id), None)
            if entry is None:
                return
            parent, _, name = entry["path"].rpartition("/")
            if folder_id is not None:
                parent = self._folder_path_by_id.get(folder_id, "")
            renames = {entry["path"]: _join_path(parent, new_name or name)}
        for entry in self._entries:
            if entry["path"] not in renames:
                continue
            old_path, entry["path"] = entry["path"], renames[entry["path"]]
            if self._doc_id_by_path.pop(old_path, None) is not None:
                self._doc_id_by_path[entry["path"]] = entry["id"]
                self._path_by_doc_id[entry["id"]] = entry["path"]
                with self._state:
                    if entry["id"] in self._docs:
                        self._docs[entry["id"]].path = entry["path"]

    def _remove_entity(self, entity_id: str) -> None:
        self._entries = [e for e in self._entries if e["id"] != entity_id]
        self._doc_id_by_path = {
            path: doc_id
            for path, doc_id in self._doc_id_by_path.items()
            if doc_id != entity_id
        }
        self._path_by_doc_id.pop(entity_id, None)  # keep reverse in sync
        with self._state:
            self._docs.pop(entity_id, None)

    def _index_documents(self) -> None:
        self._doc_id_by_path.clear()
        self._path_by_doc_id.clear()
        self._folder_path_by_id.clear()
        self._entries = []

        def walk(folder: dict, prefix: str) -> None:
            self._folder_path_by_id[folder["_id"]] = prefix
            for doc in folder.get("docs", []):
                self._add_doc(_join_path(prefix, doc["name"]), doc["_id"])
            for ref in folder.get("fileRefs", []):
                entry = {"path": _join_path(prefix, ref["name"]), "type": "binary",
                         "id": ref["_id"]}
                if ref.get("size") is not None:
                    entry["size"] = ref["size"]
                self._entries.append(entry)
            for subfolder in folder.get("folders", []):
                walk(subfolder, _join_path(prefix, subfolder["name"]))

        if self.project:
            walk(self.project["rootFolder"][0], "")

    def entries(self) -> list[dict]:
        """All files in the project (path, type, id) from the live file tree."""
        return list(self._entries)

    def is_doc(self, path: str) -> bool:
        return path in self._doc_id_by_path

    def doc_id_for(self, path: str) -> str:
        doc_id = self._doc_id_by_path.get(path)
        if not doc_id:
            raise FileNotFoundError(
                f"No doc {path!r}. Known docs: {sorted(self._doc_id_by_path)}"
            )
        return doc_id

    # ---------- document access ----------

    def _join(self, doc_id: str) -> tuple[list[str], int, dict]:
        """joinDoc: Overleaf's authoritative (lines, version, ranges). _doc_lock held."""
        ack = self._emit("joinDoc", [doc_id, {"encodeRanges": True}])
        if ack and ack[0]:
            raise EditorError(f"joinDoc error: {ack[0]}")
        lines = ack[1] if len(ack) > 1 else []
        version = ack[2] if len(ack) > 2 else 0
        ranges = ack[4] if len(ack) > 4 else (ack[3] if len(ack) > 3 else {})
        return lines, version, ranges if isinstance(ranges, dict) else {}

    def _doc(self, path: str) -> LiveDoc:
        """The mirrored doc at `path`, joining it once if needed."""
        doc_id = self.doc_id_for(path)
        with self._state:
            doc = self._docs.get(doc_id)
        if doc is not None:
            return doc
        with self._doc_lock:  # one join in flight at a time (joinLeaveEpoch)
            with self._state:
                if doc_id in self._docs:
                    return self._docs[doc_id]
                self._joining[doc_id] = []
            try:
                lines, version, _ = self._join(doc_id)
            finally:
                with self._state:
                    buffered = self._joining.pop(doc_id, [])
            with self._state:
                doc = LiveDoc(doc_id, path, lines, version)
                self._docs[doc_id] = doc
                for update in buffered:  # broadcasts that raced the join
                    if self._docs.get(doc_id) is doc:
                        self._apply_update(doc, update)
                return doc

    def doc_state(self, path: str) -> tuple[str, list[str], int]:
        """(doc_id, lines, version), served from the live mirror."""
        doc = self._doc(path)
        with self._state:
            return doc.doc_id, doc.lines, doc.version

    def ranges_state(self, path: str) -> tuple[str, int, dict]:
        """(text, version, ranges) fetched fresh from Overleaf (tracked changes and
        comments, positions converted to code points). The mirror is untouched."""
        doc_id = self.doc_id_for(path)
        with self._doc_lock:
            lines, version, ranges = self._join(doc_id)
        text = "\n".join(lines)
        converted = {}
        for key in ("changes", "comments"):
            converted[key] = [
                {**entry, "op": {**entry.get("op", {}),
                                 "p": utf16_index_to_py(text, entry.get("op", {}).get("p", 0))}}
                for entry in ranges.get(key, [])
            ]
        return text, version, converted

    def note_read(self, path: str, version: int) -> None:
        """Record that the agent has read this doc's text as of `version`."""
        doc_id = self.doc_id_for(path)
        with self._state:
            self._read_version[doc_id] = version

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
            names[user_id] = display_name(person) or person.get("email") or user_id
        return names

    # ---------- cursor / presence ----------

    def _set_cursor(self, doc_id: str, head: int, tail: int | None = None) -> None:
        """Set the cursor (head) and selection anchor (tail) as character offsets."""
        head = max(0, head)
        tail = head if tail is None else max(0, tail)
        self._cursor = {"doc_id": doc_id, "head": head, "tail": tail}
        self._broadcast_cursor()

    def _broadcast_cursor(self) -> None:
        """Announce the cursor's (row, column) as presence so collaborators see it."""
        cursor = self._cursor
        doc = self._docs.get(cursor["doc_id"]) if cursor else None
        if doc is None:
            return
        lines = doc.lines
        row, column = offset_to_rowcol(lines, cursor["head"])
        wire_column = py_index_to_utf16(lines[row], column)
        self._send_raw(
            "5:::"
            + wire_json(
                {
                    "name": "clientTracking.updatePosition",
                    "args": [{"row": row, "column": wire_column, "doc_id": cursor["doc_id"]}],
                }
            )
        )

    def update_position(self, doc_id: str, row: int = 0, column: int = 0) -> tuple[int, int]:
        """Move the cursor to a clamped (row, column), broadcast it, and return it."""
        doc = self._docs.get(doc_id)
        if doc is None:
            self._cursor = {"doc_id": doc_id, "head": 0, "tail": 0}
            return 0, 0
        lines = doc.lines
        row = max(0, min(int(row), len(lines) - 1))
        column = max(0, min(int(column), len(lines[row])))
        self._set_cursor(doc_id, rowcol_to_offset(lines, row, column))
        return row, column

    def _transform_cursor(self, doc_id: str, ops: list[dict]) -> None:
        """Move the cursor/selection with concurrent edits so it stays anchored."""
        cursor = self._cursor
        if not cursor or cursor["doc_id"] != doc_id:
            return
        cursor["head"] = transform_offset(cursor["head"], ops)
        cursor["tail"] = transform_offset(cursor["tail"], ops)

    def _require_cursor(self) -> tuple[dict, LiveDoc]:
        cursor = self._cursor
        path = self._path_by_doc_id.get(cursor["doc_id"]) if cursor else None
        if path is None:
            raise EditorError("no cursor set; call goto_file or goto_text first")
        return cursor, self._doc(path)

    def focus(self, path: str, line: int = 1, column: int = 0) -> dict:
        """Move the cursor to (line, column) in a doc, collapsing any selection."""
        doc = self._doc(path)
        with self._state:
            row, col = self.update_position(doc.doc_id, line - 1, column)
            return {"path": path, "line": row + 1, "column": col, "version": doc.version}

    def goto_text(self, path: str, find: str, at: str = "after", nth: int = 1) -> dict:
        """Move the cursor to just before/after the nth occurrence of `find`.

        Content-anchored, so it lands on the right spot regardless of line shifts.
        """
        doc = self._doc(path)
        with self._state:
            index = find_nth_from(doc.text, find, nth, 0)
            if index < 0:
                raise EditorError(f"text not found in {path}: {find!r}")
            offset = index + (len(find) if at == "after" else 0)
            self._set_cursor(doc.doc_id, offset)
            row, column = offset_to_rowcol(doc.lines, offset)
            return {"path": path, "line": row + 1, "column": column, "version": doc.version}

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
        cursor, doc = self._require_cursor()
        with self._state:
            text, anchor = doc.text, cursor["tail"]
            index = find_nth_from(text, find, nth, anchor)
            if index < 0 and allow_backward:
                index = find_nth_from(text, find, nth, 0)
            if index < 0:
                scope = "in" if allow_backward else "at/after the cursor in"
                raise EditorError(f"text not found {scope} {doc.path}: {find!r}")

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
                raise EditorError(f"selection of {hi - lo} chars exceeds max_chars={max_chars}")
            cursor["head"] = head
            self._broadcast_cursor()
            return {
                "path": doc.path,
                "selected_chars": hi - lo,
                "start": lo,
                "end": hi,
                "direction": direction,
                "version": doc.version,
            }

    # ---------- tracked changes ----------

    def list_changes(self, path: str, full: bool = False) -> dict:
        """Summarize the pending tracked changes and comments on a document.

        Fetched fresh from Overleaf. Compact by default (id, type, line, author,
        mine, length, short text preview); full=True adds the complete text plus
        position/author_id/ts.
        """
        text, version, ranges = self.ranges_state(path)
        names = self.member_names()

        def summarize(change: dict) -> dict:
            op = change.get("op", {})
            kind, content = ("insert", op["i"]) if "i" in op else ("delete", op.get("d", ""))
            metadata = change.get("metadata", {})
            entry = {
                "id": change.get("id"),
                "type": kind,
                "line": line_number(text, op.get("p", 0)),
                "author": names.get(metadata.get("user_id")),
                "mine": metadata.get("user_id") == self.user_id,
                "length": len(content),
                "text": content if full else clip(content, 80),
            }
            if full:
                entry["position"] = op.get("p", 0)
                entry["author_id"] = metadata.get("user_id")
                entry["ts"] = metadata.get("ts")
            return entry

        changes = [summarize(change) for change in ranges["changes"]]
        return {
            "path": path,
            "version": version,
            "change_count": len(changes),
            "changes": changes,
            "comment_count": len(ranges["comments"]),
        }

    def _own_change(self, path: str, change_id: str) -> tuple[int, dict]:
        """(version, op) of one of this account's pending changes, fetched fresh."""
        _, version, ranges = self.ranges_state(path)
        change = next((c for c in ranges["changes"] if c.get("id") == change_id), None)
        if change is None:
            raise EditorError(f"no pending change {change_id!r} in {path}")
        if change.get("metadata", {}).get("user_id") != self.user_id:
            raise EditorError(
                f"change {change_id!r} is another collaborator's; reviewers can only "
                f"withdraw or revise their own suggestions"
            )
        return version, change["op"]

    def _change_edit(self, path: str, change_id: str, make_ops) -> dict:
        """Submit an edit to our own change, computed on Overleaf's current version."""
        for _ in range(3):  # retry if the doc moved between fetching and submitting
            version, op = self._own_change(path, change_id)

            def build(doc: LiveDoc):
                if doc.version != version:
                    raise _Moved()
                return make_ops(op), []

            try:
                return self._submit(path, build, base=None)
            except _Moved:
                time.sleep(0.2)
        raise EditorError("the document kept changing; retry shortly")

    def undo_change(self, path: str, change_id: str, expect_chars: int | None = None) -> dict:
        """Withdraw one of the bot's own pending suggestions, cleanly.

        An insertion is cancelled by deleting exactly the inserted text; a
        suggested deletion is undone by restoring the text.

        Guarded against tracked-range MERGING: Overleaf fuses adjacent same-author
        ranges, so a change's live length can exceed what you originally made.
        Pass expect_chars to assert the length first; the undo raises rather than
        removing more than you meant.
        """
        undone: dict = {}

        def make_ops(op: dict) -> list[dict]:
            payload = op.get("i", op.get("d", ""))
            if expect_chars is not None and len(payload) != expect_chars:
                raise EditorError(
                    f"refusing to undo {change_id!r}: its live range is {len(payload)} "
                    f"chars, not the expected {expect_chars} — it likely merged with an "
                    f"adjacent change. Re-check list_changes before undoing."
                )
            undone.update(undone="insert" if "i" in op else "delete", chars=len(payload),
                          start=op["p"])
            if "i" in op:
                return [{"p": op["p"], "d": payload}]
            return [{"p": op["p"], "i": payload}]

        result = self._change_edit(path, change_id, make_ops)
        return {**result, "change_id": change_id, **undone}

    def revise_change(self, path: str, change_id: str, new_text: str) -> dict:
        """Rewrite the text of one of the bot's own pending insertion suggestions.

        Sent as a word diff inside the insertion, so unchanged words stay as they
        are and the result remains a single suggestion.
        """
        position: dict = {}

        def make_ops(op: dict) -> list[dict]:
            if "i" not in op:
                raise EditorError(
                    f"revise_change edits insertion suggestions only; {change_id!r} is a "
                    f"deletion (use undo_change)"
                )
            position["p"] = op["p"]
            return _shift(diff_to_ops(op["i"], new_text), op["p"])

        result = self._change_edit(path, change_id, make_ops)
        live_id = self._insertion_id(path, position["p"], new_text) if new_text else None
        return {**result, "change_id": live_id, "previous_change_id": change_id,
                "new_length": len(new_text)}

    def _insertion_id(self, path: str, position: int, text: str) -> str | None:
        """Live id of our tracked insertion of `text`, preferably at `position`."""
        _, _, ranges = self.ranges_state(path)
        mine = [c for c in ranges["changes"]
                if c.get("op", {}).get("i") == text
                and c.get("metadata", {}).get("user_id") == self.user_id]
        exact = [c for c in mine if c["op"]["p"] == position]
        return (exact or mine or [{}])[0].get("id")

    # ---------- edits (always tracked changes, always minimal word diffs) ----------

    def insert_at_cursor(self, text: str, base_version: int | None = None) -> dict:
        """Insert text at the cursor; over a selection, replace it by word diff."""
        cursor, doc = self._require_cursor()

        def build(doc: LiveDoc):
            lo, hi = clamp_span(cursor["head"], cursor["tail"], len(doc.text))
            if hi > lo:
                ops = _shift(diff_to_ops(doc.text[lo:hi], text), lo)
            else:
                ops = [{"p": lo, "i": text}] if text else []
            return ops, _spans_before(ops)

        return self._submit(doc.path, build, self._base(doc, base_version))

    def delete_selection(self, base_version: int | None = None) -> dict:
        """Delete the currently selected span (between cursor head and anchor)."""
        cursor, doc = self._require_cursor()

        def build(doc: LiveDoc):
            lo, hi = clamp_span(cursor["head"], cursor["tail"], len(doc.text))
            ops = [{"p": lo, "d": doc.text[lo:hi]}] if hi > lo else []
            return ops, _spans_before(ops)

        return self._submit(doc.path, build, self._base(doc, base_version))

    def delete_line_offset(
        self, first: int = 0, last: int = 0, base_version: int | None = None
    ) -> dict:
        """Delete whole lines relative to the cursor's line, preserving structure.

        Deletes the lines at cursor-row+first .. cursor-row+last (inclusive) in
        full, including their newlines, so surrounding lines keep their own lines.
        """
        cursor, doc = self._require_cursor()

        def build(doc: LiveDoc):
            lines = doc.lines
            lo_row, hi_row = self._offset_rows(cursor, lines, first, last)
            start = rowcol_to_offset(lines, lo_row, 0)
            if hi_row + 1 < len(lines):
                end = rowcol_to_offset(lines, hi_row + 1, 0)  # eat the lines' newlines
            else:
                end = len(doc.text)
                start = max(0, start - 1)  # through the last line: eat the leading newline
            ops = [{"p": start, "d": doc.text[start:end]}] if end > start else []
            return ops, _spans_before(ops)

        return self._submit(doc.path, build, self._base(doc, base_version))

    def replace_line_offset(
        self, first: int = 0, last: int = 0, text: str = "", base_version: int | None = None
    ) -> dict:
        """Replace whole lines relative to the cursor's line with text, by word diff.

        Replaces the content of lines cursor-row+first .. cursor-row+last with
        `text`, keeping the trailing newline so the line structure is preserved;
        only the words that differ become suggestions.
        """
        cursor, doc = self._require_cursor()

        def build(doc: LiveDoc):
            lines = doc.lines
            lo_row, hi_row = self._offset_rows(cursor, lines, first, last)
            start = rowcol_to_offset(lines, lo_row, 0)
            end = rowcol_to_offset(lines, hi_row, len(lines[hi_row]))  # keep the newline
            ops = _shift(diff_to_ops(doc.text[start:end], text), start)
            return ops, _spans_before(ops)

        return self._submit(doc.path, build, self._base(doc, base_version))

    def replace_span(
        self, path: str, start: int, end: int, text: str, base_version: int | None = None
    ) -> dict:
        """Replace text[start:end] with `text` by word diff (for internal callers)."""
        doc = self._doc(path)

        def build(doc: LiveDoc):
            ops = _shift(diff_to_ops(doc.text[start:end], text), start)
            return ops, _spans_before(ops)

        return self._submit(path, build, self._base(doc, base_version))

    def set_content(self, path: str, new_text: str, base_version: int | None = None) -> dict:
        """Rewrite a document's full content, sent as a minimal word-level diff.

        Only the changed words become suggestions. Refused if any of them were
        changed by someone else after base_version (the rewrite would silently
        revert their edit).
        """
        doc = self._doc(path)

        def build(doc: LiveDoc):
            ops = diff_to_ops(doc.text, new_text)
            return ops, _spans_before(ops)

        result = self._submit(path, build, self._base(doc, base_version))
        if result.get("changed"):
            result["new_lines"] = new_text.count("\n") + 1
        return result

    def _base(self, doc: LiveDoc, base_version: int | None) -> int:
        """The version an edit is based on: explicit, else the agent's last read."""
        if base_version is not None:
            return base_version
        with self._state:
            return self._read_version.get(doc.doc_id, doc.version)

    @staticmethod
    def _offset_rows(cursor: dict, lines: list[str], first: int, last: int) -> tuple[int, int]:
        row, _ = offset_to_rowcol(lines, cursor["head"])
        last_index = len(lines) - 1
        lo = max(0, min(row + first, last_index))
        hi = max(0, min(row + last, last_index))
        return (lo, hi) if lo <= hi else (hi, lo)

    def _submit(
        self,
        path: str,
        build: Callable[[LiveDoc], tuple[list[dict], list[tuple[int, int]]]],
        base: int | None,
    ) -> dict:
        """Build, check, send and confirm one tracked edit.

        `build(doc)` returns (ops, spans it replaces) against the live text, under
        the state lock. If anyone else changed those spans after version `base`,
        nothing is sent and a conflict is returned. The ops ALWAYS carry a random
        `meta.tc`, so Overleaf records a suggestion whatever the account could do
        — a hard invariant. Returns once Overleaf has applied the edit.
        """
        doc = self._doc(path)
        with self._doc_lock:
            with self._state:
                doc = self._docs.get(doc.doc_id) or doc
                ops, spans = build(doc)
                if not ops:
                    return {"path": path, "changed": False, "version": doc.version}
                if base is not None:
                    try:
                        changed = doc.changed_since(base, spans)
                    except StaleBase:
                        return self._conflict(doc, [], base)
                    if changed:
                        return self._conflict(doc, changed, base)
                for op in ops:
                    if any(ord(char) > 0xFFFF for char in op.get("i", "")):
                        raise EditorError(
                            "Overleaf's legacy ShareJS endpoint cannot preserve non-BMP "
                            "characters such as emoji in source edits. Remove or replace "
                            "the character before retrying."
                        )
                update = {"doc": doc.doc_id, "op": ops_to_utf16(doc.text, ops),
                          "v": doc.version, "meta": {"tc": secrets.token_hex(9)}}
                doc.pending = ops
                waiter = {"event": threading.Event(), "error": None, "record": None}
                self._waiters[doc.doc_id] = waiter
            try:
                ack = self._emit("applyOtUpdate", [doc.doc_id, update])
                if ack and ack[0]:
                    raise EditorError(f"applyOtUpdate error: {ack[0]}")
                if not waiter["event"].wait(_ECHO_TIMEOUT):
                    raise EditorError(
                        "Overleaf did not confirm the edit in time; the document is "
                        "re-syncing — re-read it to see whether the edit landed"
                    )
                if waiter["error"]:
                    raise EditorError(waiter["error"])
            except BaseException:
                with self._state:
                    if doc.pending is not None:
                        doc.pending = None
                        self._drop(doc.doc_id)
                raise
            finally:
                with self._state:
                    self._waiters.pop(doc.doc_id, None)
        record: OpRecord = waiter["record"]
        return {
            "path": path,
            "changed": True,
            "version": record.version,
            "ops": len(record.ops),
            **_SUGGESTION_META,
        }

    def _conflict(self, doc: LiveDoc, records: list[OpRecord], base: int) -> dict:
        names = self.member_names()
        now = time.time()
        result = {
            "path": doc.path,
            "changed": False,
            "conflict": True,
            "base_version": base,
            "version": doc.version,
            "hint": "Re-read the affected text (read_file or search), then redo the "
                    "edit against the current version.",
        }
        if records:
            result["reason"] = "someone changed this text after the version you read"
            result["changed_by"] = [
                {"by": names.get(r.user_id) or ("this account, another session"
                                                if r.user_id == self.user_id else "unknown"),
                 "version": r.version, "ago_s": round(now - r.ts, 1)}
                for r in records[-5:]
            ]
        else:
            result["reason"] = "base_version is too old to check; the document moved on"
        return result


class _Moved(Exception):
    """The document changed between fetching a change and submitting an edit to it."""


# Attached to successful edit responses so a client cannot mistake a tracked
# suggestion for a committed edit — in review mode the owner must still accept it.
_SUGGESTION_META = {"applied_as": "tracked_suggestion", "pending_owner_acceptance": True}
