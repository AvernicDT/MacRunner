"""Read metadata and app icons from macOS DMG disk images."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .archive import bundle_names_from_paths, choose_bundle_name, find_app_bundles, validate_bundle_basename
from .bundle import BundleError, BundleInfo, inspect_bundle, make_bundle_info_from_parts, parse_plist, plist_fields
from .icns import icon_bytes
from .macho import analyze_macho_file
from .util import AppError, sha256_file, truncate

SEPARATOR_RE = re.compile(r"^-{5,}$")


class DmgError(AppError):
    code = "dmg_error"
    status = 400


def _existing_file(path: str | Path | None) -> str | None:
    if not path:
        return None
    candidate = Path(str(path)).expanduser()
    try:
        if candidate.is_file():
            return str(candidate)
    except OSError:
        return None
    return None


def find_7zip() -> str | None:
    env = os.environ.get("MACRUNNER_7Z")
    found = _existing_file(env)
    if found:
        return found
    project_root = Path(__file__).resolve().parent.parent
    extra: list[Path] = []
    for root in (project_root / "tools", Path(__file__).resolve().parent / "tools"):
        for name in ("7z.exe", "7zz.exe", "7z", "7zz"):
            extra.append(root / name)
    for name in ("7z.exe", "7zz.exe", "7z", "7zz"):
        which = shutil.which(name)
        if which:
            return which
    for candidate in extra:
        found = _existing_file(candidate)
        if found:
            return found
    if os.name == "nt":
        env_dirs = [
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        for base in env_dirs:
            if not base:
                continue
            for sub in ("7-Zip", os.path.join("Programs", "7-Zip"), os.path.join("Microsoft", "WinGet", "Links")):
                found = _existing_file(Path(base) / sub / "7z.exe")
                if found:
                    return found
    return None


def find_dmg_tool() -> tuple[str, str] | None:
    """Return ("hdiutil"|"7zip", path) for the best available DMG reader."""
    if sys.platform == "darwin":
        hdiutil = shutil.which("hdiutil")
        if hdiutil:
            return ("hdiutil", hdiutil)
    sevenzip = find_7zip()
    if sevenzip:
        return ("7zip", sevenzip)
    return None


def dmg_tool_label() -> str | None:
    tool = find_dmg_tool()
    if tool is None:
        return None
    kind, path = tool
    if kind == "hdiutil":
        return f"macOS hdiutil ({path})"
    return f"7-Zip ({path})"


def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise DmgError("The DMG reader could not be started because its program file is missing.") from None
    except subprocess.TimeoutExpired:
        raise DmgError("Reading the DMG took too long and was stopped.", status=504) from None
    except OSError as exc:
        raise DmgError(f"The DMG reader could not be started: {exc}") from None


def parse_7z_slt(output: str) -> list[dict[str, Any]]:
    """Parse `7z l -slt` output into entries with path, size, folder and mode."""
    lines = output.splitlines()
    in_entries = False
    current: dict[str, str] = {}
    raw_blocks: list[dict[str, str]] = []

    def flush() -> None:
        nonlocal current
        if current.get("Path"):
            raw_blocks.append(current)
        current = {}

    for line in lines:
        if not in_entries:
            if SEPARATOR_RE.fullmatch(line.strip()):
                in_entries = True
            continue
        if not line.strip():
            flush()
            continue
        if " = " in line:
            key, value = line.split(" = ", 1)
            if key == "Path" and "Path" in current:
                flush()
            current.setdefault(key.strip(), value)
        elif line.endswith(" ="):
            key = line[:-2]
            if key == "Path" and "Path" in current:
                flush()
            current.setdefault(key.strip(), "")
    flush()

    entries: list[dict[str, Any]] = []
    for block in raw_blocks:
        path = block.get("Path", "")
        if not path:
            continue
        size_raw = block.get("Size", "").strip()
        try:
            size = int(size_raw) if size_raw else 0
        except ValueError:
            size = 0
        mode = block.get("Mode", "")
        entries.append(
            {
                "path": path,
                "size": size,
                "folder": block.get("Folder", "").strip() == "+",
                "symlink": mode.startswith("l"),
            }
        )
    return entries


def _list_dmg_entries(sevenzip: str, dmg_path: Path) -> list[dict[str, Any]]:
    proc = _run([sevenzip, "l", "-slt", "-sccUTF-8", "--", str(dmg_path)], timeout=300)
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    if proc.returncode not in (0, 1):
        detail = truncate(stderr or stdout, 500)
        raise DmgError(
            "7-Zip could not read this DMG. The image may be damaged, encrypted, or use a format that 7-Zip does not support."
            + (f" Details: {detail}" if detail else ""),
            code="dmg_unreadable",
        )
    entries = parse_7z_slt(stdout)
    if not entries:
        raise DmgError("This DMG does not contain a readable file system.", code="dmg_empty")
    return entries


def _seven_so(sevenzip: str, dmg_path: Path, entry_path: str, timeout: int = 600) -> bytes | None:
    proc = _run([sevenzip, "e", "-so", "-y", "-sccUTF-8", str(dmg_path), entry_path], timeout=timeout)
    if proc.returncode not in (0, 1):
        return None
    return proc.stdout if proc.stdout else None


def _seven_extract_file(sevenzip: str, dmg_path: Path, entry_path: str, out_dir: Path, timeout: int = 600) -> Path | None:
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = _run([sevenzip, "e", "-y", "-sccUTF-8", f"-o{out_dir}", str(dmg_path), entry_path], timeout=timeout)
    if proc.returncode not in (0, 1):
        return None
    wanted = Path(entry_path).name.lower()
    candidates = [p for p in out_dir.rglob("*") if p.is_file() and not p.is_symlink() and p.name.lower() == wanted]
    if not candidates:
        return None
    # Prefer the shallowest match, then the largest file.
    candidates.sort(key=lambda p: (len(p.relative_to(out_dir).parts), -p.stat().st_size))
    return candidates[0]


def _pick_icon_entry(
    entries_by_lower: dict[str, dict[str, Any]], root: str, fields: dict[str, Any]
) -> str | None:
    resources_prefix = (root + "/Contents/Resources/").lower()
    candidates: list[str] = []
    icon_file = fields.get("icon_file") or ""
    if icon_file:
        candidates.append(icon_file)
        if not icon_file.lower().endswith(".icns"):
            candidates.append(icon_file + ".icns")
    icon_name = fields.get("icon_name") or ""
    if icon_name:
        if not icon_name.lower().endswith(".icns"):
            candidates.append(icon_name + ".icns")
        candidates.append(icon_name)
    for candidate in candidates:
        if "/" in candidate or "\\" in candidate:
            continue
        entry = entries_by_lower.get((resources_prefix + candidate).lower())
        if entry and not entry["folder"] and not entry["symlink"]:
            return str(entry["path"])
    # Scan the Resources folder for any .icns or .png icon.
    scanned: list[str] = []
    for lower, entry in entries_by_lower.items():
        if not lower.startswith(resources_prefix) or entry["folder"] or entry["symlink"]:
            continue
        remainder = lower[len(resources_prefix):]
        if "/" in remainder:
            continue
        if remainder.endswith(".icns") or "icon" in remainder and remainder.endswith(".png"):
            scanned.append(str(entry["path"]))
    scanned.sort(key=lambda p: (0 if "appicon" in p.lower() else 1, len(p), p.lower()))
    return scanned[0] if scanned else None


def _inspect_dmg_7zip(dmg_path: Path, sevenzip: str, workdir: Path) -> BundleInfo:
    entries = _list_dmg_entries(sevenzip, dmg_path)
    entries_by_lower = {str(entry["path"]).lower(): entry for entry in entries}
    bundle_names = bundle_names_from_paths([str(entry["path"]) for entry in entries])
    chosen = choose_bundle_name(bundle_names, dmg_path.stem)
    if not chosen:
        raise DmgError(
            "No .app bundle was found inside this DMG. Only DMGs that contain an application bundle are supported (not .pkg installers).",
            code="no_app_in_dmg",
        )
    try:
        bundle_name = validate_bundle_basename(chosen.replace("\\", "/").rstrip("/").split("/")[-1])
    except AppError:
        raise DmgError("The app bundle in this DMG has an unsupported name.", code="no_app_in_dmg") from None
    root_lower = chosen.lower().rstrip("/")
    warnings: list[str] = []
    plist_entry = entries_by_lower.get(f"{root_lower}/contents/info.plist")
    if not plist_entry or plist_entry["folder"]:
        raise DmgError("The app bundle in this DMG has no readable Contents/Info.plist.", code="invalid_bundle")
    plist_bytes = _seven_so(sevenzip, dmg_path, str(plist_entry["path"]))
    if not plist_bytes:
        raise DmgError("MacRunner could not read Info.plist from this DMG.", code="invalid_bundle")
    try:
        plist = parse_plist(plist_bytes)
    except BundleError as exc:
        raise DmgError(f"The app in this DMG has an invalid Info.plist: {exc.message}", code="invalid_bundle") from None
    fields = plist_fields(plist, bundle_name)

    exe_meta: dict[str, Any] | None = None
    executable_present = False
    exe_name = fields["executable"]
    if exe_name:
        exe_entry = entries_by_lower.get(f"{root_lower}/contents/macos/{exe_name.lower()}")
        if exe_entry and not exe_entry["folder"] and not exe_entry["symlink"]:
            executable_present = True
            exe_dir = workdir / "executable"
            extracted = _seven_extract_file(sevenzip, dmg_path, str(exe_entry["path"]), exe_dir)
            if extracted is not None:
                exe_meta = analyze_macho_file(extracted)
            else:
                warnings.append("The main executable could not be extracted for architecture analysis.")
            shutil.rmtree(exe_dir, ignore_errors=True)

    icon_png: bytes | None = None
    icon_entry = _pick_icon_entry(entries_by_lower, chosen, fields)
    if icon_entry:
        icon_data = _seven_so(sevenzip, dmg_path, icon_entry)
        if icon_data:
            icon_png = icon_bytes(icon_data, icon_entry)
            if icon_png is None:
                warnings.append("The app icon uses an older ICNS format and could not be converted to PNG.")
    if icon_png is None:
        # Last chance: a standalone PNG icon in Resources.
        for entry in entries:
            path_lower = str(entry["path"]).lower()
            if path_lower.startswith(root_lower + "/contents/resources/") and path_lower.endswith(".png") and not entry["folder"]:
                data = _seven_so(sevenzip, dmg_path, str(entry["path"]), timeout=60)
                if data and data.startswith(b"\x89PNG\r\n\x1a\n"):
                    icon_png = data
                    break

    prefix = root_lower + "/"
    size_bytes = 0
    file_count = 0
    for entry in entries:
        path_lower = str(entry["path"]).lower()
        if path_lower.startswith(prefix) and not entry["folder"] and not entry["symlink"]:
            size_bytes += int(entry["size"] or 0)
            file_count += 1

    fingerprint = sha256_file(dmg_path)
    info = make_bundle_info_from_parts(
        bundle_name=bundle_name,
        plist=plist,
        exe_meta=exe_meta,
        icon_png=icon_png,
        size_bytes=size_bytes,
        file_count=file_count,
        fingerprint=fingerprint,
        warnings=warnings,
        executable_present=executable_present,
    )
    if len(bundle_names) > 1:
        others = [n for n in bundle_names if n != chosen]
        info.warnings.append(
            "This DMG also contains other apps that MacRunner did not install: "
            + ", ".join(n.split("/")[-1] for n in others[:4])
        )
    return info


def _run_hdiutil_attach(hdiutil: str, dmg_path: Path) -> tuple[str, str]:
    proc = _run([hdiutil, "attach", "-plist", "-nobrowse", "-readonly", "-noautoopen", "-acceptlicense", str(dmg_path)], timeout=180)
    if proc.returncode != 0:
        detail = truncate(proc.stderr.decode("utf-8", "replace"), 400)
        raise DmgError("macOS could not mount this DMG." + (f" Details: {detail}" if detail else ""), code="dmg_unreadable")
    try:
        attached = plistlib.loads(proc.stdout)
    except Exception:
        raise DmgError("macOS returned an unreadable response while mounting the DMG.", code="dmg_unreadable") from None
    mount_point = ""
    device = ""
    for entity in attached.get("system-entities", []) if isinstance(attached, dict) else []:
        if not isinstance(entity, dict):
            continue
        if entity.get("mount-point") and not mount_point:
            mount_point = str(entity["mount-point"])
            if entity.get("dev-entry"):
                device = str(entity["dev-entry"])
    if not mount_point:
        raise DmgError("This DMG mounted without a usable volume.", code="dmg_empty")
    return mount_point, device


def _inspect_dmg_hdiutil(dmg_path: Path, hdiutil: str) -> BundleInfo:
    mount_point, device = _run_hdiutil_attach(hdiutil, dmg_path)
    try:
        bundles = find_app_bundles(Path(mount_point), max_depth=5)
        if not bundles:
            raise DmgError(
                "No .app bundle was found inside this DMG. Only DMGs that contain an application bundle are supported (not .pkg installers).",
                code="no_app_in_dmg",
            )
        names = [bundle.name for bundle in bundles]
        chosen_path = bundles[0]
        if len(bundles) > 1:
            wanted = choose_bundle_name(names, dmg_path.stem)
            for bundle in bundles:
                if bundle.name == wanted:
                    chosen_path = bundle
                    break
        info = inspect_bundle(chosen_path)
        info.fingerprint = sha256_file(dmg_path)
        if len(bundles) > 1:
            others = [b.name for b in bundles if b != chosen_path]
            info.warnings.append(
                "This DMG also contains other apps that MacRunner did not install: " + ", ".join(others[:4])
            )
        return info
    finally:
        detach_target = mount_point or device
        if detach_target:
            proc = _run([hdiutil, "detach", detach_target, "-quiet"], timeout=60)
            if proc.returncode != 0:
                _run([hdiutil, "detach", detach_target, "-force", "-quiet"], timeout=60)


def inspect_dmg(dmg_path: Path, workdir: Path | None = None) -> tuple[BundleInfo, str]:
    """Inspect a DMG and return its main app bundle info plus the reader that was used."""
    dmg_path = Path(dmg_path).resolve()
    if not dmg_path.is_file():
        raise DmgError("The DMG file does not exist.")
    if dmg_path.stat().st_size < 512:
        raise DmgError("This file is too small to be a DMG disk image.", code="dmg_unreadable")
    tool = find_dmg_tool()
    if tool is None:
        raise DmgError(
            "MacRunner needs 7-Zip (or macOS hdiutil) to read DMG files. Install 7-Zip, then set its path with the MACRUNNER_7Z environment variable or install it in the default Program Files folder.",
            code="dmg_tool_missing",
            status=409,
        )
    kind, tool_path = tool
    if kind == "hdiutil":
        return _inspect_dmg_hdiutil(dmg_path, tool_path), "hdiutil"
    cleanup = None
    if workdir is None:
        cleanup = tempfile.TemporaryDirectory(prefix="macrunner-dmg-")
        workdir = Path(cleanup.name)
    else:
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
    try:
        return _inspect_dmg_7zip(dmg_path, tool_path, workdir), "7zip"
    finally:
        if cleanup is not None:
            cleanup.cleanup()
