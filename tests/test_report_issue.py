"""Unit tests for GitHub issue assembly (overleaf_mcp.client._build_issue).

The report_issue tool must be pure/offline: it formats an issue and never submits
it or leaks sensitive data (project ids, document content).
"""

from urllib.parse import quote

from overleaf_mcp.github import ISSUE_REPO
from overleaf_mcp.github import build_issue


def _issue(**kw):
    args = dict(
        title="select_to_text selects backward",
        body="Repro: ...",
        kind="bug",
        version="0.1.0",
        python="3.12.1",
        platform_str="Linux-6.12",
    )
    args.update(kw)
    return build_issue(**args)


def test_kind_maps_to_label():
    assert _issue(kind="bug")["labels"] == ["bug"]
    assert _issue(kind="feature")["labels"] == ["enhancement"]
    assert _issue(kind="question")["labels"] == ["question"]
    assert _issue(kind="wat")["labels"] == ["bug"]  # unknown -> bug


def test_extra_labels_merged_without_dupes():
    out = _issue(kind="bug", extra_labels=["bug", "editor", "urgent"])
    assert out["labels"] == ["bug", "editor", "urgent"]


def test_body_has_user_text_and_env_but_no_sensitive_data():
    out = _issue(body="Repro: cursor at 782")
    assert "Repro: cursor at 782" in out["body"]
    assert "overleaf-mcp: 0.1.0" in out["body"]
    assert "python: 3.12.1" in out["body"]
    assert "platform: Linux-6.12" in out["body"]
    # No project id / document content is injected by the builder.
    assert "project" not in out["body"].lower()


def test_not_submitted_and_targets_repo():
    out = _issue()
    assert out["submitted"] is False
    assert out["repo"] == ISSUE_REPO


def test_url_is_prefilled_and_encoded():
    out = _issue(title="a & b")
    assert out["url"].startswith("https://github.com/ayghri/overleaf-mcp/issues/new?")
    assert f"title={quote('a & b')}" in out["url"]
    assert "labels=bug" in out["url"]


def test_gh_command_present_and_quoted():
    out = _issue(title="has 'quotes'")
    assert out["gh_command"].startswith(f"gh issue create --repo {ISSUE_REPO}")
    assert "--label bug" in out["gh_command"]
    # shlex-quoted so the title with a quote is safe to paste into a shell.
    assert "has '\"'\"'quotes'\"'\"'" in out["gh_command"] or "'has '" in out["gh_command"]
