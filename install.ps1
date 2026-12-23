<#
.SYNOPSIS
Installs MacRunner for the current Windows user. Administrator rights are not needed.

.DESCRIPTION
Copies the app to %LOCALAPPDATA%\Programs\MacRunner (or -InstallDir), finds or
installs Python 3.10 or newer, adds a "macrunner" command to the user PATH,
tries to make sure 7-Zip is available, creates Start Menu and desktop shortcuts,
registers an uninstall entry in Windows Settings > Apps, and starts MacRunner.

.PARAMETER InstallDir
Install folder. Default: %LOCALAPPDATA%\Programs\MacRunner

.PARAMETER NoShortcuts
Do not create Start Menu or desktop shortcuts.

.PARAMETER NoDesktopShortcut
Create the Start Menu shortcut only.

.PARAMETER No7Zip
Do not try to install 7-Zip with winget. QEMU setup needs 7-Zip later.

.PARAMETER NoPath
Do not add the "macrunner" command to the user PATH.

.PARAMETER NoLaunch
Do not start MacRunner after setup.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [switch]$NoShortcuts,
    [switch]$NoDesktopShortcut,
    [switch]$No7Zip,
    [switch]$NoPath,
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
$Version = "1.0.0"

function Write-Step([string]$Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Note([string]$Message) {
    Write-Host "    $Message"
}

function Fail([string]$Message) {
    Write-Host ""
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

function Invoke-Native {
    param(
        [string]$FilePath,
        [string[]]$Arguments = @()
    )
    # Windows PowerShell 5.1 can stop on native stderr when output is merged
    # while $ErrorActionPreference is "Stop". Keep it at "Continue" here and
    # return the exit code instead.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $FilePath @Arguments 2>&1 | ForEach-Object { Write-Note "$_" }
        $code = $LASTEXITCODE
        if ($null -eq $code) { return 1 }
        return [int]$code
    } catch {
        Write-Note "$($_.Exception.Message)"
        return 1
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Test-PythonAt {
    param(
        [string]$ExePath,
        [string[]]$Prefix = @()
    )
    if (-not $ExePath) { return $null }
    # Print JSON so non-ASCII user folder names survive PowerShell 5.1
    # console code pages (json.dumps escapes them as \uXXXX).
    $probe = "import json, sys; print(json.dumps({'exe': sys.executable, 'major': sys.version_info[0], 'minor': sys.version_info[1]}))"
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $output = $null
    $code = 1
    try {
        $output = & $ExePath @Prefix -c $probe 2>$null
        $code = $LASTEXITCODE
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0 -or -not $output) { return $null }
    try {
        $info = ($output -join "`n") | ConvertFrom-Json
    } catch {
        return $null
    }
    $major = 0
    $minor = 0
    if (-not [int]::TryParse([string]$info.major, [ref]$major)) { return $null }
    if (-not [int]::TryParse([string]$info.minor, [ref]$minor)) { return $null }
    if (($major -gt 3) -or ($major -eq 3 -and $minor -ge 10)) {
        $realExe = [string]$info.exe
        if (-not $realExe -or -not (Test-Path -LiteralPath $realExe -PathType Leaf)) { $realExe = $ExePath }
        return [pscustomobject]@{ Exe = $realExe; Version = "$major.$minor" }
    }
    return $null
}

function Get-PythonInfo {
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

function Get-WingetPath {
    $command = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $command) { $command = Get-Command winget -ErrorAction SilentlyContinue }
    if ($command -and $command.Source) { return $command.Source }
    return $null
}

function Refresh-Path {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $joined = @($machinePath, $userPath) | Where-Object { $_ }
    $env:Path = ($joined -join ";")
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

function Stop-OldServers([string]$Folder) {
    foreach ($process in @(Get-MacRunnerProcesses -Folder $Folder)) {
        Write-Note "Stopping the running MacRunner app (process $($process.ProcessId))..."
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 400
    }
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

if (([Environment]::OSVersion).Platform -ne [PlatformID]::Win32NT) {
    Fail "This installer runs on Windows only. On macOS or Linux, run: python3 -m macrunner serve"
}
if (-not [Environment]::Is64BitOperatingSystem) {
    Fail "MacRunner needs 64-bit Windows 10 or 11."
}
if (([Environment]::OSVersion).Version.Major -lt 10) {
    Fail "MacRunner needs Windows 10 or 11, 64-bit."
}

$scriptDir = $PSScriptRoot
if (-not $scriptDir) { $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path }
$sourcePackage = Join-Path $scriptDir "macrunner"
if (-not (Test-Path -LiteralPath (Join-Path $sourcePackage "__init__.py") -PathType Leaf)) {
    Fail "The macrunner folder was not found next to install.ps1. Extract the full MacRunner folder, then run install.cmd again."
}

$localAppData = $env:LOCALAPPDATA
if (-not $localAppData) { $localAppData = [Environment]::GetFolderPath("LocalApplicationData") }
if (-not $localAppData) { Fail "The LOCALAPPDATA folder could not be found." }
$appData = $env:APPDATA
if (-not $appData) { $appData = [Environment]::GetFolderPath("ApplicationData") }

if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    $InstallDir = Join-Path $localAppData "Programs\MacRunner"
}
$InstallDir = [Environment]::ExpandEnvironmentVariables($InstallDir.Trim())
if (-not [IO.Path]::IsPathRooted($InstallDir)) {
    $InstallDir = Join-Path (Get-Location).Path $InstallDir
}
try {
    $InstallDir = [IO.Path]::GetFullPath($InstallDir).TrimEnd("\")
} catch {
    Fail "The install folder path is not valid: $($_.Exception.Message)"
}
if (-not $InstallDir) { Fail "The install folder path is not valid." }
if ($InstallDir -ieq [IO.Path]::GetPathRoot($InstallDir).TrimEnd("\")) {
    Fail "Choose a folder inside a drive, not the drive root."
}

if ($env:MACRUNNER_HOME) {
    $rawHome = [Environment]::ExpandEnvironmentVariables($env:MACRUNNER_HOME.Trim())
    try {
        $dataDir = [IO.Path]::GetFullPath($rawHome).TrimEnd("\")
    } catch {
        Fail "MACRUNNER_HOME is not a valid folder path: $($_.Exception.Message)"
    }
} else {
    $dataDir = Join-Path $localAppData "MacRunner"
}

Write-Host "MacRunner $Version setup" -ForegroundColor White
Write-Note "Install folder: $InstallDir"
Write-Note "Data folder:    $dataDir (your apps, macOS VM files, and settings stay here)"

# 1. Python 3.10+
Write-Step "Checking for Python 3.10 or newer"
$winget = Get-WingetPath
$python = Get-PythonInfo
if (-not $python -and $winget) {
    Write-Note "Python was not found. Installing Python 3.12 for your user with winget..."
    $wingetCode = Invoke-Native -FilePath $winget -Arguments @(
        "install", "--id", "Python.Python.3.12", "-e", "--source", "winget",
        "--accept-package-agreements", "--accept-source-agreements", "--scope", "user", "--silent"
    )
    if ($wingetCode -ne 0) {
        Write-Note "winget finished with exit code $wingetCode. Checking for Python again..."
    }
    Refresh-Path
    $python = Get-PythonInfo
}
if (-not $python) {
    Fail "Python 3.10 or newer is required. Install it from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'), then run install.cmd again."
}
Write-Note "Using Python $($python.Version) at $($python.Exe)"

# 2. Stop an older copy that is still serving the same install folder.
if (Test-Path -LiteralPath $InstallDir) {
    Stop-OldServers -Folder $InstallDir
}

# 3. Copy the app files.
Write-Step "Installing MacRunner files"
$targetPackage = Join-Path $InstallDir "macrunner"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$sourcePackageFull = [IO.Path]::GetFullPath($sourcePackage)
$targetPackageFull = [IO.Path]::GetFullPath($targetPackage)
if ($sourcePackageFull -ine $targetPackageFull) {
    if (Test-Path -LiteralPath $targetPackage) {
        Remove-Item -LiteralPath $targetPackage -Recurse -Force
    }
    Copy-Item -LiteralPath $sourcePackage -Destination $targetPackage -Recurse -Force
}
Get-ChildItem -LiteralPath $targetPackage -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

$filesToCopy = @(
    "README.md", "install.ps1", "install.cmd", "uninstall.ps1", "uninstall.cmd",
    "smoke-test.ps1", "smoke-test.cmd"
)
foreach ($file in $filesToCopy) {
    $source = Join-Path $scriptDir $file
    $target = Join-Path $InstallDir $file
    if ((Test-Path -LiteralPath $source -PathType Leaf) -and ([IO.Path]::GetFullPath($source) -ine [IO.Path]::GetFullPath($target))) {
        Copy-Item -LiteralPath $source -Destination $target -Force
    }
}
$docsSource = Join-Path $scriptDir "docs"
$docsTarget = Join-Path $InstallDir "docs"
if ((Test-Path -LiteralPath $docsSource -PathType Container) -and ([IO.Path]::GetFullPath($docsSource) -ine [IO.Path]::GetFullPath($docsTarget))) {
    if (Test-Path -LiteralPath $docsTarget) {
        Remove-Item -LiteralPath $docsTarget -Recurse -Force
    }
    Copy-Item -LiteralPath $docsSource -Destination $docsTarget -Recurse -Force
}

# 4. Launcher that starts the local web app without a console window.
$launcher = Join-Path $InstallDir "MacRunner.pyw"
$launcherContent = @'
"""Start the MacRunner app without a console window."""
import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
if here not in sys.path:
    sys.path.insert(0, here)

if sys.stdout is None or sys.stderr is None:
    home = os.environ.get("MACRUNNER_HOME")
    if not home:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        home = os.path.join(base, "MacRunner")
    try:
        log_dir = os.path.join(home, "logs")
        os.makedirs(log_dir, exist_ok=True)
        stream = open(os.path.join(log_dir, "server.log"), "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    except OSError:
        pass

from macrunner.cli import main

if __name__ == "__main__":
    code = main(["serve"])
    if code:
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None,
                "MacRunner could not start.\n\nPort 3000 may be in use by another program.\n"
                "Open a terminal and run: macrunner serve --port 3001",
                "MacRunner",
                0x10,
            )
        except Exception:
            pass
    raise SystemExit(code)
'@
[IO.File]::WriteAllText($launcher, $launcherContent, (New-Object System.Text.UTF8Encoding($false)))
Write-Note "Installed files to $InstallDir"

# 5. Command-line wrapper: macrunner
$binDir = Join-Path $InstallDir "bin"
New-Item -ItemType Directory -Force -Path $binDir | Out-Null
$cliHelper = Join-Path $binDir "macrunner_cli.py"
$cliHelperContent = @'
"""Run the MacRunner command line from this install."""
import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
root = os.path.dirname(here)
if root not in sys.path:
    sys.path.insert(0, root)

from macrunner.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
'@
[IO.File]::WriteAllText($cliHelper, $cliHelperContent, (New-Object System.Text.UTF8Encoding($false)))
$pythonForCmd = $python.Exe.Replace("%", "%%")
$wrapperLines = @(
    "@echo off",
    "setlocal",
    "`"$pythonForCmd`" `"%~dp0macrunner_cli.py`" %*",
    "exit /b %ERRORLEVEL%"
)
[IO.File]::WriteAllText((Join-Path $binDir "macrunner.cmd"), (($wrapperLines -join "`r`n") + "`r`n"), [Text.Encoding]::ASCII)
if (-not $NoPath) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($null -eq $userPath) { $userPath = "" }
    $entries = @($userPath -split ";" | Where-Object { $_ -ne "" })
    $binClean = [IO.Path]::GetFullPath($binDir).TrimEnd("\")
    $already = $false
    foreach ($entry in $entries) {
        $clean = $entry.Trim().Trim('"').TrimEnd("\")
        if ($clean -ieq $binClean) { $already = $true }
    }
    if (-not $already) {
        $newPath = $binDir
        if ($userPath.Trim()) { $newPath = $userPath.Trim().TrimEnd(";") + ";" + $binDir }
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        Write-Note "Added $binDir to your user PATH. Open a new terminal to use the 'macrunner' command."
    } else {
        Write-Note "The 'macrunner' command is already on your user PATH."
    }
}
if ($env:Path) {
    $env:Path = $env:Path.TrimEnd(";") + ";" + $binDir
} else {
    $env:Path = $binDir
}

# 6. 7-Zip (needed to unpack QEMU and read DMG files on Windows).
Write-Step "Checking for 7-Zip"
$sevenZip = Find-SevenZip
if ($sevenZip) {
    Write-Note "Found 7-Zip at $sevenZip"
} elseif ($No7Zip) {
    Write-Note "Skipped 7-Zip (-No7Zip). Install 7-Zip from https://www.7-zip.org/ before preparing the macOS VM."
} elseif ($winget) {
    Write-Note "7-Zip was not found. Trying winget (Windows may ask for permission)..."
    $zipCode = Invoke-Native -FilePath $winget -Arguments @(
        "install", "--id", "7zip.7zip", "-e", "--source", "winget",
        "--accept-package-agreements", "--accept-source-agreements", "--silent"
    )
    if ($zipCode -ne 0) {
        Write-Note "winget finished with exit code $zipCode."
    }
    $sevenZip = Find-SevenZip
    if ($sevenZip) {
        Write-Note "Installed 7-Zip at $sevenZip"
    } else {
        Write-Host "    WARNING: 7-Zip is still missing. Install it from https://www.7-zip.org/ so MacRunner can unpack QEMU and read DMG files." -ForegroundColor Yellow
    }
} else {
    Write-Host "    WARNING: 7-Zip was not found. Install it from https://www.7-zip.org/ so MacRunner can unpack QEMU and read DMG files." -ForegroundColor Yellow
}

# 7. Shortcuts.
$pythonw = Join-Path (Split-Path -Parent $python.Exe) "pythonw.exe"
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) { $pythonw = $python.Exe }
$icon = Join-Path $targetPackage "static\favicon.ico"
$psExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$launchArgs = "`"$launcher`""
if (-not $NoShortcuts) {
    Write-Step "Creating shortcuts"
    try {
        $shell = New-Object -ComObject WScript.Shell
        $startFolder = Join-Path $appData "Microsoft\Windows\Start Menu\Programs\MacRunner"
        New-Item -ItemType Directory -Force -Path $startFolder | Out-Null

        $shortcut = $shell.CreateShortcut((Join-Path $startFolder "MacRunner.lnk"))
        $shortcut.TargetPath = $pythonw
        $shortcut.Arguments = $launchArgs
        $shortcut.WorkingDirectory = $InstallDir
        $shortcut.Description = "Run Mac apps from Windows with MacRunner"
        if (Test-Path -LiteralPath $icon -PathType Leaf) { $shortcut.IconLocation = "$icon,0" }
        $shortcut.Save()

        $uninstallArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $InstallDir 'uninstall.ps1')`""
        $shortcut = $shell.CreateShortcut((Join-Path $startFolder "Uninstall MacRunner.lnk"))
        $shortcut.TargetPath = $psExe
        $shortcut.Arguments = $uninstallArgs
        $shortcut.WorkingDirectory = $InstallDir
        $shortcut.Description = "Remove MacRunner from this PC"
        if (Test-Path -LiteralPath $icon -PathType Leaf) { $shortcut.IconLocation = "$icon,0" }
        $shortcut.Save()
        Write-Note "Start Menu shortcut: $startFolder"

        if (-not $NoDesktopShortcut) {
            $desktop = [Environment]::GetFolderPath("Desktop")
            if ($desktop -and (Test-Path -LiteralPath $desktop -PathType Container)) {
                $shortcut = $shell.CreateShortcut((Join-Path $desktop "MacRunner.lnk"))
                $shortcut.TargetPath = $pythonw
                $shortcut.Arguments = $launchArgs
                $shortcut.WorkingDirectory = $InstallDir
                $shortcut.Description = "Run Mac apps from Windows with MacRunner"
                if (Test-Path -LiteralPath $icon -PathType Leaf) { $shortcut.IconLocation = "$icon,0" }
                $shortcut.Save()
                Write-Note "Desktop shortcut: $(Join-Path $desktop 'MacRunner.lnk')"
            }
        }
    } catch {
        Write-Host "    WARNING: Could not create shortcuts: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# 8. Marker and Windows Settings > Apps uninstall entry.
$marker = [ordered]@{
    install_dir = $InstallDir
    python_exe = $python.Exe
    version = $Version
    installed_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
}
[IO.File]::WriteAllText((Join-Path $InstallDir ".macrunner-install"), ($marker | ConvertTo-Json), (New-Object System.Text.UTF8Encoding($false)))

$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MacRunner"
New-Item -Path $uninstallKey -Force | Out-Null
$uninstallCommand = "`"$psExe`" -NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $InstallDir 'uninstall.ps1')`""
$installedBytes = 0
try {
    $sum = (Get-ChildItem -LiteralPath $targetPackage -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
    if ($sum) { $installedBytes = [int64]$sum }
} catch {
    $installedBytes = 0
}
$sizeKb = [int][Math]::Max(1, [Math]::Round($installedBytes / 1KB))
$installDate = (Get-Date).ToString("yyyyMMdd")
New-ItemProperty -Path $uninstallKey -Name "DisplayName" -Value "MacRunner" -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "DisplayVersion" -Value $Version -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "Publisher" -Value "MacRunner contributors" -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "InstallLocation" -Value $InstallDir -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "InstallDate" -Value $installDate -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "UninstallString" -Value $uninstallCommand -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "QuietUninstallString" -Value ($uninstallCommand + " -Quiet") -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "PythonExe" -Value $python.Exe -PropertyType String -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "NoModify" -Value 1 -PropertyType DWord -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "NoRepair" -Value 1 -PropertyType DWord -Force | Out-Null
New-ItemProperty -Path $uninstallKey -Name "EstimatedSize" -Value $sizeKb -PropertyType DWord -Force | Out-Null
if (Test-Path -LiteralPath $icon -PathType Leaf) {
    New-ItemProperty -Path $uninstallKey -Name "DisplayIcon" -Value "$icon,0" -PropertyType String -Force | Out-Null
}

# 9. Start MacRunner.
Write-Step "MacRunner $Version is installed"
Write-Note "Open MacRunner from the Start Menu or the desktop shortcut."
if ($dataDir -and (Test-Path -LiteralPath $dataDir)) {
    Write-Note "Your existing MacRunner data in $dataDir is kept."
} else {
    Write-Note "MacRunner keeps its apps, macOS VM files, and settings in $dataDir."
}
Write-Note "Check this PC at any time with: `"$(Join-Path $InstallDir 'smoke-test.cmd')`""
if ($NoLaunch) {
    Write-Note "Not starting MacRunner because -NoLaunch was given."
} else {
    Write-Step "Starting MacRunner"
    Start-Process -FilePath $pythonw -ArgumentList $launchArgs -WorkingDirectory $InstallDir
    Write-Note "MacRunner is starting. Your browser opens http://127.0.0.1:3000/ in a moment."
    Write-Note "On first use, open Runtime and click Prepare macOS VM."
}
exit 0
