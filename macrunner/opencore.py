"""Build the OpenCore boot disk and OVMF variable store for the local VM."""

from __future__ import annotations

import copy
import plistlib
import shutil
import struct
import zipfile
from pathlib import Path
from typing import Any

from .fatimg import build_fat32_image
from .util import AppError

OVMF_VARS_SIZE = 0x84000
OVMF_VARS_TEMPLATE = "1.0"

# Files taken from the official OpenCorePkg release zip.
OPENCORE_MEMBERS = {
    "X64/EFI/BOOT/BOOTx64.efi": "EFI/BOOT/BOOTx64.efi",
    "X64/EFI/OC/OpenCore.efi": "EFI/OC/OpenCore.efi",
    "X64/EFI/OC/Drivers/OpenRuntime.efi": "EFI/OC/Drivers/OpenRuntime.efi",
    "X64/EFI/OC/Drivers/OpenHfsPlus.efi": "EFI/OC/Drivers/OpenHfsPlus.efi",
    "X64/EFI/OC/Drivers/OpenPartitionDxe.efi": "EFI/OC/Drivers/OpenPartitionDxe.efi",
    "X64/EFI/OC/Drivers/ResetNvramEntry.efi": "EFI/OC/Drivers/ResetNvramEntry.efi",
    "Docs/AcpiSamples/Binaries/SSDT-EC-USBX.aml": "EFI/OC/ACPI/SSDT-EC-USBX.aml",
    "Docs/AcpiSamples/Binaries/SSDT-PLUG.aml": "EFI/OC/ACPI/SSDT-PLUG.aml",
}
OPENCORE_SAMPLE_MEMBER = "Docs/Sample.plist"

KEXT_BUNDLES = {
    "Lilu.kext": "Lilu",
    "VirtualSMC.kext": "VirtualSMC",
    "WhateverGreen.kext": "WhateverGreen",
}

BOOT_GUID = "7C436110-AB2A-4BBB-A880-FE41995C9F82"
TRIM_PATCH = {
    "Arch": "Any",
    "Base": "",
    "Comment": "Enable TRIM on QEMU SATA drives",
    "Count": 0,
    "Enabled": True,
    "Find": b"\x00APPLE SSD\x00",
    "Identifier": "com.apple.iokit.IOAHCIBlockStorage",
    "Limit": 0,
    "Mask": b"",
    "MaxKernel": "",
    "MinKernel": "11.0.0",
    "Replace": b"\x00" * 11,
    "ReplaceMask": b"",
    "Skip": 0,
}


class OpenCoreError(AppError):
    code = "opencore_error"
    status = 500


def build_ovmf_vars() -> bytes:
    """Create the empty OVMF variable store that matches QEMU's 4 MiB x86_64 code file.

    The layout follows EDK II's OvmfPkg include file VarStore.fdf.inc
    (BSD-2-Clause-Patent): a 0x40000-byte NV store, a 0x1000 event log, a
    0x1000 FTW working block, and a 0x42000 FTW spare block.
    """
    buf = bytearray(b"\xff" * OVMF_VARS_SIZE)
    # EFI_FIRMWARE_VOLUME_HEADER for the NV data firmware volume.
    buf[16:32] = bytes.fromhex("8D2BF1FF96768B4CA9852747075B4F50")
    struct.pack_into("<Q", buf, 32, OVMF_VARS_SIZE)
    buf[40:44] = b"_FVH"
    struct.pack_into("<I", buf, 44, 0x0004FEFF)
    struct.pack_into("<H", buf, 48, 0x48)
    struct.pack_into("<H", buf, 50, 0)
    buf[52:56] = bytes([0, 0, 0, 2])
    struct.pack_into("<II", buf, 56, 0x84, 0x1000)
    struct.pack_into("<II", buf, 64, 0, 0)
    words = struct.unpack_from("<36H", buf, 0)
    struct.pack_into("<H", buf, 50, (-sum(words)) & 0xFFFF)
    # VARIABLE_STORE_HEADER (authenticated variable store, formatted and healthy).
    store_header = bytes.fromhex("782CF3AA7B949A43A1802E144EC37792") + struct.pack("<I", 0x3FFB8) + bytes([0x5A, 0xFE, 0, 0, 0, 0, 0, 0])
    buf[0x48 : 0x48 + len(store_header)] = store_header
    # EFI_FAULT_TOLERANT_WORKING_BLOCK_HEADER in the FTW working block.
    buf[0x41000:0x41020] = bytes.fromhex("2B29589E687C7D49A0CE6500FD9F1B952CAF2C64FEFFFFFFE00F000000000000")
    return bytes(buf)


