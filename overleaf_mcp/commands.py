"""Parse in-document task blocks that address a specific bot.

Humans (or an orchestrator) drop task blocks into the LaTeX source as comments,
addressed to a named bot:

    %%bot: fox
    %%todo: rewrite this paragraph to be punchier
    ... the region the change applies to ...
    %%end bot: fox

The matching bot claims the task by flipping ``%%todo:`` to ``%%doing:`` (and,
when finished, to ``%%done:``), so every agent and human can see who is on what.
Everything lives in ``%%`` comments, so it never renders in the PDF.
"""

import re

_START = re.compile(r"^\s*%%\s*bot:\s*(\S+)\s*$", re.IGNORECASE)
_END = re.compile(r"^\s*%%\s*end\s+bot:\s*(\S+)\s*$", re.IGNORECASE)
_STATUS = re.compile(r"%%\s*(todo|doing|done)\s*:\s*(.*?)\s*$", re.IGNORECASE)

# Priority when a line or block carries more than one keyword (e.g., tracked
# changes leave struck 'todo' alongside inserted 'doing').
_STATUS_RANK = {"done": 3, "doing": 2, "todo": 1}


def parse_command_blocks(lines: list[str], bot_id: str) -> list[dict]:
    """Returns task blocks in ``lines`` addressed to ``bot_id``, in order.

    An unterminated ``%%bot: <id>`` header before another ``%%bot: <id>`` or
    EOF is ignored rather than swallowing subsequent valid blocks.

    Args:
        lines: Document lines without trailing newlines.
        bot_id: Target agent identifier (matched case-insensitively).

    Returns:
        List of dicts with 1-indexed line numbers: ``status``, ``task``,
        ``bot_line``, ``status_line``, ``end_line``, ``region_start_line``,
        ``region_end_line``, and ``region_text``.
    """
    blocks: list[dict] = []
    target_bot = bot_id.lower()
    index = 0
    while index < len(lines):
        start = _START.match(lines[index])
        if not start or start.group(1).lower() != target_bot:
            index += 1
            continue

        status: str | None = None
        task: str | None = None
        status_line: int | None = None
        cursor = index + 1
        restarted = False
        while cursor < len(lines):
            nested_start = _START.match(lines[cursor])
            if nested_start and nested_start.group(1).lower() == target_bot:
                restarted = True
                break
            end = _END.match(lines[cursor])
            if end and end.group(1).lower() == target_bot:
                break
            found = _best_status(lines[cursor])
            if found and (
                status is None or _STATUS_RANK[found[0]] > _STATUS_RANK[status]
            ):
                status, task, status_line = found[0], found[1], cursor
            cursor += 1

        if restarted:
            index = cursor
            continue
        if cursor < len(lines):  # Matched a closing %%end bot marker.
            region_start = (
                status_line + 1 if status_line is not None else index
            ) + 1
            blocks.append(
                {
                    "status": status,
                    "task": task,
                    "bot_line": index + 1,
                    "status_line": (
                        (status_line + 1) if status_line is not None else None
                    ),
                    "end_line": cursor + 1,
                    "region_start_line": region_start,
                    "region_end_line": cursor,  # Line before the end marker.
                    "region_text": "\n".join(lines[region_start - 1 : cursor]),
                }
            )
            index = cursor + 1
        else:
            index += 1
    return blocks


def find_status_keyword_span(line: str, status: str) -> tuple[int, int] | None:
    """Returns ``(start, end)`` of the ``%%<status>:`` keyword on ``line``.

    Matches only the status keyword inside a ``%%<status>:`` directive so
    ordinary words containing ``todo`` or ``doing`` elsewhere on the line are
    never rewritten.

    Args:
        line: Single document line.
        status: Status keyword to locate (e.g., ``"todo"`` or ``"doing"``).

    Returns:
        Character ``(start, end)`` span of the keyword within ``line``, or None.
    """
    wanted = status.lower()
    for match in _STATUS.finditer(line):
        if match.group(1).lower() == wanted:
            return match.span(1)
    return None


def _best_status(line: str) -> tuple[str, str] | None:
    """Returns the highest-priority ``(status, task)`` on ``line``, or None."""
    best: tuple[str, str] | None = None
    for match in _STATUS.finditer(line):
        keyword = match.group(1).lower()
        if best is None or _STATUS_RANK[keyword] > _STATUS_RANK[best[0]]:
            best = (keyword, match.group(2).strip())
    return best
