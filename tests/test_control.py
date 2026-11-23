"""Local API tests use synthetic handlers, never a browser or Overleaf."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from overleaf_mcp.control import Client
from overleaf_mcp.control import ControlError
from overleaf_mcp.control import ControlServer
from overleaf_mcp.control import endpoint_file


def test_client_import_works_with_site_packages_disabled():
    completed = subprocess.run(
        [sys.executable, '-S', '-c',
         'from overleaf_mcp.control import Client; print("stdlib-only")'],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=10, check=True,
    )
    assert completed.stdout.strip() == 'stdlib-only'


def test_multiple_clients_reuse_one_dispatcher_and_private_endpoint(tmp_path):
    async def check():
        calls = []

        async def dispatch(method, params):
            calls.append((method, params))
            return {'backend': 'one', 'text': params['text']}

        async with ControlServer(tmp_path, dispatch, {'find_text'}):
            path = endpoint_file(tmp_path)
            if os.name != 'nt':
                assert path.stat().st_mode & 0o777 == 0o600
            results = await asyncio.gather(*(
                asyncio.to_thread(Client(tmp_path).find_text, text)
                for text in ('café', '世界')
            ))
            assert results == [{'backend': 'one', 'text': 'café'},
                               {'backend': 'one', 'text': '世界'}]
            assert len(calls) == 2
        assert not endpoint_file(tmp_path).exists()

    asyncio.run(check())


def test_invalid_requests_do_not_dispatch_and_listener_stays_available(tmp_path):
    async def check():
        calls = []

        async def dispatch(method, params):
            calls.append(method)
            return {'ok': True}

        async with ControlServer(tmp_path, dispatch, {'status'}):
            info = json.loads(endpoint_file(tmp_path).read_text())
            for request, code in (
                ({'id': 1, 'token': 'wrong', 'method': 'status'}, 'unauthorized'),
                ({'id': 1, 'token': info['token'], 'method': 'eval'}, 'unknown_method'),
                ({'id': 1, 'token': info['token'], 'method': 'status', 'params': []},
                 'invalid_params'),
                ([], 'invalid_request'),
            ):
                reader, writer = await asyncio.open_connection(info['host'], info['port'])
                writer.write(json.dumps(request).encode() + b'\n')
                await writer.drain()
                result = json.loads(await reader.readline())
                assert result['error']['code'] == code
                writer.close()
                await writer.wait_closed()
            assert calls == []
            assert await asyncio.to_thread(Client(tmp_path).call, 'status') == {'ok': True}

    asyncio.run(check())


def test_lost_mutation_response_is_unknown_and_not_replayed(tmp_path):
    async def check():
        calls = []

        async def disconnect(reader, writer):
            calls.append(json.loads(await reader.readline()))
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(disconnect, '127.0.0.1', 0)
        try:
            path = endpoint_file(tmp_path)
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                'version': 1, 'host': '127.0.0.1',
                'port': server.sockets[0].getsockname()[1], 'token': 't' * 40,
            }))
            with pytest.raises(ControlError) as error:
                await asyncio.to_thread(Client(tmp_path).call, 'replace_text', old_text='old')
            assert error.value.code == 'outcome_unknown'
            assert len(calls) == 1
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(check())


def test_backend_errors_are_sanitized(tmp_path):
    async def check():
        async def dispatch(_method, _params):
            raise RuntimeError('secret manuscript data')

        async with ControlServer(tmp_path, dispatch, {'status'}):
            with pytest.raises(ControlError) as error:
                await asyncio.to_thread(Client(tmp_path).call, 'status')
            assert error.value.code == 'backend_error'
            assert 'secret manuscript' not in str(error.value)

    asyncio.run(check())


def test_client_rejects_nonlocal_endpoint(tmp_path):
    path = endpoint_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        'version': 1, 'host': 'example.com', 'port': 80, 'token': 't' * 40,
    }))
    with pytest.raises(ControlError) as error:
        Client(tmp_path).call('status')
    assert error.value.code == 'invalid_endpoint'


def test_browser_dispatcher_recomputes_minimal_changes_instead_of_trusting_client():
    from scripts.live_browser_presence import BrowserCommands

    class Page:
        async def evaluate(self, _operation, request):
            assert request['changes'] == [{'from': 5, 'to': 5, 'insert': 'duction'}]
            return {'changed': True}

    result = asyncio.run(BrowserCommands(Page()).dispatch('replace_text', {
        'document': 'main.tex', 'old_text': 'intro', 'new_text': 'introduction',
        'expected_hash': '0' * 64,
        'changes': [{'from': 0, 'to': 5, 'insert': 'introduction'}],
    }))
    assert result['changed'] is True
