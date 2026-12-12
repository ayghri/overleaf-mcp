"""Unit tests for HTTP session cookie scoping, CSRF retry, and auth expiry."""

import json

import httpx
import pytest

from overleaf_mcp.config import Config
from overleaf_mcp.session import AuthError
from overleaf_mcp.session import OverleafHTTPError
from overleaf_mcp.session import OverleafSession
from overleaf_mcp.session import _cookie_matches_host
from overleaf_mcp.session import parse_json_meta


def _make_config(tmp_path, base_url: str, cookies: list[dict]) -> Config:
    storage = tmp_path / "storage_state.json"
    storage.write_text(json.dumps({"cookies": cookies}), encoding="utf-8")
    return Config(
        base_url=base_url,
        email="",
        password="",
        project_id="",
        agent_id="test",
        config_dir=tmp_path / "cfg",
        state_dir=tmp_path / "state",
        storage_state=storage,
    )


def test_cookie_matches_host_respects_dns_boundaries():
    assert _cookie_matches_host(".overleaf.com", "www.overleaf.com") is True
    assert _cookie_matches_host("overleaf.com", "www.overleaf.com") is True
    assert _cookie_matches_host("overleaf.lab.edu", "overleaf.lab.edu") is True
    assert _cookie_matches_host(".lab.edu", "overleaf.lab.edu") is True
    # Suffix spoofing must be rejected.
    assert _cookie_matches_host("overleaf.com", "evil-overleaf.com") is False
    assert _cookie_matches_host("evil-overleaf.com", "www.overleaf.com") is False
    assert _cookie_matches_host("", "www.overleaf.com") is False


def test_session_supports_self_hosted_overleaf_and_scopes_cookies(tmp_path):
    # Regression for Bug #5: self-hosted Overleaf uses its own domain and may
    # use sharelatex.sid rather than overleaf_session2.
    cfg = _make_config(
        tmp_path,
        "https://overleaf.university.edu",
        [
            {
                "name": "sharelatex.sid",
                "value": "self-hosted-cookie",
                "domain": "overleaf.university.edu",
                "path": "/",
            },
            {
                "name": "other",
                "value": "should-not-load",
                "domain": "evil.example.com",
                "path": "/",
            },
        ],
    )
    session = OverleafSession(cfg)
    try:
        names = [cookie.name for cookie in session.http.cookies.jar]
        assert names == ["sharelatex.sid"]
    finally:
        session.close()


def test_session_overleaf_com_requires_session_cookie_and_rejects_bad_file(
    tmp_path,
):
    cfg_missing_cookie = _make_config(
        tmp_path,
        "https://www.overleaf.com",
        [{"name": "other", "value": "1", "domain": ".overleaf.com", "path": "/"}],
    )
    with pytest.raises(AuthError, match="overleaf_session2"):
        OverleafSession(cfg_missing_cookie)

    cfg_missing_file = Config(
        base_url="https://www.overleaf.com",
        email="",
        password="",
        project_id="",
        agent_id="test",
        config_dir=tmp_path / "cfg",
        state_dir=tmp_path / "state",
        storage_state=tmp_path / "nope.json",
    )
    with pytest.raises(AuthError, match="No session"):
        OverleafSession(cfg_missing_file)


def test_parse_json_meta_decodes_html_entities_and_errors_on_bad_json():
    page = (
        '<meta name="ol-notifications" data-type="json" '
        'content="[{&quot;templateKey&quot;:&quot;notification_project_invite&quot;}]">'
    )
    assert parse_json_meta(page, "ol-notifications") == [
        {"templateKey": "notification_project_invite"}
    ]
    assert parse_json_meta(page, "missing") is None
    with pytest.raises(ValueError, match="Invalid JSON"):
        parse_json_meta('<meta name="bad" content="{broken">', "bad")


def test_post_json_refreshes_csrf_once_on_403_and_handles_auth_expiry(tmp_path):
    cfg = _make_config(
        tmp_path,
        "https://www.overleaf.com",
        [
            {
                "name": "overleaf_session2",
                "value": "tok",
                "domain": ".overleaf.com",
                "path": "/",
            }
        ],
    )
    dashboard_tokens = iter(["token-1", "token-2"])
    seen_csrf: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/project":
            tok = next(dashboard_tokens)
            html = (
                f'<meta name="ol-csrfToken" content="{tok}">'
                '<meta name="ol-user_id" content="uid-1">'
            )
            return httpx.Response(200, text=html)
        if request.url.path == "/api/project":
            seen_csrf.append(request.headers["X-CSRF-Token"])
            if len(seen_csrf) == 1:
                return httpx.Response(403, text="invalid csrf")
            return httpx.Response(200, json={"projects": []})
        if request.url.path == "/expired-redirect":
            return httpx.Response(302, headers={"location": "/login?next=/"})
        if request.url.path == "/expired-401":
            return httpx.Response(401)
        if request.url.path == "/rate-limited":
            return httpx.Response(429)
        raise AssertionError(f"unexpected {request.url}")

    session = OverleafSession(cfg)
    session.http = httpx.Client(
        base_url=cfg.base_url,
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    try:
        response = session.post_json("/api/project", {})
        assert response.status_code == 200
        assert seen_csrf == ["token-1", "token-2"]
        assert session.user_id() == "uid-1"

        with pytest.raises(AuthError, match="Session expired"):
            session.get("/expired-redirect")
        with pytest.raises(AuthError, match="Session expired"):
            session.get("/expired-401")

        # 429 is NOT treated as an AuthError by session.get.
        limited = session.get("/rate-limited")
        assert limited.status_code == 429

        # stream_get also detects expired sessions.
        with (
            pytest.raises(AuthError, match="Session expired"),
            session.stream_get("/expired-401"),
        ):
            pass
    finally:
        session.close()


def test_dashboard_non_200_raises_overleaf_http_error(tmp_path):
    cfg = _make_config(
        tmp_path,
        "https://www.overleaf.com",
        [
            {
                "name": "overleaf_session2",
                "value": "tok",
                "domain": ".overleaf.com",
                "path": "/",
            }
        ],
    )
    session = OverleafSession(cfg)
    session.http = httpx.Client(
        base_url=cfg.base_url,
        transport=httpx.MockTransport(lambda _req: httpx.Response(503)),
        follow_redirects=False,
    )
    try:
        with pytest.raises(OverleafHTTPError) as exc_info:
            session.csrf_token()
        assert exc_info.value.status_code == 503
    finally:
        session.close()
