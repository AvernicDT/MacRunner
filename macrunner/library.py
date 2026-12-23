"""Installed app library with atomic metadata writes."""

from __future__ import annotations

import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

from .util import AppError, atomic_write_json, is_valid_app_id, now_iso, read_json


class LibraryError(AppError):
    code = "library_error"


class Library:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.apps_root = self.data_dir / "apps"
        self.staging_root = self.apps_root / ".staging"
        self.trash_root = self.data_dir / "tmp" / "trash"
        self.index_path = self.data_dir / "library.json"
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] | None = None
        self.apps_root.mkdir(parents=True, exist_ok=True)
        self.staging_root.mkdir(parents=True, exist_ok=True)
        self.trash_root.mkdir(parents=True, exist_ok=True)

    def _load_locked(self) -> dict[str, dict[str, Any]]:
        if self._records is None:
            raw = read_json(self.index_path, None)
            records: dict[str, dict[str, Any]] = {}
            if isinstance(raw, dict) and isinstance(raw.get("apps"), dict):
                for app_id, record in raw["apps"].items():
                    if is_valid_app_id(app_id) and isinstance(record, dict):
                        records[app_id] = record
            self._records = records
        return self._records

    def _save_locked(self) -> None:
        atomic_write_json(self.index_path, {"version": 1, "apps": self._records or {}})

    def list_apps(self) -> list[dict[str, Any]]:
        with self._lock:
            records = self._load_locked()
            apps = [dict(record) for record in records.values()]
        apps.sort(key=lambda item: str(item.get("added_at") or ""), reverse=True)
        return apps

    def get_app(self, app_id: str) -> dict[str, Any] | None:
        if not is_valid_app_id(app_id):
            return None
        with self._lock:
            record = self._load_locked().get(app_id)
            return dict(record) if record else None

    def find_app(self, identifier: str) -> dict[str, Any] | None:
        """Find an app by id, bundle id, or (case-insensitive) name."""
        with self._lock:
            records = list(self._load_locked().values())
        if is_valid_app_id(identifier) and identifier in {str(r.get("id")) for r in records}:
            with self._lock:
                record = self._load_locked().get(identifier)
                return dict(record) if record else None
        lowered = identifier.strip().lower()
        for record in records:
            if str(record.get("bundle_id") or "").lower() == lowered:
                return dict(record)
        for record in records:
            if str(record.get("name") or "").lower() == lowered:
                return dict(record)
        for record in records:
            if str(record.get("bundle_name") or "").lower() in (lowered, lowered + ".app"):
                return dict(record)
        return None

    def app_dir(self, app_id: str) -> Path:
        if not is_valid_app_id(app_id):
            raise LibraryError("The app id is not valid.")
        return self.apps_root / app_id

    def icon_path(self, app_id: str) -> Path | None:
        record = self.get_app(app_id)
        if not record or not record.get("icon_file"):
            return None
        candidate = self.app_dir(app_id) / str(record["icon_file"])
        return candidate if candidate.is_file() else None

    def source_path(self, record: dict[str, Any]) -> Path | None:
        if record.get("source_file"):
            candidate = self.app_dir(str(record["id"])) / str(record["source_file"])
            return candidate if candidate.is_file() else None
        return None

    def bundle_path(self, record: dict[str, Any]) -> Path | None:
        if not record.get("app_dir") or not record.get("bundle_name"):
            return None
        candidate = self.app_dir(str(record["id"])) / str(record["app_dir"]) / str(record["bundle_name"])
        return candidate if candidate.is_dir() else None

    def allocate_id(self, identity: str, bundle_name: str, bundle_id: str) -> str:
        import hashlib

        def make(seed: str) -> str:
            return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]

        base = make(identity.lower())
        with self._lock:
            records = self._load_locked()
            candidate = base
            counter = 1
            while candidate in records:
                existing = records[candidate]
                same = (bundle_id and existing.get("bundle_id") == bundle_id) or (
                    not bundle_id and existing.get("bundle_name") == bundle_name and existing.get("bundle_id", "") == ""
                )
                if same:
                    return candidate
                counter += 1
                candidate = make(f"{identity.lower()}:{bundle_name}:{counter}")
            return candidate

    def finalize_install(self, app_id: str, staging_dir: Path, record: dict[str, Any]) -> dict[str, Any]:
        """Move a prepared staging folder into the library and save its record."""
        if not is_valid_app_id(app_id):
            raise LibraryError("The app id is not valid.")
        staging_dir = Path(staging_dir)
        if not staging_dir.is_dir():
            raise LibraryError("The install staging folder is missing.")
        final_dir = self.app_dir(app_id)
        backup_dir = self.trash_root / f"{app_id}-{uuid.uuid4().hex[:8]}"
        with self._lock:
            records = self._load_locked()
            previous = records.get(app_id)
            had_previous_dir = final_dir.exists()
            try:
                if final_dir.exists():
                    shutil.move(str(final_dir), str(backup_dir))
                shutil.move(str(staging_dir), str(final_dir))
            except OSError as exc:
                if had_previous_dir and backup_dir.exists() and not final_dir.exists():
                    try:
                        shutil.move(str(backup_dir), str(final_dir))
                    except OSError:
                        pass
                raise LibraryError(f"MacRunner could not save the installed app: {exc}", code="save_failed") from None
            full_record = dict(record)
            full_record["id"] = app_id
            try:
                records[app_id] = full_record
                self._save_locked()
            except Exception:
                records.pop(app_id, None)
                if previous is not None:
                    records[app_id] = previous
                # Roll back the folder too.
                try:
                    if final_dir.exists():
                        shutil.rmtree(final_dir, ignore_errors=True)
                    if backup_dir.exists():
                        shutil.move(str(backup_dir), str(final_dir))
                except OSError:
                    pass
                raise
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            return dict(full_record)

    def update_app(self, app_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            records = self._load_locked()
            record = records.get(app_id)
            if record is None:
                return None
            record.update(fields)
            record["updated_at"] = now_iso()
            self._save_locked()
            return dict(record)

    def mark_launched(self, app_id: str) -> dict[str, Any] | None:
        with self._lock:
            records = self._load_locked()
            record = records.get(app_id)
            if record is None:
                return None
            record["last_launched_at"] = now_iso()
            record["run_count"] = int(record.get("run_count") or 0) + 1
            record["updated_at"] = now_iso()
            self._save_locked()
            return dict(record)

    def remove_app(self, app_id: str) -> dict[str, Any] | None:
        if not is_valid_app_id(app_id):
            return None
        trash = self.trash_root / f"{app_id}-{uuid.uuid4().hex[:8]}"
        with self._lock:
            records = self._load_locked()
            record = records.pop(app_id, None)
            if record is None:
                return None
            final_dir = self.app_dir(app_id)
            had_dir = final_dir.exists()
            try:
                if had_dir:
                    shutil.move(str(final_dir), str(trash))
            except OSError as exc:
                records[app_id] = record
                raise LibraryError(
                    f"MacRunner could not remove the local app files. Close any program using them and try again. ({exc})",
                    code="remove_failed",
                ) from None
            self._save_locked()
        if trash.exists():
            shutil.rmtree(trash, ignore_errors=True)
        return dict(record)

    def cleanup_staging(self, max_age_hours: int = 24) -> None:
        """Remove abandoned staging folders left by crashed installs."""
        import time

        cutoff = time.time() - max_age_hours * 3600
        for root in (self.staging_root, self.trash_root):
            try:
                children = list(root.iterdir())
            except OSError:
                continue
            for child in children:
                try:
                    if child.stat().st_mtime < cutoff:
                        if child.is_dir():
                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            child.unlink(missing_ok=True)
                except OSError:
                    continue
