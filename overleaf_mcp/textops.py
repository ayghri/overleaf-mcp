"""Pure text, offset, and operational-transform (OT) helpers.

Side-effect-free primitives shared across the codebase for working with document
text and ShareJS ops: applying and OT-transforming ops, converting between
character offsets and (row, column), locating text, and turning a rewrite into a
minimal op. They are gathered here — rather than living inside the editor —
because the cursor, the edit operations, and diffing all reuse them.

Coordinate convention: local offsets are 0-indexed Python code-point indices.
ShareJS uses JavaScript UTF-16 code-unit offsets, so operations are converted at
the transport boundary by ``ops_to_utf16`` and ``ops_from_utf16``.
"""

import re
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


def line_number(text: str, offset: int) -> int:
    """1-based line containing a character offset (clamped to the text)."""
    return text.count("\n", 0, max(0, min(offset, len(text)))) + 1


def clip(text: str, limit: int) -> str:
    """`text` cut to `limit` characters, with an ellipsis when shortened."""
    return text if len(text) <= limit else text[:limit] + "…"


def find_nth_from(text: str, find: str, nth: int, start: int) -> int:
    """Index of the nth (1-based) occurrence of `find` at or after `start`, or -1."""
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


_TOKEN = re.compile(r"\w+|\s+|[^\w\s]")


def _tokens(text: str) -> list[str]:
    """Words, whitespace runs and single symbols; joined they rebuild `text`."""
    return _TOKEN.findall(text)


def diff_to_ops(old: str, new: str) -> list[dict]:
    """Turn a word-level diff into a compound ShareJS op.

    Diffing whole words (rather than characters) keeps each tracked suggestion
    readable: changing one word marks that word, never scattered letters or the
    surrounding paragraph. Each op's position is a code-point offset into the
    document as it stands when that op applies (ShareJS applies the array
    left-to-right), tracked via a running shift.
    """
    if old == new:
        return []
    a, b = _tokens(old), _tokens(new)
    head = 0  # skip the shared prefix/suffix so SequenceMatcher sees only the edit
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    a_mid, b_mid = a[head:len(a) - tail], b[head:len(b) - tail]
    a_at = [0]  # char offset of each token boundary
    for token in a_mid:
        a_at.append(a_at[-1] + len(token))
    b_at = [0]
    for token in b_mid:
        b_at.append(b_at[-1] + len(token))
    base = sum(len(token) for token in a[:head])

    ops: list[dict] = []
    shift = 0
    matcher = SequenceMatcher(a=a_mid, b=b_mid, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        position = base + a_at[i1] + shift
        removed, added = "".join(a_mid[i1:i2]), "".join(b_mid[j1:j2])
        if removed:
            ops.append({"p": position, "d": removed})
        if added:
            ops.append({"p": position, "i": added})
        shift += len(added) - len(removed)
    return ops


def transform_position(position: int, other: dict, insert_after: bool) -> int:
    """ShareJS text: where `position` lands after the component `other`."""
    p = other["p"]
    if "i" in other:
        if p < position or (p == position and insert_after):
            return position + len(other["i"])
        return position
    if "d" in other:
        if position <= p:
            return position
        if position <= p + len(other["d"]):
            return p
        return position - len(other["d"])
    return position  # comment components do not move text


def _append(dest: list[dict], c: dict) -> None:
    """ShareJS text `append`: drop empty components, fuse adjacent ones."""
    if c.get("i") == "" or c.get("d") == "":
        return
    if dest:
        last = dest[-1]
        if "i" in last and "i" in c and last["p"] <= c["p"] <= last["p"] + len(last["i"]):
            offset = c["p"] - last["p"]
            dest[-1] = {"i": last["i"][:offset] + c["i"] + last["i"][offset:], "p": last["p"]}
            return
        if "d" in last and "d" in c and c["p"] <= last["p"] <= c["p"] + len(c["d"]):
            offset = last["p"] - c["p"]
            dest[-1] = {"d": c["d"][:offset] + last["d"] + c["d"][offset:], "p": c["p"]}
            return
    dest.append(c)


def _transform_component(dest: list[dict], c: dict, other: dict, side: str) -> None:
    """Append `c` transformed past the concurrent component `other`.

    A line-for-line port of ShareJS text ``transformComponent`` as Overleaf runs
    it, so our in-flight edit transforms exactly as the server transforms it
    (component shapes included, which decide tracked-change ids).
    """
    if "i" in c:
        _append(dest, {"i": c["i"], "p": transform_position(c["p"], other, side == "right")})
    elif "d" in c:
        if "i" in other:
            text, p = c["d"], c["p"]
            if p < other["p"]:
                _append(dest, {"d": text[: other["p"] - p], "p": p})
                text = text[other["p"] - p:]
            if text:
                _append(dest, {"d": text, "p": p + len(other["i"])})
        elif "d" in other:
            c_end, o_end = c["p"] + len(c["d"]), other["p"] + len(other["d"])
            if c["p"] >= o_end:
                _append(dest, {"d": c["d"], "p": c["p"] - len(other["d"])})
            elif c_end <= other["p"]:
                _append(dest, c)
            else:  # overlapping deletes: drop what the other already removed
                kept = c["d"][: other["p"] - c["p"]] if c["p"] < other["p"] else ""
                if c_end > o_end:
                    kept += c["d"][o_end - c["p"]:]
                if kept:
                    _append(dest, {"d": kept, "p": transform_position(c["p"], other, False)})
        else:
            _append(dest, c)
    elif "c" in c:
        if "i" in other:
            if c["p"] < other["p"] < c["p"] + len(c["c"]):
                offset = other["p"] - c["p"]
                text = c["c"][:offset] + other["i"] + c["c"][offset:]
                _append(dest, {"c": text, "p": c["p"], "t": c.get("t")})
            else:
                _append(dest, {"c": c["c"], "p": transform_position(c["p"], other, True),
                               "t": c.get("t")})
        elif "d" in other:
            c_end, o_end = c["p"] + len(c["c"]), other["p"] + len(other["d"])
            if c["p"] >= o_end:
                _append(dest, {"c": c["c"], "p": c["p"] - len(other["d"]), "t": c.get("t")})
            elif c_end <= other["p"]:
                _append(dest, c)
            else:
                kept = c["c"][: other["p"] - c["p"]] if c["p"] < other["p"] else ""
                if c_end > o_end:
                    kept += c["c"][o_end - c["p"]:]
                _append(dest, {"c": kept, "p": transform_position(c["p"], other, False),
                               "t": c.get("t")})
        else:
            _append(dest, c)


def transform_ops(
    left: list[dict], right: list[dict]
) -> tuple[list[dict], list[dict]]:
    """ShareJS transformX: (left', right') so left∘right' == right∘left'.

    `left` is the op that wins ties (ours, as the server transforms it), `right`
    the concurrent op that was applied first.
    """
    new_right: list[dict] = []
    for r in right:
        component: dict | None = r
        new_left: list[dict] = []
        for k, c in enumerate(left):
            next_right: list[dict] = []
            _transform_component(new_left, c, component, "left")
            _transform_component(next_right, component, c, "right")
            if len(next_right) == 1:
                component = next_right[0]
            elif not next_right:
                for rest in left[k + 1:]:
                    _append(new_left, rest)
                component = None
                break
            else:  # the right component split: recurse on the rest
                rest_left, rest_right = transform_ops(left[k + 1:], next_right)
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
