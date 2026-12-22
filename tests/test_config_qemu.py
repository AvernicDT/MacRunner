"""Tests for settings validation and the QEMU command builder."""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from macrunner.config import (
    ACCELERATORS,
    DEFAULT_CPU_MODEL,
    DEFAULT_CONFIG,
    ConfigError,
    ConfigStore,
    normalize_config,
    parse_extra_args,
    redact_config,
)
from macrunner.qemu import QemuError, QemuManager, _mask_osk, find_qemu

TEST_OSK = "TEST-OSK-" + "A" * 55
assert len(TEST_OSK) == 64


def fresh_config(tmp: Path) -> ConfigStore:
    return ConfigStore(tmp)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = normalize_config({})
        qemu = cfg["runtime"]["qemu"]
        self.assertEqual(cfg["runtime"]["mode"], "qemu")
        self.assertEqual(qemu["qemu_dir"], "")
        self.assertEqual(qemu["disk_image"], "")
        self.assertEqual(qemu["opencore_image"], "")
        self.assertEqual(qemu["ovmf_code"], "")
        self.assertEqual(qemu["ovmf_vars"], "")
        self.assertEqual(qemu["installer_image"], "")
        self.assertEqual(qemu["vm_macos_version"], "")
        self.assertEqual(qemu["osk"], "")
        self.assertEqual(qemu["accelerator"], "whpx")
        self.assertEqual(qemu["disk_format"], "qcow2")
        self.assertEqual(qemu["cpu_model"], DEFAULT_CPU_MODEL)
        self.assertEqual(DEFAULT_CONFIG["runtime"]["qemu"]["cpu_model"], DEFAULT_CPU_MODEL)
        self.assertNotIn("Penryn", DEFAULT_CPU_MODEL)
        self.assertNotIn("kvm=on", DEFAULT_CPU_MODEL)
        for part in ("Skylake-Client", "-hle", "-rtm", "vendor=GenuineIntel", "vmware-cpuid-freq=on", "+invtsc", "check"):
            self.assertIn(part, DEFAULT_CPU_MODEL)
        self.assertEqual(ACCELERATORS, ("whpx", "kvm", "hvf", "tcg"))
        self.assertEqual(normalize_config({"runtime": {"qemu": {"vm_macos_version": "tahoe"}}})["runtime"]["qemu"]["vm_macos_version"], "tahoe")
        self.assertEqual(normalize_config({"runtime": {"qemu": {"installer_image": "/data/BaseSystem.img"}}})["runtime"]["qemu"]["installer_image"], "/data/BaseSystem.img")

    def test_partial_input_merges_previous_values(self):
        previous = normalize_config({"runtime": {"qemu": {"osk": TEST_OSK, "memory_mb": 12288, "vm_macos_version": "sonoma"}}})
        updated = normalize_config({"runtime": {"qemu": {"cpu_cores": 6}}}, previous)
        self.assertEqual(updated["runtime"]["qemu"]["osk"], TEST_OSK)
        self.assertEqual(updated["runtime"]["qemu"]["memory_mb"], 12288)
        self.assertEqual(updated["runtime"]["qemu"]["vm_macos_version"], "sonoma")
        self.assertEqual(updated["runtime"]["qemu"]["cpu_cores"], 6)

    def test_osk_handling(self):
        cfg = normalize_config({"runtime": {"qemu": {"osk": "  " + TEST_OSK[:20] + "\n " + TEST_OSK[20:] + "  "}}})
        self.assertEqual(cfg["runtime"]["qemu"]["osk"], TEST_OSK)
        emptied = normalize_config({"runtime": {"qemu": {"osk": ""}}}, cfg)
        self.assertEqual(emptied["runtime"]["qemu"]["osk"], TEST_OSK)
        none_value = normalize_config({"runtime": {"qemu": {"osk": None}}}, cfg)
        self.assertEqual(none_value["runtime"]["qemu"]["osk"], TEST_OSK)
        cleared = normalize_config({"runtime": {"qemu": {}}}, cfg, clear_osk=True)
        self.assertEqual(cleared["runtime"]["qemu"]["osk"], "")
        with self.assertRaises(ConfigError):
            normalize_config({"runtime": {"qemu": {"osk": 12345}}}, cfg)
        with self.assertRaises(ConfigError):
            normalize_config({"runtime": {"qemu": {"osk": "A" * 257}}})

    def test_redaction(self):
        cfg = normalize_config({"runtime": {"qemu": {"osk": TEST_OSK}}})
        redacted = redact_config(cfg)
        self.assertEqual(redacted["runtime"]["qemu"]["osk"], "")
        self.assertTrue(redacted["runtime"]["qemu"]["osk_configured"])
        self.assertEqual(cfg["runtime"]["qemu"]["osk"], TEST_OSK)
        self.assertNotIn("osk_configured", cfg["runtime"]["qemu"])
        self.assertNotIn(TEST_OSK, json.dumps(redacted))

    def test_invalid_values_rejected(self):
        bad_payloads = {
            "mode": {"runtime": {"mode": "cloud"}},
            "accelerator": {"runtime": {"qemu": {"accelerator": "hax"}}},
            "disk format": {"runtime": {"qemu": {"disk_format": "vmdk"}}},
            "macos version": {"runtime": {"qemu": {"vm_macos_version": "ventura"}}},
            "installer type": {"runtime": {"qemu": {"installer_image": 5}}},
            "cpu type": {"runtime": {"qemu": {"cpu_model": ["x"]}}},
            "ovmf code only": {"runtime": {"qemu": {"ovmf_code": "/a/code.fd", "ovmf_vars": ""}}},
            "ovmf vars only": {"runtime": {"qemu": {"ovmf_code": "", "ovmf_vars": "/a/vars.fd"}}},
            "extra args quote": {"runtime": {"qemu": {"extra_args": '-device "unclosed'}}},
            "port clash ssh": {"runtime": {"qemu": {"vnc_port": 5905, "ssh_port": 5905}}},
            "port clash qmp": {"runtime": {"qemu": {"vnc_port": 5905, "qmp_port": 5905}}},
            "vnc range": {"runtime": {"qemu": {"vnc_port": 6000}}},
            "memory low": {"runtime": {"qemu": {"memory_mb": 1024}}},
            "memory bool": {"runtime": {"qemu": {"memory_mb": True}}},
            "cores low": {"runtime": {"qemu": {"cpu_cores": 0}}},
            "host": {"runtime": {"ssh": {"host": "bad host!"}}},
            "ssh user": {"runtime": {"ssh": {"user": "bad;user"}}},
            "not object": [],
        }
        for label, payload in bad_payloads.items():
            with self.subTest(label=label):
                with self.assertRaises(ConfigError):
                    normalize_config(payload)

    def test_parse_extra_args(self):
        self.assertEqual(parse_extra_args(""), [])
        self.assertEqual(parse_extra_args("  "), [])
        args = parse_extra_args("-device virtio-balloon -usb")
        self.assertEqual(args, ["-device", "virtio-balloon", "-usb"])


