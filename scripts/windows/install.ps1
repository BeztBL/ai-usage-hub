# AI Usage Hub - Windows 10/11 One-Click Installer (PowerShell)
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$DataDir  = if ($env:AI_USAGE_HUB_DATA_DIR) { $env:AI_USAGE_HUB_DATA_DIR } else { Join-Path $env:LOCALAPPDATA "AIUsageHub" }
$ProgDir  = Join-Path $DataDir "program"

function Find-Python39Plus {
    foreach ($cmd in @("py", "python", "python3")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if (-not $found) { continue }
        $args = if ($cmd -eq "py") { @("-3", "-c") } else { @("-c") }
        try {
            $exe = & $found.Source @args "import sys; assert sys.version_info >= (3,9); print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) { return $exe.Trim() }
        } catch {}
    }
    return $null
}

$PyExe = Find-Python39Plus
if (-not $PyExe) {
    Write-Host "[ERROR] Python 3.9+ is required. Install via: winget install Python.Python.3.12" -ForegroundColor Red
    exit 1
}
$PyDir = Split-Path -Parent $PyExe
$PywExe = Join-Path $PyDir "pythonw.exe"
if (-not (Test-Path $PywExe)) { $PywExe = $PyExe }

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
if (Test-Path (Join-Path $ProgDir "desktop_app.py")) {
    try { & $PyExe -B (Join-Path $ProgDir "desktop_app.py") --stop 2>$null } catch {}
}

New-Item -ItemType Directory -Force -Path (Join-Path $ProgDir "assets") | Out-Null
$Files = @("compat.py", "discovery.py", "gemini_usage.py", "engine.py", "win_tray.py", "desktop_app.py", "windows_app.py", "dashboard.html", "pricing.default.json", "LICENSE")
foreach ($f in $Files) {
    Copy-Item -Force (Join-Path $RepoRoot $f) (Join-Path $ProgDir $f)
}
Copy-Item -Force (Join-Path $RepoRoot "assets\app.png") (Join-Path $ProgDir "assets\app.png")

$Wsh = New-Object -ComObject WScript.Shell
$Targets = @(
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\AI Usage Hub.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "AI Usage Hub.lnk")
)
foreach ($lnkPath in $Targets) {
    $sc = $Wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = $PywExe
    $sc.Arguments = "-B `"$(Join-Path $ProgDir 'windows_app.py')`""
    $sc.WorkingDirectory = $ProgDir
    $sc.Description = "AI Usage Hub - Local Token & API Cost Dashboard"
    $sc.Save()
}

Write-Host "Installed AI Usage Hub to $ProgDir" -ForegroundColor Green
& $PyExe -B (Join-Path $ProgDir "windows_app.py")
