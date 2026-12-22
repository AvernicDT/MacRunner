"""HTTP API and static file tests for the MacRunner server."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from macrunner import provision
from macrunner.provision import SetupCanceled, VmProvisioner
from macrunner.server import AppContext, make_server


class ServerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.app = AppContext(self.data_dir)
        self.server = make_server("127.0.0.1", 0, app_context=self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.app.provisioner.cancel()
            self.app.provisioner.wait(10)
        finally:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(5)
            self._tmp.cleanup()

    def request(self, method, path, payload=None, raw=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            body = raw if raw is not None else (json.dumps(payload).encode("utf-8") if payload is not None else None)
            request_headers = dict(headers or {})
            if body is not None and "Content-Type" not in request_headers:
                request_headers["Content-Type"] = "application/json"
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            data = response.read()
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            return response.status, response_headers, data
        finally:
            connection.close()

    def json_request(self, method, path, payload=None, raw=None, headers=None):
        status, response_headers, data = self.request(method, path, payload, raw, headers)
        try:
            parsed = json.loads(data.decode("utf-8")) if data else None
        except ValueError:
            parsed = None
        return status, response_headers, parsed


class StaticAndBasicsTests(ServerTestBase):
    def test_health_and_static_files(self):
        status, _headers, data = self.json_request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "name": "MacRunner", "version": "1.0.0"})

        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        self.assertIn("content-security-policy", headers)
        policy = headers["content-security-policy"]
        self.assertIn("default-src 'self'", policy)
        self.assertIn("script-src 'self'", policy)
        self.assertIn("frame-ancestors *", policy)
        self.assertIn(b"MacRunner", body)
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["referrer-policy"], "no-referrer")

        status, headers, body = self.request("GET", "/static/app.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-cache")
        self.assertIn(b"vmSetup", body)
        self.assertIn(b"startVmSetupFromForm", body)

        status, headers, body = self.request("GET", "/static/styles.css")
        self.assertEqual(status, 200)
        self.assertIn(b".setup-steps", body)

    def test_static_traversal_and_missing_routes(self):
        for path in (
            "/static/../server.py",
            "/static/%2e%2e/server.py",
            "/static/..%2fserver.py",
            "/static/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
            "/static/nope.js",
            "/nope.html",
        ):
            with self.subTest(path=path):
                status, _headers, data = self.json_request("GET", path)
                self.assertEqual(status, 404)
                self.assertEqual(data["error"]["code"], "not_found")
        status, _headers, data = self.json_request("GET", "/api/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "not_found")
        status, _headers, data = self.json_request("DELETE", "/api/health")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "not_found")
        status, _headers, data = self.json_request("POST", "/api/unknown", {"a": 1})
        self.assertEqual(status, 404)

    def test_bad_json_and_unknown_app(self):
        status, _headers, data = self.json_request("POST", "/api/install/begin", raw=b"{broken", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertIn("error", data)
        status, _headers, data = self.json_request("POST", "/api/apps/aaaaaaaaaaaa/launch")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "app_not_found")

    def test_websocket_requires_upgrade_and_display(self):
        status, _headers, data = self.json_request("GET", "/ws/vnc")
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "bad_websocket")
        status, _headers, data = self.json_request(
            "GET",
            "/ws/vnc",
            headers={
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                "Sec-WebSocket-Version": "13",
            },
        )
        self.assertEqual(status, 503)
        self.assertEqual(data["error"]["code"], "display_unavailable")
        self.assertIn("screen", data["error"]["message"].lower())


class OriginProtectionTests(ServerTestBase):
    def test_cross_origin_writes_are_refused(self):
        evil = {"Origin": "https://evil.example"}
        status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup/cancel", {}, headers=evil)
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request("POST", "/api/runtime/qemu/stop", headers=evil)
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request(
            "POST",
            "/api/runtime/vm/setup/cancel",
            raw=b"{}",
            headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request("PUT", "/api/settings", {"runtime": {}}, headers=evil)
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request("DELETE", "/api/apps/aaaaaaaaaaaa", headers=evil)
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request("POST", "/api/runtime/qemu/stop", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request("POST", "/api/runtime/qemu/stop", headers={"Origin": "null"})
        self.assertEqual(status, 403)
        status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "idle")

    def test_same_origin_and_non_browser_writes_are_allowed(self):
        for headers in (
            {"Origin": f"http://127.0.0.1:{self.port}"},
            {"Origin": f"http://localhost:{self.port}"},
            {"Origin": "https://preview.example", "X-Forwarded-Host": "preview.example"},
            {"Origin": "https://preview.example", "Sec-Fetch-Site": "same-origin"},
            {},
        ):
            with self.subTest(headers=headers):
                status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup/cancel", {}, headers=headers)
                self.assertEqual(status, 200, data)
                self.assertTrue(data["ok"])
                self.assertEqual(data["setup"]["status"], "idle")
        status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup/cancel", {}, headers={"Origin": "http://127.0.0.1:9999"})
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request(
            "POST",
            "/api/runtime/vm/setup/cancel",
            {},
            headers={"Origin": f"http://127.0.0.1:{self.port}", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")

    def test_websocket_checks_origin(self):
        upgrade = {
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            "Sec-WebSocket-Version": "13",
        }
        status, _headers, data = self.json_request("GET", "/ws/vnc", headers={**upgrade, "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request("POST", "/ws/vnc", headers={**upgrade, "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "cross_origin_blocked")
        status, _headers, data = self.json_request("GET", "/ws/vnc", headers={**upgrade, "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 503)
        self.assertEqual(data["error"]["code"], "display_unavailable")


class SetupApiTests(ServerTestBase):
    EXPECTED_DOCTOR_IDS = {"platform", "dmg_reader", "openssh", "vm_setup", "qemu", "disk", "opencore", "ovmf", "recovery", "osk", "vm", "mac_login", "display", "library"}

    def test_overview_settings_and_doctor_for_fresh_install(self):
        status, _headers, overview = self.json_request("GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertIn("vm_setup", overview)
        runtime = overview["runtime"]
        self.assertEqual(runtime["mode"], "qemu")
        self.assertEqual(runtime["summary"], "Setup needed")
        self.assertIn("not set up yet", runtime["reason"])
        vm = runtime["vm"]
        self.assertFalse(vm["running"])
        self.assertFalse(vm["setup_ready"])
        self.assertEqual(vm["setup"]["status"], "idle")
        self.assertFalse(vm["setup"]["running"])
        self.assertFalse(vm["osk_configured"])
        self.assertFalse(vm["installer_exists"])
        vm_setup = overview["vm_setup"]
        self.assertEqual(vm_setup["status"], "idle")
        self.assertFalse(vm_setup["ready"])
        self.assertNotIn("logs", vm_setup)
        self.assertNotIn("steps", vm_setup)
        self.assertEqual([item["id"] for item in vm_setup["macos_versions"]], ["sonoma", "sequoia", "tahoe"])

        status, _headers, settings = self.json_request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings["runtime"]["qemu"]["osk"], "")
        self.assertFalse(settings["runtime"]["qemu"]["osk_configured"])
        self.assertEqual(settings["runtime"]["qemu"]["vm_macos_version"], "")
        self.assertEqual(settings["paths"]["vm_dir"], str(self.data_dir / "vm"))
        self.assertEqual(settings["vm_setup"]["status"], "idle")
        for key in ("dmg_reader", "sevenzip", "ssh", "scp", "qemu"):
            self.assertIn(key, settings["tools"])

        status, _headers, doctor = self.json_request("GET", "/api/doctor")
        self.assertEqual(status, 200)
        self.assertEqual(set(doctor["summary"]), {"fails", "warns", "ok"})
        checks = {check["id"]: check for check in doctor["checks"]}
        self.assertTrue(self.EXPECTED_DOCTOR_IDS.issubset(checks), self.EXPECTED_DOCTOR_IDS - set(checks))
        self.assertEqual(checks["vm_setup"]["status"], "warn")
        self.assertIn("Prepare macOS VM", checks["vm_setup"]["fix"])
        for check_id in ("qemu", "disk", "opencore", "ovmf", "recovery", "osk"):
            self.assertEqual(checks[check_id]["status"], "fail", check_id)
            self.assertIn("Prepare macOS VM", checks[check_id]["fix"], check_id)

        status, _headers, doctor = self.json_request("GET", "/api/doctor?refresh=1")
        self.assertEqual(status, 200)
        self.assertIn("checks", doctor)

    def test_setup_get_validation_and_idle_cancel(self):
        status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "idle")
        self.assertFalse(data["running"])
        self.assertFalse(data["ready"])
        self.assertEqual(data["default_macos_version"], "sonoma")
        self.assertEqual(data["default_disk_gb"], 80)
        self.assertEqual(data["disk_gb_range"], {"min": 32, "max": 1024})
        self.assertEqual(data["current_macos_version"], "")
        self.assertEqual([item["id"] for item in data["macos_versions"]], ["sonoma", "sequoia", "tahoe"])
        self.assertEqual([item["label"] for item in data["macos_versions"]], ["macOS Sonoma", "macOS Sequoia", "macOS Tahoe"])
        self.assertEqual(len(data["steps"]), 5)
        self.assertEqual([step["id"] for step in data["steps"]], ["qemu", "opencore", "recovery", "disk", "configure"])
        self.assertTrue(all(step["status"] == "pending" for step in data["steps"]))
        self.assertEqual(set(data["checks"]), {"qemu_installed", "qemu_path", "qemu_dir", "opencore_image", "opencore_exists", "disk_image", "disk_exists", "disk_bytes", "installer_image", "installer_exists", "installer_bytes", "ovmf_code", "ovmf_code_exists", "ovmf_vars", "ovmf_vars_exists", "osk_configured", "ready"})
        self.assertEqual(data["logs"], [])
        self.assertIsNone(data["error"])

        for body, expected_code in (
            ({"macos_version": "ventura"}, "invalid_macos_version"),
            ({"macos_version": "sonoma", "disk_gb": 5}, "invalid_disk_size"),
            ({"macos_version": "sonoma", "disk_gb": "big"}, "invalid_disk_size"),
            ({"macos_version": "sonoma", "disk_gb": 80, "force": "yes"}, "bad_request"),
            ({"macos_version": 12}, "invalid_macos_version"),
        ):
            with self.subTest(body=body):
                status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup", body)
                self.assertEqual(status, 400)
                self.assertEqual(data["error"]["code"], expected_code)
        self.assertEqual(self.app.provisioner.status()["status"], "idle")

        status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup/cancel")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["setup"]["status"], "idle")

    def test_setup_is_refused_while_vm_is_running(self):
        with mock.patch.object(self.app.qemu, "status", return_value={"running": True}):
            status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup", {"macos_version": "sonoma", "disk_gb": 80, "force": False})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "vm_running")
        self.assertIn("Stop the VM", data["error"]["message"])
        status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
        self.assertEqual(data["status"], "idle")

    def test_setup_start_busy_overview_and_cancel(self):
        entered = threading.Event()
        release = threading.Event()

        def blocking_ensure_qemu(self, force):
            entered.set()
            while not release.is_set():
                if self._cancel.wait(0.02):
                    raise SetupCanceled()
            return {"qemu_dir": str(self.qemu_dir), "qemu_path": "", "qemu_img": "", "message": "fake"}

        with mock.patch.object(VmProvisioner, "_ensure_qemu", blocking_ensure_qemu):
            try:
                status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup", {"macos_version": "tahoe", "disk_gb": 64})
                self.assertEqual(status, 202)
                self.assertTrue(data["ok"])
                setup = data["setup"]
                self.assertEqual(setup["status"], "running")
                self.assertTrue(setup["running"])
                self.assertEqual(setup["macos_version"], "tahoe")
                self.assertEqual(setup["macos_label"], "macOS Tahoe (26)")
                self.assertEqual(setup["disk_gb"], 64)
                self.assertEqual(setup["current_step"], "qemu")
                self.assertTrue(entered.wait(5))

                status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
                self.assertEqual(status, 200)
                self.assertTrue(data["running"])
                self.assertEqual(data["status"], "running")
                self.assertEqual(data["steps"][0]["status"], "active")
                self.assertEqual(data["message"], "Checking for QEMU…")
                self.assertTrue(data["macos_label"].startswith("macOS Tahoe"))
                self.assertIn("Starting VM setup for macOS Tahoe (26) with a 64 GB disk.", data["logs"][0])

                status, _headers, overview = self.json_request("GET", "/api/overview")
                self.assertEqual(status, 200)
                self.assertEqual(overview["runtime"]["summary"], "Setting up VM")
                self.assertEqual(overview["runtime"]["reason"], "Checking for QEMU…")
                self.assertTrue(overview["runtime"]["vm"]["setup"]["running"])
                self.assertEqual(overview["vm_setup"]["status"], "running")
                self.assertTrue(overview["vm_setup"]["running"])

                status, _headers, doctor = self.json_request("GET", "/api/doctor")
                checks = {check["id"]: check for check in doctor["checks"]}
                self.assertEqual(checks["vm_setup"]["status"], "info")
                self.assertEqual(checks["vm_setup"]["detail"], "Checking for QEMU…")

                # A second start while busy is refused, even with invalid options.
                for body in ({"macos_version": "sonoma"}, {"macos_version": "tahoe", "disk_gb": 5}):
                    status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup", body)
                    self.assertEqual(status, 409)
                    self.assertEqual(data["error"]["code"], "vm_setup_busy")

                status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup/cancel")
                self.assertEqual(status, 200)
                self.assertTrue(data["ok"])
                self.assertIn(data["setup"]["status"], ("canceling", "canceled"))
                self.app.provisioner.wait(5)

                status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
                self.assertEqual(data["status"], "canceled")
                self.assertFalse(data["running"])
                self.assertEqual(data["steps"][0]["status"], "canceled")
                status, _headers, overview = self.json_request("GET", "/api/overview")
                self.assertEqual(overview["runtime"]["summary"], "Setup needed")
                self.assertEqual(overview["vm_setup"]["status"], "canceled")
                self.assertFalse(overview["runtime"]["vm"]["setup"]["running"])
            finally:
                release.set()

    def test_ready_vm_overview_and_doctor(self):
        qdir = self.data_dir / "tools" / "qemu"
        (qdir / "share").mkdir(parents=True, exist_ok=True)
        (qdir / provision._qemu_image_name()).write_bytes(b"fake qemu")
        (qdir / "qemu-img").write_bytes(b"fake qemu-img")
        (qdir / "share" / "edk2-x86_64-code.fd").write_bytes(b"CODE" * 16)
        vm_dir = self.data_dir / "vm"
        vm_dir.mkdir(parents=True, exist_ok=True)
        disk = vm_dir / "macOS.qcow2"
        disk.write_bytes(b"QFI\xfb" + b"\x00" * 60)
        opencore = vm_dir / "OpenCore.img"
        opencore.write_bytes(b"\x00" * 512)
        installer = vm_dir / "BaseSystem.img"
        installer.write_bytes(b"\x00" * 1024)
        ovmf_vars = vm_dir / "OVMF_VARS.fd"
        ovmf_vars.write_bytes(b"\x00" * 64)
        osk = "READY-OSK-" + "A" * 54
        self.assertEqual(len(osk), 64)
        self.app.config_store.update(
            {
                "runtime": {
                    "mode": "qemu",
                    "qemu": {
                        "qemu_dir": str(qdir),
                        "disk_image": str(disk),
                        "opencore_image": str(opencore),
                        "installer_image": str(installer),
                        "ovmf_code": str(qdir / "share" / "edk2-x86_64-code.fd"),
                        "ovmf_vars": str(ovmf_vars),
                        "osk": osk,
                        "vm_macos_version": "sonoma",
                    },
                }
            }
        )

        status, _headers, overview = self.json_request("GET", "/api/overview")
        self.assertEqual(status, 200)
        runtime = overview["runtime"]
        self.assertEqual(runtime["summary"], "VM stopped")
        self.assertEqual(runtime["reason"], "The macOS VM is stopped.")
        vm = runtime["vm"]
        self.assertTrue(vm["setup_ready"])
        self.assertTrue(vm["osk_configured"])
        self.assertTrue(vm["installer_exists"])
        self.assertTrue(vm["ovmf_exists"])
        self.assertTrue(vm["opencore_exists"])
        self.assertFalse(vm["running"])
        self.assertEqual(vm["setup"]["status"], "idle")
        self.assertTrue(overview["vm_setup"]["ready"])
        self.assertEqual(overview["vm_setup"]["current_macos_version"], "sonoma")

        status, _headers, settings = self.json_request("GET", "/api/settings")
        self.assertNotIn(osk, json.dumps(settings))
        self.assertEqual(settings["runtime"]["qemu"]["osk"], "")
        self.assertTrue(settings["runtime"]["qemu"]["osk_configured"])
        self.assertEqual(settings["runtime"]["qemu"]["vm_macos_version"], "sonoma")

        status, _headers, data = self.json_request("GET", "/api/runtime/qemu/command")
        self.assertEqual(status, 200)
        self.assertNotIn(osk, data["command"])
        self.assertIn("osk=***", data["command"])
        self.assertIn("-machine", data["command"])
        self.assertIn("q35,accel=whpx", data["command"])

        status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
        self.assertEqual(status, 200)
        self.assertTrue(data["ready"])
        self.assertEqual(data["current_macos_version"], "sonoma")
        self.assertTrue(data["checks"]["ready"])

        status, _headers, doctor = self.json_request("GET", "/api/doctor?refresh=1")
        self.assertEqual(status, 200)
        self.assertNotIn(osk, json.dumps(doctor))
        checks = {check["id"]: check for check in doctor["checks"]}
        self.assertEqual(checks["vm_setup"]["status"], "ok")
        self.assertEqual(checks["vm_setup"]["detail"], "The local macOS VM is ready to start.")
        for check_id in ("qemu", "disk", "opencore", "ovmf", "recovery", "osk"):
            self.assertEqual(checks[check_id]["status"], "ok", check_id)
        self.assertNotEqual(checks["vm"]["status"], "ok")

    def test_settings_update_redaction_and_validation(self):
        secret = "TESTSECRET-" + "Q" * 53
        self.assertEqual(len(secret), 64)
        payload = {
            "runtime": {
                "mode": "qemu",
                "qemu": {
                    "osk": "  " + secret[:30] + "\n" + secret[30:] + "  ",
                    "vm_macos_version": "sequoia",
                    "installer_image": "vm/BaseSystem.img",
                    "cpu_cores": 8,
                },
            }
        }
        status, _headers, data = self.json_request("PUT", "/api/settings", payload)
        self.assertEqual(status, 200)
        qemu = data["runtime"]["qemu"]
        self.assertEqual(qemu["osk"], "")
        self.assertTrue(qemu["osk_configured"])
        self.assertEqual(qemu["vm_macos_version"], "sequoia")
        self.assertEqual(qemu["installer_image"], "vm/BaseSystem.img")
        self.assertEqual(qemu["cpu_cores"], 8)
        raw_settings = self.request("GET", "/api/settings")[2]
        self.assertNotIn(secret.encode(), raw_settings)
        raw_overview = self.request("GET", "/api/overview")[2]
        self.assertNotIn(secret.encode(), raw_overview)
        raw_command = self.request("GET", "/api/runtime/qemu/command")[2]
        self.assertNotIn(secret.encode(), raw_command)
        self.assertIn(b"osk=***", raw_command)
        on_disk = json.loads((self.data_dir / "config.json").read_text())
        self.assertEqual(on_disk["runtime"]["qemu"]["osk"], secret)

        status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
        self.assertEqual(data["current_macos_version"], "sequoia")

        # Empty OSK keeps the stored value; clear_osk removes it.
        status, _headers, data = self.json_request("PUT", "/api/settings", {"runtime": {"qemu": {"osk": "", "memory_mb": 12288}}})
        self.assertEqual(status, 200)
        self.assertTrue(data["runtime"]["qemu"]["osk_configured"])
        self.assertEqual(json.loads((self.data_dir / "config.json").read_text())["runtime"]["qemu"]["osk"], secret)
        self.assertEqual(data["runtime"]["qemu"]["memory_mb"], 12288)
        status, _headers, data = self.json_request("PUT", "/api/settings", {"runtime": {"qemu": {"osk": ""}}, "clear_osk": True})
        self.assertEqual(status, 200)
        self.assertFalse(data["runtime"]["qemu"]["osk_configured"])
        self.assertEqual(json.loads((self.data_dir / "config.json").read_text())["runtime"]["qemu"]["osk"], "")

        for body, expected_code in (
            ({"runtime": {"qemu": {"vm_macos_version": "ventura"}}}, "invalid_settings"),
            ({"runtime": {"qemu": {"osk": "X" * 300}}}, "invalid_settings"),
            ({"runtime": {"qemu": {"accelerator": "hax"}}}, "invalid_settings"),
            ({"runtime": {"qemu": {"ovmf_code": "/only/code.fd"}}}, "invalid_settings"),
            ({"runtime": {"qemu": {"osk": 5}}}, "invalid_settings"),
            ({"qemu": {"osk": secret}}, "invalid_settings"),
        ):
            with self.subTest(body=body):
                status, _headers, data = self.json_request("PUT", "/api/settings", body)
                self.assertEqual(status, 400)
                self.assertEqual(data["error"]["code"], expected_code)

    def test_qemu_start_reports_missing_setup(self):
        with mock.patch("macrunner.qemu.find_qemu", return_value=None):
            status, _headers, data = self.json_request("POST", "/api/runtime/qemu/start")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "qemu_missing")
        self.assertIn("Prepare macOS VM", data["error"]["message"])
        status, _headers, data = self.json_request("POST", "/api/runtime/qemu/stop")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["was_running"])


class UploadApiTests(ServerTestBase):
    def test_file_upload_flow_and_name_sanitizing(self):
        status, _headers, data = self.json_request("POST", "/api/install/begin", {"kind": "file", "filename": "..\\..\\My App.dmg"})
        self.assertEqual(status, 200)
        self.assertEqual(data["filename"], "My App.dmg")
        self.assertEqual(data["kind"], "file")
        session_id = data["session_id"]
        self.assertRegex(session_id, r"^[a-f0-9]{24}$")
        self.assertGreater(data["max_bytes"], 0)

        status, _headers, data = self.json_request(
            "PUT",
            f"/api/install/upload/{session_id}",
            raw=b"fake dmg bytes",
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "received": 14})
        stored = self.data_dir / "tmp" / "uploads" / session_id / "files" / "My App.dmg"
        self.assertEqual(stored.read_bytes(), b"fake dmg bytes")

    def test_invalid_upload_requests(self):
        for body, expected_code in (
            ({"kind": "zip", "filename": "app.zip"}, "invalid_upload"),
            ({"kind": "file", "filename": ""}, "invalid_filename"),
            ({"kind": "file", "filename": "   "}, "invalid_filename"),
        ):
            status, _headers, data = self.json_request("POST", "/api/install/begin", body)
            self.assertEqual(status, 400, body)
            self.assertEqual(data["error"]["code"], expected_code)

        status, _headers, data = self.json_request("PUT", "/api/install/upload/" + "a" * 24, raw=b"x")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "upload_not_found")
        status, _headers, data = self.json_request("PUT", "/api/install/upload/bad-id", raw=b"x")
        self.assertEqual(status, 404)

    def test_folder_upload_path_traversal_is_blocked(self):
        status, _headers, data = self.json_request("POST", "/api/install/begin", {"kind": "folder", "filename": "My.app"})
        self.assertEqual(status, 200)
        session_id = data["session_id"]
        files_dir = self.data_dir / "tmp" / "uploads" / session_id / "files"

        for bad_path in ("../evil.txt", "%2e%2e/evil.txt", "/etc/passwd", "Contents/../../evil.txt", "a%00b"):
            status, _headers, data = self.json_request(
                "PUT",
                f"/api/install/upload/{session_id}?path={bad_path}",
                raw=b"evil",
                headers={"Content-Type": "application/octet-stream"},
            )
            self.assertEqual(status, 400, bad_path)
            self.assertEqual(data["error"]["code"], "invalid_path", bad_path)
        self.assertEqual([path for path in files_dir.rglob("*") if path.is_file()], [])
        self.assertFalse((self.data_dir / "tmp" / "uploads" / "evil.txt").exists())

        status, _headers, data = self.json_request(
            "PUT",
            f"/api/install/upload/{session_id}?path=Contents/Info.plist",
            raw=b"<plist/>",
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 200)
        self.assertEqual((files_dir / "Contents" / "Info.plist").read_bytes(), b"<plist/>")


class FakeQemuLifecycleTests(ServerTestBase):
    def test_start_overview_and_stop_fake_qemu(self):
        qdir = self.data_dir / "tools" / "qemu"
        (qdir / "share").mkdir(parents=True, exist_ok=True)
        exe = qdir / provision._qemu_image_name()
        # The script keeps a QEMU-looking process name so MacRunner can
        # verify process identity the same way it does with real QEMU.
        exe.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
        exe.chmod(0o755)
        (qdir / "share" / "edk2-x86_64-code.fd").write_bytes(b"CODE" * 16)
        vm_dir = self.data_dir / "vm"
        vm_dir.mkdir(parents=True, exist_ok=True)
        disk = vm_dir / "macOS.qcow2"
        disk.write_bytes(b"QFI\xfb" + b"\x00" * 60)
        opencore = vm_dir / "OpenCore.img"
        opencore.write_bytes(b"\x00" * 512)
        installer = vm_dir / "BaseSystem.img"
        installer.write_bytes(b"\x00" * 1024)
        ovmf_vars = vm_dir / "OVMF_VARS.fd"
        ovmf_vars.write_bytes(b"\x00" * 64)
        self.app.config_store.update(
            {
                "runtime": {
                    "qemu": {
                        "qemu_dir": str(qdir),
                        "disk_image": str(disk),
                        "opencore_image": str(opencore),
                        "installer_image": str(installer),
                        "ovmf_code": str(qdir / "share" / "edk2-x86_64-code.fd"),
                        "ovmf_vars": str(ovmf_vars),
                        "osk": "LIFECYCLE-OSK-" + "B" * 50,
                    }
                }
            }
        )
        self.assertEqual(len("LIFECYCLE-OSK-" + "B" * 50), 64)

        status, _headers, data = self.json_request("POST", "/api/runtime/qemu/start")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertFalse(data["already_running"])
        self.assertTrue(data["running"])
        pid = data["pid"]
        self.assertIsInstance(pid, int)
        runtime = data["runtime"]
        self.assertTrue(runtime["vm"]["running"])
        self.assertEqual(runtime["summary"], "Mac not answering")
        self.assertEqual(runtime["vm"]["pid"], pid)

        status, _headers, overview = self.json_request("GET", "/api/overview")
        self.assertTrue(overview["runtime"]["vm"]["running"])
        self.assertEqual(overview["counts"]["apps"], 0)
        state = json.loads((self.data_dir / "vm_state.json").read_text())
        self.assertEqual(state["pid"], pid)
        self.assertNotIn("LIFECYCLE-OSK-", state["command"])
        self.assertIn("osk=***", state["command"])

        status, _headers, data = self.json_request("POST", "/api/runtime/qemu/start")
        self.assertEqual(status, 200)
        self.assertTrue(data["already_running"])

        status, _headers, data = self.json_request("GET", "/api/runtime/qemu/logs")
        self.assertEqual(status, 200)
        self.assertIn("logs", data)

        status, _headers, data = self.json_request("POST", "/api/runtime/qemu/stop")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["stopped"])
        self.assertTrue(data["was_running"])
        self.assertFalse(self.data_dir.joinpath("vm_state.json").exists())

        status, _headers, overview = self.json_request("GET", "/api/overview")
        self.assertFalse(overview["runtime"]["vm"]["running"])
        self.assertEqual(overview["runtime"]["summary"], "VM stopped")


class NewFeatureApiTests(ServerTestBase):
    def _seed_disk(self) -> Path:
        disk = self.data_dir / "vm" / "macOS.qcow2"
        disk.parent.mkdir(parents=True, exist_ok=True)
        disk.write_bytes(b"QFI\xfb" + b"old-disk-data" * 8)
        self.app.config_store.update({"runtime": {"qemu": {"disk_image": str(disk), "disk_format": "qcow2"}}})
        return disk

    def test_backup_api_flow(self):
        disk = self._seed_disk()
        old_bytes = disk.read_bytes()
        status, _headers, data = self.json_request("GET", "/api/runtime/vm/backups")
        self.assertEqual(status, 200)
        self.assertEqual(data["backups"], [])
        self.assertEqual(data["total_bytes"], 0)

        status, _headers, data = self.json_request("POST", "/api/runtime/vm/backups", {"label": "Before update"})
        self.assertEqual(status, 200, data)
        backup = data["backup"]
        self.assertEqual(backup["label"], "Before update")
        self.assertEqual(backup["bytes"], len(old_bytes))
        self.assertEqual(len(data["backups"]), 1)
        self.assertEqual(data["total_bytes"], len(old_bytes))

        disk.write_bytes(b"QFI\xfb" + b"changed-disk" * 8)
        status, _headers, data = self.json_request("POST", f"/api/runtime/vm/backups/{backup['id']}/restore", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["restored"]["id"], backup["id"])
        safety = data["safety_backup"]
        self.assertIsNotNone(safety)
        self.assertTrue(safety["automatic"])
        self.assertEqual(len(data["backups"]), 2)
        self.assertEqual(disk.read_bytes(), old_bytes)

        status, _headers, data = self.json_request("DELETE", f"/api/runtime/vm/backups/{safety['id']}")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["removed_backup"]["id"], safety["id"])
        self.assertEqual(len(data["backups"]), 1)

        status, _headers, data = self.json_request("DELETE", "/api/runtime/vm/backups/20990101-000000-abcdef")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "backup_not_found")
        status, _headers, data = self.json_request("POST", "/api/runtime/vm/backups", {"label": "x" * 81})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "invalid_backup_label")
        with mock.patch.object(self.app.qemu, "status", return_value={"running": True}):
            status, _headers, data = self.json_request("POST", "/api/runtime/vm/backups", {})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "vm_running")

    def test_ssh_key_api_updates_settings(self):
        key_path = str(self.data_dir / "ssh" / "macrunner_ed25519")
        public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey MacRunner"
        missing = {"exists": False, "key_path": key_path, "public_key": ""}
        with mock.patch("macrunner.server.inspect_ssh_key", return_value=dict(missing)):
            status, _headers, data = self.json_request("GET", "/api/runtime/ssh-key")
        self.assertEqual(status, 200)
        self.assertFalse(data["exists"])
        self.assertFalse(data["saved"])

        created = {"exists": True, "created": True, "key_path": key_path, "public_key": public_key}
        with mock.patch("macrunner.server.ensure_ssh_key", return_value=created) as ensure:
            status, _headers, data = self.json_request("POST", "/api/runtime/ssh-key", {})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertTrue(data["created"])
        self.assertTrue(data["saved"])
        self.assertEqual(data["public_key"], public_key)
        ensure.assert_called_once()
        cfg = self.app.config_store.load()
        self.assertEqual(cfg["runtime"]["ssh"]["key_path"], key_path)
        status, _headers, settings = self.json_request("GET", "/api/settings")
        self.assertEqual(settings["runtime"]["ssh"]["key_path"], key_path)

        found = {"exists": True, "key_path": key_path, "public_key": public_key}
        with mock.patch("macrunner.server.inspect_ssh_key", return_value=dict(found)):
            status, _headers, data = self.json_request("GET", "/api/runtime/ssh-key")
        self.assertEqual(status, 200)
        self.assertTrue(data["exists"])
        self.assertTrue(data["saved"])
        self.assertEqual(data["configured_key_path"], key_path)

    def test_diagnostics_redacts_osk_and_private_values(self):
        secret = "DIAGSECRET-" + "Z" * 53
        self.assertEqual(len(secret), 64)
        self.app.config_store.update({"runtime": {"qemu": {"osk": secret, "extra_args": f"-device isa-applesmc,osk={secret},foo=bar"}}})
        log_path = self.data_dir / "logs" / "qemu.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"qemu: -device isa-applesmc,osk={secret}\n", encoding="utf-8")

        status, _headers, raw = self.request("GET", "/api/diagnostics")
        self.assertEqual(status, 200)
        self.assertNotIn(secret.encode(), raw)
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data["redacted"])
        self.assertIn("Apple OSK", data["note"])
        self.assertEqual(data["settings"]["runtime"]["qemu"]["osk"], "")
        self.assertTrue(data["settings"]["runtime"]["qemu"]["osk_configured"])
        self.assertEqual(data["settings"]["runtime"]["qemu"]["extra_args"], "-device isa-applesmc,osk=***,foo=bar")
        self.assertIn("osk=***", data["qemu_command"])
        self.assertIn("osk=***", data["qemu_log"])
        status, _headers, settings = self.json_request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertIn(secret, settings["runtime"]["qemu"]["extra_args"])
        for key in ("generated_at", "version", "platform", "runtime", "doctor", "vm_setup", "backups", "ssh_key"):
            self.assertIn(key, data)
        self.assertIn("checks", data["doctor"])
        self.assertIsInstance(data["backups"], list)
        self.assertIn("exists", data["ssh_key"])

    def test_shared_gate_blocks_vm_start_and_setup_during_restore(self):
        self.assertTrue(self.app.vm_gate.acquire("restore"))
        try:
            status, _headers, data = self.json_request("POST", "/api/runtime/qemu/start")
            self.assertEqual(status, 409)
            self.assertEqual(data["error"]["code"], "vm_busy")
            status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup", {"macos_version": "sonoma", "disk_gb": 80})
            self.assertEqual(status, 409)
            self.assertEqual(data["error"]["code"], "vm_busy")
        finally:
            self.app.vm_gate.release("restore")
        self.assertIsNone(self.app.vm_gate.owner())
        self.assertEqual(self.app.provisioner.status()["status"], "idle")

    def test_setup_preflight_blocks_api_start(self):
        with mock.patch.object(provision, "disk_free_bytes", return_value=100 * 1024**2):
            status, _headers, data = self.json_request("GET", "/api/runtime/vm/setup")
            self.assertEqual(status, 200)
            self.assertFalse(data["preflight"]["ok"])
            self.assertEqual(data["preflight"]["blockers"], 1)
            status, _headers, overview = self.json_request("GET", "/api/overview")
            self.assertEqual(status, 200)
            self.assertFalse(overview["vm_setup"]["preflight"]["ok"])
            status, _headers, data = self.json_request("POST", "/api/runtime/vm/setup", {"macos_version": "sonoma", "disk_gb": 80})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "preflight_failed")
        self.assertIn("Free at least 6 GB", data["error"]["message"])
        self.assertEqual(self.app.provisioner.status()["status"], "idle")


if __name__ == "__main__":
    unittest.main()
