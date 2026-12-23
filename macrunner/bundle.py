"""Read macOS .app bundle metadata without running anything."""

from __future__ import annotations

import plistlib
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .archive import bundle_size, directory_fingerprint
from .icns import icon_bytes
from .macho import analyze_macho_file
from .util import AppError

VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,3}$")


class BundleError(AppError):
    code = "invalid_bundle"
    status = 400


@dataclass
class BundleInfo:
    name: str
    bundle_name: str
    bundle_id: str = ""
    version: str = ""
    build: str = ""
    min_macos: str = ""
    executable: str = ""
    architectures: list[str] = field(default_factory=list)
    dylibs: list[str] = field(default_factory=list)
    signed: bool = False
    package_type: str = ""
    category: str = ""
    format: str = "unknown"
    size_bytes: int = 0
    file_count: int = 0
    fingerprint: str = ""
    warnings: list[str] = field(default_factory=list)
    icon_png: bytes | None = None
    executable_present: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("icon_png", None)
        return data


def _clean_text(value: Any, limit: int = 200) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ch >= " " and ch != "\x7f")
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit].strip()


def _safe_component(value: Any, limit: int = 200) -> str:
    text = _clean_text(value, limit)
    if not text or text in (".", "..") or "/" in text or "\\" in text or "\x00" in text:
        return ""
    return text


def parse_plist(data: bytes) -> dict[str, Any]:
    try:
        parsed = plistlib.loads(data)
    except Exception:
        raise BundleError("Info.plist is not a valid property list.") from None
    if not isinstance(parsed, dict):
        raise BundleError("Info.plist does not contain a property list dictionary.")
    return parsed


def plist_fields(plist: dict[str, Any], bundle_name: str) -> dict[str, Any]:
    stem = bundle_name[:-4] if bundle_name.lower().endswith(".app") else bundle_name
    name = _clean_text(plist.get("CFBundleDisplayName"), 120) or _clean_text(plist.get("CFBundleName"), 120) or _clean_text(stem, 120) or "Mac app"
    min_os_raw = _clean_text(plist.get("LSMinimumSystemVersion"), 32)
    min_os = min_os_raw if VERSION_RE.fullmatch(min_os_raw) else ""
    exe = _safe_component(plist.get("CFBundleExecutable"), 200)
    category = _clean_text(plist.get("LSApplicationCategoryType"), 120)
    icon_file = _clean_text(plist.get("CFBundleIconFile"), 200)
    icon_name = _clean_text(plist.get("CFBundleIconName"), 200)
    return {
        "name": name,
        "bundle_id": _clean_text(plist.get("CFBundleIdentifier"), 200),
        "version": _clean_text(plist.get("CFBundleShortVersionString"), 64) or _clean_text(plist.get("CFBundleVersion"), 64),
        "build": _clean_text(plist.get("CFBundleVersion"), 64),
        "min_macos": min_os,
        "executable": exe,
        "category": category,
        "icon_file": icon_file,
        "icon_name": icon_name,
        "package_type": _clean_text(plist.get("CFBundlePackageType"), 16),
    }


def _build_info(
    *,
    bundle_name: str,
    fields: dict[str, Any],
    exe_meta: dict[str, Any] | None,
    icon_png: bytes | None,
    size_bytes: int,
    file_count: int,
    fingerprint: str,
    warnings: list[str],
    executable_present: bool,
) -> BundleInfo:
    exe_meta = exe_meta or {}
    architectures = list(exe_meta.get("architectures") or [])
    dylibs = list(exe_meta.get("dylibs") or [])
    min_macos = fields["min_macos"] or (exe_meta.get("min_os") or "")
    warnings = list(warnings)

    if not fields["executable"]:
        warnings.append("The app does not name a main executable.")
    elif not executable_present:
        warnings.append(f"The main executable “{fields['executable']}” was not found in Contents/MacOS.")
    elif not architectures:
        warnings.append("The main executable is not a Mach-O binary, so its CPU type could not be read.")

    if fields["package_type"] and fields["package_type"] != "APPL":
        warnings.append(f"Bundle type is {fields['package_type']}, not a standard application (APPL).")

    return BundleInfo(
        name=fields["name"],
        bundle_name=bundle_name,
        bundle_id=fields["bundle_id"],
        version=fields["version"],
        build=fields["build"],
        min_macos=min_macos,
        executable=fields["executable"] if executable_present else "",
        architectures=architectures,
        dylibs=dylibs,
        signed=bool(exe_meta.get("signed")),
        package_type=fields["package_type"],
        category=fields["category"],
        format=str(exe_meta.get("format") or "unknown"),
        size_bytes=int(size_bytes),
        file_count=int(file_count),
        fingerprint=fingerprint,
        warnings=warnings,
        icon_png=icon_png,
        executable_present=executable_present,
    )


