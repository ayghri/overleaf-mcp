"""Pure text, offset, and operational-transform (OT) helpers.

Side-effect-free primitives shared across the codebase for working with document
text and ShareJS ops: applying and OT-transforming ops, converting between
character offsets and (row, column), locating text, and turning a rewrite into a
minimal word-level op.

Coordinate convention: local offsets are 0-indexed Python code-point indices.
ShareJS uses JavaScript UTF-16 code-unit offsets, so operations are converted at
the transport boundary by ``ops_to_utf16`` and ``ops_from_utf16``.
"""

import re
from collections.abc import Sequence
from difflib import SequenceMatcher

_TOKEN = re.compile(r"\w+|\s+|[^\w\s]")


def is_bmp(text: str) -> bool:
    """Returns True if every character in ``text`` fits in one UTF-16 code unit."""
    return not text or text.isascii() or max(text) <= "\uffff"


def utf16_length(text: str) -> int:
    """Returns the number of JavaScript UTF-16 code units in ``text``."""
    if is_bmp(text):
        return len(text)
    return len(text.encode("utf-16-le")) // 2


def py_index_to_utf16(text: str, index: int) -> int:
    """Converts a Python code-point boundary to a ShareJS UTF-16 offset."""
    index = max(0, min(index, len(text)))
    if is_bmp(text):
        return index
    return utf16_length(text[:index])


def utf16_index_to_py(text: str, offset: int) -> int:
    """Converts a ShareJS UTF-16 boundary to a Python code-point index.

    Args:
        text: Unicode document text.
        offset: Zero-based UTF-16 code-unit offset.

    Returns:
        The corresponding Python code-point index.

    Raises:
        ValueError: If ``offset`` is negative, exceeds ``text``, or splits a
            surrogate pair.
    """
    if offset < 0:
        raise ValueError(f"UTF-16 offset {offset} must be non-negative")
    if is_bmp(text):
        if offset > len(text):
            raise ValueError(
                f"UTF-16 offset {offset} exceeds document length {len(text)}"
            )
        return offset
    encoded = text.encode("utf-16-le")
    boundary = offset * 2
    if boundary > len(encoded):
        raise ValueError(
            f"UTF-16 offset {offset} exceeds document length {len(encoded) // 2}"
        )
    try:
        return len(encoded[:boundary].decode("utf-16-le"))
    except UnicodeDecodeError as error:
        raise ValueError(
            f"UTF-16 offset {offset} splits a surrogate pair"
        ) from error


def utf16_offsets_to_py(text: str, offsets: Sequence[int]) -> list[int]:
    """Batch-converts UTF-16 code-unit offsets against a single ``text``.

    Uses an O(1)-per-offset fast path for BMP-only text and a single O(len(text))
    pass when astral characters are present, avoiding repeated full-document
    UTF-16 encoding.

    Args:
        text: Unicode document text.
        offsets: Sequence of zero-based UTF-16 code-unit offsets.

    Returns:
        Python code-point indices corresponding to each offset.

    Raises:
        ValueError: If any offset is negative, out of bounds, or mid-surrogate.
    """
    if not offsets:
        return []
    if is_bmp(text):
        length = len(text)
        result: list[int] = []
        for offset in offsets:
            if offset < 0:
                raise ValueError(f"UTF-16 offset {offset} must be non-negative")
            if offset > length:
                raise ValueError(
                    f"UTF-16 offset {offset} exceeds document length {length}"
                )
            result.append(offset)
        return result

    mapping: dict[int, int] = {}
    utf16_pos = 0
    for py_index, char in enumerate(text):
        mapping[utf16_pos] = py_index
        utf16_pos += 2 if ord(char) > 0xFFFF else 1
    mapping[utf16_pos] = len(text)

    result = []
    for offset in offsets:
        if offset < 0:
            raise ValueError(f"UTF-16 offset {offset} must be non-negative")
        if offset > utf16_pos:
            raise ValueError(
                f"UTF-16 offset {offset} exceeds document length {utf16_pos}"
            )
        py_index = mapping.get(offset)
        if py_index is None:
            raise ValueError(f"UTF-16 offset {offset} splits a surrogate pair")
        result.append(py_index)
    return result


