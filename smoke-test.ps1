<#
.SYNOPSIS
Checks that this Windows PC is ready to run MacRunner and its local macOS VM.

.DESCRIPTION
Runs quick checks and prints PASS or FAIL for each one:
- Windows 10 or 11, 64-bit
- Python 3.10 or newer
- MacRunner program files and Python package
- 7-Zip
- Windows Hypervisor Platform (WHPX)
- VM setup readiness (QEMU, OpenCore, macOS recovery image, disk, OVMF, OSK)

Exit code 0 means every check passed. Exit code 1 means at least one failed.

Run this script with smoke-test.cmd, or from PowerShell:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\smoke-test.ps1

Set MACRUNNER_NO_PAUSE=1 when smoke-test.cmd runs in automation.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$scriptDir = $PSScriptRoot
if (-not $scriptDir) { $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path }

$script:Passed = 0
$script:Failed = 0
$script:Warnings = 0

function Write-Result {
    param(
        [string]$Name,
        [string]$Status,
        [string]$Detail,
        [string]$Fix = ""
    )
    $label = $Status.ToUpperInvariant()
    $color = "White"
    if ($label -eq "PASS") { $color = "Green"; $script:Passed++ }
    elseif ($label -eq "WARN") { $color = "Yellow"; $script:Warnings++ }
    else { $color = "Red"; $script:Failed++ }
    Write-Host ("[{0}] {1}: {2}" -f $label, $Name, $Detail) -ForegroundColor $color
    if ($Fix -and ($label -ne "PASS")) {
        Write-Host ("       Fix: {0}" -f $Fix)
    }
}

function Write-Detail {
    param(
        [string]$Name,
        [bool]$Ok,
        [string]$Detail
    )
    if ($Ok) {
        Write-Host ("         [PASS] {0}: {1}" -f $Name, $Detail) -ForegroundColor Green
    } else {
        Write-Host ("         [FAIL] {0}: {1}" -f $Name, $Detail) -ForegroundColor Yellow
    }
}

function Format-Bytes {
    param([int64]$Bytes)
    if ($Bytes -ge 1GB) { return ("{0:N1} GB" -f ($Bytes / 1GB)) }
    if ($Bytes -ge 1MB) { return ("{0:N1} MB" -f ($Bytes / 1MB)) }
    if ($Bytes -ge 1KB) { return ("{0:N1} KB" -f ($Bytes / 1KB)) }
    return ("{0} bytes" -f $Bytes)
}

