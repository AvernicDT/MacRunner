"""Extract a usable PNG image from a macOS .icns icon file."""

from __future__ import annotations

import struct

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# Common ICNS chunk types that store a PNG payload directly.
_PNG_TYPES = {
    b"icp4", b"icp5", b"icp6", b"ic07", b"ic08", b"ic09", b"ic10",
    b"ic11", b"ic12", b"ic13", b"ic14",
}

_KNOWN_SIZES = {
    b"icp4": 16, b"icp5": 32, b"icp6": 64,
    b"ic07": 128, b"ic08": 256, b"ic09": 512, b"ic10": 1024,
    b"ic11": 32, b"ic12": 64, b"ic13": 256, b"ic14": 512,
}


def png_from_icns(data: bytes) -> bytes | None:
    """Return the largest PNG payload inside an ICNS file, or None."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 16 or data[:4] != b"icns":
        return None
    declared = struct.unpack_from(">I", data, 4)[0]
    end = min(len(data), declared if declared >= 8 else len(data))
    offset = 8
    best: tuple[int, bytes] | None = None
    while offset + 8 <= end:
        chunk_type = bytes(data[offset : offset + 4])
        length = struct.unpack_from(">I", data, offset + 4)[0]
        if length < 8 or offset + length > end:
            break
        payload = bytes(data[offset + 8 : offset + length])
        offset += length
        if chunk_type not in _PNG_TYPES or not payload.startswith(PNG_MAGIC):
            continue
        if len(payload) < 24 or payload[12:16] != b"IHDR":
            continue
        width = struct.unpack_from(">I", payload, 16)[0]
        if width <= 0 or width > 4096:
            width = _KNOWN_SIZES.get(chunk_type, 0)
        score = width
        if best is None or score > best[0] or (score == best[0] and len(payload) < len(best[1])):
            best = (score, payload)
    return best[1] if best else None


def icon_bytes(data: bytes, filename: str = "") -> bytes | None:
    """Return PNG bytes from .icns or .png icon data."""
    if not data:
        return None
    if data.startswith(PNG_MAGIC):
        return bytes(data)
    if data[:4] == b"icns" or filename.lower().endswith(".icns"):
        return png_from_icns(data)
    return None
