"""Run scripts and move files on a Mac through OpenSSH."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .archive import make_app_archive, validate_bundle_basename
from .library import Library
from .util import HOST_RE, SSH_USER_RE, AppError, is_valid_app_id, shell_quote, truncate

PROBE_MARKER = "MACRUNNER_PROBE_V1"
PS_MARKER = "MACRUNNER_PS_V1"
INSTALLED_MARKER = "MACRUNNER_INSTALLED"
REMOTE_REL_RE = re.compile(r"^\.macrunner/[A-Za-z0-9._/-]{1,120}$")
FINGERPRINT_RE = re.compile(r"^[a-f0-9]{64}$")
RUNNING_RE = re.compile(r"Applications/MacRunner/([a-f0-9]{12})/")
MAX_REMOTE_ERROR = 700


class RemoteError(AppError):
    code = "remote_error"
    status = 502


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def find_ssh_tool(name: str) -> str | None:
    env_key = "MACRUNNER_" + name.upper()
    override = os.environ.get(env_key)
    if override and Path(override).is_file():
        return override
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidate = Path(system_root) / "System32" / "OpenSSH" / f"{name}.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _creation_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def friendly_ssh_error(stderr: str, host: str, port: int) -> str:
    raw = (stderr or "").strip()
    lowered = raw.lower()
    if "permission denied" in lowered:
        return (
            "SSH login was rejected. Check the user name and add your public key to the Mac's "
            "~/.ssh/authorized_keys file."
        )
    if "connection refused" in lowered:
        return (
            f"SSH connection refused on {host}:{port}. Make sure the Mac is on, Remote Login is enabled, "
            "and the SSH port is correct."
        )
    if "timed out" in lowered or "operation timed out" in lowered:
        return f"SSH connection to {host}:{port} timed out. Check the Mac's address, network, and firewall."
    if "host key verification failed" in lowered or "remote host identification has changed" in lowered:
        return f"The SSH host key for {host} changed. Remove the old key with `ssh-keygen -R {host}` and try again."
    if "no route to host" in lowered:
        return f"No network route to {host}. Check that the Mac is on the same network or VPN."
    if "could not resolve hostname" in lowered or "name or service not known" in lowered:
        return f"The Mac address “{host}” could not be resolved. Check the hostname or IP address."
    if "network is unreachable" in lowered:
        return f"The network to {host} is unreachable. Check this PC's connection."
    if raw:
        return truncate(raw, MAX_REMOTE_ERROR)
    return f"SSH could not connect to {host}:{port}."


def parse_remote_error(result: CommandResult) -> str:
    combined = (result.stderr or "") + "\n" + (result.stdout or "")
    for line in combined.splitlines():
        if "MACRUNNER_ERROR:" in line:
            message = line.split("MACRUNNER_ERROR:", 1)[1].strip()
            if message:
                return message
    snippets = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
    if snippets:
        return truncate(" ".join(snippets[-4:]), MAX_REMOTE_ERROR)
    return "The command on the Mac failed."


def _validate_bundle_component(name: str, label: str) -> None:
    if (
        not isinstance(name, str)
        or not name
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or name in (".", "..")
        or any(ord(ch) < 32 for ch in name)
        or len(name) > 200
    ):
        raise RemoteError(f"The app has an invalid {label}. Reinstall it to fix the bundle.")


class MacHost:
    def __init__(self, *, host: str, port: int, user: str, key_path: str, tmp_dir: Path):
        self.host = (host or "").strip()
        self.port = int(port)
        self.user = (user or "").strip()
        self.key_path = (key_path or "").strip()
        self.tmp_dir = Path(tmp_dir)
        self.ssh_path = find_ssh_tool("ssh")
        self.scp_path = find_ssh_tool("scp")

    def validate(self, *, need_upload: bool = False) -> None:
        if not self.host or not HOST_RE.fullmatch(self.host):
            raise RemoteError("Set a valid Mac host name or IP address in Runtime settings.")
        if not self.user or not SSH_USER_RE.fullmatch(self.user):
            raise RemoteError("Set a valid SSH user name in Runtime settings.")
        if not (1 <= self.port <= 65535):
            raise RemoteError("The SSH port must be between 1 and 65535.")
        if not self.ssh_path:
            raise RemoteError(
                "The OpenSSH client (ssh) was not found. Install the Windows OpenSSH Client optional feature, then try again."
            )
        if need_upload and not self.scp_path:
            raise RemoteError(
                "The OpenSSH file copy tool (scp) was not found. Install the Windows OpenSSH Client optional feature, then try again."
            )
        if self.key_path:
            key = Path(self.key_path).expanduser()
            if not key.is_file():
                raise RemoteError(f"SSH key file not found: {key}")

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}"

    def _common_opts(self) -> list[str]:
        opts = [
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "LogLevel=ERROR",
        ]
        if self.key_path:
            opts.extend(["-i", str(Path(self.key_path).expanduser())])
        return opts

    def run(self, script: str, timeout: int = 120) -> CommandResult:
        self.validate()
        args = [self.ssh_path or "ssh", "-T", "-p", str(self.port), *self._common_opts(), self.destination, "sh -s"]
        try:
            proc = subprocess.run(
                args,
                input=script.encode("utf-8"),
                capture_output=True,
                timeout=timeout,
                creationflags=_creation_flags(),
            )
        except subprocess.TimeoutExpired:
            return CommandResult(124, "", "The command on the Mac timed out.")
        except OSError as exc:
            raise RemoteError(f"Could not start SSH: {exc}") from None
        return CommandResult(
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )

    def upload(self, local_path: Path, remote_relative: str, timeout: int = 1800) -> None:
        self.validate(need_upload=True)
        if not REMOTE_REL_RE.fullmatch(remote_relative) or ".." in remote_relative:
            raise RemoteError("The remote upload path is not valid.")
        local_path = Path(local_path)
        if not local_path.is_file():
            raise RemoteError(f"The file to upload is missing: {local_path}")
        assert self.scp_path is not None
        args = [
            self.scp_path,
            "-P", str(self.port),
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "LogLevel=ERROR",
            *(["-i", str(Path(self.key_path).expanduser())] if self.key_path else []),
            str(local_path.resolve()),
            f"{self.destination}:{remote_relative}",
        ]
        try:
            proc = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_creation_flags())
        except subprocess.TimeoutExpired:
            raise RemoteError("Uploading the app to the Mac timed out.") from None
        except OSError as exc:
            raise RemoteError(f"Could not start scp: {exc}") from None
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", "replace")
            raise RemoteError(friendly_ssh_error(stderr, self.host, self.port))

    def probe(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "online": False,
            "macos_version": "",
            "arch": "",
            "hostname": "",
            "home": "",
            "running_ids": [],
            "error": "",
        }
        try:
            self.validate()
        except RemoteError as exc:
            base["error"] = exc.message
            return base
        script = f"""set -e
