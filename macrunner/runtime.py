"""High-level runtime state: VM lifecycle, SSH health, display target, and doctor checks."""

from __future__ import annotations

import json
import os
import platform
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .archive import app_arch_compatibility
from .config import ConfigStore
from .dmg import dmg_tool_label, find_7zip
from .library import Library
from .qemu import QemuManager
from .remote import MacHost, RemoteError, find_ssh_tool
from .util import AppError, is_windows, port_open, truncate


class RuntimeOffline(AppError):
    code = "runtime_offline"
    status = 409


class RuntimeManager:
    CACHE_TTL = 4.0

    def __init__(self, config_store: ConfigStore, library: Library, qemu: QemuManager, data_dir: Path, provisioner: Any = None, gate: Any = None):
        self.config_store = config_store
        self.library = library
        self.qemu = qemu
        self.provisioner = provisioner
        self.gate = gate
        self.data_dir = Path(data_dir)
        self.tmp_dir = self.data_dir / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._cache_key: str | None = None
        self._cache_at = 0.0
        self._cache_probe: dict[str, Any] | None = None

    # ---- target resolution ---------------------------------------------

    @staticmethod
    def _target(cfg: dict[str, Any]) -> dict[str, Any]:
        rt = cfg["runtime"]
        mode = rt["mode"]
        ssh = rt["ssh"]
        q = rt["qemu"]
        if mode == "qemu":
            host = "127.0.0.1"
            port = int(q["ssh_port"])
            configured = bool(ssh.get("user"))
            missing = "SSH user" if not ssh.get("user") else ""
        else:
            host = ssh.get("host") or ""
            port = int(ssh.get("port") or 22)
            configured = bool(host and ssh.get("user"))
            missing = ""
            if not host:
                missing = "Mac host"
            elif not ssh.get("user"):
                missing = "SSH user"
        return {
            "mode": mode,
            "host": host,
            "port": port,
            "user": ssh.get("user") or "",
            "key_path": ssh.get("key_path") or "",
            "configured": configured,
            "missing": missing,
        }

    def get_host(self, cfg: dict[str, Any] | None = None) -> MacHost:
        cfg = cfg or self.config_store.load()
        target = self._target(cfg)
        return MacHost(
            host=target["host"],
            port=target["port"],
            user=target["user"],
            key_path=target["key_path"],
            tmp_dir=self.tmp_dir,
        )

    @staticmethod
    def _cache_key_for(cfg: dict[str, Any], target: dict[str, Any], vm_running: bool) -> str:
        return json.dumps(
            {
                "mode": target["mode"],
                "host": target["host"],
                "port": target["port"],
                "user": target["user"],
                "key": target["key_path"],
                "vm": vm_running,
            },
            sort_keys=True,
        )

    def invalidate(self) -> None:
        with self._lock:
            self._cache_key = None
            self._cache_probe = None
            self._cache_at = 0.0

    # ---- display target ------------------------------------------------

    def _display_state(
        self,
        cfg: dict[str, Any],
        qstate: dict[str, Any] | None = None,
        setup: dict[str, Any] | None = None,
        *,
        port_wait_reason: str = "The VM's display is still starting. Wait a moment and try again.",
    ) -> dict[str, Any]:
        rt = cfg["runtime"]
        display: dict[str, Any] = {"ready": False, "host": "", "port": None, "reason": "", "ws_path": "/ws/vnc"}
        if rt["mode"] == "qemu":
            state = qstate or self.qemu.status(cfg)
            if not state.get("running"):
                if setup is not None and not setup.get("ready"):
                    display["reason"] = "Prepare and start the macOS VM to use its screen."
                else:
                    display["reason"] = "Start the macOS VM to use its screen."
                return display
            host = "127.0.0.1"
            port = int(rt["qemu"]["vnc_port"])
            display["host"] = host
            display["port"] = port
            if port_open(host, port, timeout=0.5):
                display["ready"] = True
            else:
                display["reason"] = port_wait_reason
            return display
        host = (rt["remote_vnc"].get("host") or rt["ssh"].get("host") or "").strip()
        port = int(rt["remote_vnc"].get("port") or 5900)
        display["host"] = host
        display["port"] = port
        if not host:
            display["reason"] = "Set the Mac host in Runtime settings first."
        elif port_open(host, port, timeout=0.8):
            display["ready"] = True
        else:
            display["reason"] = f"No VNC display answered at {host}:{port}. Turn on Screen Sharing on the Mac and check the VNC port."
        return display

    def _display_target(self, cfg: dict[str, Any], qstate: dict[str, Any] | None = None) -> tuple[tuple[str, int] | None, str]:
        display = self._display_state(cfg, qstate, port_wait_reason="The VM's display port is not ready yet. Wait a moment and try again.")
        if display["ready"]:
            return (display["host"], int(display["port"])), ""
        return None, display["reason"]

    def display_target(self) -> tuple[tuple[str, int] | None, str]:
        cfg = self.config_store.load()
        return self._display_target(cfg)

    # ---- status ---------------------------------------------------------

    def _offline_probe(self, reason: str) -> dict[str, Any]:
        return {
            "online": False,
            "macos_version": "",
            "arch": "",
            "hostname": "",
            "home": "",
            "running_ids": [],
            "error": reason,
        }

    def status(self, refresh: bool = False, cfg: dict[str, Any] | None = None, setup: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = cfg or self.config_store.load()
        rt = cfg["runtime"]
        mode = rt["mode"]
        qstate = self.qemu.status(cfg)
        target = self._target(cfg)
        vm_running = bool(qstate.get("running"))
        if setup is None and self.provisioner is not None:
            setup = self.provisioner.status()
        setup_ready = bool(setup["ready"]) if setup is not None else bool(qstate.get("configured") and qstate.get("disk_exists"))

        if mode == "qemu" and not vm_running:
            probe = self._offline_probe("The macOS VM is stopped.")
            self.invalidate()
        else:
            key = self._cache_key_for(cfg, target, vm_running)
            with self._lock:
                fresh = (
                    not refresh
                    and self._cache_probe is not None
                    and self._cache_key == key
                    and (time.monotonic() - self._cache_at) < self.CACHE_TTL
                )
                if fresh:
                    probe = dict(self._cache_probe)
                else:
                    probe = {}
            if not fresh:
                if not target["configured"]:
                    probe = self._offline_probe(f"Set the {target['missing'] or 'Mac connection'} in Runtime settings.")
                    probe["not_configured"] = True
                else:
                    probe = self.get_host(cfg).probe()
                with self._lock:
                    self._cache_key = key
                    self._cache_at = time.monotonic()
                    self._cache_probe = dict(probe)

        online = bool(probe.get("online"))
        if online:
            reason = ""
        elif mode == "qemu" and setup is not None and setup.get("running"):
            reason = str(setup.get("message") or "Setting up the macOS VM…")
        elif mode == "qemu" and not vm_running:
            reason = "The macOS VM is not set up yet. Click Prepare macOS VM." if setup is not None and not setup_ready else "The macOS VM is stopped."
        else:
            reason = str(probe.get("error") or "The Mac is offline.")

        display = self._display_state(cfg, qstate, setup)

        if mode == "qemu":
            if setup is not None and setup.get("running"):
                summary = "Setting up VM"
            elif not setup_ready or not target["configured"]:
                summary = "Setup needed"
            elif not vm_running:
                summary = "VM stopped"
            elif online:
                summary = "Ready"
            else:
                summary = "Mac not answering"
        else:
            if not target["configured"]:
                summary = "Setup needed"
            elif online:
                summary = "Ready"
            else:
                summary = "Mac offline"

        key_path = target["key_path"]
        return {
            "mode": mode,
            "online": online,
            "summary": summary,
            "reason": reason,
            "macos": {
                "version": str(probe.get("macos_version") or ""),
                "arch": str(probe.get("arch") or ""),
                "hostname": str(probe.get("hostname") or ""),
            }
            if online
            else None,
            "running_ids": list(probe.get("running_ids") or []) if online else [],
            "vm": {
                "running": vm_running,
                "pid": qstate.get("pid") if vm_running else None,
                "started_at": qstate.get("started_at") if vm_running else None,
                "qemu_installed": bool(qstate.get("qemu_installed")),
                "qemu_path": qstate.get("qemu_path") or "",
                "configured": bool(rt["qemu"].get("disk_image")),
                "disk_exists": bool(qstate.get("disk_exists")),
                "opencore_exists": bool(qstate.get("opencore_exists")),
                "ovmf_exists": bool(qstate.get("ovmf_exists")),
                "installer_exists": bool(qstate.get("installer_exists")),
                "osk_configured": bool(qstate.get("osk_configured")),
                "setup_ready": setup_ready,
                "setup": {
                    "status": setup["status"],
                    "running": setup["running"],
                    "ready": setup["ready"],
                    "current_step": setup["current_step"],
                    "message": setup["message"],
                }
                if setup is not None
                else None,
                "vnc_port": int(rt["qemu"]["vnc_port"]),
                "ssh_port": int(rt["qemu"]["ssh_port"]),
            },
            "ssh": {
                "host": target["host"],
                "port": target["port"],
                "user": target["user"],
                "configured": target["configured"],
                "key_configured": bool(key_path),
                "key_name": os.path.basename(key_path) if key_path else "",
                "missing": target["missing"],
            },
            "display": display,
        }

    def test_connection(self) -> dict[str, Any]:
        return self.status(refresh=True)

    # ---- app lifecycle --------------------------------------------------

    def _require_app(self, app_id: str) -> dict[str, Any]:
        record = self.library.get_app(app_id)
        if record is None:
            raise AppError("That app is not in the library.", code="app_not_found", status=404)
        return record

    def require_online(self, cfg: dict[str, Any] | None = None, *, refresh: bool = False) -> dict[str, Any]:
        status = self.status(refresh=refresh, cfg=cfg)
        if not status["online"]:
            raise RuntimeOffline(status["reason"] or "The Mac is offline. Check Runtime settings.")
        return status

    def launch(self, app_id: str) -> dict[str, Any]:
        record = self._require_app(app_id)
        cfg = self.config_store.load()
        status = self.require_online(cfg)
        mac_arch = (status.get("macos") or {}).get("arch")
        compatibility = app_arch_compatibility(record.get("architectures") or [], mac_arch)
        if not compatibility["compatible"]:
            raise AppError(compatibility["message"], code="arch_incompatible", status=409)
        host = self.get_host(cfg)
        try:
            installed_now = host.ensure_installed(record, self.library)
            host.launch(record)
        except RemoteError:
            self.invalidate()
            raise
        updated = self.library.mark_launched(app_id)
        self.invalidate()
        return {"app": updated or record, "installed_now": installed_now, "compatibility": compatibility}

    def quit(self, app_id: str) -> dict[str, Any]:
        record = self._require_app(app_id)
        cfg = self.config_store.load()
        self.require_online(cfg)
        host = self.get_host(cfg)
        try:
            host.quit(record)
        except RemoteError:
            self.invalidate()
            raise
        self.invalidate()
        return {"ok": True, "app": record}

    def remove_remote(self, app_id: str) -> dict[str, Any]:
        cfg = self.config_store.load()
        mode = cfg["runtime"]["mode"]
        status = self.status(cfg=cfg)
        if not status["online"]:
            if mode == "qemu":
                warning = "The macOS VM is off, so the app was removed from this PC only."
            elif self._target(cfg)["configured"]:
                warning = "The Mac was offline, so the app was removed from this PC only."
            else:
                warning = None
            return {"remote_removed": False, "warning": warning}
        try:
            self.get_host(cfg).uninstall(app_id)
            self.invalidate()
            return {"remote_removed": True, "warning": None}
        except RemoteError as exc:
            self.invalidate()
            return {"remote_removed": False, "warning": f"Removed from this PC, but the Mac copy was not removed: {exc.message}"}

    # ---- VM lifecycle ---------------------------------------------------

    def start_vm(self) -> dict[str, Any]:
        if self.gate is not None and not self.gate.acquire("vm-start"):
            owner = self.gate.owner()
            if owner in ("backup", "restore"):
                raise AppError("A VM disk backup or restore is running. Wait for it to finish before you start the VM.", code="vm_busy", status=409)
            raise AppError("The VM is busy with another action. Wait for it to finish, then start the VM.", code="vm_busy", status=409)
        try:
            result = self.qemu.start(self.config_store.load())
            self.invalidate()
            return result
        finally:
            if self.gate is not None:
                self.gate.release("vm-start")

    def stop_vm(self) -> dict[str, Any]:
        result = self.qemu.stop(self.config_store.load())
        self.invalidate()
        return result

    # ---- doctor ---------------------------------------------------------

    @staticmethod
    def _check(check_id: str, label: str, status: str, detail: str, fix: str = "") -> dict[str, Any]:
        return {"id": check_id, "label": label, "status": status, "detail": detail, "fix": fix}

    def _dir_writable(self) -> tuple[bool, str]:
        probe = self.data_dir / f".write-test-{uuid.uuid4().hex[:8]}"
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return True, str(self.data_dir)
        except OSError as exc:
            return False, str(exc)

    def doctor(self, refresh: bool = False) -> dict[str, Any]:
        cfg = self.config_store.load()
        rt = cfg["runtime"]
        mode = rt["mode"]
        checks: list[dict[str, Any]] = []

        system = platform.system() or "Unknown"
        release = platform.release()
        machine = platform.machine()
        if is_windows():
            checks.append(self._check("platform", "This PC", "ok", f"Windows {release} ({machine})"))
        else:
            checks.append(
                self._check(
                    "platform",
                    "This PC",
                    "info",
                    f"{system} {release} ({machine}). The Windows installer and QEMU presets target Windows, but the library and remote runner also work here.",
                )
            )

        dmg_label = dmg_tool_label()
        if dmg_label:
            checks.append(self._check("dmg_reader", "DMG reader", "ok", dmg_label))
        elif platform.system() == "Windows":
            checks.append(
                self._check(
                    "dmg_reader",
                    "DMG reader",
                    "fail",
                    "7-Zip was not found. MacRunner needs it to read DMG files on Windows.",
                    "Install 7-Zip from 7-zip.org, then reopen MacRunner. If it is in a custom folder, set MACRUNNER_7Z to the full path of 7z.exe.",
                )
            )
        else:
            checks.append(
                self._check(
                    "dmg_reader",
                    "DMG reader",
                    "fail",
                    "No DMG reader (hdiutil or 7-Zip) was found.",
                    "Install 7-Zip or use macOS with hdiutil.",
                )
            )

        ssh_path = find_ssh_tool("ssh")
        scp_path = find_ssh_tool("scp")
        if ssh_path and scp_path:
            checks.append(self._check("openssh", "OpenSSH client", "ok", ssh_path))
        else:
            missing = "ssh" if not ssh_path else "scp"
            checks.append(
                self._check(
                    "openssh",
                    "OpenSSH client",
                    "fail",
                    f"The {missing} command was not found. MacRunner uses it to reach the Mac.",
                    "On Windows, open Settings → System → Optional features → Add an optional feature and install “OpenSSH Client”.",
                )
            )

        setup_state = self.provisioner.status(cfg=cfg) if self.provisioner is not None else None
        status = self.status(refresh=refresh, cfg=cfg, setup=setup_state)
        vm_state = status["vm"]
        setup = vm_state["setup"]

        if mode == "qemu":
            if setup is not None:
                if setup["status"] in ("running", "canceling"):
                    checks.append(self._check("vm_setup", "VM setup", "info", setup["message"] or "VM setup is running."))
                elif setup["ready"]:
                    checks.append(self._check("vm_setup", "VM setup", "ok", "The local macOS VM is ready to start."))
                else:
                    checks.append(
                        self._check(
                            "vm_setup",
                            "VM setup",
                            "warn",
                            "The local macOS VM is not set up yet.",
                            "Open Runtime settings and click Prepare macOS VM. MacRunner downloads QEMU, OpenCore, and the macOS recovery image, then creates the disk.",
                        )
                    )
            if vm_state["qemu_installed"]:
                checks.append(self._check("qemu", "QEMU emulator", "ok", vm_state["qemu_path"]))
            else:
                checks.append(
                    self._check(
                        "qemu",
                        "QEMU emulator",
                        "fail",
                        "qemu-system-x86_64 was not found.",
                        "Open Runtime settings and click Prepare macOS VM. MacRunner downloads QEMU automatically. Also turn on Windows Hypervisor Platform in Windows Features.",
                    )
                )
            if vm_state["disk_exists"]:
                checks.append(self._check("disk", "macOS disk image", "ok", rt["qemu"].get("disk_image") or ""))
            elif rt["qemu"].get("disk_image"):
                checks.append(
                    self._check(
                        "disk",
                        "macOS disk image",
                        "fail",
                        "The configured disk image file does not exist.",
                        "Click Prepare macOS VM in Runtime settings, or check the disk image path under Boot files and paths.",
                    )
                )
            else:
                checks.append(
                    self._check(
                        "disk",
                        "macOS disk image",
                        "fail",
                        "No macOS disk image is configured.",
                        "Click Prepare macOS VM in Runtime settings to create one automatically.",
                    )
                )
            if vm_state["opencore_exists"]:
                checks.append(self._check("opencore", "OpenCore boot image", "ok", rt["qemu"].get("opencore_image") or ""))
            elif rt["qemu"].get("opencore_image"):
                checks.append(
                    self._check(
                        "opencore",
                        "OpenCore boot image",
                        "fail",
                        "The configured OpenCore image does not exist.",
                        "Click Prepare macOS VM in Runtime settings to build it again.",
                    )
                )
            else:
                checks.append(
                    self._check(
                        "opencore",
                        "OpenCore boot image",
                        "fail",
                        "No OpenCore image is configured.",
                        "Click Prepare macOS VM in Runtime settings to build it automatically.",
                    )
                )
            if vm_state["ovmf_exists"]:
                checks.append(self._check("ovmf", "OVMF firmware", "ok", f"{rt['qemu'].get('ovmf_code')} and {rt['qemu'].get('ovmf_vars')}"))
            else:
                checks.append(
                    self._check(
                        "ovmf",
                        "OVMF firmware",
                        "fail",
                        "The OVMF code or vars file is missing.",
                        "Click Prepare macOS VM in Runtime settings. MacRunner unpacks the OVMF code and creates a matching vars file.",
                    )
                )
            if vm_state.get("installer_exists"):
                checks.append(self._check("recovery", "macOS recovery image", "ok", rt["qemu"].get("installer_image") or ""))
            else:
                checks.append(
                    self._check(
                        "recovery",
                        "macOS recovery image",
                        "fail",
                        "No usable macOS recovery image is configured.",
                        "Click Prepare macOS VM in Runtime settings. MacRunner downloads the recovery image from Apple and converts it for QEMU.",
                    )
                )
            if rt["qemu"].get("osk"):
                checks.append(self._check("osk", "Apple OSK", "ok", "An Apple SMC OSK is set and will be hidden in command previews."))
            else:
                checks.append(
                    self._check(
                        "osk",
                        "Apple OSK",
                        "fail",
                        "No Apple OSK (SMC key) is set. macOS needs one to boot in QEMU.",
                        "Click Prepare macOS VM in Runtime settings to configure the default OSK. You can also add your own in the Apple OSK field under Runtime settings.",
                    )
                )
            if vm_state["running"]:
                checks.append(self._check("vm", "Virtual machine", "ok", f"Running (process {vm_state['pid']})."))
            else:
                checks.append(
                    self._check(
                        "vm",
                        "Virtual machine",
                        "warn",
                        "The macOS VM is stopped.",
                        "Click Start VM in Runtime settings. The first boot can take a minute.",
                    )
                )
            if not rt["ssh"].get("user"):
                checks.append(
                    self._check("mac_login", "Mac login (SSH)", "fail", "No SSH user name is set.", "Set the macOS user name under Mac login in Runtime settings.")
                )
            elif not vm_state["running"]:
                checks.append(self._check("mac_login", "Mac login (SSH)", "warn", "SSH is checked after the VM starts.", "Start the VM and wait for macOS to finish booting."))
            elif status["online"]:
                mac = status["macos"]
                checks.append(
                    self._check(
                        "mac_login",
                        "Mac login (SSH)",
                        "ok",
                        f"macOS {mac['version']} · {mac['arch']} · {mac['hostname']} at 127.0.0.1:{rt['qemu']['ssh_port']}.",
                    )
                )
            else:
                checks.append(
                    self._check(
                        "mac_login",
                        "Mac login (SSH)",
                        "fail",
                        status["reason"],
                        "In macOS, turn on Remote Login (System Settings → General → Sharing). Add your public key to ~/.ssh/authorized_keys, set the SSH user and private key in Runtime settings, and check the VM SSH port.",
                    )
                )
        else:
            target = self._target(cfg)
            if target["configured"]:
                checks.append(self._check("remote_target", "Mac connection", "ok", f"{target['user']}@{target['host']}:{target['port']}"))
            else:
                checks.append(
                    self._check(
                        "remote_target",
                        "Mac connection",
                        "fail",
                        f"Missing: {target['missing'] or 'Mac host and SSH user'}.",
                        "Set the Mac host, SSH port, and user under Runtime → Remote Mac.",
                    )
                )
            if status["online"]:
                mac = status["macos"]
                checks.append(
                    self._check(
                        "remote_login",
                        "SSH login",
                        "ok",
                        f"macOS {mac['version']} · {mac['arch']} · {mac['hostname']}.",
                    )
                )
            else:
                checks.append(
                    self._check(
                        "remote_login",
                        "SSH login",
                        "fail",
                        status["reason"],
                        "Turn on Remote Login on the Mac (System Settings → General → Sharing), then check the host, port, user, and SSH key. The key must be listed in the Mac user's ~/.ssh/authorized_keys.",
                    )
                )

        display = status["display"]
        if display["ready"]:
            checks.append(
                self._check("display", "Screen sharing (VNC)", "ok", f"VNC display is ready at {display['host']}:{display['port']}.")
            )
        else:
            fix = (
                "Start the VM in Runtime settings."
                if mode == "qemu"
                else "Turn on Screen Sharing on the Mac (System Settings → General → Sharing) and check the VNC host and port."
            )
            checks.append(self._check("display", "Screen sharing (VNC)", "warn", display["reason"] or "VNC is not ready.", fix))

        writable, detail = self._dir_writable()
        if writable:
            checks.append(self._check("library", "Library folder", "ok", detail))
        else:
            checks.append(self._check("library", "Library folder", "fail", f"Not writable: {detail}", "Check folder permissions or set MACRUNNER_HOME to a writable folder."))

        fails = sum(1 for check in checks if check["status"] == "fail")
        warns = sum(1 for check in checks if check["status"] == "warn")
        return {"checks": checks, "summary": {"fails": fails, "warns": warns, "ok": len(checks) - fails - warns}}
