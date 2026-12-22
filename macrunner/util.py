"""Shared helpers for MacRunner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

APP_ID_RE = re.compile(r"^[a-f0-9]{12}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
SSH_USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")


class AppError(Exception):
    """An expected error with a message that is safe to show to a user."""

    code = "error"
    status = 400

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None, detail: str = ""):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.detail = detail


class OperationGate:
    """One shared owner for VM lifecycle operations such as start, setup, backup, and restore."""

    def __init__(self):
        self._lock = threading.Lock()
        self._owner: str | None = None

    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    def acquire(self, owner: str) -> bool:
        with self._lock:
            if self._owner is not None:
                return False
            self._owner = owner
            return True

    def release(self, owner: str) -> None:
        with self._lock:
            if self._owner == owner:
                self._owner = None


def is_windows() -> bool:
    return os.name == "nt"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_data_dir() -> Path:
    override = os.environ.get("MACRUNNER_HOME")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "MacRunner"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MacRunner"
    return Path.home() / ".macrunner"


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def format_bytes(size: int | float | None) -> str:
    if size is None:
        return "Unknown"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def disk_free_bytes(path: Path | str) -> int | None:
    """Return the free bytes on the drive that holds path, or None."""
    candidate = Path(path)
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    try:
        return int(shutil.disk_usage(candidate).free)
    except OSError:
        return None


def total_memory_bytes() -> int | None:
    """Return the total physical memory in bytes, or None when unknown."""
    if os.name == "nt":
        try:
            import ctypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys)
        except Exception:
            pass
        return None
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        pages = int(os.sysconf("SC_PHYS_PAGES"))
        if page_size > 0 and pages > 0:
            return page_size * pages
    except (ValueError, OSError, AttributeError):
        pass
    return None


def is_valid_app_id(app_id: str) -> bool:
    return isinstance(app_id, str) and bool(APP_ID_RE.fullmatch(app_id))


def safe_relative_path(relative: str) -> Path:
    """Turn an untrusted relative upload path into a safe path below a base folder."""
    if not isinstance(relative, str) or not relative:
        raise AppError("A file path is missing.", code="invalid_path")
    if "\x00" in relative:
        raise AppError("The file path contains an invalid character.", code="invalid_path")
    normalized = relative.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise AppError("Absolute paths are not allowed in uploads.", code="invalid_path")
    parts = normalized.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise AppError("The upload path contains an unsafe folder name.", code="invalid_path")
        if ":" in part:
            raise AppError("The upload path contains an unsafe character.", code="invalid_path")
    return Path(*parts)


def sanitize_upload_filename(name: str) -> str:
    if not isinstance(name, str):
        raise AppError("A file name is missing.", code="invalid_filename")
    cleaned = name.replace("\\", "/").split("/")[-1]
    cleaned = "".join(ch for ch in cleaned if ch >= " " and ch != "\x7f").strip()
    if cleaned in ("", ".", ".."):
        raise AppError("The file name is not valid.", code="invalid_filename")
    if len(cleaned) > 200:
        stem, dot, suffix = cleaned.rpartition(".")
        if dot and len(suffix) <= 20:
            cleaned = stem[: 200 - len(suffix) - 1] + "." + suffix
        else:
            cleaned = cleaned[:200]
    return cleaned


def shell_quote(value: str) -> str:
    """Quote one value for a POSIX shell script (used only for scripts run on macOS)."""
    return "'" + str(value).replace("'", "'\\''") + "'"


def port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def port_free(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def truncate(text: str, limit: int = 600) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def find_executable(names: list[str], extra: list[Path] | None = None) -> str | None:
    import shutil

    for candidate in extra or []:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None
