"""Tests for OverleafEditor: tracked changes, OT echo, conflicts, and file tree."""

import threading
import time

import pytest

from overleaf_mcp.config import Config
from overleaf_mcp.editor import EditorError
from overleaf_mcp.editor import OverleafEditor
from overleaf_mcp.session import AuthError
from overleaf_mcp.textops import apply_text_ops
from overleaf_mcp.textops import ops_from_utf16


def _dummy_config(tmp_path) -> Config:
    return Config(
        base_url="https://www.overleaf.com",
        email="",
        password="",
        project_id="proj-1",
        agent_id="bot",
        config_dir=tmp_path / "cfg",
        state_dir=tmp_path / "state",
        storage_state=tmp_path / "state" / "auth" / "storage_state.json",
    )


class _FakeEditor(OverleafEditor):
    """OverleafEditor backed by an in-memory simulated Overleaf server."""

    def __init__(self, tmp_path, docs: dict[str, str], *, read_versions=None):
        super().__init__(
            session=None,
            cfg=_dummy_config(tmp_path),
            project_id="proj-1",
            read_versions=read_versions,
        )
        self.user_id = "bot-uid"
        self.server_docs: dict[str, dict] = {}
        self.sent_updates: list[dict] = []
        self.sent_raw: list[str] = []
        self.on_before_echo = None  # Optional hook(doc_id, update) before echo.
        self.join_calls: list[str] = []

        root_docs = []
        for idx, (path, text) in enumerate(docs.items(), start=1):
            doc_id = f"doc-{idx}"
            self.server_docs[doc_id] = {
                "text": text,
                "version": 1,
                "ranges": {"changes": [], "comments": []},
            }
            root_docs.append({"_id": doc_id, "name": path})
        self.project = {
            "owner": {"_id": "owner-uid", "first_name": "Ada", "last_name": "L"},
            "members": [
                {"_id": "bot-uid", "first_name": "Bot", "last_name": "One"}
            ],
            "rootFolder": [{"_id": "ROOT", "docs": root_docs, "fileRefs": [], "folders": []}],
        }
        self._tree.index(self.project)

    def _send_raw(self, frame: str) -> None:
        self.sent_raw.append(frame)

    def _emit(self, name: str, args: list, timeout: float = 20.0):
        if name == "joinDoc":
            doc_id = args[0]
            self.join_calls.append(doc_id)
            state = self.server_docs[doc_id]
            return [None, state["text"].split("\n"), state["version"], [], state["ranges"]]
        if name == "applyOtUpdate":
            doc_id, update = args
            self.sent_updates.append(update)
            state = self.server_docs[doc_id]

            def deliver():
                if self.on_before_echo is not None:
                    self.on_before_echo(doc_id, update)
                # Apply update on simulated server and echo {v, doc} without op.
                local_ops = ops_from_utf16(state["text"], update["op"])
                state["text"] = apply_text_ops(state["text"], local_ops, strict=True)
                echo_v = state["version"]
                state["version"] += 1
                self._on_ot_update({"doc": doc_id, "v": echo_v})

            threading.Thread(target=deliver, daemon=True).start()
            return [None]
        raise AssertionError(f"unexpected emit {name}")

    def push_remote_edit(self, path: str, ops: list[dict], user_id: str = "owner-uid"):
        doc_id = self.doc_id_for(path)
        state = self.server_docs[doc_id]
        state["text"] = apply_text_ops(state["text"], ops, strict=True)
        v = state["version"]
        state["version"] += 1
        self._on_ot_update(
            {"doc": doc_id, "v": v, "op": ops, "meta": {"user_id": user_id}}
        )


# ---------- core editing & tracked-change invariants ----------


def test_multi_hunk_edit_succeeds_and_attaches_tracked_change_meta(tmp_path):
    # Regression for Bug #1: multi-hunk edit where hunk 1 changes length before
    # hunk 2 deletes must apply cleanly on echo without stalling for 20s.
    ed = _FakeEditor(tmp_path, {"main.tex": "foo bar baz"})
    result = ed.set_content("main.tex", "FOOOOO bar qux")

    assert result["changed"] is True
    assert result["applied_as"] == "tracked_suggestion"
    assert result["pending_owner_acceptance"] is True
    assert result["version"] == 2
    assert len(ed.sent_updates) == 1
    assert "tc" in ed.sent_updates[0]["meta"]
    _, lines, version = ed.doc_state("main.tex")
    assert lines == ["FOOOOO bar qux"]
    assert version == 2


