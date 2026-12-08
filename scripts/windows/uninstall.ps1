param([switch]$RemoveData)
$ErrorActionPreference = "SilentlyContinue"

$DataDir = if ($env:AI_USAGE_HUB_DATA_DIR) { $env:AI_USAGE_HUB_DATA_DIR } else { Join-Path $env:LOCALAPPDATA "AIUsageHub" }
$ProgDir = Join-Path $DataDir "program"

if (Test-Path (Join-Path $ProgDir "desktop_app.py")) {
    python -B (Join-Path $ProgDir "desktop_app.py") --stop 2>$null
}
Remove-Item -Force (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\AI Usage Hub.lnk")
Remove-Item -Force (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\AIUsageHub.vbs")
Remove-Item -Force (Join-Path ([Environment]::GetFolderPath("Desktop")) "AI Usage Hub.lnk")
Remove-Item -Recurse -Force $ProgDir
if ($RemoveData) {
    Remove-Item -Recurse -Force $DataDir
}
Write-Host "Uninstalled AI Usage Hub." -ForegroundColor Green
