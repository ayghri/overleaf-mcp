"""Unit tests for the in-document task-block parser (overleaf_mcp.commands).

Covers the multi-agent inbox contract: a block routes only to its named bot,
matching is case-insensitive, the highest-priority status in a block wins (so a
tracked-change flip from todo->doing reads as doing), and an unterminated block
is ignored.
"""

from overleaf_mcp.commands import parse_command_blocks


def _block(*body):
    return ["intro line", *body, "outro line"]


def test_basic_todo_block():
    lines = _block(
        "%%bot: fox",
        "%%todo: rewrite this",
        "region line 1",
        "region line 2",
        "%%end bot: fox",
    )
    (block,) = parse_command_blocks(lines, "fox")
    assert block["status"] == "todo"
    assert block["task"] == "rewrite this"
    assert block["bot_line"] == 2
    assert block["status_line"] == 3
    assert block["end_line"] == 6
    assert block["region_start_line"] == 4
    assert block["region_end_line"] == 5
    assert block["region_text"] == "region line 1\nregion line 2"


def test_only_matches_named_bot():
    lines = _block("%%bot: fox", "%%todo: x", "r", "%%end bot: fox")
    assert parse_command_blocks(lines, "cat") == []
    assert len(parse_command_blocks(lines, "fox")) == 1


def test_bot_id_match_is_case_insensitive():
    lines = _block("%%bot: Fox", "%%todo: x", "r", "%%end bot: FOX")
    assert len(parse_command_blocks(lines, "fox")) == 1


def test_status_priority_within_block():
    # Both a todo and a doing marker present (e.g. mid tracked-change flip):
    # the higher-ranked status wins.
    lines = _block(
        "%%bot: fox",
        "%%todo: the task",
        "%%doing: the task",
        "region",
        "%%end bot: fox",
    )
    (block,) = parse_command_blocks(lines, "fox")
    assert block["status"] == "doing"


def test_filter_by_status_argument_is_caller_side():
    # parse returns all; callers filter. Here we just confirm 'done' is read.
    lines = _block("%%bot: fox", "%%done: shipped", "r", "%%end bot: fox")
    (block,) = parse_command_blocks(lines, "fox")
    assert block["status"] == "done"


def test_unterminated_block_is_ignored():
    lines = ["%%bot: fox", "%%todo: x", "region with no end marker"]
    assert parse_command_blocks(lines, "fox") == []


def test_two_blocks_in_order():
    lines = [
        "%%bot: fox", "%%todo: first", "r1", "%%end bot: fox",
        "filler",
        "%%bot: fox", "%%doing: second", "r2", "%%end bot: fox",
    ]
    blocks = parse_command_blocks(lines, "fox")
    assert [b["task"] for b in blocks] == ["first", "second"]
    assert [b["status"] for b in blocks] == ["todo", "doing"]
