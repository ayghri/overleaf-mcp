"""Tests for document-aware review comment retrieval."""

import pytest

from overleaf_mcp.client import OverleafClient


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _Session:
    def __init__(self, payload):
        self.payload = payload
        self.requested = []

    def get(self, path):
        self.requested.append(path)
        return _Response(self.payload)


class _Editor:
    def entries(self):
        return [
            {"path": "main.tex", "type": "doc"},
            {"path": "chapter.tex", "type": "doc"},
            {"path": "plot.pdf", "type": "binary"},
        ]

    def is_doc(self, path):
        return path in {"main.tex", "chapter.tex"}

    def doc_state(self, path, with_ranges=False):
        docs = {
            "main.tex": (
                ["😀 alpha", "beta"],
                [{"id": "thread-1", "op": {"p": 3, "c": "alpha"}}],
            ),
            "chapter.tex": (
                ["gamma"],
                [{"id": "thread-2", "op": {"p": 0, "c": "gamma"}}],
            ),
        }
        lines, comments = docs[path]
        return ("doc-id", lines, 7, {"comments": comments})


@pytest.fixture
def client():
    threads = {
        "thread-1": {
            "messages": [{
                "id": "message-1",
                "content": "Please clarify this claim.",
                "timestamp": 123,
                "user_id": "advisor-id",
                "user": {
                    "first_name": "Claire",
                    "last_name": "Monteleoni",
                    "email": "claire@example.edu",
                },
            }],
        },
        "thread-2": {
            "messages": [{
                "content": "Already fixed.",
                "user_id": "other-id",
                "user": {"first_name": "Other"},
            }],
            "resolved": True,
        },
    }
    value = OverleafClient.__new__(OverleafClient)
    value._project_id = "project-id"
    value.session = _Session(threads)
    value.editor = lambda: _Editor()
    value._require_project = lambda: None
    return value


def test_lists_unresolved_comment_with_utf16_anchor_position(client):
    result = client.list_comments(path="main.tex")
    assert result["count"] == 1
    assert result["comments"][0] == {
        "id": "thread-1",
        "doc": "main.tex",
        "line": 1,
        "anchor": "alpha",
        "resolved": False,
        "messages": [{
            "author": "Claire Monteleoni",
            "content": "Please clarify this claim.",
        }],
    }
    assert client.session.requested == ["/project/project-id/threads"]


def test_scans_documents_and_filters_author_including_resolved(client):
    result = client.list_comments(
        author="claire", include_resolved=True, full=True
    )
    assert result["count"] == 1
    message = result["comments"][0]["messages"][0]
    assert message["author_id"] == "advisor-id"
    assert message["timestamp"] == 123


def test_resolved_threads_hidden_by_default(client):
    result = client.list_comments(path="chapter.tex")
    assert result["count"] == 0
    assert result["total_matches"] == 0


def test_rejects_missing_document_and_bad_limit(client):
    with pytest.raises(FileNotFoundError):
        client.list_comments(path="missing.tex")
    with pytest.raises(ValueError, match="at least 1"):
        client.list_comments(max_results=0)
