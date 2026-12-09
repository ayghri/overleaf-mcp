"""One document's live text, kept current from Overleaf's update stream.

Pure (no I/O): the editor feeds in updates as Overleaf broadcasts them. Overleaf
stays the source of truth: versions are Overleaf's, every remote op is applied
in version order, and our own edit is applied only when Overleaf echoes it,
transformed past concurrent ops exactly as the server transformed it.

A short log of recent ops answers the one question edits need: did anyone else
change these spans since the version the agent based its edit on?
"""

import time
from collections import deque
from dataclasses import dataclass

from .textops import apply_text_ops
from .textops import transform_ops
from .textops import transform_position

LOG_SIZE = 500  # ops remembered per document


@dataclass
class OpRecord:
    version: int  # document version this op produced
    ops: list[dict]
    own: bool
    user_id: str | None
    ts: float


class StaleBase(Exception):
    """The base version is older than the log reaches; the agent must re-read."""


class LiveDoc:
    """Mirror of one Overleaf document."""

    def __init__(self, doc_id: str, path: str, lines: list[str], version: int):
        self.doc_id = doc_id
        self.path = path
        self.text = "\n".join(lines)
        self.version = version
        self.joined_version = version  # the log covers versions after this
        self.log: deque[OpRecord] = deque(maxlen=LOG_SIZE)
        self.pending: list[dict] | None = None  # our edit, awaiting Overleaf's echo

    @property
    def lines(self) -> list[str]:
        return self.text.split("\n")

    def apply(self, ops: list[dict], own: bool, user_id: str | None = None) -> OpRecord:
        """Apply an op Overleaf has applied (version order is the caller's job).

        Raises:
            ValueError: If a delete does not match the text; the caller re-joins.
        """
        for op in ops:
            if "d" in op and self.text[op["p"]:op["p"] + len(op["d"])] != op["d"]:
                raise ValueError("delete does not match the document text")
        self.text = apply_text_ops(self.text, ops)
        self.version += 1
        if self.pending is not None and not own:
            # Overleaf applied this before our in-flight edit and transforms ours
            # past it; do the same so ours lands where it landed on the server.
            self.pending, _ = transform_ops(self.pending, ops)
        record = OpRecord(self.version, ops, own, user_id, time.time())
        self.log.append(record)
        return record

    def changed_since(self, base: int, spans: list[tuple[int, int]]) -> list[OpRecord]:
        """Others' ops after version `base` that touched any of `spans` (current offsets).

        Raises:
            StaleBase: If `base` predates what the log covers.
        """
        if base >= self.version:
            return []
        oldest = self.log[0].version - 1 if self.log else self.version
        if base < max(self.joined_version, oldest):
            raise StaleBase(base)
        records = [r for r in self.log if r.version > base]
        hits: list[OpRecord] = []
        for index, record in enumerate(records):
            if record.own:
                continue
            for op in record.ops:
                if "i" not in op and "d" not in op:
                    continue
                start = op["p"]
                end = start + len(op.get("i", ""))
                for later in records[index + 1:]:  # carry the touched span forward
                    for other in later.ops:
                        if "i" in other or "d" in other:
                            start = transform_position(start, other, True)
                            end = max(start, transform_position(end, other, False))
                if any(_meets(start, end, lo, hi) for lo, hi in spans):
                    hits.append(record)
                    break
        return hits


def _meets(start: int, end: int, lo: int, hi: int) -> bool:
    """Whether a changed span [start, end] meets an edit span [lo, hi].

    Touching counts: text typed right against the words an edit replaces is
    part of what the agent would be overwriting without having seen it.
    """
    return start <= hi and end >= lo