def _bool_quirks(section: dict[str, Any], wanted: dict[str, Any]) -> None:
    quirks = section.get("Quirks")
    if isinstance(quirks, dict):
        quirks.update(wanted)


def build_mce_disabler_plist() -> bytes:
    """Return a small codeless kext that stops AppleIntelMCEReporter in the VM."""
    info = {
        "CFBundleDevelopmentRegion": "English",
        "CFBundleIdentifier": "com.macrunner.AppleMCEReporterDisabler",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "AppleMCEReporterDisabler",
        "CFBundlePackageType": "KEXT",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1.0",
        "IOKitPersonalities": {
            "MCEReporterDisabler": {
                "CFBundleIdentifier": "com.apple.driver.AppleIntelMCEReporter",
                "IOClass": "IOService",
                "IOMatchCategory": "AppleIntelMCEReporter",
                "IOProbeScore": 5000,
                "IOProviderClass": "AppleIntelMCEInterruptNub",
            },
            "MCEInterruptControllerDisabler": {
                "CFBundleIdentifier": "com.apple.driver.AppleIntelMCEReporter",
                "IOClass": "IOService",
                "IOMatchCategory": "AppleIntelMCEInterruptController",
                "IOProbeScore": 5000,
                "IOProviderClass": "IOPlatformExpertDevice",
            },
        },
        "OSBundleRequired": "Root",
    }
    return plistlib.dumps(info, fmt=plistlib.FMT_XML, sort_keys=True)


