"""Tiny FAT32 image writer used to build the OpenCore EFI boot disk.

The image uses 512-byte clusters, long file names (VFAT), and a single root
directory. It only needs to hold a few megabytes of EFI files, so the writer
keeps the layout simple and predictable.
"""

from __future__ import annotations

import os
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SECTOR_SIZE = 512
RESERVED_SECTORS = 32
NUM_FATS = 2
ROOT_CLUSTER = 2
# FAT32 needs at least 65525 data clusters. A little extra space leaves room
# for future kexts and logs without growing the image much.
DATA_CLUSTERS = 66000
CLUSTER_BYTES = SECTOR_SIZE

FAT_ENTRY_EOC = 0x0FFFFFFF
ATTR_ARCHIVE = 0x20
ATTR_DIRECTORY = 0x10
ATTR_LFN = 0x0F

_SHORT_ALLOWED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789$%'-_@~`!(){}^#&")
# Fixed timestamp: 2026-01-01 12:00:00.
_DOS_DATE = ((2026 - 1980) << 9) | (1 << 5) | 1
_DOS_TIME = (12 << 11) | (0 << 5) | 0


class FatImageError(Exception):
    pass


def _fat_sectors_for(data_clusters: int) -> int:
    return ((data_clusters + 2) * 4 + SECTOR_SIZE - 1) // SECTOR_SIZE


FAT_SECTORS = _fat_sectors_for(DATA_CLUSTERS)
TOTAL_SECTORS = RESERVED_SECTORS + NUM_FATS * FAT_SECTORS + DATA_CLUSTERS
DATA_START_SECTOR = RESERVED_SECTORS + NUM_FATS * FAT_SECTORS
IMAGE_BYTES = TOTAL_SECTORS * SECTOR_SIZE


def _lfn_checksum(short_name: bytes) -> int:
    total = 0
    for byte in short_name:
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


def _clean_short(value: str) -> str:
    cleaned = []
    for char in value.upper():
        if char in _SHORT_ALLOWED:
            cleaned.append(char)
        elif char not in (" ", "."):
            cleaned.append("_")
    return "".join(cleaned)


def _short_name(name: str, used: set[bytes]) -> tuple[bytes, bool]:
    """Return (11-byte short name, needs_long_name)."""
    upper = name.upper()
    if "." in upper:
        base_raw, ext_raw = upper.rsplit(".", 1)
    else:
        base_raw, ext_raw = upper, ""
    base = _clean_short(base_raw)[:8] or "FILE"
    ext = _clean_short(ext_raw)[:3]
    exact = f"{base}.{ext}" if ext else base
    # Only an already-uppercase 8.3 name can skip the long-name entries.
    # Otherwise the original letter case would be lost in the short entry.
    simple = (
        exact == name
        and 1 <= len(base) <= 8
        and len(ext) <= 3
        and "." not in base
        and upper.count(".") <= 1
    )
    candidate = base.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")
    if simple and candidate not in used:
        used.add(candidate)
        return candidate, False
    stem = _clean_short(base_raw)[:6].rstrip(" .") or "FILE"
    for counter in range(1, 1000):
        suffix = f"~{counter}"
        alias = (stem[: max(1, 8 - len(suffix))] + suffix).ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")
        if alias not in used:
            used.add(alias)
            return alias, True
    raise FatImageError(f"Could not make a short file name for {name!r}.")


def _lfn_entries(name: str, short_name: bytes) -> list[bytes]:
    checksum = _lfn_checksum(short_name)
    units = [ord(char) for char in name]
    if any(unit > 0xFFFF for unit in units):
        raise FatImageError(f"File name is not valid Unicode: {name!r}")
    chunks = [units[index : index + 13] for index in range(0, len(units), 13)]
    if len(chunks) > 20:
        raise FatImageError(f"File name is too long: {name!r}")
    records: list[bytes] = []
    for chunk_index in range(len(chunks) - 1, -1, -1):
        chunk = list(chunks[chunk_index])
        padded = chunk + [0x0000] * (13 - len(chunk))
        if len(chunk) < 13:
            padded[len(chunk)] = 0xFFFF
        raw = struct.pack("<13H", *padded)
        order = chunk_index + 1
        if chunk_index == len(chunks) - 1:
            order |= 0x40
        records.append(struct.pack("<B10sBBB12sH4s", order, raw[:10], ATTR_LFN, 0, checksum, raw[10:22], 0, raw[22:26]))
    return records


