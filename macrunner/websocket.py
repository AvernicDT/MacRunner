"""Minimal RFC 6455 server endpoint used to bridge noVNC to a local VNC target."""

from __future__ import annotations

import base64
import hashlib
import socket
import struct
import threading
from typing import BinaryIO

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_PAYLOAD = 16 * 1024 * 1024


class WSClosed(Exception):
    pass


class WSProtocolError(Exception):
    pass


def accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + WS_GUID).encode("ascii", "ignore")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack(">H", length))
    else:
        header.append(127)
        header.extend(struct.pack(">Q", length))
    return bytes(header) + payload


def _read_exact(rfile: BinaryIO, count: int) -> bytes:
    data = rfile.read(count)
    if data is None or len(data) < count:
        raise WSClosed()
    return bytes(data)


def read_frame(rfile: BinaryIO) -> tuple[bool, int, bytes]:
    first_two = _read_exact(rfile, 2)
    first, second = first_two[0], first_two[1]
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack(">H", _read_exact(rfile, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _read_exact(rfile, 8))[0]
    if not masked:
        raise WSProtocolError("Client frames must be masked.")
    if length > MAX_FRAME_PAYLOAD:
        raise WSProtocolError("Frame is too large.")
    mask = _read_exact(rfile, 4)
    payload = _read_exact(rfile, length) if length else b""
    if length:
        unmasked = bytearray(payload)
        for index in range(length):
            unmasked[index] ^= mask[index & 3]
        payload = bytes(unmasked)
    return fin, opcode, payload


def _safe_send(sock: socket.socket, data: bytes, lock: threading.Lock) -> bool:
    try:
        with lock:
            sock.sendall(data)
        return True
    except OSError:
        return False


def bridge_websocket(sock: socket.socket, rfile: BinaryIO, upstream: socket.socket) -> None:
    """Pump WebSocket binary payloads to the VNC socket and raw VNC bytes back."""
    send_lock = threading.Lock()
    done = threading.Event()

    def send_ws(opcode: int, payload: bytes) -> bool:
        return _safe_send(sock, encode_frame(opcode, payload), send_lock)

    def reader() -> None:
        fragment_opcode: int | None = None
        fragments = bytearray()
        try:
            while not done.is_set():
                try:
                    fin, opcode, payload = read_frame(rfile)
                except WSClosed:
                    break
                except WSProtocolError:
                    send_ws(0x8, struct.pack(">H", 1002) + b"Protocol error")
                    break
                if opcode == 0x8:  # close
                    code = payload[:2] if len(payload) >= 2 else struct.pack(">H", 1000)
                    send_ws(0x8, code)
                    break
                if opcode == 0x9:  # ping
                    send_ws(0xA, payload)
                    continue
                if opcode == 0xA:  # pong
                    continue
                if opcode in (0x1, 0x2):
                    if fragment_opcode is not None:
                        break
                    if fin:
                        if opcode == 0x2 or opcode == 0x1:
                            upstream.sendall(payload)
                    else:
                        fragment_opcode = opcode
                        fragments = bytearray(payload)
                    continue
                if opcode == 0x0:  # continuation
                    if fragment_opcode is None:
                        break
                    fragments.extend(payload)
                    if len(fragments) > MAX_FRAME_PAYLOAD:
                        send_ws(0x8, struct.pack(">H", 1009) + b"Message too large")
                        break
                    if fin:
                        upstream.sendall(bytes(fragments))
                        fragment_opcode = None
                        fragments.clear()
                    continue
                # Unknown opcode.
                break
        except (OSError, WSProtocolError):
            pass
        finally:
            done.set()
            try:
                upstream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    thread = threading.Thread(target=reader, name="macrunner-ws-reader", daemon=True)
    thread.start()
    upstream.settimeout(0.4)
    try:
        while not done.is_set():
            try:
                data = upstream.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                send_ws(0x8, struct.pack(">H", 1000))
                break
            if not send_ws(0x2, data):
                break
    finally:
        done.set()
        try:
            upstream.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            upstream.close()
        except OSError:
            pass
        thread.join(timeout=1.0)
