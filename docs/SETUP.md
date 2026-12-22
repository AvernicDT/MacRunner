# MacRunner setup guide

This guide covers the Windows installer, the automatic macOS VM setup, the first macOS installation inside the VM, the Apple OSK, and common problems.

## 1. Before you start

You need:

- **Windows 10 or 11, 64-bit.** The automatic VM presets target Windows. The library and the remote-Mac mode also run on macOS and Linux.
- **Hardware virtualization** turned on in the BIOS/UEFI (Intel VT-x or AMD-V). Most PCs have it on; if QEMU reports that WHPX is not available, check this first.
- **Windows Hypervisor Platform.** Open an administrator terminal and run:
  ```
  dism /online /enable-feature /featurename:HypervisorPlatform /all /norestart
  ```
  Restart the PC after it finishes. You can also tick **Windows Hypervisor Platform** in **Turn Windows features on or off**.
- **RAM and disk:** 8 GB of RAM or more (the VM uses 8 GB by default), and about 20 GB of free disk space. The 80 GB QEMU disk is sparse and grows as macOS stores data.
- **Internet:** the first setup downloads about 1 GB (QEMU ~190 MB, Apple recovery image ~750 MB, OpenCore and kexts ~10 MB).
- **Python 3.10+** and **7-Zip**: `install.cmd` finds or installs both for you when winget is available.

Test the PC at any time with:

```
macrunner doctor
```

The Doctor panel in the app (or `macrunner doctor --json`) lists what works and what needs a fix. If you need help, click **Copy diagnostics** on the Runtime page or run `macrunner diagnostics`. The JSON report hides the Apple OSK, private SSH keys, and uploaded files.

For a quick pass/fail check, run the smoke test from the MacRunner folder (or `%LOCALAPPDATA%\Programs\MacRunner\smoke-test.cmd` after install):

```
smoke-test.cmd
```

It checks Windows 10/11 64-bit, Python 3.10+, the MacRunner files, 7-Zip, Windows Hypervisor Platform (WHPX), and VM setup readiness (QEMU, OpenCore, macOS recovery image, disk, OVMF firmware, Apple OSK). Each check prints **PASS** or **FAIL** with a **Fix:** line for failures. The exit code is 0 only when every check passes. Set `MACRUNNER_NO_PAUSE=1` to skip the final key press.

## 2. Install MacRunner on Windows

1. Extract the MacRunner folder if it came as a ZIP file.
2. Double-click **`install.cmd`**. It runs `install.ps1` for the current user; no administrator rights are needed for the app itself.
   - Program files go to `%LOCALAPPDATA%\Programs\MacRunner` (change it with `install.cmd -InstallDir "D:\Apps\MacRunner"`).
   - If Python 3.10+ is missing, the installer runs `winget install Python.Python.3.12` for your user. If winget is missing or fails, install Python from python.org (tick **Add python.exe to PATH**) and run `install.cmd` again.
   - If 7-Zip is missing, the installer tries `winget install 7zip.7zip`. Windows may ask for permission. If that is skipped or fails, install 7-Zip from 7-zip.org; MacRunner needs it to unpack QEMU and to read DMG files on Windows.
   - It adds `%LOCALAPPDATA%\Programs\MacRunner\bin` to your user PATH, so a new terminal can run `macrunner ...`.
   - It creates **MacRunner** shortcuts in the Start Menu and on the desktop, plus **Uninstall MacRunner** in the Start Menu.
   - It adds **MacRunner** to **Settings → Apps** so you can uninstall it like other apps.
   - It installs `smoke-test.cmd` and `smoke-test.ps1` in the program folder for quick pass/fail checks.
   - It starts MacRunner in the background and opens `http://127.0.0.1:3000/` in your browser.
3. Useful installer switches: `-NoShortcuts`, `-NoDesktopShortcut`, `-No7Zip`, `-NoPath`, `-NoLaunch`, `-InstallDir <folder>`. Example:
   ```
   install.cmd -NoDesktopShortcut -NoLaunch
   ```
   Set `MACRUNNER_NO_PAUSE=1` to stop `install.cmd` from waiting for a key press.

MacRunner stores data separately from the program files: `%LOCALAPPDATA%\MacRunner` by default (set `MACRUNNER_HOME` to change it). Reinstalling keeps this data.

### Start without the installer

```
python -m macrunner serve
```

Then open `http://127.0.0.1:3000/`. Use `--host` / `--port` for another address or port.

## 3. Prepare the macOS VM automatically