def _short_entry(short_name: bytes, attr: int, cluster: int, size: int, ntres: int = 0) -> bytes:
    return struct.pack(
        "<11sBBBHHHHHHHI",
        short_name,
        attr,
        0,  # NT reserved / lowercase flags
        0,  # creation time, tenths
        _DOS_TIME,
        _DOS_DATE,
        _DOS_DATE,
        (cluster >> 16) & 0xFFFF,
        _DOS_TIME,
        _DOS_DATE,
        cluster & 0xFFFF,
        size,
    )


def _dir_records(name: str, attr: int, cluster: int, size: int, used: set[bytes]) -> list[bytes]:
    short_name, needs_lfn = _short_name(name, used)
    records: list[bytes] = []
    if needs_lfn:
        records.extend(_lfn_entries(name, short_name))
    records.append(_short_entry(short_name, attr, cluster, size))
    return records


@dataclass
class _Node:
    name: str
    is_dir: bool
    data: bytes = b""
    children: list["_Node"] = field(default_factory=list)
    first_cluster: int = 0
    clusters: list[int] = field(default_factory=list)
    parent: "_Node | None" = None
    short_name: bytes = b""
    needs_lfn: bool = False

    @property
    def size(self) -> int:
        return 0 if self.is_dir else len(self.data)


def _tree_from_mapping(mapping: dict) -> _Node:
    root = _Node(name="", is_dir=True)
    for name, value in mapping.items():
        if "/" in name or "\\" in name or not name or name in (".", ".."):
            raise FatImageError(f"Top-level name is not valid: {name!r}")
        if isinstance(value, dict):
            child = _Node(name=name, is_dir=True)
            sub = _tree_from_mapping(value)
            child.children = sub.children
            for grandchild in child.children:
                grandchild.parent = child
        elif isinstance(value, (bytes, bytearray)):
            child = _Node(name=name, is_dir=False, data=bytes(value))
        else:
            raise FatImageError(f"Unsupported value for {name!r}; use bytes or a dict.")
        root.children.append(child)
    for child in root.children:
        child.parent = root
    return root


def _walk_dirs(root: _Node):
    yield root
    for child in root.children:
        if child.is_dir:
            yield from _walk_dirs(child)


def _dir_entry_count(node: _Node, is_root: bool) -> int:
    entries = 0 if is_root else 2
    used: set[bytes] = set()
    for child in node.children:
        _short, needs_lfn = _short_name(child.name, used)
        entries += (len(_lfn_entries(child.name, _short)) if needs_lfn else 0) + 1
    return entries


