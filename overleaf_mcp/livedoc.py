"""One document's live text, kept current from Overleaf's update stream.

Pure (no I/O): the editor feeds in updates as Overleaf broadcasts them. Overleaf
stays the source of truth: versions are Overleaf's, every remote op is applied
in version order, and our own edit is applied only when Overleaf echoes it,
transformed past concurrent ops exactly as the server transformed it.

A bounded log of recent ops answers the conflict check edits need: did anyone
else change these spans since the version the agent based its edit on?
"""

import time
from collections import deque
from dataclasses import dataclass

from .textops import apply_text_ops
from .textops import transform_ops
from .textops import transform_position

LOG_SIZE = 500  # Maximum recent ops retained per document.


@dataclass(frozen=True)
class OpRecord:
    """Metadata and ops for one applied Overleaf document version."""

    version: int
    ops: list[dict]
    own: bool
    user_id: str | None
    ts: float


class StaleBase(Exception):
    """The base version predates what the op log covers; the agent must re-read."""


class LiveDoc:
    """In-memory mirror of one Overleaf document."""

    def __init__(self, doc_id: str, path: str, lines: list[str], version: int):
        self.doc_id = doc_id
        self.path = path
        self.text = "\n".join(lines)
        self.version = version
        self.joined_version = version  # The log covers versions strictly after this.
        self.log: deque[OpRecord] = deque(maxlen=LOG_SIZE)
        self.pending: list[dict] | None = None  # Our in-flight edit awaiting echo.

    @property
    def lines(self) -> list[str]:
        """Returns the document split into lines."""
        return self.text.split("\n")

    def apply(
        self, ops: list[dict], own: bool, user_id: str | None = None
    ) -> OpRecord:
        """Applies one confirmed Overleaf operation in version order.

        Validates every component incrementally against the evolving document so
        multi-hunk compound operations verify accurately and invalid ops never
        leave partial state behind.

        Args:
            ops: Compound ShareJS operation in Python code-point coordinates.
            own: True if this op is the echo of our own in-flight edit.
            user_id: Collaborator id from Overleaf metadata, if available.

        Returns:
            The recorded ``OpRecord`` for the new version.

        Raises:
            ValueError: If a position is out of bounds or a delete does not
                match the evolving document text.
        """
        next_text = apply_text_ops(self.text, ops, strict=True)
        self.text = next_text
        self.version += 1
        if self.pending is not None and not own:
            # Overleaf applied this remote op before our in-flight edit and
            # transforms ours past it; mirror that transformation locally.
            self.pending, _ = transform_ops(self.pending, ops)
        record = OpRecord(self.version, ops, own, user_id, time.time())
        self.log.append(record)
        return record

    def changed_since(
        self, base: int, spans: list[tuple[int, int]]
    ) -> list[OpRecord]:
        """Returns others' ops after ``base`` that touched any of ``spans``.

        Args:
            base: Document version the planned edit is based on.
            spans: Pre-edit ``(start, end)`` spans in current document offsets.

        Returns:
            Non-own ``OpRecord`` entries after ``base`` whose transformed spans
            meet any span in ``spans``.

        Raises:
            StaleBase: If ``base`` predates the retained op history.
        """
        if base >= self.version:
            return []
        oldest = self.log[0].version - 1 if self.log else self.version
        if base < max(self.joined_version, oldest):
            raise StaleBase(base)

        records = [record for record in self.log if record.version > base]
        hits: list[OpRecord] = []
        for index, record in enumerate(records):
            if record.own:
                continue
            for op_index, op in enumerate(record.ops):
                if "i" not in op and "d" not in op:
                    continue
                is_insert = "i" in op
                start = op["p"]
                end = start + len(op["i"]) if is_insert else start
                start, end = _carry_span_forward(
                    start,
                    end,
                    is_point=not is_insert,
                    intra_ops=record.ops[op_index + 1 :],
                    later_records=records[index + 1 :],
                )
                if any(_meets(start, end, lo, hi) for lo, hi in spans):
                    hits.append(record)
                    break
        return hits


def _carry_span_forward(
    start: int,
    end: int,
    *,
    is_point: bool,
    intra_ops: list[dict],
    later_records: list[OpRecord],
) -> tuple[int, int]:
    """Transforms a touched span forward through all subsequent ops."""
    for other in intra_ops:
        start, end = _advance_span(start, end, other, is_point=is_point)
    for later in later_records:
        for other in later.ops:
            start, end = _advance_span(start, end, other, is_point=is_point)
    return start, end


def _advance_span(
    start: int, end: int, other: dict, *, is_point: bool
) -> tuple[int, int]:
    """Transforms ``[start, end]`` past one subsequent component ``other``."""
    if "i" not in other and "d" not in other:
        return start, end
    if is_point:
        # For a delete seam, preserve contact with both sides if text is later
        # inserted directly at the seam.
        next_start = transform_position(start, other, False)
        next_end = transform_position(end, other, True)
        return next_start, max(next_start, next_end)
    next_start = transform_position(start, other, True)
    next_end = max(next_start, transform_position(end, other, False))
    return next_start, next_end


def _meets(start: int, end: int, lo: int, hi: int) -> bool:
    """Returns True if a changed span ``[start, end]`` meets ``[lo, hi]``.

    Touching counts: text typed directly against words an edit replaces is
    context the agent has not seen.
    """
    return start <= hi and end >= lo