def _ops_all_bmp(ops: Sequence[dict]) -> bool:
    """Returns True if every insert/delete payload in ``ops`` is BMP-only."""
    return all(
        is_bmp(op.get("i", "")) and is_bmp(op.get("d", ""))
        for op in ops
    )


def ops_to_utf16(text: str, ops: list[dict]) -> list[dict]:
    """Converts local code-point OT positions to ShareJS UTF-16 positions.

    Args:
        text: Document text before the compound operation.
        ops: Operations whose positions use Python code-point indices.

    Returns:
        Copies of the operations with UTF-16 positions.
    """
    if is_bmp(text) and _ops_all_bmp(ops):
        converted: list[dict] = []
        length = len(text)
        for op in ops:
            wire = dict(op)
            position = max(0, min(int(op.get("p", 0)), length))
            wire["p"] = position
            converted.append(wire)
            if "i" in op:
                length += len(op["i"])
            elif "d" in op:
                length -= min(len(op["d"]), max(0, length - position))
        return converted

    converted = []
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
    if is_bmp(text) and _ops_all_bmp(ops):
        converted: list[dict] = []
        length = len(text)
        for op in ops:
            raw_pos = int(op.get("p", 0))
            if raw_pos < 0:
                raise ValueError(f"UTF-16 offset {raw_pos} must be non-negative")
            if raw_pos > length:
                raise ValueError(
                    f"UTF-16 offset {raw_pos} exceeds document length {length}"
                )
            local = dict(op)
            local["p"] = raw_pos
            converted.append(local)
            if "i" in op:
                length += len(op["i"])
            elif "d" in op:
                length -= min(len(op["d"]), max(0, length - raw_pos))
        return converted

    converted = []
    current = text
    for op in ops:
        local = dict(op)
        local["p"] = utf16_index_to_py(current, int(op.get("p", 0)))
        converted.append(local)
        current = apply_text_ops(current, [local])
    return converted


def apply_text_ops(text: str, ops: list[dict], *, strict: bool = False) -> str:
    """Applies ShareJS insert/delete ops to ``text``, left to right.

    Args:
        text: Initial document text.
        ops: ShareJS operation components with Python code-point positions.
        strict: If True, validates each position and deleted substring against
            the evolving document before applying it.

    Returns:
        Document text after applying all operations.

    Raises:
        ValueError: When ``strict=True`` and a position is out of bounds or a
            delete does not match the evolving document text.
    """
    for op in ops:
        position = op["p"]
        if strict and (not isinstance(position, int) or position < 0):
            raise ValueError(f"invalid operation position: {position!r}")
        if "i" in op:
            if strict and position > len(text):
                raise ValueError(
                    f"insert position {position} exceeds document length {len(text)}"
                )
            text = text[:position] + op["i"] + text[position:]
        elif "d" in op:
            deleted = op["d"]
            if strict and text[position : position + len(deleted)] != deleted:
                raise ValueError("delete does not match the document text")
            text = text[:position] + text[position + len(deleted) :]
    return text


def offset_to_rowcol(lines: list[str], offset: int) -> tuple[int, int]:
    """Converts a character offset into 0-indexed ``(row, column)``."""
    remaining = max(0, offset)
    for row, line in enumerate(lines):
        if remaining <= len(line):
            return row, remaining
        remaining -= len(line) + 1  # + the newline
    last = len(lines) - 1 if lines else 0
    return last, len(lines[last]) if lines else 0


def rowcol_to_offset(lines: list[str], row: int, column: int) -> int:
    """Returns the character offset where 0-indexed ``(row, column)`` sits."""
    clamped_row = max(0, min(row, len(lines)))
    clamped_col = max(0, column)
    return sum(len(lines[i]) + 1 for i in range(clamped_row)) + clamped_col


def line_number(text: str, offset: int) -> int:
    """Returns the 1-based line containing a character offset (clamped)."""
    return text.count("\n", 0, max(0, min(offset, len(text)))) + 1


def clip(text: str, limit: int) -> str:
    """Returns ``text`` cut to ``limit`` characters, with an ellipsis if clipped."""
    return text if len(text) <= limit else text[:limit] + "…"


