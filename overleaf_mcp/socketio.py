"""Legacy Socket.IO 0.9 client — the wire transport beneath the editor.

Overleaf speaks the legacy Socket.IO 0.9 protocol (``python-socketio`` cannot),
where each frame is ``<type>:<id>:<endpoint>:<data>`` with types 0=disconnect,
1=connect, 2=heartbeat, 5=event, 6=ack, 7=error. This class owns the connection
only: the HTTP handshake, the WebSocket, a receive thread that parses frames,
an ack registry so emitted events block for their replies, and heartbeat
responses. Application logic lives in a subclass overriding ``_on_event``,
``_on_transport_error``, and ``_on_disconnect``.
"""

import contextlib
import json
import logging
import threading
import time
from urllib.parse import urlparse

from websocket import ABNF
from websocket import WebSocketException
from websocket import create_connection

from .session import AuthError
from .session import OverleafSession

_LOGGER = logging.getLogger(__name__)

_FRAME_DISCONNECT = "0"
_FRAME_HEARTBEAT = "2"
_FRAME_EVENT = "5"
_FRAME_ACK = "6"
_FRAME_ERROR = "7"

_CONNECT_TIMEOUT_SECONDS = 20.0
_DEFAULT_HEARTBEAT_TIMEOUT_SECONDS = 60.0
_HEARTBEAT_GRACE_SECONDS = 15.0
_MIN_READ_TIMEOUT_SECONDS = 45.0


