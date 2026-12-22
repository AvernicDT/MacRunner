"""Tests for the OpenCore boot disk builder and OVMF variable store."""

import os
import plistlib
import shutil
import struct
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from macrunner import opencore
from macrunner.opencore import (
    BOOT_GUID,
    OVMF_VARS_SIZE,
    OPENCORE_MEMBERS,
    OPENCORE_SAMPLE_MEMBER,
    OpenCoreError,
    build_mce_disabler_plist,
    build_opencore_config,
    build_opencore_image,
    build_ovmf_vars,
    extract_efi_tree,
)

try:
    from test_fatimg import inspect_image, tree_files
except ImportError:  # when run as tests.test_opencore
    from tests.test_fatimg import inspect_image, tree_files

FIXTURE = Path(__file__).with_name("fixtures") / "Sample-1.0.8.plist"


def load_sample() -> dict:
    return plistlib.loads(FIXTURE.read_bytes())


def make_opencore_zip(path: Path, sample_bytes: bytes | None = None) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for member, target in OPENCORE_MEMBERS.items():
            archive.writestr(member, b"member:" + target.encode("ascii"))
        archive.writestr(OPENCORE_SAMPLE_MEMBER, sample_bytes if sample_bytes is not None else FIXTURE.read_bytes())
    return path


def make_kext_zip(path: Path, names: list, prefix: str, files: dict) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(prefix + name, data)
    return path


class OvmfVarsTests(unittest.TestCase):
    def test_image_size_and_fv_header(self):
        data = build_ovmf_vars()
        self.assertEqual(len(data), OVMF_VARS_SIZE)
        self.assertEqual(OVMF_VARS_SIZE, 0x84000)
        self.assertEqual(len(data), 540672)
        # EFI_FIRMWARE_VOLUME_HEADER
        self.assertEqual(data[16:32].hex().upper(), "8D2BF1FF96768B4CA9852747075B4F50")
        self.assertEqual(struct.unpack_from("<Q", data, 32)[0], 0x84000)
        self.assertEqual(data[40:44], b"_FVH")
        self.assertEqual(struct.unpack_from("<I", data, 44)[0], 0x0004FEFF)
        self.assertEqual(struct.unpack_from("<H", data, 48)[0], 0x48)
        self.assertEqual(data[52:56], bytes([0, 0, 0, 2]))
        self.assertEqual(struct.unpack_from("<II", data, 56), (0x84, 0x1000))
        self.assertEqual(struct.unpack_from("<II", data, 64), (0, 0))
        # The 16-bit header checksum must add up to zero.
        words = struct.unpack_from("<36H", data, 0)
        self.assertEqual(sum(words) & 0xFFFF, 0)
        # The block map terminator closes the header.
        self.assertEqual(data[64:72], b"\x00" * 8)

    def test_variable_store_and_ftw_blocks(self):
        data = build_ovmf_vars()
        # VARIABLE_STORE_HEADER: authenticated variable format, healthy state.
        store = data[0x48 : 0x48 + 28]
        self.assertEqual(store[:16].hex().upper(), "782CF3AA7B949A43A1802E144EC37792")
        self.assertEqual(struct.unpack_from("<I", store, 16)[0], 0x3FFB8)
        self.assertEqual(store[20], 0x5A)  # EFI_VARIABLE_DATA
        self.assertEqual(store[21], 0xFE)  # EFI_VARIABLE_DATA | HEADER_VALID
        self.assertEqual(store[22:28], b"\x00" * 6)
        # Everything after the store header is erased flash (0xFF).
        self.assertEqual(set(data[0x48 + 28 : 0x41000]), {0xFF})
        # FTW working block header starts with the known FTW GUID.
        self.assertEqual(data[0x41000:0x41010].hex().upper(), "2B29589E687C7D49A0CE6500FD9F1B95")
        self.assertEqual(data[0x41000 + 16 : 0x41000 + 20], bytes.fromhex("2CAF2C64"))
        self.assertEqual(set(data[0x41028:]), {0xFF})
        self.assertEqual(build_ovmf_vars(), data)


