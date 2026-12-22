"""Command line interface for MacRunner."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from . import APP_NAME, __version__
from .provision import DEFAULT_DISK_GB, DEFAULT_MACOS_VERSION, MACOS_VERSIONS
from .qemu import _is_pid_alive
from .server import AppContext, DEFAULT_PORT, make_server
from .sshkey import ensure_ssh_key
from .util import AppError, atomic_write_json, format_bytes, now_iso, read_json

COMMANDS = ("serve", "install", "list", "launch", "quit", "remove", "doctor", "diagnostics", "runtime", "vm", "version")


def _print_error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)


def _check_existing_server(port: int) -> bool:
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=1.2) as response:
            data = json.loads(response.read().decode("utf-8"))
        return bool(data.get("ok") and data.get("name") == "MacRunner")
    except (OSError, ValueError, urllib.error.URLError):
        return False


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        pass


def cmd_serve(args: argparse.Namespace) -> int:
    host = args.host
    port = int(args.port)
    env_home = os.environ.get("MACRUNNER_HOME")
    data_dir = Path(env_home).expanduser() if env_home else None
    context = AppContext(data_dir)
    state_path = context.data_dir / "server_state.json"
    state = read_json(state_path, None)
    if isinstance(state, dict) and isinstance(state.get("pid"), int) and state.get("port") == port and _is_pid_alive(state["pid"]):
        if _check_existing_server(port):
            url = str(state.get("url") or f"http://127.0.0.1:{port}/")
            print(f"{APP_NAME} is already running at {url}")
            if not args.no_browser:
                _open_browser(url)
            return 0
    try:
        httpd = make_server(host, port, app_context=context)
    except OSError as exc:
        if getattr(exc, "errno", None) in (48, 98, 10048) or "in use" in str(exc).lower() or "address already" in str(exc).lower():
            if _check_existing_server(port):
                url = f"http://127.0.0.1:{port}/"
                print(f"{APP_NAME} is already running at {url}")
                if not args.no_browser:
                    _open_browser(url)
                return 0
            _print_error(f"Port {port} is already in use by another program. Use --port to choose another port.")
            return 1
        _print_error(f"MacRunner could not listen on {host}:{port}: {exc}")
        return 1
    browser_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{browser_host}:{port}/"
    atomic_write_json(state_path, {"pid": os.getpid(), "port": port, "host": host, "url": url, "started_at": now_iso()})
    print(f"{APP_NAME} {__version__}", flush=True)
    print(f"Local URL: {url}", flush=True)
    print(f"Data folder: {context.data_dir}", flush=True)
    print("Press Ctrl+C to stop MacRunner.", flush=True)
    if not args.no_browser and not os.environ.get("MACRUNNER_NO_BROWSER"):
        timer = threading.Timer(0.5, _open_browser, args=(url,))
        timer.daemon = True
        timer.start()

    def request_shutdown(*_signal_args: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    try:
        import signal

        if hasattr(signal, "SIGTERM"):
            try:
                signal.signal(signal.SIGTERM, request_shutdown)
            except (ValueError, OSError):
                pass
    except Exception:
        pass
    try:
        httpd.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\nStopping MacRunner…", flush=True)
    finally:
        httpd.server_close()
        current = read_json(state_path, None)
        if isinstance(current, dict) and current.get("pid") == os.getpid():
            try:
                state_path.unlink(missing_ok=True)
            except OSError:
                pass
    return 0


def _context() -> AppContext:
    return AppContext()


def cmd_install(args: argparse.Namespace) -> int:
    context = _context()
    result = context.installer.install_path(Path(args.path), log=(lambda message: print(f"  {message}", file=sys.stderr)) if not args.json else None)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    app = result["app"]
    print(f"Installed {app['name']} {app.get('version') or ''}".rstrip())
    print(f"  ID: {app['id']}")
    print(f"  Bundle: {app['bundle_name']}")
    if app.get("bundle_id"):
        print(f"  Bundle ID: {app['bundle_id']}")
    print(f"  Architectures: {', '.join(app.get('architectures') or []) or 'unknown'}")
    print(f"  Minimum macOS: {app.get('min_macos') or 'not declared'}")
    print(f"  Size: {format_bytes(app.get('size_bytes'))}")
    print(f"  Library folder: {context.library.app_dir(app['id'])}")
    if result["warnings"]:
        print("Warnings:")
        for warning in result["warnings"]:
            print(f"  - {warning}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    context = _context()
    apps = context.library.list_apps()
    if args.json:
        print(json.dumps({"apps": apps}, indent=2, ensure_ascii=False))
        return 0
    if not apps:
        print("No apps installed yet. Run: macrunner install <file.dmg>")
        return 0
    print(f"{'ID':<12}  {'Name':<28}  {'Version':<12}  {'Architectures':<18}  {'Size':>10}")
    for app in apps:
        name = str(app.get("name") or "")[:28]
        version = str(app.get("version") or "")[:12]
        archs = ",".join(app.get("architectures") or []) or "unknown"
        print(f"{app['id']:<12}  {name:<28}  {version:<12}  {archs[:18]:<18}  {format_bytes(app.get('size_bytes')):>10}")
    return 0


def _resolve_app(context: AppContext, identifier: str) -> dict[str, Any]:
    record = context.library.find_app(identifier)
    if record is None:
        raise AppError(f"No installed app matches “{identifier}”. Run `macrunner list` to see installed apps.", code="app_not_found", status=404)
    return record


def cmd_launch(args: argparse.Namespace) -> int:
    context = _context()
    record = _resolve_app(context, args.app)
    print(f"Launching {record['name']} on the Mac…")
    result = context.runtime.launch(record["id"])
    if result.get("installed_now"):
        print("  The app was copied to the Mac first.")
    warning = (result.get("compatibility") or {}).get("message")
    if warning:
        print(f"  Note: {warning}")
    print(f"Launch request accepted for {record['name']}.")
    return 0


def cmd_quit(args: argparse.Namespace) -> int:
    context = _context()
    record = _resolve_app(context, args.app)
    context.runtime.quit(record["id"])
    print(f"Quit request sent for {record['name']}.")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    context = _context()
    record = _resolve_app(context, args.app)
    if not args.yes:
        if not sys.stdin.isatty():
            raise AppError("Use --yes to remove an app in a non-interactive session.")
        answer = input(f"Remove {record['name']} from this PC and the connected Mac? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Canceled.")
            return 0
    context.library.remove_app(record["id"])
    remote = context.runtime.remove_remote(record["id"])
    print(f"Removed {record['name']} from the library.")
    if remote.get("warning"):
        print(f"  Note: {remote['warning']}")
    elif remote.get("remote_removed"):
        print("  Removed the Mac copy too.")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    context = _context()
    report = context.runtime.doctor(refresh=True)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        symbols = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]", "info": "[INFO]"}
        for check in report["checks"]:
            print(f"{symbols.get(check['status'], '[INFO]')} {check['label']}: {check['detail']}")
            if check.get("fix") and check["status"] in ("fail", "warn"):
                print(f"        Fix: {check['fix']}")
        summary = report["summary"]
        print(f"\n{summary['ok']} checks passed, {summary['warns']} warnings, {summary['fails']} failures.")
    return 1 if report["summary"]["fails"] else 0


def cmd_diagnostics(_args: argparse.Namespace) -> int:
    context = _context()
    print(json.dumps(context.diagnostics(), indent=2, ensure_ascii=False))
    return 0


def cmd_runtime(args: argparse.Namespace) -> int:
    context = _context()
    if args.runtime_command == "ssh-key":
        result = ensure_ssh_key(context.data_dir)
        context.config_store.update({"runtime": {"ssh": {"key_path": result["key_path"]}}})
        context.runtime.invalidate()
        result = {**result, "saved": True}
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        verb = "Created" if result["created"] else "Using existing"
        print(f"{verb} SSH key: {result['key_path']}")
        print("Public key (add this line to ~/.ssh/authorized_keys in macOS):")
        print(result["public_key"])
        print("Saved this private key path in Runtime settings.")
        return 0
    if args.runtime_command == "test":
        status = context.runtime.test_connection()
        if status["online"]:
            mac = status["macos"]
            print(f"Connected to macOS {mac['version']} ({mac['arch']}) on {mac['hostname']}.")
            print(f"SSH: {status['ssh']['user']}@{status['ssh']['host']}:{status['ssh']['port']}")
            return 0
        print(f"Not connected: {status['reason']}")
        return 1
    if args.runtime_command == "status":
        status = context.runtime.status(refresh=True)
        print(json.dumps(status, indent=2, ensure_ascii=False))
        return 0 if status["online"] else 1
    return 2


def _print_setup_step(step: dict[str, Any], symbol: str) -> None:
    text = step.get("message") or step.get("detail") or ""
    if not text and step.get("status") == "pending":
        text = "Not started yet"
    print(f"  [{symbol}] {step['label']}: {text}" if text else f"  [{symbol}] {step['label']}", flush=True)


def _cmd_vm_setup(context: AppContext, args: argparse.Namespace) -> int:
    provisioner = context.provisioner
    stored = context.config_store.load()["runtime"]["qemu"].get("vm_macos_version") or ""
    version = getattr(args, "macos", None) or (stored if stored in MACOS_VERSIONS else DEFAULT_MACOS_VERSION)
    disk_gb = getattr(args, "disk_gb", None)
    if disk_gb is None:
        disk_gb = DEFAULT_DISK_GB
    state = provisioner.start(version, disk_gb, bool(getattr(args, "force", False)))
    if args.json:
        provisioner.wait()
        state = provisioner.status()
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return 0 if state["status"] == "done" else 1
    print(f"Preparing the local macOS VM ({state['macos_label']}, {state['disk_gb']} GB disk)…", flush=True)
    seen: set[str] = set()
    last_progress: tuple[Any, ...] | None = None
    try:
        while True:
            state = provisioner.status()
            for step in state["steps"]:
                if step["id"] not in seen and step["status"] in ("done", "error", "canceled"):
                    seen.add(step["id"])
                    symbol = {"done": "OK", "error": "FAIL", "canceled": "CANCELED"}[step["status"]]
                    _print_setup_step(step, symbol)
            if not state["running"]:
                break
            active = next((step for step in state["steps"] if step["status"] == "active"), None)
            if active is not None:
                progress = active.get("progress") or {}
                total = int(progress.get("total") or 0)
                done = int(progress.get("done") or 0)
                percent = int(done * 100 / total) if total > 0 else None
                key = (active["id"], percent // 10 if percent is not None else None)
                if key != last_progress:
                    last_progress = key
                    suffix = f" ({percent}%)" if percent is not None else ""
                    print(f"  ... {active.get('message') or active['label']}{suffix}", flush=True)
            time.sleep(0.4)
    except KeyboardInterrupt:
        print("\nStopping the VM setup…", flush=True)
        provisioner.cancel()
        provisioner.wait(30)
        print("VM setup was canceled. Finished downloads are reused next time.")
        return 130
    state = provisioner.status()
    if state["status"] == "done":
        print(f"\n{state['message']}")
        print("Next: run `macrunner vm start`, then open the MacRunner web app and click Connect display.")
        return 0
    for step in state["steps"]:
        if step["id"] not in seen and step["status"] != "pending":
            symbol = {"done": "OK", "error": "FAIL", "canceled": "CANCELED"}.get(step["status"], "INFO")
            _print_setup_step(step, symbol)
    print(f"\nError: {state.get('message') or 'VM setup did not finish.'}", file=sys.stderr)
    return 1


def _cmd_vm_setup_status(context: AppContext, args: argparse.Namespace) -> int:
    state = context.provisioner.status()
    if args.json:
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return 0 if state["ready"] else 1
    symbols = {"done": "OK", "error": "FAIL", "canceled": "CANCELED", "active": "WORK", "pending": "WAIT"}
    print(f"VM setup: {state['status']} — {state.get('message') or ('The VM is ready.' if state['ready'] else 'Not set up yet.')}")
    for step in state["steps"]:
        _print_setup_step(step, symbols.get(step["status"], "INFO"))
    print(f"Ready to start: {'yes' if state['ready'] else 'no'}")
    return 0 if state["ready"] else 1


def _cmd_vm_backup(context: AppContext, args: argparse.Namespace) -> int:
    action = args.backup_command
    if action == "list":
        payload = context.backups_payload()
        if args.json:
            print(json.dumps({"ok": True, **payload}, indent=2, ensure_ascii=False))
            return 0
        items = payload["backups"]
        if not items:
            print("No VM disk backups yet. Run: macrunner vm backup create")
            return 0
        print(f"{'ID':<21}  {'Name':<32}  {'Size':>10}  Created")
        for item in items:
            print(f"{item['id']:<21}  {str(item.get('label') or '')[:32]:<32}  {format_bytes(item.get('bytes')):>10}  {item.get('created_at') or ''}")
        return 0
    if action == "create":
        backup = context.backups.create(getattr(args, "label", None))
        if args.json:
            print(json.dumps({"ok": True, "backup": backup, **context.backups_payload()}, indent=2, ensure_ascii=False))
            return 0
        print(f"Created VM disk backup {backup['id']}: {backup['label']} ({format_bytes(backup['bytes'])}).")
        print(f"Folder: {context.backups.backups_dir / backup['id']}")
        return 0
    if action == "restore":
        result = context.backups.restore(args.id)
        if args.json:
            print(json.dumps({"ok": True, **result, **context.backups_payload()}, indent=2, ensure_ascii=False))
            return 0
        restored = result["restored"]
        print(f"Restored the macOS disk from backup {restored['id']} ({restored['label']}).")
        safety = result.get("safety_backup")
        if safety:
            print(f"Saved the previous disk as safety backup {safety['id']}.")
        return 0
    if action == "remove":
        removed = context.backups.remove(args.id)
        if args.json:
            print(json.dumps({"ok": True, "removed_backup": removed, **context.backups_payload()}, indent=2, ensure_ascii=False))
            return 0
        print(f"Removed VM disk backup {removed['id']} ({removed['label']}).")
        return 0
    return 2


def cmd_vm(args: argparse.Namespace) -> int:
    context = _context()
    action = args.vm_command
    if action == "backup":
        return _cmd_vm_backup(context, args)
    if action == "setup":
        return _cmd_vm_setup(context, args)
    if action == "setup-status":
        return _cmd_vm_setup_status(context, args)
    if action == "start":
        result = context.runtime.start_vm()
        if result.get("already_running"):
            print(f"The VM is already running (process {result.get('pid')}).")
        else:
            print(f"Started the macOS VM (process {result.get('pid')}). Log: {result.get('log_path')}")
        return 0
    if action == "stop":
        result = context.runtime.stop_vm()
        print("Stopped the macOS VM." if result.get("was_running") else "The VM was not running.")
        return 0
    if action == "status":
        state = context.qemu.status()
        print("running" if state["running"] else "stopped")
        if state["running"]:
            print(f"pid: {state['pid']}")
            print(f"started: {state['started_at']}")
        print(f"log: {state['log_path']}")
        return 0
    if action == "logs":
        print(context.qemu.logs(args.lines) or "(no VM log output yet)")
        return 0
    if action == "command":
        print(context.qemu.command_preview())
        return 0
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="macrunner", description="Install and run macOS apps from Windows through a local macOS VM (remote Mac optional).")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Start the MacRunner web app (default command)")
    serve.add_argument("--host", default=os.environ.get("MACRUNNER_HOST", "127.0.0.1"), help="Address to listen on (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=int(os.environ.get("MACRUNNER_PORT", str(DEFAULT_PORT))), help=f"Port to listen on (default: {DEFAULT_PORT})")
    serve.add_argument("--no-browser", action="store_true", help="Do not open the web browser")
    serve.set_defaults(func=cmd_serve)

    install = sub.add_parser("install", help="Install a .dmg, .zip, or .app into the library")
    install.add_argument("path", help="Path to a DMG, ZIP, or .app bundle")
    install.add_argument("--json", action="store_true", help="Print the result as JSON")
    install.set_defaults(func=cmd_install)

    list_cmd = sub.add_parser("list", help="List installed apps")
    list_cmd.add_argument("--json", action="store_true", help="Print JSON")
    list_cmd.set_defaults(func=cmd_list)

    launch = sub.add_parser("launch", help="Launch an installed app on the Mac")
    launch.add_argument("app", help="App id, name, or bundle id")
    launch.set_defaults(func=cmd_launch)

    quit_cmd = sub.add_parser("quit", help="Quit a running app on the Mac")
    quit_cmd.add_argument("app", help="App id, name, or bundle id")
    quit_cmd.set_defaults(func=cmd_quit)

    remove = sub.add_parser("remove", help="Remove an app from this PC and the Mac")
    remove.add_argument("app", help="App id, name, or bundle id")
    remove.add_argument("--yes", "-y", action="store_true", help="Do not ask for confirmation")
    remove.set_defaults(func=cmd_remove)

    doctor = sub.add_parser("doctor", help="Check MacRunner, DMG tools, SSH, QEMU, and the Mac connection")
    doctor.add_argument("--json", action="store_true", help="Print JSON")
    doctor.set_defaults(func=cmd_doctor)

    diagnostics = sub.add_parser("diagnostics", help="Print a redacted diagnostic report as JSON")
    diagnostics.set_defaults(func=cmd_diagnostics)

    runtime = sub.add_parser("runtime", help="Test or inspect the configured Mac runtime")
    runtime_sub = runtime.add_subparsers(dest="runtime_command", required=True)
    runtime_test = runtime_sub.add_parser("test", help="Test the connection to the Mac or VM")
    runtime_test.set_defaults(func=cmd_runtime)
    runtime_status = runtime_sub.add_parser("status", help="Print runtime status as JSON")
    runtime_status.set_defaults(func=cmd_runtime)
    runtime_ssh_key = runtime_sub.add_parser("ssh-key", help="Create or show the SSH key MacRunner uses for the Mac")
    runtime_ssh_key.add_argument("--json", action="store_true", help="Print JSON")
    runtime_ssh_key.set_defaults(func=cmd_runtime)

    vm = sub.add_parser("vm", help="Control the managed QEMU macOS VM")
    vm_sub = vm.add_subparsers(dest="vm_command", required=True)
    for name, help_text in (("start", "Start the VM"), ("stop", "Stop the VM"), ("status", "Show VM status"), ("command", "Show the QEMU command (OSK hidden)")):
        vm_sub.add_parser(name, help=help_text).set_defaults(func=cmd_vm)
    vm_logs = vm_sub.add_parser("logs", help="Show recent VM log lines")
    vm_logs.add_argument("--lines", type=int, default=80)
    vm_logs.set_defaults(func=cmd_vm)
    vm_setup = vm_sub.add_parser("setup", help="Download and prepare QEMU, OpenCore, the macOS recovery image, disk, and OSK")
    vm_setup.add_argument("--macos", choices=("sonoma", "sequoia", "tahoe"), default=None, help="macOS version to download (default: macOS Sonoma, or the last version used)")
    vm_setup.add_argument("--disk-gb", type=int, default=None, help=f"Size of a new macOS disk in GB (default: {DEFAULT_DISK_GB}; an existing disk is kept)")
    vm_setup.add_argument("--force", action="store_true", help="Download tools and recovery image again; the existing macOS disk is kept")
    vm_setup.add_argument("--json", action="store_true", help="Print the final setup state as JSON")
    vm_setup.set_defaults(func=cmd_vm)
    vm_setup_status = vm_sub.add_parser("setup-status", help="Show the VM setup steps and readiness")
    vm_setup_status.add_argument("--json", action="store_true", help="Print JSON")
    vm_setup_status.set_defaults(func=cmd_vm)
    vm_backup = vm_sub.add_parser("backup", help="Create, list, restore, or remove VM disk backups")
    backup_sub = vm_backup.add_subparsers(dest="backup_command", required=True)
    backup_list = backup_sub.add_parser("list", help="List VM disk backups")
    backup_list.add_argument("--json", action="store_true", help="Print JSON")
    backup_list.set_defaults(func=cmd_vm)
    backup_create = backup_sub.add_parser("create", help="Copy the stopped macOS disk to a new backup")
    backup_create.add_argument("--label", default=None, help="Backup name (default: current date and time)")
    backup_create.add_argument("--json", action="store_true", help="Print JSON")
    backup_create.set_defaults(func=cmd_vm)
    backup_restore = backup_sub.add_parser("restore", help="Replace the stopped macOS disk with a backup")
    backup_restore.add_argument("id", help="Backup ID from `macrunner vm backup list`")
    backup_restore.add_argument("--json", action="store_true", help="Print JSON")
    backup_restore.set_defaults(func=cmd_vm)
    backup_remove = backup_sub.add_parser("remove", help="Delete a saved VM disk backup")
    backup_remove.add_argument("id", help="Backup ID from `macrunner vm backup list`")
    backup_remove.add_argument("--json", action="store_true", help="Print JSON")
    backup_remove.set_defaults(func=cmd_vm)

    version = sub.add_parser("version", help="Print the MacRunner version")
    version.set_defaults(func=lambda _args: (print(__version__), 0)[1])

    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        args_list = ["serve"]
    elif args_list[0] not in COMMANDS and args_list[0] not in ("-h", "--help", "--version"):
        # Allow `macrunner --port 3000` as a shortcut for serve.
        args_list = ["serve"] + args_list
    parser = build_parser()
    args = parser.parse_args(args_list)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except AppError as exc:
        _print_error(exc.message)
        return 1
    except KeyboardInterrupt:
        print("", file=sys.stderr)
        return 130
    except OSError as exc:
        _print_error(str(exc))
        return 1
