"""Unit and property tests for pure text, UTF-16, diff, and OT helpers."""

import random

import pytest

from overleaf_mcp.textops import apply_text_ops
from overleaf_mcp.textops import clamp_span
from overleaf_mcp.textops import clip
from overleaf_mcp.textops import diff_to_ops
from overleaf_mcp.textops import find_nth_from
from overleaf_mcp.textops import is_bmp
from overleaf_mcp.textops import line_number
from overleaf_mcp.textops import offset_to_rowcol
from overleaf_mcp.textops import ops_from_utf16
from overleaf_mcp.textops import ops_to_utf16
from overleaf_mcp.textops import py_index_to_utf16
from overleaf_mcp.textops import rowcol_to_offset
from overleaf_mcp.textops import transform_offset
from overleaf_mcp.textops import transform_ops
from overleaf_mcp.textops import utf16_index_to_py
from overleaf_mcp.textops import utf16_length
from overleaf_mcp.textops import utf16_offsets_to_py

# ---------- UTF-16 <-> Python code-point boundaries ----------


def test_is_bmp_and_utf16_length():
    assert is_bmp("") is True
    assert is_bmp("ascii") is True
    assert is_bmp("café “quote” 中文") is True
    assert is_bmp("A😀B") is False
    assert utf16_length("café 中文") == 7
    assert utf16_length("A😀B🚀") == 6


def test_utf16_coordinate_conversion_and_validation():
    text = "A😀B"
    assert py_index_to_utf16(text, 0) == 0
    assert py_index_to_utf16(text, 1) == 1
    assert py_index_to_utf16(text, 2) == 3
    assert py_index_to_utf16(text, 3) == 4
    assert utf16_index_to_py(text, 3) == 2
    assert utf16_index_to_py(text, 4) == 3

    with pytest.raises(ValueError, match="splits a surrogate pair"):
        utf16_index_to_py(text, 2)
    with pytest.raises(ValueError, match="non-negative"):
        utf16_index_to_py(text, -1)
    with pytest.raises(ValueError, match="exceeds document length"):
        utf16_index_to_py(text, 5)
    with pytest.raises(ValueError, match="non-negative"):
        utf16_index_to_py("plain", -1)
    with pytest.raises(ValueError, match="exceeds document length"):
        utf16_index_to_py("plain", 6)


def test_utf16_offsets_to_py_matches_single_conversion():
    for text, offsets in [
        ("hello world", [0, 5, 11]),
        ("café “quote” 中文", [0, 4, 15]),
        ("A😀B🚀C", [0, 1, 3, 4, 6, 7]),
    ]:
        expected = [utf16_index_to_py(text, offset) for offset in offsets]
        assert utf16_offsets_to_py(text, offsets) == expected
    assert utf16_offsets_to_py("A😀B", []) == []

    with pytest.raises(ValueError, match="splits a surrogate pair"):
        utf16_offsets_to_py("A😀B", [0, 2])
    with pytest.raises(ValueError, match="non-negative"):
        utf16_offsets_to_py("A😀B", [-1])
    with pytest.raises(ValueError, match="exceeds document length"):
        utf16_offsets_to_py("A😀B", [5])


def test_sharejs_op_conversion_roundtrip_bmp_and_astral():
    bmp_text = "café alpha beta"
    bmp_ops = [
        {"p": 5, "d": "alpha"},
        {"p": 5, "i": "GAMMA_LONG"},
        {"p": 16, "d": "beta"},
    ]
    assert ops_to_utf16(bmp_text, bmp_ops) == bmp_ops
    assert ops_from_utf16(bmp_text, bmp_ops) == bmp_ops

    astral_text = "A😀B"
    local = [{"p": 2, "i": "X"}]
    wire = ops_to_utf16(astral_text, local)
    assert wire == [{"p": 3, "i": "X"}]
    assert ops_from_utf16(astral_text, wire) == local

    # Compound ops convert against evolving text when astral chars change.
    compound = [{"p": 1, "d": "😀"}, {"p": 1, "i": "🙂"}, {"p": 2, "i": "!"}]
    wire_compound = ops_to_utf16(astral_text, compound)
    assert wire_compound == [
        {"p": 1, "d": "😀"},
        {"p": 1, "i": "🙂"},
        {"p": 3, "i": "!"},
    ]
    assert ops_from_utf16(astral_text, wire_compound) == compound

    with pytest.raises(ValueError, match="non-negative"):
        ops_from_utf16("abc", [{"p": -1, "i": "x"}])
    with pytest.raises(ValueError, match="exceeds document length"):
        ops_from_utf16("abc", [{"p": 10, "i": "x"}])


