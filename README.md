# MacRunner
** Contributors, ensure you create a new branch before working on changes / enhancements, NEVER edit the main branch directly. Everything must run through PR **
MacRunner lets you install and run macOS apps from Windows. It keeps a library of `.dmg`, `.zip`, and `.app` sources and runs them inside a real macOS virtual machine on your PC, built on QEMU. A real Mac over SSH is available as an optional second mode.

> **Important:** Mac apps need macOS. MacRunner does not run macOS binaries directly on Windows. The local mode boots macOS in a QEMU virtual machine and brings only the screen and input to Windows. Apple's software license permits macOS on Apple-branded hardware only. You are responsible for using macOS in line with Apple's terms.

## Quick start (Windows 10 or 11, 64-bit)

1. Download or clone this folder and extract it if it is a ZIP file.
2. Double-click **`install.cmd`**. The installer works for your user and does not need administrator rights. It:
   - copies MacRunner to `%LOCALAPPDATA%\Programs\MacRunner`;
   - finds Python 3.10 or newer, or installs Python 3.12 for you with winget;
   - adds a `macrunner` command to your user PATH and an uninstall entry to Windows Settings → Apps;
   - creates Start Menu and desktop shortcuts;
   - checks for 7-Zip (needed to unpack QEMU and read DMG files) and tries to install it with winget;
   - installs `smoke-test.cmd`, which checks Python, 7-Zip, WHPX, and VM setup readiness;
   - starts MacRunner and opens `http://127.0.0.1:3000/` in your browser.
3. Open **Runtime** and click **Prepare macOS VM**. Choose a macOS version and disk size, then click **Prepare macOS VM**. Setup runs in the background and takes about 1 GB of downloads on the first run.
4. When setup finishes, click **Start VM**, then **Connect to display**. The first boot shows the OpenCore boot menu: choose the macOS installer entry to open **macOS Recovery**. In Disk Utility, erase the largest disk (the QEMU HARDDISK) as APFS with GUID Partition Map, then install macOS.
5. After macOS starts, create your macOS user (for example `macrunner`). Turn on **Remote Login** in System Settings → General → Sharing and add your SSH public key to `~/.ssh/authorized_keys` inside the VM. Set the same user name and your private key path in Runtime → Mac login.
6. Drop a `.dmg`, `.zip`, or `.app` onto **Install an app**. Start it from **Library**.

### Requirements

- Windows 10 or 11, 64-bit, with hardware virtualization turned on in the BIOS/UEFI.
- **Windows Hypervisor Platform** turned on. In an administrator terminal:
  ```
  dism /online /enable-feature /featurename:HypervisorPlatform /all /norestart
  ```
  Then restart your PC. You can also use **Turn Windows features on or off**. Run `macrunner doctor` to check your PC.
- 8 GB of RAM or more (the VM uses 8 GB and 4 CPU cores by default).
- About 20 GB of free disk space. The 80 GB QEMU disk grows only as macOS uses it.
- Internet access for the first setup: QEMU is about 190 MB, and the Apple recovery image is about 750 MB.

### Check your PC with the smoke test

Run **`smoke-test.cmd`** from the MacRunner folder, or `%LOCALAPPDATA%\Programs\MacRunner\smoke-test.cmd` after install. It checks:

- Windows 10 or 11, 64-bit;
- Python 3.10 or newer and the MacRunner program files;
- 7-Zip;
- Windows Hypervisor Platform (WHPX);
- VM setup readiness: QEMU, OpenCore, macOS recovery image, disk, OVMF firmware, and the Apple OSK.

Every check prints **PASS** or **FAIL**, with a **Fix:** line for each failure. The exit code is 0 only when every check passes. Set `MACRUNNER_NO_PAUSE=1` to stop `smoke-test.cmd` from waiting for a key press.

## What automatic VM setup does

The **Prepare macOS VM** button (or `macrunner vm setup`) runs these steps:

