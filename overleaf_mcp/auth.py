"""One-time headed login that persists the Overleaf session.

overleaf.com guards login with a reCAPTCHA and blocks compromised passwords from
new devices, so we cannot log in headlessly. A human solves the captcha once in a
visible browser; the resulting session cookies are saved for later headless use.

This module is deliberately decoupled from the rest of the server: at import time
it pulls in only the standard library. Its one real dependency, Playwright (an
optional `login` extra), and the package `Config` are imported lazily inside the
functions that use them — so importing/using the server never drags in a browser
stack, and this file works on its own.
"""

import asyncio
from pathlib import Path

_USER_ID_META = (
    "() => document.querySelector('meta[name=ol-user_id]')?.content || ''"
)


async def interactive_login(
    base_url: str,
    email: str,
    password: str,
    storage_state: str | Path,
    timeout_s: int = 420,
) -> Path:
    """Open a visible browser, wait for the user to sign in, save the session.

    Takes plain values (not the package Config), so it depends only on Playwright.
    Install it with the login extra: `pip install 'overleaf-mcp[login]'`.
    """
    try:
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as error:  # optional dependency
        raise RuntimeError(
            "Playwright is required for login. Install the login extra:\n"
            "    pip install 'overleaf-mcp[login]'\n"
            "    python -m playwright install chromium"
        ) from error

    storage_state = Path(storage_state)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()

        await page.goto(f"{base_url}/login", wait_until="domcontentloaded")
        try:
            await page.fill("input[type=email]", email)
            await page.fill("input[type=password]", password)
        except Exception:
            pass  # Leave the form for the user to fill manually.

        print(
            "Complete the login in the browser (solve captcha, sign in)...",
            flush=True,
        )
        try:
            await _wait_for_authentication(page, base_url, timeout_s)
        except TimeoutError:
            await browser.close()
            raise

        storage_state.parent.mkdir(parents=True, exist_ok=True)
        await context.storage_state(path=str(storage_state))
        print(f"Saved session -> {storage_state}", flush=True)
        await browser.close()
        return storage_state


async def _wait_for_authentication(page, base_url: str, timeout_s: int) -> None:
    """Poll until the page lands on an authenticated view exposing a user id."""
    for _ in range(timeout_s):
        url = page.url
        on_dashboard = "/login" not in url and (
            "/project" in url or url.rstrip("/") == base_url
        )
        if on_dashboard:
            try:
                user_id = await page.evaluate(_USER_ID_META)
            except Exception:
                user_id = ""
            if user_id and user_id != "null":
                print(f"Authenticated as user_id={user_id}", flush=True)
                return
        await page.wait_for_timeout(1000)
    raise TimeoutError("Timed out waiting for interactive login")


def login_cli() -> None:
    """Console-script entry point for `overleaf-mcp-login`."""
    import argparse

    from .config import Config  # lazy: keep this module import dependency-light

    parser = argparse.ArgumentParser(
        prog="overleaf-mcp-login", description="Headed one-time Overleaf login."
    )
    parser.add_argument(
        "--auth-file",
        default=None,
        help="where to save the session; defaults to the XDG state dir. Use the "
        "same path you pass to `overleaf-mcp --auth-file`.",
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
