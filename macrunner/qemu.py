"""Managed macOS virtual machine built on QEMU, with QMP control and logs."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .config import ConfigStore, parse_extra_args
from .util import AppError, atomic_write_json, is_windows, now_iso, port_free, read_json, truncate

QEMU_EXE_NAMES = ("qemu-system-x86_64.exe", "qemu-system-x86_64", "qemu-system-x86_64w.exe")
OSK_RE = re.compile(r"(osk=)[^,\s]+")


class QemuError(AppError):
    code = "qemu_error"
    status = 409


def _resolve_path(value: str, base: Path) -> Path | None:
    if not value:
        return None
    expanded = os.path.expandvars(os.path.expanduser(value))
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate


def _file_exists(path: Path | None) -> bool:
    return bool(path and path.is_file())


def resolve_vm_files(q: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    """Resolve the QEMU executable and VM boot file paths from qemu config."""
    qemu_dir = q.get("qemu_dir") or ""
    qemu_path = find_qemu(qemu_dir) if qemu_dir else None
    managed_dir = Path(data_dir) / "tools" / "qemu"
    if not qemu_path:
        qemu_path = find_qemu(str(managed_dir))
    if not qemu_path:
        qemu_path = find_qemu(None)
    if not qemu_dir and qemu_path:
        try:
            Path(qemu_path).relative_to(managed_dir)
            qemu_dir = str(managed_dir)
        except ValueError:
            pass
    return {
        "qemu_dir": qemu_dir,
        "qemu_path": qemu_path,
        "disk_path": _resolve_path(q.get("disk_image", ""), data_dir),
        "opencore_path": _resolve_path(q.get("opencore_image", ""), data_dir),
        "ovmf_code_path": _resolve_path(q.get("ovmf_code", ""), data_dir),
        "ovmf_vars_path": _resolve_path(q.get("ovmf_vars", ""), data_dir),
        "installer_path": _resolve_path(q.get("installer_image", ""), data_dir),
    }


def inspect_vm_files(q: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    """Resolve VM paths and report which boot files exist."""
    files = resolve_vm_files(q, data_dir)
    files["qemu_installed"] = bool(files["qemu_path"])
    files["disk_exists"] = _file_exists(files["disk_path"])
    files["opencore_exists"] = _file_exists(files["opencore_path"])
    files["ovmf_code_exists"] = _file_exists(files["ovmf_code_path"])
    files["ovmf_vars_exists"] = _file_exists(files["ovmf_vars_path"])
    files["ovmf_exists"] = files["ovmf_code_exists"] and files["ovmf_vars_exists"]
    files["installer_exists"] = _file_exists(files["installer_path"])
    files["osk_configured"] = bool(q.get("osk"))
    return files


def find_qemu(qemu_dir: str | None = None) -> str | None:
    if qemu_dir:
        base = Path(os.path.expandvars(os.path.expanduser(qemu_dir)))
        for name in QEMU_EXE_NAMES:
            candidate = base / name if base.is_dir() else base
            if candidate.is_file():
                return str(candidate)
            if base.is_dir():
                for child in base.rglob(name):
                    if child.is_file():
                        return str(child)
    found = shutil.which("qemu-system-x86_64")
    if found:
        return found
    if is_windows():
        roots = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "qemu",
            Path(os.environ.get("LOCALAPPDATA", r"C:\Users\Public")) / "Programs" / "qemu",
            Path(os.environ.get("SystemDrive", "C:") + "\\") / "Program Files" / "qemu",
        ]
        for root in roots:
            for name in QEMU_EXE_NAMES:
                candidate = root / name
                if candidate.is_file():
                    return str(candidate)
    return None


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if is_windows():
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_is_qemu(pid: int) -> bool:
    """Return True only when pid is alive and is a QEMU system process.

    A state file can survive a reboot or crash, and Windows reuses process IDs.
    Checking the image name keeps MacRunner from reporting or stopping an
    unrelated program that happens to own the old PID.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not _is_pid_alive(pid):
        return False
    if is_windows():
        try:
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                buffer = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(buffer))
                if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                    return False
                return Path(buffer.value).name.lower().startswith("qemu-system")
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        proc = Path(f"/proc/{pid}")
        if proc.is_dir():
            try:
                comm = (proc / "comm").read_text(encoding="utf-8", errors="replace").strip()
                if comm.startswith("qemu-system"):
                    return True
            except OSError:
                pass
            try:
                raw = (proc / "cmdline").read_bytes()
            except OSError:
                return False
            for part in raw.split(b"\x00")[:2]:
                name = Path(part.decode("utf-8", "replace")).name
                if name.startswith("qemu-system"):
                    return True
            return False
        completed = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=3)
        return Path(completed.stdout.strip()).name.startswith("qemu-system")
    except Exception:
        return False


