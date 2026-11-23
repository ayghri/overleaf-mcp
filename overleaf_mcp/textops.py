"""Pure text, offset, and operational-transform (OT) helpers.

Side-effect-free primitives shared across the codebase for working with document
text and ShareJS ops: applying and OT-transforming ops, converting between
character offsets and (row, column), locating text, and turning a rewrite into a
minimal op. They are gathered here — rather than living inside the editor —
because the cursor, the edit operations, and diffing all reuse them, and because
being pure they are the natural unit-test surface (see tests/test_editor_ops.py).

Coordinate convention: local offsets are 0-indexed Python code-point indices.
ShareJS uses JavaScript UTF-16 code-unit offsets, so operations are converted at
the transport boundary by ``ops_to_utf16`` and ``ops_from_utf16``.
"""

from difflib import SequenceMatcher


def utf16_length(text: str) -> int:
    """Number of JavaScript UTF-16 code units in ``text``."""
    return len(text.encode("utf-16-le")) // 2


def py_index_to_utf16(text: str, index: int) -> int:
    """Convert a Python code-point boundary to a ShareJS UTF-16 offset."""
    index = max(0, min(index, len(text)))
    return utf16_length(text[:index])


def utf16_index_to_py(text: str, offset: int) -> int:
    """Converts a ShareJS UTF-16 boundary to a Python code-point index.

    Args:
        text: Unicode document text.
        offset: Zero-based UTF-16 code-unit offset.

    Returns:
        The corresponding Python code-point index.

    Raises:
        ValueError: If the offset exceeds the text or splits a surrogate pair.
    """
    offset = max(0, offset)
    encoded = text.encode("utf-16-le")
    boundary = offset * 2
    if boundary > len(encoded):
        raise ValueError(
            f"UTF-16 offset {offset} exceeds document length {len(encoded) // 2}"
        )
    try:
        return len(encoded[:boundary].decode("utf-16-le"))
    except UnicodeDecodeError as error:
        raise ValueError(f"UTF-16 offset {offset} splits a surrogate pair") from error


def ops_to_utf16(text: str, ops: list[dict]) -> list[dict]:
    """Converts local code-point OT positions to ShareJS UTF-16 positions.

    Args:
        text: Document text before the compound operation.
        ops: Operations whose positions use Python code-point indices.

    Returns:
        Copies of the operations with UTF-16 positions.
    """
    converted: list[dict] = []
    current = text
    for op in ops:
        local = dict(op)
        wire = dict(op)
        wire["p"] = py_index_to_utf16(current, local.get("p", 0))
        converted.append(wire)
        current = apply_text_ops(current, [local])
    return converted


def ops_from_utf16(text: str, ops: list[dict]) -> list[dict]:
    """Converts ShareJS UTF-16 OT positions to local code-point positions.

    Args:
        text: Document text before the compound operation.
        ops: Operations whose positions use JavaScript UTF-16 code units.

    Returns:
        Copies of the operations with Python code-point positions.

    Raises:
        ValueError: If an operation position is not a valid UTF-16 boundary.
    """
    converted: list[dict] = []
    current = text
    for op in ops:
        local = dict(op)
        local["p"] = utf16_index_to_py(current, int(op.get("p", 0)))
        converted.append(local)
        current = apply_text_ops(current, [local])
    return converted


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


def diff_to_editor_changes(old: str, new: str) -> list[dict]:
    """Returns disjoint CodeMirror changes in original-text UTF-16 coordinates.

    Unlike sequential ShareJS operations, every span refers to the same starting
    document. Equal text is excluded so it never becomes a tracked suggestion.
    """
    return [
        {
            "from": py_index_to_utf16(old, old_start),
            "to": py_index_to_utf16(old, old_end),
            "insert": new[new_start:new_end],
        }
        for tag, old_start, old_end, new_start, new_end in SequenceMatcher(
            a=old, b=new, autojunk=False
        ).get_opcodes()
        if tag != "equal"
    ]