def test_every_cursor_edit_attaches_meta_tc(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "line1\nalpha beta gamma\nline3"})
    ed.goto_text("main.tex", "alpha ", at="after")
    ed.select_to_text(" gamma", at="before")
    res1 = ed.insert_at_cursor("BETA")
    assert res1["changed"] is True
    assert ed.doc_state("main.tex")[1] == ["line1", "alpha BETA gamma", "line3"]

    ed.goto_text("main.tex", "BETA", at="before")
    ed.select_to_text("BETA", at="after")
    res2 = ed.delete_selection()
    assert res2["changed"] is True

    ed.focus("main.tex", line=3, column=0)
    res3 = ed.replace_line_offset(0, 0, "LINE THREE")
    assert res3["changed"] is True

    ed.focus("main.tex", line=3, column=0)
    res4 = ed.delete_line_offset(0, 0)
    assert res4["changed"] is True

    assert len(ed.sent_updates) == 4
    assert all("tc" in update["meta"] for update in ed.sent_updates)


def test_non_bmp_insertion_rejected_before_transport(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "hello"})
    ed.goto_text("main.tex", "hello", at="after")
    with pytest.raises(EditorError, match="cannot preserve non-BMP"):
        ed.insert_at_cursor(" 😀")
    assert ed.sent_updates == []


def test_concurrent_remote_edit_during_inflight_converges(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "alpha beta gamma"})

    def inject_remote(doc_id, update):
        # Human inserts "PREFIX " at 0 right before our echo arrives.
        state = ed.server_docs[doc_id]
        state["text"] = "PREFIX " + state["text"]
        v = state["version"]
        state["version"] += 1
        ed._on_ot_update(
            {
                "doc": doc_id,
                "v": v,
                "op": [{"p": 0, "i": "PREFIX "}],
                "meta": {"user_id": "owner-uid"},
            }
        )
        # Server shifts our update past "PREFIX " too.
        update["op"] = [{**op, "p": op["p"] + len("PREFIX ")} for op in update["op"]]

    ed.on_before_echo = inject_remote
    ed.goto_text("main.tex", "beta", at="before")
    ed.select_to_text("beta", at="after")
    result = ed.insert_at_cursor("BETA")

    assert result["changed"] is True
    assert result["version"] == 3
    assert ed.doc_state("main.tex")[1] == ["PREFIX alpha BETA gamma"]


def test_drop_wakes_active_waiter_immediately(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "hello world"})
    ed._doc("main.tex")

    def trigger_version_gap(doc_id, _update):
        # Version gap triggers _drop while _submit is waiting.
        ed._on_ot_update({"doc": doc_id, "v": 99, "op": [{"p": 0, "i": "x"}]})

    def slow_emit(name, args, timeout=20.0):
        if name == "applyOtUpdate":
            threading.Thread(
                target=trigger_version_gap, args=(args[0], args[1]), daemon=True
            ).start()
            return [None]
        return _FakeEditor._emit(ed, name, args, timeout)

    ed._emit = slow_emit
    start = time.monotonic()
    with pytest.raises(EditorError, match="re-synced"):
        ed.set_content("main.tex", "hello there")
    assert time.monotonic() - start < 2.0


def test_submit_rejoins_if_doc_dropped_before_doc_lock(tmp_path):
    # Regression for Bug #3: dropping a doc must never cause _submit to operate
    # on a detached LiveDoc.
    ed = _FakeEditor(tmp_path, {"main.tex": "hello world"})
    ed._doc("main.tex")
    with ed._state:
        ed._docs.pop(ed.doc_id_for("main.tex"))

    result = ed.set_content("main.tex", "hello earth")
    assert result["changed"] is True
    assert len(ed.join_calls) == 2
    assert ed.doc_state("main.tex")[1] == ["hello earth"]


def test_conflict_detection_and_reconnect_read_version_persistence(tmp_path):
    shared_reads: dict[str, int] = {}
    ed = _FakeEditor(
        tmp_path,
        {"main.tex": "para one\npara two"},
        read_versions=shared_reads,
    )
    _, _, v1 = ed.doc_state("main.tex")
    ed.note_read("main.tex", v1)

    # Human edits para one.
    ed.push_remote_edit("main.tex", [{"p": 5, "d": "one"}, {"p": 5, "i": "ONE"}])

    # Editing para two is unaffected and succeeds.
    ed.goto_text("main.tex", "two", at="before")
    ed.select_to_text("two", at="after")
    ok = ed.insert_at_cursor("TWO")
    assert ok["changed"] is True

    # Rewriting para one with stale content conflicts and sends nothing.
    sent_before = len(ed.sent_updates)
    conflict = ed.set_content("main.tex", "para 1\npara TWO")
    assert conflict["changed"] is False
    assert conflict["conflict"] is True
    assert conflict["changed_by"][0]["by"] == "Ada L"
    assert len(ed.sent_updates) == sent_before

    # Simulate reconnect with a brand-new editor sharing read_versions; the
    # server moved ahead while disconnected, so joined_version > read_version ->
    # StaleBase conflict rather than silent overwrite.
    ed2 = _FakeEditor(
        tmp_path,
        {"main.tex": "para ONE\npara TWO"},
        read_versions=shared_reads,
    )
    ed2.server_docs["doc-1"]["version"] = 10
    conflict2 = ed2.set_content("main.tex", "para OLD\npara TWO")
    assert conflict2["conflict"] is True
    assert "too old" in conflict2["reason"]