1. Open **Runtime**.
2. In the **Local macOS VM** card, click **Prepare macOS VM**.
3. Pick a version:
   - **macOS Sonoma 14** (recommended for most Intel Mac apps),
   - **macOS Sequoia 15**,
   - **macOS Tahoe 26**.
4. Pick the size of a **new** disk (64 GB, 80 GB, 128 GB, or a value from 32 to 1024 GB). This size is used only when no disk exists yet.
5. Click **Prepare macOS VM**. Setup runs in the background; you can close the dialog, keep using MacRunner, or cancel with **Cancel setup**.

Before setup starts, MacRunner checks free disk space, memory, CPU cores, the accelerator, and 7-Zip. Less than 512 MB free stops setup with a fix. Less than 6 GB free, a large VM memory or core count, a mismatched accelerator, or missing 7-Zip shows a warning in the Local macOS VM card and the setup dialog; warnings do not stop setup, except that QEMU download stops with a clear message when 7-Zip is missing. Run `macrunner vm setup-status` to see the same checks as JSON.

The same flow is available on the command line:

```
macrunner vm setup
macrunner vm setup --macos sequoia --disk-gb 96
macrunner vm setup-status
```

### What each step does

| Step | What MacRunner does | Where files go |
| --- | --- | --- |
| QEMU emulator | Looks for a usable QEMU that is already installed (the saved QEMU folder, `C:\Program Files\qemu`, or `PATH`) or the copy MacRunner prepared before. If it finds none, downloads the newest `qemu-w64-setup-YYYYMMDD.exe` from `qemu.weilnetz.de` (with a pinned fallback and SHA-512 check) and unpacks it with 7-Zip. | The detected QEMU folder is saved; otherwise `tools/qemu/` (`qemu-system-x86_64.exe`, `qemu-img.exe`, DLLs, `share/edk2-x86_64-code.fd`) |
| OpenCore boot files | Downloads OpenCore 1.0.8, Lilu 1.7.2, VirtualSMC 1.3.8, WhateverGreen 1.7.1 (SHA-256 checked), builds the configuration, adds a codeless `AppleMCEReporterDisabler.kext`, and writes `OpenCore.img` (FAT32). Creates `OVMF_VARS.fd`. | `vm/OpenCore.img`, `vm/OpenCore/`, `vm/OVMF_VARS.fd`, `tools/cache/` |
| macOS recovery image | Contacts Apple's recovery server for the chosen version, downloads the chunk list and verifies Apple's RSA signature, downloads `BaseSystem.dmg` and checks every chunk, then converts it to raw `BaseSystem.img` with `qemu-img`. The `.dmg` and chunk list are deleted after a good conversion. | `vm/BaseSystem.img`, `vm/recovery.json` |
| macOS disk | Runs `qemu-img create -f qcow2` for a new sparse disk. An existing `macOS.qcow2` is always kept and is never deleted by setup, not even with Force. | `vm/macOS.qcow2` |
| VM settings | Switches the runtime to **On this PC**, saves the paths, updates an old CPU model, and sets the default OSK if none is set. | `config.json` |

Setup state and the last 80 log lines are kept in `vm/setup_state.json`, so closing the app and reopening it still shows progress or the last error.

### Reusing, changing versions, and Force

- To change options after setup is ready, click **Re-prepare** on the Runtime page (or **Prepare again** in the ready dialog), expand **Setup details, options, and log**, choose options, and click **Prepare again**. Setup is refused while the VM is running; stop the VM first.
- Running setup again reuses QEMU, OpenCore, the verified recovery image, and the existing disk when they are already present.
- Changing the macOS version downloads and converts only the new recovery image. The main disk is untouched, and the current recovery installer keeps working until the new one is ready.
- **Download everything again** (`--force`) downloads QEMU, OpenCore, and the recovery image again and rebuilds `OVMF_VARS.fd`. It keeps the existing macOS disk, keeps your OSK, and keeps the current recovery installer until the new one is ready.
- If a QEMU or OpenCore download stops, the next run resumes its `.part` file when the server supports it. The Apple recovery download starts again if it is interrupted; a download that already passed its checks is reused.
- If an existing `vm/macOS.qcow2` is not a qcow2 file, setup stops with a message instead of deleting it.

### The Apple OSK

macOS checks an Apple SMC key (the "OSK") when it boots. MacRunner uses the well-known 64-character OSK published by the OSX-KVM project when you have not set one:

```
ourhardworkbythesewordsguardedpleasedontsteal(c)AppleComputerInc
```

