<#
.SYNOPSIS
Removes MacRunner for the current Windows user.

.DESCRIPTION
Stops the MacRunner app and (when possible) its macOS VM, removes shortcuts, the
user PATH entry, the Windows Settings > Apps entry, and the program files.
Apps, the macOS disk, and settings in %LOCALAPPDATA%\MacRunner are kept unless
-PurgeData is given.

.PARAMETER PurgeData
Also delete the MacRunner data folder (installed apps, macOS VM disk, downloads,
and settings). This cannot be undone.

.PARAMETER Quiet
Show no progress messages (used by Windows Settings > Apps).

.PARAMETER Force
Stop the macOS VM process even if MacRunner cannot stop it cleanly. This may
lose unsaved work inside macOS.
#>
[CmdletBinding()]
param(
    [switch]$PurgeData,
    [switch]$Quiet,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

function Write-Line([string]$Message) {
    if (-not $Quiet) { Write-Host $Message }
}

function Write-Problem([string]$Message) {
    if (-not $Quiet) { Write-Host "ERROR: $Message" -ForegroundColor Red }
}

function Test-CommandLineMatches {
    param([string]$Line, [string]$Folder)
    if (-not $Line -or -not $Folder) { return $false }
    if ($Line.IndexOf($Folder, [StringComparison]::OrdinalIgnoreCase) -lt 0) { return $false }
    $isApp = $Line.IndexOf("MacRunner.pyw", [StringComparison]::OrdinalIgnoreCase) -ge 0
    $isCli = ($Line.IndexOf("-m macrunner", [StringComparison]::OrdinalIgnoreCase) -ge 0) -or ($Line.IndexOf("macrunner_cli.py", [StringComparison]::OrdinalIgnoreCase) -ge 0)
    return ($isApp -or $isCli)
}

function Test-MacRunnerCommandLine {
    param([string]$Line)
    if (-not $Line) { return $false }
    $isApp = $Line.IndexOf("MacRunner.pyw", [StringComparison]::OrdinalIgnoreCase) -ge 0
    $isCli = ($Line.IndexOf("-m macrunner", [StringComparison]::OrdinalIgnoreCase) -ge 0) -or ($Line.IndexOf("macrunner_cli.py", [StringComparison]::OrdinalIgnoreCase) -ge 0)
    return ($isApp -or $isCli)
}

function Get-MacRunnerProcesses {
    param([string]$Folder)
    $results = @()
    $seen = @{}
    $listenerPids = @()
    $port = 3000
    if ($env:MACRUNNER_PORT) {
        $parsedPort = 0
        if ([int]::TryParse($env:MACRUNNER_PORT, [ref]$parsedPort) -and $parsedPort -gt 0) { $port = $parsedPort }
    }
    try {
        $listenerPids = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue | ForEach-Object { [int]$_.OwningProcess } | Sort-Object -Unique)
    } catch {
        $listenerPids = @()
    }
    try {
        $processes = @(Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue)
        foreach ($process in $processes) {
            $line = [string]$process.CommandLine
            if (-not $line) { continue }
            $processId = [int]$process.ProcessId
            if ($seen.ContainsKey($processId)) { continue }
            $byFolder = Test-CommandLineMatches -Line $line -Folder $Folder
            $byPort = ($listenerPids -contains $processId) -and (Test-MacRunnerCommandLine -Line $line)
            if ($byFolder -or $byPort) {
                $seen[$processId] = $true
                $results += [pscustomobject]@{ ProcessId = $processId }
            }
        }
    } catch {
        # Process lookup is best effort.
        Write-Verbose "Process lookup failed: $($_.Exception.Message)"
    }
    return $results
}