# ---------- apply_text_ops ----------


def test_apply_text_ops_strict_and_compound():
    ops = [
        {"p": 0, "d": "foo"},
        {"p": 0, "i": "FOOOOO"},
        {"p": 11, "d": "baz"},
        {"p": 11, "i": "qux"},
    ]
    assert apply_text_ops("foo bar baz", ops, strict=True) == "FOOOOO bar qux"

    with pytest.raises(ValueError, match="delete does not match"):
        apply_text_ops("foo bar", [{"p": 0, "d": "zzz"}], strict=True)
    with pytest.raises(ValueError, match="exceeds document length"):
        apply_text_ops("foo", [{"p": 10, "i": "x"}], strict=True)
    with pytest.raises(ValueError, match="invalid operation position"):
        apply_text_ops("foo", [{"p": -1, "i": "x"}], strict=True)


# ---------- offsets, lines, search, clipping ----------


@pytest.mark.parametrize(
    "lines",
    [["abc", "de", "", "fghi"], ["single"], ["", ""]],
)
def test_offset_rowcol_roundtrip(lines):
    text = "\n".join(lines)
    for offset in range(len(text) + 1):
        row, col = offset_to_rowcol(lines, offset)
        assert rowcol_to_offset(lines, row, col) == offset


def test_line_number_clip_and_clamp_span():
    text = "one\ntwo\nthree"
    assert line_number(text, 0) == 1
    assert line_number(text, 4) == 2
    assert line_number(text, 999) == 3
    assert clip("hello", 5) == "hello"
    assert clip("hello!", 5) == "hello…"
    assert clamp_span(5, 2, 10) == (2, 5)
    assert clamp_span(-3, 20, 10) == (0, 10)


def test_find_nth_from_searches_forward_only():
    text = "END ... cursor ... END ... END"
    cursor = text.index("cursor")
    first_after = text.index("END", cursor)
    assert find_nth_from(text, "END", 1, cursor) == first_after
    assert find_nth_from(text, "END", 2, cursor) == text.index(
        "END", first_after + 1
    )
    assert find_nth_from(text, "END", 1, len(text)) == -1
    assert find_nth_from("END nothing", "END", 1, 5) == -1


# ---------- cursor transform ----------


@pytest.mark.parametrize(
    "offset,op,expected",
    [
        (10, {"p": 5, "i": "abc"}, 13),
        (10, {"p": 10, "i": "abc"}, 13),
        (10, {"p": 11, "i": "abc"}, 10),
        (10, {"p": 2, "d": "abc"}, 7),
        (10, {"p": 8, "d": "abc"}, 8),
        (10, {"p": 12, "d": "abc"}, 10),
    ],
)
def test_transform_offset_single(offset, op, expected):
    assert transform_offset(offset, [op]) == expected


def test_transform_offset_anchors_to_word():
    text = "line one\nCARET here\n"
    caret = text.index("CARET")
    op = {"p": 0, "i": "NEW FIRST LINE\n"}
    moved = transform_offset(caret, [op])
    assert apply_text_ops(text, [op])[moved : moved + 5] == "CARET"


# ---------- diff_to_ops ----------


@pytest.mark.parametrize(
    "old,new",
    [
        ("hello world", "hello brave world"),
        ("hello world", "hello"),
        ("the quick brown fox", "the slow red fox"),
        ("café 中文 one", "café 中文 two"),
        ("", "fresh"),
        ("gone", ""),
        ("same", "same"),
    ],
)
def test_diff_to_ops_roundtrip(old, new):
    ops = diff_to_ops(old, new)
    assert apply_text_ops(old, ops, strict=True) == new
    if old == new:
        assert ops == []


