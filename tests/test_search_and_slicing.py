"""Unit tests for client-side search and line slicing (overleaf_mcp.client).

search() runs over the live in-memory docs, so it is exercised here against a
stub editor (no network). Covers substring/regex/ignore_case matching, doc
scoping, context windows, and the max_results/truncated cap. Also covers
_select_lines, the whole-file vs range slicer behind read_file.
"""

import pytest

from overleaf_mcp.client import OverleafClient
from overleaf_mcp.client import _select_lines


class _StubEditor:
    """Minimal editor exposing what search() needs, no connection."""

    _docs = {
        "paper.tex": ["\\section{Intro}", "We study FP4 kernels.", "FP4 is hard."],
        "references.bib": ["@article{fp4, title={FP4}}"],
        "sections/01_intro.tex": ["alpha token here"],
        "sections/02_method.tex": ["beta token here"],
    }

    def entries(self):
        return [
            {"path": "paper.tex", "type": "doc", "id": "doc-1"},
            {"path": "references.bib", "type": "doc", "id": "doc-2"},
            {"path": "sections/01_intro.tex", "type": "doc", "id": "doc-3"},
            {"path": "sections/02_method.tex", "type": "doc", "id": "doc-4"},
            {"path": "logo.png", "type": "binary", "id": "file-1", "size": 42},
        ]

    def is_doc(self, path):
        return path in self._docs

    def live_doc(self, path):
        return (self._docs[path], 1)

    def doc_state(self, path, with_ranges=False):
        return (None, self._docs[path], 1, {})


@pytest.fixture
def client():
    c = OverleafClient.__new__(OverleafClient)  # skip __init__/network
    c.editor = lambda: _StubEditor()
    return c


def test_substring_across_docs(client):
    res = client.search("FP4")
    assert res["count"] == 3
    assert {h["doc"] for h in res["results"]} == {"paper.tex", "references.bib"}
    assert res["results"][0] == {"doc": "paper.tex", "line": 2, "text": "We study FP4 kernels."}


def test_ignore_case(client):
    res = client.search("intro", ignore_case=True)
    assert res["count"] == 1
    assert res["results"][0]["line"] == 1


def test_regex(client):
    res = client.search(r"FP4 is \w+", regex=True)
    assert res["count"] == 1
    assert res["results"][0]["text"] == "FP4 is hard."


def test_path_scope(client):
    res = client.search("FP4", path="references.bib")
    assert res["count"] == 1
    assert res["results"][0]["doc"] == "references.bib"


def test_bad_path_raises(client):
    with pytest.raises(FileNotFoundError):
        client.search("x", path="nope.tex")


def test_directory_prefix_scope(client):
    # path can be a directory prefix -> search every doc under it.
    res = client.search("token", path="sections")
    assert res["count"] == 2
    assert {h["doc"] for h in res["results"]} == {
        "sections/01_intro.tex", "sections/02_method.tex",
    }


def test_directory_prefix_trailing_slash(client):
    res = client.search("token", path="sections/")
    assert res["count"] == 2


def test_empty_directory_prefix_raises(client):
    with pytest.raises(FileNotFoundError):
        client.search("token", path="chapters")


def test_context_window(client):
    res = client.search("FP4 is hard", path="paper.tex", context=1)
    hit = res["results"][0]
    assert hit["before"] == ["We study FP4 kernels."]
    assert hit["after"] == []


def test_max_results_truncates(client):
    res = client.search("FP4", max_results=1)
    assert res["count"] == 1
    assert res["truncated"] is True


def test_no_match(client):
    res = client.search("nonexistent-token")
    assert res == {"query": "nonexistent-token", "count": 0, "truncated": False, "results": []}


def test_list_files_hides_internal_ids_by_default(client):
    compact = client.list_files()
    assert all("id" not in entry for entry in compact)
    assert compact[0] == {"path": "logo.png", "type": "binary", "size": 42}
    assert client.list_files(detail=True)[0]["id"] == "file-1"


# ---------- _select_lines ----------

def test_select_lines_whole_file():
    lines = ["a", "b", "c"]
    assert _select_lines(lines, None, None) == {"total_lines": 3, "content": "a\nb\nc"}


def test_select_lines_range_inclusive():
    lines = ["a", "b", "c", "d"]
    out = _select_lines(lines, 2, 3)
    assert out == {"total_lines": 4, "start_line": 2, "end_line": 3, "content": "b\nc"}


def test_select_lines_clamps_out_of_range():
    lines = ["a", "b"]
    out = _select_lines(lines, 0, 99)
    assert out["start_line"] == 1 and out["end_line"] == 2
    assert out["content"] == "a\nb"


# ---------- read_file default line cap (per-call token budget) ----------

def _read_client(lines):
    class _E:
        def is_doc(self, p):
            return True
        def live_doc(self, p):
            return (lines, 7)
        def entries(self):
            return [{"path": "big.tex", "type": "doc"}]
    c = OverleafClient.__new__(OverleafClient)
    c.editor = lambda: _E()
    return c


def test_read_file_pages_large_doc():
    from overleaf_mcp.client import _READ_PAGE_LINES
    lines = [f"line{i}" for i in range(_READ_PAGE_LINES * 2 + 10)]  # 3 pages
    client = _read_client(lines)
    p1 = client.read_file("big.tex")  # default page 1
    assert p1["page"] == 1 and p1["total_pages"] == 3
    assert p1["truncated"] is True and p1["next_page"] == 2
    assert p1["start_line"] == 1 and p1["end_line"] == _READ_PAGE_LINES
    p2 = client.read_file("big.tex", page=2)
    assert p2["start_line"] == _READ_PAGE_LINES + 1 and p2["next_page"] == 3
    p3 = client.read_file("big.tex", page=3)
    assert p3["page"] == 3 and "next_page" not in p3 and "truncated" not in p3


def test_read_file_small_doc_single_page():
    out = _read_client(["a", "b", "c"]).read_file("big.tex")
    assert out["page"] == 1 and out["total_pages"] == 1
    assert "truncated" not in out and "next_page" not in out


def test_read_file_explicit_range_bypasses_paging():
    from overleaf_mcp.client import _READ_PAGE_LINES
    lines = [f"L{i}" for i in range(_READ_PAGE_LINES + 50)]
    out = _read_client(lines).read_file("big.tex", start_line=5)
    assert "page" not in out and "truncated" not in out  # explicit -> full remainder


def test_read_file_character_budget_has_lossless_continuation():
    client = _read_client(["abcdef", "ghijkl"])
    first = client.read_file("big.tex", max_chars=5)
    assert first["content"] == "abcde"
    assert first["truncated"] is True and first["next_char"] == 5
    second = client.read_file("big.tex", max_chars=5, start_char=first["next_char"])
    assert second["content"] == "f\nghi"
    assert first["content"] + second["content"] == "abcdef\nghi"


def test_read_file_rejects_mixed_line_and_character_offsets():
    with pytest.raises(ValueError, match="cannot be combined"):
        _read_client(["abc"]).read_file(
            "big.tex", start_line=1, start_char=1, max_chars=1
        )
