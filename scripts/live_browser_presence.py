"""One persistent MCPTest browser with a standard-library Python control API.

Run: .venv/bin/python scripts/live_browser_presence.py
Connect: from overleaf_mcp.control import Client; Client().call('status')
"""

import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from overleaf_mcp.control import ControlError
from overleaf_mcp.control import ControlServer
from overleaf_mcp.textops import diff_to_editor_changes

if __package__:
    from . import browser_heading_commands as commands
    from .browser_session_lease import BrowserSessionLease
    from .probe_browser import _SNAPSHOT
    from .probe_browser import Config
    from .probe_browser_edit import FrameMonitor
    from .probe_browser_edit import wait_editor
else:
    import browser_heading_commands as commands
    from browser_session_lease import BrowserSessionLease
    from probe_browser import _SNAPSHOT
    from probe_browser import Config
    from probe_browser_edit import FrameMonitor
    from probe_browser_edit import wait_editor

_MOVE = """({line, select_line}) => {
    const items = window.overleaf.unstable.store.items;
    const view = items.get('editor.view')?.value;
    if (!view?.dom.isConnected) throw new Error('Editor unavailable');
    if (!Number.isInteger(line) || line < 1 || line > view.state.doc.lines) {
        throw new Error('Line out of bounds');
    }
    const target = view.state.doc.line(line);
    view.focus();
    view.dispatch({selection: {anchor: target.from,
        head: select_line ? target.to : target.from}, scrollIntoView: true});
    return {document: items.get('editor.open_doc_name').value,
        line, selected_characters: select_line ? target.length : 0};
}"""


class BrowserCommands:
    """One dispatcher shared by local API and legacy stdin; one browser only."""

    methods = frozenset({'status', 'read_file', 'find_text', 'replace_text',
                         'goto_text', 'move', 'find_headings', 'replace_heading',
                         'list_changes', 'shutdown', 'quit'})

    def __init__(self, page):
        self.page = page
        self.stop = asyncio.Event()
        self._mutation_lock = asyncio.Lock()

    async def dispatch(self, method: str, params: dict) -> dict:
        """Serializes cursor/source changes, without blocking independent reads."""
        if method not in self.methods:
            raise ControlError('unknown_method', 'Unknown browser method.')
        if method in ('replace_text', 'replace_heading', 'move', 'goto_text'):
            async with self._mutation_lock:
                return await self._execute(method, params)
        return await self._execute(method, params)

    async def _execute(self, method: str, params: dict) -> dict:
        if method in ('shutdown', 'quit'):
            asyncio.get_running_loop().call_soon(self.stop.set)
            return {'status': 'stopping'}
        if method == 'status':
            snapshot = await self.page.evaluate(_SNAPSHOT)
            return {'status': 'live', 'pid': os.getpid(), 'browser_sessions': 1,
                    'reviewing': snapshot['reviewing'], 'hash': snapshot['hash'],
                    'selection': snapshot['selection'], 'methods': sorted(self.methods)}
        if method == 'list_changes':
            doc_id = await self.page.evaluate("""() => window.overleaf.unstable.store
                .items.get('editor.open_doc_id').value""")
            url = urlsplit(self.page.url)
            response = await self.page.context.request.get(
                f'{url.scheme}://{url.netloc}{url.path}/ranges'
            )
            if not response.ok:
                raise ControlError('unavailable', 'Unable to verify tracked ranges.')
            docs = await response.json()
            current = next((entry for entry in docs if entry['id'] == doc_id), None)
            if current is None:
                raise ControlError('unavailable', 'Document ranges unavailable.')
            changes = []
            for change in current['ranges'].get('changes', []):
                op = change.get('op', {})
                text = op.get('i', op.get('d', ''))
                changes.append({'id': change['id'], 'type': 'insert' if 'i' in op else 'delete',
                                'position': op.get('p'), 'length': len(text),
                                'text': text if params.get('full') else text[:80]})
            return {'changes': changes, 'verified_from_server': True}
        operation = {
            'read_file': commands.READ_FILE, 'find_text': commands.FIND_TEXT,
            'find_headings': commands.FIND_HEADINGS, 'goto_text': commands.GOTO_TEXT,
            'move': _MOVE, 'replace_text': commands.REPLACE_TEXT,
            'replace_heading': commands.REPLACE_HEADING,
        }[method]
        request = dict(params)
        if method in ('replace_text', 'replace_heading'):
            old_key, new_key = ('old_text', 'new_text') if method == 'replace_text' else (
                'old_title', 'new_title'
            )
            old, new = params.get(old_key), params.get(new_key)
            if not isinstance(old, str) or not isinstance(new, str):
                raise ControlError('invalid_params', 'Replacement text must be strings.')
            # Never trust client-supplied patches or replace the whole matched
            # span: compute minimal changes, then validate atomically in browser.
            request['changes'] = diff_to_editor_changes(old, new)
        result = await self.page.evaluate(operation, request)
        if result.get('code'):
            raise ControlError(result['code'], 'Browser command refused without changing source.')
        return result


def emit(value: dict) -> None:
    """Reports metadata without document bodies or credentials."""
    print(json.dumps(value), flush=True)


async def stdin_commands(controller: BrowserCommands) -> None:
    """Keeps legacy stdin support without a blocked reader thread on shutdown."""
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin)
    try:
        while not controller.stop.is_set():
            raw = await reader.readline()
            if not raw:
                controller.stop.set()
                break
            try:
                command = json.loads(raw)
                method = command.pop('action')
                emit(await controller.dispatch(method, command))
            except ControlError as error:
                emit({'code': error.code, 'message': str(error)})
            except (ValueError, KeyError, TypeError):
                emit({'code': 'invalid_command'})
    finally:
        transport.close()


async def main() -> None:
    """Starts the single browser and its in-process local control listener."""
    from playwright.async_api import async_playwright

    cfg = Config.load()
    with BrowserSessionLease(cfg.state_dir / 'run' / 'live-browser-presence.lock'):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                context = await browser.new_context(storage_state=str(cfg.storage_state))
                page = await context.new_page()
                FrameMonitor(page)
                await page.goto(cfg.base_url + '/project', wait_until='domcontentloaded')
                target = page.get_by_text('MCPTest', exact=True)
                await target.first.wait_for(timeout=60_000)
                if await target.count() != 1:
                    raise RuntimeError('Expected one MCPTest project; refusing to guess')
                await target.click()
                await wait_editor(page)
                controller = BrowserCommands(page)
                await controller.dispatch('move', {'line': 1, 'select_line': True})
                async with ControlServer(cfg.state_dir, controller.dispatch, controller.methods):
                    emit({'status': 'live', 'project': 'MCPTest', 'mode': 'review',
                          'pid': os.getpid(), 'control_api': True, 'browser_sessions': 1})
                    stdin_task = asyncio.create_task(stdin_commands(controller))
                    try:
                        await controller.stop.wait()
                    finally:
                        stdin_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await stdin_task
            finally:
                await browser.close()
                emit({'status': 'closed'})


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception as error:  # noqa: BLE001 - sanitize errors at the CLI boundary
        emit({'status': 'failed', 'error_type': type(error).__name__})
        raise SystemExit(1) from None
