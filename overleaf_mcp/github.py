"""Prepare (never submit) a GitHub issue for the overleaf-mcp project.

build_issue formats a filable issue with non-sensitive diagnostics (version,
python, platform — never a project id or document content) and returns a gh
command plus a prefilled URL. It makes no network call and touches no
credentials; the caller (or the user) submits it elsewhere.
"""

import shlex
from urllib.parse import quote

ISSUE_REPO = "ayghri/overleaf-mcp"
ISSUE_REPO_URL = "https://github.com/ayghri/overleaf-mcp"
ISSUE_KIND_LABELS = {"bug": "bug", "feature": "enhancement", "question": "question"}


def build_issue(
    title: str,
    body: str,
    kind: str,
    version: str,
    python: str,
    platform_str: str,
    extra_labels: list[str] | None = None,
) -> dict:
    """Assemble a GitHub issue payload (title/body/url/gh command). No network."""
    kind = (kind or "bug").strip().lower()
    labels = [ISSUE_KIND_LABELS.get(kind, "bug")]
    for label in extra_labels or []:
        if label and label not in labels:
            labels.append(label)
    full_body = (
        f"{body.strip()}\n\n"
        "---\n"
        "_Filed via the overleaf-mcp `report_issue` tool._\n\n"
        "### Environment\n"
        f"- overleaf-mcp: {version}\n"
        f"- python: {python}\n"
        f"- platform: {platform_str}\n"
    )
    label_csv = ",".join(labels)
    url = (
        f"{ISSUE_REPO_URL}/issues/new?title={quote(title)}"
        f"&body={quote(full_body)}&labels={quote(label_csv)}"
    )
    gh_command = (
        f"gh issue create --repo {ISSUE_REPO} --title {shlex.quote(title)} "
        f"--body {shlex.quote(full_body)} --label {shlex.quote(label_csv)}"
    )
    return {
        "repo": ISSUE_REPO,
        "title": title,
        "kind": kind,
        "labels": labels,
        "body": full_body,
        "url": url,
        "gh_command": gh_command,
        "submitted": False,
        "how_to_submit": (
            "This prepared the issue but did NOT submit it. To file it: run "
            "`gh_command` with the GitHub CLI or a GitHub agent/MCP, or open `url` "
            "in a browser to review and submit manually."
        ),
    }