function Invoke-Captured {
    param(
        [string]$FilePath,
        [string[]]$Arguments = @()
    )
    # Windows PowerShell 5.1: keep "Continue" so native stderr does not throw.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $lines = @()
    $code = 1
    try {
        $lines = @(& $FilePath @Arguments 2>$null)
        $code = $LASTEXITCODE
    } catch {
        $lines = @("$($_.Exception.Message)")
        $code = 1
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($null -eq $code) { $code = 1 }
    return [pscustomobject]@{ Code = [int]$code; Output = @($lines) }
}

function Invoke-MacRunner {
    param(
        [string]$PythonExe,
        [string[]]$Arguments = @()
    )
    $oldPythonPath = $env:PYTHONPATH
    $separator = [IO.Path]::PathSeparator
    if ($oldPythonPath) {
        $env:PYTHONPATH = "$scriptDir$separator$oldPythonPath"
    } else {
        $env:PYTHONPATH = $scriptDir
    }
    $oldEncoding = $null
    $changedEncoding = $false
    try {
        try {
            $oldEncoding = [Console]::OutputEncoding
            [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
            $changedEncoding = $true
        } catch {
            $changedEncoding = $false
        }
        return (Invoke-Captured -FilePath $PythonExe -Arguments $Arguments)
    } finally {
        if ($changedEncoding -and $oldEncoding) {
            try { [Console]::OutputEncoding = $oldEncoding } catch { Write-Verbose "Could not restore the console encoding." }
        }
        $env:PYTHONPATH = $oldPythonPath
    }
}

function Test-PythonAt {
    param(
        [string]$ExePath,
        [string[]]$Prefix = @()
    )
    if (-not $ExePath) { return $null }
    if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) { return $null }
    # JSON keeps non-ASCII user folder names safe across console code pages.
    $probe = "import json, sys; print(json.dumps({'exe': sys.executable, 'major': sys.version_info[0], 'minor': sys.version_info[1], 'micro': sys.version_info[2]}))"
    $argsList = @($Prefix) + @("-c", $probe)
    $result = Invoke-Captured -FilePath $ExePath -Arguments $argsList
    if ($result.Code -ne 0 -or -not $result.Output) { return $null }
    try {
        $info = (($result.Output | Where-Object { $_ }) -join "`n") | ConvertFrom-Json
    } catch {
        return $null
    }
    $major = 0
    $minor = 0
    if (-not [int]::TryParse([string]$info.major, [ref]$major)) { return $null }
    if (-not [int]::TryParse([string]$info.minor, [ref]$minor)) { return $null }
    if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 10)) { return $null }
    $realExe = [string]$info.exe
    if (-not $realExe -or -not (Test-Path -LiteralPath $realExe -PathType Leaf)) { $realExe = $ExePath }
    return [pscustomobject]@{ Exe = $realExe; Version = "$major.$minor.$([int]$info.micro)" }
}

function Find-Python {
    $markerPath = Join-Path $scriptDir ".macrunner-install"
    if (Test-Path -LiteralPath $markerPath -PathType Leaf) {
        try {
            $marker = Get-Content -LiteralPath $markerPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($marker.python_exe) {
                $info = Test-PythonAt -ExePath ([string]$marker.python_exe)
                if ($info) { return $info }
            }
        } catch {
            Write-Verbose "Could not read the install marker."
        }
    }
    $regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MacRunner"
    try {
        if (Test-Path -LiteralPath $regPath -ErrorAction SilentlyContinue) {
            $props = Get-ItemProperty -Path $regPath -ErrorAction Stop
            if ($props.PythonExe) {
                $info = Test-PythonAt -ExePath ([string]$props.PythonExe)
                if ($info) { return $info }
            }
        }
    } catch {
        Write-Verbose "Could not read the uninstall entry."
    }
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if (-not $launcher) { $launcher = Get-Command py -ErrorAction SilentlyContinue }
    if ($launcher -and $launcher.Source) {
        $info = Test-PythonAt -ExePath $launcher.Source -Prefix @("-3")
        if ($info) { return $info }
    }
    foreach ($name in @("python.exe", "python3.exe", "python", "python3")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($command -and $command.Source) {
            $info = Test-PythonAt -ExePath $command.Source
            if ($info) { return $info }
        }
    }
    $localApp = $env:LOCALAPPDATA
    if (-not $localApp) { $localApp = [Environment]::GetFolderPath("LocalApplicationData") }
    $roots = @()
    if ($localApp) { $roots += (Join-Path $localApp "Programs\Python") }
    if ($env:ProgramFiles) { $roots += (Join-Path $env:ProgramFiles "Python") }
    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
        $folders = Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending
        foreach ($folder in $folders) {
            $exe = Join-Path $folder.FullName "python.exe"
            if (Test-Path -LiteralPath $exe -PathType Leaf) {
                $info = Test-PythonAt -ExePath $exe
                if ($info) { return $info }
            }
        }
    }
    return $null
}