1. **QEMU:** uses a QEMU that is already installed on your PC (your saved QEMU folder, `C:\Program Files\qemu`, or `PATH`) or the copy MacRunner prepared earlier. If it finds none, it downloads the newest Windows build from `qemu.weilnetz.de` (with a pinned fallback), checks its SHA-512, and unpacks `qemu-system-x86_64.exe`, `qemu-img.exe`, the DLLs, and `share/` with 7-Zip.
2. **OpenCore boot disk:** downloads OpenCore 1.0.8, Lilu 1.7.2, VirtualSMC 1.3.8, and WhateverGreen 1.7.1 (all checked with SHA-256), builds a `config.plist` from OpenCore's official sample, adds a small `AppleMCEReporterDisabler.kext`, and writes a 32.75 MiB FAT32 `OpenCore.img`. It also creates the matching `OVMF_VARS.fd` for QEMU's OVMF firmware.
3. **macOS recovery image:** asks Apple's public recovery service for macOS Sonoma (14), Sequoia (15), or Tahoe (26), verifies Apple's chunk-list signature and every chunk's SHA-256, then converts `BaseSystem.dmg` to the raw `BaseSystem.img` that QEMU needs.
4. **Disk:** creates a sparse qcow2 disk when one does not exist. Setup never deletes or erases an existing macOS disk, even with **Download everything again** (`--force`).
5. **Settings:** switches the runtime to **On this PC**, saves every path, and sets the default Apple SMC OSK if you have not set your own. A custom OSK is always kept, the OSK is never shown in command previews or logs, and running setup again keeps it. Changing the macOS version downloads only the new recovery image.

Progress, logs, and errors are shown in the app and in `macrunner vm setup-status`. You can close the window while setup runs, cancel it, or run it again later; finished downloads are reused. To change options after setup, open the setup dialog, expand **Setup details, options, and log**, pick the options, and click **Prepare again**. Stop the VM first: setup refuses to run while the VM is on.

Before setup starts, MacRunner runs readiness checks: free disk space, memory, CPU cores, accelerator, and 7-Zip. Low disk space stops setup with a clear fix. Other warnings appear in the setup card and dialog and do not stop setup. Setup also stops before QEMU downloads if 7-Zip is missing.

## Optional: Remote Mac

Open **Runtime → Remote Mac** to use a real Mac or another macOS VM instead of the local VM. MacRunner uses the OpenSSH client (`ssh`, `scp`) with key login (it never asks for a password) and connects to Screen Sharing/VNC on port 5900 by default. Set the host, SSH port, user, private key path, and VNC port in Runtime.

## SSH key and first-boot checklist

In **Runtime → Mac login**, click **Create SSH key** (or run `macrunner runtime ssh-key`). MacRunner creates an ed25519 key in `<data folder>/ssh/macrunner_ed25519`, never overwrites an existing key, saves the private key path in Runtime settings, and shows the public key line. Copy that line into `~/.ssh/authorized_keys` inside macOS. The **First-boot checklist** on the Runtime page tracks four steps: VM files ready, VM running, SSH key ready, and SSH online.

## VM disk backups

The **VM disk backups** card on the Runtime page (or `macrunner vm backup ...`) copies the stopped macOS disk to `<data folder>/vm/backups/<id>/`. Create, list, restore, and delete backups from the card or the command line. Backups need the VM to be stopped and setup idle. Restoring replaces the macOS disk with the backup and first saves the current disk as an automatic safety backup. The disk format must match the backup. A full backup can be large because it copies the whole disk.

## Diagnostics

Click **Copy diagnostics** on the Runtime page or run `macrunner diagnostics` to get a JSON report with the version, platform, runtime status, settings, doctor checks, setup state, masked QEMU command and log, backups, and SSH key status. The report hides the Apple OSK, private SSH keys, and uploaded files. It helps when you ask for support.

## Install sources

- **DMG:** the original `.dmg` is best. MacRunner keeps the image intact and mounts it inside macOS, so icons, signatures, and links stay valid.
- **ZIP:** extracted and installed from the app bundle inside it.
- **APP:** a macOS `.app` folder, uploaded from the browser (folders are supported).

## Command line

