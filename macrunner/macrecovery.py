"""Download a macOS Recovery image from Apple, with chunklist verification.

This speaks Apple's public Internet Recovery protocol. It is a small,
standard-library implementation of the same idea as OpenCorePkg's macrecovery
tool (BSD-3-Clause, Copyright (c) 2019 vit9696).
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import struct
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .util import AppError, truncate

RECOVERY_BASE = "http://osrecovery.apple.com"
USER_AGENT = "InternetRecovery/1.0"
TYPE_SID = 16
TYPE_K = 64
TYPE_FG = 64

INFO_PRODUCT = "AP"
INFO_IMAGE_LINK = "AU"
INFO_IMAGE_HASH = "AH"
INFO_IMAGE_SESS = "AT"
INFO_SIGN_LINK = "CU"
INFO_SIGN_HASH = "CH"
INFO_SIGN_SESS = "CT"
INFO_REQUIRED = (INFO_PRODUCT, INFO_IMAGE_LINK, INFO_IMAGE_HASH, INFO_IMAGE_SESS, INFO_SIGN_LINK, INFO_SIGN_HASH, INFO_SIGN_SESS)

# Apple's public EFI ROM RSA key, used by the recovery chunklist signature.
APPLE_EFI_ROM_PUBLIC_KEY_1 = 0xC3E748CAD9CD384329E10E25A91E43E1A762FF529ADE578C935BDDF9B13F2179D4855E6FC89E9E29CA12517D17DFA1EDCE0BEBF0EA7B461FFE61D94E2BDF72C196F89ACD3536B644064014DAE25A15DB6BB0852ECBD120916318D1CCDEA3C84C92ED743FC176D0BACA920D3FCF3158AFF731F88CE0623182A8ED67E650515F75745909F07D415F55FC15A35654D118C55A462D37A3ACDA08612F3F3F6571761EFCCBCC299AEE99B3A4FD6212CCFFF5EF37A2C334E871191F7E1C31960E010A54E86FA3F62E6D6905E1CD57732410A3EB0C6B4DEFDABE9F59BF1618758C751CD56CEF851D1C0EAA1C558E37AC108DA9089863D20E2E7E4BF475EC66FE6B3EFDCF

CHUNKLIST_HEADER = struct.Struct("<4sIBBBxQQQ")
CHUNK = struct.Struct("<I32s")
CHUNKLIST_HEADER_SIZE = 0x24
CHUNK_SIZE = 0x24


class RecoveryError(AppError):
    code = "recovery_failed"
    status = 502


def _random_id(length: int) -> str:
    return "".join(secrets.choice("0123456789ABCDEF") for _ in range(length))


def _friendly_network_error(exc: Exception, what: str) -> RecoveryError:
    if isinstance(exc, urllib.error.HTTPError):
        return RecoveryError(f"Apple's recovery server answered HTTP {exc.code} while {what}.")
    if isinstance(exc, urllib.error.URLError):
        return RecoveryError(f"MacRunner could not reach Apple's recovery server while {what}: {truncate(str(exc.reason), 180)}")
    if isinstance(exc, TimeoutError):
        return RecoveryError(f"Apple's recovery server timed out while {what}.")
    return RecoveryError(f"MacRunner could not {what}: {truncate(str(exc), 180)}")


def _read_response(response: Any) -> bytes:
    try:
        return response.read()
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def _session_cookie_from_headers(headers: Any) -> str:
    cookies: list[str] = []
    if hasattr(headers, "get_all"):
        cookies = list(headers.get_all("Set-Cookie") or [])
    elif isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "set-cookie":
                cookies.extend(value if isinstance(value, list) else [value])
    for raw in cookies:
        for part in str(raw).split(";"):
            part = part.strip()
            if part.startswith("session="):
                return part
    return ""


def get_session(opener: Callable[..., Any] = urllib.request.urlopen, timeout: float = 30.0) -> str:
    headers = {"Host": "osrecovery.apple.com", "Connection": "close", "User-Agent": USER_AGENT}
    request = urllib.request.Request(f"{RECOVERY_BASE}/", headers=headers)
    try:
        response = opener(request, timeout=timeout)
    except Exception as exc:
        raise _friendly_network_error(exc, "opening a recovery session") from None
    info = getattr(response, "headers", None) or getattr(response, "info", lambda: {})()
    cookie = _session_cookie_from_headers(info)
    _read_response(response)
    if not cookie:
        raise RecoveryError("Apple's recovery server did not return a session. Try again later.")
    return cookie


def parse_image_info(text: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for line in text.splitlines():
        if ": " not in line:
            continue
        key, value = line.split(": ", 1)
        key = key.strip()
        value = value.strip()
        if key:
            info[key] = value
    missing = [key for key in INFO_REQUIRED if not info.get(key)]
    if missing:
        raise RecoveryError(f"Apple's recovery server sent an incomplete answer (missing {', '.join(missing)}). Try again later.")
    return info


def request_image_info(
    board_id: str,
    mlb: str = "00000000000000000",
    os_type: str = "default",
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = 30.0,
) -> dict[str, str]:
    if not re.fullmatch(r"Mac-[A-Za-z0-9]{8,24}", board_id or ""):
        raise RecoveryError("The macOS board ID is not valid.")
    if os_type not in ("default", "latest"):
        raise RecoveryError("The macOS recovery type must be “default” or “latest”.")
    session = get_session(opener, timeout)
    post = {
        "cid": _random_id(TYPE_SID),
        "sn": mlb,
        "bid": board_id,
        "k": _random_id(TYPE_K),
        "fg": _random_id(TYPE_FG),
        "os": os_type,
    }
    body = "\n".join(f"{key}={value}" for key, value in post.items()).encode("ascii")
    headers = {
        "Host": "osrecovery.apple.com",
        "Connection": "close",
        "User-Agent": USER_AGENT,
        "Cookie": session,
        "Content-Type": "text/plain",
    }
    request = urllib.request.Request(f"{RECOVERY_BASE}/InstallationPayload/RecoveryImage", data=body, headers=headers)
    try:
        response = opener(request, timeout=timeout)
        raw = _read_response(response)
    except RecoveryError:
        raise
    except Exception as exc:
        raise _friendly_network_error(exc, "asking for the macOS recovery image") from None
    return parse_image_info(raw.decode("utf-8", "replace"))


def _chunklist_header_and_chunks(cnk_path: Path) -> tuple[bytes, dict[str, Any], list[tuple[int, bytes]]]:
    try:
        data = Path(cnk_path).read_bytes()
    except OSError as exc:
        raise RecoveryError(f"MacRunner could not read the recovery chunk list: {exc}") from None
    if len(data) < CHUNKLIST_HEADER_SIZE:
        raise RecoveryError("The recovery chunk list is too small or damaged.")
    header_bytes = data[:CHUNKLIST_HEADER_SIZE]
    magic, header_size, file_version, chunk_method, signature_method, chunk_count, chunk_offset, signature_offset = CHUNKLIST_HEADER.unpack(header_bytes)
    if magic != b"CNKL" or header_size != CHUNKLIST_HEADER_SIZE or file_version != 1 or chunk_method != 1:
        raise RecoveryError("The recovery chunk list has an unknown format.")
    if signature_method not in (1, 2):
        raise RecoveryError("The recovery chunk list uses an unsupported signature.")
    if chunk_count <= 0 or chunk_count > 1_000_000 or chunk_offset != CHUNKLIST_HEADER_SIZE:
        raise RecoveryError("The recovery chunk list is damaged.")
    if signature_offset != chunk_offset + CHUNK_SIZE * chunk_count:
        raise RecoveryError("The recovery chunk list is damaged.")
    chunks_end = signature_offset
    if chunks_end > len(data):
        raise RecoveryError("The recovery chunk list is cut off.")
    chunks: list[tuple[int, bytes]] = []
    for index in range(chunk_count):
        start = chunk_offset + index * CHUNK_SIZE
        size, digest = CHUNK.unpack_from(data, start)
        if size <= 0 or size > 512 * 1024 * 1024:
            raise RecoveryError("The recovery chunk list contains an invalid chunk size.")
        chunks.append((int(size), digest))
    header = {
        "signature_method": signature_method,
        "chunk_count": chunk_count,
        "chunks_end": chunks_end,
        "signature_end": chunks_end + (256 if signature_method == 1 else 32),
    }
    if header["signature_end"] > len(data):
        raise RecoveryError("The recovery chunk list signature is cut off.")
    return header_bytes, header, chunks


def verify_chunklist(cnk_path: Path) -> list[tuple[int, bytes]]:
    """Validate the chunk list signature and return (chunk_size, sha256) pairs."""
    data = Path(cnk_path).read_bytes()
    header_bytes, header, chunks = _chunklist_header_and_chunks(cnk_path)
    digest = hashlib.sha256()
    digest.update(header_bytes)
    for index in range(header["chunk_count"]):
        start = CHUNKLIST_HEADER_SIZE + index * CHUNK_SIZE
        digest.update(data[start : start + CHUNK_SIZE])
    chunks_digest = digest.digest()
    chunks_end = header["chunks_end"]
    if header["signature_method"] == 2:
        raise RecoveryError("The recovery chunk list is not signed; MacRunner will not trust it.")
    signature = int.from_bytes(data[chunks_end : chunks_end + 256], "little")
    if len(data) != chunks_end + 256:
        raise RecoveryError("The recovery chunk list has an unexpected length.")
    plaintext = int(
        "0x1" + "f" * 404 + "003031300d060960864801650304020105000420" + "0" * 64,
        16,
    ) | int.from_bytes(chunks_digest, "big")
    try:
        valid = pow(signature, 0x10001, APPLE_EFI_ROM_PUBLIC_KEY_1) == plaintext
    except Exception:
        valid = False
    if not valid:
        raise RecoveryError("The recovery chunk list signature is not valid. Apple may have changed the image; try again later.")
    return chunks


def verify_image(dmg_path: Path, chunks: list[tuple[int, bytes]], *, progress: Callable[[int, int], None] | None = None, cancel_event: Any = None) -> None:
    path = Path(dmg_path)
    total_chunks = len(chunks)
    with path.open("rb") as handle:
        for index, (size, expected) in enumerate(chunks):
            if cancel_event is not None and cancel_event.is_set():
                raise RecoveryError("The macOS download was canceled.")
            remaining = size
            digest = hashlib.sha256()
            while remaining > 0:
                block = handle.read(min(1024 * 1024, remaining))
                if not block:
                    raise RecoveryError(f"The macOS recovery image is incomplete (chunk {index + 1} of {total_chunks}).")
                digest.update(block)
                remaining -= len(block)
            if digest.digest() != expected:
                raise RecoveryError(f"The macOS recovery image failed its integrity check (chunk {index + 1} of {total_chunks}).")
            if progress is not None:
                progress(index + 1, total_chunks)
        if handle.read(1):
            raise RecoveryError("The macOS recovery image is larger than its chunk list says.")


def _download_asset(
    url: str,
    cookie: str,
    destination: Path,
    *,
    progress: Callable[[int, int], None] | None = None,
    cancel_event: Any = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = 90.0,
    min_bytes: int = 0,
) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RecoveryError("Apple's recovery server sent an invalid download link.")
    headers = {
        "Host": parsed.hostname,
        "Connection": "close",
        "User-Agent": USER_AGENT,
        "Cookie": f"AssetToken={cookie}",
    }
    request = urllib.request.Request(url, headers=headers)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    try:
        response = opener(request, timeout=timeout)
    except Exception as exc:
        raise _friendly_network_error(exc, "downloading from Apple") from None
    try:
        total = 0
        try:
            total = int(response.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
        downloaded = 0
        last_report = 0.0
        with part.open("wb") as handle:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise RecoveryError("The macOS download was canceled.")
                try:
                    block = response.read(2 * 1024 * 1024)
                except Exception as exc:
                    raise _friendly_network_error(exc, "downloading from Apple") from None
                if not block:
                    break
                handle.write(block)
                downloaded += len(block)
                now = time.monotonic()
                if progress is not None and (now - last_report >= 0.15 or downloaded == total):
                    last_report = now
                    progress(downloaded, total)
            handle.flush()
            os.fsync(handle.fileno())
        if total and downloaded != total:
            raise RecoveryError(f"The macOS download ended early ({downloaded} of {total} bytes). Try again.")
        if min_bytes and downloaded < min_bytes:
            raise RecoveryError("Apple returned a file that is too small. Try again later.")
        os.replace(part, destination)
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def fetch_recovery_image(
    destination: Path,
    board_id: str,
    mlb: str = "00000000000000000",
    os_type: str = "default",
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    progress: Callable[[str, int, int], None] | None = None,
    cancel_event: Any = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Download BaseSystem.chunklist and BaseSystem.dmg into destination's folder.

    ``destination`` is the full path for BaseSystem.dmg. Returns details about
    the product and files. Raises RecoveryError on any failure.
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    info = request_image_info(board_id, mlb, os_type, opener=opener, timeout=min(timeout, 30.0))
    product = info[INFO_PRODUCT]
    chunklist_path = destination.with_suffix(".chunklist")
    part = destination.with_name(destination.name + ".part")
    try:
        if progress:
            progress("chunklist", 0, 0)
        _download_asset(
            info[INFO_SIGN_LINK],
            info[INFO_SIGN_SESS],
            chunklist_path,
            opener=opener,
            timeout=timeout,
            cancel_event=cancel_event,
            min_bytes=CHUNKLIST_HEADER_SIZE + CHUNK_SIZE + 256,
        )
        chunks = verify_chunklist(chunklist_path)
        expected_bytes = sum(size for size, _digest in chunks)
        if progress:
            progress("image", 0, expected_bytes)
        _download_asset(
            info[INFO_IMAGE_LINK],
            info[INFO_IMAGE_SESS],
            destination,
            progress=(lambda done, total: progress("image", done, total or expected_bytes)) if progress else None,
            cancel_event=cancel_event,
            opener=opener,
            timeout=timeout,
            min_bytes=16 * 1024 * 1024,
        )
        verify_image(destination, chunks, cancel_event=cancel_event)
    except RecoveryError:
        # Never leave unverified or partial files behind: a later run must not
        # mistake them for a finished download.
        for leftover in (part, destination, chunklist_path):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return {
        "product": product,
        "dmg": str(destination),
        "chunklist": str(chunklist_path),
        "bytes": destination.stat().st_size,
        "sha256": info.get(INFO_IMAGE_HASH, ""),
    }