def build_opencore_config(sample: dict[str, Any]) -> dict[str, Any]:
    """Turn OpenCore's Sample.plist into a QEMU macOS configuration."""
    cfg = copy.deepcopy(sample)
    for key in list(cfg.keys()):
        if str(key).startswith("#"):
            del cfg[key]

    cfg["ACPI"]["Add"] = [
        {"Comment": "EC and USB power properties for QEMU", "Enabled": True, "Path": "SSDT-EC-USBX.aml"},
        {"Comment": "CPU power management for QEMU", "Enabled": True, "Path": "SSDT-PLUG.aml"},
    ]
    cfg["ACPI"]["Delete"] = []

    _bool_quirks(
        cfg["Booter"],
        {
            "AvoidRuntimeDefrag": True,
            "EnableSafeModeSlide": True,
            "EnableWriteUnprotector": True,
            "FixupAppleEfiImages": True,
            "ProvideCustomSlide": True,
            "SetupVirtualMap": True,
            "ResizeAppleGpuBars": 0,
        },
    )

    cfg["DeviceProperties"]["Add"] = {
        "PciRoot(0x0)/Pci(0x1b,0x0)": {"layout-id": b"\x01\x00\x00\x00"},
    }
    cfg["DeviceProperties"]["Delete"] = {}

    cfg["Kernel"]["Add"] = [
        {"Arch": "Any", "BundlePath": "Lilu.kext", "Comment": "Patch engine", "Enabled": True, "ExecutablePath": "Contents/MacOS/Lilu", "MaxKernel": "", "MinKernel": "8.0.0", "PlistPath": "Contents/Info.plist"},
        {"Arch": "Any", "BundlePath": "VirtualSMC.kext", "Comment": "SMC emulator", "Enabled": True, "ExecutablePath": "Contents/MacOS/VirtualSMC", "MaxKernel": "", "MinKernel": "8.0.0", "PlistPath": "Contents/Info.plist"},
        {"Arch": "x86_64", "BundlePath": "WhateverGreen.kext", "Comment": "Video patches", "Enabled": True, "ExecutablePath": "Contents/MacOS/WhateverGreen", "MaxKernel": "", "MinKernel": "10.0.0", "PlistPath": "Contents/Info.plist"},
        {"Arch": "x86_64", "BundlePath": "AppleMCEReporterDisabler.kext", "Comment": "Disable AppleIntelMCEReporter for QEMU CPUs", "Enabled": True, "ExecutablePath": "", "MaxKernel": "", "MinKernel": "19.0.0", "PlistPath": "Contents/Info.plist"},
    ]
    cfg["Kernel"]["Block"] = []
    cfg["Kernel"]["Force"] = []
    cfg["Kernel"]["Patch"] = [dict(TRIM_PATCH)]
    _bool_quirks(
        cfg["Kernel"],
        {
            "DisableLinkeditJettison": True,
            "ForceSecureBootScheme": True,
            "ProvideCurrentCpuInfo": True,
        },
    )
    cfg["Kernel"]["Emulate"].update(
        {
            "Cpuid1Data": b"",
            "Cpuid1Mask": b"",
            "DummyPowerManagement": True,
            "MaxKernel": "",
            "MinKernel": "",
        }
    )
    cfg["Kernel"]["Scheme"].update({"CustomKernel": False, "FuzzyMatch": True, "KernelArch": "Auto", "KernelCache": "Auto"})

    boot = cfg["Misc"]["Boot"]
    boot.update(
        {
            "ConsoleAttributes": 0,
            "HideAuxiliary": False,
            "LauncherOption": "Disabled",
            "LauncherPath": "Default",
            "PickerAttributes": 17,
            "PickerAudioAssist": False,
            "PickerMode": "Builtin",
            "PickerVariant": "Auto",
            "PollAppleHotKeys": True,
            "ShowPicker": True,
            "TakeoffDelay": 0,
            "Timeout": 5,
        }
    )
    cfg["Misc"]["Security"].update(
        {
            "AllowSetDefault": True,
            "ApECID": 0,
            "AuthRestart": False,
            "BlacklistAppleUpdate": True,
            "DmgLoading": "Signed",
            "EnablePassword": False,
            "ExposeSensitiveData": 6,
            "ScanPolicy": 0,
            "SecureBootModel": "Disabled",
            "Vault": "Optional",
        }
    )
    cfg["Misc"]["Debug"].update({"Target": 0})
    cfg["Misc"]["Tools"] = []
    cfg["Misc"]["Entries"] = []
    cfg["Misc"]["BlessOverride"] = []

    nvram_add = cfg["NVRAM"]["Add"].setdefault(BOOT_GUID, {})
    nvram_add.pop("#INFO (prev-lang:kbd)", None)
    nvram_add.update(
        {
            "boot-args": "keepsyms=1",
            "csr-active-config": b"\x00\x00\x00\x00",
            "prev-lang:kbd": b"en-US:0",
            "run-efi-updater": "No",
            "SystemAudioVolume": b"\x46",
        }
    )
    cfg["NVRAM"]["WriteFlash"] = True
    cfg["NVRAM"]["LegacyOverwrite"] = False
    nvram_delete = cfg["NVRAM"].setdefault("Delete", {})
    boot_delete = nvram_delete.setdefault(BOOT_GUID, [])
    for key in ("boot-args", "csr-active-config", "prev-lang:kbd"):
        if key not in boot_delete:
            boot_delete.append(key)

    generic = cfg["PlatformInfo"]["Generic"]
    generic.update(
        {
            "AdviseFeatures": False,
            "MLB": "M0000000000000001",
            "MaxBIOSVersion": False,
            "ProcessorType": 0,
            "ROM": b"\x11\"3DUf",
            "SpoofVendor": True,
            "SystemProductName": "iMac19,1",
            "SystemSerialNumber": "W00000000001",
            "SystemUUID": "00000000-0000-0000-0000-000000000000",
        }
    )
    generic.setdefault("SystemMemoryStatus", "Auto")
    cfg["PlatformInfo"].update(
        {
            "Automatic": True,
            "CustomMemory": False,
            "UpdateDataHub": True,
            "UpdateNVRAM": True,
            "UpdateSMBIOS": True,
            "UpdateSMBIOSMode": "Create",
            "UseRawUuidEncoding": False,
        }
    )

    cfg["UEFI"]["Drivers"] = [
        {"Arguments": "", "Comment": "Memory and NVRAM support required by OpenCore", "Enabled": True, "HideVerbose": False, "LoadEarly": False, "Path": "OpenRuntime.efi"},
        {"Arguments": "", "Comment": "Read macOS HFS+ volumes", "Enabled": True, "HideVerbose": False, "LoadEarly": False, "Path": "OpenHfsPlus.efi"},
        {"Arguments": "", "Comment": "Read partition maps", "Enabled": True, "HideVerbose": False, "LoadEarly": False, "Path": "OpenPartitionDxe.efi"},
        {"Arguments": "", "Comment": "Reset NVRAM from the boot picker", "Enabled": True, "HideVerbose": False, "LoadEarly": False, "Path": "ResetNvramEntry.efi"},
    ]
    cfg["UEFI"]["APFS"].update(
        {
            "EnableJumpstart": True,
            "GlobalConnect": False,
            "HideVerbose": True,
            "JumpstartHotPlug": False,
            "MinDate": -1,
            "MinVersion": -1,
        }
    )
    cfg["UEFI"]["Input"].update(
        {
            "KeyFiltering": False,
            "KeyForgetThreshold": 5,
            "KeySupport": True,
            "KeySupportMode": "Auto",
            "KeySwap": False,
            "PointerSupport": False,
            "PointerSupportMode": "ASUS",
            "TimerResolution": 50000,
        }
    )
    cfg["UEFI"]["Output"].update(
        {
            "ClearScreenOnModeSwitch": False,
            "ConsoleFont": "",
            "ConsoleMode": "",
            "DirectGopRendering": False,
            "ForceResolution": False,
            "GopBurstMode": False,
            "GopPassThrough": "Disabled",
            "IgnoreTextInGraphics": False,
            "InitialMode": "Auto",
            "ProvideConsoleGop": True,
            "ReconnectGraphicsOnConnect": False,
            "ReconnectOnResChange": False,
            "ReplaceTabWithSpace": False,
            "Resolution": "Max",
            "SanitiseClearScreen": False,
            "TextRenderer": "BuiltinGraphics",
            "UIScale": 0,
            "UgaPassThrough": False,
        }
    )
    _bool_quirks(
        cfg["UEFI"],
        {
            "EnableVectorAcceleration": True,
            "RequestBootVarRouting": True,
            "ResizeGpuBars": -1,
        },
    )
    return cfg


