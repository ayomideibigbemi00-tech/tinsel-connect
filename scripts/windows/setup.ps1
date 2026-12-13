# Tinsel Connect setup for Windows (ETA-01). Run from the repo folder in PowerShell:
#   powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 [-Voice] [-Dev] [-InstallOllama] [-Model gemma4:e4b]
# Safe to re-run. Installs nothing system-wide except Ollama when -InstallOllama is given.
param(
    [switch]$Voice,
    [switch]$Dev,
    [switch]$InstallOllama,
    [string]$Model = "gemma4:e4b"
)
$ErrorActionPreference = "Stop"
$Repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $Repo

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }

Step "Checking Python"
$py = $null
foreach ($cand in @("py -3.12", "py -3.13", "py -3.14", "python")) {
    try {
        $v = & cmd /c "$cand --version" 2>$null
        if ($LASTEXITCODE -eq 0 -and $v -match "Python 3\.(1[1-9])") { $py = $cand; break }
    } catch {}
}
if (-not $py) { throw "Python 3.11+ not found. Install it from https://www.python.org/downloads/ (tick 'Add to PATH')." }
Write-Host "Using $py ($v)"

Step "Creating virtual environment (.venv)"
if (-not (Test-Path ".venv\Scripts\python.exe")) { cmd /c "$py -m venv .venv" }
$vpy = Join-Path $Repo ".venv\Scripts\python.exe"
& $vpy -m pip install --upgrade pip --quiet
$extras = "agent"
if ($Voice) { $extras = "$extras,voice" }
if ($Dev) { $extras = "$extras,dev" }   # pytest and ruff, to run the test suite
& $vpy -m pip install -e ".[$extras]" --quiet
& $vpy -m pip install pypdf --quiet   # optional: lets the agent read PDFs
Write-Host "Installed tinsel-connect[$extras]"

Step "Checking Ollama (local AI models)"
$ollama = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $ollama -and $InstallOllama) {
    winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "User") + ";" + $env:Path
    $ollama = Get-Command ollama -ErrorAction SilentlyContinue
}
if ($ollama) {
    Write-Host "Ollama found. Pulling $Model (one-time download)..."
    ollama pull $Model
} else {
    Write-Host "Ollama not installed. The assistant still works with built-in commands." -ForegroundColor Yellow
    Write-Host "Install later with: winget install Ollama.Ollama   (or re-run with -InstallOllama)"
}

Step "Checking Tailscale (secure phone access)"
if (Get-Command tailscale -ErrorAction SilentlyContinue) {
    tailscale status | Select-Object -First 3
} else {
    Write-Host "Tailscale not installed. Get it free from https://tailscale.com/download/windows" -ForegroundColor Yellow
}

Step "Done"
Write-Host "Next:"
Write-Host "  1. scripts\windows\start-hub.ps1        (prints a pairing code for your phone)"
Write-Host "  2. In another window: .venv\Scripts\tinsel-hub pair --kind agent --name ETA-01"
Write-Host "     then: .venv\Scripts\tinsel-agent pair --code XXXX-XXXX --name ETA-01"
Write-Host "  3. scripts\windows\start-agent.ps1"
Write-Host "  4. scripts\windows\tailscale-serve.ps1  (HTTPS address for the iPhone)"
Write-Host "  5. Optional: scripts\windows\install-startup.ps1 to start both at logon"