It is stored in `config.json` and is never written to logs or shown in the command preview. To use your own OSK, open **Runtime**, scroll to **Runtime settings → On this PC**, and enter it in the **Apple OSK** field. Setup keeps a custom OSK and only fills in the default when the field is empty.

## 4. Start the VM and install macOS (first boot only)

1. After setup says the VM is ready, click **Start VM**.
2. Click **Connect** to open the display. QEMU runs headless and MacRunner streams its VNC screen to the browser.
3. The first boot shows the OpenCore boot menu. Choose the macOS installer entry to start **macOS Recovery**. The first start can take a minute.
4. In macOS Recovery:
   - Open **Disk Utility**.
   - Choose **View → Show All Devices**.
   - Select the QEMU hard disk (the largest disk, usually about your chosen size) and click **Erase**.
   - Name it `Macintosh HD`, format **APFS**, scheme **GUID Partition Map**, then erase.
   - Close Disk Utility and choose **Reinstall macOS**, then pick that disk.
5. When installation finishes, macOS restarts into Setup Assistant. Create your account (for example `macrunner`, which matches the default SSH user in MacRunner).

The macOS disk keeps its state between runs. Later starts boot straight into macOS from OpenCore, so you do not need to install it again. The recovery image stays available for reinstalling.

### Let MacRunner manage apps inside macOS

Installing and launching apps in the VM uses SSH into `127.0.0.1:2222`, which QEMU forwards to port 22 in macOS. MacRunner logs in with keys only (no password prompt).

1. In macOS, open **System Settings → General → Sharing** and turn on **Remote Login**.
2. In MacRunner, open **Runtime → Mac login** and click **Create SSH key** (or run `macrunner runtime ssh-key`). MacRunner creates an ed25519 key in `<data folder>/ssh/macrunner_ed25519`, never overwrites an existing key, saves the private key path in Runtime settings, and shows the public key line. Click **Copy**.
3. Inside macOS, add that public key line to `~/.ssh/authorized_keys` for your macOS user (for example in Terminal inside the VM).
4. In **Runtime → Mac login**, check the user name (default `macrunner`). The private key path is already saved by **Create SSH key**; change it only if you use a different key.
5. Click **Test connection** (or run `macrunner runtime test`). When it shows online, use **Install an app** and **Library** as usual.

The **First-boot checklist** on the Runtime page tracks these steps: VM files ready, VM running, SSH key ready, and SSH online. You can also paste a public key that you made by hand.

Without SSH, the VM screen still works and you can use macOS by hand, but MacRunner cannot copy apps into it.

## 5. Remote Mac (optional secondary mode)

If you already have a real Mac (or another macOS VM), open **Runtime → Remote Mac**:

- On the Mac: turn on **Remote Login** (SSH) and **Screen Sharing** (VNC, port 5900 by default).
- In MacRunner, click **Create SSH key** in **Runtime → Mac login** (or run `macrunner runtime ssh-key`), then add the public key line to `~/.ssh/authorized_keys` on the Mac.
- In MacRunner: choose **Remote Mac**, enter the host, SSH port (22), user, private key path (saved by **Create SSH key**), VNC host/port, and save.
- Use **Test connection** to check.

The local QEMU VM is the default and does not need a second computer. Remote mode uses the OpenSSH client from Windows (`ssh.exe`, `scp.exe`); enable the **OpenSSH Client** optional feature if `macrunner doctor` says it is missing.

## 6. VM disk backups

Use **VM disk backups** on the Runtime page, or the command line, to save a copy of the macOS disk before you update macOS or make a major change:

```
macrunner vm backup create [--label "Before update"]
macrunner vm backup list [--json]
macrunner vm backup restore <id>
macrunner vm backup remove <id>
```

- Backups go to `<data folder>/vm/backups/<id>/` with the disk copy and a `meta.json` file.
- Stop the VM and wait for setup to finish before you create or restore a backup. MacRunner refuses with a clear message if either is active.
- **Restore** replaces the current macOS disk with the backup. Before it replaces the disk, MacRunner saves the current disk as an automatic safety backup labeled `Before restore <id>`. You can delete that safety backup later.
- The current disk format must match the backup format. MacRunner refuses a restore when they differ.
- Backups copy the whole disk, so they can be large. Delete backups you no longer need.

## 7. Troubleshooting

