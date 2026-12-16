# Run from the diy-alexa folder in PowerShell:   powershell -ExecutionPolicy Bypass -File scripts\setup_windows.ps1
$ErrorActionPreference = "Stop"

Write-Host "== Creating virtual environment (.venv) =="
if (-not (Test-Path .venv\Scripts\python.exe)) {
    try { py -3.12 -m venv .venv } catch { }
    if (-not (Test-Path .venv\Scripts\python.exe)) { python -m venv .venv }
}

$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --upgrade pip
& $py -m pip install -r requirements.txt
& $py -m pip install --no-deps openwakeword

Write-Host "== Downloading wake word models =="
& $py -c "from assistant.wakeword import download_feature_models; download_feature_models()"

if (-not (Test-Path .env)) { Copy-Item .env.example .env; Write-Host "Created .env - fill it in (see README)." }

$mpv = & $py -c "from assistant.music import find_mpv; print(find_mpv('mpv') or '')"
if (-not $mpv) {
    Write-Host "== Installing mpv (music player) with winget ==" -ForegroundColor Yellow
    try { winget install --id shinchiro.mpv -e --accept-source-agreements --accept-package-agreements }
    catch { Write-Host "winget failed - install mpv from https://mpv.io/installation/ and set music.mpv_path in config.toml" }
}

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    Write-Host ""
    Write-Host "Azure CLI not found. Either install it (winget install Microsoft.AzureCLI) and run 'az login'," -ForegroundColor Yellow
    Write-Host "or put ANTHROPIC_FOUNDRY_API_KEY in .env." -ForegroundColor Yellow
}

Write-Host ""
Write-Host "== Checking everything ==" -ForegroundColor Green
& $py -m assistant --check
Write-Host ""
Write-Host "Next:  .\.venv\Scripts\python -m assistant          (dashboard: http://localhost:8765)" -ForegroundColor Green
