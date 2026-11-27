# Start JellyTape from a local virtual environment. No Docker.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    python -m venv .venv
}
& $Python -m pip install --upgrade pip
& $Python -m pip install -r requirements.txt
# Optional Windows service via NSSM, still this same venv process:
#   nssm install JellyTape "$Root\.venv\Scripts\python.exe" "-m" "jellytape"
& $Python -m jellytape --config (Join-Path $Root "config.yaml")
