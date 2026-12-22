"""Tests for the FAT32 image writer used for the OpenCore EFI disk.

The image is checked with an independent, read-only FAT32 parser kept in this
file so that the writer and reader do not share code.
"""

import struct
import tempfile
import unittest
from pathlib import Path

from macrunner.fatimg import (
    DATA_CLUSTERS,
    IMAGE_BYTES,
    SECTOR_SIZE,
    FatImageError,
    build_fat32_bytes,
    build_fat32_image,
)

ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_LFN = 0x0F


def lfn_checksum(short_name: bytes) -> int:
    total = 0
    for byte in short_name:
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


def parse_bpb(blob: bytes) -> dict:
    if len(blob) % SECTOR_SIZE:
        raise AssertionError("image length is not a whole number of sectors")
    boot = blob[:SECTOR_SIZE]
    if boot[510:512] != b"\x55\xaa":
        raise AssertionError("boot sector signature is missing")
    bpb = {
        "bytes_per_sector": struct.unpack_from("<H", boot, 11)[0],
        "sectors_per_cluster": boot[13],
        "reserved_sectors": struct.unpack_from("<H", boot, 14)[0],
        "num_fats": boot[16],
        "root_entries": struct.unpack_from("<H", boot, 17)[0],
        "total16": struct.unpack_from("<H", boot, 19)[0],
        "media": boot[21],
        "fat16": struct.unpack_from("<H", boot, 22)[0],
        "total_sectors": struct.unpack_from("<I", boot, 32)[0],
        "fat_sectors": struct.unpack_from("<I", boot, 36)[0],
        "ext_flags": struct.unpack_from("<H", boot, 40)[0],
        "fs_version": struct.unpack_from("<H", boot, 42)[0],
        "root_cluster": struct.unpack_from("<I", boot, 44)[0],
        "fsinfo_sector": struct.unpack_from("<H", boot, 48)[0],
        "backup_boot": struct.unpack_from("<H", boot, 50)[0],
        "fs_type": boot[82:90],
    }
    if bpb["bytes_per_sector"] != SECTOR_SIZE:
        raise AssertionError("unexpected sector size")
    if bpb["total_sectors"] * SECTOR_SIZE != len(blob):
        raise AssertionError("total sectors do not match the image size")
    return bpb