def _allocate_image(root: _Node) -> tuple[bytearray, int]:
    fat = [0] * (DATA_CLUSTERS + 2)
    fat[0] = 0x0FFFFFF8
    fat[1] = 0x0FFFFFFF
    next_free = ROOT_CLUSTER

    def allocate(count: int) -> list[int]:
        nonlocal next_free
        if count <= 0:
            return []
        if next_free + count > DATA_CLUSTERS + 2:
            raise FatImageError("The EFI files are too large for the FAT image.")
        clusters = list(range(next_free, next_free + count))
        next_free += count
        for index, cluster in enumerate(clusters):
            fat[cluster] = clusters[index + 1] if index + 1 < len(clusters) else FAT_ENTRY_EOC
        return clusters

    # Directories first, so every directory knows its own cluster before its
    # entries are serialized.
    for node in _walk_dirs(root):
        is_root = node is root
        if is_root:
            node.parent = None
        count = _dir_entry_count(node, is_root)
        node.clusters = allocate(max(1, (count * 32 + CLUSTER_BYTES - 1) // CLUSTER_BYTES))
        node.first_cluster = node.clusters[0]

    # Files next.
    for directory in _walk_dirs(root):
        for child in directory.children:
            if not child.is_dir:
                child.clusters = allocate(max(1, (len(child.data) + CLUSTER_BYTES - 1) // CLUSTER_BYTES))
                child.first_cluster = child.clusters[0]
                if not child.data:
                    # Empty files keep no allocated cluster on FAT.
                    for cluster in child.clusters:
                        fat[cluster] = 0
                    child.clusters = []
                    child.first_cluster = 0

    # Build a sparse image. Only the small EFI area and FAT are materialized.
    image = bytearray(IMAGE_BYTES)
    boot = bytearray(SECTOR_SIZE)
    boot[0:3] = b"\xeb\x58\x90"
    boot[3:11] = b"MSWIN4.1"
    struct.pack_into("<HBHBH", boot, 11, SECTOR_SIZE, 1, RESERVED_SECTORS, NUM_FATS, 0)
    struct.pack_into("<HBHH", boot, 19, 0, 0xF8, 0, 63)
    struct.pack_into("<HII", boot, 26, 255, 0, TOTAL_SECTORS)
    struct.pack_into("<IHHIHH", boot, 36, FAT_SECTORS, 0, 0, ROOT_CLUSTER, 1, 6)
    boot[64] = 0x80
    boot[65] = 0
    boot[66] = 0x29
    struct.pack_into("<I", boot, 67, 0x4D414352)
    boot[71:82] = b"MACRUNNER  "
    boot[82:90] = b"FAT32   "
    boot[510:512] = b"\x55\xaa"

    free_count = (DATA_CLUSTERS + 2) - next_free
    fsinfo = bytearray(SECTOR_SIZE)
    struct.pack_into("<I", fsinfo, 0, 0x41615252)
    struct.pack_into("<I", fsinfo, 484, 0x61417272)
    struct.pack_into("<I", fsinfo, 488, free_count)
    struct.pack_into("<I", fsinfo, 492, next_free)
    struct.pack_into("<I", fsinfo, 508, 0xAA550000)

    image[0:SECTOR_SIZE] = boot
    image[SECTOR_SIZE : 2 * SECTOR_SIZE] = fsinfo
    image[6 * SECTOR_SIZE : 7 * SECTOR_SIZE] = boot
    image[7 * SECTOR_SIZE : 8 * SECTOR_SIZE] = fsinfo

    fat_bytes = bytearray(FAT_SECTORS * SECTOR_SIZE)
    for cluster, value in enumerate(fat):
        struct.pack_into("<I", fat_bytes, cluster * 4, value)
    for index in range(NUM_FATS):
        start = (RESERVED_SECTORS + index * FAT_SECTORS) * SECTOR_SIZE
        image[start : start + len(fat_bytes)] = fat_bytes

    def cluster_offset(cluster: int) -> int:
        return DATA_START_SECTOR * SECTOR_SIZE + (cluster - ROOT_CLUSTER) * CLUSTER_BYTES

    for directory in _walk_dirs(root):
        used: set[bytes] = set()
        records: list[bytes] = []
        if directory is not root:
            dot = b".          "
            dotdot = b"..         "
            parent_cluster = 0 if directory.parent is root else directory.parent.first_cluster
            records.append(_short_entry(dot, ATTR_DIRECTORY, directory.first_cluster, 0))
            records.append(_short_entry(dotdot, ATTR_DIRECTORY, parent_cluster, 0))
        for child in directory.children:
            child_attr = ATTR_DIRECTORY if child.is_dir else ATTR_ARCHIVE
            short_name, needs_lfn = _short_name(child.name, used)
            child.short_name, child.needs_lfn = short_name, needs_lfn
            if needs_lfn:
                records.extend(_lfn_entries(child.name, short_name))
            records.append(_short_entry(short_name, child_attr, child.first_cluster, child.size))
        blob = b"".join(records)
        capacity = len(directory.clusters) * CLUSTER_BYTES
        if len(blob) > capacity:
            raise FatImageError(f"Directory {directory.name!r} does not fit in its allocated clusters.")
        start = cluster_offset(directory.first_cluster)
        image[start : start + len(blob)] = blob

        for child in directory.children:
            if not child.is_dir and child.data:
                offset = cluster_offset(child.first_cluster)
                image[offset : offset + len(child.data)] = child.data

    return image, free_count


def build_fat32_image(tree: dict, destination: Path) -> Path:
    """Write a FAT32 image that contains ``tree`` to ``destination``.

    ``tree`` maps names to either ``bytes`` (file contents) or nested dicts
    (directories). The image is written atomically.
    """
    root = _tree_from_mapping(tree)
    image, _free = _allocate_image(root)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(image)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, destination)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return destination


def build_fat32_bytes(tree: dict) -> bytes:
    """Return the FAT32 image as bytes (used by tests)."""
    root = _tree_from_mapping(tree)
    image, _free = _allocate_image(root)
    return bytes(image)
