"""Legacy Socket.IO 0.9 client — the wire transport beneath the editor.

Overleaf speaks the legacy Socket.IO 0.9 protocol (python-socketio cannot), where
each frame is ``<type>:<id>:<endpoint>:<data>`` with types 1=connect, 2=heartbeat,
5=event, 6=ack. This class owns the connection only: the HTTP handshake, the
websocket, a receive thread that parses frames, an ack registry so an emitted
event can block for its reply, and heartbeat replies. It knows nothing about
documents — application logic lives in a subclass, which handles inbound events by
overriding ``_on_event`` and cleans up its workers via ``_before_close``.
"""

import contextlib
import json
import threading
import time
from urllib.parse import urlparse

from websocket import ABNF
from websocket import create_connection

from .session import AuthError
from .session import OverleafSession

_FRAME_HEARTBEAT = "2"
_FRAME_EVENT = "5"
_FRAME_ACK = "6"


def wire_json(value) -> str:
    """Serializes compact JSON with real UTF-8 rather than surrogate escapes."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def decode_legacy_payload(value):
    """Decodes Overleaf's legacy byte-string JSON values.

    Socket.IO 0.9 carries application strings as UTF-8 bytes represented by
    Latin-1 code points inside an otherwise valid JSON frame. Decode that layer
    once after JSON parsing. Strings that are already Unicode, or are not a valid
    UTF-8 byte sequence, are preserved.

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


class SocketIOError(RuntimeError):
    """A real-time transport operation failed or timed out."""


class _AckSlot:
    """A mailbox where the receive thread drops the ack for one sent event."""

    __slots__ = ("payload", "ready")

    def __init__(self):
        self.ready = threading.Event()
        self.payload = None


class SocketIOClient:
    """A legacy Socket.IO 0.9 connection: handshake, receive loop, acks, emit."""

    def __init__(self, session: OverleafSession, base_url: str):
        self.session = session
        self._base_url = base_url
        self.ws = None
        self._closed = False
        self._recv_thread: threading.Thread | None = None
        self._lock = threading.Lock()  # guards the ack registry
        self._send_lock = threading.Lock()  # serialize websocket sends
        self._next_message_id = 0
        self._ack_slots: dict[int, _AckSlot] = {}

    # ---------- connection ----------

    def _open(self, project_id: str) -> None:
        """Handshake, open the websocket, and start the receive thread."""
        handshake = self.session.http.get(
            f"/socket.io/1/?projectId={project_id}&t={int(time.time() * 1000)}"
        )
        if handshake.status_code != 200:
            raise AuthError(
                f"socket.io handshake failed: HTTP {handshake.status_code}"
            )
        socket_id = handshake.text.split(":", 1)[0]
        host = urlparse(self._base_url).netloc
        scheme = "wss" if self._base_url.startswith("https") else "ws"
        ws_url = f"{scheme}://{host}/socket.io/1/websocket/{socket_id}?projectId={project_id}"
        # Iterate the raw jar rather than the name-keyed mapping: Overleaf rotates
        # overleaf_session2, so two cookies can share a name and `.items()` would
        # raise CookieConflict. Sending both (as httpx does for HTTP) is fine.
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
            timeout=30,
        )
        self._recv_thread = threading.Thread(
            target=self._receive_frames, daemon=True
        )
        self._recv_thread.start()

    def close(self) -> None:
        self._closed = True
        self._before_close()  # let the subclass wake its own workers
        with contextlib.suppress(Exception):
            if self.ws:
                self.ws.close()

    def _before_close(self) -> None:
        """Hook: the subclass wakes its own workers before the socket closes."""

    # ---------- receive ----------

    def _receive_frames(self) -> None:
        try:
            while not self._closed:
                opcode, payload = self.ws.recv_data()
                if opcode == ABNF.OPCODE_CLOSE:
                    return
                if opcode != ABNF.OPCODE_TEXT or not payload:
                    continue
                if not isinstance(payload, bytes):
                    raise SocketIOError("websocket text payload was not bytes")
                self._handle_frame(payload.decode("utf-8"))
        except Exception:
            pass  # Connection dropped; callers reconnect on next use.

    def _handle_frame(self, frame: str) -> None:
        frame_type, _, remainder = frame.partition(":")
        if frame_type == _FRAME_HEARTBEAT:
            self._send_raw(_FRAME_HEARTBEAT + "::")
        elif frame_type == _FRAME_ACK:
            self._resolve_ack(remainder)
        elif frame_type == _FRAME_EVENT:
            raw = remainder.split(":", 2)[-1]
            try:
                message = decode_legacy_payload(json.loads(raw))
            except json.JSONDecodeError:
                return
            self._on_event(message.get("name"), message.get("args", []))
        # Frame type 1 (connect) and anything else need no handling.

    def _on_event(self, name: str | None, args: list) -> None:
        """Hook: handle an inbound event frame. Overridden by the subclass."""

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
        """Send an event and block until its ack arrives, returning the payload."""
        with self._lock:
            self._next_message_id += 1
            message_id = self._next_message_id
            slot = _AckSlot()
            self._ack_slots[message_id] = slot
        with self._send_lock:
            self.ws.send(
                f"5:{message_id}+::" + wire_json({"name": name, "args": args})
            )
        if not slot.ready.wait(timeout):
            with self._lock:
                self._ack_slots.pop(message_id, None)
            raise SocketIOError(f"Timed out waiting for ack to {name}")
        return slot.payload

    def _send_raw(self, frame: str) -> None:
        with contextlib.suppress(Exception), self._send_lock:
            self.ws.send(frame)
