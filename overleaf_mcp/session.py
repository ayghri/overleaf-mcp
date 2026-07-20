"""HTTP session backed by the persisted Overleaf browser cookies.

The HTTP operations (project list, compile, log/PDF fetch) use the
`overleaf_session2` cookie captured during login; the realtime websocket
(editor.py) reuses the same cookies. A fresh CSRF token is scraped from the
dashboard when needed.
"""

import json
import re
import time

import httpx

from .config import Config

_CSRF_PATTERN = re.compile(r'name="ol-csrfToken"\s+content="([^"]+)"')
_CSRF_TTL_SECONDS = 300
_REDIRECT_CODES = (301, 302, 303, 307, 308)


class AuthError(RuntimeError):
    """The saved session is missing or has expired."""


class OverleafSession:
    """A cookie-authenticated HTTP client for one Overleaf account."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._csrf_token: str | None = None
        self._csrf_fetched_at = 0.0

        if not cfg.storage_state.exists():
            raise AuthError(
                f"No session at {cfg.storage_state}. Run `overleaf-mcp-login` first."
            )
        saved = json.loads(cfg.storage_state.read_text())
        cookies = {
            cookie["name"]: cookie["value"]
            for cookie in saved.get("cookies", [])
            if cookie["domain"].endswith("overleaf.com")
        }
        if "overleaf_session2" not in cookies:
            raise AuthError(
                "Session file has no overleaf_session2 cookie; re-login."
            )

        self.http = httpx.Client(
            base_url=cfg.base_url,
            cookies=cookies,
            timeout=httpx.Timeout(60.0),
            follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0 (overleaf-mcp)"},
        )

    def close(self) -> None:
        self.http.close()

    def get(self, url: str, **kwargs) -> httpx.Response:
        response = self.http.get(url, **kwargs)
        self._raise_if_unauthenticated(response)
        return response

    def post_json(self, url: str, payload: dict, **kwargs) -> httpx.Response:
        headers = {
            "X-CSRF-Token": self.csrf_token(),
            "Content-Type": "application/json",
        }
        headers.update(kwargs.pop("headers", {}))
        response = self.http.post(url, headers=headers, json=payload, **kwargs)
        self._raise_if_unauthenticated(response)
        return response

    def csrf_token(self, force: bool = False) -> str:
        """Return a cached CSRF token, refetching it from the dashboard as needed.

        The dashboard carries the token and needs no project id, so this works
        even before a project has been selected.
        """
        fresh = time.time() - self._csrf_fetched_at < _CSRF_TTL_SECONDS
        if not force and self._csrf_token and fresh:
            return self._csrf_token

        response = self.http.get("/project")
        self._raise_if_unauthenticated(response)
        response.raise_for_status()
        match = _CSRF_PATTERN.search(response.text)
        if not match:
            raise AuthError(
                "Could not find CSRF token; session likely expired."
            )
        self._csrf_token = match.group(1)
        self._csrf_fetched_at = time.time()
        return self._csrf_token

    def _raise_if_unauthenticated(self, response: httpx.Response) -> None:
        redirected_to_login = (
            response.status_code in _REDIRECT_CODES
            and "/login" in response.headers.get("location", "")
        )
        if redirected_to_login or response.status_code == 401:
            raise AuthError("Session expired. Re-run `overleaf-mcp-login`.")
