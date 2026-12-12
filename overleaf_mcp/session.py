"""HTTP session backed by persisted Overleaf browser cookies.

HTTP operations (project list, compile, log/PDF/file fetches) use the browser
cookies captured during login; the realtime WebSocket (``editor.py``) reuses
the same cookie jar. A fresh CSRF token is scraped from the dashboard when
needed and refreshed automatically on a 403 response.
"""

import contextlib
import json
import threading
import time
from collections.abc import Iterator
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from .config import Config

_CSRF_TTL_SECONDS = 300
_REDIRECT_CODES = (301, 302, 303, 307, 308)


class AuthError(RuntimeError):
    """The saved Overleaf session is missing or has expired."""


class OverleafHTTPError(RuntimeError):
    """Overleaf returned an unexpected non-auth HTTP status code."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class _MetaParser(HTMLParser):
    """Collects named ``<meta>`` tag content from an Overleaf HTML page."""

    def __init__(self):
        super().__init__()
        self.values: dict[str, str] = {}

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag != "meta":
            return
        attributes = dict(attrs)
        name = attributes.get("name")
        content = attributes.get("content")
        if name is not None and content is not None:
            self.values[name] = content


def parse_meta_tags(html: str) -> dict[str, str]:
    """Extracts ``name -> content`` pairs from ``<meta>`` tags in ``html``."""
    parser = _MetaParser()
    parser.feed(html)
    return parser.values


def parse_json_meta(html: str, name: str):
    """Extracts and JSON-decodes a named ``<meta>`` tag from ``html``.

    Args:
        html: Rendered Overleaf HTML document.
        name: Value of the ``<meta name=...>`` attribute.

    Returns:
        Decoded JSON value, or None if the meta tag is absent.

    Raises:
        ValueError: If the tag content is not valid JSON.
    """
    raw = parse_meta_tags(html).get(name)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(
            f"Invalid JSON in dashboard meta tag {name!r}"
        ) from error


def _cookie_matches_host(cookie_domain: str, host: str) -> bool:
    """Returns True if ``cookie_domain`` applies to ``host`` on a DNS boundary."""
    domain = cookie_domain.strip().lstrip(".").rstrip(".").lower()
    target = host.strip().rstrip(".").lower()
    if not domain or not target:
        return False
    return target == domain or target.endswith("." + domain)


def _is_overleaf_com(host: str) -> bool:
    target = host.strip().rstrip(".").lower()
    return target == "overleaf.com" or target.endswith(".overleaf.com")


def _load_cookies_for_host(saved: dict, host: str) -> httpx.Cookies:
    """Builds a domain-scoped cookie jar filtered to ``host``."""
    matched = [
        cookie
        for cookie in saved.get("cookies", [])
        if isinstance(cookie, dict)
        and isinstance(cookie.get("name"), str)
        and isinstance(cookie.get("value"), str)
        and isinstance(cookie.get("domain"), str)
        and _cookie_matches_host(cookie["domain"], host)
    ]
    names = {cookie["name"] for cookie in matched}
    if _is_overleaf_com(host):
        if "overleaf_session2" not in names:
            raise AuthError(
                "Session file has no overleaf_session2 cookie; re-login."
            )
    elif not matched:
        raise AuthError(
            f"Session file has no cookies for {host!r}; re-login."
        )

    jar = httpx.Cookies()
    for cookie in matched:
        raw_domain = cookie["domain"].strip().lower()
        clean_domain = raw_domain.lstrip(".")
        # If the cookie covers a parent domain of `host`, preserve the leading
        # dot so http.cookiejar matches `host` and sibling subdomains (e.g. CLSI).
        scoped_domain = (
            f".{clean_domain}"
            if raw_domain.startswith(".") or clean_domain != host.lower()
            else clean_domain
        )
        jar.set(
            cookie["name"],
            cookie["value"],
            domain=scoped_domain,
            path=cookie.get("path") or "/",
        )
    return jar


class OverleafSession:
    """Cookie-authenticated HTTP client for one Overleaf account."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._csrf_token: str | None = None
        self._csrf_fetched_at = 0.0
        self._user_id: str | None = None

        if not cfg.storage_state.exists():
            raise AuthError(
                f"No session at {cfg.storage_state}. "
                "Run `overleaf-mcp-login` first."
            )
        try:
            saved = json.loads(cfg.storage_state.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise AuthError(
                f"Unreadable session file at {cfg.storage_state}; "
                "re-run `overleaf-mcp-login`."
            ) from error
        if not isinstance(saved, dict):
            raise AuthError(
                f"Invalid session file at {cfg.storage_state}; "
                "re-run `overleaf-mcp-login`."
            )

        host = urlparse(cfg.base_url).hostname or ""
        cookies = _load_cookies_for_host(saved, host)
        self.http = httpx.Client(
            base_url=cfg.base_url,
            cookies=cookies,
            timeout=httpx.Timeout(60.0),
            follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0 (overleaf-mcp)"},
        )

    def close(self) -> None:
        """Closes the underlying HTTP connection pool."""
        self.http.close()

    def get(self, url: str, **kwargs) -> httpx.Response:
        """Performs an authenticated GET request."""
        response = self.http.get(url, **kwargs)
        self._raise_if_unauthenticated(response)
        return response

    @contextlib.contextmanager
    def stream_get(self, url: str, **kwargs) -> Iterator[httpx.Response]:
        """Performs an authenticated streaming GET request."""
        with self.http.stream("GET", url, **kwargs) as response:
            self._raise_if_unauthenticated(response)
            yield response

    def post_json(self, url: str, payload: dict, **kwargs) -> httpx.Response:
        """Performs an authenticated JSON POST, refreshing CSRF once on 403."""
        extra_headers = dict(kwargs.pop("headers", {}))
        for attempt in range(2):
            headers = {
                "X-CSRF-Token": self.csrf_token(force_refresh=attempt > 0),
                "Content-Type": "application/json",
            }
            headers.update(extra_headers)
            response = self.http.post(
                url, headers=headers, json=payload, **kwargs
            )
            self._raise_if_unauthenticated(response)
            if response.status_code != 403 or attempt > 0:
                return response
            with self._lock:
                self._csrf_token = None
                self._csrf_fetched_at = 0.0
        return response  # pragma: no cover

    def dashboard_json(self, name: str):
        """Fetches and decodes a JSON-valued meta tag from the dashboard."""
        raw = self._dashboard_meta().get(name)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"Invalid JSON in dashboard meta tag {name!r}"
            ) from error

    def user_id(self) -> str | None:
        """Returns this account's Overleaf user id (cached after one fetch)."""
        with self._lock:
            if self._user_id is not None:
                return self._user_id
        user_id = self._dashboard_meta().get("ol-user_id") or None
        with self._lock:
            self._user_id = user_id
        return user_id

    def csrf_token(self, *, force_refresh: bool = False) -> str:
        """Returns a cached CSRF token, refetching it from the dashboard.

        Args:
            force_refresh: If True, bypasses the cached token and scrapes fresh.

        Returns:
            Current Overleaf CSRF token string.

        Raises:
            AuthError: If no CSRF token can be found on the dashboard.
        """
        with self._lock:
            fresh = (
                not force_refresh
                and self._csrf_token is not None
                and time.time() - self._csrf_fetched_at < _CSRF_TTL_SECONDS
            )
            if fresh and self._csrf_token is not None:
                return self._csrf_token
        self._dashboard_meta()
        with self._lock:
            if not self._csrf_token:
                raise AuthError(
                    "Could not find CSRF token; session likely expired."
                )
            return self._csrf_token

    def _dashboard_meta(self) -> dict[str, str]:
        """Fetches dashboard meta tags and refreshes cached CSRF/user id."""
        response = self.get("/project")
        if response.status_code != 200:
            raise OverleafHTTPError(
                f"Dashboard fetch failed: HTTP {response.status_code}",
                response.status_code,
            )
        values = parse_meta_tags(response.text)
        with self._lock:
            if token := values.get("ol-csrfToken"):
                self._csrf_token = token
                self._csrf_fetched_at = time.time()
            if uid := values.get("ol-user_id"):
                self._user_id = uid
        return values

    def _raise_if_unauthenticated(self, response: httpx.Response) -> None:
        redirected_to_login = (
            response.status_code in _REDIRECT_CODES
            and "/login" in response.headers.get("location", "")
        )
        if redirected_to_login or response.status_code == 401:
            raise AuthError("Session expired. Re-run `overleaf-mcp-login`.")