def _mask_osk(args: list[str]) -> list[str]:
    return [OSK_RE.sub(r"\1***", arg) for arg in args]


def format_command(args: list[str]) -> str:
    if is_windows():
        return subprocess.list2cmdline(args)
    return shlex.join(args)


class QemuManager:
    def __init__(self, data_dir: Path, config_store: ConfigStore):
        self.data_dir = Path(data_dir)
        self.config_store = config_store
        self.state_path = self.data_dir / "vm_state.json"
        self.logs_dir = self.data_dir / "logs"
        self.log_path = self.logs_dir / "qemu.log"

    # ---- configuration helpers ----------------------------------------

    def _cfg(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = config or self.config_store.load()
        q = dict(cfg["runtime"]["qemu"])
        files = resolve_vm_files(q, self.data_dir)
        q["_qemu_path"] = files["qemu_path"]
        q["_disk_path"] = files["disk_path"]
        q["_opencore_path"] = files["opencore_path"]
        q["_ovmf_code_path"] = files["ovmf_code_path"]
        q["_ovmf_vars_path"] = files["ovmf_vars_path"]
        q["_installer_path"] = files["installer_path"]
        return q

    def build_command(self, config: dict[str, Any] | None = None) -> tuple[list[str], list[str]]:
        """Return (real_args, masked_args). Masked args are safe to show in the UI."""
        q = self._cfg(config)
        qemu = q.get("_qemu_path") or QEMU_EXE_NAMES[0]
        args: list[str] = [qemu, "-name", "MacRunner macOS VM"]
        accel = q.get("accelerator", "whpx")
        args += ["-machine", f"q35,accel={accel}"]
        cpu = (q.get("cpu_model") or "").strip()
        if cpu:
            args += ["-cpu", cpu]
        cores = int(q.get("cpu_cores") or 4)
        args += ["-smp", f"{cores},sockets=1,cores={cores},threads=1"]
        args += ["-m", str(int(q.get("memory_mb") or 8192))]

        if q.get("_ovmf_code_path") and q.get("_ovmf_vars_path"):
            args += ["-drive", f"if=pflash,format=raw,readonly=on,file={q['_ovmf_code_path']}"]
            args += ["-drive", f"if=pflash,format=raw,file={q['_ovmf_vars_path']}"]

        osk = q.get("osk") or ""
        if osk:
            args += ["-device", f"isa-applesmc,osk={osk}"]

        args += ["-smbios", "type=2"]
        args += ["-device", "ich9-intel-hda", "-device", "hda-duplex"]
        args += ["-device", "ich9-ahci,id=sata"]

        if q.get("_opencore_path"):
            args += ["-drive", f"id=OpenCore,if=none,snapshot=on,format=raw,file={q['_opencore_path']}"]
            args += ["-device", "ide-hd,bus=sata.2,drive=OpenCore"]

        if q.get("_installer_path"):
            args += ["-drive", f"id=InstallMedia,if=none,format=raw,file={q['_installer_path']}"]
            args += ["-device", "ide-hd,bus=sata.3,drive=InstallMedia"]

        if q.get("_disk_path"):
            disk_format = q.get("disk_format", "qcow2")
            args += ["-drive", f"id=MacHDD,if=none,format={disk_format},file={q['_disk_path']}"]
            args += ["-device", "ide-hd,bus=sata.4,drive=MacHDD"]

        ssh_port = int(q.get("ssh_port") or 2222)
        args += ["-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{ssh_port}-:22"]
        args += ["-device", "virtio-net-pci,netdev=net0,id=net0,mac=52:54:00:c9:18:27"]
        args += ["-device", "qemu-xhci,id=xhci"]
        args += ["-device", "usb-kbd,bus=xhci.0", "-device", "usb-tablet,bus=xhci.0"]
        args += ["-device", "vmware-svga"]

        vnc_port = int(q.get("vnc_port") or 5905)
        display_number = vnc_port - 5900
        args += ["-display", "none", "-vnc", f"127.0.0.1:{display_number}"]
        qmp_port = int(q.get("qmp_port") or 4444)
        args += ["-qmp", f"tcp:127.0.0.1:{qmp_port},server=on,wait=off"]

        args += parse_extra_args(q.get("extra_args") or "")
        return args, _mask_osk(args)

    def command_preview(self, config: dict[str, Any] | None = None) -> str:
        _real, masked = self.build_command(config)
        return format_command(masked)

    # ---- lifecycle ------------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        raw = read_json(self.state_path, {})
        return raw if isinstance(raw, dict) else {}

    def _clear_state(self) -> None:
        try:
            self.state_path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _exists(path: Path | None) -> bool:
        return bool(path and path.is_file())

    def _status_for(self, q: dict[str, Any]) -> dict[str, Any]:
        state = self._load_state()
        pid = state.get("pid")
        running = _pid_is_qemu(pid) if isinstance(pid, int) and not isinstance(pid, bool) else False
        if not running and state:
            # The process exited. Keep logs, clear the stale pid after reporting it.
            self._clear_state()
        return {
            "running": running,
            "pid": pid if running else None,
            "started_at": state.get("started_at") if running else None,
            "log_path": str(self.log_path),
            "qemu_installed": bool(q["_qemu_path"]),
            "qemu_path": q["_qemu_path"] or "",
            "configured": bool(q.get("disk_image")),
            "disk_exists": self._exists(q["_disk_path"]),
            "opencore_exists": self._exists(q["_opencore_path"]),
            "ovmf_exists": self._exists(q["_ovmf_code_path"]) and self._exists(q["_ovmf_vars_path"]),
            "installer_exists": self._exists(q["_installer_path"]),
            "osk_configured": bool(q.get("osk")),
        }

    def status(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._status_for(self._cfg(config))

    def info(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        q = self._cfg(config)
        state = self._status_for(q)
        return {
            "qemu_installed": state["qemu_installed"],
            "qemu_path": state["qemu_path"],
            "disk_configured": bool(q.get("disk_image")),
            "disk_exists": state["disk_exists"],
            "opencore_configured": bool(q.get("opencore_image")),
            "opencore_exists": state["opencore_exists"],
            "ovmf_configured": bool(q.get("ovmf_code")),
            "ovmf_exists": state["ovmf_exists"],
            "installer_configured": bool(q.get("installer_image")),
            "installer_exists": state["installer_exists"],
            "osk_configured": state["osk_configured"],
            "running": state["running"],
            "pid": state["pid"],
            "started_at": state["started_at"],
            "vnc_port": q.get("vnc_port"),
            "ssh_port": q.get("ssh_port"),
            "qmp_port": q.get("qmp_port"),
        }

    def _validate_for_start(self, q: dict[str, Any]) -> None:
        if not q["_qemu_path"]:
            raise QemuError(
                "QEMU was not found. Open Runtime settings and click Prepare macOS VM to download it automatically.",
                code="qemu_missing",
            )
        if not q.get("disk_image"):
            raise QemuError(
                "No macOS disk is configured. Open Runtime settings and click Prepare macOS VM to create one.",
                code="disk_missing",
            )
        if not q["_disk_path"].is_file():
            raise QemuError(
                f"The macOS disk image was not found: {q['_disk_path']}. Click Prepare macOS VM again or check the disk path in Runtime settings.",
                code="disk_missing",
            )
        disk_format = q.get("disk_format", "qcow2")
        if disk_format == "qcow2":
            try:
                with q["_disk_path"].open("rb") as handle:
                    magic = handle.read(4)
                if magic != b"QFI\xfb" and q["_disk_path"].stat().st_size > 0:
                    raise QemuError(
                        "The disk image is set to qcow2, but its header is not qcow2. Change Disk format to raw if this is a raw disk image.",
                        code="disk_format",
                    )
            except OSError as exc:
                raise QemuError(f"MacRunner could not read the disk image: {exc}", code="disk_missing") from None
        if q.get("opencore_image") and not (q["_opencore_path"] and q["_opencore_path"].is_file()):
            raise QemuError(
                f"The OpenCore boot image was not found: {q.get('opencore_image')}. Click Prepare macOS VM again in Runtime settings.",
                code="opencore_missing",
            )
        if q.get("opencore_image"):
            if not q.get("ovmf_code") or not q.get("ovmf_vars"):
                raise QemuError(
                    "The OVMF firmware files are not configured. Click Prepare macOS VM in Runtime settings to set them up.",
                    code="ovmf_missing",
                )
            if not (q["_ovmf_code_path"] and q["_ovmf_code_path"].is_file()):
                raise QemuError(f"The OVMF code file was not found: {q.get('ovmf_code')}. Click Prepare macOS VM again.", code="ovmf_missing")
            if not (q["_ovmf_vars_path"] and q["_ovmf_vars_path"].is_file()):
                raise QemuError(f"The OVMF vars file was not found: {q.get('ovmf_vars')}. Click Prepare macOS VM again.", code="ovmf_missing")
        if not q.get("osk"):
            raise QemuError(
                "No Apple OSK is configured. Click Prepare macOS VM in Runtime settings to set one up.",
                code="osk_missing",
            )
        if q.get("installer_image") and not (q["_installer_path"] and q["_installer_path"].is_file()):
            raise QemuError(
                f"The macOS recovery image was not found: {q.get('installer_image')}. Click Prepare macOS VM again to restore it, or clear the Installer image path under Boot files and paths in Runtime settings.",
                code="installer_missing",
            )

    def start(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        current = self.status(config)
        if current["running"]:
            return {"already_running": True, **current}
        q = self._cfg(config)
        self._validate_for_start(q)
        for label, port in (("VNC", q["vnc_port"]), ("SSH", q["ssh_port"]), ("QMP", q["qmp_port"])):
            if not port_free("127.0.0.1", int(port)):
                raise QemuError(
                    f"Port {port} ({label}) is already in use on this PC. Change it in Runtime settings or close the program using it.",
                    code="port_in_use",
                )
        real_args, masked_args = self.build_command(config)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if self.log_path.exists():
            previous = self.logs_dir / "qemu.prev.log"
            try:
                os.replace(self.log_path, previous)
            except OSError:
                pass
        log_handle = self.log_path.open("wb")
        kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": log_handle, "stderr": subprocess.STDOUT, "close_fds": True}
        if is_windows():
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(real_args, **kwargs)
        except OSError as exc:
            log_handle.close()
            raise QemuError(f"QEMU could not be started: {exc}", code="qemu_start_failed") from None
        finally:
            try:
                log_handle.close()
            except Exception:
                pass
        state = {
            "pid": proc.pid,
            "started_at": now_iso(),
            "command": format_command(masked_args),
            "log_path": str(self.log_path),
        }
        atomic_write_json(self.state_path, state)
        return {"already_running": False, **self.status(config)}

    def _qmp(self, port: int, commands: list[str], timeout: float = 2.5) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                file = sock.makefile("rwb", buffering=0)

                def read_json() -> dict[str, Any] | None:
                    line = file.readline()
                    if not line:
                        return None
                    try:
                        return json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        return {}

                greeting = read_json()
                if greeting is None:
                    return False
                for index, command in enumerate(commands):
                    payload = json.dumps({"execute": command, "id": f"mr-{index}"}) + "\n"
                    file.write(payload.encode("utf-8"))
                    for _ in range(20):
                        reply = read_json()
                        if reply is None:
                            return False
                        if reply.get("id") == f"mr-{index}":
                            if "error" in reply:
                                return False
                            break
                return True
        except (OSError, ValueError):
            return False

    def _wait_exit(self, pid: int, seconds: float) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if not _is_pid_alive(pid):
                return True
            time.sleep(0.15)
        return not _is_pid_alive(pid)

    def _force_kill(self, pid: int) -> None:
        try:
            if is_windows():
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                os.kill(pid, signal.SIGTERM)
                time.sleep(0.5)
                if _is_pid_alive(pid):
                    os.kill(pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass

    def stop(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        q = self._cfg(config)
        current = self.status(config)
        if not current["running"] or not current.get("pid"):
            self._clear_state()
            return {"stopped": True, "was_running": False, **self.status(config)}
        pid = int(current["pid"])
        self._qmp(int(q["qmp_port"]), ["qmp_capabilities", "quit"], timeout=2.5)
        if not self._wait_exit(pid, 5.0):
            self._force_kill(pid)
            self._wait_exit(pid, 3.0)
        self._clear_state()
        return {"stopped": True, "was_running": True, **self.status(config)}

    def logs(self, lines: int = 80) -> str:
        lines = max(1, min(int(lines or 80), 500))
        try:
            data = self.log_path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""
        except OSError as exc:
            return f"Could not read the VM log: {exc}"
        text = "\n".join(data.splitlines()[-lines:])
        return OSK_RE.sub(r"\1***", text)
