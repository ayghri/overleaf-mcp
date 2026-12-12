"""Unit tests for auth permissions, GitHub issue builder, and MCP server."""

import asyncio
import os
import stat
import sys
import types
from pathlib import Path
from urllib.parse import quote

import pytest

from overleaf_mcp import server
from overleaf_mcp.auth import interactive_login
from overleaf_mcp.github import ISSUE_REPO
from overleaf_mcp.github import build_issue

# ---------- auth.py ----------


def test_interactive_login_sets_restrictive_permissions_and_skips_empty_prefill(
    tmp_path, monkeypatch
):
    filled: list[tuple[str, str]] = []
    browser_closed = False

    class _FakePage:
        url = "https://www.overleaf.com/project"

        async def goto(self, _url, **_kw):
            return None

        async def fill(self, selector, value, **_kw):
            filled.append((selector, value))

        async def evaluate(self, _script):
            return "user-123"

        async def wait_for_timeout(self, _ms):
            return None

    class _FakeContext:
        async def new_page(self):
            return _FakePage()

        async def storage_state(self, path: str):
            Path(path).write_text('{"cookies": []}', encoding="utf-8")

    class _FakeBrowser:
        async def new_context(self, **_kw):
            return _FakeContext()

        async def close(self):
            nonlocal browser_closed
            browser_closed = True

    class _FakePlaywright:
        class chromium:
            @staticmethod
            async def launch(**_kw):
                return _FakeBrowser()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    fake_pkg = types.ModuleType("playwright")
    fake_async = types.ModuleType("playwright.async_api")
    fake_async.async_playwright = lambda: _FakePlaywright()
    monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_async)

    dest = tmp_path / "auth" / "storage_state.json"
    saved = asyncio.run(
        interactive_login("https://www.overleaf.com/", "", "", dest, timeout_s=5)
    )
    assert saved == dest
    assert filled == []  # Empty credentials do not trigger page.fill.
    assert browser_closed is True
    if os.name == "posix":
        assert stat.S_IMODE(dest.stat().st_mode) == 0o600
        assert stat.S_IMODE(dest.parent.stat().st_mode) == 0o700


# ---------- github.py ----------


def test_build_issue_formats_safely_offline():
    issue = build_issue(
        title="a & 'b'",
        body="Repro: cursor at 782",
        kind="feature",
        version="0.1.0",
        python="3.12.1",
        platform_str="Darwin",
        extra_labels=["enhancement", "editor"],
    )
    assert issue["submitted"] is False
    assert issue["repo"] == ISSUE_REPO
    assert issue["labels"] == ["enhancement", "editor"]
    encoded_title = quote("a & 'b'")
    assert f"title={encoded_title}" in issue["url"]
    assert "project" not in issue["body"].lower()
    assert "--label enhancement,editor" in issue["gh_command"]


# ---------- server.py contract ----------


def test_server_contract_tools(tmp_path, monkeypatch):
    assert getattr(server.mcp, "instructions", None) is None

    help_text = server.workflow_help()
    assert help_text["mode"] == "review"
    assert any("tracked suggestion" in rule for rule in help_text["rules"])

    created = server.create_file("sections/new.tex")
    assert created["created"] is False
    assert created["requires_owner_action"] is True
    assert "sections/new.tex" in created["message"]

    with pytest.raises(ValueError, match="must not be empty"):
        server.create_file("   ")
    with pytest.raises(ValueError, match="non-empty title and body"):
        server.report_issue(" ", "body")

    # screenshot(save_to_path=True) scopes paths by project id.
    fake_cfg = types.SimpleNamespace(state_dir=tmp_path / "state")
    fake_client = types.SimpleNamespace(
        cfg=fake_cfg,
        project_id="proj-42",
        screenshot=lambda page=1, dpi=130: b"\x89PNGdata",
        compile=lambda **_kw: types.SimpleNamespace(
            status="success", build_id="b1", output_files=[]
        ),
        page_count=lambda: (_ for _ in ()).throw(FileNotFoundError("no pdf")),
        get_logs=lambda _k: {
            "errors": [],
            "error_count": 0,
            "warning_count": 0,
        },
    )
    monkeypatch.setattr(server, "client", lambda: fake_client)

    shot = server.screenshot(page=2, dpi=100, save_to_path=True)
    assert Path(shot["saved_to"]) == (
        tmp_path / "state" / "downloads" / "proj-42" / "page2.png"
    )
    assert Path(shot["saved_to"]).read_bytes() == b"\x89PNGdata"

    # compile_project tolerates missing PDF even on status=="success".
    comp = server.compile_project()
    assert comp["status"] == "success"
    assert comp["pages"] is None


def test_main_exits_cleanly_on_invalid_agent_id(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["overleaf-mcp", "--agent-id", "../bad"])
    with pytest.raises(SystemExit) as exc_info:
        server.main()
    assert exc_info.value.code == 1
    assert "Invalid agent_id" in capsys.readouterr().err


def test_mcp_tool_preserves_domain_error_messages_as_tool_error():
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match="path must not be empty"):
        asyncio.run(server.mcp.call_tool("create_file", {"path": "   "}))