class McDisablerTests(unittest.TestCase):
    def test_codeless_kext_blocks_mce_reporter(self):
        info = plistlib.loads(build_mce_disabler_plist())
        self.assertEqual(info["CFBundleIdentifier"], "com.macrunner.AppleMCEReporterDisabler")
        self.assertEqual(info["CFBundlePackageType"], "KEXT")
        self.assertNotIn("CFBundleExecutable", info)
        self.assertEqual(info["OSBundleRequired"], "Root")
        personalities = info["IOKitPersonalities"]
        self.assertEqual(len(personalities), 2)
        for entry in personalities.values():
            self.assertEqual(entry["CFBundleIdentifier"], "com.apple.driver.AppleIntelMCEReporter")
            self.assertEqual(entry["IOClass"], "IOService")


class OpenCoreConfigTests(unittest.TestCase):
    def test_sample_fixture_is_available(self):
        sample = load_sample()
        self.assertIn("Kernel", sample)
        self.assertIn("UEFI", sample)
        self.assertTrue(any(str(key).startswith("#") for key in sample))

    def test_config_derived_from_sample(self):
        sample = load_sample()
        original = plistlib.dumps(sample)
        cfg = build_opencore_config(sample)
        self.assertEqual(plistlib.dumps(sample), original, "the sample must not be mutated")
        self.assertFalse(any(str(key).startswith("#") for key in cfg))

        self.assertEqual([item["Path"] for item in cfg["ACPI"]["Add"]], ["SSDT-EC-USBX.aml", "SSDT-PLUG.aml"])
        self.assertTrue(all(item["Enabled"] for item in cfg["ACPI"]["Add"]))
        self.assertEqual(cfg["ACPI"]["Delete"], [])

        for quirk in ("AvoidRuntimeDefrag", "EnableSafeModeSlide", "EnableWriteUnprotector", "FixupAppleEfiImages", "ProvideCustomSlide", "SetupVirtualMap"):
            self.assertTrue(cfg["Booter"]["Quirks"][quirk], quirk)
        self.assertEqual(cfg["Booter"]["Quirks"]["ResizeAppleGpuBars"], 0)

        self.assertEqual(cfg["DeviceProperties"]["Add"]["PciRoot(0x0)/Pci(0x1b,0x0)"]["layout-id"], b"\x01\x00\x00\x00")
        self.assertEqual(cfg["DeviceProperties"]["Delete"], {})

        kexts = cfg["Kernel"]["Add"]
        self.assertEqual([kext["BundlePath"] for kext in kexts], ["Lilu.kext", "VirtualSMC.kext", "WhateverGreen.kext", "AppleMCEReporterDisabler.kext"])
        self.assertTrue(all(kext["Enabled"] for kext in kexts))
        self.assertEqual([kext["ExecutablePath"] for kext in kexts], ["Contents/MacOS/Lilu", "Contents/MacOS/VirtualSMC", "Contents/MacOS/WhateverGreen", ""])
        self.assertEqual(kexts[2]["Arch"], "x86_64")
        self.assertEqual(kexts[3]["MinKernel"], "19.0.0")
        self.assertEqual(cfg["Kernel"]["Block"], [])
        self.assertEqual(cfg["Kernel"]["Force"], [])
        patch = cfg["Kernel"]["Patch"][0]
        self.assertEqual(patch["Identifier"], "com.apple.iokit.IOAHCIBlockStorage")
        self.assertEqual(patch["Find"], b"\x00APPLE SSD\x00")
        self.assertEqual(patch["Replace"], b"\x00" * 11)
        self.assertEqual(patch["MinKernel"], "11.0.0")
        self.assertTrue(patch["Enabled"])
        for quirk in ("DisableLinkeditJettison", "ForceSecureBootScheme", "ProvideCurrentCpuInfo"):
            self.assertTrue(cfg["Kernel"]["Quirks"][quirk], quirk)
        self.assertTrue(cfg["Kernel"]["Emulate"]["DummyPowerManagement"])

        self.assertEqual(cfg["Misc"]["Boot"]["Timeout"], 5)
        self.assertTrue(cfg["Misc"]["Security"]["BlacklistAppleUpdate"])
        self.assertEqual(cfg["Misc"]["Security"]["DmgLoading"], "Signed")
        self.assertEqual(cfg["Misc"]["Security"]["SecureBootModel"], "Disabled")
        self.assertEqual(cfg["Misc"]["Security"]["ScanPolicy"], 0)
        self.assertEqual(cfg["Misc"]["Debug"]["Target"], 0)
        self.assertEqual(cfg["Misc"]["Tools"], [])
        self.assertEqual(cfg["Misc"]["Entries"], [])
        self.assertEqual(cfg["Misc"]["BlessOverride"], [])

        nvram = cfg["NVRAM"]["Add"][BOOT_GUID]
        self.assertEqual(nvram["boot-args"], "keepsyms=1")
        self.assertEqual(nvram["csr-active-config"], b"\x00\x00\x00\x00")
        self.assertEqual(nvram["prev-lang:kbd"], b"en-US:0")
        self.assertEqual(nvram["run-efi-updater"], "No")
        self.assertTrue(cfg["NVRAM"]["WriteFlash"])
        for key in ("boot-args", "csr-active-config", "prev-lang:kbd"):
            self.assertIn(key, cfg["NVRAM"]["Delete"][BOOT_GUID])

        generic = cfg["PlatformInfo"]["Generic"]
        self.assertEqual(generic["SystemProductName"], "iMac19,1")
        self.assertEqual(generic["MLB"], "M0000000000000001")
        self.assertEqual(generic["SystemSerialNumber"], "W00000000001")
        self.assertEqual(generic["ROM"], b'\x11"3DUf')
        self.assertTrue(cfg["PlatformInfo"]["Automatic"])
        self.assertEqual(cfg["PlatformInfo"]["UpdateSMBIOSMode"], "Create")

        drivers = cfg["UEFI"]["Drivers"]
        self.assertEqual([driver["Path"] for driver in drivers], ["OpenRuntime.efi", "OpenHfsPlus.efi", "OpenPartitionDxe.efi", "ResetNvramEntry.efi"])
        driver_files = {Path(target).name for target in OPENCORE_MEMBERS.values() if target.startswith("EFI/OC/Drivers/")}
        self.assertEqual({driver["Path"] for driver in drivers}, driver_files)
        for driver in drivers:
            self.assertIn("Comment", driver)
            self.assertIn("HideVerbose", driver)
            self.assertTrue(driver["Enabled"])
        self.assertTrue(cfg["UEFI"]["APFS"]["EnableJumpstart"])
        self.assertTrue(cfg["UEFI"]["Input"]["KeySupport"])
        self.assertTrue(cfg["UEFI"]["Output"]["ProvideConsoleGop"])
        self.assertEqual(cfg["UEFI"]["Output"]["Resolution"], "Max")
        self.assertTrue(cfg["UEFI"]["Quirks"]["RequestBootVarRouting"])
        self.assertTrue(cfg["UEFI"]["Quirks"]["EnableVectorAcceleration"])


