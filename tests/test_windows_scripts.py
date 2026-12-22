"""Static and helper checks for the Windows PowerShell and cmd scripts."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PS_FILES = ("install.ps1", "uninstall.ps1", "smoke-test.ps1")
CMD_FILES = ("install.cmd", "uninstall.cmd", "smoke-test.cmd")


def find_powershell():
    candidates = (
        os.environ.get("PWSH"),
        os.environ.get("MACRUNNER_POWERSHELL"),
        shutil.which("pwsh"),
        shutil.which("powershell"),
        shutil.which("powershell.exe"),
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


class WindowsScriptFileTests(unittest.TestCase):
    def test_scripts_are_ascii_and_use_windows_line_endings(self):
        for name in PS_FILES + CMD_FILES:
            data = (ROOT / name).read_bytes()
            with self.subTest(script=name):
                self.assertTrue(data, f"{name} is empty")
                self.assertTrue(all(byte < 128 for byte in data), f"{name} contains non-ASCII bytes")
                self.assertNotIn(b"\n", data.replace(b"\r\n", b""), f"{name} has a line without CRLF")

    def test_cmd_wrappers_call_powershell_with_bypass_and_return_exit_code(self):
        for cmd_name, ps_name in zip(CMD_FILES, PS_FILES):
            text = (ROOT / cmd_name).read_text(encoding="ascii")
            with self.subTest(script=cmd_name):
                self.assertIn("System32\\WindowsPowerShell\\v1.0\\powershell.exe", text)
                self.assertIn("-NoProfile -ExecutionPolicy Bypass -File", text)
                self.assertIn(f'"%~dp0{ps_name}"', text)
                self.assertIn('set "EXITCODE=%ERRORLEVEL%"', text)
                self.assertIn("exit /b %EXITCODE%", text)

    def test_installer_copies_helper_scripts_and_docs(self):
        text = (ROOT / "install.ps1").read_text(encoding="ascii")
        for name in ("README.md", "install.ps1", "install.cmd", "uninstall.ps1", "uninstall.cmd", "smoke-test.ps1", "smoke-test.cmd"):
            self.assertIn(f'"{name}"', text)
        self.assertIn("macrunner_cli.py", text)
        self.assertIn("Get-NetTCPConnection", text)
        self.assertIn("Get-NetTCPConnection", (ROOT / "uninstall.ps1").read_text(encoding="ascii"))

    def test_smoke_test_covers_required_checks(self):
        text = (ROOT / "smoke-test.ps1").read_text(encoding="ascii")
        for expected in (
            "Win32_OptionalFeature",
            "HypervisorPlatform",
            "vm setup-status",
            '"--json"',
            "Find-Python",
            "Find-SevenZip",
            "SMOKE TEST PASSED",
            "SMOKE TEST FAILED",
            "Write-Result",
        ):
            self.assertIn(expected, text)

    @unittest.skipUnless(find_powershell(), "PowerShell is not installed (set PWSH to run this check)")
    def test_powershell_parser_accepts_all_scripts(self):
        powershell = find_powershell()
        parser_script = (
            "$failed = 0; "
            "foreach ($f in @('install.ps1','uninstall.ps1','smoke-test.ps1')) { "
            "$tokens = $null; $errors = $null; "
            "[System.Management.Automation.Language.Parser]::ParseFile((Join-Path (Get-Location).Path $f), [ref]$tokens, [ref]$errors) | Out-Null; "
            "foreach ($e in $errors) { Write-Output ($f + ':' + $e.Extent.StartLineNumber + ': ' + $e.Message); $failed++ } }; "
            "exit $failed"
        )
        completed = subprocess.run(
            [powershell, "-NoLogo", "-NoProfile", "-Command", parser_script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    @unittest.skipUnless(find_powershell(), "PowerShell is not installed (set PWSH to run this check)")
    def test_powershell_helpers_behave_as_expected(self):
        powershell = find_powershell()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            leaf = tmp_path / "MacRunner"
            leaf.mkdir()
            custom = tmp_path / "custom-data"
            custom.mkdir()
            (custom / "config.json").write_text('{"runtime": {}, "library": []}', encoding="utf-8")
            weak = tmp_path / "weak-folder"
            (weak / "tools").mkdir(parents=True)
            source_like = tmp_path / "source-like"
            (source_like / "macrunner").mkdir(parents=True)
            (source_like / "macrunner" / "__init__.py").write_text("", encoding="utf-8")
            program = tmp_path / "Program" / "MacRunner"
            (program / "vm").mkdir(parents=True)
            (program / "vm" / "setup_state.json").write_text("{}", encoding="utf-8")
            harness = tmp_path / "harness.ps1"
            harness.write_text(
                r'''
$ErrorActionPreference = "Stop"
$out = [ordered]@{}

$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:MACRUNNER_TEST_INSTALL, [ref]$tokens, [ref]$errors)
foreach ($f in @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true))) {
    Invoke-Expression $f.Extent.Text
}
$pythonInfo = Test-PythonAt -ExePath $env:MACRUNNER_TEST_PYTHON
$pythonMissing = Test-PythonAt -ExePath (Join-Path ([IO.Path]::GetTempPath()) "no-such-python-file-macrunner")
$folder = "C:\Apps\MacRunner"
$out.python_ok = ($null -ne $pythonInfo)
$out.python_version = [string]$pythonInfo.Version
$out.python_missing = ($null -eq $pythonMissing)
$out.match_app = Test-CommandLineMatches -Line 'pythonw.exe "C:\Apps\MacRunner\MacRunner.pyw"' -Folder $folder
$out.match_cli = Test-CommandLineMatches -Line 'python.exe "C:\Apps\MacRunner\bin\macrunner_cli.py" serve' -Folder $folder
$out.match_module_with_folder = Test-CommandLineMatches -Line 'python.exe "C:\Apps\MacRunner" -m macrunner serve' -Folder $folder
$out.match_other = Test-CommandLineMatches -Line 'python.exe "D:\Other\bin\macrunner_cli.py" serve' -Folder $folder

$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:MACRUNNER_TEST_UNINSTALL, [ref]$tokens, [ref]$errors)
foreach ($f in @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true))) {
    Invoke-Expression $f.Extent.Text
}
$out.purge_leaf = Test-SafePurgeTarget -Folder $env:MACRUNNER_TEST_LEAF -ProgramDir $env:MACRUNNER_TEST_PROGRAM
$out.purge_custom = Test-SafePurgeTarget -Folder $env:MACRUNNER_TEST_CUSTOM -ProgramDir $env:MACRUNNER_TEST_PROGRAM
$out.purge_weak = Test-SafePurgeTarget -Folder $env:MACRUNNER_TEST_WEAK -ProgramDir $env:MACRUNNER_TEST_PROGRAM
$out.purge_source = Test-SafePurgeTarget -Folder $env:MACRUNNER_TEST_SOURCE -ProgramDir $env:MACRUNNER_TEST_PROGRAM
$out.purge_parent = Test-SafePurgeTarget -Folder (Split-Path -Parent $env:MACRUNNER_TEST_PROGRAM) -ProgramDir $env:MACRUNNER_TEST_PROGRAM
$out | ConvertTo-Json -Compress
''',
                encoding="utf-8",
            )
            env = os.environ.copy()
            env.update(
                {
                    "MACRUNNER_TEST_INSTALL": str(ROOT / "install.ps1"),
                    "MACRUNNER_TEST_UNINSTALL": str(ROOT / "uninstall.ps1"),
                    "MACRUNNER_TEST_PYTHON": sys.executable,
                    "MACRUNNER_TEST_LEAF": str(leaf),
                    "MACRUNNER_TEST_CUSTOM": str(custom),
                    "MACRUNNER_TEST_WEAK": str(weak),
                    "MACRUNNER_TEST_SOURCE": str(source_like),
                    "MACRUNNER_TEST_PROGRAM": str(program),
                }
            )
            completed = subprocess.run(
                [powershell, "-NoLogo", "-NoProfile", "-File", str(harness)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            lines = [line for line in completed.stdout.splitlines() if line.strip()]
            self.assertTrue(lines, completed.stdout + completed.stderr)
            data = json.loads(lines[-1])
            self.assertTrue(data["python_ok"], data)
            self.assertEqual(data["python_version"], f"{sys.version_info[0]}.{sys.version_info[1]}")
            self.assertTrue(data["python_missing"], data)
            self.assertTrue(data["match_app"], data)
            self.assertTrue(data["match_cli"], data)
            self.assertTrue(data["match_module_with_folder"], data)
            self.assertFalse(data["match_other"], data)
            self.assertTrue(data["purge_leaf"], data)
            self.assertTrue(data["purge_custom"], data)
            self.assertFalse(data["purge_weak"], data)
            self.assertFalse(data["purge_source"], data)
            self.assertFalse(data["purge_parent"], data)


if __name__ == "__main__":
    unittest.main()
