"""Test and withdraw one browser-created suggestion in MCPTest only.

Run with: .venv/bin/python scripts/probe_browser_edit.py

Refuses to edit a document with pending suggestions. No suggestion is accepted
or rejected; cleanup reverses only the unique insertion made by this probe.
"""

import asyncio
import json
import time
import uuid
from urllib.parse import urlsplit

if __package__:
    from .probe_browser import _SNAPSHOT
    from .probe_browser import Config
else:
    from probe_browser import _SNAPSHOT
    from probe_browser import Config

_CHANGE = """async ({marker, expected_hash, remove}) => {
    const items = window.overleaf.unstable.store.items;
    const view = items.get('editor.view')?.value;
    if (!view?.dom.isConnected || !document.querySelector(
            'button[aria-label="Reviewing"]')) {
        throw new Error('Synchronized reviewing editor required');
    }
    const doc = view.state.doc;
    const text = doc.toString();
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
    const hash = Array.from(new Uint8Array(digest),
        byte => byte.toString(16).padStart(2, '0')).join('');
    if (hash !== expected_hash || view.state.doc !== doc) {
        return {code: 'conflict', changed: false};
    }
    let from = text.length, to = from, insert = marker;
    if (remove) {
        from = text.indexOf(marker);
        if (from < 0) return {changed: false};
        if (text.indexOf(marker, from + marker.length) >= 0) {
            throw new Error('Ambiguous probe marker; refusing cleanup');
        }
        to = from + marker.length;
        insert = '';
    }
    view.focus();
    view.dispatch({changes: {from, to, insert},
        selection: {anchor: from + insert.length},
        scrollIntoView: true, userEvent: remove ? 'delete' : 'input'});
    return {changed: true};
}"""


class FrameMonitor:
    """Observes browser collaboration traffic without retaining source bodies."""

    def __init__(self, page):
        self.sent_names: set[str] = set()
        self.received_names: set[str] = set()
        self._pending: set[str] = set()
        self.acknowledged = asyncio.Event()
        self.cursor_sent = asyncio.Event()
        self.cursor_received = asyncio.Event()
        self._expected_position: tuple[str, int, int] | None = None
        page.on('websocket', self._attach)

    def expect_position(self, doc_id: str, row: int, column: int) -> None:
        """Restricts cursor evidence to a specific document and caret position."""
        self._expected_position = (doc_id, row, column)
        self.cursor_sent.clear()
        self.cursor_received.clear()

    def _matches_position(self, value) -> bool:
        if self._expected_position is None:
            return False
        doc_id, row, column = self._expected_position
        if isinstance(value, dict):
            if value.get('doc_id') == doc_id and value.get('row') == row and value.get(
                'column'
            ) == column:
                return True
            return any(self._matches_position(item) for item in value.values())
        if isinstance(value, list):
            return any(self._matches_position(item) for item in value)
        return False

    def _attach(self, socket) -> None:
        socket.on('framesent', lambda payload: self._frame(payload, sent=True))
        socket.on('framereceived', lambda payload: self._frame(payload, sent=False))

    def _frame(self, payload: str | bytes, sent: bool) -> None:
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8')
        fields = payload.split(':', 3)
        if len(fields) != 4:
            return
        kind, acknowledgement, _endpoint, data = fields
        if kind == '6' and not sent:
            ack_id = data.split('+', 1)[0]
            if ack_id in self._pending:
                self._pending.remove(ack_id)
                # This is a transport acknowledgement, not proof of persistence;
                # the independent /ranges assertion supplies that proof below.
                self.acknowledged.set()
            return
        if kind != '5':
            return
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            return
        name = event.get('name', '')
        (self.sent_names if sent else self.received_names).add(name)
        if sent and name == 'applyOtUpdate':
            self._pending.add(acknowledgement.rstrip('+'))
        expected_event = (
            'clientTracking.updatePosition' if sent else 'clientTracking.clientUpdated'
        )
        if name == expected_event and self._matches_position(event.get('args')):
            (self.cursor_sent if sent else self.cursor_received).set()


async def wait_editor(page) -> None:
    """Waits for the application-owned editor and the reviewing-mode control."""
    await page.wait_for_function("""() => {
        const items = window.overleaf?.unstable?.store?.items;
        const view = items?.get('editor.view')?.value;
        return !!view?.state?.doc && view.dom.isConnected
            && !!items.get('editor.open_doc_id')?.value;
    }""", timeout=60_000)
    await page.get_by_role('button', name='Reviewing', exact=True).wait_for(timeout=60_000)


async def pending_changes(context, project_url: str, doc_id: str) -> list[dict]:
    """Fetches independent persisted suggestion metadata for verification only."""
    response = await context.request.get(project_url + '/ranges')
    if not response.ok:
        raise RuntimeError('Cannot verify persisted suggestions')
    docs = await response.json()
    entry = next((doc for doc in docs if doc['id'] == doc_id), None)
    if entry is None:
        raise RuntimeError('Document absent from persisted suggestion metadata')
    return entry['ranges'].get('changes', [])


async def wait_marker(page, marker: str, present: bool) -> None:
    """Waits for another browser's live document to receive a text update."""
    await page.wait_for_function("""({marker, present}) => {
        const view = window.overleaf.unstable.store.items.get('editor.view')?.value;
        return view?.state.doc.toString().includes(marker) === present;
    }""", arg={'marker': marker, 'present': present}, timeout=20_000)


