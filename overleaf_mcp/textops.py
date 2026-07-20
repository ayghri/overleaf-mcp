"""Pure text, offset, and operational-transform (OT) helpers.

Side-effect-free primitives shared across the codebase for working with document
text and ShareJS ops: applying and OT-transforming ops, converting between
character offsets and (row, column), locating text, and turning a rewrite into a
minimal op. They are gathered here — rather than living inside the editor —
because the cursor, the edit operations, and diffing all reuse them, and because
being pure they are the natural unit-test surface (see tests/test_editor_ops.py).

Coordinate convention: a document is one string (its lines joined by "\\n"); an
offset is a 0-indexed code-point index into that string. Offsets match ShareJS
for BMP text (which covers LaTeX source); astral-plane characters could misalign.
"""

from difflib import SequenceMatcher


def ensure_utf8(frame: str | bytes) -> str:
    """Return a websocket frame as proper Unicode text.

    websocket-client (1.9) hands back the UTF-8 payload decoded as latin-1 — each
    byte as its own code point — so a smart quote like the left double quote
    arrives as three characters instead of one. Uncorrected, the cached document
    is longer than Overleaf's, so character offsets exceed the server's ShareJS OT
    positions and edits land on the wrong text. Re-decode so one code point == one
    character, matching the server. ASCII is unaffected; a frame that is already
    proper Unicode (or not a latin-1 round-trip) is returned unchanged.
    """
    if isinstance(frame, bytes):
        return frame.decode("utf-8", "replace")
    try:
        return frame.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return frame


def apply_text_ops(text: str, ops: list[dict]) -> str:
    """Apply ShareJS insert/delete ops to a string, left to right."""
    for op in ops:
        position = op["p"]
        if "i" in op:
            text = text[:position] + op["i"] + text[position:]
        elif "d" in op:
            text = text[:position] + text[position + len(op["d"]):]
    return text


def offset_to_rowcol(lines: list[str], offset: int) -> tuple[int, int]:
    """Convert a character offset into (row, column), both 0-indexed."""
    remaining = max(0, offset)
    for row, line in enumerate(lines):
        if remaining <= len(line):
            return row, remaining
        remaining -= len(line) + 1  # + the newline
    last = len(lines) - 1 if lines else 0
    return last, len(lines[last]) if lines else 0


def rowcol_to_offset(lines: list[str], row: int, column: int) -> int:
    """Character offset where 0-indexed (row, column) sits in "\\n".join(lines)."""
    return sum(len(lines[i]) + 1 for i in range(min(row, len(lines)))) + column


def find_nth(text: str, find: str, nth: int) -> int:
    """Index of the nth (1-based) occurrence of `find` in `text`, or -1."""
    return find_nth_from(text, find, nth, 0)


def find_nth_from(text: str, find: str, nth: int, start: int) -> int:
    """Index of the nth occurrence of `find` at or after `start`, or -1."""
    index = max(0, start) - 1
    for _ in range(max(1, nth)):
        index = text.find(find, index + 1)
        if index < 0:
            return -1
    return index


def clamp_span(a: int, b: int, length: int) -> tuple[int, int]:
    """Order (a, b) and clamp both into [0, length]."""
    lo, hi = sorted((a, b))
    return max(0, min(lo, length)), max(0, min(hi, length))


def transform_offset(offset: int, ops: list[dict]) -> int:
    """Shift a position so it stays anchored as `ops` are applied (OT transform)."""
    for op in ops:
        p = op.get("p", 0)
        if "i" in op:
            if p <= offset:
                offset += len(op["i"])
        elif "d" in op:
            deleted = len(op["d"])
            if offset >= p + deleted:
                offset -= deleted
            elif offset > p:
                offset = p
    return offset


def diff_to_ops(old: str, new: str) -> list[dict]:
    """Turn a character-level diff into a compound ShareJS op.

    Each op's position is a code-point offset into the document as it stands when
    that op applies (ShareJS applies the array left-to-right), tracked via a
    running shift.
    """
    ops: list[dict] = []
    shift = 0
    for tag, old_start, old_end, new_start, new_end in SequenceMatcher(
        a=old, b=new, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            continue
        position = old_start + shift
        if tag in ("delete", "replace"):
            ops.append({"p": position, "d": old[old_start:old_end]})
        if tag in ("insert", "replace"):
            ops.append({"p": position, "i": new[new_start:new_end]})
        shift += (new_end - new_start) - (old_end - old_start)
    return ops
