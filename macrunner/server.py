"""Local HTTP API, static UI server, and WebSocket VNC bridge."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import secrets
import shutil
import socket
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .backups import BACKUP_ID_RE, VMBackupManager
from .config import ConfigStore, ConfigError
from .dmg import dmg_tool_label, find_7zip
from .installer import Installer
from .library import Library, LibraryError
from .provision import DEFAULT_DISK_GB, DEFAULT_MACOS_VERSION, MACOS_VERSIONS, VmProvisioner
from .qemu import OSK_RE, QemuError, QemuManager
from .remote import find_ssh_tool
from .runtime import RuntimeManager
from .sshkey import ensure_ssh_key, inspect_ssh_key, managed_key_path
from .util import AppError, OperationGate, atomic_write_json, default_data_dir, ensure_dir, now_iso, read_json, safe_relative_path, sanitize_upload_filename
from .websocket import accept_key, bridge_websocket

LOG = logging.getLogger("macrunner.server")
STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_PORT = 3847
SESSION_RE = re.compile(r"^[a-f0-9]{24}$")
MAX_JSON_BYTES = 1024 * 1024
CHUNK = 1024 * 1024


def _max_upload_bytes() -> int:
    raw = os.environ.get("MACRUNNER_MAX_UPLOAD_MB", "16384")
    try:
        megabytes = int(raw)
    except ValueError:
        megabytes = 16384
    megabytes = max(1, min(megabytes, 262144))
    return megabytes * 1024 * 1024


MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}


class UploadStore:
    def __init__(self, data_dir: Path, max_bytes: int | None = None):
        self.root = Path(data_dir) / "tmp" / "uploads"
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes if max_bytes is not None else _max_upload_bytes()
        self._lock = threading.RLock()
        self._totals: dict[str, int] = {}

    def cleanup_stale(self, max_age_hours: int = 24) -> None:
        cutoff = time.time() - max_age_hours * 3600
        try:
            children = list(self.root.iterdir())
        except OSError:
            return
        for child in children:
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                continue

    def _session_dir(self, session_id: str) -> Path:
        if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
            raise AppError("This upload session is not valid. Choose the file again.", code="upload_not_found", status=404)
        directory = self.root / session_id
        if not (directory / "meta.json").is_file():
            raise AppError("This upload session expired. Choose the file again.", code="upload_not_found", status=404)
        return directory

    def _meta(self, session_id: str) -> tuple[Path, dict[str, Any]]:
        directory = self._session_dir(session_id)
        meta = read_json(directory / "meta.json", None)
        if not isinstance(meta, dict) or meta.get("kind") not in ("file", "folder"):
            raise AppError("This upload session is damaged. Choose the file again.", code="upload_not_found", status=404)
        return directory, meta

    def create(self, kind: str, filename: str) -> dict[str, Any]:
        if kind not in ("file", "folder"):
            raise AppError("Upload kind must be “file” or “folder”.", code="invalid_upload")
        cleaned = sanitize_upload_filename(filename)
        session_id = secrets.token_hex(12)
        directory = self.root / session_id
        (directory / "files").mkdir(parents=True, exist_ok=False)
        meta = {"kind": kind, "filename": cleaned, "created_at": now_iso()}
        atomic_write_json(directory / "meta.json", meta)
        with self._lock:
            self._totals[session_id] = 0
        return {"session_id": session_id, "kind": kind, "filename": cleaned, "max_bytes": self.max_bytes}

    def write_file(self, session_id: str, relative: str | None, rfile: BinaryIO, length: int) -> int:
        directory, meta = self._meta(session_id)
        files_root = (directory / "files").resolve()
        if meta["kind"] == "file":
            relative_path = Path(meta["filename"])
        else:
            if not relative:
                raise AppError("A relative file path is required for folder uploads.", code="invalid_path")
            relative_path = safe_relative_path(relative)
        target = (files_root / relative_path).resolve()
        if files_root not in target.parents:
            raise AppError("The upload path is unsafe.", code="invalid_path")
        if length < 0:
            raise AppError("A valid Content-Length header is required.", code="length_required", status=411)
        if length > self.max_bytes:
            raise AppError(
                f"This file is larger than the {self.max_bytes // (1024 * 1024)} MB upload limit. Raise MACRUNNER_MAX_UPLOAD_MB if needed.",
                code="upload_too_large",
                status=413,
            )
        old_size = target.stat().st_size if target.is_file() else 0
        with self._lock:
            current_total = self._totals.get(session_id, 0)
            if current_total - old_size + length > self.max_bytes:
                raise AppError(
                    f"This upload is larger than the {self.max_bytes // (1024 * 1024)} MB limit. Raise MACRUNNER_MAX_UPLOAD_MB if needed.",
                    code="upload_too_large",
                    status=413,
                )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AppError(f"MacRunner could not create an upload folder: {exc}", code="upload_failed") from None
        temp = target.with_name(f".{target.name}.part-{uuid.uuid4().hex[:8]}")
        written = 0
        try:
            with temp.open("wb") as output:
                remaining = length
                while remaining > 0:
                    chunk = rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    output.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            if written != length:
                raise AppError("The upload ended early. Try again.", code="upload_incomplete")
            os.replace(temp, target)
        except AppError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except OSError as exc:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise AppError(f"MacRunner could not save the uploaded file: {exc}", code="upload_failed") from None
        with self._lock:
            self._totals[session_id] = self._totals.get(session_id, 0) - old_size + length
        return written

    def prepare_commit(self, session_id: str) -> tuple[dict[str, Any], Path, Path]:
        directory, meta = self._meta(session_id)
        files_root = directory / "files"
        if meta["kind"] == "file":
            source = files_root / meta["filename"]
            if not source.is_file():
                raise AppError("No file was uploaded for this install. Choose the file again.", code="upload_missing")
            return meta, source, directory
        if not files_root.is_dir():
            raise AppError("No folder was uploaded for this install. Choose the folder again.", code="upload_missing")
        has_file = False
        for _root, _dirs, files in os.walk(files_root):
            if files:
                has_file = True
                break
        if not has_file:
            raise AppError("The uploaded folder is empty.", code="upload_missing")
        return meta, files_root, directory

    def discard(self, session_id: str) -> None:
        if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
            return
        directory = self.root / session_id
        shutil.rmtree(directory, ignore_errors=True)
        with self._lock:
            self._totals.pop(session_id, None)


class AppContext:
    def __init__(self, data_dir: Path | None = None, max_upload_bytes: int | None = None):
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
        ensure_dir(self.data_dir)
        ensure_dir(self.data_dir / "tmp")
        self.config_store = ConfigStore(self.data_dir)
        self.library = Library(self.data_dir)
        self.installer = Installer(self.library, self.data_dir)
        self.qemu = QemuManager(self.data_dir, self.config_store)
        self.vm_gate = OperationGate()
        self.provisioner = VmProvisioner(self.data_dir, self.config_store, qemu=self.qemu, gate=self.vm_gate)
        self.runtime = RuntimeManager(self.config_store, self.library, self.qemu, self.data_dir, provisioner=self.provisioner, gate=self.vm_gate)
        self.backups = VMBackupManager(self.data_dir, self.config_store, self.qemu, provisioner=self.provisioner, gate=self.vm_gate)
        self.uploads = UploadStore(self.data_dir, max_upload_bytes)
        try:
            self.backups.cleanup_stale()
            self.library.cleanup_staging()
            self.uploads.cleanup_stale()
        except (OSError, AppError):
            pass

    def vm_setup_payload(self, full: bool = True, state: dict[str, Any] | None = None) -> dict[str, Any]:
        state = state if state is not None else self.provisioner.status()
        if full:
            return state
        keys = ("status", "ready", "running", "current_step", "message", "error", "macos_version", "macos_label", "disk_gb", "current_macos_version", "checks", "preflight", "updated_at", "macos_versions")
        return {key: state.get(key) for key in keys}

    def backups_payload(self) -> dict[str, Any]:
        items = self.backups.list()
        return {
            "backups": items,
            "total_bytes": sum(int(item.get("bytes") or 0) for item in items),
            "dir": str(self.backups.backups_dir),
        }

    def ssh_key_payload(self) -> dict[str, Any]:
        cfg = self.config_store.load()
        info = inspect_ssh_key(self.data_dir)
        configured = str(cfg["runtime"]["ssh"].get("key_path") or "")
        info["configured_key_path"] = configured
        if configured:
            left = os.path.normcase(os.path.abspath(os.path.expanduser(configured)))
            right = os.path.normcase(os.path.abspath(os.path.expanduser(str(info["key_path"]))))
            info["saved"] = left == right
        else:
            info["saved"] = False
        return info

    def diagnostics(self) -> dict[str, Any]:
        cfg = self.config_store.load()
        setup_state = self.provisioner.status(cfg=cfg)
        runtime_state = self.runtime.status(refresh=False, cfg=cfg, setup=setup_state)
        doctor = self.runtime.doctor(refresh=False)
        backup_items = self.backups.list()
        try:
            key_info = inspect_ssh_key(self.data_dir)
        except AppError as exc:
            key_info = {"exists": False, "key_path": str(managed_key_path(self.data_dir)), "public_key": "", "error": exc.message}
        settings = self.config_store.redacted()
        extra_args = settings["runtime"]["qemu"].get("extra_args")
        if isinstance(extra_args, str):
            settings["runtime"]["qemu"]["extra_args"] = OSK_RE.sub(r"\1***", extra_args)
        return {
            "generated_at": now_iso(),
            "version": __version__,
            "redacted": True,
            "note": "The Apple OSK, private SSH key, and uploaded files are not included.",
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "python": platform.python_version(),
            },
            "runtime": runtime_state,
            "settings": settings,
            "doctor": doctor,
            "vm_setup": setup_state,
            "qemu_command": self.qemu.command_preview(cfg),
            "qemu_log": self.qemu.logs(120),
            "backups": backup_items,
            "ssh_key": key_info,
        }

    def overview(self, refresh: bool = False) -> dict[str, Any]:
        cfg = self.config_store.load()
        setup_state = self.provisioner.status(cfg=cfg)
        status = self.runtime.status(refresh=refresh, cfg=cfg, setup=setup_state)
        apps = self.library.list_apps()
        running = set(status.get("running_ids") or [])
        for app in apps:
            app["running"] = app["id"] in running
        extractor = dmg_tool_label()
        return {
            "version": __version__,
            "platform": platform.system(),
            "data_dir": str(self.data_dir),
            "apps": apps,
            "counts": {
                "apps": len(apps),
                "running": sum(1 for app in apps if app["running"]),
                "library_bytes": sum(int(app.get("size_bytes") or 0) for app in apps),
            },
            "runtime": status,
            "vm_setup": self.vm_setup_payload(full=False, state=setup_state),
            "extractor": extractor or "",
            "dmg_reader_ready": bool(extractor),
        }

    def settings_payload(self) -> dict[str, Any]:
        cfg = self.config_store.load()
        setup_state = self.provisioner.status(cfg=cfg)
        return {
            "runtime": self.config_store.redacted()["runtime"],
            "tools": {
                "dmg_reader": dmg_tool_label() or "",
                "sevenzip": find_7zip() or "",
                "ssh": find_ssh_tool("ssh") or "",
                "scp": find_ssh_tool("scp") or "",
                "qemu": setup_state["checks"].get("qemu_path") or "",
            },
            "paths": {
                "data_dir": str(self.data_dir),
                "library": str(self.library.apps_root),
                "vm_dir": str(self.provisioner.vm_dir),
            },
            "vm_setup": self.vm_setup_payload(full=False, state=setup_state),
            "version": __version__,
        }


class MacRunnerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler: type[BaseHTTPRequestHandler], app_context: AppContext):
        super().__init__(server_address, handler)
        self.app = app_context


class MacRunnerHandler(BaseHTTPRequestHandler):
    server_version = "MacRunner"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    server: MacRunnerHTTPServer  # type: ignore[assignment]

    # ---- basic response helpers ---------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache: str = "no-store",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        self.close_connection = True

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, message: str, code: str = "error", detail: str = "") -> None:
        payload: dict[str, Any] = {"error": {"code": code, "message": message}}
        if detail:
            payload["error"]["detail"] = detail
        self._send_json(status, payload)

    def _send_file(self, path: Path, *, cache: str = "no-cache", csp: bool = False) -> None:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            self._send_error_json(404, "File not found.", code="not_found")
            return
        except OSError as exc:
            self._send_error_json(500, f"Could not read the file: {exc}")
            return
        content_type = MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")
        extra: dict[str, str] = {}
        if csp:
            extra["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; font-src 'self'; connect-src 'self' ws: wss:; "
                "frame-ancestors *; base-uri 'self'; form-action 'self'"
            )
        self._send_bytes(200, data, content_type, cache=cache, extra_headers=extra)

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise AppError("A Content-Length header is required.", code="length_required", status=411)
        try:
            length = int(raw_length)
        except ValueError:
            raise AppError("Content-Length is not valid.", code="bad_request") from None
        if length < 0 or length > MAX_JSON_BYTES:
            raise AppError("The request body is too large.", code="too_large", status=413)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise AppError("The request body must be valid JSON.", code="bad_json") from None
        if not isinstance(payload, dict):
            raise AppError("The request body must be a JSON object.", code="bad_json")
        return payload

    def _read_optional_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return {}
        try:
            length = int(raw_length)
        except ValueError:
            raise AppError("Content-Length is not valid.", code="bad_request") from None
        if length == 0:
            return {}
        return self._read_json()

    def _require_app(self, app_id: str) -> dict[str, Any]:
        record = self.app.library.get_app(app_id)
        if record is None:
            raise AppError("That app is not in the library.", code="app_not_found", status=404)
        return record

    @property
    def app(self) -> AppContext:
        return self.server.app

    # ---- dispatch -------------------------------------------------------

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _require_same_origin(self) -> None:
        """Block cross-site browser requests to the local API and WebSocket.

        Non-browser clients (curl, tests, the CLI) send no Origin header and
        still work. Browsers always send Origin on POST/PUT/DELETE and on
        WebSocket upgrades, and send Sec-Fetch-Site on modern versions.
        """
        origin = (self.headers.get("Origin") or "").strip()
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site == "cross-site":
            raise AppError("MacRunner refused a request from another site.", code="cross_origin_blocked", status=403)
        if fetch_site == "same-origin":
            # Browsers set this header themselves and scripts cannot change
            # it. It stays "same-origin" behind a reverse proxy that rewrites
            # the Host header (for example a preview URL).
            return
        if not origin:
            return
        parsed = urlsplit(origin)
        scheme = (parsed.scheme or "").lower()
        netloc = (parsed.netloc or "").lower()
        if scheme not in ("http", "https") or not netloc:
            raise AppError("MacRunner refused a request from another site.", code="cross_origin_blocked", status=403)
        host_header = (self.headers.get("Host") or "").strip().lower()
        forwarded_host = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
        if netloc == host_header or (forwarded_host and netloc == forwarded_host):
            return
        hostname = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port is None:
            port = 443 if scheme == "https" else 80
        if hostname in ("127.0.0.1", "localhost", "::1") and port == int(self.server.server_address[1]):
            return
        LOG.warning(
            "Blocked cross-origin request: origin=%r host=%r forwarded_host=%r",
            origin,
            self.headers.get("Host"),
            self.headers.get("X-Forwarded-Host"),
        )
        raise AppError("MacRunner refused a request that came from another site.", code="cross_origin_blocked", status=403)

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if method not in ("GET", "HEAD"):
                self._require_same_origin()
            if path.startswith("/api/"):
                self._handle_api(method, path, query)
            elif path == "/ws/vnc":
                if method != "GET":
                    raise AppError("WebSocket connections require GET.", code="method_not_allowed", status=405)
                self._handle_websocket()
            elif method in ("GET", "HEAD"):
                self._handle_static(path)
            else:
                raise AppError("Method not allowed.", code="method_not_allowed", status=405)
        except AppError as exc:
            self._send_error_json(exc.status, exc.message, exc.code, exc.detail)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            LOG.error("Unhandled request error for %s %s\n%s", method, self.path, traceback.format_exc())
            try:
                self._send_error_json(500, "An unexpected error happened inside MacRunner. Check the MacRunner console for details.", code="internal_error")
            except OSError:
                pass
            self.close_connection = True

    # ---- API ------------------------------------------------------------

    def _handle_api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        app = self.app
        if method == "GET":
            if path == "/api/health":
                self._send_json(200, {"ok": True, "name": "MacRunner", "version": __version__})
                return
            if path == "/api/overview":
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, app.overview(refresh=refresh))
                return
            if path == "/api/apps":
                self._send_json(200, {"apps": app.library.list_apps()})
                return
            match = re.fullmatch(r"/api/apps/([a-f0-9]{12})/icon", path)
            if match:
                icon = app.library.icon_path(match.group(1))
                if icon is None:
                    raise AppError("This app has no icon.", code="not_found", status=404)
                self._send_file(icon, cache="public, max-age=300")
                return
            if path == "/api/settings":
                self._send_json(200, app.settings_payload())
                return
            if path == "/api/doctor":
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, app.runtime.doctor(refresh=refresh))
                return
            if path == "/api/runtime/status":
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, {"runtime": app.runtime.status(refresh=refresh)})
                return
            if path == "/api/runtime/qemu/logs":
                try:
                    lines = int(query.get("lines", ["80"])[0])
                except ValueError:
                    lines = 80
                self._send_json(200, {"logs": app.qemu.logs(lines)})
                return
            if path == "/api/runtime/qemu/command":
                self._send_json(200, {"command": app.qemu.command_preview()})
                return
            if path == "/api/runtime/vm/setup":
                self._send_json(200, app.vm_setup_payload(full=True))
                return
            if path == "/api/runtime/vm/backups":
                self._send_json(200, {"ok": True, **app.backups_payload()})
                return
            if path == "/api/runtime/ssh-key":
                self._send_json(200, {"ok": True, **app.ssh_key_payload()})
                return
            if path == "/api/diagnostics":
                self._send_json(200, app.diagnostics())
                return
            if path == "/api/display":
                target, reason = app.runtime.display_target()
                self._send_json(200, {"ready": target is not None, "reason": reason, "ws_path": "/ws/vnc"})
                return
            raise AppError("API endpoint not found.", code="not_found", status=404)

        if method == "POST":
            if path == "/api/install/begin":
                body = self._read_json()
                created = app.uploads.create(body.get("kind", ""), body.get("filename", ""))
                self._send_json(200, created)
                return
            if path == "/api/install/commit":
                self._handle_install_commit()
                return
            match = re.fullmatch(r"/api/apps/([a-f0-9]{12})/launch", path)
            if match:
                self._require_app(match.group(1))
                result = app.runtime.launch(match.group(1))
                self._send_json(200, {"ok": True, **result})
                return
            match = re.fullmatch(r"/api/apps/([a-f0-9]{12})/quit", path)
            if match:
                self._require_app(match.group(1))
                result = app.runtime.quit(match.group(1))
                self._send_json(200, {"ok": True, **result})
                return
            if path == "/api/runtime/test":
                status = app.runtime.test_connection()
                self._send_json(200, {"ok": bool(status["online"]), "runtime": status})
                return
            if path == "/api/runtime/qemu/start":
                result = app.runtime.start_vm()
                self._send_json(200, {"ok": True, **result, "runtime": app.runtime.status(cfg=app.config_store.load())})
                return
            if path == "/api/runtime/qemu/stop":
                result = app.runtime.stop_vm()
                self._send_json(200, {"ok": True, **result, "runtime": app.runtime.status(cfg=app.config_store.load())})
                return
            if path == "/api/runtime/vm/setup":
                body = self._read_optional_json()
                cfg = app.config_store.load()
                macos_version = body.get("macos_version")
                if macos_version is None or macos_version == "":
                    stored = cfg["runtime"]["qemu"].get("vm_macos_version") or ""
                    macos_version = stored if stored in MACOS_VERSIONS else DEFAULT_MACOS_VERSION
                if not isinstance(macos_version, str):
                    raise AppError("Choose macOS Sonoma, Sequoia, or Tahoe.", code="invalid_macos_version")
                disk_gb = body.get("disk_gb", DEFAULT_DISK_GB)
                force = body.get("force", False)
                if not isinstance(force, bool):
                    raise AppError("force must be true or false.", code="bad_request")
                state = app.provisioner.start(macos_version, disk_gb, force)
                app.runtime.invalidate()
                self._send_json(202, {"ok": True, "setup": state})
                return
            if path == "/api/runtime/vm/setup/cancel":
                state = app.provisioner.cancel()
                app.runtime.invalidate()
                self._send_json(200, {"ok": True, "setup": state})
                return
            if path == "/api/runtime/ssh-key":
                result = ensure_ssh_key(app.data_dir)
                app.config_store.update({"runtime": {"ssh": {"key_path": result["key_path"]}}})
                app.runtime.invalidate()
                self._send_json(200, {"ok": True, **result, "saved": True})
                return
            if path == "/api/runtime/vm/backups":
                body = self._read_optional_json()
                backup = app.backups.create(body.get("label"))
                self._send_json(200, {"ok": True, "backup": backup, **app.backups_payload()})
                return
            match = re.fullmatch(rf"/api/runtime/vm/backups/({BACKUP_ID_RE.pattern})/restore", path)
            if match:
                result = app.backups.restore(match.group(1))
                app.runtime.invalidate()
                self._send_json(200, {"ok": True, **result, **app.backups_payload()})
                return
            raise AppError("API endpoint not found.", code="not_found", status=404)

        if method == "PUT":
            match = re.fullmatch(r"/api/install/upload/([a-f0-9]{24})", path)
            if match:
                self._handle_upload(match.group(1), query)
                return
            if path == "/api/settings":
                body = self._read_json()
                if "runtime" not in body:
                    raise ConfigError("runtime is required.")
                app.config_store.update(body)
                app.runtime.invalidate()
                self._send_json(200, app.settings_payload())
                return
            raise AppError("API endpoint not found.", code="not_found", status=404)

        if method == "DELETE":
            match = re.fullmatch(r"/api/apps/([a-f0-9]{12})", path)
            if match:
                app_id = match.group(1)
                self._require_app(app_id)
                app.library.remove_app(app_id)
                remote = app.runtime.remove_remote(app_id)
                self._send_json(200, {"ok": True, "removed": True, **remote})
                return
            match = re.fullmatch(rf"/api/runtime/vm/backups/({BACKUP_ID_RE.pattern})", path)
            if match:
                removed = app.backups.remove(match.group(1))
                self._send_json(200, {"ok": True, "removed_backup": removed, **app.backups_payload()})
                return
            raise AppError("API endpoint not found.", code="not_found", status=404)

        raise AppError("Method not allowed.", code="method_not_allowed", status=405)

    def _handle_upload(self, session_id: str, query: dict[str, list[str]]) -> None:
        app = self.app
        # Look up the session first so we can give useful errors before reading the body.
        _dir, meta = app.uploads._meta(session_id)
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise AppError("A Content-Length header is required for uploads.", code="length_required", status=411)
        try:
            length = int(raw_length)
        except ValueError:
            raise AppError("Content-Length is not valid.", code="bad_request") from None
        relative = None
        if meta["kind"] == "folder":
            values = query.get("path", [])
            if not values or not values[0]:
                raise AppError("A relative file path is required for folder uploads.", code="invalid_path")
            relative = values[0]
        written = app.uploads.write_file(session_id, relative, self.rfile, length)
        self._send_json(200, {"ok": True, "received": written})

    def _handle_install_commit(self) -> None:
        app = self.app
        body = self._read_json()
        session_id = body.get("session_id")
        if not isinstance(session_id, str):
            raise AppError("session_id is required.", code="bad_request")
        meta, source, _directory = app.uploads.prepare_commit(session_id)
        try:
            if meta["kind"] == "file":
                result = app.installer.install_path(source, move_source=True)
            else:
                candidate = source / meta["filename"]
                if meta["filename"].lower().endswith(".app") and candidate.is_dir():
                    target = candidate
                elif candidate.is_dir() and (candidate / "Contents" / "Info.plist").is_file():
                    target = candidate
                else:
                    target = source
                result = app.installer.install_path(target, move_source=False)
            self._send_json(200, {"ok": True, **result})
        finally:
            app.uploads.discard(session_id)

    # ---- static files ---------------------------------------------------

    def _handle_static(self, path: str) -> None:
        if path in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html", cache="no-cache", csp=True)
            return
        if path == "/favicon.ico":
            favicon = STATIC_DIR / "favicon.ico"
            if favicon.is_file():
                self._send_file(favicon, cache="public, max-age=3600")
            else:
                raise AppError("File not found.", code="not_found", status=404)
            return
        if path == "/favicon.svg":
            self._send_file(STATIC_DIR / "favicon.svg", cache="public, max-age=3600")
            return
        if path.startswith("/static/"):
            relative = unquote(path[len("/static/"):])
            try:
                safe = safe_relative_path(relative)
            except AppError:
                raise AppError("File not found.", code="not_found", status=404) from None
            target = (STATIC_DIR / safe).resolve()
            static_root = STATIC_DIR.resolve()
            if static_root not in target.parents or not target.is_file():
                raise AppError("File not found.", code="not_found", status=404)
            cache = "no-cache" if target.suffix.lower() in (".html", ".css", ".js") else "public, max-age=3600"
            self._send_file(target, cache=cache)
            return
        raise AppError("File not found.", code="not_found", status=404)

    # ---- WebSocket VNC bridge -------------------------------------------

    def _handle_websocket(self) -> None:
        self._require_same_origin()
        headers = self.headers
        upgrade = (headers.get("Upgrade") or "").strip().lower()
        connection = (headers.get("Connection") or "").lower()
        key = headers.get("Sec-WebSocket-Key") or ""
        version = (headers.get("Sec-WebSocket-Version") or "").strip()
        if upgrade != "websocket" or "upgrade" not in connection or not key:
            raise AppError("This endpoint needs a WebSocket upgrade.", code="bad_websocket", status=400)
        if version and version != "13":
            raise AppError("Only WebSocket version 13 is supported.", code="bad_websocket", status=426)
        target, reason = self.app.runtime.display_target()
        if target is None:
            raise AppError(reason or "The VNC display is not ready.", code="display_unavailable", status=503)
        try:
            upstream = socket.create_connection(target, timeout=3.0)
        except OSError:
            raise AppError("MacRunner could not connect to the VNC display.", code="display_unavailable", status=503) from None
        upstream.settimeout(None)
        requested = [part.strip() for part in (headers.get("Sec-WebSocket-Protocol") or "").split(",") if part.strip()]
        selected = "binary" if "binary" in requested else ""
        response_lines = [
            "HTTP/1.1 101 Switching Protocols",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Accept: {accept_key(key)}",
        ]
        if selected:
            response_lines.append(f"Sec-WebSocket-Protocol: {selected}")
        LOG.info("VNC WebSocket bridge opened to %s:%s", target[0], target[1])
        try:
            self.connection.sendall(("\r\n".join(response_lines) + "\r\n\r\n").encode("ascii"))
        except OSError:
            upstream.close()
            self.close_connection = True
            return
        self.close_connection = True
        bridge_websocket(self.connection, self.rfile, upstream)
        LOG.info("VNC WebSocket bridge closed")


def make_server(host: str, port: int, app_context: AppContext | None = None, data_dir: Path | None = None) -> MacRunnerHTTPServer:
    context = app_context or AppContext(data_dir)
    return MacRunnerHTTPServer((host, int(port)), MacRunnerHandler, context)
