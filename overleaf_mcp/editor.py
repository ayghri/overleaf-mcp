"""Live project state and tracked edits over Overleaf's real-time channel.

The Socket.IO 0.9 transport lives in ``socketio.py``. On top of it:

  1. connect -> server pushes ``joinProjectResponse`` (the file tree)
  2. ``joinDoc`` -> ack ``[null, lines, version, ..., ranges]``; the doc is
     mirrored from then on by ``otUpdateApplied`` broadcasts (``livedoc.py``)
  3. ``applyOtUpdate`` -> ack only means "received"; Overleaf confirms by
     echoing ``otUpdateApplied {v, doc}`` (without ``op``) once applied

Overleaf stays the source of truth: versions are Overleaf's, and an edit is
refused when anyone else changed the text it replaces after the version the
agent based it on. Every edit is a word-level diff sent as a tracked change.
"""

import contextlib
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field

from .config import Config
from .livedoc import LiveDoc
from .livedoc import OpRecord
from .livedoc import StaleBase
from .session import AuthError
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
from .textops import utf16_offsets_to_py

# File-tree mutation broadcasts tracked to keep list_files current.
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
_ECHO_TIMEOUT = 20.0  # Seconds to wait for Overleaf to confirm our edit.

# Attached to successful edit responses so callers cannot mistake a tracked
# suggestion for an already-accepted direct edit.
_SUGGESTION_META = {
    "applied_as": "tracked_suggestion",
    "pending_owner_acceptance": True,
}


class EditorError(RuntimeError):
    """A real-time editor operation failed or timed out."""


def display_name(person: dict) -> str:
    """Returns ``'First Last'`` from an Overleaf user record, or ``''``."""
    return " ".join(
        str(part)
        for part in (person.get("first_name"), person.get("last_name"))
        if part
    )


def _join_path(parent: str, name: str) -> str:
    return f"{parent}/{name}".lstrip("/")


def _shift(ops: list[dict], offset: int) -> list[dict]:
    return [{**op, "p": op["p"] + offset} for op in ops]


def _validate_at(at: str) -> None:
    if at not in ("before", "after"):
        raise ValueError(f"at must be 'before' or 'after', got {at!r}")


def _validate_find(find: str) -> None:
    if not find:
        raise ValueError("find must not be empty")


def _spans_before(ops: list[dict]) -> list[tuple[int, int]]:
    """Returns pre-edit spans that left-to-right (diff-ordered) ops replace."""
    spans: list[tuple[int, int]] = []
    net = 0
    for op in ops:
        start = op["p"] - net
        if "d" in op:
            spans.append((start, start + len(op["d"])))
            net -= len(op["d"])
        else:
            spans.append((start, start))
            net += len(op["i"])
    return spans


@dataclass
class _TreeDelta:
    """Changes produced by one file-tree broadcast."""

    added_doc_ids: list[str] = field(default_factory=list)
    removed_doc_ids: list[str] = field(default_factory=list)
    renamed_docs: dict[str, str] = field(default_factory=dict)


