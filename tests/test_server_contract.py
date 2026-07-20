"""Tests for the compact, reviewer-safe MCP tool contract."""

import overleaf_mcp.server as server


def test_global_instructions_are_not_exported_per_tool():
    assert getattr(server.mcp, "instructions", None) is None


def test_workflow_help_carries_shared_reviewer_contract_once():
    help_text = server.workflow_help()
    assert help_text["mode"] == "review"
    assert any("tracked suggestion" in rule for rule in help_text["rules"])
    assert any("cannot create files" in rule for rule in help_text["rules"])


def test_create_file_requests_owner_action():
    result = server.create_file("sections/new.tex")
    assert result["created"] is False
    assert result["requires_owner_action"] is True
    assert "Ask the user" in result["message"]
    assert "sections/new.tex" in result["message"]
