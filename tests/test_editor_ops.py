"""Unit tests for the pure OT/cursor/diff helpers in overleaf_mcp.editor.

These functions carry the correctness-critical logic (anchoring the cursor
through concurrent edits, turning a rewrite into a minimal op) and have no I/O,
so they are the natural regression surface. Reference for contributors: keep
these green, and add a case here when you touch the ops layer.
"""

import json
import random

import pytest

from overleaf_mcp.editor import EditorError
from overleaf_mcp.editor import OverleafEditor
from overleaf_mcp.socketio import decode_legacy_payload
from overleaf_mcp.socketio import wire_json
from overleaf_mcp.textops import apply_text_ops
from overleaf_mcp.textops import clamp_span
from overleaf_mcp.textops import diff_to_ops
from overleaf_mcp.textops import find_nth
from overleaf_mcp.textops import find_nth_from
from overleaf_mcp.textops import offset_to_rowcol
from overleaf_mcp.textops import ops_from_utf16
from overleaf_mcp.textops import ops_to_utf16
from overleaf_mcp.textops import py_index_to_utf16
from overleaf_mcp.textops import rowcol_to_offset
from overleaf_mcp.textops import transform_offset
from overleaf_mcp.textops import utf16_index_to_py
from overleaf_mcp.textops import utf16_length

# ---------- Unicode wire protocol and ShareJS coordinates ----------

def test_wire_json_emits_real_utf8_characters():
    value = {"op": [{"p": 0, "i": "café 😀"}]}
    payload = wire_json(value)
    assert "café 😀" in payload
    assert "\\ud83d" not in payload
    assert json.loads(payload) == value


def test_legacy_socketio_payload_decodes_nested_unicode():
    legacy_quote = "“".encode("utf-8").decode("latin-1")
    legacy_emoji = "😀".encode("utf-8").decode("latin-1")
    payload = {"args": [[f"{legacy_quote}text", legacy_emoji]], "plain": "café"}
    assert decode_legacy_payload(payload) == {
        "args": [["“text", "😀"]],
        "plain": "café",
    }


def test_utf16_coordinate_conversion_for_astral_text():
    text = "A😀B"
    assert len(text) == 3
    assert utf16_length(text) == 4
    assert py_index_to_utf16(text, 2) == 3
    assert utf16_index_to_py(text, 3) == 2
    with pytest.raises(ValueError, match="splits a surrogate pair"):
        utf16_index_to_py(text, 2)


def test_sharejs_op_conversion_round_trip():
    text = "A😀B"
    local = [{"p": 2, "i": "X"}]
    wire = ops_to_utf16(text, local)
    assert wire == [{"p": 3, "i": "X"}]
    assert ops_from_utf16(text, wire) == local


def test_compound_ops_convert_against_evolving_text():
    text = "A😀B"
    local = [{"p": 1, "d": "😀"}, {"p": 1, "i": "🙂"}]
    assert ops_to_utf16(text, local) == [
        {"p": 1, "d": "😀"},
        {"p": 1, "i": "🙂"},
    ]


def test_editor_rejects_non_bmp_insertion_before_transport():
    editor = OverleafEditor.__new__(OverleafEditor)
    with pytest.raises(EditorError, match="cannot preserve non-BMP"):
        editor.apply_op("doc", [{"p": 0, "i": "😀"}], 1)


# ---------- _find_insertion_id (Issue 12: revise_change returned a stale id) ----

def _editor_with_ranges(ranges):
    ed = OverleafEditor.__new__(OverleafEditor)
    ed.doc_state = lambda path, with_ranges=False: (
        None, ["x" * 1000], None, ranges
    )
    return ed


def test_find_insertion_id_prefers_position_and_text():
    ed = _editor_with_ranges({"changes": [
        {"id": "AAA", "op": {"p": 10, "i": "same"}},
        {"id": "BBB", "op": {"p": 40, "i": "same"}},
    ]})
    assert ed._find_insertion_id("f.tex", 40, "same") == "BBB"


def test_find_insertion_id_falls_back_to_text():
    ed = _editor_with_ranges({"changes": [{"id": "AAA", "op": {"p": 12, "i": "hello"}}]})
    assert ed._find_insertion_id("f.tex", 999, "hello") == "AAA"  # position drifted


def test_find_insertion_id_none_when_absent():
    ed = _editor_with_ranges({"changes": [{"id": "AAA", "op": {"p": 1, "i": "x"}}]})
    assert ed._find_insertion_id("f.tex", 1, "nope") is None


# ---------- list_changes attributes suggestions to collaborator names ----------

def test_list_changes_resolves_author_names():
    ed = OverleafEditor.__new__(OverleafEditor)
    ed.project = {
        "members": [{"_id": "u1", "first_name": "Ada", "last_name": "L"}],
        "owner": {"_id": "u2", "first_name": "Bob", "last_name": "K"},
    }
    ranges = {"changes": [
        {"id": "c1", "op": {"p": 0, "i": "hi"}, "metadata": {"user_id": "u2"}},
        {"id": "c2", "op": {"p": 5, "d": "x"}, "metadata": {"user_id": "u1"}},
        {"id": "c3", "op": {"p": 1, "i": "y"}, "metadata": {"user_id": "stranger"}},
    ]}
    ed.doc_state = lambda path, with_ranges=False: ("d", ["line one two"], 3, ranges)
    by_id = {c["id"]: c for c in ed.list_changes("f.tex")["changes"]}
    assert by_id["c1"]["author"] == "Bob K"           # owner
    assert by_id["c2"]["author"] == "Ada L"           # member
    assert by_id["c3"]["author"] is None              # unknown user -> None, not a crash