def wire_json(value) -> str:
    """Serializes compact JSON with real UTF-8 rather than surrogate escapes."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def decode_legacy_payload(value):
    """Decodes Overleaf's legacy byte-string JSON values.

    Socket.IO 0.9 carries application strings as UTF-8 bytes represented by
    Latin-1 code points inside an otherwise valid JSON frame. Decode that layer
    once after JSON parsing. Strings that are already Unicode, or are not a
    valid UTF-8 byte sequence, are preserved.

    Args:
        value: Parsed JSON value containing dictionaries, lists, and scalars.

    Returns:
        The same structure with legacy string values decoded to Unicode.
    """
    if isinstance(value, str):
        try:
            return value.encode("latin-1").decode("utf-8")
        except UnicodeError:
            return value
    if isinstance(value, list):
        return [decode_legacy_payload(item) for item in value]
    if isinstance(value, dict):
        return {
            decode_legacy_payload(key): decode_legacy_payload(item)
            for key, item in value.items()
        }
    return value


def parse_handshake(body: str) -> tuple[str, float]:
    """Parses a Socket.IO 0.9 handshake body ``<sid>:<hb>:<close>:<transports>``.

    Args:
        body: Raw HTTP response text from ``/socket.io/1/``.

    Returns:
        Tuple of ``(socket_id, heartbeat_timeout_seconds)``.

    Raises:
        SocketIOError: If ``body`` is malformed (e.g., an HTML error page).
    """
    parts = body.strip().split(":")
    if len(parts) < 4:
        raise SocketIOError("Malformed Socket.IO handshake response")
    socket_id = parts[0].strip()
    if not socket_id or any(char.isspace() or char in "<>" for char in socket_id):
        raise SocketIOError("Invalid Socket.IO session id in handshake")
    try:
        heartbeat = float(parts[1])
    except ValueError:
        heartbeat = _DEFAULT_HEARTBEAT_TIMEOUT_SECONDS
    if heartbeat <= 0:
        heartbeat = _DEFAULT_HEARTBEAT_TIMEOUT_SECONDS
    return socket_id, heartbeat


class SocketIOError(RuntimeError):
    """A real-time transport operation failed or timed out."""


class _AckSlot:
    """Mailbox where the receive thread delivers the ack for one sent event."""

    __slots__ = ("error", "payload", "ready")

    def __init__(self):
        self.ready = threading.Event()
        self.payload = None
        self.error: str | None = None


class SocketIOClient:
    """Legacy Socket.IO 0.9 connection: handshake, receive loop, acks, emit."""

    def __init__(self, session: OverleafSession, base_url: str):
        self.session = session
        self._base_url = base_url
        self.ws = None
        self._closed = False
        self._disconnected = False
        self._recv_thread: threading.Thread | None = None
        self._lock = threading.Lock()  # Guards ack registry and close state.
        self._send_lock = threading.Lock()  # Serializes WebSocket sends.
        self._next_message_id = 0
        self._ack_slots: dict[int, _AckSlot] = {}

    # ---------- connection ----------

    def _open(self, project_id: str) -> None:
        """Performs handshake, opens the WebSocket, and starts receive thread."""
        handshake = self.session.get(
            f"/socket.io/1/?projectId={project_id}&t={int(time.time() * 1000)}"
        )
        if handshake.status_code in (401, 403):
            raise AuthError(
                f"socket.io handshake unauthorized: HTTP {handshake.status_code}"
            )
        if handshake.status_code != 200:
            raise SocketIOError(
                f"socket.io handshake failed: HTTP {handshake.status_code}"
            )
        socket_id, heartbeat_timeout = parse_handshake(handshake.text)
        read_timeout = max(
            heartbeat_timeout + _HEARTBEAT_GRACE_SECONDS,
            _MIN_READ_TIMEOUT_SECONDS,
        )

        parsed = urlparse(self._base_url)
        scheme = "wss" if parsed.scheme.lower() == "https" else "ws"
        ws_url = (
            f"{scheme}://{parsed.netloc}/socket.io/1/websocket/"
            f"{socket_id}?projectId={project_id}"
        )
        # Iterate the raw jar rather than the name-keyed mapping: Overleaf
        # rotates overleaf_session2, so two cookies can share a name and
        # `.items()` would raise CookieConflict.
        cookie_header = "; ".join(
            f"{cookie.name}={cookie.value}"
            for cookie in self.session.http.cookies.jar
        )
        self.ws = create_connection(
            ws_url,
            header=[
                f"Cookie: {cookie_header}",
                "User-Agent: Mozilla/5.0 (overleaf-mcp)",
            ],
            origin=self._base_url,
            timeout=_CONNECT_TIMEOUT_SECONDS,
        )
        if hasattr(self.ws, "settimeout"):
            self.ws.settimeout(read_timeout)
        self._recv_thread = threading.Thread(
            target=self._receive_frames, daemon=True
        )
        self._recv_thread.start()

    def close(self) -> None:
        """Closes the connection and wakes any blocked callers or workers."""
        self._mark_disconnected("Socket.IO connection closed")

    def _mark_disconnected(self, reason: str) -> None:
        """Idempotently marks the socket closed, fails acks, and notifies hooks."""
        with self._lock:
            self._closed = True
            if self._disconnected:
                return
            self._disconnected = True
            pending_slots = list(self._ack_slots.values())
            self._ack_slots.clear()

        for slot in pending_slots:
            slot.error = reason
            slot.ready.set()

        self._on_disconnect(reason)
        with contextlib.suppress(Exception):
            if self.ws is not None:
                self.ws.close()

    def _on_disconnect(self, reason: str) -> None:
        """Hook called once when the transport closes or drops."""

    def _on_transport_error(self, reason: str) -> None:
        """Hook called when the server sends a Socket.IO type-7 error frame."""

    # ---------- receive ----------

    def _receive_frames(self) -> None:
        reason = "Socket.IO connection closed"
        try:
            while not self._closed:
                opcode, payload = self.ws.recv_data()
                if opcode == ABNF.OPCODE_CLOSE:
                    reason = "Socket.IO connection closed by server"
                    return
                if opcode != ABNF.OPCODE_TEXT or not payload:
                    continue
                if not isinstance(payload, bytes):
                    raise SocketIOError("websocket text payload was not bytes")
                if not self._handle_frame(payload.decode("utf-8")):
                    reason = "Socket.IO server requested disconnect"
                    return
        except (
            WebSocketException,
            SocketIOError,
            OSError,
            UnicodeError,
        ) as error:
            reason = f"Socket.IO connection lost: {error}"
        finally:
            self._mark_disconnected(reason)

    def _handle_frame(self, frame: str) -> bool:
        """Processes one text frame; returns False when the server disconnects."""
        frame_type, _, remainder = frame.partition(":")
        if frame_type == _FRAME_DISCONNECT:
            return False
        if frame_type == _FRAME_HEARTBEAT:
            self._send_raw(_FRAME_HEARTBEAT + "::")
        elif frame_type == _FRAME_ACK:
            self._resolve_ack(remainder)
        elif frame_type == _FRAME_EVENT:
            raw = remainder.split(":", 2)[-1]
            try:
                message = decode_legacy_payload(json.loads(raw))
            except json.JSONDecodeError:
                return True
            if not isinstance(message, dict):
                return True
            args = message.get("args", [])
            if not isinstance(args, list):
                args = [args]
            try:
                self._on_event(message.get("name"), args)
            except Exception:
                _LOGGER.exception(
                    "Unhandled error in Socket.IO event %r", message.get("name")
                )
        elif frame_type == _FRAME_ERROR:
            reason = remainder.split(":", 2)[-1] or "Socket.IO error"
            with contextlib.suppress(Exception):
                self._on_transport_error(reason)
        # Frame type 1 (connect) and other control frames need no handling.
        return True

    def _on_event(self, name: str | None, args: list) -> None:
        """Hook: handles an inbound event frame. Overridden by subclasses."""

    def _resolve_ack(self, remainder: str) -> None:
        # remainder looks like "::<id>+<json>"; strip the two empty fields.
        data = remainder.split(":", 2)[-1]
        id_field, plus, raw_payload = data.partition("+")
        try:
            ack_id = int(id_field)
        except ValueError:
            return
        with self._lock:
            slot = self._ack_slots.pop(ack_id, None)
        if slot is None:
            return
        try:
            slot.payload = (
                decode_legacy_payload(json.loads(raw_payload))
                if plus and raw_payload
                else [None]
            )
        except json.JSONDecodeError:
            slot.payload = [None]
        slot.ready.set()

    # ---------- send ----------

    def _emit(self, name: str, args: list, timeout: float = 20.0):
        """Sends an event and blocks until its ack arrives, returning payload."""
        with self._lock:
            if self._closed or self.ws is None:
                raise SocketIOError("Socket.IO connection is closed")
            self._next_message_id += 1
            message_id = self._next_message_id
            slot = _AckSlot()
            self._ack_slots[message_id] = slot
        try:
            with self._send_lock:
                self.ws.send(
                    f"5:{message_id}+::"
                    + wire_json({"name": name, "args": args})
                )
        except Exception as error:
            with self._lock:
                self._ack_slots.pop(message_id, None)
            raise SocketIOError(f"Failed sending {name}: {error}") from error
        if not slot.ready.wait(timeout):
            with self._lock:
                self._ack_slots.pop(message_id, None)
            raise SocketIOError(f"Timed out waiting for ack to {name}")
        if slot.error is not None:
            raise SocketIOError(slot.error)
        return slot.payload

    def _send_raw(self, frame: str) -> None:
        if self._closed or self.ws is None:
            return
        with contextlib.suppress(Exception), self._send_lock:
            self.ws.send(frame)
