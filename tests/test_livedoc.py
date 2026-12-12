"""Unit tests for LiveDoc mirroring, compound ops, and conflict detection."""

import pytest

from overleaf_mcp.livedoc import LOG_SIZE
from overleaf_mcp.livedoc import LiveDoc
from overleaf_mcp.livedoc import StaleBase
from overleaf_mcp.textops import apply_text_ops
from overleaf_mcp.textops import diff_to_ops


def test_apply_multi_hunk_compound_op_with_length_change():
    # Regression: validating all deletes against pre-op text crashed when an
    # earlier hunk changed length before a later delete.
    doc = LiveDoc("d1", "main.tex", ["foo bar baz"], 1)
    ops = diff_to_ops("foo bar baz", "FOOOOO bar qux")
    record = doc.apply(ops, own=True, user_id="bot")
    assert doc.text == "FOOOOO bar qux"
    assert doc.version == 2
    assert record.version == 2
    assert record.own is True


def test_apply_invalid_second_hunk_does_not_partially_mutate_doc():
    doc = LiveDoc("d1", "main.tex", ["hello world"], 5)
    doc.pending = [{"p": 0, "i": "X"}]
    bad_ops = [{"p": 0, "i": "PRE "}, {"p": 10, "d": "WRONG"}]
    with pytest.raises(ValueError, match="delete does not match"):
        doc.apply(bad_ops, own=False, user_id="human")
    assert doc.text == "hello world"
    assert doc.version == 5
    assert doc.pending == [{"p": 0, "i": "X"}]
    assert len(doc.log) == 0


def test_remote_op_transforms_pending_edit_accurately():
    doc = LiveDoc("d1", "main.tex", ["alpha beta gamma"], 10)
    pending = diff_to_ops("alpha beta gamma", "alpha BETA gamma")
    doc.pending = pending

    # Human inserts prefix before our in-flight edit lands.
    remote = [{"p": 0, "i": "INTRO "}]
    doc.apply(remote, own=False, user_id="human")
    assert doc.text == "INTRO alpha beta gamma"

    # When Overleaf echoes our edit, applying transformed pending lands cleanly.
    doc.apply(doc.pending, own=True, user_id="bot")
    doc.pending = None
    assert doc.text == "INTRO alpha BETA gamma"
    assert doc.version == 12


def test_changed_since_ignores_own_and_unrelated_edits():
    doc = LiveDoc("d1", "main.tex", ["first paragraph\nsecond paragraph"], 1)
    doc.apply([{"p": 0, "i": "OUR "}], own=True, user_id="bot")  # v=2
    # Human edits second paragraph (offset 20..26 in current text).
    second_idx = doc.text.index("second")
    doc.apply(
        [{"p": second_idx, "d": "second"}, {"p": second_idx, "i": "SECOND"}],
        own=False,
        user_id="human",
    )  # v=3

    # Editing first paragraph (offsets 4..9) does not conflict with human's v=3.
    assert doc.changed_since(1, [(4, 9)]) == []
    # Editing second paragraph conflicts with human's v=3.
    hits = doc.changed_since(1, [(second_idx, second_idx + 6)])
    assert [record.version for record in hits] == [3]
    # Base >= current version never conflicts.
    assert doc.changed_since(3, [(second_idx, second_idx + 6)]) == []


def test_changed_since_shifts_earlier_op_in_same_compound_record():
    # Regression: a compound remote op where op1 shifts text before op0 must
    # transform op0's touched span past op1 as well as later records.
    doc = LiveDoc("d1", "main.tex", ["0123456789abcdefghij"], 1)
    compound = [{"p": 14, "d": "efg"}, {"p": 0, "i": "XXXXXXXXXX"}]
    doc.apply(compound, own=False, user_id="human")
    assert doc.text == "XXXXXXXXXX0123456789abcdhij"
    seam = doc.text.index("dh") + 1  # Position 24 where "efg" was deleted.

    # Span across the actual shifted deletion site MUST report conflict.
    hits = doc.changed_since(1, [(seam - 1, seam + 1)])
    assert len(hits) == 1
    assert hits[0].version == 2
    # Old unshifted site [13, 15] must NOT trigger a false conflict.
    assert doc.changed_since(1, [(13, 15)]) == []


def test_changed_since_delete_point_retains_contact_after_own_insert():
    doc = LiveDoc("d1", "main.tex", ["abcDEFghi"], 1)
    # Human deletes "DEF" at index 3.
    doc.apply([{"p": 3, "d": "DEF"}], own=False, user_id="human")  # v=2
    # Our own op inserts "123" directly at index 3.
    doc.apply([{"p": 3, "i": "123"}], own=True, user_id="bot")  # v=3
    assert doc.text == "abc123ghi"

    # Both left side [1, 3] ("bc") and right side [6, 8] ("gh") touch the seam
    # where the human deleted "DEF".
    assert [r.version for r in doc.changed_since(1, [(1, 3)])] == [2]
    assert [r.version for r in doc.changed_since(1, [(6, 8)])] == [2]


def test_changed_since_raises_stale_base_before_joined_or_log_eviction():
    doc = LiveDoc("d1", "main.tex", ["x"], 10)
    doc.apply([{"p": 1, "i": "y"}], own=False, user_id="human")  # v=11
    with pytest.raises(StaleBase):
        doc.changed_since(9, [(0, 1)])

    # Fill beyond LOG_SIZE so version 11 is evicted.
    for _ in range(LOG_SIZE + 5):
        doc.apply([{"p": 0, "i": "a"}], own=True, user_id="bot")
    with pytest.raises(StaleBase):
        doc.changed_since(10, [(0, 1)])


def test_changed_since_ignores_comment_only_remote_ops():
    doc = LiveDoc("d1", "main.tex", ["hello world"], 1)
    doc.apply(
        [{"p": 0, "c": "hello", "t": "thread-1"}], own=False, user_id="human"
    )
    assert doc.changed_since(1, [(0, 5)]) == []


def test_apply_text_ops_matches_livedoc_lines():
    doc = LiveDoc("d1", "main.tex", ["a", "b"], 0)
    ops = diff_to_ops("a\nb", "a\nmiddle\nb")
    doc.apply(ops, own=True)
    assert doc.lines == ["a", "middle", "b"]
    assert apply_text_ops("a\nb", ops, strict=True) == doc.text