# ---------- cursor anchoring & guards ----------


def test_select_to_text_forward_guard_max_chars_and_validation(tmp_path):
    text = "\\end{proof}\nstart\nmiddle\n\\end{proof}\n"
    ed = _FakeEditor(tmp_path, {"main.tex": text})

    with pytest.raises(ValueError, match="non-empty|must not be empty"):
        ed.goto_text("main.tex", "")
    with pytest.raises(ValueError, match="'before' or 'after'"):
        ed.goto_text("main.tex", "start", at="end")

    ed.goto_text("main.tex", "start", at="before")
    sel = ed.select_to_text("\\end{proof}", at="after")
    assert sel["direction"] == "forward"
    assert sel["start"] == text.index("start")
    assert sel["end"] == text.rindex("\\end{proof}") + len("\\end{proof}")

    with pytest.raises(EditorError, match="exceeds max_chars"):
        ed.select_to_text("\\end{proof}", at="after", max_chars=5)

    # Cursor at end cannot silently jump backward to an earlier occurrence.
    ed.goto_text("main.tex", "middle", at="after")
    with pytest.raises(EditorError, match="at/after the cursor"):
        ed.select_to_text("start")
    backward = ed.select_to_text("start", at="before", allow_backward=True)
    assert backward["direction"] == "backward"


def test_cursor_invalidated_when_doc_drops(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "hello world"})
    ed.goto_text("main.tex", "hello", at="after")
    with ed._state:
        ed._drop(ed.doc_id_for("main.tex"))
    with pytest.raises(EditorError, match="no cursor set"):
        ed.insert_at_cursor("!")


# ---------- tracked changes: list, undo, revise ----------


def test_list_undo_and_revise_changes(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "hello NEW world"})
    ed.server_docs["doc-1"]["ranges"] = {
        "changes": [
            {
                "id": "c-mine",
                "op": {"p": 6, "i": "NEW"},
                "metadata": {"user_id": "bot-uid", "ts": 100},
            },
            {
                "id": "c-other",
                "op": {"p": 0, "d": "x"},
                "metadata": {"user_id": "owner-uid", "ts": 99},
            },
        ],
        "comments": [],
    }
    listed = ed.list_changes("main.tex", full=True)
    assert listed["change_count"] == 2
    by_id = {c["id"]: c for c in listed["changes"]}
    assert by_id["c-mine"]["mine"] is True
    assert by_id["c-mine"]["author"] == "Bot One"
    assert by_id["c-other"]["author"] == "Ada L"

    # Cannot undo another collaborator's suggestion.
    with pytest.raises(EditorError, match="another collaborator"):
        ed.undo_change("main.tex", "c-other")

    # expect_chars guards against merged tracked ranges.
    with pytest.raises(EditorError, match="likely merged"):
        ed.undo_change("main.tex", "c-mine", expect_chars=1)

    # Undo our own insertion deletes exactly the inserted text.
    undone = ed.undo_change("main.tex", "c-mine", expect_chars=3)
    assert undone["undone"] == "insert"
    assert ed.doc_state("main.tex")[1] == ["hello  world"]

    # revise_change refuses deletion suggestions.
    ed.server_docs["doc-1"]["ranges"]["changes"] = [
        {
            "id": "c-del",
            "op": {"p": 0, "d": "old"},
            "metadata": {"user_id": "bot-uid"},
        }
    ]
    with pytest.raises(EditorError, match="insertion suggestions only"):
        ed.revise_change("main.tex", "c-del", "new")

    # Undo a deletion restores the deleted text as a tracked insertion.
    restored = ed.undo_change("main.tex", "c-del", expect_chars=3)
    assert restored["undone"] == "delete"
    assert ed.doc_state("main.tex")[1][0].startswith("old")

    # Revise an insertion sends only the word diff and returns the live id.
    ed.server_docs["doc-1"]["text"] = "hello fast fox"
    ed._docs["doc-1"].text = "hello fast fox"
    ed.server_docs["doc-1"]["ranges"]["changes"] = [
        {
            "id": "c-old",
            "op": {"p": 6, "i": "fast fox"},
            "metadata": {"user_id": "bot-uid"},
        }
    ]

    orig_ranges_state = ed.ranges_state
    call_count = 0

    def ranges_after_revise(path: str):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return orig_ranges_state(path)
        return (
            ed.server_docs["doc-1"]["text"],
            ed.server_docs["doc-1"]["version"],
            {
                "changes": [
                    {
                        "id": "c-live-new",
                        "op": {"p": 6, "i": "quick fox"},
                        "metadata": {"user_id": "bot-uid"},
                    }
                ],
                "comments": [],
            },
        )

    ed.ranges_state = ranges_after_revise
    revised = ed.revise_change("main.tex", "c-old", "quick fox")
    assert revised["changed"] is True
    assert revised["previous_change_id"] == "c-old"
    assert revised["change_id"] == "c-live-new"
    assert ed.doc_state("main.tex")[1] == ["hello quick fox"]