function Test-SafePurgeTarget {
    param([string]$Folder, [string]$ProgramDir)
    if (-not $Folder) { return $false }
    $clean = $Folder.TrimEnd("\")
    $root = [IO.Path]::GetPathRoot($clean).TrimEnd("\")
    if (-not $clean -or ($clean -ieq $root)) { return $false }
    $protected = @()
    foreach ($value in @(
        $env:USERPROFILE, $env:LOCALAPPDATA, $env:APPDATA, $env:ProgramFiles, ${env:ProgramFiles(x86)},
        $env:SystemRoot, $env:ProgramData,
        [Environment]::GetFolderPath("UserProfile"),
        [Environment]::GetFolderPath("LocalApplicationData"),
        [Environment]::GetFolderPath("ApplicationData"),
        [Environment]::GetFolderPath("MyDocuments")
    )) {
        if ($value) {
            try { $protected += ([IO.Path]::GetFullPath($value)).TrimEnd("\") } catch { Write-Verbose "Skipped an invalid protected path." }
        }
    }
    foreach ($value in $protected) {
        if ($clean -ieq $value) { return $false }
    }
    if ($ProgramDir) {
        $programClean = $ProgramDir.TrimEnd("\")
        if ($programClean -ieq $clean) { return $false }
        # Refuse a data folder that contains the program folder.
        if ($programClean.StartsWith($clean + "\", [StringComparison]::OrdinalIgnoreCase)) { return $false }
    }
    # Never treat a folder that holds MacRunner program files as data.
    if (Test-Path -LiteralPath (Join-Path $clean "macrunner\__init__.py") -PathType Leaf) { return $false }
    $leaf = Split-Path -Leaf $clean
    if ($leaf -ieq "MacRunner") { return $true }
    foreach ($relative in @("library.json", "vm\setup_state.json", "vm\recovery.json", "vm\macOS.qcow2", "tools\qemu")) {
        if (Test-Path -LiteralPath (Join-Path $clean $relative)) { return $true }
    }
    $configPath = Join-Path $clean "config.json"
    if (Test-Path -LiteralPath $configPath -PathType Leaf) {
        try {
            $config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($config.runtime -or $config.library) { return $true }
        } catch {
            Write-Verbose "config.json in the data folder is not valid MacRunner JSON."
        }
    }
    return $false
}

if (([Environment]::OSVersion).Platform -ne [PlatformID]::Win32NT) {
    Write-Problem "This uninstaller runs on Windows only."
    exit 1
}

$scriptDir = ([IO.Path]::GetFullPath((Split-Path -Parent $MyInvocation.MyCommand.Path))).TrimEnd("\")
$cleanupDir = $env:SystemRoot
if (-not $cleanupDir -or -not (Test-Path -LiteralPath $cleanupDir -PathType Container)) {
    $cleanupDir = [IO.Path]::GetTempPath()
}
try {
    # Do not keep the install folder as the current folder: Windows cannot
    # delete a folder that is a process's current directory.
    Set-Location -LiteralPath $cleanupDir -ErrorAction Stop
} catch {
    Write-Verbose "Could not change the working folder."
}

$regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MacRunner"
$localAppData = $env:LOCALAPPDATA
if (-not $localAppData) { $localAppData = [Environment]::GetFolderPath("LocalApplicationData") }
$appData = $env:APPDATA
if (-not $appData) { $appData = [Environment]::GetFolderPath("ApplicationData") }
$canonicalDataDir = Join-Path $localAppData "MacRunner"
if ($env:MACRUNNER_HOME) {
    try {
        $rawHome = [Environment]::ExpandEnvironmentVariables($env:MACRUNNER_HOME.Trim())
        $dataDir = ([IO.Path]::GetFullPath($rawHome)).TrimEnd("\")
    } catch {
        Write-Problem "MACRUNNER_HOME is not a valid folder path."
        exit 1
    }
} else {
    $dataDir = $canonicalDataDir
}

# Find the install folder from the registry, or from the install marker. Never
# delete the source folder you downloaded unless it carries an install marker.
$installDir = $null
$pythonExe = $null
if (Test-Path -LiteralPath $regPath) {
    try {
        $props = Get-ItemProperty -Path $regPath -ErrorAction Stop
        if ($props.InstallLocation) {
            $candidate = ([IO.Path]::GetFullPath([string]$props.InstallLocation)).TrimEnd("\")
            if (Test-Path -LiteralPath (Join-Path $candidate "macrunner\__init__.py") -PathType Leaf) { $installDir = $candidate }
        }
        if ($props.PythonExe) { $pythonExe = [string]$props.PythonExe }
    } catch {
        # Fall through to the marker check.
        Write-Verbose "Could not read the uninstall entry: $($_.Exception.Message)"
    }
}
$markerPath = Join-Path $scriptDir ".macrunner-install"
if (-not $installDir -and (Test-Path -LiteralPath $markerPath -PathType Leaf)) {
    $installDir = $scriptDir
    try {
        $marker = Get-Content -LiteralPath $markerPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($marker.python_exe) { $pythonExe = [string]$marker.python_exe }
        if ($marker.install_dir) {
            $markerDir = ([IO.Path]::GetFullPath([string]$marker.install_dir)).TrimEnd("\")
            if (Test-Path -LiteralPath (Join-Path $markerDir "macrunner\__init__.py") -PathType Leaf) { $installDir = $markerDir }
        }
    } catch {
        # Keep the marker folder as the install folder.
        Write-Verbose "Could not read the install marker: $($_.Exception.Message)"
    }
}
if (-not $installDir -or -not (Test-Path -LiteralPath (Join-Path $installDir "macrunner\__init__.py") -PathType Leaf)) {
    Write-Problem "MacRunner was not found in this folder or in Windows Settings > Apps. Nothing was removed."
    exit 1
}
if (($installDir -ieq $scriptDir) -and -not (Test-Path -LiteralPath $markerPath -PathType Leaf) -and -not (Test-Path -LiteralPath $regPath)) {
    Write-Problem "This looks like the MacRunner source folder, not an installed copy. Nothing was removed."
    exit 1
}

# Check a -PurgeData target before anything is removed.
if ($PurgeData -and (Test-Path -LiteralPath $dataDir)) {
    if (-not (Test-SafePurgeTarget -Folder $dataDir -ProgramDir $installDir)) {
        Write-Problem "The data folder $dataDir does not look like a MacRunner data folder, or it is a protected folder. Nothing was removed."
        exit 1
    }
}

Write-Line "Uninstalling MacRunner from $installDir"

# 1. Stop the macOS VM if its process is still running.
$vmStatePath = Join-Path $dataDir "vm_state.json"
$vmPid = 0
if (Test-Path -LiteralPath $vmStatePath -PathType Leaf) {
    try {
        $vmState = Get-Content -LiteralPath $vmStatePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($vmState.pid) { $vmPid = [int]$vmState.pid }
    } catch {
        $vmPid = 0
        Write-Verbose "Could not read vm_state.json."
    }
}
if ($vmPid -gt 0) {
    $vmProcess = Get-Process -Id $vmPid -ErrorAction SilentlyContinue
    # A stale state file can name a PID that now belongs to another program.
    if ($vmProcess -and ($vmProcess.ProcessName -notlike "qemu-system*")) {
        $vmProcess = $null
        $vmPid = 0
    }
    if ($vmProcess) {
        Write-Line "Stopping the macOS VM (process $vmPid)..."
        $stopped = $false
        if ($pythonExe -and (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
            $previousPythonPath = $env:PYTHONPATH
            $previousHome = $env:MACRUNNER_HOME
            $previousEap = $ErrorActionPreference
            try {
                $env:PYTHONPATH = $installDir
                $env:MACRUNNER_HOME = $dataDir
                # Windows PowerShell 5.1: native stderr must not throw here.
                $ErrorActionPreference = "Continue"
                & $pythonExe -m macrunner vm stop 2>$null | Out-Null
            } catch {
                Write-Verbose "Python could not stop the VM: $($_.Exception.Message)"
            } finally {
                $ErrorActionPreference = $previousEap
                $env:PYTHONPATH = $previousPythonPath
                $env:MACRUNNER_HOME = $previousHome
            }
            for ($i = 0; $i -lt 20; $i++) {
                if (-not (Get-Process -Id $vmPid -ErrorAction SilentlyContinue)) { $stopped = $true; break }
                Start-Sleep -Milliseconds 250
            }
        }
        if (-not $stopped) {
            if ($Force) {
                Write-Line "Stopping the macOS VM process by force (-Force)."
                Stop-Process -Id $vmPid -Force -ErrorAction SilentlyContinue
                for ($i = 0; $i -lt 20; $i++) {
                    if (-not (Get-Process -Id $vmPid -ErrorAction SilentlyContinue)) { $stopped = $true; break }
                    Start-Sleep -Milliseconds 250
                }
            } else {
                Write-Problem "The macOS VM is still running. Quit MacRunner and stop the VM first (or close it in the Mac display), then run the uninstaller again. Use 'uninstall.cmd -Force' to stop the VM anyway."
                exit 1
            }
        }
        if (-not $stopped) {
            Write-Problem "The macOS VM process $vmPid could not be stopped. Close it in Task Manager, then run the uninstaller again."
            exit 1
        }
    }
}

# 2. Stop the MacRunner app processes that serve this install or listen on the MacRunner port.
foreach ($process in @(Get-MacRunnerProcesses -Folder $installDir)) {
    Write-Line "Stopping MacRunner (process $($process.ProcessId))..."
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 300

# 3. Shortcuts.
if (-not $Quiet) { Write-Line "Removing shortcuts..." }
$startFolder = Join-Path $appData "Microsoft\Windows\Start Menu\Programs\MacRunner"
if (Test-Path -LiteralPath $startFolder) {
    Remove-Item -LiteralPath $startFolder -Recurse -Force -ErrorAction SilentlyContinue
}
try {
    $desktop = [Environment]::GetFolderPath("Desktop")
    if ($desktop) {
        $desktopLink = Join-Path $desktop "MacRunner.lnk"
        if (Test-Path -LiteralPath $desktopLink) {
            $shell = New-Object -ComObject WScript.Shell
            $shortcut = $shell.CreateShortcut($desktopLink)
            $pointsHere = $false
            if ($shortcut.TargetPath -and ([string]$shortcut.TargetPath).IndexOf($installDir, [StringComparison]::OrdinalIgnoreCase) -ge 0) { $pointsHere = $true }
            if ($shortcut.Arguments -and ([string]$shortcut.Arguments).IndexOf($installDir, [StringComparison]::OrdinalIgnoreCase) -ge 0) { $pointsHere = $true }
            if ($pointsHere) {
                Remove-Item -LiteralPath $desktopLink -Force -ErrorAction SilentlyContinue
            }
        }
    }
} catch {
    # Desktop shortcut removal is best effort.
    Write-Verbose "Desktop shortcut removal failed: $($_.Exception.Message)"
}

# 4. User PATH entry.
$binDir = (Join-Path $installDir "bin").TrimEnd("\")
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath) {
    $kept = @()
    $changed = $false
    foreach ($entry in ($userPath -split ";")) {
        if ($entry -eq "") { continue }
        $clean = $entry.Trim().Trim('"').TrimEnd("\")
        if ($clean -ieq $binDir) {
            $changed = $true
        } else {
            $kept += $entry
        }
    }
    if ($changed) {
        if ($kept.Count -eq 0) {
            [Environment]::SetEnvironmentVariable("Path", $null, "User")
        } else {
            [Environment]::SetEnvironmentVariable("Path", ($kept -join ";"), "User")
        }
        Write-Line "Removed $binDir from your user PATH."
    }
}

# 5. Windows Settings > Apps entry.
if (Test-Path -LiteralPath $regPath) {
    Remove-Item -LiteralPath $regPath -Recurse -Force -ErrorAction SilentlyContinue
}

# 6. Program files. If a file is still locked, a short hidden PowerShell
#    command removes the folder after this script exits.
$removed = $false
try {
    Remove-Item -LiteralPath $installDir -Recurse -Force
    $removed = -not (Test-Path -LiteralPath $installDir)
} catch {
    Write-Verbose "Direct removal failed: $($_.Exception.Message)"
    $removed = $false
}
if (-not $removed) {
    Write-Line "Finishing removal of $installDir..."
    $psExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    if (-not (Test-Path -LiteralPath $psExe -PathType Leaf)) { $psExe = "powershell.exe" }
    $escapedPath = $installDir.Replace("'", "''")
    $removeCommand = "Start-Sleep -Seconds 2; Remove-Item -LiteralPath '$escapedPath' -Recurse -Force -ErrorAction SilentlyContinue"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($removeCommand))
    try {
        # The cleanup process must not start inside the folder it deletes.
        Start-Process -FilePath $psExe -ArgumentList @("-NoLogo", "-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", $encoded) -WorkingDirectory $cleanupDir -WindowStyle Hidden
        Write-Line "The last files are removed after this window closes. If the folder is still there after a few seconds, delete it yourself."
    } catch {
        Write-Problem "MacRunner could not remove $installDir. Close any open files in that folder and delete it yourself."
        exit 1
    }
}

# 7. Optional data removal. The target was checked before anything was removed.
if ($PurgeData) {
    if (Test-Path -LiteralPath $dataDir) {
        Write-Line "Deleting MacRunner data in $dataDir..."
        try {
            Remove-Item -LiteralPath $dataDir -Recurse -Force
        } catch {
            Write-Problem "Some files in $dataDir could not be removed: $($_.Exception.Message)"
            exit 1
        }
        Write-Line "MacRunner and its data were removed."
    } else {
        Write-Line "MacRunner was removed. No data folder was found at $dataDir."
    }
} else {
    if (Test-Path -LiteralPath $dataDir) {
        Write-Line "Your apps, macOS disk, downloads, and settings stay in $dataDir."
        Write-Line "Delete that folder yourself, or run uninstall.cmd -PurgeData, to remove them too."
    } else {
        Write-Line "MacRunner was removed."
    }
}
exit 0