| Problem | Fix |
| --- | --- |
| `smoke-test.cmd` reports a FAIL | Read the **Fix:** line under that check. For WHPX, run the `dism` command as administrator and restart. For Python or 7-Zip, run `install.cmd` again. For VM setup, click **Prepare macOS VM**. |
| Setup stops with “Setup needs attention” or free disk space error | Free at least 6 GB on the drive that holds the MacRunner data folder, then try setup again. The setup card and dialog show the failed check and the fix. |
| `macrunner doctor` says QEMU is missing | In the app, open Runtime and click **Prepare macOS VM**. The installer does not bundle QEMU. |
| Setup stops with a 7-Zip message | Install 7-Zip from 7-zip.org (or run `install.cmd` again) and click **Try setup again**. You can also set `MACRUNNER_7Z` to the full path of `7z.exe`. |
| QEMU exits at once with a WHPX or accelerator error | Turn on **Windows Hypervisor Platform**, check that virtualization is enabled in the BIOS/UEFI, and restart. On a PC without WHPX you can set the accelerator to `tcg` in Runtime settings; it is much slower. |
| Setup fails at the recovery step | Check your Internet connection and try again. Apple's server occasionally returns errors; verified parts are reused. Choosing another macOS version also works. |
| First boot shows a black screen or shell prompt | Wait a minute. If nothing changes, read the **QEMU log** at the bottom of the Runtime page. Make sure the OpenCore image, OVMF files, recovery image, disk, and OSK all show ready in Doctor. |
| macOS installer does not list a disk | In Disk Utility use **View → Show All Devices**, select the QEMU HARDDISK, and erase it as APFS with GUID Partition Map. |
| Setup says the disk is not qcow2 | MacRunner will never delete an existing disk. Rename or move that `macOS.qcow2` file, then run setup again. |
| VM starts but MacRunner says SSH is offline | Inside macOS, turn on Remote Login, add your public key to `~/.ssh/authorized_keys`, and set the user and key path in Runtime → Mac login. |
| Browser does not open the app | Open `http://127.0.0.1:3000/` yourself. If port 3000 is busy, run `macrunner serve --port 3001`. |
| Need to start over with downloads | Run setup with **Download everything again** (`macrunner vm setup --force`) or delete the files under `%LOCALAPPDATA%\MacRunner\tools\cache` and `%LOCALAPPDATA%\MacRunner\vm` except `macOS.qcow2` and `backups`. |

The QEMU command preview and the QEMU log in Runtime both hide the OSK automatically. For support, click **Copy diagnostics** on the Runtime page or run `macrunner diagnostics`. The report hides the OSK, private SSH keys, and uploaded files.

## 8. Uninstall

Open **Settings → Apps → MacRunner → Uninstall**, or run `uninstall.cmd` from the Start Menu or the folder you installed from.

- The uninstaller stops the MacRunner app, including a server started with the `macrunner` command on the MacRunner port (3000, or `MACRUNNER_PORT` if set). If the macOS VM is running, it first asks MacRunner to stop the VM cleanly. If that fails, stop the VM in the app before uninstalling, or use `uninstall.cmd -Force` (may lose unsaved work inside macOS).
- It removes shortcuts, the `macrunner` PATH entry, the Settings → Apps entry, and the program files. If a file is still locked, it removes the folder after the uninstall window closes. If the folder is still there after a few seconds, delete it yourself.
- `uninstall.cmd` closes without waiting for a key press when it succeeds. It waits for a key press only on errors, unless `MACRUNNER_NO_PAUSE=1` is set.
- Your apps, macOS disk, downloads, and settings stay in `%LOCALAPPDATA%\MacRunner` unless you pass `-PurgeData`:
  ```
  uninstall.cmd -PurgeData
  ```
  Before deleting with `-PurgeData`, the uninstaller checks that the folder looks like MacRunner data and is not a protected folder. If the check fails, it removes nothing. Deleting data cannot be undone.

## 9. Where things are stored

```
%LOCALAPPDATA%\MacRunner\
  config.json            settings (including the Apple OSK)
  vm_state.json          PID of a running QEMU process, while it runs
  apps\                  installed app records and icons
  ssh\
    macrunner_ed25519    private SSH key (stays on this PC)
    macrunner_ed25519.pub  public SSH key line
  vm\
    OpenCore.img         FAT32 OpenCore boot disk
    OpenCore\            unpacked copy of the same EFI files
    OVMF_VARS.fd         UEFI variable store
    BaseSystem.img       raw macOS recovery image
    recovery.json        macOS version, product ID, verification state
    macOS.qcow2          the macOS disk (your data)
    setup_state.json     setup progress and recent log lines
    backups\
      <backup-id>\
        disk.qcow2       copy of the macOS disk
        meta.json        backup name, date, size, and disk format
  tools\
    qemu\                QEMU for Windows
    cache\               downloaded archives (reused by setup)
  logs\                  app and QEMU logs
```
