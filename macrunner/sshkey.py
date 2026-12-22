"""Create and inspect the SSH key MacRunner uses to reach the Mac."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .remote import find_ssh_tool
from .util import AppError, truncate

KEY_NAME = "macrunner_ed25519"
_KEY_LOCKS: dict[str, threading.Lock] = {}
_KEY_LOCKS_GUARD = threading.Lock()


class SshKeyError(AppError):
    code = "ssh_key_error"
    status = 409


def managed_key_path(data_dir: Path) -> Path:
    return Path(data_dir) / "ssh" / KEY_NAME


def _lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _KEY_LOCKS_GUARD:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        return lock


def _run_keygen(args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(args, **kwargs)


def _valid_public_key(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    key = lines[0] if lines else ""
    if not key.startswith("ssh-ed25519 ") or len(key) > 4096:
        raise SshKeyError(
            "The MacRunner SSH key could not be read. Remove the key files or choose another private key in Runtime settings."
        )
    return key


def _keygen_missing() -> SshKeyError:
    return SshKeyError(
        "ssh-keygen was not found. On Windows, open Settings → System → Optional features and install “OpenSSH Client”, then try again.",
        code="ssh_keygen_missing",
    )


def _public_key_text(private_path: Path, public_path: Path) -> str:
    if public_path.is_file():
        try:
            return _valid_public_key(public_path.read_text(encoding="utf-8", errors="replace"))
        except OSError as exc:
            raise SshKeyError(f"MacRunner could not read the SSH public key: {exc}") from None
    keygen = find_ssh_tool("ssh-keygen")
    if not keygen:
        raise _keygen_missing()
    try:
        proc = _run_keygen([keygen, "-y", "-f", str(private_path)], timeout=20.0)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SshKeyError(f"MacRunner could not read the SSH key: {truncate(str(exc), 200)}") from None
    if proc.returncode != 0:
        detail = truncate((proc.stderr or proc.stdout or "").strip(), 200)
        raise SshKeyError("The MacRunner SSH key could not be read. Remove the key files or choose another private key in Runtime settings." + (f" ({detail})" if detail else ""))
    return _valid_public_key(proc.stdout or "")


def inspect_ssh_key(data_dir: Path) -> dict[str, Any]:
    """Return the managed key status and its public key when it exists."""
    private_path = managed_key_path(data_dir)
    public_path = private_path.with_name(private_path.name + ".pub")
    with _lock_for(private_path):
        if not private_path.is_file():
            return {"exists": False, "key_path": str(private_path), "public_key": ""}
        return {
            "exists": True,
            "key_path": str(private_path),
            "public_key": _public_key_text(private_path, public_path),
        }


def ensure_ssh_key(data_dir: Path) -> dict[str, Any]:
    """Create an Ed25519 key in the MacRunner data folder if it is missing."""
    private_path = managed_key_path(data_dir)
    public_path = private_path.with_name(private_path.name + ".pub")
    with _lock_for(private_path):
        if private_path.is_file():
            public_key = _public_key_text(private_path, public_path)
            return {"exists": True, "created": False, "key_path": str(private_path), "public_key": public_key}
        keygen = find_ssh_tool("ssh-keygen")
        if not keygen:
            raise _keygen_missing()
        temp_dir: Path | None = None
        try:
            ssh_dir = private_path.parent
            ssh_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(ssh_dir, 0o700)
                except OSError:
                    pass
            temp_dir = Path(tempfile.mkdtemp(prefix=".keygen-", dir=str(ssh_dir)))
            temp_private = temp_dir / KEY_NAME
            temp_public = temp_dir / (KEY_NAME + ".pub")
            try:
                proc = _run_keygen([keygen, "-q", "-t", "ed25519", "-f", str(temp_private), "-N", "", "-C", "MacRunner"])
            except (OSError, subprocess.SubprocessError) as exc:
                raise SshKeyError(f"MacRunner could not create the SSH key: {truncate(str(exc), 200)}", code="ssh_key_failed") from None
            if proc.returncode != 0 or not temp_private.is_file() or not temp_public.is_file():
                detail = truncate((proc.stderr or proc.stdout or "").strip(), 200)
                message = "MacRunner could not create the SSH key."
                if detail:
                    message += f" ({detail})"
                raise SshKeyError(message, code="ssh_key_failed")
            if os.name != "nt":
                try:
                    os.chmod(temp_private, 0o600)
                except OSError:
                    pass
            try:
                public_key = _valid_public_key(temp_public.read_text(encoding="utf-8", errors="replace"))
            except (OSError, SshKeyError):
                raise SshKeyError("MacRunner could not create the SSH key. ssh-keygen wrote an unexpected public key.", code="ssh_key_failed") from None
            if private_path.is_file():
                # Another process created the key while ssh-keygen ran. Keep it and discard our copy.
                existing_public = _public_key_text(private_path, public_path)
                return {"exists": True, "created": False, "key_path": str(private_path), "public_key": existing_public}
            try:
                os.replace(temp_private, private_path)
                try:
                    os.replace(temp_public, public_path)
                except OSError:
                    try:
                        private_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            except OSError as exc:
                raise SshKeyError(f"MacRunner could not save the SSH key: {truncate(str(exc), 200)}", code="ssh_key_failed") from None
            return {"exists": True, "created": True, "key_path": str(private_path), "public_key": public_key}
        except OSError as exc:
            raise SshKeyError(f"MacRunner could not create the SSH key: {truncate(str(exc), 200)}", code="ssh_key_failed") from None
        finally:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