class _ProjectTree:
    """In-memory index of project folders, text documents, and binary files.

    Not internally synchronized; callers must hold ``OverleafEditor._state``.
    """

    def __init__(self):
        self._doc_id_by_path: dict[str, str] = {}
        self._path_by_doc_id: dict[str, str] = {}
        self._folder_path_by_id: dict[str, str] = {}
        self._entries: list[dict] = []

    def index(self, project: dict | None) -> None:
        """Rebuilds the index from a ``joinProjectResponse`` project payload."""
        self._doc_id_by_path.clear()
        self._path_by_doc_id.clear()
        self._folder_path_by_id.clear()
        self._entries = []

        def walk(folder: dict, prefix: str) -> None:
            self._folder_path_by_id[folder["_id"]] = prefix
            for doc in folder.get("docs", []):
                self._add_doc(_join_path(prefix, doc["name"]), doc["_id"])
            for ref in folder.get("fileRefs", []):
                entry: dict = {
                    "path": _join_path(prefix, ref["name"]),
                    "type": "binary",
                    "id": ref["_id"],
                }
                if ref.get("size") is not None:
                    entry["size"] = ref["size"]
                self._entries.append(entry)
            for subfolder in folder.get("folders", []):
                walk(subfolder, _join_path(prefix, subfolder["name"]))

        if project and project.get("rootFolder"):
            walk(project["rootFolder"][0], "")

    def entries(self) -> list[dict]:
        """Returns defensive copies of all file entries."""
        return [dict(entry) for entry in self._entries]

    def doc_paths(self) -> list[str]:
        """Returns a snapshot list of known document paths."""
        return list(self._doc_id_by_path)

    def is_doc(self, path: str) -> bool:
        return path in self._doc_id_by_path

    def doc_id_for(self, path: str) -> str:
        doc_id = self._doc_id_by_path.get(path)
        if not doc_id:
            raise FileNotFoundError(
                f"No doc {path!r}. Known docs: {sorted(self._doc_id_by_path)}"
            )
        return doc_id

    def path_for(self, doc_id: str) -> str | None:
        return self._path_by_doc_id.get(doc_id)

    def apply_event(self, name: str, args: list) -> _TreeDelta:
        """Applies one Overleaf file-tree broadcast and returns the delta."""
        if name == "reciveNewDoc":
            entity = args[1]
            doc_id = entity["_id"]
            path = _join_path(
                self._folder_path_by_id.get(args[0], ""), entity["name"]
            )
            self._add_doc(path, doc_id)
            return _TreeDelta(added_doc_ids=[doc_id])
        if name == "reciveNewFile":
            entity = args[1]
            file_id = entity["_id"]
            path = _join_path(
                self._folder_path_by_id.get(args[0], ""), entity["name"]
            )
            self._entries = [e for e in self._entries if e["id"] != file_id]
            entry: dict = {"path": path, "type": "binary", "id": file_id}
            if entity.get("size") is not None:
                entry["size"] = entity["size"]
            self._entries.append(entry)
            return _TreeDelta()
        if name == "reciveNewFolder":
            folder = args[1]
            self._folder_path_by_id[folder["_id"]] = _join_path(
                self._folder_path_by_id.get(args[0], ""), folder["name"]
            )
            return _TreeDelta()
        if name == "reciveEntityRename":
            return self._move_entity(args[0], new_name=args[1])
        if name == "reciveEntityMove":
            return self._move_entity(args[0], folder_id=args[1])
        if name == "removeEntity":
            return self._remove_entity(args[0])
        return _TreeDelta()

    def _add_doc(self, path: str, doc_id: str) -> None:
        """Registers a doc in the entry list and both path<->id maps."""
        if old_path := self._path_by_doc_id.get(doc_id):
            self._doc_id_by_path.pop(old_path, None)
        self._entries = [e for e in self._entries if e["id"] != doc_id]
        self._doc_id_by_path[path] = doc_id
        self._path_by_doc_id[doc_id] = path
        self._entries.append({"path": path, "type": "doc", "id": doc_id})

    def _move_entity(
        self,
        entity_id: str,
        new_name: str | None = None,
        folder_id: str | None = None,
    ) -> _TreeDelta:
        """Renames/moves a file or folder (folders move all descendants)."""
        if entity_id in self._folder_path_by_id:
            old = self._folder_path_by_id[entity_id]
            parent, _, name = old.rpartition("/")
            if folder_id is not None:
                parent = self._folder_path_by_id.get(folder_id, "")
            new = _join_path(parent, new_name or name)
            prefix = f"{old}/" if old else ""
            for key, path in list(self._folder_path_by_id.items()):
                if path == old or (prefix and path.startswith(prefix)):
                    self._folder_path_by_id[key] = new + path[len(old) :]
            renames = {
                entry["path"]: new + entry["path"][len(old) :]
                for entry in self._entries
                if prefix and entry["path"].startswith(prefix)
            }
        else:
            entry = next(
                (item for item in self._entries if item["id"] == entity_id),
                None,
            )
            if entry is None:
                return _TreeDelta()
            parent, _, name = entry["path"].rpartition("/")
            if folder_id is not None:
                parent = self._folder_path_by_id.get(folder_id, "")
            renames = {entry["path"]: _join_path(parent, new_name or name)}

        renamed_docs: dict[str, str] = {}
        for entry in self._entries:
            new_path = renames.get(entry["path"])
            if new_path is None:
                continue
            old_path = entry["path"]
            entry["path"] = new_path
            if self._doc_id_by_path.pop(old_path, None) is not None:
                self._doc_id_by_path[new_path] = entry["id"]
                self._path_by_doc_id[entry["id"]] = new_path
                renamed_docs[entry["id"]] = new_path
        return _TreeDelta(renamed_docs=renamed_docs)

    def _remove_entity(self, entity_id: str) -> _TreeDelta:
        """Removes a file, document, or folder (and all folder descendants)."""
        if entity_id in self._folder_path_by_id:
            folder_path = self._folder_path_by_id[entity_id]
            prefix = f"{folder_path}/" if folder_path else ""
            for key, path in list(self._folder_path_by_id.items()):
                if path == folder_path or (prefix and path.startswith(prefix)):
                    self._folder_path_by_id.pop(key, None)
            removed_doc_ids: list[str] = []
            kept_entries: list[dict] = []
            for entry in self._entries:
                inside = bool(prefix and entry["path"].startswith(prefix))
                if inside:
                    if entry["type"] == "doc":
                        removed_doc_ids.append(entry["id"])
                        self._doc_id_by_path.pop(entry["path"], None)
                        self._path_by_doc_id.pop(entry["id"], None)
                else:
                    kept_entries.append(entry)
            self._entries = kept_entries
            return _TreeDelta(removed_doc_ids=removed_doc_ids)

        self._entries = [e for e in self._entries if e["id"] != entity_id]
        old_path = self._path_by_doc_id.pop(entity_id, None)
        if old_path is not None:
            self._doc_id_by_path.pop(old_path, None)
            return _TreeDelta(removed_doc_ids=[entity_id])
        return _TreeDelta()