def find_nth_from(text: str, find: str, nth: int, start: int) -> int:
    """Returns the index of the 1-based ``nth`` match of ``find`` at/after ``start``."""
    index = max(0, start) - 1
    for _ in range(max(1, nth)):
        index = text.find(find, index + 1)
        if index < 0:
            return -1
    return index


def clamp_span(a: int, b: int, length: int) -> tuple[int, int]:
    """Orders ``(a, b)`` and clamps both endpoints into ``[0, length]``."""
    lo, hi = sorted((a, b))
    return max(0, min(lo, length)), max(0, min(hi, length))


def transform_offset(offset: int, ops: list[dict]) -> int:
    """Shifts ``offset`` so it stays anchored as ``ops`` are applied."""
    for op in ops:
        position = op.get("p", 0)
        if "i" in op:
            if position <= offset:
                offset += len(op["i"])
        elif "d" in op:
            deleted = len(op["d"])
            if offset >= position + deleted:
                offset -= deleted
            elif offset > position:
                offset = position
    return offset


def _tokens(text: str) -> list[str]:
    """Splits ``text`` into words, whitespace runs, and single symbols."""
    return _TOKEN.findall(text)


def diff_to_ops(old: str, new: str) -> list[dict]:
    """Turns a word-level diff into a compound ShareJS operation.

    Diffing whole words keeps each tracked suggestion readable: changing one
    word marks that word rather than scattered letters or the whole paragraph.
    Each op's position is a code-point offset into the evolving document as
    ShareJS applies the array left-to-right.

    Args:
        old: Current document text.
        new: Desired document text.

    Returns:
        Compound list of ShareJS insert/delete ops transforming ``old`` to ``new``.
    """
    if old == new:
        return []
    old_tokens, new_tokens = _tokens(old), _tokens(new)
    min_len = min(len(old_tokens), len(new_tokens))
    # Skip shared prefix/suffix so SequenceMatcher only inspects the changed span.
    head = 0
    while head < min_len and old_tokens[head] == new_tokens[head]:
        head += 1
    tail = 0
    while tail < min_len - head and old_tokens[-1 - tail] == new_tokens[-1 - tail]:
        tail += 1

    old_mid = old_tokens[head : len(old_tokens) - tail]
    new_mid = new_tokens[head : len(new_tokens) - tail]
    old_offsets = [0]
    for token in old_mid:
        old_offsets.append(old_offsets[-1] + len(token))
    base = sum(len(token) for token in old_tokens[:head])

    ops: list[dict] = []
    shift = 0
    matcher = SequenceMatcher(a=old_mid, b=new_mid, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        position = base + old_offsets[i1] + shift
        removed = "".join(old_mid[i1:i2])
        added = "".join(new_mid[j1:j2])
        if removed:
            ops.append({"p": position, "d": removed})
        if added:
            ops.append({"p": position, "i": added})
        shift += len(added) - len(removed)
    return ops


def transform_position(position: int, other: dict, insert_after: bool) -> int:
    """Computes where ``position`` lands after the single component ``other``."""
    other_pos = other["p"]
    if "i" in other:
        if other_pos < position or (other_pos == position and insert_after):
            return position + len(other["i"])
        return position
    if "d" in other:
        if position <= other_pos:
            return position
        if position <= other_pos + len(other["d"]):
            return other_pos
        return position - len(other["d"])
    return position  # Comment components do not shift text.


def _append(dest: list[dict], component: dict) -> None:
    """ShareJS text ``append``: drops empty components and fuses adjacent ones."""
    if component.get("i") == "" or component.get("d") == "":
        return
    if dest:
        last = dest[-1]
        if (
            "i" in last
            and "i" in component
            and last["p"] <= component["p"] <= last["p"] + len(last["i"])
        ):
            offset = component["p"] - last["p"]
            dest[-1] = {
                "i": last["i"][:offset] + component["i"] + last["i"][offset:],
                "p": last["p"],
            }
            return
        if (
            "d" in last
            and "d" in component
            and component["p"] <= last["p"] <= component["p"] + len(component["d"])
        ):
            offset = last["p"] - component["p"]
            dest[-1] = {
                "d": (
                    component["d"][:offset]
                    + last["d"]
                    + component["d"][offset:]
                ),
                "p": component["p"],
            }
            return
    dest.append(component)


def _transform_component(
    dest: list[dict], component: dict, other: dict, side: str
) -> None:
    """Appends ``component`` transformed past the concurrent component ``other``.

    Ports ShareJS text ``transformComponent`` as Overleaf runs it, so in-flight
    edits transform identically to the server (including component shapes).
    """
    if "i" in component:
        _append(
            dest,
            {
                "i": component["i"],
                "p": transform_position(component["p"], other, side == "right"),
            },
        )
    elif "d" in component:
        if "i" in other:
            text, pos = component["d"], component["p"]
            if pos < other["p"]:
                _append(dest, {"d": text[: other["p"] - pos], "p": pos})
                text = text[other["p"] - pos :]
            if text:
                _append(dest, {"d": text, "p": pos + len(other["i"])})
        elif "d" in other:
            c_end = component["p"] + len(component["d"])
            o_end = other["p"] + len(other["d"])
            if component["p"] >= o_end:
                _append(
                    dest,
                    {"d": component["d"], "p": component["p"] - len(other["d"])},
                )
            elif c_end <= other["p"]:
                _append(dest, component)
            else:
                kept = (
                    component["d"][: other["p"] - component["p"]]
                    if component["p"] < other["p"]
                    else ""
                )
                if c_end > o_end:
                    kept += component["d"][o_end - component["p"] :]
                if kept:
                    _append(
                        dest,
                        {
                            "d": kept,
                            "p": transform_position(component["p"], other, False),
                        },
                    )
        else:
            _append(dest, component)
    elif "c" in component:
        if "i" in other:
            if component["p"] < other["p"] < component["p"] + len(component["c"]):
                offset = other["p"] - component["p"]
                text = (
                    component["c"][:offset]
                    + other["i"]
                    + component["c"][offset:]
                )
                _append(
                    dest, {"c": text, "p": component["p"], "t": component.get("t")}
                )
            else:
                _append(
                    dest,
                    {
                        "c": component["c"],
                        "p": transform_position(component["p"], other, True),
                        "t": component.get("t"),
                    },
                )
        elif "d" in other:
            c_end = component["p"] + len(component["c"])
            o_end = other["p"] + len(other["d"])
            if component["p"] >= o_end:
                _append(
                    dest,
                    {
                        "c": component["c"],
                        "p": component["p"] - len(other["d"]),
                        "t": component.get("t"),
                    },
                )
            elif c_end <= other["p"]:
                _append(dest, component)
            else:
                kept = (
                    component["c"][: other["p"] - component["p"]]
                    if component["p"] < other["p"]
                    else ""
                )
                if c_end > o_end:
                    kept += component["c"][o_end - component["p"] :]
                _append(
                    dest,
                    {
                        "c": kept,
                        "p": transform_position(component["p"], other, False),
                        "t": component.get("t"),
                    },
                )
        else:
            _append(dest, component)


def transform_ops(
    left: list[dict], right: list[dict]
) -> tuple[list[dict], list[dict]]:
    """ShareJS ``transformX``: returns ``(left', right')`` satisfying TP1.

    ``left`` wins ties (our in-flight op as transformed by the server), while
    ``right`` is the concurrent op that was applied first.
    """
    new_right: list[dict] = []
    for right_component in right:
        component: dict | None = right_component
        new_left: list[dict] = []
        for idx, left_component in enumerate(left):
            next_right: list[dict] = []
            _transform_component(new_left, left_component, component, "left")
            _transform_component(next_right, component, left_component, "right")
            if len(next_right) == 1:
                component = next_right[0]
            elif not next_right:
                for rest in left[idx + 1 :]:
                    _append(new_left, rest)
                component = None
                break
            else:  # Right component split: recurse on remaining left ops.
                rest_left, rest_right = transform_ops(left[idx + 1 :], next_right)
                for rest in rest_left:
                    _append(new_left, rest)
                for rest in rest_right:
                    _append(new_right, rest)
                component = None
                break
        if component is not None:
            _append(new_right, component)
        left = new_left
    return left, new_right