function Find-SevenZip {
    $candidates = @()
    if ($env:MACRUNNER_7Z) { $candidates += $env:MACRUNNER_7Z }
    $userFile = [Environment]::GetEnvironmentVariable("MACRUNNER_7Z", "User")
    if ($userFile) { $candidates += $userFile }
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles "7-Zip\7z.exe") }
    if (${env:ProgramFiles(x86)}) { $candidates += (Join-Path ${env:ProgramFiles(x86)} "7-Zip\7z.exe") }
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs\7-Zip\7z.exe")
        $candidates += (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\7z.exe")
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    }
    foreach ($name in @("7z.exe", "7z")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($command -and $command.Source -and (Test-Path -LiteralPath $command.Source -PathType Leaf)) { return $command.Source }
    }
    return $null
}

# ---------------------------------------------------------------------------

Write-Host ""
Write-Host "MacRunner Windows smoke test" -ForegroundColor Cyan
Write-Host ("Folder: {0}" -f $scriptDir)
Write-Host ""

# 1. Windows version.
$os = [Environment]::OSVersion
$runningOnWindows = ($os.Platform -eq [PlatformID]::Win32NT)
if (-not $runningOnWindows) {
    Write-Result "Windows" "FAIL" ("This PC is not running Windows ({0})." -f $os.VersionString) "Run smoke-test.cmd on Windows 10 or 11, 64-bit."
} elseif (-not [Environment]::Is64BitOperatingSystem) {
    Write-Result "Windows" "FAIL" "This is 32-bit Windows." "Install 64-bit Windows 10 or 11."
} elseif ($os.Version.Major -lt 10) {
    Write-Result "Windows" "FAIL" ("Windows {0} is too old." -f $os.Version) "Use Windows 10 or 11, 64-bit."
} else {
    $winName = "Windows 10"
    if ($os.Version.Build -ge 22000) { $winName = "Windows 11" }
    Write-Result "Windows" "PASS" ("{0}, 64-bit (build {1})." -f $winName, $os.Version.Build)
}

# 2. Python 3.10+.
$python = Find-Python
if (-not $python) {
    Write-Result "Python" "FAIL" "Python 3.10 or newer was not found." "Run install.cmd, or install Python 3.12 from https://www.python.org/downloads/windows/ and tick 'Add python.exe to PATH'."
} else {
    Write-Result "Python" "PASS" ("Python {0} at {1}" -f $python.Version, $python.Exe)
}

# 3. MacRunner files.
$packageDir = Join-Path $scriptDir "macrunner"
if (-not (Test-Path -LiteralPath (Join-Path $packageDir "__init__.py") -PathType Leaf)) {
    Write-Result "MacRunner files" "FAIL" ("The macrunner folder was not found in {0}." -f $scriptDir) "Run smoke-test.cmd from the installed folder or the extracted MacRunner folder."
} elseif (-not $python) {
    Write-Result "MacRunner files" "FAIL" "The MacRunner files exist, but Python is needed to load them." "Install Python 3.10 or newer, then run this test again."
} else {
    $versionResult = Invoke-MacRunner -PythonExe $python.Exe -Arguments @("-X", "utf8", "-m", "macrunner", "version")
    $versionText = (($versionResult.Output | Where-Object { $_ }) -join " ").Trim()
    if ($versionResult.Code -eq 0 -and $versionText) {
        Write-Result "MacRunner files" "PASS" ("MacRunner {0} can start from {1}." -f $versionText, $scriptDir)
    } else {
        $detail = "MacRunner did not start from $scriptDir (exit code $($versionResult.Code))."
        if ($versionText) { $detail = "$detail $versionText" }
        Write-Result "MacRunner files" "FAIL" $detail "Run smoke-test.cmd from the installed folder or the extracted MacRunner folder. If Python was changed, run install.cmd again."
    }
}