def test_join_buffers_and_replays_racing_broadcasts(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "hello"})

    def join_with_race(name: str, args: list, timeout: float = 20.0):
        if name == "joinDoc":
            doc_id = args[0]
            # Simulate an already-applied v=0 broadcast (ignored) and a racing
            # v=1 broadcast arriving while joinDoc is still in flight.
            ed._on_ot_update(
                {"doc": doc_id, "v": 0, "op": [{"p": 0, "i": "STALE"}]}
            )
            ed._on_ot_update(
                {
                    "doc": doc_id,
                    "v": 1,
                    "op": [{"p": 5, "i": " world"}],
                    "meta": {"user_id": "owner-uid"},
                }
            )
            return [None, ["hello"], 1, [], {"changes": [], "comments": []}]
        return _FakeEditor._emit(ed, name, args, timeout)

    ed._emit = join_with_race
    _, lines, version = ed.doc_state("main.tex")
    assert lines == ["hello world"]
    assert version == 2


def test_delete_line_offset_on_last_and_single_line(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "first\nsecond"})
    ed.focus("main.tex", line=2, column=0)
    res = ed.delete_line_offset(0, 0)
    assert res["changed"] is True
    assert ed.doc_state("main.tex")[1] == ["first"]

    ed.focus("main.tex", line=1, column=0)
    res2 = ed.delete_line_offset(0, 0)
    assert res2["changed"] is True
    assert ed.doc_state("main.tex")[1] == [""]


# ---------- file tree events & folder deletion ----------


def test_filetree_events_keep_maps_consistent_and_delete_folders_recursively(
    tmp_path,
):
    ed = _FakeEditor(tmp_path, {"main.tex": "root"})
    ed._on_filetree_event("reciveNewFolder", ["ROOT", {"_id": "F1", "name": "sec"}])
    ed._on_filetree_event(
        "reciveNewFolder", ["F1", {"_id": "F2", "name": "sub"}]
    )
    ed._on_filetree_event(
        "reciveNewDoc", ["F2", {"_id": "D_SUB", "name": "intro.tex"}]
    )
    ed._on_filetree_event(
        "reciveNewFile", ["F2", {"_id": "B_SUB", "name": "fig.png", "size": 99}]
    )
    assert ed.is_doc("sec/sub/intro.tex")
    assert "D_SUB" in ed._resync

    # Rename parent folder moves descendants and updates LiveDoc.path.
    ed.server_docs["D_SUB"] = {
        "text": "hi",
        "version": 1,
        "ranges": {"changes": [], "comments": []},
    }
    ed._doc("sec/sub/intro.tex")
    ed.goto_text("sec/sub/intro.tex", "hi")
    ed._on_filetree_event("reciveEntityRename", ["F1", "sections"])
    assert ed.is_doc("sections/sub/intro.tex")
    assert not ed.is_doc("sec/sub/intro.tex")
    assert ed._docs["D_SUB"].path == "sections/sub/intro.tex"

    # Regression for Bug #7: deleting folder removes folder, subfolders,
    # child docs, binary files, LiveDoc mirrors, and invalidates cursor.
    ed._on_filetree_event("removeEntity", ["F1"])
    paths = [e["path"] for e in ed.entries()]
    assert paths == ["main.tex"]
    assert not ed.is_doc("sections/sub/intro.tex")
    assert "D_SUB" not in ed._docs
    assert ed._cursor is None


# ---------- connection rejection & disconnect wakeup ----------


def test_connection_rejected_fails_connect_immediately(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "x"})
    ed.session = type("_S", (), {"user_id": lambda self: "u"})()
    ed._open = lambda _pid: ed._on_event("connectionRejected", ["expired"])
    with pytest.raises(AuthError, match="expired"):
        ed.connect(timeout=5.0)


def test_disconnect_wakes_wait_for_change(tmp_path):
    ed = _FakeEditor(tmp_path, {"main.tex": "x"})
    seq = ed.change_seq
    threading.Timer(0.05, ed.close).start()
    start = time.monotonic()
    ed.wait_for_change(seq, timeout=5.0)
    assert time.monotonic() - start < 2.0
    assert ed._closed is True
