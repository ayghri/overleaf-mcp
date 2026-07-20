"""Parse in-document task blocks that address a specific bot.

Humans (or an orchestrator) drop task blocks into the LaTeX source as comments,
addressed to a named bot:

    %%bot: fox
    %%todo: rewrite this paragraph to be punchier
    ... the region the change applies to ...
    %%end bot: fox

The matching bot claims the task by flipping `%%todo:` to `%%doing:` (and, when
finished, to `%%done:`), so every agent and the human can see who is on what.
Everything lives in `%%` comments, so it never renders in the PDF.
"""

import re

_START = re.compile(r"^\s*%%\s*bot:\s*(\S+)\s*$", re.IGNORECASE)
_END = re.compile(r"^\s*%%\s*end\s+bot:\s*(\S+)\s*$", re.IGNORECASE)
_STATUS = re.compile(r"%%\s*(todo|doing|done)\s*:\s*(.*?)\s*$", re.IGNORECASE)

# Priority when a line carries more than one keyword (e.g. tracked-change
# artifacts leave the struck 'todo' next to the inserted 'doing').
_STATUS_RANK = {"done": 3, "doing": 2, "todo": 1}


def parse_command_blocks(lines: list[str], bot_id: str) -> list[dict]:
    """Return the task blocks in `lines` addressed to `bot_id`, in document order.

    Each block: {status, task, bot_line, status_line, end_line, region_start_line,
    region_end_line, region_text} with 1-indexed line numbers. region_* spans the
    lines between the status line and the end marker (the change target).
    """
    blocks = []
    i = 0
    while i < len(lines):
        start = _START.match(lines[i])
        if not start or start.group(1).lower() != bot_id.lower():
            i += 1
            continue

        status = task = status_line = None
        j = i + 1
        while j < len(lines):
            end = _END.match(lines[j])
            if end and end.group(1).lower() == bot_id.lower():
                break
            found = _best_status(lines[j])
            if found and (
                status is None or _STATUS_RANK[found[0]] > _STATUS_RANK[status]
            ):
                status, task, status_line = found[0], found[1], j
            j += 1

        if j < len(lines):  # matched an end marker
            region_start = (
                status_line + 1 if status_line is not None else i
            ) + 1
            blocks.append(
                {
                    "status": status,
                    "task": task,
                    "bot_line": i + 1,
                    "status_line": (
                        (status_line + 1) if status_line is not None else None
                    ),
                    "end_line": j + 1,
                    "region_start_line": region_start,
                    "region_end_line": j,  # line before the end marker
                    "region_text": "\n".join(lines[region_start - 1 : j]),
                }
            )
            i = j + 1
        else:
            i += 1
    return blocks


def _best_status(line: str):
    """Highest-priority (status, task) on a line, or None."""
    best = None
    for m in _STATUS.finditer(line):
        keyword = m.group(1).lower()
        if best is None or _STATUS_RANK[keyword] > _STATUS_RANK[best[0]]:
            best = (keyword, m.group(2).strip())
    return best