def test_diff_to_ops_keeps_edits_word_level():
    ops = diff_to_ops("The fast fox jumps.", "The quick fox jumps.")
    assert ops == [{"p": 4, "d": "fast"}, {"p": 4, "i": "quick"}]


def test_diff_to_ops_fuzz_roundtrip():
    rng = random.Random(1234)
    alphabet = "abc12 \n.,!"
    for _ in range(500):
        old = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        new = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        ops = diff_to_ops(old, new)
        assert apply_text_ops(old, ops, strict=True) == new


# ---------- ShareJS transform_ops (TP1 convergence) ----------


def test_transform_ops_tie_breaking_and_overlapping_deletes():
    # Tie at same index: left stays before right.
    left_p, right_p = transform_ops([{"p": 2, "i": "L"}], [{"p": 2, "i": "R"}])
    assert apply_text_ops(apply_text_ops("abcd", left_p), []) == "abLcd"
    assert apply_text_ops(apply_text_ops("abcd", [{"p": 2, "i": "R"}]), left_p) == (
        "abLRcd"
    )
    assert apply_text_ops(apply_text_ops("abcd", [{"p": 2, "i": "L"}]), right_p) == (
        "abLRcd"
    )

    # Identical concurrent deletes cancel out to empty ops.
    l2, r2 = transform_ops([{"p": 1, "d": "bc"}], [{"p": 1, "d": "bc"}])
    assert l2 == []
    assert r2 == []

    # Delete split by concurrent insert inside it.
    l3, r3 = transform_ops([{"p": 1, "d": "bcde"}], [{"p": 3, "i": "XY"}])
    d_left = apply_text_ops(
        apply_text_ops("abcdef", [{"p": 1, "d": "bcde"}]), r3, strict=True
    )
    d_right = apply_text_ops(
        apply_text_ops("abcdef", [{"p": 3, "i": "XY"}]), l3, strict=True
    )
    assert d_left == d_right == "aXYf"


def test_transform_ops_with_comment_components():
    comment = [{"p": 2, "c": "cdef", "t": "t1"}]
    # Insert inside comment expands comment text.
    c_after_ins, _ = transform_ops(comment, [{"p": 4, "i": "ZZ"}])
    assert c_after_ins == [{"p": 2, "c": "cdZZef", "t": "t1"}]
    # Delete overlapping middle of comment shrinks comment text.
    c_after_del, _ = transform_ops(comment, [{"p": 3, "d": "de"}])
    assert c_after_del == [{"p": 2, "c": "cf", "t": "t1"}]


def test_transform_ops_fuzz_tp1_convergence():
    rng = random.Random(42)

    def rand_op(doc: str) -> list[dict]:
        ops: list[dict] = []
        current = doc
        for _ in range(rng.randint(1, 4)):
            if current and rng.random() < 0.5:
                pos = rng.randint(0, len(current) - 1)
                length = rng.randint(1, min(5, len(current) - pos))
                op = {"p": pos, "d": current[pos : pos + length]}
            else:
                pos = rng.randint(0, len(current))
                ins = "".join(
                    rng.choice("abcXYZ ") for _ in range(rng.randint(1, 4))
                )
                op = {"p": pos, "i": ins}
            ops.append(op)
            current = apply_text_ops(current, [op], strict=True)
        return ops

    for _ in range(2000):
        doc = "".join(
            rng.choice("abcdefghij ") for _ in range(rng.randint(0, 20))
        )
        left = rand_op(doc)
        right = rand_op(doc)
        left_p, right_p = transform_ops(left, right)
        path_a = apply_text_ops(
            apply_text_ops(doc, left, strict=True), right_p, strict=True
        )
        path_b = apply_text_ops(
            apply_text_ops(doc, right, strict=True), left_p, strict=True
        )
        assert path_a == path_b
