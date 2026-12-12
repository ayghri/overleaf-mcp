"""Unit tests for %%bot command parsing, status flipping, and long-poll inbox."""

import threading

from overleaf_mcp.client import OverleafClient
from overleaf_mcp.commands import find_status_keyword_span
from overleaf_mcp.commands import parse_command_blocks
from overleaf_mcp.editor import OverleafEditor
from overleaf_mcp.textops import apply_text_ops
from overleaf_mcp.textops import ops_from_utf16


def _block(*body: str) -> list[str]:
    return ["intro line", *body, "outro line"]


# ---------- parse_command_blocks & find_status_keyword_span ----------


def test_parse_basic_routing_case_and_priority():
    lines = _block(
        "%%bot: Fox",
        "%%todo: rewrite this",
        "region line 1",
        "region line 2",
        "%%end bot: FOX",
    )
    assert parse_command_blocks(lines, "cat") == []
    (block,) = parse_command_blocks(lines, "fox")
    assert block["status"] == "todo"
    assert block["task"] == "rewrite this"
    assert block["bot_line"] == 2
    assert block["status_line"] == 3
    assert block["end_line"] == 6
    assert block["region_start_line"] == 4
    assert block["region_end_line"] == 5
    assert block["region_text"] == "region line 1\nregion line 2"

    # Highest status priority wins (e.g., struck todo next to doing).
    mixed = _block(
        "%%bot: fox",
        "%%todo: task",
        "%%doing: task",
        "body",
        "%%end bot: fox",
    )
    assert parse_command_blocks(mixed, "fox")[0]["status"] == "doing"


def test_unterminated_block_does_not_swallow_following_valid_block():
    lines = [
        "%%bot: fox",
        "%%todo: abandoned draft",
        "random text",
        "%%bot: fox",
        "%%todo: real task",
        "real region",
        "%%end bot: fox",
    ]
    (block,) = parse_command_blocks(lines, "fox")
    assert block["task"] == "real task"
    assert block["bot_line"] == 4
    assert block["region_text"] == "real region"


def test_find_status_keyword_span_ignores_substrings_outside_directive():
    line = "% Mastodon note %%todo: finish doing the proof"
    span = find_status_keyword_span(line, "todo")
    assert span is not None
    assert line[span[0] : span[1]] == "todo"
    assert line[span[0] - 2 : span[1] + 1] == "%%todo:"
    assert find_status_keyword_span(line, "doing") is None


# ---------- _flip_status (claim_command / complete_command) ----------


class _InboxFakeEditor(OverleafEditor):
    """Minimal live editor for testing _flip_status and wait_for_command."""

    def __init__(self, tmp_path, text: str):
        from overleaf_mcp.config import Config

        cfg = Config(
            base_url="https://www.overleaf.com",
            email="",
            password="",
            project_id="p1",
            agent_id="fox",
            config_dir=tmp_path / "cfg",
            state_dir=tmp_path / "state",
            storage_state=tmp_path / "state" / "auth" / "storage_state.json",
        )
        super().__init__(session=None, cfg=cfg, project_id="p1")
        self.user_id = "bot-uid"
        self.server_text = text
        self.server_version = 1
        self.project = {
            "rootFolder": [
                {
                    "_id": "ROOT",
                    "docs": [{"_id": "d1", "name": "main.tex"}],
                    "fileRefs": [],
                    "folders": [],
                }
            ]
        }
        self._tree.index(self.project)
        self.on_before_submit_lock = None

    def _send_raw(self, frame: str) -> None:
        return None

    def _emit(self, name: str, args: list, timeout: float = 20.0):
        if name == "joinDoc":
            return [
                None,
                self.server_text.split("\n"),
                self.server_version,
                [],
                {"changes": [], "comments": []},
            ]
        if name == "applyOtUpdate":
            doc_id, update = args

            def deliver():
                local_ops = ops_from_utf16(self.server_text, update["op"])
                self.server_text = apply_text_ops(
                    self.server_text, local_ops, strict=True
                )
                v = self.server_version
                self.server_version += 1
                self._on_ot_update({"doc": doc_id, "v": v})

            threading.Thread(target=deliver, daemon=True).start()
            return [None]
        raise AssertionError(name)

    def push_remote_prefix(self, prefix: str):
        self.server_text = prefix + self.server_text
        v = self.server_version
        self.server_version += 1
        self._on_ot_update(
            {
                "doc": "d1",
                "v": v,
                "op": [{"p": 0, "i": prefix}],
                "meta": {"user_id": "human"},
            }
        )


def _inbox_client(editor: _InboxFakeEditor) -> OverleafClient:
    client = OverleafClient.__new__(OverleafClient)
    client.agent_id = "fox"
    client._delivered = set()
    client._editor = editor
    client.editor = lambda: editor
    return client


def test_claim_and_complete_do_not_corrupt_mastodon_or_drift_under_concurrent_edit(
    tmp_path,
):
    # Regression for Bug #4:
    # 1) "todo" inside "Mastodon" must not be rewritten.
    # 2) Concurrent insert before the marker must not shift offsets into garbage.
    initial = (
        "header line\n"
        "%%bot: fox\n"
        "% Mastodon %%todo: tighten this\n"
        "Original paragraph.\n"
        "%%end bot: fox\n"
    )
    ed = _InboxFakeEditor(tmp_path, initial)
    ed._doc("main.tex")
    client = _inbox_client(ed)

    # Human inserts a whole new section above the task right before claim.
    ed.push_remote_prefix("\\section{New}\nExtra words here.\n")

    claimed = client.claim_command("main.tex")
    assert claimed["status"] == "doing"
    assert "% Mastodon %%doing: tighten this" in ed.server_text
    assert "Masdoingn" not in ed.server_text

    completed = client.complete_command("main.tex")
    assert completed["status"] == "done"
    assert "% Mastodon %%done: tighten this" in ed.server_text


def test_wait_for_command_allows_retasking_same_phrase_and_exits_on_disconnect(
    tmp_path,
):
    initial = (
        "%%bot: fox\n"
        "%%todo: tighten\n"
        "Paragraph A.\n"
        "%%end bot: fox\n"
    )
    ed = _InboxFakeEditor(tmp_path, initial)
    ed._doc("main.tex")
    client = _inbox_client(ed)

    # First delivery returns the open todo.
    first = client.wait_for_command(timeout_seconds=1.0)
    assert len(first["commands"]) == 1

    # Claim and complete it so it drops out of active todos.
    client.claim_command("main.tex")
    client.complete_command("main.tex")

    # Wait on a background thread; when a NEW todo with the SAME task phrase
    # arrives later, it must be delivered rather than ignored forever.
    def add_second_task():
        pos = len(ed.server_text)
        new_block = (
            "\n%%bot: fox\n%%todo: tighten\nParagraph B.\n%%end bot: fox\n"
        )
        ed.server_text += new_block
        v = ed.server_version
        ed.server_version += 1
        ed._on_ot_update(
            {
                "doc": "d1",
                "v": v,
                "op": [{"p": pos, "i": new_block}],
                "meta": {"user_id": "human"},
            }
        )

    threading.Timer(0.05, add_second_task).start()
    second = client.wait_for_command(timeout_seconds=2.0)
    assert len(second["commands"]) == 1
    assert second["commands"][0]["region_text"] == "Paragraph B."

    # Closing the connection immediately wakes wait_for_command.
    threading.Timer(0.05, ed.close).start()
    ended = client.wait_for_command(timeout_seconds=5.0)
    assert ended["timed_out"] is True
    assert ended["commands"] == []