async def probe() -> dict:
    """Checks a tracked insertion, remote update, stale hash, and full cleanup."""
    from playwright.async_api import async_playwright

    cfg = Config.load()
    report = {'project': 'MCPTest', 'read_only': False}
    marker = '\n% overleaf-mcp-browser-probe-' + uuid.uuid4().hex + '\n'
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context(storage_state=str(cfg.storage_state))
            page = await context.new_page()
            monitor = FrameMonitor(page)
            await page.goto(cfg.base_url + '/project', wait_until='domcontentloaded')
            target = page.get_by_text('MCPTest', exact=True)
            await target.first.wait_for(timeout=60_000)
            if await target.count() != 1:
                raise RuntimeError('Expected one MCPTest project; refusing to guess')
            await target.click()
            await wait_editor(page)
            parsed = urlsplit(page.url)
            project_url = f'{parsed.scheme}://{parsed.netloc}{parsed.path}'
            doc_id = await page.evaluate("""() => window.overleaf.unstable.store
                .items.get('editor.open_doc_id').value""")
            baseline = await page.evaluate(_SNAPSHOT)
            if await pending_changes(context, project_url, doc_id):
                raise RuntimeError('Pending suggestions exist; refusing mutation probe')

            observer_context = await browser.new_context(storage_state=str(cfg.storage_state))
            observer = await observer_context.new_page()
            observer_monitor = FrameMonitor(observer)
            await observer.goto(project_url, wait_until='domcontentloaded')
            await wait_editor(observer)
            observer_id = await observer.evaluate("""() => window.overleaf.unstable.store
                .items.get('editor.open_doc_id').value""")
            if observer_id != doc_id:
                raise RuntimeError('Observer opened another document; refusing to guess')
            observer_snapshot = await observer.evaluate(_SNAPSHOT)
            if observer_snapshot['hash'] != baseline['hash']:
                raise RuntimeError('Browser snapshots disagree; refusing mutation probe')

            try:
                monitor.expect_position(doc_id, 0, 3)
                observer_monitor.expect_position(doc_id, 0, 3)
                await page.evaluate("""() => {
                    const view = window.overleaf.unstable.store.items.get('editor.view').value;
                    view.focus();
                    view.dispatch({selection: {anchor: 0, head: Math.min(3,
                        view.state.doc.length)}, scrollIntoView: true});
                }""")
                try:
                    await asyncio.wait_for(monitor.cursor_sent.wait(), timeout=5)
                    await asyncio.wait_for(observer_monitor.cursor_received.wait(), timeout=5)
                    report['browser_cursor_broadcast_and_received'] = True
                except TimeoutError:
                    report['browser_cursor_broadcast_and_received'] = False

                monitor.acknowledged.clear()
                started = time.perf_counter()
                change = await page.evaluate(_CHANGE, {
                    'marker': marker, 'expected_hash': baseline['hash'], 'remove': False,
                })
                report['local_edit_ms'] = round((time.perf_counter() - started) * 1000, 2)
                if not change.get('changed'):
                    raise RuntimeError('Document changed before probe insertion')
                await asyncio.wait_for(monitor.acknowledged.wait(), timeout=20)
                await wait_marker(observer, marker, True)
                report['remote_browser_received_insertion'] = True
                persisted = await pending_changes(context, project_url, doc_id)
                report['persisted_probe_suggestions'] = sum(
                    marker in change.get('op', {}).get('i', '') for change in persisted
                )
                if report['persisted_probe_suggestions'] != 1:
                    raise RuntimeError(
                        'Browser insertion was not verified as one tracked suggestion'
                    )

                stale = await observer.evaluate(_CHANGE, {
                    'marker': marker, 'expected_hash': baseline['hash'], 'remove': False,
                })
                report['stale_hash_rejected_without_edit'] = stale == {
                    'code': 'conflict', 'changed': False,
                }
            finally:
                # Resolve only the unique marker, never absolute offsets or an
                # entire-document rewrite; preserve any concurrent human text.
                current = await page.evaluate(_SNAPSHOT)
                monitor.acknowledged.clear()
                cleanup = await page.evaluate(_CHANGE, {
                    'marker': marker, 'expected_hash': current['hash'], 'remove': True,
                })
                if cleanup.get('changed'):
                    await asyncio.wait_for(monitor.acknowledged.wait(), timeout=20)
                await wait_marker(observer, marker, False)
                restored = await page.evaluate(_SNAPSHOT)
                report['original_text_restored'] = restored['hash'] == baseline['hash']
                report['pending_suggestions_after_cleanup'] = len(
                    await pending_changes(context, project_url, doc_id)
                )
                print(json.dumps({'cleanup': {
                    key: report[key] for key in (
                        'original_text_restored', 'pending_suggestions_after_cleanup'
                    )
                }}), flush=True)
                if not report['original_text_restored'] or report[
                    'pending_suggestions_after_cleanup'
                ]:
                    raise RuntimeError('Cleanup verification failed; inspect MCPTest')
            report['sent_events'] = sorted(monitor.sent_names)
            report['observer_events'] = sorted(observer_monitor.received_names)
            return report
        finally:
            await browser.close()


if __name__ == '__main__':
    try:
        result = asyncio.run(probe())
    except Exception as error:  # noqa: BLE001 - sanitize errors at the CLI boundary
        print(json.dumps({'status': 'failed', 'error_type': type(error).__name__}))
        raise SystemExit(1) from None
    print(json.dumps(result, indent=2))