def _tree_set(tree: dict[str, Any], parts: list[str], data: bytes) -> None:
    node = tree
    for part in parts[:-1]:
        child = node.get(part)
        if child is None:
            child = {}
            node[part] = child
        if not isinstance(child, dict):
            raise OpenCoreError(f"The EFI tree has a file where a folder is needed: {part}")
        node = child
    node[parts[-1]] = data


def _read_zip_member(archive: zipfile.ZipFile, name: str) -> bytes:
    try:
        return archive.read(name)
    except KeyError:
        raise OpenCoreError(f"The archive is missing {name}. The download may be damaged; run the setup again.") from None


def extract_efi_tree(opencore_zip: Path, kext_zips: dict[str, Path]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (file tree for the FAT image, build details)."""
    tree: dict[str, Any] = {}
    details: dict[str, Any] = {"kexts": []}
    try:
        with zipfile.ZipFile(opencore_zip) as archive:
            for member, target in OPENCORE_MEMBERS.items():
                _tree_set(tree, target.split("/"), _read_zip_member(archive, member))
            sample = plistlib.loads(_read_zip_member(archive, OPENCORE_SAMPLE_MEMBER))
    except zipfile.BadZipFile:
        raise OpenCoreError("The OpenCore archive is damaged. Run the setup again to download it.") from None
    config = build_opencore_config(sample)
    _tree_set(tree, ["EFI", "OC", "config.plist"], plistlib.dumps(config, fmt=plistlib.FMT_XML, sort_keys=False))
    _tree_set(tree, ["EFI", "OC", "Kexts", "AppleMCEReporterDisabler.kext", "Contents", "Info.plist"], build_mce_disabler_plist())

    for kext_name, zip_path in kext_zips.items():
        try:
            with zipfile.ZipFile(zip_path) as archive:
                names = archive.namelist()
                prefix = ""
                for candidate in (f"{kext_name}/", f"Kexts/{kext_name}/"):
                    if any(name.startswith(candidate) for name in names):
                        prefix = candidate
                        break
                if not prefix:
                    raise OpenCoreError(f"The {kext_name} archive does not contain the expected kext. Run the setup again.")
                files = 0
                for name in names:
                    if name.endswith("/") or not name.startswith(prefix):
                        continue
                    relative = name[len(prefix) :]
                    if not relative or ".." in relative.split("/"):
                        continue
                    _tree_set(tree, ["EFI", "OC", "Kexts", kext_name] + relative.split("/"), archive.read(name))
                    files += 1
                if not files:
                    raise OpenCoreError(f"The {kext_name} archive is empty. Run the setup again.")
                if not any(part == "Contents" for member in names if member.startswith(prefix) for part in [member[len(prefix):].split("/")[0]]):
                    raise OpenCoreError(f"The {kext_name} archive has an unexpected layout.")
                details["kexts"].append(kext_name)
        except zipfile.BadZipFile:
            raise OpenCoreError(f"The {kext_name} archive is damaged. Run the setup again.") from None
    return tree, details


def write_efi_folder(tree: dict[str, Any], root: Path) -> None:
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)

    def walk(node: dict[str, Any], current: Path) -> None:
        for name, value in node.items():
            target = current / name
            if isinstance(value, dict):
                target.mkdir(parents=True, exist_ok=True)
                walk(value, target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(value)

    walk(tree, root)


def build_opencore_image(
    destination: Path,
    folder_root: Path,
    opencore_zip: Path,
    kext_zips: dict[str, Path],
) -> dict[str, Any]:
    """Create OpenCore.img and an unpacked copy under folder_root."""
    tree, details = extract_efi_tree(opencore_zip, kext_zips)
    write_efi_folder(tree, folder_root)
    build_fat32_image(tree, destination)
    details.update(
        {
            "image": str(destination),
            "folder": str(folder_root),
            "config": str(folder_root / "EFI" / "OC" / "config.plist"),
        }
    )
    return details
