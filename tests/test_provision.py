"""Tests for the one-click local macOS VM provisioner."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from macrunner import provision
from macrunner.config import DEFAULT_CPU_MODEL, ConfigStore
from macrunner.macrecovery import RecoveryError
from macrunner.opencore import OPENCORE_MEMBERS, OPENCORE_SAMPLE_MEMBER, OVMF_VARS_SIZE
from macrunner.qemu import QemuManager
from macrunner.provision import (
    DEFAULT_DISK_GB,
    DEFAULT_MACOS_VERSION,
    DEFAULT_OSK,
    MACOS_VERSIONS,
    MAX_DISK_GB,
    MIN_DISK_GB,
    QEMU_FALLBACK,
    QEMU_INDEX_URL,
    SetupCanceled,
    VmProvisioner,
    VmProvisionError,
    _fresh_steps,
    find_qemu_img,
    resolve_qemu_release,
)

FIXTURE = Path(__file__).with_name("fixtures") / "Sample-1.0.8.plist"


def zip_bytes(entries: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def artifact_bytes() -> dict:
    opencore_entries = {member: b"member:" + target.encode("ascii") for member, target in OPENCORE_MEMBERS.items()}
    opencore_entries[OPENCORE_SAMPLE_MEMBER] = FIXTURE.read_bytes()
    return {
        "OpenCore-1.0.8-RELEASE.zip": zip_bytes(opencore_entries),
        "Lilu-1.7.2-RELEASE.zip": zip_bytes(
            {
                "Lilu.kext/Contents/Info.plist": b"<plist><dict/></plist>",
                "Lilu.kext/Contents/MacOS/Lilu": b"LILU" * 500,
            }
        ),
        "VirtualSMC-1.3.8-RELEASE.zip": zip_bytes(
            {
                "Kexts/VirtualSMC.kext/Contents/Info.plist": b"<plist><dict/></plist>",
                "Kexts/VirtualSMC.kext/Contents/MacOS/VirtualSMC": b"SMC" * 500,
            }
        ),
        "WhateverGreen-1.7.1-RELEASE.zip": zip_bytes(
            {
                "WhateverGreen.kext/Contents/Info.plist": b"<plist><dict/></plist>",
                "WhateverGreen.kext/Contents/MacOS/WhateverGreen": b"WEG" * 500,
            }
        ),
    }


class PayloadHandler(BaseHTTPRequestHandler):
    payloads: dict = {}
    requests: list = []
    lock = threading.Lock()

    def log_message(self, *args):
        return

    def do_GET(self):
        key = self.path.split("?", 1)[0].lstrip("/")
        range_header = self.headers.get("Range")
        with self.lock:
            self.requests.append((key, range_header))
        if key not in self.payloads:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = self.payloads[key]
        if range_header and range_header.startswith("bytes=") and not key.startswith("norange"):
            start = int(range_header[len("bytes=") :].split("-", 1)[0])
            if start >= len(body):
                self.send_response(416)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            chunk = body[start:]
            self.send_response(206)
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeTextResponse:
    def __init__(self, text: str):
        self._data = text.encode("utf-8")
        self.closed = False

    def read(self):
        return self._data

    def close(self):
        self.closed = True


def make_artifact_specs(base_url: str, payloads: dict) -> tuple:
    specs = []
    for artifact in provision.ARTIFACTS:
        filename = artifact["filename"]
        specs.append(
            {
                "filename": filename,
                "url": f"{base_url}/{filename}",
                "sha256": hashlib.sha256(payloads[filename]).hexdigest(),
                "label": artifact["label"],
            }
        )
    return tuple(specs)


def install_fake_qemu(prov: VmProvisioner) -> None:
    share = prov.qemu_dir / "share"
    share.mkdir(parents=True, exist_ok=True)
    (prov.qemu_dir / provision._qemu_image_name()).write_bytes(b"fake qemu")
    (prov.qemu_dir / "qemu-img").write_bytes(b"fake qemu-img")
    (share / "edk2-x86_64-code.fd").write_bytes(b"CODE" * 16)


def make_fake_fetch(calls: list, *, fail: bool = False, fail_message: str = "Apple's recovery server is busy. Try again later."):
    def fake_fetch(destination, board_id, mlb="00000000000000000", os_type="default", *, progress=None, cancel_event=None, timeout=60.0):
        calls.append({"dest": str(destination), "board": board_id, "mlb": mlb, "os_type": os_type})
        if cancel_event is not None and cancel_event.is_set():
            raise RecoveryError("The macOS download was canceled.")
        if fail:
            raise RecoveryError(fail_message, code="recovery_failed")
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = (board_id + "-dmg").encode("ascii") * 100
        destination.write_bytes(payload)
        destination.with_suffix(".chunklist").write_bytes(b"CNKL-fake")
        if progress is not None:
            progress("chunklist", 0, 0)
            progress("image", 0, len(payload))
            progress("image", len(payload), len(payload))
        product = "696-08090" if board_id == MACOS_VERSIONS["sonoma"]["board"] else "696-28424"
        return {"product": product, "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload), "dmg": str(destination), "chunklist": str(destination.with_suffix(".chunklist"))}

    return fake_fetch


def fake_qemu_img_tool(self, cmd, *, label, timeout=600.0):
    records = getattr(self, "_test_tool_records", [])
    records.append(list(cmd))
    name = Path(cmd[0]).name
    if name in ("qemu-img", "qemu-img.exe"):
        action = cmd[1]
        if action == "convert":
            destination = Path(cmd[-1])
            with destination.open("wb") as handle:
                handle.truncate(70 * 1024 * 1024)
            return ""
        if action == "create":
            destination = Path(cmd[4])
            destination.write_bytes(b"QFI\xfb" + b"\x00" * 60)
            return ""
    raise AssertionError(f"unexpected tool call: {cmd}")


class ProvisionTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), PayloadHandler)
        cls.httpd.daemon_threads = True
        cls.http_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.http_thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.artifacts = artifact_bytes()
        PayloadHandler.payloads.update(cls.artifacts)
        cls.artifact_specs = make_artifact_specs(cls.base_url, cls.artifacts)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.http_thread.join(timeout=5)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.config_store = ConfigStore(self.data_dir)
        self.prov = VmProvisioner(self.data_dir, self.config_store)
        self.fetch_calls = []
        self.tool_records = []

    def tearDown(self):
        self.prov.cancel()
        self.prov.wait(10)
        self._tmp.cleanup()


class ConstantsAndValidationTests(unittest.TestCase):
    def test_defaults_and_versions(self):
        self.assertEqual(DEFAULT_MACOS_VERSION, "sonoma")
        self.assertEqual(DEFAULT_DISK_GB, 80)
        self.assertEqual(MIN_DISK_GB, 32)
        self.assertEqual(MAX_DISK_GB, 1024)
        self.assertEqual(DEFAULT_OSK, "ourhardworkbythesewordsguardedpleasedontsteal(c)AppleComputerInc")
        self.assertEqual(len(DEFAULT_OSK), 64)
        self.assertEqual(set(MACOS_VERSIONS), {"sonoma", "sequoia", "tahoe"})
        self.assertEqual(MACOS_VERSIONS["sonoma"]["board"], "Mac-827FAC58A8FDFA22")
        self.assertEqual(MACOS_VERSIONS["sequoia"]["board"], "Mac-7BA5B2D9E42DDD94")
        self.assertEqual(MACOS_VERSIONS["tahoe"]["board"], "Mac-CFF7D910A743CAAF")
        self.assertEqual(MACOS_VERSIONS["tahoe"]["os_type"], "latest")
        self.assertEqual(MACOS_VERSIONS["sonoma"]["os_type"], "default")
        self.assertEqual(sum(1 for item in MACOS_VERSIONS.values() if item["recommended"]), 1)
        self.assertEqual(len(QEMU_FALLBACK["sha512"]), 128)
        self.assertTrue(QEMU_FALLBACK["url"].startswith(QEMU_INDEX_URL))

    def test_validate_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            prov = VmProvisioner(Path(tmp), ConfigStore(Path(tmp)))
            self.assertEqual(prov._validate("sonoma", 80), ("sonoma", 80))
            self.assertEqual(prov._validate("tahoe", "64"), ("tahoe", 64))
            self.assertEqual(prov._validate("sequoia", 128.0), ("sequoia", 128))
            for version in ("ventura", "", "SONOMA", "latest", None):
                with self.assertRaises(VmProvisionError) as ctx:
                    prov._validate(version, 80)
                self.assertEqual(ctx.exception.code, "invalid_macos_version")
                self.assertEqual(ctx.exception.status, 400)
            for disk in (31, 1025, 0, -80, "abc", None, True, 80.5, [80]):
                with self.assertRaises(VmProvisionError) as ctx:
                    prov._validate("sonoma", disk)
                self.assertEqual(ctx.exception.code, "invalid_disk_size")
                self.assertEqual(ctx.exception.status, 400)

    def test_find_qemu_img(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "qemu-system-x86_64.exe"
            exe.write_bytes(b"MZ")
            with mock.patch("macrunner.provision.shutil.which", return_value=None):
                self.assertIsNone(find_qemu_img(exe))
                (root / "qemu-img").write_bytes(b"x")
                self.assertEqual(find_qemu_img(exe), str(root / "qemu-img"))
                (root / "qemu-img.exe").write_bytes(b"MZ")
                self.assertEqual(find_qemu_img(exe), str(root / "qemu-img.exe"))

    def test_interrupted_state_becomes_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ConfigStore(root)
            prov = VmProvisioner(root, store)
            state = {
                "status": "running",
                "macos_version": "tahoe",
                "macos_label": "macOS Tahoe (26)",
                "disk_gb": 96,
                "current_step": "qemu",
                "message": "Downloading QEMU…",
                "finished_at": None,
                "steps": _fresh_steps(),
                "logs": ["10:00:00 Starting VM setup."],
                "artifacts": {},
                "error": None,
            }
            state["steps"][0].update({"status": "active", "message": "Downloading QEMU…", "progress": {"done": 1, "total": 2, "unit": "bytes"}})
            (root / "vm").mkdir()
            (root / "vm" / "setup_state.json").write_text(json.dumps(state))
            reloaded = VmProvisioner(root, store)
            status = reloaded.status()
            self.assertEqual(status["status"], "error")
            self.assertFalse(status["running"])
            self.assertEqual(status["error"]["code"], "interrupted")
            self.assertIn("stopped before it finished", status["message"])
            self.assertEqual(status["steps"][0]["status"], "pending")
            self.assertIsNone(status["steps"][0]["progress"])
            self.assertEqual(status["logs"], ["10:00:00 Starting VM setup."])
            self.assertEqual(status["macos_version"], "tahoe")
            self.assertEqual(status["disk_gb"], 96)
            self.assertEqual(len(status["macos_versions"]), 3)
            self.assertEqual(status["default_macos_version"], "sonoma")
            self.assertEqual(status["default_disk_gb"], 80)
            self.assertEqual(status["disk_gb_range"], {"min": 32, "max": 1024})
            self.assertEqual(status["current_macos_version"], "")
            self.assertFalse(status["ready"])

    def test_inspect_detects_managed_qemu_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prov = VmProvisioner(root, ConfigStore(root))
            self.assertFalse(prov.status()["checks"]["qemu_installed"])
            install_fake_qemu(prov)
            checks = prov.status()["checks"]
            self.assertTrue(checks["qemu_installed"])
            self.assertEqual(checks["qemu_dir"], str(prov.qemu_dir))
            self.assertTrue(checks["qemu_path"].startswith(str(prov.qemu_dir)))
            self.assertFalse(checks["ready"])


class ResolveQemuTests(unittest.TestCase):
    def test_latest_release_from_index(self):
        sha = "AB" * 64
        html = '<a href="qemu-w64-setup-20261101.exe">old</a><a href="qemu-w64-setup-20261220.exe">new</a><a href="qemu-w64-setup-20261218.exe">mid</a>'
        requested = []

        def opener(request, timeout=None):
            requested.append(request.full_url)
            if request.full_url == QEMU_INDEX_URL:
                return FakeTextResponse(html)
            if request.full_url.endswith("qemu-w64-setup-20261220.exe.sha512"):
                return FakeTextResponse(sha + "  qemu-w64-setup-20261220.exe\n")
            raise AssertionError(request.full_url)

        release = resolve_qemu_release(opener)
        self.assertEqual(release["filename"], "qemu-w64-setup-20261220.exe")
        self.assertEqual(release["url"], QEMU_INDEX_URL + "qemu-w64-setup-20261220.exe")
        self.assertEqual(release["sha512"], sha.lower())
        self.assertIn("20261220", release["label"])
        self.assertEqual(requested, [QEMU_INDEX_URL, QEMU_INDEX_URL + "qemu-w64-setup-20261220.exe.sha512"])

    def test_fallbacks(self):
        def no_links(request, timeout=None):
            return FakeTextResponse("<html>maintenance</html>")

        self.assertEqual(resolve_qemu_release(no_links)["filename"], QEMU_FALLBACK["filename"])
        self.assertEqual(resolve_qemu_release(no_links)["sha512"], QEMU_FALLBACK["sha512"])

        def bad_sha(request, timeout=None):
            if request.full_url == QEMU_INDEX_URL:
                return FakeTextResponse('<a href="qemu-w64-setup-20261220.exe">new</a>')
            return FakeTextResponse("not a checksum")

        self.assertEqual(resolve_qemu_release(bad_sha), QEMU_FALLBACK)

        def offline(request, timeout=None):
            raise OSError("no network")

        self.assertEqual(resolve_qemu_release(offline), QEMU_FALLBACK)
        self.assertIsNot(resolve_qemu_release(offline), QEMU_FALLBACK)


class DownloadFileTests(ProvisionTestBase):
    def setUp(self):
        super().setUp()
        self.payload = bytes(range(256)) * 400
        self.digest = hashlib.sha256(self.payload).hexdigest()
        PayloadHandler.payloads["fresh.bin"] = self.payload
        PayloadHandler.payloads["norange.bin"] = self.payload
        PayloadHandler.payloads["wronghash.bin"] = self.payload
        with PayloadHandler.lock:
            PayloadHandler.requests.clear()

    def test_fresh_download_reuse_and_progress(self):
        destination = self.data_dir / "cache" / "fresh.bin"
        progress = []
        reused = self.prov._download_file(
            f"{self.base_url}/fresh.bin",
            destination,
            label="Test package",
            sha256=self.digest,
            progress=lambda done, total: progress.append((done, total)),
        )
        self.assertFalse(reused)
        self.assertEqual(destination.read_bytes(), self.payload)
        self.assertFalse(destination.with_name(destination.name + ".part").exists())
        self.assertEqual(progress[-1], (len(self.payload), len(self.payload)))
        self.assertEqual(progress[0], (0, len(self.payload)))
        self.assertEqual(len(PayloadHandler.requests), 1)
        self.assertIsNone(PayloadHandler.requests[0][1])

        with PayloadHandler.lock:
            PayloadHandler.requests.clear()
        progress.clear()
        reused = self.prov._download_file(
            f"{self.base_url}/fresh.bin",
            destination,
            label="Test package",
            sha256=self.digest,
            progress=lambda done, total: progress.append((done, total)),
        )
        self.assertTrue(reused)
        self.assertEqual(PayloadHandler.requests, [])
        self.assertEqual(progress, [])

    def test_resume_partial_download_with_range(self):
        destination = self.data_dir / "cache" / "resume.bin"
        PayloadHandler.payloads["resume.bin"] = self.payload
        destination.parent.mkdir(parents=True, exist_ok=True)
        part = destination.with_name(destination.name + ".part")
        part.write_bytes(self.payload[:1000])
        with PayloadHandler.lock:
            PayloadHandler.requests.clear()
        reused = self.prov._download_file(f"{self.base_url}/resume.bin", destination, label="Test package", sha256=self.digest)
        self.assertFalse(reused)
        self.assertEqual(destination.read_bytes(), self.payload)
        self.assertFalse(part.exists())
        self.assertEqual(PayloadHandler.requests, [("resume.bin", "bytes=1000-")])

    def test_corrupt_partial_is_replaced_when_server_ignores_range(self):
        destination = self.data_dir / "cache" / "restart.bin"
        PayloadHandler.payloads["norange-restart.bin"] = self.payload
        destination.parent.mkdir(parents=True, exist_ok=True)
        part = destination.with_name(destination.name + ".part")
        part.write_bytes(b"garbage" * 50)
        self.prov._download_file(f"{self.base_url}/norange-restart.bin", destination, label="Test package", sha256=self.digest)
        self.assertEqual(destination.read_bytes(), self.payload)
        self.assertFalse(part.exists())

    def test_checksum_mismatch_removes_download(self):
        destination = self.data_dir / "cache" / "wrong.bin"
        with self.assertRaises(VmProvisionError) as ctx:
            self.prov._download_file(f"{self.base_url}/wronghash.bin", destination, label="Broken package", sha256="0" * 64)
        self.assertIn("integrity check", ctx.exception.message)
        self.assertFalse(destination.exists())
        self.assertFalse(destination.with_name(destination.name + ".part").exists())

    def test_http_error_and_cancel(self):
        destination = self.data_dir / "cache" / "missing.bin"
        with self.assertRaises(VmProvisionError) as ctx:
            self.prov._download_file(f"{self.base_url}/does-not-exist.bin", destination, label="Missing package", sha256=self.digest)
        self.assertIn("HTTP 404", ctx.exception.message)
        self.assertFalse(destination.exists())

        self.prov._cancel.set()
        with self.assertRaises(SetupCanceled):
            self.prov._download_file(f"{self.base_url}/fresh.bin", destination, label="Canceled package", sha256=self.digest)
        self.assertFalse(destination.exists())


class ToolRunnerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.prov = VmProvisioner(self.root, ConfigStore(self.root))

    def tearDown(self):
        self._tmp.cleanup()

    def test_success_output_and_failure(self):
        self.assertEqual(self.prov._run_tool([sys.executable, "-c", "print('hello')"], label="Test tool"), "hello\n")
        with self.assertRaises(VmProvisionError) as ctx:
            self.prov._run_tool([sys.executable, "-c", "import sys; print('boom'); sys.exit(3)"], label="Test tool failed")
        self.assertEqual(ctx.exception.code, "tool_failed")
        self.assertIn("Test tool failed", ctx.exception.message)
        self.assertIn("boom", ctx.exception.message)
        self.assertEqual(ctx.exception.detail, "boom")

    def test_missing_program_and_timeout(self):
        with self.assertRaises(VmProvisionError) as ctx:
            self.prov._run_tool([str(self.root / "does-not-exist")], label="Missing program")
        self.assertEqual(ctx.exception.code, "tool_missing")
        self.assertIn("Missing program", ctx.exception.message)
        start = time.monotonic()
        with self.assertRaises(VmProvisionError) as ctx:
            self.prov._run_tool([sys.executable, "-c", "import time; time.sleep(10)"], label="Slow tool", timeout=0.4)
        self.assertEqual(ctx.exception.code, "tool_timeout")
        self.assertLess(time.monotonic() - start, 6)

    def test_cancel_kills_running_tool(self):
        outcome = {}

        def run():
            try:
                self.prov._run_tool([sys.executable, "-c", "import time; time.sleep(15)"], label="Cancelable tool")
            except BaseException as exc:  # noqa: BLE001 - captured for assertion
                outcome["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.5)
        self.prov._cancel.set()
        thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome.get("error"), SetupCanceled)


class QemuStepTests(ProvisionTestBase):
    def _prepare_qemu_package(self, prov: VmProvisioner, *, valid: bool = True) -> dict:
        entries = {"readme.txt": b"nothing useful"}
        if valid:
            entries = {
                provision._qemu_image_name(): b"new qemu",
                "qemu-img": b"new qemu-img",
                "share/edk2-x86_64-code.fd": b"NEWCODE" * 8,
                "extra/unused.txt": b"unused",
            }
        package = zip_bytes(entries)
        filename = "qemu-w64-setup-20261220.exe"
        prov.cache_dir.mkdir(parents=True, exist_ok=True)
        (prov.cache_dir / filename).write_bytes(package)
        return {
            "filename": filename,
            "url": f"{self.base_url}/{filename}",
            "sha512": hashlib.sha512(package).hexdigest(),
            "size": len(package),
            "label": "QEMU for Windows (test build)",
        }

    def test_existing_qemu_is_reused_without_network(self):
        install_fake_qemu(self.prov)
        with mock.patch.object(provision, "resolve_qemu_release", side_effect=AssertionError("must not resolve QEMU")):
            result = self.prov._ensure_qemu(False)
        self.assertIn("already prepared", result["message"])
        self.assertEqual(result["package"], "existing")
        self.assertEqual(result["qemu_dir"], str(self.prov.qemu_dir))
        self.assertEqual(result["qemu_img"], str(self.prov.qemu_dir / "qemu-img"))

    def test_detected_qemu_is_used_without_download(self):
        external = self.data_dir / "ProgramFiles" / "qemu"
        (external / "share").mkdir(parents=True)
        exe = external / provision._qemu_image_name()
        exe.write_bytes(b"external qemu")
        (external / "qemu-img").write_bytes(b"external qemu-img")
        (external / "share" / "edk2-x86_64-code.fd").write_bytes(b"CODE" * 4)

        def fake_find(value=None):
            if value and Path(value).resolve() != external.resolve():
                return None
            return str(exe)

        with mock.patch.object(provision, "find_qemu", side_effect=fake_find), mock.patch.object(
            provision, "resolve_qemu_release", side_effect=AssertionError("must not download QEMU")
        ):
            result = self.prov._ensure_qemu(False)
        self.assertEqual(result["package"], "detected")
        self.assertEqual(result["qemu_dir"], str(external))
        self.assertEqual(result["qemu_path"], str(exe))
        self.assertEqual(result["qemu_img"], str(external / "qemu-img"))
        self.assertIn("already installed", result["message"])
        self.assertFalse(self.prov.qemu_dir.exists())

    def test_force_reinstall_unpacks_new_qemu(self):
        install_fake_qemu(self.prov)
        (self.prov.qemu_dir / "old-marker.txt").write_text("old")
        release = self._prepare_qemu_package(self.prov, valid=True)

        def fake_extract(self, cmd, *, label, timeout=600.0):
            self._test_tool_records.append(list(cmd))
            if not cmd[0].endswith("7zz"):
                raise AssertionError(f"unexpected tool {cmd[0]}")
            if cmd[1:3] != ["x", "-y"]:
                raise AssertionError(f"unexpected arguments {cmd[1:3]}")
            out_dir = Path(cmd[3][2:])
            with zipfile.ZipFile(cmd[4]) as archive:
                archive.extractall(out_dir)
            return ""

        self.prov._test_tool_records = []
        with mock.patch.object(provision, "resolve_qemu_release", return_value=release), mock.patch.object(
            provision, "find_7zip", return_value="/fake/7zz"
        ), mock.patch.object(VmProvisioner, "_run_tool", fake_extract):
            result = self.prov._ensure_qemu(True)
        self.assertIn("is ready", result["message"])
        self.assertEqual(result["package"], release["filename"])
        self.assertTrue(self.prov._qemu_ready(self.prov.qemu_dir))
        self.assertEqual((self.prov.qemu_dir / provision._qemu_image_name()).read_bytes(), b"new qemu")
        self.assertEqual((self.prov.qemu_dir / "share" / "edk2-x86_64-code.fd").read_bytes(), b"NEWCODE" * 8)
        self.assertFalse((self.prov.qemu_dir / "old-marker.txt").exists())
        self.assertFalse((self.prov.tools_dir / "qemu.new").exists())
        self.assertFalse((self.prov.tools_dir / "qemu.old").exists())
        self.assertFalse((self.prov.cache_dir / release["filename"]).exists())
        self.assertEqual(len(self.prov._test_tool_records), 1)

    def test_force_extract_failure_keeps_old_qemu(self):
        install_fake_qemu(self.prov)
        (self.prov.qemu_dir / "old-marker.txt").write_text("old")
        release = self._prepare_qemu_package(self.prov, valid=False)

        def fake_extract(self, cmd, *, label, timeout=600.0):
            out_dir = Path(cmd[3][2:])
            with zipfile.ZipFile(cmd[4]) as archive:
                archive.extractall(out_dir)
            return ""

        with mock.patch.object(provision, "resolve_qemu_release", return_value=release), mock.patch.object(
            provision, "find_7zip", return_value="/fake/7zz"
        ), mock.patch.object(VmProvisioner, "_run_tool", fake_extract):
            with self.assertRaises(VmProvisionError) as ctx:
                self.prov._ensure_qemu(True)
        self.assertEqual(ctx.exception.code, "qemu_extract_failed")
        self.assertTrue(self.prov._qemu_ready(self.prov.qemu_dir))
        self.assertEqual((self.prov.qemu_dir / "old-marker.txt").read_text(), "old")
        self.assertFalse((self.prov.tools_dir / "qemu.new").exists())

    def test_missing_7zip_has_clear_error(self):
        release = self._prepare_qemu_package(self.prov, valid=True)
        with mock.patch.object(provision, "resolve_qemu_release", return_value=release), mock.patch.object(provision, "find_7zip", return_value=None):
            with self.assertRaises(VmProvisionError) as ctx:
                self.prov._ensure_qemu(True)
        self.assertEqual(ctx.exception.code, "sevenzip_missing")
        self.assertIn("7-Zip", ctx.exception.message)


class FullSetupTests(ProvisionTestBase):
    def _patch(self, fetch):
        return mock.patch.multiple(
            provision,
            ARTIFACTS=self.artifact_specs,
            fetch_recovery_image=fetch,
        )

    def _run(self, fetch, *args, **kwargs):
        with self._patch(fetch), mock.patch.object(VmProvisioner, "_run_tool", fake_qemu_img_tool):
            self.prov._test_tool_records = self.tool_records
            return self.prov.run_sync(*args, **kwargs)

    def test_full_setup_creates_everything_and_reuses_it(self):
        install_fake_qemu(self.prov)
        fetch = make_fake_fetch(self.fetch_calls)
        status = self._run(fetch, "sonoma", 80, False)
        self.assertEqual(status["status"], "done", status.get("error"))
        self.assertTrue(status["ready"])
        self.assertFalse(status["running"])
        self.assertEqual(status["current_step"], None)
        self.assertEqual([step["status"] for step in status["steps"]], ["done"] * 5)
        self.assertEqual(status["macos_label"], "macOS Sonoma (14)")
        self.assertEqual(status["disk_gb"], 80)
        self.assertIsNone(status["error"])
        checks = status["checks"]
        for key in ("qemu_installed", "opencore_exists", "disk_exists", "installer_exists", "ovmf_code_exists", "ovmf_vars_exists", "osk_configured", "ready"):
            self.assertTrue(checks[key], key)
        self.assertEqual(checks["disk_bytes"], 64)
        self.assertEqual(checks["installer_bytes"], 70 * 1024 * 1024)

        cfg = self.config_store.load()
        qemu = cfg["runtime"]["qemu"]
        self.assertEqual(cfg["runtime"]["mode"], "qemu")
        self.assertEqual(qemu["osk"], DEFAULT_OSK)
        self.assertEqual(qemu["vm_macos_version"], "sonoma")
        self.assertEqual(qemu["accelerator"], "whpx")
        self.assertEqual(qemu["disk_format"], "qcow2")
        self.assertEqual(qemu["cpu_model"], DEFAULT_CPU_MODEL)
        self.assertEqual(qemu["qemu_dir"], str(self.prov.qemu_dir))
        for key in ("disk_image", "opencore_image", "installer_image", "ovmf_code", "ovmf_vars"):
            self.assertTrue(Path(qemu[key]).is_file(), key)
        self.assertEqual(Path(qemu["disk_image"]).name, "macOS.qcow2")
        self.assertEqual(Path(qemu["installer_image"]).name, "BaseSystem.img")
        self.assertEqual(Path(qemu["opencore_image"]).name, "OpenCore.img")
        self.assertEqual(Path(qemu["opencore_image"]).stat().st_size, 34336768)
        self.assertEqual(Path(qemu["ovmf_vars"]).stat().st_size, OVMF_VARS_SIZE)
        self.assertEqual(Path(qemu["ovmf_code"]).name, "edk2-x86_64-code.fd")
        self.assertFalse((self.prov.vm_dir / "BaseSystem.dmg").exists())
        self.assertFalse((self.prov.vm_dir / "BaseSystem.chunklist").exists())
        recovery_meta = json.loads((self.prov.vm_dir / "recovery.json").read_text())
        self.assertEqual(recovery_meta["product"], "696-08090")
        self.assertTrue(recovery_meta["installer_ready"])
        self.assertEqual(recovery_meta["macos_version"], "sonoma")
        self.assertEqual(recovery_meta["label"], "macOS Sonoma (14)")
        prov_state = json.loads((self.prov.vm_dir / "setup_state.json").read_text())
        self.assertEqual(prov_state["status"], "done")
        self.assertIn("VM settings saved", prov_state["logs"][-1])
        self.assertEqual(len(self.fetch_calls), 1)
        self.assertEqual(self.fetch_calls[0]["board"], "Mac-827FAC58A8FDFA22")
        self.assertEqual(self.fetch_calls[0]["os_type"], "default")
        self.assertEqual([cmd[1] for cmd in self.tool_records], ["convert", "create"])
        self.assertEqual(self.tool_records[0][1:6], ["convert", "-f", "dmg", "-O", "raw"])
        self.assertEqual(self.tool_records[1][1:4], ["create", "-f", "qcow2"])
        self.assertEqual(self.tool_records[1][5], "80G")
        opencore_folder = self.prov.vm_dir / "OpenCore"
        self.assertTrue((opencore_folder / "EFI" / "OC" / "config.plist").is_file())
        self.assertTrue((opencore_folder / "EFI" / "OC" / "Kexts" / "Lilu.kext" / "Contents" / "MacOS" / "Lilu").is_file())
        self.assertTrue((opencore_folder / "EFI" / "OC" / "Kexts" / "VirtualSMC.kext" / "Contents" / "MacOS" / "VirtualSMC").is_file())
        self.assertTrue((opencore_folder / "EFI" / "OC" / "Kexts" / "WhateverGreen.kext" / "Contents" / "MacOS" / "WhateverGreen").is_file())
        self.assertTrue((opencore_folder / "EFI" / "OC" / "Kexts" / "AppleMCEReporterDisabler.kext" / "Contents" / "Info.plist").is_file())

        # Second run reuses every artifact and never rewrites the disk.
        disk_path = Path(qemu["disk_image"])
        disk_stat_before = disk_path.stat()
        opencore_stat_before = Path(qemu["opencore_image"]).stat()
        self.tool_records.clear()
        status = self._run(fetch, "sonoma", 80, False)
        self.assertEqual(status["status"], "done")
        self.assertTrue(status["ready"])
        self.assertEqual(len(self.fetch_calls), 1)
        self.assertEqual(self.tool_records, [])
        messages = {step["id"]: step["message"] for step in status["steps"]}
        self.assertIn("already prepared", messages["qemu"])
        self.assertIn("existing OpenCore", messages["opencore"])
        self.assertIn("existing macOS Sonoma (14) recovery image", messages["recovery"])
        self.assertIn("Existing macOS disk kept", messages["disk"])
        self.assertIn("existing Apple OSK was kept", messages["configure"])
        disk_stat_after = disk_path.stat()
        self.assertEqual(disk_stat_after.st_ino, disk_stat_before.st_ino)
        self.assertEqual(disk_stat_after.st_mtime_ns, disk_stat_before.st_mtime_ns)
        self.assertEqual(Path(qemu["opencore_image"]).stat().st_mtime_ns, opencore_stat_before.st_mtime_ns)
        self.assertEqual(self.config_store.load()["runtime"]["qemu"]["osk"], DEFAULT_OSK)

        # Switching macOS version downloads only the new recovery image.
        self.tool_records.clear()
        status = self._run(fetch, "sequoia", 80, False)
        self.assertEqual(status["status"], "done", status.get("error"))
        self.assertTrue(status["ready"])
        self.assertEqual(len(self.fetch_calls), 2)
        self.assertEqual(self.fetch_calls[1]["board"], MACOS_VERSIONS["sequoia"]["board"])
        messages = {step["id"]: step["message"] for step in status["steps"]}
        self.assertIn("already prepared", messages["qemu"])
        self.assertIn("existing OpenCore", messages["opencore"])
        self.assertIn("recovery image is ready", messages["recovery"])
        self.assertIn("Existing macOS disk kept", messages["disk"])
        self.assertEqual([cmd[1] for cmd in self.tool_records], ["convert"])
        qemu = self.config_store.load()["runtime"]["qemu"]
        self.assertEqual(qemu["vm_macos_version"], "sequoia")
        self.assertTrue(Path(qemu["installer_image"]).is_file())
        self.assertEqual(Path(qemu["installer_image"]).stat().st_size, 70 * 1024 * 1024)
        self.assertFalse((self.prov.vm_dir / "BaseSystem.dmg").exists())
        recovery_meta = json.loads((self.prov.vm_dir / "recovery.json").read_text())
        self.assertEqual(recovery_meta["macos_version"], "sequoia")
        self.assertEqual(recovery_meta["label"], "macOS Sequoia (15)")
        self.assertEqual(disk_path.stat().st_ino, disk_stat_before.st_ino)

    def test_error_then_retry_succeeds(self):
        install_fake_qemu(self.prov)
        failing = make_fake_fetch(self.fetch_calls, fail=True)
        status = self._run(failing, "sonoma", 80, False)
        self.assertEqual(status["status"], "error")
        self.assertFalse(status["ready"])
        self.assertFalse(status["running"])
        self.assertEqual(status["current_step"], None)
        self.assertEqual(status["error"]["code"], "recovery_failed")
        self.assertEqual(status["error"]["step"], "recovery")
        self.assertIn("busy", status["error"]["message"])
        self.assertEqual([step["status"] for step in status["steps"]], ["done", "done", "error", "pending", "pending"])
        self.assertIn("busy", status["steps"][2]["message"])
        self.assertEqual(self.config_store.load()["runtime"]["qemu"]["disk_image"], "")
        self.assertFalse((self.prov.vm_dir / "macOS.qcow2").exists())
        self.assertTrue((self.prov.vm_dir / "OpenCore.img").is_file())
        self.assertFalse(self.prov.is_running())
        self.assertEqual(self.config_store.load()["runtime"]["qemu"]["osk"], "")

        retry = make_fake_fetch(self.fetch_calls, fail=False)
        status = self._run(retry, "sonoma", 80, False)
        self.assertEqual(status["status"], "done", status.get("error"))
        self.assertTrue(status["ready"])
        self.assertEqual(len(self.fetch_calls), 2)
        self.assertEqual(self.config_store.load()["runtime"]["qemu"]["osk"], DEFAULT_OSK)

    def test_failed_version_switch_keeps_working_installer(self):
        install_fake_qemu(self.prov)
        fetch = make_fake_fetch(self.fetch_calls)
        status = self._run(fetch, "sonoma", 80, False)
        self.assertEqual(status["status"], "done", status.get("error"))
        image_path = self.prov.vm_dir / "BaseSystem.img"
        old_bytes = image_path.read_bytes()
        old_meta = json.loads((self.prov.vm_dir / "recovery.json").read_text())

        failing = make_fake_fetch(self.fetch_calls, fail=True)
        status = self._run(failing, "sequoia", 80, False)
        self.assertEqual(status["status"], "error")
        self.assertEqual(status["error"]["code"], "recovery_failed")
        self.assertEqual(image_path.read_bytes(), old_bytes)
        self.assertEqual(json.loads((self.prov.vm_dir / "recovery.json").read_text()), old_meta)
        self.assertFalse((self.prov.vm_dir / "recovery_pending.json").exists())
        self.assertFalse((self.prov.vm_dir / "BaseSystem.dmg").exists())
        self.assertEqual(self.config_store.load()["runtime"]["qemu"]["vm_macos_version"], "sonoma")
        # The old installer is complete, so the VM is still usable.
        self.assertTrue(status["checks"]["installer_exists"])
        self.assertTrue(status["ready"])

        retry = make_fake_fetch(self.fetch_calls)
        status = self._run(retry, "sequoia", 80, False)
        self.assertEqual(status["status"], "done", status.get("error"))
        self.assertEqual(self.config_store.load()["runtime"]["qemu"]["vm_macos_version"], "sequoia")
        meta = json.loads((self.prov.vm_dir / "recovery.json").read_text())
        self.assertEqual(meta["macos_version"], "sequoia")
        self.assertTrue(meta["installer_ready"])
        self.assertFalse((self.prov.vm_dir / "recovery_pending.json").exists())
        self.assertFalse((self.prov.vm_dir / "BaseSystem.dmg").exists())

    def test_force_keeps_disk_and_custom_osk(self):
        install_fake_qemu(self.prov)
        fetch = make_fake_fetch(self.fetch_calls)
        self._run(fetch, "sonoma", 80, False)
        custom_osk = "CUSTOM-OSK-" + "Z" * 53
        self.assertEqual(len(custom_osk), 64)
        self.config_store.update({"runtime": {"qemu": {"osk": custom_osk, "memory_mb": 12288}}})
        disk_path = self.prov.vm_dir / "macOS.qcow2"
        disk_stat = disk_path.stat()
        image_stat = (self.prov.vm_dir / "BaseSystem.img").stat()

        # Force re-downloads QEMU, OpenCore, and recovery, but keeps the disk.
        valid_release = QemuStepTests._prepare_qemu_package(self, self.prov, valid=True)

        def fake_tool(self, cmd, *, label, timeout=600.0):
            if cmd[1:3] == ["x", "-y"]:
                self._test_tool_records.append(list(cmd))
                out_dir = Path(cmd[3][2:])
                with zipfile.ZipFile(cmd[4]) as archive:
                    archive.extractall(out_dir)
                return ""
            return fake_qemu_img_tool(self, cmd, label=label, timeout=timeout)

        self.tool_records.clear()
        with self._patch(fetch), mock.patch.object(VmProvisioner, "_run_tool", fake_tool), mock.patch.object(
            provision, "resolve_qemu_release", return_value=valid_release
        ), mock.patch.object(provision, "find_7zip", return_value="/fake/7zz"):
            self.prov._test_tool_records = self.tool_records
            status = self.prov.run_sync("sonoma", 80, True)
        self.assertEqual(status["status"], "done", status.get("error"))
        self.assertTrue(status["ready"])
        self.assertEqual(len(self.fetch_calls), 2)
        self.assertEqual([cmd[1] for cmd in self.tool_records], ["x", "convert"])
        self.assertEqual(self.tool_records[0][1:3], ["x", "-y"])
        self.assertEqual(self.tool_records[1][1:4], ["convert", "-f", "dmg"])
        # Force replaces the converted installer image, never the main disk.
        image_after = (self.prov.vm_dir / "BaseSystem.img").stat()
        self.assertNotEqual((image_after.st_ino, image_after.st_mtime_ns), (image_stat.st_ino, image_stat.st_mtime_ns))
        disk_after = disk_path.stat()
        self.assertEqual(disk_after.st_ino, disk_stat.st_ino)
        self.assertEqual(disk_after.st_mtime_ns, disk_stat.st_mtime_ns)
        self.assertEqual(disk_path.read_bytes()[:4], b"QFI\xfb")
        qemu = self.config_store.load()["runtime"]["qemu"]
        self.assertEqual(qemu["osk"], custom_osk)
        self.assertEqual(qemu["memory_mb"], 12288)
        messages = {step["id"]: step["message"] for step in status["steps"]}
        self.assertIn("Existing macOS disk kept (Force did not erase it).", messages["disk"])
        self.assertIn("existing Apple OSK was kept", messages["configure"])
        self.assertEqual([step["status"] for step in status["steps"]], ["done"] * 5)


class CancelAndBusyTests(unittest.TestCase):
    def test_refuses_setup_while_vm_is_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ConfigStore(root)
            prov = VmProvisioner(root, store, qemu=QemuManager(root, store))
            with mock.patch.object(prov.qemu, "status", return_value={"running": True}):
                with self.assertRaises(VmProvisionError) as ctx:
                    prov.start("sonoma", 80, False)
            self.assertEqual(ctx.exception.code, "vm_running")
            self.assertEqual(ctx.exception.status, 409)
            self.assertFalse(prov.is_running())
            self.assertEqual(prov.status()["status"], "idle")

    def test_busy_cancel_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prov = VmProvisioner(root, ConfigStore(root))
            entered = threading.Event()
            release = threading.Event()

            def blocking_ensure_qemu(self, force):
                entered.set()
                while not release.is_set():
                    if self._cancel.wait(0.02):
                        # Give cancel() time to return its "canceling" snapshot.
                        time.sleep(0.3)
                        raise SetupCanceled()
                return {"qemu_dir": str(self.qemu_dir), "qemu_path": "", "qemu_img": "", "message": "fake"}

            with mock.patch.object(VmProvisioner, "_ensure_qemu", blocking_ensure_qemu):
                try:
                    started = prov.start("sonoma", 80, False)
                    self.assertEqual(started["status"], "running")
                    self.assertTrue(started["running"])
                    self.assertEqual(started["macos_version"], "sonoma")
                    self.assertEqual(started["macos_label"], "macOS Sonoma (14)")
                    self.assertEqual(started["disk_gb"], 80)
                    self.assertEqual(started["steps"][0]["status"], "active")
                    self.assertTrue(entered.wait(5))
                    with self.assertRaises(VmProvisionError) as ctx:
                        prov.start("tahoe", 64, False)
                    self.assertEqual(ctx.exception.code, "vm_setup_busy")
                    self.assertEqual(ctx.exception.status, 409)
                    with self.assertRaises(VmProvisionError) as ctx:
                        prov.start("tahoe", 5, False)
                    self.assertEqual(ctx.exception.code, "vm_setup_busy")

                    canceling = prov.cancel()
                    self.assertEqual(canceling["status"], "canceling")
                    self.assertTrue(canceling["running"])
                    self.assertIn("Stopping", canceling["message"])
                    prov.wait(5)
                    final = prov.status()
                    self.assertEqual(final["status"], "canceled")
                    self.assertFalse(final["running"])
                    self.assertFalse(final["ready"])
                    self.assertIsNone(final["current_step"])
                    self.assertIsNone(final["error"])
                    self.assertIn("canceled", final["message"])
                    self.assertEqual(final["steps"][0]["status"], "canceled")
                    self.assertEqual(final["steps"][0]["message"], "Canceled.")
                    self.assertEqual([step["status"] for step in final["steps"][1:]], ["pending"] * 4)
                    self.assertIn("VM setup canceled", final["logs"][-1])
                    self.assertEqual(prov.cancel()["status"], "canceled")
                    stored = json.loads((root / "vm" / "setup_state.json").read_text())
                    self.assertEqual(stored["status"], "canceled")

                    # A new run can start after a cancel.
                    entered.clear()
                    again = prov.start("sequoia", 64, False)
                    self.assertTrue(again["running"])
                    self.assertEqual(again["macos_version"], "sequoia")
                    self.assertEqual(again["disk_gb"], 64)
                    self.assertTrue(entered.wait(5))
                    prov.cancel()
                    prov.wait(5)
                    self.assertEqual(prov.status()["status"], "canceled")
                finally:
                    release.set()


if __name__ == "__main__":
    unittest.main()