# ---------- apply_text_ops ----------

def test_apply_text_ops_insert_then_delete():
    assert apply_text_ops("hello", [{"p": 5, "i": " world"}]) == "hello world"
    assert apply_text_ops("hello world", [{"p": 5, "d": " world"}]) == "hello"


def test_apply_text_ops_compound_left_to_right():
    # Ops apply in order; each position indexes the doc as it stands then.
    ops = [{"p": 0, "d": "ab"}, {"p": 0, "i": "XY"}]
    assert apply_text_ops("abcd", ops) == "XYcd"


# ---------- transform_offset (the anchoring invariant) ----------

@pytest.mark.parametrize("offset,op,expected", [
    (10, {"p": 5, "i": "abc"}, 13),    # insert strictly before -> shift right
    (10, {"p": 10, "i": "abc"}, 13),   # insert at the cursor -> shift right
    (10, {"p": 11, "i": "abc"}, 10),   # insert after -> unaffected
    (10, {"p": 2, "d": "abc"}, 7),     # delete fully before -> shift left
    (10, {"p": 8, "d": "abc"}, 8),     # delete straddling -> clamp to delete start
    (10, {"p": 12, "d": "abc"}, 10),   # delete after -> unaffected
])
def test_transform_offset_single(offset, op, expected):
    assert transform_offset(offset, [op]) == expected


def test_transform_offset_matches_real_edit():
    # Anchoring a caret to a word survives an unrelated insert above it.
    text = "line one\nCARET here\n"
    caret = text.index("CARET")
    op = {"p": 0, "i": "NEW FIRST LINE\n"}
    moved = transform_offset(caret, [op])
    assert apply_text_ops(text, [op])[moved:moved + 5] == "CARET"


# ---------- offset <-> (row, col) round trip ----------

@pytest.mark.parametrize("lines", [
    ["abc", "de", "", "fghi"],
    ["single"],
    ["", ""],
])
def test_offset_rowcol_roundtrip(lines):
    text = "\n".join(lines)
    for offset in range(len(text) + 1):
        row, col = offset_to_rowcol(lines, offset)
        assert rowcol_to_offset(lines, row, col) == offset


# ---------- find_nth ----------

def test_find_nth():
    text = "a.b.a.b"
    assert find_nth(text, "a", 1) == 0
    assert find_nth(text, "a", 2) == 4
    assert find_nth(text, "a", 3) == -1
    assert find_nth(text, "x", 1) == -1
    assert find_nth(text, "a", 0) == 0  # clamped to nth>=1


def test_find_nth_from_searches_forward():
    # Regression for the select_to_text backward-selection bug: a match must be
    # found at/after the cursor, never an earlier global occurrence.
    text = "END ... cursor ... END ... END"
    cursor = text.index("cursor")
    # First END is BEFORE the cursor; forward search must skip it.
    assert find_nth_from(text, "END", 1, cursor) == text.index("END", cursor)
    assert find_nth_from(text, "END", 1, cursor) > cursor
    # nth counts occurrences at/after start.
    first_after = text.index("END", cursor)
    assert find_nth_from(text, "END", 2, cursor) == text.index("END", first_after + 1)
    # No occurrence at/after start -> -1 (even though one exists earlier).
    assert find_nth_from(text, "END", 1, len(text)) == -1
    assert find_nth_from("END nothing-after", "END", 1, 5) == -1


def test_find_nth_from_start_zero_matches_find_nth():
    text = "a.b.a.b"
    for nth in (1, 2, 3):
        assert find_nth_from(text, "a", nth, 0) == find_nth(text, "a", nth)


# ---------- clamp_span ----------

def test_clamp_span_orders_and_bounds():
    assert clamp_span(5, 2, 10) == (2, 5)
    assert clamp_span(-3, 20, 10) == (0, 10)
    assert clamp_span(4, 4, 10) == (4, 4)


# ---------- diff_to_ops (rewrite -> minimal op) ----------

@pytest.mark.parametrize("old,new", [
    ("hello world", "hello brave world"),   # insert
    ("hello world", "hello"),               # delete
    ("the quick brown fox", "the slow red fox"),  # replaces
    ("", "fresh"),                          # from empty
    ("gone", ""),                           # to empty
    ("same", "same"),                       # no change -> no ops
])
def test_diff_to_ops_roundtrip(old, new):
    ops = diff_to_ops(old, new)
    assert apply_text_ops(old, ops) == new
    if old == new:
        assert ops == []


def test_diff_to_ops_fuzz_roundtrip():
    rng = random.Random(1234)  # seeded: deterministic
    alphabet = "abc \n"
    for _ in range(500):
        old = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        new = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        assert apply_text_ops(old, diff_to_ops(old, new)) == new