class OverleafEditor(SocketIOClient):
    """One real-time connection to a project: live mirror and tracked edits."""

    def __init__(
        self,
        session: OverleafSession,
        cfg: Config,
        project_id: str | None = None,
        read_versions: dict[str, int] | None = None,
    ):
        super().__init__(session, cfg.base_url)
        self.cfg = cfg
        self.project_id = project_id or cfg.project_id
        self.project: dict | None = None
        self.user_id: str | None = None

        # _doc_lock serializes joinDoc/applyOtUpdate (Overleaf's joinLeaveEpoch)
        # and is held by an edit until Overleaf confirms it; _state guards the
        # mirror, file tree, cursor, waiters, and resync set.
        self._doc_lock = threading.Lock()
        self._state = threading.RLock()
        self._tree = _ProjectTree()
        self._docs: dict[str, LiveDoc] = {}
        self._joining: dict[str, list[dict]] = {}
        self._waiters: dict[str, dict] = {}
        self._read_version: dict[str, int] = (
            read_versions if read_versions is not None else {}
        )
        self._cursor: dict | None = None  # {"doc_id", "head", "tail"}

        # Background sync: subscribe to all docs and re-join any that desync.
        self._sync_thread: threading.Thread | None = None
        self._resync: set[str] = set()
        self._resync_wake = threading.Event()
        # Change signal for long-polling waiters (bumped on doc/tree changes).
        self._change_cond = threading.Condition()
        self._change_seq = 0
        self._joined = threading.Event()
        self._connect_error: Exception | None = None

    # ---------- connection ----------

    def connect(self, timeout: float = 20.0) -> None:
        """Opens the real-time connection and joins the project."""
        self.user_id = self.session.user_id()
        self._open(self.project_id)
        if not self._joined.wait(timeout):
            self.close()
            raise EditorError("Timed out waiting for joinProjectResponse")
        if self._connect_error is not None:
            error = self._connect_error
            self.close()
            raise error
        self._sync_thread = threading.Thread(target=self._sync_loop, daemon=True)
        self._sync_thread.start()

    def _on_disconnect(self, reason: str) -> None:
        """Wakes all blocked waiters, resync loop, and long-poll listeners."""
        self._resync_wake.set()
        with self._state:
            if not self._joined.is_set() and self._connect_error is None:
                self._connect_error = EditorError(reason)
                self._joined.set()
            for waiter in self._waiters.values():
                if waiter["error"] is None and waiter["record"] is None:
                    waiter["error"] = reason
                    waiter["event"].set()
        self._notify_change()

    def _on_transport_error(self, reason: str) -> None:
        with self._state:
            if not self._joined.is_set() and self._connect_error is None:
                self._connect_error = EditorError(reason)
                self._joined.set()

    def _sync_loop(self) -> None:
        """Keeps every document mirrored: subscribes to all and re-joins drift."""
        with self._state:
            initial_paths = self._tree.doc_paths()
        for path in initial_paths:
            if self._closed:
                return
            with contextlib.suppress(Exception):
                self._doc(path)
        while not self._closed:
            self._resync_wake.wait(timeout=30)
            self._resync_wake.clear()
            if self._closed:
                return
            with self._state:
                stale_ids = list(self._resync)
                self._resync.clear()
                stale_paths = [
                    path
                    for doc_id in stale_ids
                    if (path := self._tree.path_for(doc_id)) is not None
                ]
            for path in stale_paths:
                if self._closed:
                    return
                with contextlib.suppress(Exception):
                    self._doc(path)
                    self._notify_change()

    # ---------- inbound events ----------

    def _on_event(self, name: str | None, args: list) -> None:
        """Handles an inbound Socket.IO event from the receive thread."""
        if name == "joinProjectResponse":
            payload = args[0] if args and isinstance(args[0], dict) else {}
            project = payload.get("project")
            with self._state:
                if not isinstance(project, dict):
                    self._connect_error = EditorError(
                        "joinProjectResponse did not include project data"
                    )
                else:
                    self.project = project
                    self._tree.index(project)
                self._joined.set()
        elif name in ("connectionRejected", "projectAccessDenied"):
            detail = args[0] if args else name
            error: Exception = (
                AuthError(f"Overleaf rejected connection: {detail}")
                if name == "connectionRejected"
                else PermissionError(f"Project access denied: {detail}")
            )
            with self._state:
                self._connect_error = error
                self._joined.set()
        elif name == "otUpdateApplied" and args and isinstance(args[0], dict):
            self._on_ot_update(args[0])
        elif name == "otUpdateError":
            self._on_ot_error(args)
        elif name in _FILETREE_EVENTS:
            self._on_filetree_event(name, args)

    def _on_ot_update(self, update: dict) -> None:
        doc_id = update.get("doc")
        cursor_payload: dict | None = None
        changed = False
        with self._state:
            if doc_id in self._joining:
                self._joining[doc_id].append(update)
                return
            doc = self._docs.get(doc_id)
            if doc is not None:
                changed, cursor_payload = self._apply_update(doc, update)
        if cursor_payload is not None:
            self._send_cursor_payload(cursor_payload)
        if changed:
            self._notify_change()

    def _apply_update(
        self, doc: LiveDoc, update: dict
    ) -> tuple[bool, dict | None]:
        """Applies one broadcast to ``doc`` in version order (``_state`` held).

        Returns:
            Tuple ``(changed, cursor_payload)`` where ``cursor_payload`` should
            be sent over the socket after releasing ``_state``.
        """
        version = update.get("v")
        if version is not None and version < doc.version:
            return False, None  # Already included in the joined snapshot.
        if version != doc.version:
            self._drop(doc.doc_id)
            return False, None

        cursor_payload: dict | None = None
        if "op" not in update:  # Overleaf's echo confirming our pending edit.
            waiter = self._waiters.get(doc.doc_id)
            if doc.pending is None or waiter is None:
                self._drop(doc.doc_id)
                return False, None
            try:
                record = doc.apply(doc.pending, own=True, user_id=self.user_id)
            except ValueError:
                self._drop(doc.doc_id)
                return False, None
            doc.pending = None
            if record.ops:
                last = record.ops[-1]
                cursor_payload = self._set_cursor_locked(
                    doc.doc_id, last["p"] + len(last.get("i", ""))
                )
            waiter["record"] = record
            waiter["event"].set()
        else:
            try:
                ops = ops_from_utf16(doc.text, update["op"])
                user_id = (update.get("meta") or {}).get("user_id")
                record = doc.apply(ops, own=False, user_id=user_id)
            except (ValueError, KeyError, TypeError):
                self._drop(doc.doc_id)
                return False, None
            self._transform_cursor_locked(doc.doc_id, record.ops)
        return True, cursor_payload

    def _on_ot_error(self, args: list) -> None:
        """Handles an Overleaf OT rejection (Overleaf typically disconnects)."""
        update = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
        message = str(args[0]) if args else "otUpdateError"
        with self._state:
            doc_ids = (
                [update["doc"]] if update.get("doc") else list(self._waiters)
            )
            for doc_id in doc_ids:
                waiter = self._waiters.get(doc_id)
                if waiter is not None and waiter["error"] is None:
                    waiter["error"] = f"Overleaf rejected the edit: {message}"
                    waiter["event"].set()
                self._drop(doc_id)

    def _drop(self, doc_id: str) -> None:
        """Drops a doc mirror and schedules authoritative re-join (_state held)."""
        self._docs.pop(doc_id, None)
        if self._cursor and self._cursor["doc_id"] == doc_id:
            self._cursor = None
        waiter = self._waiters.get(doc_id)
        if (
            waiter is not None
            and waiter["error"] is None
            and waiter["record"] is None
        ):
            waiter["error"] = (
                "the document re-synced before Overleaf confirmed the edit; "
                "re-read it to see whether the edit landed"
            )
            waiter["event"].set()
        self._resync.add(doc_id)
        self._resync_wake.set()

    def _notify_change(self) -> None:
        """Wakes long-poll waiters after a document, tree, or disconnect event."""
        with self._change_cond:
            self._change_seq += 1
            self._change_cond.notify_all()

    def wait_for_change(self, last_seq: int, timeout: float) -> int:
        """Blocks until the change counter advances past ``last_seq`` or close."""
        with self._change_cond:
            self._change_cond.wait_for(
                lambda: self._change_seq != last_seq or self._closed,
                timeout=timeout,
            )
            return self._change_seq

    @property
    def change_seq(self) -> int:
        with self._change_cond:
            return self._change_seq

    # ---------- file tree ----------

    def _on_filetree_event(self, name: str, args: list) -> None:
        """Updates the live file tree under ``_state`` and notifies waiters."""
        with self._state:
            try:
                delta = self._tree.apply_event(name, args)
            except (IndexError, KeyError, TypeError):
                return
            for doc_id, new_path in delta.renamed_docs.items():
                if doc_id in self._docs:
                    self._docs[doc_id].path = new_path
            for doc_id in delta.removed_doc_ids:
                self._docs.pop(doc_id, None)
                self._resync.discard(doc_id)
                if self._cursor and self._cursor["doc_id"] == doc_id:
                    self._cursor = None
            if delta.added_doc_ids:
                self._resync.update(delta.added_doc_ids)
                self._resync_wake.set()
        self._notify_change()

    def entries(self) -> list[dict]:
        """Returns defensive copies of all entries from the live file tree."""
        with self._state:
            return self._tree.entries()

    def is_doc(self, path: str) -> bool:
        with self._state:
            return self._tree.is_doc(path)

    def doc_id_for(self, path: str) -> str:
        with self._state:
            return self._tree.doc_id_for(path)

    # ---------- document access ----------

    def _join(self, doc_id: str) -> tuple[list[str], int, dict]:
        """Emits ``joinDoc`` and returns ``(lines, version, ranges)``."""
        ack = self._emit("joinDoc", [doc_id, {"encodeRanges": True}])
        if ack and ack[0]:
            raise EditorError(f"joinDoc error: {ack[0]}")
        lines = ack[1] if len(ack) > 1 else []
        version = ack[2] if len(ack) > 2 else 0
        ranges = ack[4] if len(ack) > 4 else (ack[3] if len(ack) > 3 else {})
        return lines, version, ranges if isinstance(ranges, dict) else {}

    def _ensure_joined_locked(self, doc_id: str, path: str) -> LiveDoc:
        """Ensures ``doc_id`` is mirrored (caller holds ``_doc_lock``)."""
        with self._state:
            existing = self._docs.get(doc_id)
            if existing is not None:
                return existing
            self._joining[doc_id] = []
        try:
            lines, version, _ = self._join(doc_id)
        except BaseException:
            with self._state:
                self._joining.pop(doc_id, None)
            raise
        cursor_payload: dict | None = None
        with self._state:
            buffered = self._joining.pop(doc_id, [])
            doc = LiveDoc(doc_id, path, lines, version)
            self._docs[doc_id] = doc
            for update in buffered:
                if self._docs.get(doc_id) is doc:
                    _, payload = self._apply_update(doc, update)
                    if payload is not None:
                        cursor_payload = payload
        if cursor_payload is not None:
            self._send_cursor_payload(cursor_payload)
        return doc

    def _doc(self, path: str) -> LiveDoc:
        """Returns the mirrored ``LiveDoc`` at ``path``, joining if needed."""
        doc_id = self.doc_id_for(path)
        with self._state:
            doc = self._docs.get(doc_id)
        if doc is not None:
            return doc
        with self._doc_lock:
            return self._ensure_joined_locked(doc_id, path)

    def doc_state(self, path: str) -> tuple[str, list[str], int]:
        """Returns ``(doc_id, lines, version)`` served from the live mirror."""
        doc = self._doc(path)
        with self._state:
            return doc.doc_id, doc.lines, doc.version

    def ranges_state(self, path: str) -> tuple[str, int, dict]:
        """Fetches fresh ``(text, version, ranges)`` without altering mirror."""
        doc_id = self.doc_id_for(path)
        with self._doc_lock:
            lines, version, ranges = self._join(doc_id)
        text = "\n".join(lines)
        converted: dict[str, list[dict]] = {}
        for key in ("changes", "comments"):
            raw_entries = ranges.get(key, [])
            raw_offsets = [
                int(entry.get("op", {}).get("p", 0)) for entry in raw_entries
            ]
            py_offsets = utf16_offsets_to_py(text, raw_offsets)
            converted[key] = [
                {
                    **entry,
                    "op": {**entry.get("op", {}), "p": py_pos},
                }
                for entry, py_pos in zip(raw_entries, py_offsets)
            ]
        return text, version, converted

    def note_read(self, path: str, version: int) -> None:
        """Records that the agent read ``path`` at ``version``."""
        doc_id = self.doc_id_for(path)
        with self._state:
            self._read_version[doc_id] = version

    def member_names(self) -> dict[str, str]:
        """Maps collaborator ``user_id`` -> display name from project metadata."""
        project = self.project or {}
        people = list(project.get("members", []))
        if project.get("owner"):
            people.append(project["owner"])
        names: dict[str, str] = {}
        for person in people:
            user_id = person.get("_id")
            if not user_id:
                continue
            names[user_id] = (
                display_name(person) or person.get("email") or user_id
            )
        return names

    # ---------- cursor / presence ----------

    def _set_cursor_locked(
        self, doc_id: str, head: int, tail: int | None = None
    ) -> dict | None:
        """Sets cursor/selection offsets under ``_state``; returns wire payload."""
        head = max(0, head)
        tail = head if tail is None else max(0, tail)
        self._cursor = {"doc_id": doc_id, "head": head, "tail": tail}
        return self._cursor_payload_locked()

    def _cursor_payload_locked(self) -> dict | None:
        """Builds presence payload for current cursor (``_state`` held)."""
        cursor = self._cursor
        doc = self._docs.get(cursor["doc_id"]) if cursor else None
        if doc is None or cursor is None:
            return None
        lines = doc.lines
        row, column = offset_to_rowcol(lines, cursor["head"])
        wire_column = py_index_to_utf16(lines[row], column)
        return {"row": row, "column": wire_column, "doc_id": cursor["doc_id"]}

    def _send_cursor_payload(self, payload: dict | None) -> None:
        """Broadcasts cursor position as Overleaf presence outside ``_state``."""
        if payload is None:
            return
        self._send_raw(
            "5:::"
            + wire_json(
                {
                    "name": "clientTracking.updatePosition",
                    "args": [payload],
                }
            )
        )

    def update_position(
        self, doc_id: str, row: int = 0, column: int = 0
    ) -> tuple[int, int]:
        """Moves the cursor to clamped ``(row, column)`` and broadcasts it."""
        with self._state:
            doc = self._docs.get(doc_id)
            if doc is None:
                self._cursor = {"doc_id": doc_id, "head": 0, "tail": 0}
                return 0, 0
            lines = doc.lines
            clamped_row = max(0, min(int(row), len(lines) - 1))
            clamped_col = max(0, min(int(column), len(lines[clamped_row])))
            payload = self._set_cursor_locked(
                doc_id, rowcol_to_offset(lines, clamped_row, clamped_col)
            )
        self._send_cursor_payload(payload)
        return clamped_row, clamped_col

    def _transform_cursor_locked(self, doc_id: str, ops: list[dict]) -> None:
        """Shifts cursor and selection anchor with incoming edits (_state held)."""
        cursor = self._cursor
        if not cursor or cursor["doc_id"] != doc_id:
            return
        cursor["head"] = transform_offset(cursor["head"], ops)
        cursor["tail"] = transform_offset(cursor["tail"], ops)

    def _require_cursor(self) -> tuple[dict, LiveDoc]:
        with self._state:
            cursor = self._cursor
            path = (
                self._tree.path_for(cursor["doc_id"])
                if cursor is not None
                else None
            )
        if cursor is None or path is None:
            raise EditorError(
                "no cursor set; call goto_file or goto_text first"
            )
        return cursor, self._doc(path)

    def focus(self, path: str, line: int = 1, column: int = 0) -> dict:
        """Moves the cursor to 1-indexed ``(line, column)``, clearing selection."""
        doc = self._doc(path)
        with self._state:
            lines = doc.lines
            clamped_row = max(0, min(int(line) - 1, len(lines) - 1))
            clamped_col = max(0, min(int(column), len(lines[clamped_row])))
            payload = self._set_cursor_locked(
                doc.doc_id, rowcol_to_offset(lines, clamped_row, clamped_col)
            )
            version = doc.version
        self._send_cursor_payload(payload)
        return {
            "path": path,
            "line": clamped_row + 1,
            "column": clamped_col,
            "version": version,
        }

    def goto_text(
        self, path: str, find: str, at: str = "after", nth: int = 1
    ) -> dict:
        """Moves the cursor before/after the ``nth`` occurrence of ``find``."""
        _validate_find(find)
        _validate_at(at)
        doc = self._doc(path)
        with self._state:
            index = find_nth_from(doc.text, find, nth, 0)
            if index < 0:
                raise EditorError(f"text not found in {path}: {find!r}")
            offset = index + (len(find) if at == "after" else 0)
            payload = self._set_cursor_locked(doc.doc_id, offset)
            row, column = offset_to_rowcol(doc.lines, offset)
            version = doc.version
        self._send_cursor_payload(payload)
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
        """Extends selection from the cursor to ``find``, searching forward.

        Args:
            find: Non-empty substring to extend the selection to.
            at: Place the far end ``'before'`` or ``'after'`` the match.
            nth: Which occurrence at/after the anchor (1-based).
            allow_backward: Allow selecting an earlier match before the cursor.
            max_chars: Optional maximum selection size in characters.

        Returns:
            Selection summary including ``start``, ``end``, and ``direction``.
        """
        _validate_find(find)
        _validate_at(at)
        _, doc = self._require_cursor()
        with self._state:
            cursor = self._live_cursor_locked(doc.doc_id)
            text, anchor = doc.text, cursor["tail"]
            index = find_nth_from(text, find, nth, anchor)
            if index < 0 and allow_backward:
                index = find_nth_from(text, find, nth, 0)
            if index < 0:
                scope = "in" if allow_backward else "at/after the cursor in"
                raise EditorError(
                    f"text not found {scope} {doc.path}: {find!r}"
                )

            head = max(0, index + (len(find) if at == "after" else 0))
            direction = "forward" if head >= anchor else "backward"
            if direction == "backward" and not allow_backward:
                raise EditorError(
                    f"select_to_text would select backward ({anchor - head} "
                    f"chars) to an earlier {find!r}; move the cursor before "
                    "the target, or pass allow_backward=True to force it"
                )
            lo, hi = sorted((anchor, head))
            if max_chars is not None and hi - lo > max_chars:
                raise EditorError(
                    f"selection of {hi - lo} chars exceeds max_chars={max_chars}"
                )
            cursor["head"] = head
            payload = self._cursor_payload_locked()
            result = {
                "path": doc.path,
                "selected_chars": hi - lo,
                "start": lo,
                "end": hi,
                "direction": direction,
                "version": doc.version,
            }
        self._send_cursor_payload(payload)
        return result

    # ---------- tracked changes ----------

    def list_changes(self, path: str, full: bool = False) -> dict:
        """Summarizes pending tracked changes and comment count on ``path``."""
        text, version, ranges = self.ranges_state(path)
        names = self.member_names()

        def summarize(change: dict) -> dict:
            op = change.get("op", {})
            kind, content = (
                ("insert", op["i"])
                if "i" in op
                else ("delete", op.get("d", ""))
            )
            metadata = change.get("metadata", {})
            entry: dict = {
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
        """Returns ``(version, op)`` of one of this account's pending changes."""
        _, version, ranges = self.ranges_state(path)
        change = next(
            (item for item in ranges["changes"] if item.get("id") == change_id),
            None,
        )
        if change is None:
            raise EditorError(f"no pending change {change_id!r} in {path}")
        if change.get("metadata", {}).get("user_id") != self.user_id:
            raise EditorError(
                f"change {change_id!r} is another collaborator's; reviewers "
                "can only withdraw or revise their own suggestions"
            )
        return version, change["op"]

    def _change_edit(self, path: str, change_id: str, make_ops) -> dict:
        """Submits an edit to our own change computed at Overleaf's version."""
        for _ in range(3):
            version, op = self._own_change(path, change_id)

            def build(
                doc: LiveDoc,
                expected_version: int = version,
                change_op: dict = op,
            ):
                if doc.version != expected_version:
                    raise _Moved()
                return make_ops(change_op), []

            try:
                return self._submit(path, build, base=None)
            except _Moved:
                time.sleep(0.2)
        raise EditorError("the document kept changing; retry shortly")

    def undo_change(
        self, path: str, change_id: str, expect_chars: int | None = None
    ) -> dict:
        """Withdraws one of this account's own pending tracked suggestions."""
        undone: dict = {}

        def make_ops(op: dict) -> list[dict]:
            payload = op.get("i", op.get("d", ""))
            if expect_chars is not None and len(payload) != expect_chars:
                raise EditorError(
                    f"refusing to undo {change_id!r}: its live range is "
                    f"{len(payload)} chars, not the expected {expect_chars} — "
                    "it likely merged with an adjacent change. Re-check "
                    "list_changes before undoing."
                )
            undone.update(
                undone="insert" if "i" in op else "delete",
                chars=len(payload),
                start=op["p"],
            )
            if "i" in op:
                return [{"p": op["p"], "d": payload}]
            return [{"p": op["p"], "i": payload}]

        result = self._change_edit(path, change_id, make_ops)
        return {**result, "change_id": change_id, **undone}

    def revise_change(
        self, path: str, change_id: str, new_text: str
    ) -> dict:
        """Rewrites one of this account's pending insertion suggestions."""
        position: dict = {}

        def make_ops(op: dict) -> list[dict]:
            if "i" not in op:
                raise EditorError(
                    f"revise_change edits insertion suggestions only; "
                    f"{change_id!r} is a deletion (use undo_change)"
                )
            position["p"] = op["p"]
            return _shift(diff_to_ops(op["i"], new_text), op["p"])

        result = self._change_edit(path, change_id, make_ops)
        live_id = (
            self._insertion_id(path, position["p"], new_text)
            if new_text
            else None
        )
        return {
            **result,
            "change_id": live_id,
            "previous_change_id": change_id,
            "new_length": len(new_text),
        }

    def _insertion_id(
        self, path: str, position: int, text: str
    ) -> str | None:
        """Returns the live id of our tracked insertion of ``text``."""
        _, _, ranges = self.ranges_state(path)
        mine = [
            change
            for change in ranges["changes"]
            if change.get("op", {}).get("i") == text
            and change.get("metadata", {}).get("user_id") == self.user_id
        ]
        exact = [change for change in mine if change["op"]["p"] == position]
        return (exact or mine or [{}])[0].get("id")

    # ---------- edits (always tracked changes, always minimal diffs) ----------

    def _live_cursor_locked(self, doc_id: str) -> dict:
        """Returns the live cursor for ``doc_id`` (``_state`` held)."""
        cursor = self._cursor
        if cursor is None or cursor["doc_id"] != doc_id:
            raise EditorError(
                "cursor was invalidated (the document re-synced or changed); "
                "re-anchor with goto_text or goto_file"
            )
        return cursor

    def insert_at_cursor(
        self, text: str, base_version: int | None = None
    ) -> dict:
        """Inserts text at the cursor; over a selection, replaces by word diff."""
        _, doc = self._require_cursor()

        def build(live_doc: LiveDoc):
            cursor = self._live_cursor_locked(live_doc.doc_id)
            lo, hi = clamp_span(
                cursor["head"], cursor["tail"], len(live_doc.text)
            )
            if hi > lo:
                ops = _shift(diff_to_ops(live_doc.text[lo:hi], text), lo)
            else:
                ops = [{"p": lo, "i": text}] if text else []
            return ops, _spans_before(ops)

        return self.submit_edit(doc.path, build, base_version=base_version)

    def delete_selection(self, base_version: int | None = None) -> dict:
        """Deletes the currently selected span as a tracked suggestion."""
        _, doc = self._require_cursor()

        def build(live_doc: LiveDoc):
            cursor = self._live_cursor_locked(live_doc.doc_id)
            lo, hi = clamp_span(
                cursor["head"], cursor["tail"], len(live_doc.text)
            )
            ops = [{"p": lo, "d": live_doc.text[lo:hi]}] if hi > lo else []
            return ops, _spans_before(ops)

        return self.submit_edit(doc.path, build, base_version=base_version)

    def delete_line_offset(
        self,
        first: int = 0,
        last: int = 0,
        base_version: int | None = None,
    ) -> dict:
        """Deletes whole lines relative to the cursor's line."""
        _, doc = self._require_cursor()

        def build(live_doc: LiveDoc):
            cursor = self._live_cursor_locked(live_doc.doc_id)
            lines = live_doc.lines
            lo_row, hi_row = self._offset_rows(cursor, lines, first, last)
            start = rowcol_to_offset(lines, lo_row, 0)
            if hi_row + 1 < len(lines):
                end = rowcol_to_offset(lines, hi_row + 1, 0)
            else:
                end = len(live_doc.text)
                start = max(0, start - 1)
            ops = (
                [{"p": start, "d": live_doc.text[start:end]}]
                if end > start
                else []
            )
            return ops, _spans_before(ops)

        return self.submit_edit(doc.path, build, base_version=base_version)

    def replace_line_offset(
        self,
        first: int = 0,
        last: int = 0,
        text: str = "",
        base_version: int | None = None,
    ) -> dict:
        """Replaces whole lines relative to the cursor's line by word diff."""
        _, doc = self._require_cursor()

        def build(live_doc: LiveDoc):
            cursor = self._live_cursor_locked(live_doc.doc_id)
            lines = live_doc.lines
            lo_row, hi_row = self._offset_rows(cursor, lines, first, last)
            start = rowcol_to_offset(lines, lo_row, 0)
            end = rowcol_to_offset(lines, hi_row, len(lines[hi_row]))
            ops = _shift(diff_to_ops(live_doc.text[start:end], text), start)
            return ops, _spans_before(ops)

        return self.submit_edit(doc.path, build, base_version=base_version)

    def replace_span(
        self,
        path: str,
        start: int,
        end: int,
        text: str,
        base_version: int | None = None,
    ) -> dict:
        """Replaces ``text[start:end]`` by word diff (internal callers)."""

        def build(live_doc: LiveDoc):
            lo, hi = clamp_span(start, end, len(live_doc.text))
            ops = _shift(diff_to_ops(live_doc.text[lo:hi], text), lo)
            return ops, _spans_before(ops)

        return self.submit_edit(path, build, base_version=base_version)

    def set_content(
        self, path: str, new_text: str, base_version: int | None = None
    ) -> dict:
        """Rewrites a document's full content as a minimal word-level diff."""

        def build(live_doc: LiveDoc):
            ops = diff_to_ops(live_doc.text, new_text)
            return ops, _spans_before(ops)

        result = self.submit_edit(path, build, base_version=base_version)
        if result.get("changed"):
            result["new_lines"] = new_text.count("\n") + 1
        return result

    def submit_edit(
        self,
        path: str,
        build: Callable[[LiveDoc], tuple[list[dict], list[tuple[int, int]]]],
        base_version: int | None = None,
    ) -> dict:
        """Runs ``build(doc)`` under ``_state`` and submits tracked ops."""
        return self._submit(path, build, base=base_version, use_read_base=True)

    def _base_locked(self, doc: LiveDoc, base_version: int | None) -> int:
        """Resolves base version under ``_state``: explicit, else last read."""
        if base_version is not None:
            return base_version
        return self._read_version.get(doc.doc_id, doc.version)

    @staticmethod
    def _offset_rows(
        cursor: dict, lines: list[str], first: int, last: int
    ) -> tuple[int, int]:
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
        *,
        use_read_base: bool = False,
    ) -> dict:
        """Builds, checks, sends, and confirms one tracked edit.

        ``build(doc)`` runs against the live mirror under ``_state`` and returns
        ``(ops, pre_edit_spans)``. If anyone else changed those spans after the
        base version, nothing is sent and a conflict dict is returned. Every
        sent update unconditionally carries ``meta.tc`` (hard review-mode
        invariant).
        """
        doc_id = self.doc_id_for(path)
        with self._doc_lock:
            doc = self._ensure_joined_locked(doc_id, path)
            with self._state:
                live = self._docs.get(doc_id)
                if live is None:
                    # Buffered replay dropped the doc right after join; retry.
                    doc = None
                else:
                    doc = live
            if doc is None:
                doc = self._ensure_joined_locked(doc_id, path)

            with self._state:
                if self._docs.get(doc_id) is not doc:
                    raise EditorError(
                        "the document re-synced before the edit could be "
                        "prepared; retry shortly"
                    )
                ops, spans = build(doc)
                if not ops:
                    return {
                        "path": path,
                        "changed": False,
                        "version": doc.version,
                    }
                resolved_base = (
                    self._base_locked(doc, base) if use_read_base else base
                )
                if resolved_base is not None:
                    try:
                        changed = doc.changed_since(resolved_base, spans)
                    except StaleBase:
                        return self._conflict(doc, [], resolved_base)
                    if changed:
                        return self._conflict(doc, changed, resolved_base)
                for op in ops:
                    if any(ord(char) > 0xFFFF for char in op.get("i", "")):
                        raise EditorError(
                            "Overleaf's legacy ShareJS endpoint cannot "
                            "preserve non-BMP characters such as emoji in "
                            "source edits. Remove or replace the character "
                            "before retrying."
                        )
                update = {
                    "doc": doc.doc_id,
                    "op": ops_to_utf16(doc.text, ops),
                    "v": doc.version,
                    "meta": {"tc": secrets.token_hex(9)},
                }
                doc.pending = ops
                waiter: dict = {
                    "event": threading.Event(),
                    "error": None,
                    "record": None,
                }
                self._waiters[doc.doc_id] = waiter
            try:
                ack = self._emit("applyOtUpdate", [doc.doc_id, update])
                if ack and ack[0]:
                    raise EditorError(f"applyOtUpdate error: {ack[0]}")
                if not waiter["event"].wait(_ECHO_TIMEOUT):
                    raise EditorError(
                        "Overleaf did not confirm the edit in time; the "
                        "document is re-syncing — re-read it to see whether "
                        "the edit landed"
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

    def _conflict(
        self, doc: LiveDoc, records: list[OpRecord], base: int
    ) -> dict:
        names = self.member_names()
        now = time.time()
        result: dict = {
            "path": doc.path,
            "changed": False,
            "conflict": True,
            "base_version": base,
            "version": doc.version,
            "hint": (
                "Re-read the affected text (read_file or search), then redo "
                "the edit against the current version."
            ),
        }
        if records:
            result["reason"] = (
                "someone changed this text after the version you read"
            )
            result["changed_by"] = [
                {
                    "by": names.get(record.user_id)
                    or (
                        "this account, another session"
                        if record.user_id == self.user_id
                        else "unknown"
                    ),
                    "version": record.version,
                    "ago_s": round(now - record.ts, 1),
                }
                for record in records[-5:]
            ]
        else:
            result["reason"] = (
                "base_version is too old to check; the document moved on"
            )
        return result


class _Moved(Exception):
    """Document moved between fetching a change and submitting an edit."""
