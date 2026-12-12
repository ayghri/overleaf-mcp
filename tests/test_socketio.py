"""Unit tests for the legacy Socket.IO 0.9 transport layer."""

import json
import threading

import pytest
from websocket import ABNF

from overleaf_mcp.session import AuthError
from overleaf_mcp.socketio import SocketIOClient
from overleaf_mcp.socketio import SocketIOError
from overleaf_mcp.socketio import decode_legacy_payload
from overleaf_mcp.socketio import parse_handshake
from overleaf_mcp.socketio import wire_json


class _FakeWebSocket:
    """In-memory WebSocket double driving _receive_frames deterministically."""

    def __init__(self, frames):
        self._frames = list(frames)
        self.sent: list[str] = []
        self.closed = False
        self.timeout = None

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def recv_data(self):
        if not self._frames:
            return ABNF.OPCODE_CLOSE, b""
        item = self._frames.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def send(self, frame: str) -> None:
        self.sent.append(frame)

    def close(self) -> None:
        self.closed = True


class _RecordingSocketIO(SocketIOClient):
    def __init__(self):
        super().__init__(session=None, base_url="https://www.overleaf.com")
        self.events: list[tuple[str | None, list]] = []
        self.disconnects: list[str] = []
        self.errors: list[str] = []

    def _on_event(self, name: str | None, args: list) -> None:
        if name == "boom":
            raise RuntimeError("handler crash")
        self.events.append((name, args))

    def _on_disconnect(self, reason: str) -> None:
        self.disconnects.append(reason)

    def _on_transport_error(self, reason: str) -> None:
        self.errors.append(reason)


# ---------- wire codec & handshake ----------


def test_wire_json_emits_real_utf8_characters():
    value = {"op": [{"p": 0, "i": "café 中文 😀"}]}
    payload = wire_json(value)
    assert "café 中文 😀" in payload
    assert "\\ud83d" not in payload
    assert json.loads(payload) == value


def test_decode_legacy_payload_handles_nested_and_plain_unicode():
    legacy_quote = "“".encode().decode("latin-1")
    legacy_emoji = "😀".encode().decode("latin-1")
    payload = {
        "args": [[f"{legacy_quote}text", legacy_emoji]],
        "plain": "café",
        "num": 42,
    }
    assert decode_legacy_payload(payload) == {
        "args": [["“text", "😀"]],
        "plain": "café",
        "num": 42,
    }


def test_parse_handshake_valid_and_invalid():
    assert parse_handshake("abc123:60:60:websocket,xhr-polling") == ("abc123", 60.0)
    assert parse_handshake("sid-1:0:60:websocket") == ("sid-1", 60.0)
    assert parse_handshake("sid-1:bad:60:websocket") == ("sid-1", 60.0)

    with pytest.raises(SocketIOError, match="Malformed"):
        parse_handshake("<html>login</html>")
    with pytest.raises(SocketIOError, match="Invalid"):
        parse_handshake("<html>:60:60:websocket")


# ---------- frame handling ----------


def test_handle_frames_heartbeat_event_error_disconnect_and_malformed():
    client = _RecordingSocketIO()
    client.ws = _FakeWebSocket([])

    assert client._handle_frame("2::") is True
    assert client.ws.sent == ["2::"]

    assert client._handle_frame('5:::{"name":"ping","args":[1]}') is True
    assert client.events == [("ping", [1])]

    # Malformed JSON, non-dict JSON, and crashing handlers do not abort loop.
    assert client._handle_frame("5:::{not-json") is True
    assert client._handle_frame("5:::[1,2,3]") is True
    assert client._handle_frame('5:::{"name":"boom","args":[]}') is True

    assert client._handle_frame("7:::session expired") is True
    assert client.errors == ["session expired"]

    # Frame type 0 requests clean disconnect.
    assert client._handle_frame("0::") is False


def test_receive_frames_wakes_pending_emit_immediately_on_disconnect():
    client = _RecordingSocketIO()
    release_close = threading.Event()

    class _BlockingWS(_FakeWebSocket):
        def recv_data(self):
            release_close.wait(timeout=2.0)
            return ABNF.OPCODE_CLOSE, b""

    client.ws = _BlockingWS([])
    recv_thread = threading.Thread(target=client._receive_frames, daemon=True)
    recv_thread.start()

    error_box: list[Exception] = []

    def run_emit():
        try:
            client._emit("joinDoc", ["doc-1"], timeout=10.0)
        except SocketIOError as exc:
            error_box.append(exc)

    emit_thread = threading.Thread(target=run_emit)
    emit_thread.start()

    # Wait until emit registered its ack slot, then drop the socket.
    for _ in range(100):
        with client._lock:
            if client._ack_slots:
                break
        threading.Event().wait(0.01)

    release_close.set()
    emit_thread.join(timeout=2.0)
    recv_thread.join(timeout=2.0)

    assert not emit_thread.is_alive()
    assert len(error_box) == 1
    assert isinstance(error_box[0], SocketIOError)
    assert client._closed is True
    assert len(client.disconnects) == 1

    # Calling close() again is idempotent.
    client.close()
    assert len(client.disconnects) == 1


def test_emit_on_closed_socket_and_send_error_cleanup():
    client = _RecordingSocketIO()
    with pytest.raises(SocketIOError, match="closed"):
        client._emit("joinDoc", ["doc-1"])

    class _FailingSendWS(_FakeWebSocket):
        def send(self, frame: str) -> None:
            raise OSError("broken pipe")

    client.ws = _FailingSendWS([])
    with pytest.raises(SocketIOError, match="Failed sending"):
        client._emit("joinDoc", ["doc-1"])
    assert client._ack_slots == {}


def test_open_rejects_unauthorized_handshake_and_sets_read_timeout(monkeypatch):
    class _Resp:
        def __init__(self, code: int, text: str):
            self.status_code = code
            self.text = text

    class _Cookies:
        def __init__(self):
            self.jar: list = []

    class _HTTP:
        def __init__(self):
            self.cookies = _Cookies()

    class _Session:
        def __init__(self, resp):
            self._resp = resp
            self.http = _HTTP()

        def get(self, url: str):
            return self._resp

    # 403 -> AuthError
    c_auth = SocketIOClient(_Session(_Resp(403, "")), "https://www.overleaf.com")
    with pytest.raises(AuthError):
        c_auth._open("proj-1")

    # 502 -> SocketIOError (not AuthError)
    c_err = SocketIOClient(_Session(_Resp(502, "")), "https://www.overleaf.com")
    with pytest.raises(SocketIOError, match="HTTP 502"):
        c_err._open("proj-1")

    # 200 -> sets read timeout = heartbeat + grace (60 + 15 = 75s)
    fake_ws = _FakeWebSocket([(ABNF.OPCODE_CLOSE, b"")])
    monkeypatch.setattr(
        "overleaf_mcp.socketio.create_connection", lambda *a, **kw: fake_ws
    )
    c_ok = SocketIOClient(
        _Session(_Resp(200, "sid123:60:60:websocket")),
        "https://www.overleaf.com",
    )
    c_ok._open("proj-1")
    c_ok._recv_thread.join(timeout=2.0)
    assert fake_ws.timeout == 75.0