class ConfigStoreTests(unittest.TestCase):
    def test_store_round_trip_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ConfigStore(root)
            self.assertEqual(store.load()["runtime"]["qemu"]["osk"], "")
            payload = {
                "runtime": {
                    "mode": "remote",
                    "ssh": {"host": "mac.example", "user": "dev"},
                    "qemu": {"osk": TEST_OSK, "vm_macos_version": "sequoia", "installer_image": "vm/BaseSystem.img"},
                }
            }
            saved = store.update(payload)
            self.assertEqual(saved["runtime"]["mode"], "remote")
            self.assertEqual(saved["runtime"]["qemu"]["osk"], TEST_OSK)
            on_disk = json.loads((root / "config.json").read_text())
            self.assertEqual(on_disk["runtime"]["qemu"]["osk"], TEST_OSK)
            self.assertEqual(on_disk["runtime"]["qemu"]["vm_macos_version"], "sequoia")

            redacted = store.redacted()
            self.assertEqual(redacted["runtime"]["qemu"]["osk"], "")
            self.assertTrue(redacted["runtime"]["qemu"]["osk_configured"])
            self.assertNotIn(TEST_OSK, json.dumps(redacted))

            # Saving an empty OSK keeps the stored one; clear_osk removes it.
            keep = store.update({"runtime": {"qemu": {"osk": "", "cpu_cores": 8}}})
            self.assertEqual(keep["runtime"]["qemu"]["osk"], TEST_OSK)
            self.assertEqual(keep["runtime"]["qemu"]["cpu_cores"], 8)
            cleared = store.update({"runtime": {"qemu": {"osk": ""}}, "clear_osk": True})
            self.assertEqual(cleared["runtime"]["qemu"]["osk"], "")
            self.assertFalse(store.redacted()["runtime"]["qemu"]["osk_configured"])

            # A new store instance reads the saved settings.
            reloaded = ConfigStore(root).load()
            self.assertEqual(reloaded["runtime"]["mode"], "remote")
            self.assertEqual(reloaded["runtime"]["ssh"]["host"], "mac.example")

    def test_store_validation_and_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ConfigStore(root)
            with self.assertRaises(ConfigError):
                store.update({"mode": "qemu"})
            with self.assertRaises(ConfigError):
                store.update({"runtime": {"qemu": {"vm_macos_version": "ventura"}}})
            self.assertFalse((root / "config.json").exists())
            (root / "config.json").write_text("{not valid json")
            self.assertEqual(ConfigStore(root).load()["runtime"]["mode"], "qemu")


class QemuCommandTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = ConfigStore(self.root)
        qemu_dir = self.root / "tools" / "qemu"
        qemu_dir.mkdir(parents=True)
        (qemu_dir / "qemu-system-x86_64.exe").write_bytes(b"MZ")
        (qemu_dir / "qemu-img.exe").write_bytes(b"MZ")
        self.qemu_exe = str(qemu_dir / "qemu-system-x86_64.exe")
        self.disk = self.root / "vm" / "macOS.qcow2"
        self.opencore = self.root / "vm" / "OpenCore.img"
        self.installer = self.root / "vm" / "BaseSystem.img"
        self.ovmf_code = qemu_dir / "share" / "edk2-x86_64-code.fd"
        self.ovmf_vars = self.root / "vm" / "OVMF_VARS.fd"
        for path in (self.disk, self.opencore, self.installer):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.disk.write_bytes(b"QFI\xfb" + b"\x00" * 60)
        self.opencore.write_bytes(b"\x00" * 512)
        self.installer.write_bytes(b"\x00" * 1024)
        self.ovmf_code.parent.mkdir(parents=True, exist_ok=True)
        self.ovmf_code.write_bytes(b"\x00" * 64)
        self.ovmf_vars.write_bytes(b"\x00" * 64)
        self.cfg = self.store.update(
            {
                "runtime": {
                    "mode": "qemu",
                    "qemu": {
                        "qemu_dir": str(qemu_dir),
                        "disk_image": str(self.disk),
                        "opencore_image": str(self.opencore),
                        "installer_image": str(self.installer),
                        "ovmf_code": str(self.ovmf_code),
                        "ovmf_vars": str(self.ovmf_vars),
                        "osk": TEST_OSK,
                        "memory_mb": 10240,
                        "cpu_cores": 6,
                        "vnc_port": 5907,
                        "ssh_port": 2223,
                        "qmp_port": 4455,
                        "extra_args": "-device virtio-balloon",
                    },
                }
            }
        )
        self.qemu = QemuManager(self.root, self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def test_find_qemu(self):
        self.assertEqual(find_qemu(str(self.root / "tools" / "qemu")), self.qemu_exe)
        self.assertEqual(find_qemu(self.qemu_exe), self.qemu_exe)
        nested = self.root / "nested"
        (nested / "bin").mkdir(parents=True)
        (nested / "bin" / "qemu-system-x86_64.exe").write_bytes(b"MZ")
        self.assertEqual(find_qemu(str(nested)), str(nested / "bin" / "qemu-system-x86_64.exe"))
        self.assertIsNone(find_qemu(str(self.root / "missing-folder")))

    def test_build_command_for_automatic_vm(self):
        args, masked = self.qemu.build_command(self.cfg)
        self.assertEqual(args[0], self.qemu_exe)
        joined = " ".join(args)
        pairs = list(zip(args, args[1:]))

        def has_option(option: str, value: str) -> bool:
            return (option, value) in pairs

        self.assertTrue(has_option("-name", "MacRunner macOS VM"))
        self.assertTrue(has_option("-machine", "q35,accel=whpx"))
        self.assertTrue(has_option("-cpu", DEFAULT_CPU_MODEL))
        self.assertTrue(has_option("-smp", "6,sockets=1,cores=6,threads=1"))
        self.assertTrue(has_option("-m", "10240"))
        self.assertTrue(has_option("-drive", f"if=pflash,format=raw,readonly=on,file={self.ovmf_code}"))
        self.assertTrue(has_option("-drive", f"if=pflash,format=raw,file={self.ovmf_vars}"))
        self.assertIn(f"isa-applesmc,osk={TEST_OSK}", args)
        self.assertTrue(has_option("-smbios", "type=2"))
        self.assertIn("ich9-intel-hda", args)
        self.assertIn("hda-duplex", args)
        self.assertIn("ich9-ahci,id=sata", args)
        self.assertTrue(has_option("-drive", f"id=OpenCore,if=none,snapshot=on,format=raw,file={self.opencore}"))
        self.assertTrue(has_option("-device", "ide-hd,bus=sata.2,drive=OpenCore"))
        self.assertTrue(has_option("-drive", f"id=InstallMedia,if=none,format=raw,file={self.installer}"))
        self.assertTrue(has_option("-device", "ide-hd,bus=sata.3,drive=InstallMedia"))
        self.assertTrue(has_option("-drive", f"id=MacHDD,if=none,format=qcow2,file={self.disk}"))
        self.assertTrue(has_option("-device", "ide-hd,bus=sata.4,drive=MacHDD"))
        self.assertTrue(has_option("-netdev", "user,id=net0,hostfwd=tcp:127.0.0.1:2223-:22"))
        self.assertTrue(has_option("-device", "virtio-net-pci,netdev=net0,id=net0,mac=52:54:00:c9:18:27"))
        self.assertIn("qemu-xhci,id=xhci", args)
        self.assertIn("usb-kbd,bus=xhci.0", args)
        self.assertIn("usb-tablet,bus=xhci.0", args)
        self.assertIn("vmware-svga", args)
        self.assertTrue(has_option("-display", "none"))
        self.assertTrue(has_option("-vnc", "127.0.0.1:7"))
        self.assertTrue(has_option("-qmp", "tcp:127.0.0.1:4455,server=on,wait=off"))
        self.assertEqual(args[-2:], ["-device", "virtio-balloon"])
        # KVM-only, HVF-only, or Windows-hostile options must not be present.
        self.assertNotIn("kvm=on", joined)
        self.assertNotIn("-accel", args)
        self.assertNotIn("-enable-kvm", args)
        self.assertNotIn("-M", args)
        # The OpenCore image is read-only through snapshot=on and comes before
        # the installer and the main disk.
        self.assertLess(args.index("ide-hd,bus=sata.2,drive=OpenCore"), args.index("ide-hd,bus=sata.3,drive=InstallMedia"))
        self.assertLess(args.index("ide-hd,bus=sata.3,drive=InstallMedia"), args.index("ide-hd,bus=sata.4,drive=MacHDD"))
        # The real args contain the OSK; the masked args and the preview do not.
        self.assertNotIn(TEST_OSK, " ".join(masked))
        self.assertIn("isa-applesmc,osk=***", masked)
        preview = self.qemu.command_preview(self.cfg)
        self.assertNotIn(TEST_OSK, preview)
        self.assertIn("osk=***", preview)
        self.assertIn("vmware-svga", preview)
        self.assertIn("ich9-ahci,id=sata", preview)
        self.assertIn("-device", preview)

    def test_build_command_without_installer_or_ovmf(self):
        cfg = self.store.load()
        cfg["runtime"]["qemu"]["installer_image"] = ""
        cfg["runtime"]["qemu"]["ovmf_code"] = ""
        cfg["runtime"]["qemu"]["ovmf_vars"] = ""
        cfg["runtime"]["qemu"]["accelerator"] = "tcg"
        args, masked = self.qemu.build_command(cfg)
        self.assertNotIn("InstallMedia", args)
        self.assertFalse(any("pflash" in arg for arg in args))
        self.assertIn("q35,accel=tcg", args)
        self.assertIn(f"isa-applesmc,osk={TEST_OSK}", args)
        self.assertNotIn(TEST_OSK, " ".join(masked))

    def test_mask_osk(self):
        masked = _mask_osk(["-device", "isa-applesmc,osk=SECRET,foo=bar", "osk=OTHER"])
        self.assertEqual(masked, ["-device", "isa-applesmc,osk=***,foo=bar", "osk=***"])

    def test_info_reports_every_artifact(self):
        info = self.qemu.info(self.cfg)
        self.assertTrue(info["qemu_installed"])
        self.assertEqual(info["qemu_path"], self.qemu_exe)
        self.assertTrue(info["disk_configured"] and info["disk_exists"])
        self.assertTrue(info["opencore_configured"] and info["opencore_exists"])
        self.assertTrue(info["ovmf_configured"] and info["ovmf_exists"])
        self.assertTrue(info["installer_configured"] and info["installer_exists"])
        self.assertTrue(info["osk_configured"])
        self.assertFalse(info["running"])
        self.assertIsNone(info["pid"])
        self.assertEqual(info["vnc_port"], 5907)
        self.assertEqual(info["ssh_port"], 2223)
        self.assertEqual(info["qmp_port"], 4455)
        status = self.qemu.status(self.cfg)
        self.assertFalse(status["running"])
        self.assertTrue(status["configured"])
        self.assertTrue(status["ovmf_exists"])
        self.assertTrue(status["installer_exists"])
        self.assertTrue(status["osk_configured"])
        self.assertEqual(status["qemu_path"], self.qemu_exe)

    def test_validate_for_start_messages(self):
        q = self.qemu._cfg(self.cfg)
        self.qemu._validate_for_start(q)

        q = self.qemu._cfg(self.cfg)
        q["_qemu_path"] = None
        with self.assertRaises(QemuError) as ctx:
            self.qemu._validate_for_start(q)
        self.assertEqual(ctx.exception.code, "qemu_missing")
        self.assertIn("Prepare macOS VM", ctx.exception.message)

        q = self.qemu._cfg(self.cfg)
        q["_disk_path"] = self.root / "vm" / "missing.qcow2"
        with self.assertRaises(QemuError) as ctx:
            self.qemu._validate_for_start(q)
        self.assertEqual(ctx.exception.code, "disk_missing")
        self.assertIn("Prepare macOS VM", ctx.exception.message)

        q = self.qemu._cfg(self.cfg)
        bad_disk = self.root / "vm" / "bad.qcow2"
        bad_disk.write_bytes(b"not a qcow2 file")
        q["_disk_path"] = bad_disk
        with self.assertRaises(QemuError) as ctx:
            self.qemu._validate_for_start(q)
        self.assertEqual(ctx.exception.code, "disk_format")

        q = self.qemu._cfg(self.cfg)
        q["_opencore_path"] = self.root / "vm" / "missing-opencore.img"
        with self.assertRaises(QemuError) as ctx:
            self.qemu._validate_for_start(q)
        self.assertEqual(ctx.exception.code, "opencore_missing")

        q = self.qemu._cfg(self.cfg)
        q["_ovmf_vars_path"] = self.root / "vm" / "missing-vars.fd"
        with self.assertRaises(QemuError) as ctx:
            self.qemu._validate_for_start(q)
        self.assertEqual(ctx.exception.code, "ovmf_missing")
        self.assertIn("Prepare macOS VM", ctx.exception.message)

        q = self.qemu._cfg(self.cfg)
        q["osk"] = ""
        with self.assertRaises(QemuError) as ctx:
            self.qemu._validate_for_start(q)
        self.assertEqual(ctx.exception.code, "osk_missing")
        self.assertIn("Prepare macOS VM", ctx.exception.message)

        q = self.qemu._cfg(self.cfg)
        q["_installer_path"] = self.root / "vm" / "missing-installer.img"
        with self.assertRaises(QemuError) as ctx:
            self.qemu._validate_for_start(q)
        self.assertEqual(ctx.exception.code, "installer_missing")
        self.assertIn("Prepare macOS VM", ctx.exception.message)

    def test_start_refuses_when_not_set_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qemu = QemuManager(root, ConfigStore(root))
            with mock.patch("macrunner.qemu.find_qemu", return_value=None):
                with self.assertRaises(QemuError) as ctx:
                    qemu.start()
            self.assertEqual(ctx.exception.code, "qemu_missing")
            self.assertIn("Prepare macOS VM", ctx.exception.message)

    def test_stale_pid_does_not_report_or_stop_unrelated_process(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            (self.root / "vm_state.json").write_text(
                json.dumps({"pid": sleeper.pid, "command": "old qemu command", "started_at": "2026-01-01T00:00:00Z"}),
                encoding="utf-8",
            )
            status = self.qemu.status(self.cfg)
            self.assertFalse(status["running"])
            result = self.qemu.stop(self.cfg)
            self.assertTrue(result["stopped"])
            self.assertFalse(result["was_running"])
            time.sleep(0.3)
            self.assertIsNone(sleeper.poll())
            self.assertFalse((self.root / "vm_state.json").exists())
        finally:
            sleeper.terminate()
            try:
                sleeper.wait(5)
            except subprocess.TimeoutExpired:
                sleeper.kill()

    def test_stop_when_not_running(self):
        result = self.qemu.stop(self.cfg)
        self.assertTrue(result["stopped"])
        self.assertFalse(result["was_running"])
        self.assertEqual(self.qemu.logs(10), "")

    def test_logs_mask_the_osk(self):
        self.qemu.logs_dir.mkdir(parents=True, exist_ok=True)
        self.qemu.log_path.write_text(
            "line one\nqemu-system-x86_64 -device isa-applesmc,osk=" + TEST_OSK + " -m 8192\n",
            encoding="utf-8",
        )
        text = self.qemu.logs(10)
        self.assertNotIn(TEST_OSK, text)
        self.assertIn("isa-applesmc,osk=***", text)
        self.assertIn("line one", text)


if __name__ == "__main__":
    unittest.main()