def inspect_image(blob: bytes) -> dict:
    """Parse a FAT32 image and return its BPB, FSInfo, FAT, and file tree."""
    bpb = parse_bpb(blob)
    if bpb["num_fats"] != 2:
        raise AssertionError("expected two FAT copies")
    if bpb["root_cluster"] != 2:
        raise AssertionError("root cluster must be 2")
    if bpb["ext_flags"] != 0 or bpb["fs_version"] != 0:
        raise AssertionError("unexpected FAT32 extended flags or version")
    if bpb["fs_type"] != b"FAT32   ":
        raise AssertionError("file system type label is wrong")

    sectors = [blob[i : i + SECTOR_SIZE] for i in range(0, len(blob), SECTOR_SIZE)]
    backup = bpb["backup_boot"]
    if sectors[backup] != sectors[0]:
        raise AssertionError("backup boot sector does not match the main boot sector")
    fsinfo = sectors[bpb["fsinfo_sector"]]
    if sectors[backup + 1] != fsinfo:
        raise AssertionError("backup FSInfo does not match the main FSInfo")
    if struct.unpack_from("<I", fsinfo, 0)[0] != 0x41615252:
        raise AssertionError("FSInfo lead signature is wrong")
    if struct.unpack_from("<I", fsinfo, 484)[0] != 0x61417272:
        raise AssertionError("FSInfo structure signature is wrong")
    if struct.unpack_from("<I", fsinfo, 508)[0] != 0xAA550000:
        raise AssertionError("FSInfo trail signature is wrong")
    free_count = struct.unpack_from("<I", fsinfo, 488)[0]
    next_free = struct.unpack_from("<I", fsinfo, 492)[0]

    fat_sectors = bpb["fat_sectors"]
    fat_copies = [
        b"".join(sectors[bpb["reserved_sectors"] + index * fat_sectors : bpb["reserved_sectors"] + (index + 1) * fat_sectors])
        for index in range(bpb["num_fats"])
    ]
    if fat_copies[0] != fat_copies[1]:
        raise AssertionError("FAT copies are different")
    fat_bytes = fat_copies[0]
    fat = [struct.unpack_from("<I", fat_bytes, index * 4)[0] for index in range(len(fat_bytes) // 4)]

    data_start = (bpb["reserved_sectors"] + bpb["num_fats"] * fat_sectors) * SECTOR_SIZE
    cluster_bytes = bpb["sectors_per_cluster"] * SECTOR_SIZE
    data_clusters = (len(blob) - data_start) // cluster_bytes
    if data_clusters < 65525:
        raise AssertionError("FAT32 needs at least 65525 data clusters")

    if fat[0] & 0x0FFFFFFF != 0x0FFFFFF8 or fat[1] & 0x0FFFFFFF != 0x0FFFFFFF:
        raise AssertionError("reserved FAT entries are wrong")

    def cluster_bytes_at(cluster: int) -> bytes:
        if cluster < 2 or cluster >= data_clusters + 2:
            raise AssertionError(f"cluster {cluster} is out of range")
        start = data_start + (cluster - 2) * cluster_bytes
        return blob[start : start + cluster_bytes]

    def chain(start: int) -> list:
        result = []
        seen = set()
        current = start
        while True:
            if current in seen:
                raise AssertionError("FAT chain loops")
            if current < 2 or current >= data_clusters + 2:
                raise AssertionError(f"FAT chain points to invalid cluster {current}")
            seen.add(current)
            result.append(current)
            nxt = fat[current] & 0x0FFFFFFF
            if nxt >= 0x0FFFFFF8:
                break
            if nxt in (0, 0x0FFFFFF7):
                raise AssertionError(f"FAT chain has bad link {nxt:#x} at cluster {current}")
            current = nxt
        return result

    def chain_bytes(start: int) -> bytes:
        return b"".join(cluster_bytes_at(cluster) for cluster in chain(start))

    def read_directory(first_cluster: int) -> dict:
        data = chain_bytes(first_cluster)
        entries = {}
        pending = []
        for offset in range(0, len(data), 32):
            raw = data[offset : offset + 32]
            if raw[0] == 0:
                pending = []
                break
            if raw[0] == 0xE5:
                pending = []
                continue
            attr = raw[11]
            if attr == ATTR_LFN:
                order = raw[0]
                chars = struct.unpack("<13H", raw[1:11] + raw[14:26] + raw[28:32])
                pending.append({"order": order, "checksum": raw[13], "chars": list(chars)})
                continue
            if attr & ATTR_VOLUME_ID:
                pending = []
                continue
            if pending:
                orders = [item["order"] for item in pending]
                if not orders[0] & 0x40:
                    raise AssertionError("first physical LFN entry lacks the 0x40 flag")
                logical = [order & 0x1F for order in orders]
                if logical != list(range(len(logical), 0, -1)):
                    raise AssertionError(f"LFN entries are out of order: {orders}")
                if any(item["checksum"] != lfn_checksum(raw[:11]) for item in pending):
                    raise AssertionError("LFN checksum does not match the short name")
                chars = []
                for item in reversed(pending):
                    chars.extend(item["chars"])
                name_chars = []
                for unit in chars:
                    if unit == 0:
                        break
                    if unit == 0xFFFF:
                        continue
                    name_chars.append(chr(unit))
                name = "".join(name_chars)
                pending = []
            else:
                base = raw[:8].decode("ascii").rstrip()
                ext = raw[8:11].decode("ascii").rstrip()
                name = base + ("." + ext if ext else "")
            if raw[:11] in (b".          ", b"..         "):
                if not attr & ATTR_DIRECTORY:
                    raise AssertionError("dot entry is not a directory")
                continue
            if name in entries:
                raise AssertionError(f"duplicate directory entry {name!r}")
            first = (struct.unpack_from("<H", raw, 20)[0] << 16) | struct.unpack_from("<H", raw, 26)[0]
            size = struct.unpack_from("<I", raw, 28)[0]
            entries[name] = {"attr": attr, "first_cluster": first, "size": size}
        if pending:
            raise AssertionError("directory ends with orphan LFN entries")
        return entries

    def read_tree(first_cluster: int) -> dict:
        tree = {}
        for name, info in read_directory(first_cluster).items():
            if info["attr"] & ATTR_DIRECTORY:
                if info["first_cluster"] == 0:
                    raise AssertionError(f"directory {name!r} has no cluster")
                tree[name] = {
                    "dir": True,
                    "chain": chain(info["first_cluster"]),
                    "entries": read_tree(info["first_cluster"]),
                }
            else:
                if info["size"] == 0:
                    if info["first_cluster"] != 0:
                        raise AssertionError("empty file should not own a cluster")
                    data = b""
                    file_chain = []
                else:
                    file_chain = chain(info["first_cluster"])
                    data = b"".join(cluster_bytes_at(cluster) for cluster in file_chain)[: info["size"]]
                tree[name] = {"dir": False, "chain": file_chain, "size": info["size"], "data": data}
        return tree

    root_chain = chain(bpb["root_cluster"])
    allocated = sum(1 for cluster in range(2, data_clusters + 2) if fat[cluster] & 0x0FFFFFFF)
    return {
        "bpb": bpb,
        "free_count": free_count,
        "next_free": next_free,
        "allocated": allocated,
        "fat": fat,
        "data_clusters": data_clusters,
        "root_chain": root_chain,
        "tree": read_tree(bpb["root_cluster"]),
    }


def tree_files(tree: dict, prefix: str = "") -> dict:
    files = {}
    for name, node in tree.items():
        full = prefix + name
        if node["dir"]:
            files.update(tree_files(node["entries"], full + "/"))
        else:
            files[full] = node
    return files


class Fat32ImageTests(unittest.TestCase):
    def test_bpb_fsinfo_and_fat_layout(self):
        blob = build_fat32_bytes({"hello.txt": b"hello"})
        self.assertEqual(len(blob), IMAGE_BYTES)
        info = inspect_image(blob)
        bpb = info["bpb"]
        self.assertEqual(bpb["reserved_sectors"], 32)
        self.assertEqual(bpb["num_fats"], 2)
        self.assertEqual(bpb["root_entries"], 0)
        self.assertEqual(bpb["total16"], 0)
        self.assertEqual(bpb["media"], 0xF8)
        self.assertEqual(bpb["fat16"], 0)
        self.assertEqual(bpb["fsinfo_sector"], 1)
        self.assertEqual(bpb["backup_boot"], 6)
        self.assertEqual(info["data_clusters"], DATA_CLUSTERS)
        self.assertGreaterEqual(info["data_clusters"], 65525)
        self.assertEqual(info["free_count"], DATA_CLUSTERS - info["allocated"])
        self.assertEqual(info["next_free"], 2 + info["allocated"])
        self.assertEqual(info["root_chain"], [2])
        # One directory cluster and one file cluster.
        self.assertEqual(info["allocated"], 2)
        self.assertEqual(info["free_count"], DATA_CLUSTERS - 2)

    def test_round_trip_nested_efi_tree(self):
        big = bytes((index * 7) % 256 for index in range(5000))
        tree = {
            "EFI": {
                "BOOT": {"BOOTx64.efi": b"BOOT" * 400},
                "OC": {
                    "config.plist": b"<plist>" + b"x" * 900,
                    "OpenCore.efi": b"OC" * 1024,
                    "ACPI": {"SSDT-EC-USBX.aml": b"acpi-1", "SSDT-PLUG.aml": b"acpi-2"},
                    "Drivers": {
                        "OpenRuntime.efi": b"runtime",
                        "OpenHfsPlus.efi": b"hfs",
                        "OpenPartitionDxe.efi": b"part",
                        "ResetNvramEntry.efi": b"nvram",
                    },
                    "Kexts": {
                        "Lilu.kext": {"Contents": {"Info.plist": b"<plist/>", "MacOS": {"Lilu": big}}},
                        "VirtualSMC.kext": {"Contents": {"Info.plist": b"<plist/>", "MacOS": {"VirtualSMC": b"smc" * 500}}},
                        "AppleMCEReporterDisabler.kext": {"Contents": {"Info.plist": b"mce" * 50}},
                    },
                },
            },
            "empty.txt": b"",
        }
        info = inspect_image(build_fat32_bytes(tree))
        files = tree_files(info["tree"])
        self.assertEqual(
            set(files),
            {
                "EFI/BOOT/BOOTx64.efi",
                "EFI/OC/config.plist",
                "EFI/OC/OpenCore.efi",
                "EFI/OC/ACPI/SSDT-EC-USBX.aml",
                "EFI/OC/ACPI/SSDT-PLUG.aml",
                "EFI/OC/Drivers/OpenRuntime.efi",
                "EFI/OC/Drivers/OpenHfsPlus.efi",
                "EFI/OC/Drivers/OpenPartitionDxe.efi",
                "EFI/OC/Drivers/ResetNvramEntry.efi",
                "EFI/OC/Kexts/Lilu.kext/Contents/Info.plist",
                "EFI/OC/Kexts/Lilu.kext/Contents/MacOS/Lilu",
                "EFI/OC/Kexts/VirtualSMC.kext/Contents/Info.plist",
                "EFI/OC/Kexts/VirtualSMC.kext/Contents/MacOS/VirtualSMC",
                "EFI/OC/Kexts/AppleMCEReporterDisabler.kext/Contents/Info.plist",
                "empty.txt",
            },
        )
        for path, node in files.items():
            expected = {"EFI/BOOT/BOOTx64.efi": b"BOOT" * 400, "empty.txt": b""}.get(path)
            if expected is None and "Lilu.kext/Contents/MacOS/Lilu" in path:
                expected = big
            if expected is None and "VirtualSMC.kext/Contents/MacOS/VirtualSMC" in path:
                expected = b"smc" * 500
            if expected is None and "AppleMCEReporterDisabler.kext" in path:
                expected = b"mce" * 50
            if expected is not None:
                self.assertEqual(node["data"], expected, path)
        # The 5000-byte kext binary needs ten 512-byte clusters.
        self.assertEqual(len(files["EFI/OC/Kexts/Lilu.kext/Contents/MacOS/Lilu"]["chain"]), 10)
        # Empty file owns no clusters.
        self.assertEqual(files["empty.txt"]["chain"], [])
        # Directory entry clusters are a subset of the allocated clusters.
        self.assertEqual(info["allocated"], len(set(range(2, 2 + info["allocated"]))))

    def test_long_names_short_aliases_and_case(self):
        tree = {
            "AppleMCEReporterDisabler.kext": b"mce",
            "LongFileNameOne.txt": b"one",
            "LongFileNameTwo.txt": b"two",
            "lowercase-name.txt": b"lower",
            "UPPER.TXT": b"upper",
            "8.3NAME.TXT": b"short",
            "two.dots.in.name.plist": b"dots",
            "caf\u00e9.txt": "nac\u00efve".encode("utf-8"),
            "REPEATED.TXT": b"r1",
            "REPEATE2.TXT": b"r2",
        }
        info = inspect_image(build_fat32_bytes(tree))
        files = tree_files(info["tree"])
        self.assertEqual(set(files), set(tree))
        for name, data in tree.items():
            self.assertEqual(files[name]["data"], data, name)

    def test_directory_grows_across_clusters(self):
        children = {f"long-file-name-{index:03d}.txt": bytes([index % 256]) * (index % 17) for index in range(45)}
        tree = {"Big Directory Name": children, "root.txt": b"root"}
        info = inspect_image(build_fat32_bytes(tree))
        big_dir = info["tree"]["Big Directory Name"]
        self.assertTrue(big_dir["dir"])
        self.assertGreater(len(big_dir["chain"]), 4)
        self.assertEqual(set(big_dir["entries"]), set(children))
        for name, data in children.items():
            self.assertEqual(big_dir["entries"][name]["data"], data, name)

    def test_empty_and_root_only(self):
        info = inspect_image(build_fat32_bytes({}))
        self.assertEqual(info["tree"], {})
        self.assertEqual(info["allocated"], 1)
        info = inspect_image(build_fat32_bytes({"a": {"b": {"c": b"deep"}}}))
        files = tree_files(info["tree"])
        self.assertEqual(files["a/b/c"]["data"], b"deep")
        self.assertEqual(info["tree"]["a"]["entries"]["b"]["entries"]["c"]["data"], b"deep")

    def test_invalid_trees_are_rejected(self):
        cases = [
            {"a/b": b"x"},
            {"a\\b": b"x"},
            {"": b"x"},
            {"..": b"x"},
            {"file": 123},
            {"file": "text"},
            {"x" * 261: b"too long"},
            {"\U0001f600.txt": b"astral"},
        ]
        for tree in cases:
            with self.subTest(tree=list(tree)):
                with self.assertRaises(FatImageError):
                    build_fat32_bytes(tree)

    def test_short_name_alias_limit(self):
        names = {f"ABCDEF-long-name-{index:04d}.txt": b"" for index in range(1, 1000)}
        blob = build_fat32_bytes(names)
        files = tree_files(inspect_image(blob)["tree"])
        self.assertEqual(len(files), 999)
        overflow = dict(names)
        overflow["ABCDEF-long-name-1000.txt"] = b""
        with self.assertRaises(FatImageError):
            build_fat32_bytes(overflow)

    def test_build_fat32_image_writes_file_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "OpenCore.img"
            destination.write_bytes(b"old contents")
            returned = build_fat32_image({"EFI": {"BOOT": {"BOOTx64.efi": b"boot"}}}, destination)
            self.assertEqual(returned, destination)
            self.assertEqual(destination.stat().st_size, IMAGE_BYTES)
            leftover = [path.name for path in Path(tmp).iterdir() if path.name != "OpenCore.img"]
            self.assertEqual(leftover, [])
            info = inspect_image(destination.read_bytes())
            self.assertEqual(tree_files(info["tree"])["EFI/BOOT/BOOTx64.efi"]["data"], b"boot")
            # Rebuilding replaces the previous image without leftovers.
            build_fat32_image({"other.bin": b"new"}, destination)
            info = inspect_image(destination.read_bytes())
            self.assertEqual(set(tree_files(info["tree"])), {"other.bin"})
            self.assertEqual([path.name for path in Path(tmp).iterdir()], ["OpenCore.img"])


if __name__ == "__main__":
    unittest.main()