# 4. 7-Zip.
$sevenZip = Find-SevenZip
if (-not $sevenZip) {
    Write-Result "7-Zip" "FAIL" "7-Zip was not found." "Install 7-Zip from https://www.7-zip.org/ or run install.cmd. Set MACRUNNER_7Z to the full path of 7z.exe if it is in a custom folder."
} else {
    $zipResult = Invoke-Captured -FilePath $sevenZip -Arguments @("i")
    if ($zipResult.Code -eq 0) {
        $versionLine = $zipResult.Output | Where-Object { $_ -match "7-Zip" } | Select-Object -First 1
        $versionText = "7-Zip"
        if ($versionLine) { $versionText = (([string]$versionLine) -split "\s+:\s+")[0].Trim() }
        Write-Result "7-Zip" "PASS" ("{0} ({1})" -f $versionText, $sevenZip)
    } else {
        Write-Result "7-Zip" "FAIL" ("7-Zip was found at {0} but did not run (exit code {1})." -f $sevenZip, $zipResult.Code) "Install 7-Zip again from https://www.7-zip.org/."
    }
}

# 5. Windows Hypervisor Platform (WHPX).
if (-not $runningOnWindows) {
    Write-Result "WHPX" "FAIL" "Windows Hypervisor Platform is only available on Windows." "Run smoke-test.cmd on Windows 10 or 11."
} else {
    try {
        $feature = Get-CimInstance -ClassName Win32_OptionalFeature -Filter "Name = 'HypervisorPlatform'" -ErrorAction Stop | Select-Object -First 1
        $computer = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop | Select-Object -First 1
        if (-not $feature) {
            Write-Result "WHPX" "FAIL" "The Windows Hypervisor Platform feature was not found." "Turn on 'Windows Hypervisor Platform' in 'Turn Windows features on or off', then restart the PC."
        } else {
            $installState = [int]$feature.InstallState
            if ($installState -eq 1) {
                if ($computer -and ($computer.HypervisorPresent -eq $false)) {
                    Write-Result "WHPX" "FAIL" "Windows Hypervisor Platform is turned on, but the Windows hypervisor is not running." "Restart the PC. If it still fails, run this in an administrator terminal: bcdedit /set hypervisorlaunchtype auto. Then restart again."
                } else {
                    Write-Result "WHPX" "PASS" "Windows Hypervisor Platform is enabled and the Windows hypervisor is running."
                }
            } else {
                $stateText = "unknown"
                if ($installState -eq 2) { $stateText = "disabled" }
                elseif ($installState -eq 3) { $stateText = "not available" }
                Write-Result "WHPX" "FAIL" ("Windows Hypervisor Platform is {0} (state {1})." -f $stateText, $installState) "Open an administrator terminal and run: dism /online /enable-feature /featurename:HypervisorPlatform /all /norestart. Then restart the PC."
            }
        }
    } catch {
        Write-Result "WHPX" "FAIL" ("Could not read the Windows Hypervisor Platform state: {0}" -f $_.Exception.Message) "Open 'Turn Windows features on or off' and make sure 'Windows Hypervisor Platform' is ticked. You can also run: dism /online /enable-feature /featurename:HypervisorPlatform /all /norestart as administrator, then restart."
    }
}

