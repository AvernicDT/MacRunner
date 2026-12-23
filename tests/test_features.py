"""Tests for setup preflight checks, SSH keys, VM disk backups, and new CLI commands."""

import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from macrunner import provision, sshkey
from macrunner.backups import BackupError, VMBackupManager
from macrunner.cli import build_parser
from macrunner.config import ConfigStore
from macrunner.library import Library
from macrunner.provision import VmProvisioner, VmProvisionError
from macrunner.qemu import QemuManager
from macrunner.runtime import RuntimeManager
from macrunner.util import AppError, OperationGate


class FakeProvisioner:
    def __init__(self, running: bool = False):
        self.running = running

    def is_running(self) -> bool:
        return self.running


class BackupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = ConfigStore(self.root)
        self.qemu = QemuManager(self.root, self.store)
        self.provisioner = FakeProvisioner()
        self.manager = VMBackupManager(self.root, self.store, self.qemu, provisioner=self.provisioner)
        self.disk = self.root / "vm" / "macOS.qcow2"
        self.disk.parent.mkdir(parents=True)
        self.old_bytes = b"QFI\xfb" + b"old-disk-data" * 10
        self.disk.write_bytes(self.old_bytes)
        self.store.update({"runtime": {"qemu": {"disk_image": str(self.disk), "disk_format": "qcow2"}}})

    def tearDown(self):
        self._tmp.cleanup()

    def test_create_list_and_remove_backup(self):
        self.assertEqual(self.manager.list(), [])
        backup = self.manager.create("Before update")
        self.assertEqual(backup["label"], "Before update")
        self.assertFalse(backup["automatic"])
        self.assertEqual(backup["disk_format"], "qcow2")
        self.assertEqual(backup["bytes"], len(self.old_bytes))
        self.assertRegex(backup["id"], r"^[0-9]{8}-[0-9]{6}-[a-f0-9]{6}$")
        folder = self.manager.backups_dir / backup["id"]
        self.assertEqual((folder / "disk.qcow2").read_bytes(), self.old_bytes)
        self.assertEqual(json.loads((folder / "meta.json").read_text())["id"], backup["id"])

        listed = self.manager.list()
        self.assertEqual([item["id"] for item in listed], [backup["id"]])
        self.assertEqual(self.manager.total_bytes(), len(self.old_bytes))
        self.assertEqual(self.manager.remove(backup["id"])["id"], backup["id"])
        self.assertFalse(folder.exists())
        self.assertEqual(self.manager.list(), [])

    def test_label_validation_and_default(self):
        for label in ("x" * 81, 123, "line\nbreak", ["bad"]):
            with self.subTest(label=label):
                with self.assertRaises(BackupError) as ctx:
                    self.manager.create(label)
                self.assertEqual(ctx.exception.code, "invalid_backup_label")
                self.assertEqual(ctx.exception.status, 400)
        backup = self.manager.create("")
        self.assertTrue(backup["label"].startswith("Backup "))
        default = self.manager.create(None)
        self.assertTrue(default["label"].startswith("Backup "))

    def test_restore_replaces_disk_and_keeps_safety_backup(self):
        original = self.manager.create("Original macOS")
        new_bytes = b"QFI\xfb" + b"new-disk-data" * 12
        self.disk.write_bytes(new_bytes)

        result = self.manager.restore(original["id"])
        self.assertEqual(result["restored"]["id"], original["id"])
        self.assertEqual(self.disk.read_bytes(), self.old_bytes)
        safety = result["safety_backup"]
        self.assertIsNotNone(safety)
        self.assertTrue(safety["automatic"])
        self.assertIn("Before restore", safety["label"])
        safety_disk = self.manager.backups_dir / safety["id"] / "disk.qcow2"
        self.assertEqual(safety_disk.read_bytes(), new_bytes)
        ids = {item["id"] for item in self.manager.list()}
        self.assertEqual(ids, {original["id"], safety["id"]})

    def test_restore_boots_rejects_running_vm_and_setup(self):
        backup = self.manager.create("Safe point")
        with mock.patch.object(self.qemu, "status", return_value={"running": True}):
            with self.assertRaises(BackupError) as ctx:
                self.manager.create("Blocked")
            self.assertEqual(ctx.exception.code, "vm_running")
            self.assertEqual(ctx.exception.status, 409)
            with self.assertRaises(BackupError) as ctx:
                self.manager.restore(backup["id"])
            self.assertEqual(ctx.exception.code, "vm_running")
        self.provisioner.running = True
        with self.assertRaises(BackupError) as ctx:
            self.manager.create("Blocked")
        self.assertEqual(ctx.exception.code, "vm_setup_busy")
        with self.assertRaises(BackupError) as ctx:
            self.manager.restore(backup["id"])
        self.assertEqual(ctx.exception.code, "vm_setup_busy")

    def test_restore_rejects_disk_format_mismatch(self):
        backup = self.manager.create("Qcow2 backup")
        self.store.update({"runtime": {"qemu": {"disk_format": "raw"}}})
        self.disk.write_bytes(b"new bytes")
        with self.assertRaises(BackupError) as ctx:
            self.manager.restore(backup["id"])
        self.assertEqual(ctx.exception.code, "disk_format_mismatch")
        self.assertEqual(self.disk.read_bytes(), b"new bytes")
        self.assertEqual(len(self.manager.list()), 1)

    def test_missing_disk_invalid_ids_and_corrupt_backup(self):
        bad = self.manager.backups_dir / "20260101-000000-abcdef"
        bad.mkdir(parents=True)
        (bad / "meta.json").write_text(json.dumps({"id": "20260101-000000-abcdef"}))
        self.assertEqual(self.manager.list(), [])

        for bad_id in ("../escape", "nope", "20260101-000000-abcdef"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(BackupError) as ctx:
                    self.manager.restore(bad_id)
                self.assertEqual(ctx.exception.status, 404)
                with self.assertRaises(BackupError) as ctx:
                    self.manager.remove(bad_id)
                self.assertEqual(ctx.exception.status, 404)

        self.disk.unlink()
        with self.assertRaises(BackupError) as ctx:
            self.manager.create("No disk")
        self.assertEqual(ctx.exception.code, "disk_missing")
        self.assertEqual(ctx.exception.status, 409)

    def test_backup_without_configured_disk(self):
        self.store.update({"runtime": {"qemu": {"disk_image": ""}}})
        with self.assertRaises(BackupError) as ctx:
            self.manager.create("No path")
        self.assertEqual(ctx.exception.code, "disk_missing")

    def test_cleanup_stale_staging_and_restore_temp(self):
        self.assertEqual(self.manager.list(), [])
        stale_backup = self.manager.backups_dir / ".tmp-20260101-000000-abcdef"
        stale_backup.mkdir(parents=True)
        (stale_backup / "disk.qcow2").write_bytes(b"partial copy")
        restore_temp = self.disk.with_name(self.disk.name + ".restore")
        restore_temp.write_bytes(b"partial restore")
        self.manager.cleanup_stale()
        self.assertFalse(stale_backup.exists())
        self.assertFalse(restore_temp.exists())

        stale_backup.mkdir(parents=True)
        restore_temp.write_bytes(b"partial restore")
        backup = self.manager.create("After cleanup")
        self.assertEqual(backup["label"], "After cleanup")
        self.assertFalse(stale_backup.exists())
        self.assertFalse(restore_temp.exists())

    def test_shared_gate_blocks_backup_and_vm_start(self):
        gate = OperationGate()
        manager = VMBackupManager(self.root, self.store, self.qemu, provisioner=self.provisioner, gate=gate)
        runtime = RuntimeManager(self.store, Library(self.root), self.qemu, self.root, provisioner=self.provisioner, gate=gate)
        self.assertTrue(gate.acquire("restore"))
        try:
            with self.assertRaises(BackupError) as ctx:
                manager.create("Blocked")
            self.assertEqual(ctx.exception.code, "backup_busy")
            with mock.patch.object(self.qemu, "start", side_effect=AssertionError("must not start QEMU during a restore")):
                with self.assertRaises(AppError) as ctx:
                    runtime.start_vm()
            self.assertEqual(ctx.exception.code, "vm_busy")
            self.assertEqual(ctx.exception.status, 409)
        finally:
            gate.release("restore")
        self.assertIsNone(gate.owner())
        backup = manager.create("After release")
        self.assertEqual(backup["label"], "After release")

    def test_list_does_not_wait_for_slow_backup(self):
        existing = self.manager.create("Existing")
        started = threading.Event()
        release = threading.Event()
        original_copy = VMBackupManager._copy_disk

        def slow_copy(source, destination):
            started.set()
            if not release.wait(5):
                raise OSError("timed out")
            original_copy(source, destination)

        result = {}
        errors = []

        def run_create():
            try:
                result["backup"] = self.manager.create("Slow copy")
            except Exception as exc:  # pragma: no cover - test failure detail
                errors.append(exc)

        with mock.patch.object(VMBackupManager, "_copy_disk", staticmethod(slow_copy)):
            thread = threading.Thread(target=run_create)
            thread.start()
            self.assertTrue(started.wait(5))
            self.assertEqual([item["label"] for item in self.manager.list()], ["Existing"])
            with self.assertRaises(BackupError) as ctx:
                self.manager.remove(existing["id"])
            self.assertEqual(ctx.exception.code, "backup_busy")
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual({item["label"] for item in self.manager.list()}, {"Existing", "Slow copy"})


class SshKeyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _fake_keygen(created_files: list):
        def fake_run(args, **kwargs):
            index = args.index("-f")
            private = Path(args[index + 1])
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_text("PRIVATE KEY", encoding="utf-8")
            public = private.with_name(private.name + ".pub")
            public.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey MacRunner\n", encoding="utf-8")
            created_files.append(list(args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return fake_run

    def test_ensure_creates_then_reuses_key(self):
        calls = []
        with mock.patch.object(sshkey, "find_ssh_tool", return_value="/fake/ssh-keygen"), mock.patch.object(
            sshkey.subprocess, "run", side_effect=self._fake_keygen(calls)
        ):
            first = sshkey.ensure_ssh_key(self.root)
            second = sshkey.ensure_ssh_key(self.root)
            status = sshkey.inspect_ssh_key(self.root)
        self.assertTrue(first["exists"])
        self.assertTrue(first["created"])
        self.assertEqual(first["public_key"], "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey MacRunner")
        self.assertFalse(second["created"])
        self.assertEqual(second["key_path"], first["key_path"])
        self.assertTrue(Path(first["key_path"]).is_file())
        self.assertEqual(len(calls), 1)
        self.assertIn("-t", calls[0])
        self.assertIn("ed25519", calls[0])
        self.assertTrue(status["exists"])
        self.assertEqual(status["public_key"], first["public_key"])

    def test_existing_private_key_without_public_file_is_recovered(self):
        private = sshkey.managed_key_path(self.root)
        private.parent.mkdir(parents=True)
        private.write_text("PRIVATE", encoding="utf-8")
        with mock.patch.object(sshkey, "find_ssh_tool", return_value="/fake/ssh-keygen"), mock.patch.object(
            sshkey.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRecovered\n", stderr=""),
        ) as run:
            status = sshkey.inspect_ssh_key(self.root)
        self.assertTrue(status["exists"])
        self.assertEqual(status["public_key"], "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRecovered")
        args = run.call_args.args[0]
        self.assertEqual(args[1:4], ["-y", "-f", str(private)])

    def test_missing_keygen_and_failed_keygen_cleanup(self):
        with mock.patch.object(sshkey, "find_ssh_tool", return_value=None):
            with self.assertRaises(sshkey.SshKeyError) as ctx:
                sshkey.ensure_ssh_key(self.root)
        self.assertEqual(ctx.exception.code, "ssh_keygen_missing")
        self.assertIn("OpenSSH", ctx.exception.message)

        def failing_run(args, **kwargs):
            private = Path(args[args.index("-f") + 1])
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_text("partial", encoding="utf-8")
            private.with_name(private.name + ".pub").write_text("partial", encoding="utf-8")
            return SimpleNamespace(returncode=1, stdout="", stderr="ssh-keygen failed")

        with mock.patch.object(sshkey, "find_ssh_tool", return_value="/fake/ssh-keygen"), mock.patch.object(
            sshkey.subprocess, "run", side_effect=failing_run
        ):
            with self.assertRaises(sshkey.SshKeyError) as ctx:
                sshkey.ensure_ssh_key(self.root)
        self.assertEqual(ctx.exception.code, "ssh_key_failed")
        private = sshkey.managed_key_path(self.root)
        self.assertFalse(private.exists())
        self.assertFalse(private.with_name(private.name + ".pub").exists())

    def test_concurrent_ensure_creates_one_key_and_keeps_it(self):
        calls = []
        calls_lock = threading.Lock()

        def slow_run(args, **kwargs):
            with calls_lock:
                calls.append(list(args))
            time.sleep(0.1)
            private = Path(args[args.index("-f") + 1])
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_text("PRIVATE KEY", encoding="utf-8")
            private.with_name(private.name + ".pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIConcurrent MacRunner\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        results = []
        errors = []

        def worker():
            try:
                results.append(sshkey.ensure_ssh_key(self.root))
            except Exception as exc:  # pragma: no cover - test failure detail
                errors.append(exc)

        with mock.patch.object(sshkey, "find_ssh_tool", return_value="/fake/ssh-keygen"), mock.patch.object(
            sshkey.subprocess, "run", side_effect=slow_run
        ):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(item["created"] for item in results), [False, True])
        private = sshkey.managed_key_path(self.root)
        self.assertTrue(private.is_file())
        self.assertTrue(private.with_name(private.name + ".pub").is_file())

    def test_keygen_timeout_cleans_temp_files_and_keeps_targets_absent(self):
        def timeout_run(args, **kwargs):
            private = Path(args[args.index("-f") + 1])
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_text("partial", encoding="utf-8")
            private.with_name(private.name + ".pub").write_text("partial", encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd=args, timeout=30)

        with mock.patch.object(sshkey, "find_ssh_tool", return_value="/fake/ssh-keygen"), mock.patch.object(
            sshkey.subprocess, "run", side_effect=timeout_run
        ):
            with self.assertRaises(sshkey.SshKeyError) as ctx:
                sshkey.ensure_ssh_key(self.root)
        self.assertEqual(ctx.exception.code, "ssh_key_failed")
        private = sshkey.managed_key_path(self.root)
        self.assertFalse(private.exists())
        self.assertFalse(private.with_name(private.name + ".pub").exists())
        ssh_dir = private.parent
        self.assertEqual(list(ssh_dir.glob(".keygen-*")) if ssh_dir.is_dir() else [], [])

    def test_corrupt_existing_key_is_not_deleted(self):
        private = sshkey.managed_key_path(self.root)
        private.parent.mkdir(parents=True)
        private.write_text("PRIVATE", encoding="utf-8")
        public = private.with_name(private.name + ".pub")
        public.write_text("not a public key\n", encoding="utf-8")
        with self.assertRaises(sshkey.SshKeyError) as ctx:
            sshkey.ensure_ssh_key(self.root)
        self.assertEqual(ctx.exception.code, "ssh_key_error")
        self.assertTrue(private.is_file())
        self.assertEqual(public.read_text(), "not a public key\n")

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is not installed")
    def test_real_ssh_keygen_creates_valid_key(self):
        result = sshkey.ensure_ssh_key(self.root)
        self.assertTrue(result["created"])
        self.assertTrue(result["public_key"].startswith("ssh-ed25519 "))
        self.assertTrue(Path(result["key_path"]).is_file())
        status = sshkey.inspect_ssh_key(self.root)
        self.assertEqual(status["public_key"], result["public_key"])


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = ConfigStore(self.root)
        self.prov = VmProvisioner(self.root, self.store)

    def tearDown(self):
        self.prov.cancel()
        self.prov.wait(5)
        self._tmp.cleanup()

    @contextmanager
    def _env(self, **patches):
        values = {
            "disk_free_bytes": 20 * 1024**3,
            "total_memory_bytes": 16 * 1024**3,
            "cpu_count": 8,
            "find_7zip": "/usr/bin/7z",
            "is_windows": False,
        }
        values.update(patches)
        with mock.patch.object(provision, "disk_free_bytes", return_value=values["disk_free_bytes"]), mock.patch.object(
            provision, "total_memory_bytes", return_value=values["total_memory_bytes"]
        ), mock.patch.object(provision.os, "cpu_count", return_value=values["cpu_count"]), mock.patch.object(
            provision, "find_7zip", return_value=values["find_7zip"]
        ), mock.patch.object(provision, "is_windows", return_value=values["is_windows"]):
            yield

    def test_preflight_check_ids_and_ok_state(self):
        self.store.update({"runtime": {"qemu": {"accelerator": "tcg", "memory_mb": 8192, "cpu_cores": 4}}})
        with self._env():
            preflight = self.prov.status()["preflight"]
            self.assertEqual(self.prov.status()["preflight"], preflight)
        self.assertTrue(preflight["ok"])
        self.assertEqual(preflight["blockers"], 0)
        self.assertEqual(preflight["warnings"], 0)
        self.assertEqual([item["id"] for item in preflight["checks"]], ["disk_space", "memory", "cpu", "accelerator", "sevenzip"])
        self.assertTrue(all(item["status"] == "ok" for item in preflight["checks"]))

    def test_low_disk_blocks_setup_before_it_starts(self):
        with self._env(disk_free_bytes=256 * 1024**2):
            preflight = self.prov.status()["preflight"]
            self.assertFalse(preflight["ok"])
            self.assertEqual(preflight["blockers"], 1)
            disk = next(item for item in preflight["checks"] if item["id"] == "disk_space")
            self.assertEqual(disk["status"], "fail")
            self.assertIn("Free at least 6 GB", disk["fix"])
            with self.assertRaises(VmProvisionError) as ctx:
                self.prov.start("sonoma", 80, False)
            self.assertEqual(ctx.exception.code, "preflight_failed")
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("Free at least 6 GB", ctx.exception.message)
            self.assertEqual(self.prov.status()["status"], "idle")

    def test_low_disk_warning_and_resource_warnings(self):
        gb = 1024**3
        self.store.update({"runtime": {"qemu": {"memory_mb": 8192, "cpu_cores": 4}}})
        with self._env(
            disk_free_bytes=4 * gb,
            total_memory_bytes=8 * gb,
            cpu_count=4,
            find_7zip=None,
            is_windows=False,
        ):
            preflight = self.prov.status()["preflight"]
        checks = {item["id"]: item for item in preflight["checks"]}
        for check_id in ("disk_space", "memory", "cpu", "accelerator", "sevenzip"):
            self.assertEqual(checks[check_id]["status"], "warn", check_id)
        self.assertTrue(preflight["ok"])
        self.assertEqual(preflight["blockers"], 0)
        self.assertEqual(preflight["warnings"], 5)

    def test_one_core_vm_on_two_core_pc_is_not_a_cpu_warning(self):
        self.store.update({"runtime": {"qemu": {"accelerator": "tcg", "memory_mb": 2048, "cpu_cores": 1}}})
        with self._env(cpu_count=2, total_memory_bytes=16 * 1024**3):
            preflight = self.prov.status()["preflight"]
        cpu = next(item for item in preflight["checks"] if item["id"] == "cpu")
        self.assertEqual(cpu["status"], "ok")
        self.assertNotIn("Lower CPU cores", cpu["fix"])

    def test_gate_blocks_setup_while_backup_or_restore_runs(self):
        gate = OperationGate()
        self.assertTrue(gate.acquire("backup"))
        try:
            with self._env():
                prov = VmProvisioner(self.root, self.store, gate=gate)
                with self.assertRaises(VmProvisionError) as ctx:
                    prov.start("sonoma", 80, False)
                self.assertEqual(ctx.exception.code, "vm_busy")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(prov.status()["status"], "idle")
        finally:
            gate.release("backup")
        self.assertIsNone(gate.owner())

    def test_missing_7zip_is_checked_before_qemu_resolution_or_download(self):
        with mock.patch.object(provision, "find_7zip", return_value=None), mock.patch.object(
            provision, "resolve_qemu_release", side_effect=AssertionError("must not resolve QEMU before the 7-Zip check")
        ), mock.patch.object(VmProvisioner, "_download_file", side_effect=AssertionError("must not download before the 7-Zip check")):
            with self.assertRaises(VmProvisionError) as ctx:
                self.prov._ensure_qemu(True)
        self.assertEqual(ctx.exception.code, "sevenzip_missing")
        self.assertIn("7-Zip", ctx.exception.message)


class CliParserTests(unittest.TestCase):
    def test_new_commands_parse(self):
        parser = build_parser()
        args = parser.parse_args(["vm", "backup", "list", "--json"])
        self.assertEqual((args.vm_command, args.backup_command, args.json), ("backup", "list", True))
        args = parser.parse_args(["vm", "backup", "create", "--label", "Before update"])
        self.assertEqual((args.vm_command, args.backup_command, args.label), ("backup", "create", "Before update"))
        args = parser.parse_args(["vm", "backup", "restore", "20260101-000000-abcdef"])
        self.assertEqual((args.backup_command, args.id), ("restore", "20260101-000000-abcdef"))
        args = parser.parse_args(["vm", "backup", "remove", "20260101-000000-abcdef"])
        self.assertEqual((args.backup_command, args.id), ("remove", "20260101-000000-abcdef"))
        args = parser.parse_args(["runtime", "ssh-key", "--json"])
        self.assertEqual((args.runtime_command, args.json), ("ssh-key", True))
        args = parser.parse_args(["diagnostics"])
        self.assertEqual(args.func.__name__, "cmd_diagnostics")


if __name__ == "__main__":
    unittest.main()
