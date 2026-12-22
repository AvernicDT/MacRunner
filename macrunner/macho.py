"""Small, read-only Mach-O inspector for app compatibility metadata."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any, BinaryIO

FAT_MAGIC = 0xCAFEBABE
FAT_CIGAM = 0xBEBAFECA
FAT_MAGIC_64 = 0xCAFEBABF
FAT_CIGAM_64 = 0xBFBAFECA

MH_MAGIC = 0xFEEDFACE
MH_CIGAM = 0xCEFAEDFE
MH_MAGIC_64 = 0xFEEDFACF
MH_CIGAM_64 = 0xCFFAEDFE

LC_LOAD_DYLIB = 0x0C
LC_LOAD_WEAK_DYLIB = 0x80000018
LC_CODE_SIGNATURE = 0x1D
LC_REEXPORT_DYLIB = 0x8000001F
LC_LAZY_LOAD_DYLIB = 0x20
LC_LOAD_UPWARD_DYLIB = 0x80000023
LC_VERSION_MIN_MACOSX = 0x24
LC_BUILD_VERSION = 0x32

_DYLIB_COMMANDS = {
    LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB, LC_REEXPORT_DYLIB, LC_LAZY_LOAD_DYLIB, LC_LOAD_UPWARD_DYLIB,
}

_CPU_TYPES = {
    7: "i386",
    7 | 0x01000000: "x86_64",
    12: "arm",
    12 | 0x01000000: "arm64",
    12 | 0x02000000: "arm64_32",
    18: "ppc",
    18 | 0x01000000: "ppc64",
}


def _cpu_name(cputype: int, cpusubtype: int) -> str:
    base = _CPU_TYPES.get(cputype)
    if base == "arm64" and (cpusubtype & 0x00FFFFFF) == 2:
        return "arm64e"
    if base is None:
        return f"cpu-{cputype:#x}"
    return base


def decode_version(value: int) -> str | None:
    major = (value >> 16) & 0xFFFF
    minor = (value >> 8) & 0xFF
    patch = value & 0xFF
    if major == 0:
        return None
    if patch:
        return f"{major}.{minor}.{patch}"
    return f"{major}.{minor}"


def _empty(format_name: str = "unknown") -> dict[str, Any]:
    return {
        "format": format_name,
        "architectures": [],
        "dylibs": [],
        "min_os": None,
        "signed": False,
    }


def _parse_thin(fh: BinaryIO, base_offset: int, size: int, endian: str) -> dict[str, Any] | None:
    try:
        fh.seek(base_offset)
        header = fh.read(32)
        if len(header) < 28:
            return None
        magic = struct.unpack_from(endian + "I", header, 0)[0]
        if magic in (MH_MAGIC, MH_CIGAM):
            is64 = False
            header_size = 28
        elif magic in (MH_MAGIC_64, MH_CIGAM_64):
            is64 = True
            header_size = 32
        else:
            return None
        _, cputype, cpusubtype, _filetype, ncmds, sizeofcmds, _flags = struct.unpack_from(endian + "IiiIIII", header, 0)
        cputype &= 0xFFFFFFFF
        cpusubtype &= 0xFFFFFFFF
        if ncmds > 20000 or sizeofcmds > 16 * 1024 * 1024:
            return None
        available = max(0, min(int(size) - header_size, int(sizeofcmds)))
        if available <= 0:
            return {
                "architecture": _cpu_name(cputype, cpusubtype),
                "dylibs": [],
                "min_os": None,
                "signed": False,
            }
        fh.seek(base_offset + header_size)
        commands = fh.read(available)
        offset = 0
        dylibs: list[str] = []
        min_os_values: list[tuple[int, int, int]] = []
        signed = False
        parsed = 0
        while parsed < ncmds and offset + 8 <= len(commands):
            cmd, cmdsize = struct.unpack_from(endian + "II", commands, offset)
            if cmdsize < 8 or offset + cmdsize > len(commands):
                break
            body = commands[offset : offset + cmdsize]
            if cmd == LC_BUILD_VERSION and len(body) >= 24:
                platform, minos, _sdk, _ntools = struct.unpack_from(endian + "IIII", body, 8)
                # PLATFORM_MACOS = 1, PLATFORM_IOSMAC = 6. Also accept unknown for future platforms.
                if platform in (1, 6) and minos:
                    min_os_values.append(((minos >> 16) & 0xFFFF, (minos >> 8) & 0xFF, minos & 0xFF))
            elif cmd == LC_VERSION_MIN_MACOSX and len(body) >= 16:
                version = struct.unpack_from(endian + "I", body, 8)[0]
                if version:
                    min_os_values.append(((version >> 16) & 0xFFFF, (version >> 8) & 0xFF, version & 0xFF))
            elif cmd == LC_CODE_SIGNATURE:
                signed = True
            elif cmd in _DYLIB_COMMANDS and len(body) >= 24:
                name_offset = struct.unpack_from(endian + "I", body, 8)[0]
                if 24 <= name_offset < len(body):
                    raw_name = body[name_offset:]
                    end = raw_name.find(b"\x00")
                    if end >= 0:
                        raw_name = raw_name[:end]
                    name = raw_name.decode("utf-8", "replace").strip()
                    if name and name not in dylibs:
                        dylibs.append(name)
            offset += cmdsize
            parsed += 1
        min_os = None
        if min_os_values:
            major, minor, patch = max(min_os_values)
            min_os = f"{major}.{minor}" + (f".{patch}" if patch else "")
        return {
            "architecture": _cpu_name(cputype, cpusubtype),
            "dylibs": dylibs[:200],
            "min_os": min_os,
            "signed": signed,
        }
    except (OSError, struct.error, OverflowError):
        return None


def analyze_macho_file(path: Path) -> dict[str, Any]:
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            raw = fh.read(8)
            if len(raw) < 4:
                return _empty()
            be_magic = struct.unpack_from(">I", raw, 0)[0]
            le_magic = struct.unpack_from("<I", raw, 0)[0]

            fat_endian = None
            is_fat64 = False
            if be_magic in (FAT_MAGIC, FAT_MAGIC_64):
                fat_endian, is_fat64 = ">", be_magic == FAT_MAGIC_64
            elif be_magic in (FAT_CIGAM, FAT_CIGAM_64):
                fat_endian, is_fat64 = "<", be_magic == FAT_CIGAM_64

            if fat_endian is None:
                if le_magic in (MH_MAGIC, MH_MAGIC_64):
                    endian = "<"
                elif le_magic in (MH_CIGAM, MH_CIGAM_64):
                    endian = ">"
                else:
                    return _empty()
                result = _parse_thin(fh, 0, file_size, endian)
                if result is None:
                    return _empty()
                return {
                    "format": "mach-o",
                    "architectures": [result["architecture"]],
                    "dylibs": result["dylibs"],
                    "min_os": result["min_os"],
                    "signed": result["signed"],
                }

            nfat = struct.unpack_from(fat_endian + "I", raw, 4)[0]
            if nfat == 0 or nfat > 32:
                return _empty()
            entry_size = 32 if is_fat64 else 20
            table = fh.read(nfat * entry_size)
            if len(table) < nfat * entry_size:
                return _empty()
            architectures: list[str] = []
            dylibs: list[str] = []
            min_versions: list[tuple[int, int, int]] = []
            signed_any = False
            slices_parsed = 0
            for index in range(nfat):
                pos = index * entry_size
                if is_fat64:
                    cputype, cpusubtype, offset, size, _align, _reserved = struct.unpack_from(fat_endian + "IIQQII", table, pos)
                else:
                    cputype, cpusubtype, offset, size, _align = struct.unpack_from(fat_endian + "IIIII", table, pos)
                if offset + size > file_size or size < 28:
                    continue
                # Fat headers are big-endian, but each slice can use its own byte order.
                slice_data = None
                try:
                    fh.seek(offset)
                    magic_bytes = fh.read(4)
                    if len(magic_bytes) == 4:
                        slice_le = struct.unpack("<I", magic_bytes)[0]
                        if slice_le in (MH_MAGIC, MH_MAGIC_64):
                            slice_data = _parse_thin(fh, offset, size, "<")
                        elif slice_le in (MH_CIGAM, MH_CIGAM_64):
                            slice_data = _parse_thin(fh, offset, size, ">")
                except (OSError, struct.error, OverflowError):
                    slice_data = None
                if slice_data:
                    slices_parsed += 1
                    if slice_data["architecture"] not in architectures:
                        architectures.append(slice_data["architecture"])
                    for lib in slice_data["dylibs"]:
                        if lib not in dylibs:
                            dylibs.append(lib)
                    if slice_data["min_os"]:
                        parts = tuple(int(x) for x in slice_data["min_os"].split(".")[:3])
                        while len(parts) < 3:
                            parts += (0,)
                        min_versions.append(parts)  # type: ignore[arg-type]
                    signed_any = signed_any or bool(slice_data["signed"])
            if slices_parsed == 0:
                return _empty("fat")
            min_os = None
            if min_versions:
                major, minor, patch = max(min_versions)
                min_os = f"{major}.{minor}" + (f".{patch}" if patch else "")
            return {
                "format": "fat",
                "architectures": architectures,
                "dylibs": dylibs[:200],
                "min_os": min_os,
                "signed": signed_any,
            }
    except (OSError, struct.error, OverflowError):
        return _empty()


def analyze_macho_bytes(data: bytes) -> dict[str, Any]:
    import io

    return _analyze_macho_stream(io.BytesIO(data))


def _analyze_macho_stream(stream: BinaryIO) -> dict[str, Any]:
    import tempfile

    # Reuse the file-based parser for simplicity. This helper is only used by tests.
    with tempfile.NamedTemporaryFile() as handle:
        stream.seek(0)
        handle.write(stream.read())
        handle.flush()
        return analyze_macho_file(Path(handle.name))