# 6. VM setup readiness.
if (-not $python) {
    Write-Result "VM setup readiness" "FAIL" "Python is missing, so MacRunner cannot check the VM setup." "Install Python 3.10 or newer, then run this test again."
} else {
    $statusResult = Invoke-MacRunner -PythonExe $python.Exe -Arguments @("-X", "utf8", "-m", "macrunner", "vm", "setup-status", "--json")
    $jsonText = (($statusResult.Output | Where-Object { $_ }) -join "`n").Trim()
    $state = $null
    if ($jsonText) {
        try { $state = $jsonText | ConvertFrom-Json } catch { $state = $null }
    }
    if (-not $state) {
        Write-Result "VM setup readiness" "FAIL" ("MacRunner did not return VM setup status (exit code {0}). {1}" -f $statusResult.Code, $jsonText) "Make sure the macrunner folder is next to this script, then run: macrunner vm setup-status"
    } else {
        $checks = $state.checks
        $ready = [bool]$state.ready
        $statusText = [string]$state.status
        $message = [string]$state.message
        $versionText = [string]$state.current_macos_version
        if (-not $versionText) { $versionText = [string]$state.macos_label }
        $versionNames = @{
            "sonoma" = "macOS Sonoma (14)"
            "sequoia" = "macOS Sequoia (15)"
            "tahoe" = "macOS Tahoe (26)"
        }
        $displayVersion = $versionText
        if ($versionNames.ContainsKey($versionText)) { $displayVersion = $versionNames[$versionText] }
        if (-not $displayVersion) { $displayVersion = "macOS" }

        if ($ready) {
            Write-Result "VM setup readiness" "PASS" ("The local macOS VM is ready to start ({0})." -f $displayVersion)
        } elseif ($statusText -eq "running" -or $statusText -eq "canceling") {
            Write-Result "VM setup readiness" "FAIL" ("VM setup is still running. {0}" -f $message) "Wait for setup to finish in MacRunner, then run this test again."
        } elseif ($statusText -eq "error") {
            $errorText = $message
            if ($state.error -and $state.error.message) { $errorText = [string]$state.error.message }
            Write-Result "VM setup readiness" "FAIL" ("VM setup stopped with an error: {0}" -f $errorText) "Open MacRunner, read the setup error, and click Prepare macOS VM again. Details: macrunner vm setup-status"
        } else {
            if (-not $message) { $message = "The local macOS VM is not set up yet." }
            Write-Result "VM setup readiness" "FAIL" $message "Open MacRunner, go to Runtime, and click Prepare macOS VM. Or run: macrunner vm setup"
        }

        if ($checks) {
            $qemuDetail = "not found (setup downloads it)"
            if ($checks.qemu_installed) { $qemuDetail = [string]$checks.qemu_path }
            $opencoreDetail = "not built yet"
            if ($checks.opencore_exists) { $opencoreDetail = [string]$checks.opencore_image }
            $recoveryDetail = "not downloaded yet"
            if ($checks.installer_exists) {
                $recoveryDetail = "{0} ({1})" -f $displayVersion, (Format-Bytes ([int64]$checks.installer_bytes))
            }
            $diskDetail = "not created yet"
            if ($checks.disk_exists) {
                $diskGb = 0
                if ($state.disk_gb) { $diskGb = [int]$state.disk_gb }
                $diskDetail = "{0} ({1} GB)" -f [string]$checks.disk_image, $diskGb
            }
            $ovmfOk = [bool]($checks.ovmf_code_exists -and $checks.ovmf_vars_exists)
            $ovmfDetail = "code or vars file is missing"
            if ($ovmfOk) { $ovmfDetail = "code and vars files are ready" }
            $oskDetail = "not configured yet"
            if ($checks.osk_configured) { $oskDetail = "configured" }

            Write-Detail "QEMU emulator" ([bool]$checks.qemu_installed) $qemuDetail
            Write-Detail "OpenCore boot files" ([bool]$checks.opencore_exists) $opencoreDetail
            Write-Detail "macOS recovery image" ([bool]$checks.installer_exists) $recoveryDetail
            Write-Detail "macOS disk" ([bool]$checks.disk_exists) $diskDetail
            Write-Detail "OVMF firmware" $ovmfOk $ovmfDetail
            Write-Detail "Apple OSK" ([bool]$checks.osk_configured) $oskDetail
        }
    }
}

Write-Host ""
Write-Host ("Result: {0} passed, {1} failed, {2} warnings." -f $script:Passed, $script:Failed, $script:Warnings)
if ($script:Failed -gt 0) {
    Write-Host "SMOKE TEST FAILED" -ForegroundColor Red
    Write-Host "Fix the items marked FAIL above, then run this test again."
    exit 1
}
Write-Host "SMOKE TEST PASSED" -ForegroundColor Green
Write-Host "MacRunner can use the local macOS VM on this PC."
exit 0
