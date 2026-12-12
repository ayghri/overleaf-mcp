"""One-time headed login that persists the Overleaf browser session.

overleaf.com guards login with a reCAPTCHA and blocks new-device headless login.
A human signs in once in a visible browser; the resulting session cookies are
saved with restricted permissions for headless reuse by the MCP server.

This module is deliberately decoupled from the rest of the server: at import
time it pulls in only the standard library. Playwright (an optional ``login``
extra) and ``Config`` are imported lazily inside the functions that use them so
the runtime server never imports a browser stack.
"""

import asyncio
import contextlib
import os
from pathlib import Path

_USER_ID_META = (
    "() => document.querySelector('meta[name=ol-user_id]')?.content || ''"
)
_PREFILL_TIMEOUT_MS = 3000


async def interactive_login(
    base_url: str,
    email: str,
    password: str,
    storage_state: str | Path,
    timeout_s: int = 420,
) -> Path:
    """Opens a visible browser, waits for sign-in, and saves the session.

    Takes plain values (not ``Config``) so it depends only on Playwright.
    Install with: ``pip install 'overleaf-mcp[login]'``.

    Args:
        base_url: Overleaf root URL (e.g., ``https://www.overleaf.com``).
        email: Optional email address to prefill in the login form.
        password: Optional password to prefill in the login form.
        storage_state: Destination path for Playwright's ``storage_state.json``.
        timeout_s: Maximum seconds to wait for authentication.

    Returns:
        Path to the saved storage state file.

    Raises:
        RuntimeError: If Playwright is not installed.
        TimeoutError: If authentication does not complete within ``timeout_s``.
    """
    try:
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as error:
        raise RuntimeError(
            "Playwright is required for login. Install the login extra:\n"
            "    pip install 'overleaf-mcp[login]'\n"
            "    python -m playwright install chromium"
        ) from error

    normalized_url = base_url.rstrip("/")
    target_path = Path(storage_state)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
        try:
            context = await browser.new_context(no_viewport=True)
            page = await context.new_page()

            await page.goto(
                f"{normalized_url}/login", wait_until="domcontentloaded"
            )
            await _prefill_credentials(page, email, password)

            print(
                "Complete the login in the browser (solve captcha, sign in)...",
                flush=True,
            )
            await _wait_for_authentication(page, normalized_url, timeout_s)

            target_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(target_path.parent, 0o700)
            await context.storage_state(path=str(target_path))
            with contextlib.suppress(OSError):
                os.chmod(target_path, 0o600)
            print(f"Saved session -> {target_path}", flush=True)
            return target_path
        finally:
            with contextlib.suppress(Exception):
                await browser.close()


async def _prefill_credentials(page, email: str, password: str) -> None:
    """Best-effort prefill of login inputs without blocking SSO/manual flows."""
    if email:
        with contextlib.suppress(Exception):
            await page.fill(
                "input[type=email]", email, timeout=_PREFILL_TIMEOUT_MS
            )
    if password:
        with contextlib.suppress(Exception):
            await page.fill(
                "input[type=password]", password, timeout=_PREFILL_TIMEOUT_MS
            )


async def _wait_for_authentication(
    page, base_url: str, timeout_s: int
) -> None:
    """Polls until the browser lands on an authenticated page with a user id."""
    normalized_url = base_url.rstrip("/")
    for _ in range(timeout_s):
        url = page.url
        on_dashboard = "/login" not in url and (
            "/project" in url or url.rstrip("/") == normalized_url
        )
        if on_dashboard:
            try:
                user_id = await page.evaluate(_USER_ID_META)
            except Exception:  # noqa: BLE001 - Playwright errors during navigation.
                user_id = ""
            if user_id and user_id != "null":
                print(f"Authenticated as user_id={user_id}", flush=True)
                return
        await page.wait_for_timeout(1000)
    raise TimeoutError("Timed out waiting for interactive login")


def login_cli() -> None:
    """Console-script entry point for ``overleaf-mcp-login``."""
    import argparse

    from .config import Config  # Lazy: keep module import dependency-light.

    parser = argparse.ArgumentParser(
        prog="overleaf-mcp-login", description="Headed one-time Overleaf login."
    )
    parser.add_argument(
        "--auth-file",
        default=None,
        help=(
            "where to save the session; defaults to the XDG state dir. Use "
            "the same path you pass to `overleaf-mcp --auth-file`."
        ),
    )
    args = parser.parse_args()
    cfg = Config.load(storage_state=args.auth_file)
    asyncio.run(
        interactive_login(
            cfg.base_url, cfg.email, cfg.password, cfg.storage_state
        )
    )


if __name__ == "__main__":
    login_cli()