[ "$(uname -s 2>/dev/null)" = "Darwin" ] || {{ echo "{PROBE_MARKER}"; echo "NOT_MACOS"; exit 20; }}
echo "{PROBE_MARKER}"
sw_vers -productVersion 2>/dev/null || echo ""
uname -m 2>/dev/null || echo ""
hostname 2>/dev/null || echo ""
printf '%s\\n' "$HOME"
echo "{PS_MARKER}"
ps -axo pid=,command= 2>/dev/null || true
"""
        result = self.run(script, timeout=20)
        if result.returncode != 0:
            if "NOT_MACOS" in result.stdout:
                base["error"] = "The SSH target is not a Mac (uname did not report Darwin)."
            else:
                base["error"] = friendly_ssh_error(result.stderr, self.host, self.port)
            return base
        stdout = result.stdout.replace("\r\n", "\n")
        if PROBE_MARKER not in stdout:
            base["error"] = "SSH connected, but the probe did not return a response. Check that the remote shell can run `sh`."
            return base
        tail = stdout.split(PROBE_MARKER, 1)[1].lstrip("\n")
        lines = tail.split("\n")
        if lines and lines[0].strip() == "NOT_MACOS":
            base["error"] = "The SSH target is not a Mac (uname did not report Darwin)."
            return base
        version = lines[0].strip() if len(lines) > 0 else ""
        arch = lines[1].strip() if len(lines) > 1 else ""
        hostname = lines[2].strip() if len(lines) > 2 else ""
        home = lines[3].strip() if len(lines) > 3 else ""
        running: set[str] = set()
        if PS_MARKER in tail:
            ps_text = tail.split(PS_MARKER, 1)[1]
            for match in RUNNING_RE.finditer(ps_text):
                running.add(match.group(1))
        base.update(
            {
                "online": True,
                "macos_version": version,
                "arch": arch,
                "hostname": hostname,
                "home": home,
                "running_ids": sorted(running),
                "error": "",
            }
        )
        return base

    # ---- app lifecycle -------------------------------------------------

    def _validated_app(self, app: dict[str, Any]) -> tuple[str, str, str, str]:
        app_id = str(app.get("id") or "")
        if not is_valid_app_id(app_id):
            raise RemoteError("The app id is not valid.")
        try:
            bundle_name = validate_bundle_basename(str(app.get("bundle_name") or ""))
        except AppError as exc:
            raise RemoteError(exc.message) from None
        executable = str(app.get("executable") or "")
        if executable:
            _validate_bundle_component(executable, "main executable name")
        fingerprint = str(app.get("fingerprint") or "")
        if not FINGERPRINT_RE.fullmatch(fingerprint):
            raise RemoteError("The app fingerprint is invalid. Reinstall the app.")
        return app_id, bundle_name, executable, fingerprint

    @staticmethod
    def _marker_script(app_id: str, bundle_name: str | None = None) -> str:
        lines = [
            "set -eu",
            f'APP_DIR="$HOME/Applications/MacRunner/{app_id}"',
            'mkdir -p "$HOME/.macrunner/incoming" "$APP_DIR"',
        ]
        if bundle_name is not None:
            lines.append(f"APP=\"$APP_DIR/\"{shell_quote(bundle_name)}")
        return "\n".join(lines) + "\n"

    def ensure_installed(self, app: dict[str, Any], library: Library) -> bool:
        """Make sure the app is on the Mac. Return True if it was uploaded now."""
        app_id, bundle_name, executable, fingerprint = self._validated_app(app)
        check_script = self._marker_script(app_id) + f'cat "$HOME/.macrunner/installed/{app_id}.fingerprint" 2>/dev/null || true\n'
        check = self.run(check_script, timeout=60)
        if not check.ok:
            raise RemoteError(friendly_ssh_error(check.stderr, self.host, self.port))
        if check.stdout.strip() == fingerprint:
            return False

        has_dmg = bool(app.get("source_file"))
        if has_dmg:
            local_source = library.source_path(app)
            if local_source is None:
                raise RemoteError("The original DMG is missing from the MacRunner library. Reinstall the app.")
            remote_rel = f".macrunner/incoming/{app_id}.dmg"
            self.upload(local_source, remote_rel)
            quoted_bundle = shell_quote(bundle_name)
            quoted_fp = shell_quote(fingerprint)
            script = f"""set -eu
