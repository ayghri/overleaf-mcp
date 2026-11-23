"""Read-only integration probe for MCPTest's authenticated browser editor.

Run from the repository root with:
    .venv/bin/python scripts/probe_browser.py

This probe never changes source text, review mode, or suggestions. It prints
only editor capabilities, snapshot metadata, request counts, and timing data.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

# Make a source checkout usable without importing the MCP server or SDK.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from overleaf_mcp.config import Config

_SNAPSHOT = """async () => {
    const items = window.overleaf?.unstable?.store?.items;
    const view = items?.get('editor.view')?.value;
    if (!view?.state?.doc || typeof view.dispatch !== 'function') {
        throw new Error('Live CodeMirror editor API unavailable');
    }
    const doc = view.state.doc;
    const text = doc.toString();
    const bytes = new TextEncoder().encode(text);
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    const hash = Array.from(new Uint8Array(digest),
        value => value.toString(16).padStart(2, '0')).join('');
    return {
        editor: 'CodeMirror',
        access: 'application_store',
        characters_utf16: doc.length,
        lines: doc.lines,
        hash,
        unchanged_during_hash: view.state.doc === doc,
        selection: view.state.selection.toJSON(),
        reviewing: !!document.querySelector('button[aria-label="Reviewing"]'),
        visible_change_markers: document.querySelectorAll(
            '.ol-cm-change-i, .ol-cm-change-d, '
            + '.ol-cm-change-focus-i, .ol-cm-change-focus-d').length,
        dispatch_available: typeof view.dispatch === 'function'
    };
}"""


async def probe() -> dict:
    """Opens MCPTest and measures repeated reads of its live editor model."""
    from playwright.async_api import async_playwright

    cfg = Config.load()
    if not cfg.storage_state.is_file():
        raise RuntimeError('Saved login missing; run overleaf-mcp-login first.')

    started = time.perf_counter()
    requests = 0

    def count_request(_request) -> None:
        nonlocal requests
        requests += 1

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context(storage_state=str(cfg.storage_state))
            page = await context.new_page()
            page.on('request', count_request)
            await page.goto(cfg.base_url + '/project', wait_until='domcontentloaded')
            if '/login' in page.url:
                raise RuntimeError('Saved login expired; run overleaf-mcp-login again.')

            target = page.get_by_text('MCPTest', exact=True)
            await target.first.wait_for(state='visible', timeout=60_000)
            if await target.count() != 1:
                raise RuntimeError('Expected exactly one MCPTest project; refusing to guess.')
            await target.click()
            await page.locator('.cm-editor').first.wait_for(timeout=60_000)
            await page.wait_for_function("""() => {
                const items = window.overleaf?.unstable?.store?.items;
                const view = items?.get('editor.view')?.value;
                return !!view?.state?.doc && view.dom.isConnected
                    && !!items.get('editor.open_doc_id')?.value;
            }""", timeout=60_000)
            await page.get_by_role('button', name='Reviewing', exact=True).wait_for(
                timeout=60_000
            )

            first = await page.evaluate(_SNAPSHOT)
            capabilities = await page.evaluate("""() => {
                const items = window.overleaf?.unstable?.store?.items;
                if (!items) return [];
                return Array.from(items, ([name, item]) => {
                    const value = item.value;
                    return {
                        name,
                        type: typeof value,
                        constructor: value?.constructor?.name ?? null,
                        keys: value && typeof value === 'object'
                            && !Array.isArray(value) ? Object.keys(value).slice(0, 20) : []
                    };
                }).filter(item => /editor|review|save|track|connection/i.test(item.name));
            }""")
            doc_id = await page.evaluate("""() => window.overleaf.unstable.store
                .items.get('editor.open_doc_id').value""")
            response = await context.request.get(page.url.split('?')[0] + '/ranges')
            ranges_report = {'status': response.status}
            if response.ok:
                ranges = await response.json()
                ranges_report['shape'] = type(ranges).__name__
                if isinstance(ranges, list):
                    ranges_report['entries'] = len(ranges)
                    current = next((item for item in ranges if item.get('id') == doc_id), {})
                    ranges_report['current_document_found'] = bool(current)
                    ranges_report['pending_changes'] = len(
                        current.get('ranges', {}).get('changes', [])
                    )
                elif isinstance(ranges, dict):
                    ranges_report['keys'] = list(ranges)[:10]
            cold_ms = round((time.perf_counter() - started) * 1000, 2)
            reads = []
            for _ in range(5):
                before = requests
                read_started = time.perf_counter()
                snapshot = await page.evaluate(_SNAPSHOT)
                reads.append({
                    'milliseconds': round((time.perf_counter() - read_started) * 1000, 2),
                    'page_requests_observed': requests - before,
                    'same_hash': snapshot['hash'] == first['hash'],
                    'snapshot_consistent': snapshot['unchanged_during_hash'],
                })
            return {
                'project': 'MCPTest',
                'read_only': True,
                'cold_start_ms': cold_ms,
                'snapshot': first,
                'capabilities': capabilities,
                'range_metadata': ranges_report,
                'warm_reads': reads,
            }
        finally:
            await browser.close()


def main() -> None:
    """Prints a sanitized diagnostic report, never a page/error dump."""
    try:
        result = asyncio.run(probe())
    except Exception as error:  # noqa: BLE001 - sanitize errors at the CLI boundary
        # Playwright exceptions may contain URLs or page snippets. Keep those
        # out of logs; the error class is enough to distinguish probe failures.
        print(json.dumps({'status': 'failed', 'error_type': type(error).__name__}))
        raise SystemExit(1) from None
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
