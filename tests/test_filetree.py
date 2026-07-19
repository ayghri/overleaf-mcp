"""Unit tests for live file-tree events keeping both doc maps consistent.

A `reciveNewDoc` (or rename/remove) must update BOTH `_doc_id_by_path` and its
reverse `_path_by_doc_id`, the same as a full re-index. If only the forward map
updates, cursor ops (which resolve `_path_by_doc_id[cursor.doc_id]`) fail on the
new doc until reconnect — the bug this guards against.
"""

from overleaf_mcp.editor import OverleafEditor


def _editor():
    ed = OverleafEditor.__new__(OverleafEditor)  # no connection
    ed._folder_path_by_id = {"ROOT": "", "F1": "sections"}
    ed._entries = []
    ed._doc_id_by_path = {}
    ed._path_by_doc_id = {}
    ed._live_docs = {}
    return ed


def _assert_maps_consistent(ed):
    # Every forward entry has a matching reverse entry, and vice versa.
    assert ed._doc_id_by_path == {p: d for d, p in ed._path_by_doc_id.items()}


def test_new_doc_updates_both_maps():
    ed = _editor()
    ed._on_filetree_event("reciveNewDoc", ["ROOT", {"_id": "D1", "name": "plan.md"}])
    assert ed._doc_id_by_path["plan.md"] == "D1"
    assert ed._path_by_doc_id["D1"] == "plan.md"   # the regression: reverse map set
    _assert_maps_consistent(ed)


def test_new_doc_in_subfolder():
    ed = _editor()
    ed._on_filetree_event("reciveNewDoc", ["F1", {"_id": "D2", "name": "intro.tex"}])
    assert ed._doc_id_by_path["sections/intro.tex"] == "D2"
    assert ed._path_by_doc_id["D2"] == "sections/intro.tex"
    _assert_maps_consistent(ed)


def test_new_binary_file_not_in_doc_maps():
    ed = _editor()
    ed._on_filetree_event("reciveNewFile", ["ROOT", {"_id": "B1", "name": "fig.png"}])
    assert "fig.png" not in ed._doc_id_by_path
    assert "B1" not in ed._path_by_doc_id
    assert any(e["path"] == "fig.png" and e["type"] == "binary" for e in ed._entries)


def test_rename_keeps_both_maps_consistent():
    ed = _editor()
    ed._on_filetree_event("reciveNewDoc", ["ROOT", {"_id": "D1", "name": "plan.md"}])
    ed._rename_entity("D1", "plan-final.md")
    assert "plan.md" not in ed._doc_id_by_path
    assert ed._doc_id_by_path["plan-final.md"] == "D1"
    assert ed._path_by_doc_id["D1"] == "plan-final.md"
    _assert_maps_consistent(ed)


def test_remove_clears_both_maps():
    ed = _editor()
    ed._on_filetree_event("reciveNewDoc", ["ROOT", {"_id": "D1", "name": "plan.md"}])
    ed._live_docs["D1"] = {"lines": [], "version": 0}
    ed._remove_entity("D1")
    assert "plan.md" not in ed._doc_id_by_path
    assert "D1" not in ed._path_by_doc_id
    assert "D1" not in ed._live_docs
    assert all(e["id"] != "D1" for e in ed._entries)
    _assert_maps_consistent(ed)