APP_DIR="$HOME/Applications/MacRunner/{app_id}"
APP="$APP_DIR/"{quoted_bundle}
DEST="$APP"
DMG="$HOME/.macrunner/incoming/{app_id}.dmg"
MOUNT=""
cleanup() {{
  if [ -n "$MOUNT" ]; then hdiutil detach "$MOUNT" -quiet -force >/dev/null 2>&1 || true; rmdir "$MOUNT" 2>/dev/null || true; fi
  rm -f "$DMG"
}}
trap cleanup EXIT
mkdir -p "$APP_DIR" "$HOME/.macrunner/installed"
MOUNT=$(mktemp -d "${{TMPDIR:-/tmp}}/macrunner-dmg.XXXXXX")
hdiutil attach -nobrowse -readonly -noautoopen -acceptlicense -mountpoint "$MOUNT" "$DMG" >/dev/null
SRC=$(find "$MOUNT" -maxdepth 4 -type d -iname {quoted_bundle} -print 2>/dev/null | head -n 1 || true)
if [ -z "$SRC" ]; then
  SRC=$(find "$MOUNT" -maxdepth 4 -type d -iname '*.app' -not -path '*/__MACOSX/*' -print 2>/dev/null | head -n 1 || true)
fi
if [ -z "$SRC" ]; then echo "MACRUNNER_ERROR:No .app bundle was found in the DMG." >&2; exit 12; fi
rm -rf "$DEST"
ditto "$SRC" "$DEST"
xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true
printf '%s' {quoted_fp} > "$HOME/.macrunner/installed/{app_id}.fingerprint"
echo "{INSTALLED_MARKER}"
"""
            result = self.run(script, timeout=600)
        else:
            local_bundle = library.bundle_path(app)
            if local_bundle is None:
                raise RemoteError("The app files are missing from the MacRunner library. Reinstall the app.")
            tar_path = self.tmp_dir / f"upload-{app_id}-{uuid.uuid4().hex[:8]}.tar.gz"
            try:
                make_app_archive(local_bundle, bundle_name, tar_path)
                remote_rel = f".macrunner/incoming/{app_id}.tar.gz"
                self.upload(tar_path, remote_rel)
            finally:
                try:
                    tar_path.unlink(missing_ok=True)
                except OSError:
                    pass
            quoted_bundle = shell_quote(bundle_name)
            quoted_fp = shell_quote(fingerprint)
            exe_line = ""
            if executable:
                exe_line = f'EXE="$DEST/Contents/MacOS/"{shell_quote(executable)}\n[ -f "$EXE" ] && chmod 755 "$EXE" || true\n'
            script = f"""set -eu