def _find_icon(app_dir: Path, fields: dict[str, Any]) -> bytes | None:
    resources = app_dir / "Contents" / "Resources"
    if not resources.is_dir():
        return None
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
    seen: set[str] = set()
    for candidate in candidates:
        if candidate.lower() in seen or "/" in candidate or "\\" in candidate:
            continue
        seen.add(candidate.lower())
        path = resources / candidate
        try:
            if path.is_file():
                png = icon_bytes(path.read_bytes(), path.name)
                if png:
                    return png
        except OSError:
            continue
    # Fall back to any .icns in Resources.
    try:
        icns_files = sorted((p for p in resources.iterdir() if p.is_file() and p.suffix.lower() == ".icns"), key=lambda p: p.name.lower())
    except OSError:
        icns_files = []
    for path in icns_files:
        try:
            png = icon_bytes(path.read_bytes(), path.name)
            if png:
                return png
        except OSError:
            continue
    return None


def inspect_bundle(app_dir: Path) -> BundleInfo:
    app_dir = Path(app_dir)
    if not app_dir.is_dir():
        raise BundleError("The selected app bundle is not a folder.")
    bundle_name = app_dir.name
    if not bundle_name.lower().endswith(".app"):
        raise BundleError("The selected folder is not an .app bundle.")
    info_path = app_dir / "Contents" / "Info.plist"
    if not info_path.is_file():
        raise BundleError("This app bundle has no Contents/Info.plist file.")
    try:
        plist = parse_plist(info_path.read_bytes())
    except OSError as exc:
        raise BundleError(f"MacRunner could not read Info.plist: {exc}") from None
    fields = plist_fields(plist, bundle_name)

    warnings: list[str] = []
    exe_meta: dict[str, Any] | None = None
    executable_present = False
    exe_dir = app_dir / "Contents" / "MacOS"
    exe_name = fields["executable"]
    exe_path: Path | None = None
    if exe_name:
        candidate = exe_dir / exe_name
        try:
            if candidate.is_file():
                exe_path = candidate
        except OSError:
            exe_path = None
    elif exe_dir.is_dir():
        try:
            candidates = [p for p in exe_dir.iterdir() if p.is_file() and not p.is_symlink() and not p.name.startswith(".")]
        except OSError:
            candidates = []
        if len(candidates) == 1:
            exe_path = candidates[0]
            fields["executable"] = exe_path.name
            warnings.append("Info.plist does not name CFBundleExecutable; using the only file in Contents/MacOS.")
        elif len(candidates) > 1:
            warnings.append("Info.plist does not name CFBundleExecutable and Contents/MacOS has several files.")
    if exe_path is not None:
        executable_present = True
        exe_meta = analyze_macho_file(exe_path)

    icon_png = _find_icon(app_dir, fields)
    size_bytes, file_count = bundle_size(app_dir)
    fingerprint = directory_fingerprint(app_dir)
    return _build_info(
        bundle_name=bundle_name,
        fields=fields,
        exe_meta=exe_meta,
        icon_png=icon_png,
        size_bytes=size_bytes,
        file_count=file_count,
        fingerprint=fingerprint,
        warnings=warnings,
        executable_present=executable_present,
    )


def make_bundle_info_from_parts(
    *,
    bundle_name: str,
    plist: dict[str, Any],
    exe_meta: dict[str, Any] | None,
    icon_png: bytes | None,
    size_bytes: int,
    file_count: int,
    fingerprint: str,
    warnings: list[str] | None = None,
    executable_present: bool,
) -> BundleInfo:
    fields = plist_fields(plist, bundle_name)
    return _build_info(
        bundle_name=bundle_name,
        fields=fields,
        exe_meta=exe_meta,
        icon_png=icon_png,
        size_bytes=size_bytes,
        file_count=file_count,
        fingerprint=fingerprint,
        warnings=list(warnings or []),
        executable_present=executable_present,
    )
