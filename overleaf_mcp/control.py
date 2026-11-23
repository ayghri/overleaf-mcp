"""Local browser-control API and client, using only Python's standard library.

The listener belongs to the browser-owning process, not a separate daemon.
Clients discover its loopback port and secret from an owner-only runtime file.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import socket
import uuid
from collections.abc import Awaitable
from collections.abc import Callable
from pathlib import Path

_MAX_MESSAGE = 1_048_576
_MUTATIONS = frozenset({'replace_text', 'replace_heading', 'shutdown'})


def endpoint_file(state_dir: str | Path | None = None) -> Path:
    """Resolves discovery without importing config or any third-party package."""
    if state_dir is None:
        override = os.environ.get('OVERLEAF_STATE_DIR')
        base = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
        state_dir = Path(override) if override else base / 'overleaf-mcp'
    return Path(state_dir) / 'run' / 'browser-control.json'


class ControlError(RuntimeError):
    """An actionable API error; failed mutations are never automatically replayed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Client:
    """Calls the existing browser process without starting or owning a browser."""

    def __init__(self, state_dir: str | Path | None = None, timeout: float = 30):
        self.endpoint = endpoint_file(state_dir)
        self.timeout = timeout

    def call(self, method: str, **params) -> dict:
        """Sends one command; transport failure never causes a mutation retry."""
        try:
            info = json.loads(self.endpoint.read_text())
            valid = (
                info.get('version') == 1 and info.get('host') == '127.0.0.1'
                and type(info.get('port')) is int and 0 < info['port'] < 65536
                and isinstance(info.get('token'), str) and len(info['token']) >= 32
            )
        except (OSError, ValueError, AttributeError):
            raise ControlError('unavailable', 'Start the browser-owning server first.') from None
        if not valid:
            raise ControlError('invalid_endpoint', 'Invalid local control endpoint.')
        request_id = uuid.uuid4().hex
        request = {'id': request_id, 'token': info['token'], 'method': method, 'params': params}
        encoded = json.dumps(request, ensure_ascii=False).encode() + b'\n'
        if len(encoded) > _MAX_MESSAGE:
            raise ControlError('request_too_large', 'Control request exceeds the size limit.')
        sent = False
        try:
            with socket.create_connection((info['host'], info['port']), self.timeout) as connection:
                sent = True
                connection.sendall(encoded)
                with connection.makefile('rb') as stream:
                    raw = stream.readline(_MAX_MESSAGE + 1)
            if not raw.endswith(b'\n') or len(raw) > _MAX_MESSAGE:
                raise ValueError('Invalid control response')
            response = json.loads(raw)
            if not isinstance(response, dict) or response.get('id') != request_id:
                raise ValueError('Invalid control response identity')
        except (OSError, ValueError):
            code = 'outcome_unknown' if sent and method in _MUTATIONS else 'unavailable'
            raise ControlError(
                code, 'Connection failed; inspect state before retrying an edit.'
            ) from None
        if 'error' in response:
            error = response['error']
            raise ControlError(error['code'], error['message'])
        return response['result']

    def read_file(self, path: str | None = None, **options) -> dict:
        """Reads bounded live text without moving the browser cursor."""
        return self.call('read_file', document=path, **options)

    def find_text(self, text: str) -> dict:
        """Finds literal text in the open document, returning its snapshot hash."""
        return self.call('find_text', text=text)

    def replace_text(
        self, path: str, old_text: str, new_text: str, expected_hash: str,
        nth: int | None = None,
    ) -> dict:
        """Applies only changed spans, guarded by a whole-document hash."""
        return self.call('replace_text', document=path, old_text=old_text,
                         new_text=new_text, expected_hash=expected_hash, nth=nth)


class ControlServer:
    """Hosts bounded authenticated requests inside the existing asyncio process."""

    def __init__(
        self, state_dir: str | Path,
        dispatch: Callable[[str, dict], Awaitable[dict]],
        methods: set[str] | frozenset[str],
    ):
        self.endpoint = endpoint_file(state_dir)
        self.dispatch = dispatch
        self.methods = frozenset(methods)
        self._token = secrets.token_urlsafe(32)
        self._server = None

    async def __aenter__(self):
        self._server = await asyncio.start_server(
            self._handle, host='127.0.0.1', port=0, limit=_MAX_MESSAGE,
        )
        info = {'version': 1, 'host': '127.0.0.1',
                'port': self._server.sockets[0].getsockname()[1],
                'pid': os.getpid(), 'token': self._token}
        self.endpoint.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.endpoint.with_name('.browser-control-' + uuid.uuid4().hex)
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'w') as handle:
                json.dump(info, handle)
            temporary.replace(self.endpoint)
        except BaseException:
            self._server.close()
            await self._server.wait_closed()
            temporary.unlink(missing_ok=True)
            raise
        return self

    async def __aexit__(self, _kind, _value, _traceback):
        self._server.close()
        await self._server.wait_closed()
        try:
            info = json.loads(self.endpoint.read_text())
            if info.get('token') == self._token:
                self.endpoint.unlink()
        except (OSError, ValueError, AttributeError):
            return

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_id = None
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=10)
            if len(raw) > _MAX_MESSAGE or not raw.endswith(b'\n'):
                raise ControlError('invalid_request', 'Expected one bounded JSON line.')
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ControlError('invalid_request', 'Expected an object.')
            request_id = request.get('id')
            token = request.get('token')
            if not isinstance(token, str) or not hmac.compare_digest(token, self._token):
                raise ControlError('unauthorized', 'Invalid local control credential.')
            method, params = request.get('method'), request.get('params', {})
            if not isinstance(method, str) or method not in self.methods:
                raise ControlError('unknown_method', 'Unknown control method.')
            if not isinstance(params, dict):
                raise ControlError('invalid_params', 'Expected a parameter object.')
            result = await self.dispatch(method, params)
            response = {'id': request_id, 'result': result}
        except ControlError as error:
            response = {'id': request_id, 'error': {'code': error.code, 'message': str(error)}}
        except (ValueError, TimeoutError):
            response = {'id': request_id, 'error': {
                'code': 'invalid_request', 'message': 'Malformed or oversized control request.'}}
        except Exception:  # noqa: BLE001 - never expose document data or backend tracebacks
            response = {'id': request_id, 'error': {
                'code': 'backend_error',
                'message': 'Backend failed; inspect state before retrying.'}}
        try:
            encoded = json.dumps(response, ensure_ascii=False).encode() + b'\n'
            if len(encoded) > _MAX_MESSAGE:
                failure = {'id': request_id, 'error': {
                    'code': 'response_too_large', 'message': 'Request a smaller read.'}}
                encoded = json.dumps(failure).encode() + b'\n'
            writer.write(encoded)
            await writer.drain()
        except (OSError, ConnectionError):
            return
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
