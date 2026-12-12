"""Unit tests for client features: projects, comments, search, files, logs, PDF."""

import contextlib
import threading
from pathlib import Path

import pymupdf
import pytest

from overleaf_mcp.client import _READ_PAGE_LINES
from overleaf_mcp.client import CompileResult
from overleaf_mcp.client import OverleafClient
from overleaf_mcp.client import _parse_latex_log
from overleaf_mcp.client import _safe_artifact_path
from overleaf_mcp.client import _select_lines
from overleaf_mcp.config import Config
from overleaf_mcp.session import AuthError
from overleaf_mcp.session import OverleafHTTPError

# ---------- Projects & Invitations ----------


class _Resp:
    def __init__(self, status_code: int, payload=None, *, content=b"", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.content = content
        self.headers = headers or {}

    def json(self):
        return self._payload

    def iter_bytes(self):
        # Emit small chunks to exercise streaming truncation.
        for offset in range(0, len(self.content), 4):
            yield self.content[offset : offset + 4]


class _InviteSession:
    def __init__(self, *, fail_auth: bool = False):
        self.accepted = False
        self.fail_auth = fail_auth
        self.posts: list[tuple[str, dict]] = []

    def dashboard_json(self, name: str):
        if self.fail_auth:
            raise AuthError("Session expired")
        assert name == "ol-notifications"
        return [
            {"templateKey": "other", "messageOpts": {}},
            {
                "_id": "n1",
                "templateKey": "notification_project_invite",
                "expires": "2026-08-20T00:00:00.000Z",
                "messageOpts": {
                    "projectId": "pending-p",
                    "projectName": "New Paper",
                    "userName": "Ada",
                    "token": "secret-token",
                },
            },
        ]

    def post_json(self, url: str, payload: dict):
        self.posts.append((url, payload))
        if url == "/api/project":
            projects = [
                {
                    "id": "joined-p",
                    "name": "Current Paper",
                    "accessLevel": "review",
                    "lastUpdated": "2026-07-19T00:00:00.000Z",
                }
            ]
            if self.accepted:
                projects.append(
                    {
                        "id": "pending-p",
                        "name": "New Paper",
                        "accessLevel": "review",
                        "lastUpdated": "2026-07-20T00:00:00.000Z",
                    }
                )
            return _Resp(200, {"projects": projects})
        if url == "/project/pending-p/invite/token/secret-token/accept":
            self.accepted = True
            return _Resp(302)
        raise AssertionError(f"unexpected POST {url}")


def _project_client(tmp_path, *, fail_auth: bool = False) -> OverleafClient:
    client = OverleafClient.__new__(OverleafClient)
    client.cfg = Config(
        base_url="https://www.overleaf.com",
        email="",
        password="",
        project_id="joined-p",
        agent_id="bot",
        config_dir=tmp_path / "cfg",
        state_dir=tmp_path / "state",
        storage_state=tmp_path / "state" / "auth" / "storage_state.json",
    )
    client.agent_id = "bot"
    client.session = _InviteSession(fail_auth=fail_auth)
    client._project_id = "joined-p"
    client._project_meta = {}
    client._delivered = {("main.tex", "t", "r")}
    client._read_versions = {"d1": 5}
    client._active_project_file = tmp_path / "state" / "agents" / "bot.project"
    client._editor_lock = threading.Lock()
    client._editor = None
    client._last_compile = None
    client._pdf_cache = None
    return client


def test_list_projects_accept_invite_and_set_project_auth_propagation(tmp_path):
    client = _project_client(tmp_path)
    projects = client.list_projects(detail=True)
    assert [project["status"] for project in projects] == ["pending", "joined"]
    assert "secret-token" not in repr(projects)

    with pytest.raises(PermissionError, match="accept_project_invite"):
        client.set_project("pending-p")

    accepted = client.accept_project_invite("pending-p")
    assert accepted["accepted"] is True
    assert accepted["status"] == "joined"

    already = client.accept_project_invite("joined-p")
    assert already["already_joined"] is True

    with pytest.raises(FileNotFoundError, match="No pending invitation"):
        client.accept_project_invite("missing-p")

    switched = client.set_project("pending-p")
    assert switched["selected"] is True
    assert client._delivered == set()
    assert client._read_versions == {}

    # set_project MUST NOT swallow AuthError.
    expired = _project_client(tmp_path, fail_auth=True)
    with pytest.raises(AuthError):
        expired.set_project("joined-p")


# ---------- Comments ----------


def test_list_comments_short_circuits_and_handles_utf16_anchors():
    ranges_calls: list[str] = []

    class _CommentEditor:
        def entries(self):
            return [
                {"path": "main.tex", "type": "doc"},
                {"path": "chapter.tex", "type": "doc"},
                {"path": "fig.png", "type": "binary"},
            ]

        def is_doc(self, path):
            return path in {"main.tex", "chapter.tex"}

        def ranges_state(self, path):
            ranges_calls.append(path)
            if path == "main.tex":
                return (
                    "😀 alpha\nbeta",
                    7,
                    {"comments": [{"id": "t1", "op": {"p": 2, "c": "alpha"}}]},
                )
            return (
                "gamma",
                3,
                {"comments": [{"id": "t2", "op": {"p": 0, "c": "gamma"}}]},
            )

    threads = {
        "t1": {
            "messages": [
                {
                    "id": "m1",
                    "content": "Clarify this.",
                    "timestamp": 123,
                    "user_id": "u1",
                    "user": {
                        "first_name": "Claire",
                        "last_name": "M",
                        "email": "claire@example.edu",
                    },
                }
            ]
        },
        "t2": {
            "messages": [{"content": "Fixed.", "user_id": "u2", "user": {}}],
            "resolved": True,
        },
    }

    client = OverleafClient.__new__(OverleafClient)
    client._project_id = "p1"
    client.session = type("_S", (), {"get": lambda self, _u: _Resp(200, threads)})()
    client.editor = lambda: _CommentEditor()

    # Non-matching author short-circuits with ZERO ranges_state calls!
    none_res = client.list_comments(author="nobody")
    assert none_res["count"] == 0
    assert ranges_calls == []

    # Matching unresolved thread t1 is found in main.tex and stops early without
    # scanning chapter.tex.
    res = client.list_comments()
    assert res["count"] == 1
    assert res["comments"][0]["line"] == 1
    assert res["comments"][0]["messages"][0]["author"] == "Claire M"
    assert ranges_calls == ["main.tex"]

    # include_resolved=True + full=True + max_results=1 exposes truncation and metadata.
    ranges_calls.clear()
    all_res = client.list_comments(include_resolved=True, full=True, max_results=1)
    assert all_res["count"] == 1
    assert all_res["total_matches"] == 2
    assert all_res["unresolved_count"] == 1
    assert all_res["truncated"] is True
    assert all_res["comments"][0]["position"] == 2
    assert all_res["comments"][0]["document_version"] == 7

    with pytest.raises(ValueError, match="at least 1"):
        client.list_comments(max_results=0)
    with pytest.raises(FileNotFoundError):
        client.list_comments(path="missing.tex")


def test_editor_reconnect_is_serialized_across_threads(tmp_path, monkeypatch):
    created = 0

    class _MockEditor:
        def __init__(self, _session, _cfg, project_id=None, read_versions=None):
            nonlocal created
            created += 1
            self.ws = object()
            self._closed = False
            self._recv_thread = type("_T", (), {"is_alive": lambda self: True})()
            self.read_versions = read_versions

        def connect(self):
            threading.Event().wait(0.03)

        def close(self):
            self._closed = True

    monkeypatch.setattr("overleaf_mcp.client.OverleafEditor", _MockEditor)

    client = _project_client(tmp_path)
    barrier = threading.Barrier(6)
    editors: list = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        ed = client.editor()
        with lock:
            editors.append(ed)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert created == 1
    assert len({id(ed) for ed in editors}) == 1


# ---------- Search, Read, Select Lines, Download ----------


class _SearchEditor:
    def __init__(self):
        self._docs = {
            "paper.tex": [
                "\\section{Intro}",
                "We study FP4 kernels " + "x" * 300,
                "FP4 is hard.",
            ],
            "sections/01.tex": ["alpha token"],
            "sections/02.tex": ["beta token"],
        }
        self.noted: list[tuple[str, int]] = []

    def entries(self):
        return [
            {"path": "paper.tex", "type": "doc", "id": "d1"},
            {"path": "sections/01.tex", "type": "doc", "id": "d2"},
            {"path": "sections/02.tex", "type": "doc", "id": "d3"},
            {"path": "fig/a/plot.png", "type": "binary", "id": "b1", "size": 10},
            {"path": "fig/b/plot.png", "type": "binary", "id": "b2", "size": 10},
        ]

    def is_doc(self, path):
        return path in self._docs

    def doc_state(self, path):
        return ("id", self._docs[path], 5)

    def note_read(self, path, version):
        self.noted.append((path, version))


def test_search_clips_context_and_sets_truncated_accurately():
    client = OverleafClient.__new__(OverleafClient)
    ed = _SearchEditor()
    client.editor = lambda: ed

    # Exact match count == max_results must NOT set truncated=True.
    exact = client.search("token", path="sections", max_results=2)
    assert exact["count"] == 2
    assert exact["truncated"] is False

    # More matches than max_results sets truncated=True.
    capped = client.search("token", path="sections/", max_results=1)
    assert capped["count"] == 1
    assert capped["truncated"] is True

    # Context lines are clipped to line_chars.
    ctx = client.search("FP4 is hard", path="paper.tex", context=1, line_chars=40)
    assert len(ctx["results"][0]["before"][0]) == 41  # 40 + ellipsis

    with pytest.raises(ValueError, match="at least 1"):
        client.search("x", max_results=0)
    with pytest.raises(FileNotFoundError):
        client.search("x", path="missing")


def test_select_lines_and_read_file_edge_cases():
    assert _select_lines(["a", "b", "c"], 1, 0)["content"] == ""
    assert _select_lines(["a", "b"], 0, 99)["content"] == "a\nb"
    assert _select_lines([], None, None)["content"] == ""

    lines = [f"line{i}" for i in range(_READ_PAGE_LINES * 2 + 5)]

    class _ReadEd:
        def entries(self):
            return [
                {"path": "big.tex", "type": "doc", "id": "d1"},
                {"path": "img.png", "type": "binary", "id": "b1", "size": 99},
            ]

        def doc_state(self, _path):
            return ("d1", lines, 3)

        def note_read(self, _path, _version):
            return None

    client = OverleafClient.__new__(OverleafClient)
    client.editor = lambda: _ReadEd()

    p1 = client.read_file("big.tex")
    assert p1["page"] == 1 and p1["total_pages"] == 3 and p1["next_page"] == 2
    p3 = client.read_file("big.tex", page=3)
    assert "truncated" not in p3

    w1 = client.read_file("big.tex", max_chars=7)
    w2 = client.read_file("big.tex", max_chars=7, start_char=w1["next_char"])
    assert w1["content"] + w2["content"] == "\n".join(lines)[:14]

    binary = client.read_file("img.png")
    assert binary["binary"] is True and binary["size"] == 99

    with pytest.raises(ValueError, match="cannot be combined"):
        client.read_file("big.tex", start_line=1, start_char=0)


def test_download_file_streams_with_cap_and_avoids_basename_collisions(tmp_path):
    class _StreamSession:
        def __init__(self, payloads):
            self.payloads = payloads

        @contextlib.contextmanager
        def stream_get(self, url: str):
            yield _Resp(
                200,
                content=self.payloads[url],
                headers={"content-type": "image/png"},
            )

    client = OverleafClient.__new__(OverleafClient)
    client.cfg = Config(
        base_url="https://www.overleaf.com",
        email="",
        password="",
        project_id="proj-A",
        agent_id="bot",
        config_dir=tmp_path / "cfg",
        state_dir=tmp_path / "state",
        storage_state=tmp_path / "state" / "auth" / "storage_state.json",
    )
    client._project_id = "proj-A"
    client.editor = lambda: _SearchEditor()
    client.session = _StreamSession(
        {
            "/project/proj-A/file/b1": b"AAAAAAAAAAAA",
            "/project/proj-A/file/b2": b"BBBBBBBBBBBB",
        }
    )

    out_a = client.download_file("fig/a/plot.png", max_bytes=6)
    out_b = client.download_file("fig/b/plot.png", max_bytes=12)

    assert out_a["saved_to"] != out_b["saved_to"]
    assert out_a["bytes"] == 6 and out_a["truncated"] is True
    assert out_b["bytes"] == 12 and out_b["truncated"] is False
    assert Path(out_a["saved_to"]).read_bytes() == b"AAAAAA"
    assert Path(out_b["saved_to"]).read_bytes() == b"BBBBBBBBBBBB"

    with pytest.raises(ValueError, match="text document"):
        client.download_file("paper.tex")
    with pytest.raises(ValueError, match="Invalid artifact path"):
        _safe_artifact_path(tmp_path, "../../..")


# ---------- Compile, Logs, PDF ----------


def test_parse_latex_log_handles_bang_file_line_and_wrapped_warnings():
    raw = (
        "This is pdfTeX\n"
        "./main.tex:42: Undefined control sequence.\n"
        "l.42 \\badcmd\n"
        "! LaTeX Error: Environment foo undefined.\n"
        "l.50 \\begin{foo}\n"
        "Package hyperref Warning: Token not allowed in a PDF string\n"
        "(hyperref)                removing `\\mathshift' on input line 77.\n"
        "LaTeX Warning: Reference `sec:intro' on page 2 undefined\n"
        "               on input line 88.\n"
        "Overfull \\hbox (12.3pt too wide) in paragraph at lines 90--92\n"
    )
    errors, warnings = _parse_latex_log(raw)
    assert len(errors) == 2
    assert errors[0]["file"] == "./main.tex"
    assert errors[0]["line"] == 42
    assert "Undefined control sequence" in errors[0]["message"]
    assert "Environment foo undefined" in errors[1]["message"]

    assert len(warnings) == 3
    assert "on input line 77." in warnings[0]["message"]
    assert "on input line 88." in warnings[1]["message"]
    assert warnings[2]["message"].startswith("Overfull")


def test_output_url_get_logs_and_pdf_screenshot():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hello Overleaf")
    pdf_bytes = doc.tobytes()
    doc.close()

    client = OverleafClient.__new__(OverleafClient)
    client._last_compile = CompileResult(
        status="success",
        build_id="b-1",
        output_files=[
            {"path": "output.pdf", "url": "/out/output.pdf?v=1"},
            {"path": "output.log", "url": "/out/output.log"},
        ],
        pdf_download_domain="https://compiles.overleaf.com",
        clsi_server_id="srv-1",
    )
    client._pdf_cache = None
    client.session = type(
        "_S",
        (),
        {
            "get": lambda self, url: _Resp(
                200,
                content=pdf_bytes if "output.pdf" in url else b"! Boom\nl.1\n",
            )
        },
    )()

    assert client._output_url("output.pdf") == (
        "https://compiles.overleaf.com/out/output.pdf?v=1&clsiserverid=srv-1"
    )
    assert client.page_count() == 1
    png = client.screenshot(page=1, dpi=72)
    assert png.startswith(b"\x89PNG")

    with pytest.raises(ValueError, match="out of range"):
        client.screenshot(page=2)
    with pytest.raises(ValueError, match="Invalid log kind"):
        client.get_logs("warnings")

    logs = client.get_logs("errors")
    assert logs["error_count"] == 1

    # Non-200 HTTP compile response raises OverleafHTTPError, not AuthError.
    client._project_id = "p1"
    client.ensure_present = lambda: None
    client.session = type(
        "_S2", (), {"post_json": lambda self, _u, _p: _Resp(504)}
    )()
    with pytest.raises(OverleafHTTPError) as exc_info:
        client.compile()
    assert exc_info.value.status_code == 504
