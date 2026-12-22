"""Disk backup and restore for the managed macOS VM."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from .config import ConfigStore
from .qemu import QemuManager, resolve_vm_files
from .util import AppError, atomic_write_json, now_iso, read_json

BACKUP_ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}")
MAX_LABEL = 80
COPY_CHUNK = 4 * 1024 * 1024
STAGING_PREFIX = ".tmp-"
RESTORE_SUFFIX = ".restore"


class BackupError(AppError):
    code = "vm_backup_error"
    status = 409


def _clean_label(value: Any, default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise BackupError("Backup name must be text.", code="invalid_backup_label", status=400)
    if any(ord(ch) < 32 for ch in value):
        raise BackupError("Backup name contains an invalid character.", code="invalid_backup_label", status=400)
    label = value.strip()
    if len(label) > MAX_LABEL:
        raise BackupError(f"Backup name is too long (limit {MAX_LABEL} characters).", code="invalid_backup_label", status=400)
    return label or default


class VMBackupManager:
    def __init__(
        self,
        data_dir: Path,
        config_store: ConfigStore,
        qemu: QemuManager,
        provisioner: Any = None,
        gate: Any = None,
    ):
        self.data_dir = Path(data_dir)
        self.config_store = config_store
        self.qemu = qemu
        self.provisioner = provisioner
        self.gate = gate
        self.vm_dir = self.data_dir / "vm"
        self.backups_dir = self.vm_dir / "backups"
        self._op_lock = threading.Lock()

    # ---- helpers -------------------------------------------------------

    def is_busy(self) -> bool:
        return self._op_lock.locked()

    def _busy_error(self, action: str) -> BackupError:
        owner = self.gate.owner() if self.gate is not None else None
        if owner in ("backup", "restore"):
            return BackupError(
                f"A VM disk backup or restore is already running. Wait for it to finish before you {action}.",
                code="backup_busy",
            )
        return BackupError(
            f"The VM is busy. Wait for the current VM action to finish before you {action}.",
            code="vm_busy",
        )

    def _begin_operation(self, action: str) -> None:
        if not self._op_lock.acquire(blocking=False):
            raise BackupError(
                f"A VM disk backup or restore is already running. Wait for it to finish before you {action}.",
                code="backup_busy",
            )

    def _end_operation(self) -> None:
        self._op_lock.release()

    def _acquire_gate(self, owner: str, action: str) -> None:
        if self.gate is None:
            return
        if not self.gate.acquire(owner):
            raise self._busy_error(action)

    def _release_gate(self, owner: str) -> None:
        if self.gate is not None:
            self.gate.release(owner)

    def _ensure_stopped(self, cfg: dict[str, Any], action: str) -> None:
        if self.qemu is not None and self.qemu.status(cfg).get("running"):
            raise BackupError(f"Stop the macOS VM before you {action}.", code="vm_running")
        if self.provisioner is not None and self.provisioner.is_running():
            raise BackupError(f"Wait for VM setup to finish before you {action}.", code="vm_setup_busy")

    def _configured_disk(self, cfg: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
        q = cfg["runtime"]["qemu"]
        files = resolve_vm_files(q, self.data_dir)
        disk_path = files["disk_path"]
        if disk_path is None:
            raise BackupError(
                "No macOS disk image is configured. Run VM setup first or set the disk path in Runtime settings.",
                code="disk_missing",
            )
        return disk_path, q

    def _backup_id(self) -> str:
        while True:
            backup_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
            if not (self.backups_dir / backup_id).exists():
                return backup_id

    @staticmethod
    def _copy_disk(source: Path, destination: Path) -> None:
        with source.open("rb") as reader, destination.open("wb") as writer:
            while True:
                block = reader.read(COPY_CHUNK)
                if not block:
                    break
                writer.write(block)
            writer.flush()
            try:
                os.fsync(writer.fileno())
            except OSError:
                pass

    @staticmethod
    def _meta(bundle: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(bundle, dict):
            return None
        backup_id = bundle.get("id")
        if not isinstance(backup_id, str) or not BACKUP_ID_RE.fullmatch(backup_id):
            return None
        label = bundle.get("label")
        if not isinstance(label, str) or not label.strip():
            label = backup_id
        disk_format = bundle.get("disk_format")
        if disk_format not in ("qcow2", "raw"):
            disk_format = "qcow2"
        raw_bytes = bundle.get("bytes")
        size = int(raw_bytes) if isinstance(raw_bytes, int) and not isinstance(raw_bytes, bool) and raw_bytes >= 0 else 0
        created_at = bundle.get("created_at")
        if not isinstance(created_at, str):
            created_at = ""
        disk_name = bundle.get("disk_name")
        if not isinstance(disk_name, str) or not disk_name:
            disk_name = "macOS.qcow2"
        return {
            "id": backup_id,
            "label": label[:MAX_LABEL],
            "created_at": created_at,
            "bytes": size,
            "disk_name": disk_name,
            "disk_format": disk_format,
            "automatic": bool(bundle.get("automatic")),
        }

    def _load_backup(self, backup_id: str) -> tuple[Path, Path, dict[str, Any]]:
        if not isinstance(backup_id, str) or not BACKUP_ID_RE.fullmatch(backup_id):
            raise BackupError("That VM disk backup was not found.", code="backup_not_found", status=404)
        folder = self.backups_dir / backup_id
        disk = folder / "disk.qcow2"
        meta = self._meta(read_json(folder / "meta.json", None) or {})
        if not folder.is_dir() or not disk.is_file() or meta is None or meta["id"] != backup_id:
            raise BackupError("That VM disk backup was not found.", code="backup_not_found", status=404)
        if not meta["bytes"]:
            try:
                meta["bytes"] = disk.stat().st_size
            except OSError:
                pass
        return folder, disk, meta

    def _restore_temp(self, cfg: dict[str, Any]) -> Path | None:
        try:
            disk, _q = self._configured_disk(cfg)
        except BackupError:
            return None
        return disk.with_name(disk.name + RESTORE_SUFFIX)

    def _cleanup_staging(self, cfg: dict[str, Any], *, restore_temp: bool) -> None:
        if self.backups_dir.is_dir():
            try:
                children = list(self.backups_dir.iterdir())
            except OSError:
                children = []
            for child in children:
                if child.name.startswith(STAGING_PREFIX) and child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
        if restore_temp:
            temp = self._restore_temp(cfg)
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def cleanup_stale(self) -> None:
        """Remove interrupted backup and restore staging files when it is safe."""
        if not self._op_lock.acquire(blocking=False):
            return
        try:
            cfg = self.config_store.load()
            try:
                vm_running = self.qemu is not None and bool(self.qemu.status(cfg).get("running"))
            except Exception:
                vm_running = True
            setup_running = self.provisioner is not None and bool(self.provisioner.is_running())
            self._cleanup_staging(cfg, restore_temp=not (vm_running or setup_running))
        finally:
            self._end_operation()

    def _create_backup(self, cfg: dict[str, Any], label: str, *, automatic: bool) -> dict[str, Any]:
        disk, q = self._configured_disk(cfg)
        if not disk.is_file():
            raise BackupError(
                "The macOS disk image was not found. Run VM setup first or check the disk path in Runtime settings.",
                code="disk_missing",
            )
        try:
            size = disk.stat().st_size
        except OSError as exc:
            raise BackupError(f"MacRunner could not read the macOS disk: {exc}", code="disk_missing") from None
        backup_id = self._backup_id()
        staging = self.backups_dir / f"{STAGING_PREFIX}{backup_id}"
        final = self.backups_dir / backup_id
        meta = {
            "id": backup_id,
            "label": label,
            "created_at": now_iso(),
            "bytes": size,
            "disk_name": disk.name,
            "disk_format": q.get("disk_format") or "qcow2",
            "automatic": automatic,
        }
        try:
            self.backups_dir.mkdir(parents=True, exist_ok=True)
            staging.mkdir(parents=True, exist_ok=False)
            self._copy_disk(disk, staging / "disk.qcow2")
            atomic_write_json(staging / "meta.json", meta)
            os.replace(staging, final)
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise BackupError(f"MacRunner could not create the backup: {exc}", code="backup_failed", status=500) from None
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return meta

    # ---- public API ----------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        if not self.backups_dir.is_dir():
            return []
        try:
            children = list(self.backups_dir.iterdir())
        except OSError:
            return []
        items: list[dict[str, Any]] = []
        for child in children:
            if not child.is_dir() or child.name.startswith(".") or not BACKUP_ID_RE.fullmatch(child.name):
                continue
            try:
                _folder, _disk, meta = self._load_backup(child.name)
            except AppError:
                continue
            items.append(meta)
        items.sort(key=lambda item: (item.get("created_at") or "", item["id"]), reverse=True)
        return items

    def create(self, label: Any = None) -> dict[str, Any]:
        self._begin_operation("create a backup")
        try:
            cfg = self.config_store.load()
            self._ensure_stopped(cfg, "create a backup")
            clean = _clean_label(label, time.strftime("Backup %Y-%m-%d %H:%M"))
            self._acquire_gate("backup", "create a backup")
            try:
                self._cleanup_staging(cfg, restore_temp=True)
                return self._create_backup(cfg, clean, automatic=False)
            finally:
                self._release_gate("backup")
        finally:
            self._end_operation()

    def restore(self, backup_id: str) -> dict[str, Any]:
        self._begin_operation("restore a backup")
        try:
            cfg = self.config_store.load()
            self._ensure_stopped(cfg, "restore a backup")
            _folder, source_disk, meta = self._load_backup(backup_id)
            target, q = self._configured_disk(cfg)
            current_format = q.get("disk_format") or "qcow2"
            if meta["disk_format"] != current_format:
                raise BackupError(
                    f"This backup uses {meta['disk_format']} format, but Runtime settings use {current_format}. Change Disk format to {meta['disk_format']} before you restore this backup.",
                    code="disk_format_mismatch",
                )
            self._acquire_gate("restore", "restore a backup")
            try:
                self._cleanup_staging(cfg, restore_temp=True)
                safety = None
                if target.is_file():
                    safety = self._create_backup(cfg, _clean_label(f"Before restore {backup_id}", backup_id), automatic=True)
                staging = target.with_name(target.name + RESTORE_SUFFIX)
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    self._copy_disk(source_disk, staging)
                    os.replace(staging, target)
                except OSError as exc:
                    try:
                        staging.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise BackupError(f"MacRunner could not restore the backup: {exc}", code="restore_failed", status=500) from None
                except BaseException:
                    try:
                        staging.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                return {"restored": meta, "safety_backup": safety}
            finally:
                self._release_gate("restore")
        finally:
            self._end_operation()

    def remove(self, backup_id: str) -> dict[str, Any]:
        if not self._op_lock.acquire(blocking=False):
            raise BackupError(
                "A VM disk backup or restore is already running. Wait for it to finish before you delete a backup.",
                code="backup_busy",
            )
        try:
            folder, _disk, meta = self._load_backup(backup_id)
            try:
                shutil.rmtree(folder)
            except OSError as exc:
                raise BackupError(f"MacRunner could not delete the backup: {exc}", code="backup_delete_failed", status=500) from None
            return meta
        finally:
            self._end_operation()

    def total_bytes(self) -> int:
        return sum(int(item.get("bytes") or 0) for item in self.list())
