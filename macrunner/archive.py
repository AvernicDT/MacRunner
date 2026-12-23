"""Safe archive handling and app bundle helpers."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path
from typing import Any, Callable

from .util import AppError, safe_relative_path

MAX_ZIP_TOTAL_BYTES = 32 * 1024**3
MAX_ZIP_FILES = 250_000
ZIP_MAGIC = b"PK\x03\x04"


def has_zip_magic(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            head = handle.read(4)
        return head.startswith(ZIP_MAGIC) or head.startswith(b"PK\x05\x06")
    except OSError:
        return False


def is_app_bundle_dir(path: Path) -> bool:
    try:
        return path.is_dir() and path.name.lower().endswith(".app") and (path / "Contents" / "Info.plist").is_file()
    except OSError:
        return False


def find_app_bundles(root: Path, max_depth: int = 4) -> list[Path]:
    """Find .app directories below root without descending into a bundle."""
    root = Path(root)
    found: list[Path] = []
    if is_app_bundle_dir(root):
        return [root]

    def walk(directory: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name.lower())
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name in ("__MACOSX", ".Trash", ".Trashes", ".Spotlight-V100", ".fseventsd"):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            child = Path(entry.path)
            if name.lower().endswith(".app"):
                if (child / "Contents" / "Info.plist").is_file():
                    found.append(child)
                continue
            if name in (".background", "Contents", "Resources"):
                continue
            walk(child, depth + 1)

    walk(root, 1)
    # Shallow bundles first, then alphabetical.
    found.sort(key=lambda p: (len(p.relative_to(root).parts), p.name.lower()))
    return found


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def choose_bundle_name(bundle_names: list[str], hint: str = "") -> str | None:
    """Pick the most likely main app from a list of .app bundle names."""
    if not bundle_names:
        return None
    cleaned: list[str] = []
    for name in bundle_names:
        normalized = name.replace("\\", "/").strip("/")
        parts = normalized.split("/")
        if not normalized or "\x00" in normalized or any(part in ("", ".", "..") for part in parts):
            continue
        if not parts[-1].lower().endswith(".app"):
            continue
        if normalized not in cleaned:
            cleaned.append(normalized)
    if not cleaned:
        return None
    hint_norm = _normalize_name(hint)
    scored = []
    for name in cleaned:
        basename = name.split("/")[-1]
        stem_norm = _normalize_name(basename[:-4] if basename.lower().endswith(".app") else basename)
        match = bool(stem_norm and hint_norm and stem_norm in hint_norm)
        depth = name.count("/")
        if match:
            scored.append((0, -len(stem_norm), depth, name.lower(), name))
        else:
            scored.append((1, depth, len(name), name.lower(), name))
    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return scored[0][4]


def bundle_names_from_paths(paths: list[str], max_depth: int = 4) -> list[str]:
    """Find first .app path components in archive entry paths."""
    found: list[str] = []
    for raw in paths:
        path = raw.replace("\\", "/")
        if "\x00" in path or path.startswith("/"):
            continue
        parts = [part for part in path.split("/") if part not in ("",)]
        if not parts or parts[0] == "__MACOSX":
            continue
        for index, part in enumerate(parts):
            if index > max_depth:
                break
            if part.lower().endswith(".app"):
                candidate = "/".join(parts[: index + 1])
                if candidate not in found:
                    found.append(candidate)
                break
    # Prefer bundles closer to the root, then alphabetical.
    found.sort(key=lambda item: (item.count("/"), item.lower()))
    return found


def _safe_zip_mode(info: zipfile.ZipInfo) -> int:
    return (info.external_attr >> 16) & 0xFFFF


def extract_zip_to(zip_path: Path, dest: Path, log: Callable[[str], None] | None = None) -> list[str]:
    """Extract a zip file into dest with path, size, mode and symlink checks."""
    warnings: list[str] = []
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    total_bytes = 0
    file_count = 0
    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise AppError(f"This ZIP file cannot be opened: {exc}", code="invalid_zip") from None
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_FILES:
            raise AppError("This ZIP file contains too many entries (limit 250,000).", code="zip_too_large")
        for info in infos:
            name = info.filename
            if not name or name.endswith("/"):
                continue
            try:
                relative = safe_relative_path(name)
            except AppError:
                raise AppError("This ZIP file contains an unsafe path.", code="unsafe_zip") from None
            target = (dest / relative).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise AppError("This ZIP file contains an unsafe path.", code="unsafe_zip")
            mode = _safe_zip_mode(info)
            file_type = stat.S_IFMT(mode)
            is_symlink = file_type == stat.S_IFLNK
            is_dir = file_type == stat.S_IFDIR
            if info.flag_bits & 0x1:
                raise AppError("Password-protected ZIP files are not supported. Use the original DMG instead.", code="encrypted_zip")
            total_bytes += max(0, info.file_size)
            if total_bytes > MAX_ZIP_TOTAL_BYTES:
                raise AppError("This ZIP file expands beyond the 32 GB safety limit.", code="zip_too_large")
            file_count += 1
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if is_symlink:
                link_target = archive.read(info).decode("utf-8", "replace").strip()
                if not link_target or "\x00" in link_target:
                    warnings.append(f"Skipped an invalid symbolic link: {name}")
                    continue
                try:
                    if target.exists() or target.is_symlink():
                        if target.is_dir() and not target.is_symlink():
                            shutil.rmtree(target)
                        else:
                            target.unlink()
                    os.symlink(link_target, target)
                except OSError:
                    # Windows usually needs developer mode for symlinks. Keep a best-effort copy.
                    try:
                        resolved_link = (target.parent / link_target).resolve()
                        if resolved_link.is_file() and dest_resolved in resolved_link.parents:
                            shutil.copyfile(resolved_link, target)
                        else:
                            target.write_text(link_target, encoding="utf-8")
                    except OSError:
                        pass
                    warnings.append(
                        "Symbolic links in this archive could not be preserved on Windows. "
                        "For complex apps, install from the original DMG instead."
                    )
                continue
            try:
                with archive.open(info) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                raise AppError(f"The ZIP file could not be extracted: {exc}", code="invalid_zip") from None
            permissions = mode & 0o777
            if permissions:
                try:
                    os.chmod(target, permissions)
                except OSError:
                    pass
            elif target.suffix.lower() in (".sh", ".command"):
                try:
                    os.chmod(target, 0o755)
                except OSError:
                    pass
            if log and file_count % 250 == 0:
                log(f"Extracted {file_count} files…")
    # Deduplicate warnings while keeping order.
    seen: set[str] = set()
    unique = []
    for warning in warnings:
        if warning not in seen:
            seen.add(warning)
            unique.append(warning)
    return unique


def directory_fingerprint(app_dir: Path) -> str:
    """A fast, stable fingerprint for an app bundle directory."""
    app_dir = Path(app_dir)
    digest = hashlib.sha256()
    digest.update(b"macrunner-bundle-v1\0")
    try:
        entries: list[tuple[str, os.stat_result | None, str]] = []
        for root, dirs, files in os.walk(app_dir, followlinks=False):
            dirs.sort()
            files.sort()
            root_path = Path(root)
            for name in dirs + files:
                full = root_path / name
                rel = full.relative_to(app_dir).as_posix()
                try:
                    if full.is_symlink():
                        entries.append((rel, None, os.readlink(full)))
                    else:
                        stat_result = full.lstat()
                        entries.append((rel, stat_result, ""))
                except OSError:
                    continue
        entries.sort(key=lambda item: item[0])
        for rel, stat_result, link_target in entries:
            if stat_result is None:
                digest.update(f"L\0{rel}\0{link_target}\0".encode("utf-8", "surrogateescape"))
            elif stat.S_ISDIR(stat_result.st_mode):
                digest.update(f"D\0{rel}\0".encode("utf-8", "surrogateescape"))
            else:
                digest.update(f"F\0{rel}\0{stat_result.st_size}\0".encode("utf-8", "surrogateescape"))
        exe = app_dir / "Contents" / "MacOS"
        if exe.is_dir():
            for item in sorted(exe.iterdir()):
                if item.is_file() and not item.is_symlink():
                    digest.update(b"E\0" + item.name.encode("utf-8", "surrogateescape") + b"\0")
                    with item.open("rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
    except OSError as exc:
        raise AppError(f"MacRunner could not read the app bundle: {exc}", code="bundle_unreadable") from None
    return digest.hexdigest()


def bundle_size(app_dir: Path) -> tuple[int, int]:
    total = 0
    count = 0
    for root, dirs, files in os.walk(app_dir, followlinks=False):
        for name in files:
            try:
                full = Path(root) / name
                if full.is_symlink():
                    continue
                total += full.lstat().st_size
                count += 1
            except OSError:
                continue
        count += len(dirs)
    return total, count


def copy_app_bundle(src: Path, dest_parent: Path, bundle_name: str, *, move: bool = False) -> Path:
    """Copy or move an app bundle to dest_parent/bundle_name."""
    src = Path(src)
    dest_parent = Path(dest_parent)
    dest_parent.mkdir(parents=True, exist_ok=True)
    dest = dest_parent / bundle_name
    if dest.exists():
        raise AppError(f"A bundle named {bundle_name} already exists in the staging folder.", code="staging_conflict")
    ignore = shutil.ignore_patterns(".DS_Store", "._*")
    if move:
        try:
            shutil.move(str(src), str(dest))
            return dest
        except OSError:
            pass
    try:
        shutil.copytree(src, dest, symlinks=True, ignore=ignore)
    except (OSError, shutil.Error) as exc:
        raise AppError(f"MacRunner could not copy the app bundle: {exc}", code="copy_failed") from None
    return dest


def _archive_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    if info.isdir():
        info.mode = 0o755
    elif info.issym() or info.islnk():
        info.mode = 0o777
    elif info.isfile():
        mode = info.mode & 0o777
        if mode & 0o111:
            info.mode = 0o755
        else:
            info.mode = 0o644
        # PNG and ICNS are the only files tiny enough to inspect cheaply for shebangs/Mach-O later.
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def _mark_macho_and_scripts(source: Path, tarinfo: tarfile.TarInfo) -> tarfile.TarInfo:
    info = _archive_filter(tarinfo)
    if not info.isfile():
        return info
    try:
        if info.size <= 64 * 1024 * 1024:
            with source.open("rb") as handle:
                head = handle.read(1024)
            if len(head) >= 4:
                magic_be = int.from_bytes(head[:4], "big")
                magic_le = int.from_bytes(head[:4], "little")
                if magic_be in (0xCAFEBABE, 0xCAFEBABF, 0xBEBAFECA, 0xBFBAFECA):
                    info.mode = 0o755
                elif magic_le in (0xFEEDFACE, 0xFEEDFACF, 0xCEFAEDFE, 0xCFFAEDFE):
                    info.mode = 0o755
                elif head.startswith(b"#!"):
                    info.mode = 0o755
        # Frameworks and helpers often hold executable binaries with no file extension.
        parts = Path(tarinfo.name).parts
        if "MacOS" in parts or "Helpers" in parts or "Helper" in parts or "XPCServices" in parts or "Frameworks" in parts:
            lower_name = Path(tarinfo.name).name.lower()
            if "." not in lower_name and info.mode == 0o644:
                info.mode = 0o755
    except OSError:
        pass
    return info


def make_app_archive(app_dir: Path, bundle_name: str, tar_path: Path) -> Path:
    """Create a tar.gz of an app bundle for upload to a Mac, keeping modes and symlinks."""
    app_dir = Path(app_dir)
    tar_path = Path(tar_path)
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tar_path, "w:gz", compresslevel=6) as archive:
            for root, dirs, files in os.walk(app_dir, followlinks=False):
                dirs.sort()
                files.sort()
                root_path = Path(root)
                rel_root = root_path.relative_to(app_dir)
                if rel_root == Path("."):
                    arc_root = bundle_name
                else:
                    arc_root = f"{bundle_name}/{rel_root.as_posix()}"
                archive.add(root_path, arcname=arc_root, recursive=False, filter=_archive_filter)
                for name in files:
                    source = root_path / name
                    arcname = f"{bundle_name}/{rel_root.as_posix()}/{name}" if rel_root != Path(".") else f"{bundle_name}/{name}"
                    archive.add(source, arcname=arcname, recursive=False, filter=lambda ti, src=source: _mark_macho_and_scripts(src, ti))
                # Symbolic links to directories appear in dirs with os.walk when followlinks=False.
                for name in list(dirs):
                    source = root_path / name
                    if source.is_symlink():
                        target = os.readlink(source)
                        arcname = f"{bundle_name}/{rel_root.as_posix()}/{name}" if rel_root != Path(".") else f"{bundle_name}/{name}"
                        info = tarfile.TarInfo(arcname)
                        info.type = tarfile.SYMTYPE
                        info.linkname = target
                        info.mode = 0o777
                        info.mtime = int(source.lstat().st_mtime)
                        archive.addfile(info)
                        dirs.remove(name)
    except OSError as exc:
        try:
            tar_path.unlink()
        except OSError:
            pass
        raise AppError(f"MacRunner could not archive the app for upload: {exc}", code="archive_failed") from None
    return tar_path


def validate_bundle_basename(name: str) -> str:
    """Bundle names are used in shell scripts on the Mac; keep them strict and safe."""
    if (
        not isinstance(name, str)
        or not name.lower().endswith(".app")
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or any(ord(ch) < 32 for ch in name)
        or name in (".app", "..app")
        or len(name) > 200
    ):
        raise AppError("The app bundle has an unsupported name.", code="invalid_bundle_name")
    return name


def app_arch_compatibility(app_architectures: list[str], mac_arch: str | None) -> dict[str, Any]:
    """Describe whether an app's architectures fit the connected Mac."""
    archs = [str(a) for a in (app_architectures or []) if a]
    mac = (mac_arch or "").strip().lower()
    if not archs or mac not in ("arm64", "x86_64"):
        return {"compatible": True, "level": "unknown", "message": ""}
    if mac == "x86_64":
        if any(a in ("x86_64", "i386") for a in archs):
            return {"compatible": True, "level": "ok", "message": ""}
        return {
            "compatible": False,
            "level": "error",
            "message": "This app is built for Apple Silicon only. The connected Mac has an Intel CPU.",
        }
    # Apple Silicon host.
    if any(a in ("arm64", "arm64e", "universal") for a in archs):
        return {"compatible": True, "level": "ok", "message": ""}
    if any(a in ("x86_64", "i386") for a in archs):
        return {
            "compatible": True,
            "level": "warn",
            "message": "This is an Intel app. It needs Rosetta 2 on an Apple Silicon Mac.",
        }
    return {"compatible": True, "level": "unknown", "message": ""}