class OpenCoreImageTests(unittest.TestCase):
    def _write_kext_zips(self, folder: Path) -> dict:
        return {
            "Lilu.kext": make_kext_zip(
                folder / "lilu.zip",
                [],
                "Lilu.kext/",
                {"Contents/Info.plist": b"lilu info", "Contents/MacOS/Lilu": b"LILU-BINARY" * 100},
            ),
            "VirtualSMC.kext": make_kext_zip(
                folder / "vsmc.zip",
                [],
                "Kexts/VirtualSMC.kext/",
                {"Contents/Info.plist": b"vsmc info", "Contents/MacOS/VirtualSMC": b"SMC-BINARY"},
            ),
            "WhateverGreen.kext": make_kext_zip(
                folder / "wg.zip",
                [],
                "WhateverGreen.kext/",
                {"Contents/Info.plist": b"wg info", "Contents/MacOS/WhateverGreen": b"WEG-BINARY"},
            ),
        }

    def test_build_image_and_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = make_opencore_zip(root / "OpenCore.zip")
            kexts = self._write_kext_zips(root)
            tree, details = extract_efi_tree(archive, kexts)
            image_holder = root / "OpenCore.img"
            folder = root / "OpenCore"
            result = build_opencore_image(image_holder, folder, archive, kexts)

            self.assertEqual(details["kexts"], ["Lilu.kext", "VirtualSMC.kext", "WhateverGreen.kext"])
            self.assertEqual(result["image"], str(image_holder))
            self.assertTrue(image_holder.is_file())
            config = plistlib.loads((folder / "EFI" / "OC" / "config.plist").read_bytes())
            self.assertEqual(config["PlatformInfo"]["Generic"]["SystemProductName"], "iMac19,1")
            self.assertEqual(plistlib.loads((folder / "EFI" / "OC" / "Kexts" / "AppleMCEReporterDisabler.kext" / "Contents" / "Info.plist").read_bytes())["CFBundlePackageType"], "KEXT")

            info = inspect_image(image_holder.read_bytes())
            files = tree_files(info["tree"])
            self.assertEqual(files["EFI/BOOT/BOOTx64.efi"]["data"], b"member:EFI/BOOT/BOOTx64.efi")
            self.assertEqual(files["EFI/OC/OpenCore.efi"]["data"], b"member:EFI/OC/OpenCore.efi")
            self.assertEqual(files["EFI/OC/Drivers/OpenHfsPlus.efi"]["data"], b"member:EFI/OC/Drivers/OpenHfsPlus.efi")
            self.assertEqual(files["EFI/OC/ACPI/SSDT-PLUG.aml"]["data"], b"member:EFI/OC/ACPI/SSDT-PLUG.aml")
            self.assertEqual(files["EFI/OC/Kexts/Lilu.kext/Contents/MacOS/Lilu"]["data"], b"LILU-BINARY" * 100)
            self.assertEqual(files["EFI/OC/Kexts/VirtualSMC.kext/Contents/Info.plist"]["data"], b"vsmc info")
            self.assertEqual(files["EFI/OC/Kexts/WhateverGreen.kext/Contents/MacOS/WhateverGreen"]["data"], b"WEG-BINARY")
            image_config = plistlib.loads(files["EFI/OC/config.plist"]["data"])
            self.assertEqual(image_config["Kernel"]["Add"][0]["BundlePath"], "Lilu.kext")
            self.assertIn("EFI/OC/Kexts/AppleMCEReporterDisabler.kext/Contents/Info.plist", files)

    def test_missing_member_and_bad_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = root / "broken.zip"
            with zipfile.ZipFile(broken, "w") as archive:
                archive.writestr("X64/EFI/BOOT/BOOTx64.efi", b"boot")
            with self.assertRaises(OpenCoreError) as ctx:
                extract_efi_tree(broken, {})
            self.assertIn("missing", ctx.exception.message.lower())

            garbage = root / "garbage.zip"
            garbage.write_bytes(b"not a zip file")
            with self.assertRaises(OpenCoreError) as ctx:
                extract_efi_tree(garbage, {})
            self.assertIn("damaged", ctx.exception.message.lower())

            archive = make_opencore_zip(root / "OpenCore.zip")
            wrong_kext = root / "wrong.zip"
            with zipfile.ZipFile(wrong_kext, "w") as handle:
                handle.writestr("Other.kext/Contents/Info.plist", b"x")
            with self.assertRaises(OpenCoreError):
                extract_efi_tree(archive, {"Lilu.kext": wrong_kext})

    def test_bad_sample_plist_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = make_opencore_zip(root / "OpenCore.zip", sample_bytes=b"not a plist")
            with self.assertRaises(Exception):
                extract_efi_tree(archive, {})

    def test_folder_writer_replaces_old_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "OpenCore"
            root.mkdir()
            (root / "stale.txt").write_text("old")
            opencore.write_efi_folder({"EFI": {"BOOT": {"BOOTx64.efi": b"boot"}}}, root)
            self.assertFalse((root / "stale.txt").exists())
            self.assertEqual((root / "EFI" / "BOOT" / "BOOTx64.efi").read_bytes(), b"boot")

    @unittest.skipUnless(os.environ.get("OCVALIDATE") and Path(os.environ["OCVALIDATE"]).is_file(), "set OCVALIDATE to the OpenCore ocvalidate binary")
    def test_config_passes_ocvalidate(self):
        cfg = build_opencore_config(load_sample())
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.plist"
            config_path.write_bytes(plistlib.dumps(cfg, fmt=plistlib.FMT_XML))
            proc = subprocess.run(
                [os.environ["OCVALIDATE"], str(config_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
            self.assertIn("No issues found", output)


if __name__ == "__main__":
    unittest.main()