```
python -m macrunner serve [--host 127.0.0.1] [--port 3000] [--no-browser]
python -m macrunner vm setup [--macos sonoma|sequoia|tahoe] [--disk-gb 80] [--force] [--json]
python -m macrunner vm setup-status [--json]
python -m macrunner vm start | stop | status | logs | command
python -m macrunner vm backup list [--json]
python -m macrunner vm backup create [--label NAME] [--json]
python -m macrunner vm backup restore <id> [--json]
python -m macrunner vm backup remove <id> [--json]
python -m macrunner install <path> [--json]
python -m macrunner list [--json]
python -m macrunner launch <app> | quit <app>
python -m macrunner remove <app> [-y]
python -m macrunner doctor [--json]
python -m macrunner diagnostics
python -m macrunner runtime status | test | ssh-key [--json]
```

After `install.cmd`, the `macrunner` command works in a new terminal. Lines like these also work without installing:

```
python -m macrunner serve
python -m macrunner vm setup
```

## Files and folders

| What | Where |
| --- | --- |
| Program files (installed) | `%LOCALAPPDATA%\Programs\MacRunner` |
| Data folder | `%LOCALAPPDATA%\MacRunner` (override with `MACRUNNER_HOME`) |
| Installed apps | `%LOCALAPPDATA%\MacRunner\apps` |
| VM files (QEMU, OpenCore, recovery, disk) | `%LOCALAPPDATA%\MacRunner\vm` |
| VM disk backups | `%LOCALAPPDATA%\MacRunner\vm\backups` |
| Managed SSH key | `%LOCALAPPDATA%\MacRunner\ssh` (private key stays on this PC) |
| Tools and downloads | `%LOCALAPPDATA%\MacRunner\tools` |
| Smoke test (installed) | `%LOCALAPPDATA%\Programs\MacRunner\smoke-test.cmd` |

To remove MacRunner, open **Settings → Apps → MacRunner → Uninstall**, or run `uninstall.cmd`. The uninstaller stops MacRunner and its VM first. Your apps, macOS disk, and settings stay by default. Run `uninstall.cmd -PurgeData` to remove them too. If the macOS VM is still running, stop it first or run `uninstall.cmd -Force`. Running `install.cmd` again updates the program files and keeps your data.

## Tests and development

MacRunner needs only Python 3.10 or newer; the backend uses the standard library and the frontend uses plain ES modules with vendored noVNC and fonts.

```
python3 -m unittest discover -s tests
```

Set `OCVALIDATE` to an OpenCore `ocvalidate` binary to also check the generated `config.plist`:

```
OCVALIDATE=/path/to/ocvalidate python3 -m unittest discover -s tests
```

The test suite covers the FAT32 writer (with an independent FAT32 reader), the OVMF variable store, the OpenCore config and boot image, the Apple recovery protocol and download checks (with a mock server), the provisioner steps and readiness checks, SSH key creation, VM disk backups, diagnostics redaction, the QEMU command line, the HTTP API, and static and PowerShell helper checks for the Windows scripts. It does not boot macOS: a real first boot needs a Windows PC with Windows Hypervisor Platform and takes several minutes. The Windows scripts target Windows PowerShell 5.1 (the version that ships with Windows 10 and 11). Run `smoke-test.cmd` on Windows to check the real PC.

### Project layout

- `macrunner/` backend package (`provision.py` runs the automatic VM setup; `qemu.py` builds the QEMU command; `opencore.py`, `fatimg.py`, `macrecovery.py` build the boot disk and fetch Apple's image).
- `macrunner/static/` web interface (`app.js`, `styles.css`, `index.html`) and vendored assets.
- `install.cmd`, `install.ps1`, `uninstall.cmd`, `uninstall.ps1`, `smoke-test.cmd`, `smoke-test.ps1` Windows installer, uninstaller, and smoke test.
- `docs/SETUP.md` detailed setup, first macOS install, OSK, and troubleshooting guide.
- `tests/` automated tests.

## Third-party software

MacRunner downloads and uses QEMU, OpenCorePkg, Lilu, VirtualSMC, WhateverGreen, Apple's recovery images, 7-Zip (if installed), and includes noVNC and open fonts in `macrunner/static`. Each component keeps its own license; see the project sites for details.