APP_DIR="$HOME/Applications/MacRunner/{app_id}"
APP="$APP_DIR/"{quoted_bundle}
DEST="$APP"
STAGE="$HOME/.macrunner/staging/{app_id}"
ARCHIVE="$HOME/.macrunner/incoming/{app_id}.tar.gz"
cleanup() {{ rm -rf "$STAGE"; rm -f "$ARCHIVE"; }}
trap cleanup EXIT
mkdir -p "$APP_DIR" "$HOME/.macrunner/installed" "$STAGE"
tar -xzf "$ARCHIVE" -C "$STAGE"
SRC="$STAGE/"{quoted_bundle}
if [ ! -d "$SRC" ]; then echo "MACRUNNER_ERROR:The uploaded app archive did not contain the expected bundle." >&2; exit 12; fi
rm -rf "$DEST"
ditto "$SRC" "$DEST"
{exe_line}xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true
printf '%s' {quoted_fp} > "$HOME/.macrunner/installed/{app_id}.fingerprint"
echo "{INSTALLED_MARKER}"
"""
            result = self.run(script, timeout=600)

        if not result.ok:
            raise RemoteError(parse_remote_error(result))
        return True

    def launch(self, app: dict[str, Any]) -> None:
        app_id, bundle_name, _executable, _fingerprint = self._validated_app(app)
        quoted_bundle = shell_quote(bundle_name)
        script = f"""set -eu
APP_DIR="$HOME/Applications/MacRunner/{app_id}"
APP="$APP_DIR/"{quoted_bundle}
if [ ! -d "$APP" ]; then echo "MACRUNNER_ERROR:The app is not installed on the Mac." >&2; exit 13; fi
open -n "$APP"
echo "MACRUNNER_LAUNCHED"
"""
        result = self.run(script, timeout=60)
        if not result.ok:
            message = parse_remote_error(result)
            if "cannot be opened" in message or "damaged" in message.lower():
                message += " The app may be unsigned or blocked by Gatekeeper. Try a signed build or allow it in System Settings → Privacy & Security."
            raise RemoteError(message)

    def quit(self, app: dict[str, Any]) -> None:
        app_id, bundle_name, _executable, _fingerprint = self._validated_app(app)
        quoted_bundle = shell_quote(bundle_name)
        script = f"""set -u
APP_DIR="$HOME/Applications/MacRunner/{app_id}"
APP="$APP_DIR/"{quoted_bundle}
PAT="$APP/Contents/MacOS/"
pkill -f "$PAT" 2>/dev/null || true
echo "MACRUNNER_STOPPED"
"""
        result = self.run(script, timeout=60)
        if not result.ok:
            raise RemoteError(parse_remote_error(result))

    def uninstall(self, app_id: str) -> None:
        if not is_valid_app_id(app_id):
            raise RemoteError("The app id is not valid.")
        script = f"""set -u
rm -rf "$HOME/Applications/MacRunner/{app_id}" "$HOME/.macrunner/staging/{app_id}"
rm -f "$HOME/.macrunner/installed/{app_id}.fingerprint" "$HOME/.macrunner/incoming/{app_id}.dmg" "$HOME/.macrunner/incoming/{app_id}.tar.gz"
echo "MACRUNNER_REMOVED"
"""
        result = self.run(script, timeout=60)
        if not result.ok:
            raise RemoteError(parse_remote_error(result))
