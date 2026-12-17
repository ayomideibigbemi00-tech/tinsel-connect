# Build a slim, standalone 1-click Windows executable (TinselConnectBeta.exe) for friends.
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\windows\build-beta-exe.ps1 -RelayUrl "https://tinsel-connect-relay.tinsel-connect-relay.workers.dev"
param(
    [string]$RelayUrl = ""
)
$ErrorActionPreference = "Stop"
$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $RepoRoot

& .venv\Scripts\python.exe -m pip install -e ".[agent,beta]" pyinstaller --quiet

# Generate a clean custom monochrome .ico icon for the executable
$IconPath = Join-Path $env:TEMP "tinsel_connect.ico"
@'
import sys
from PIL import Image, ImageDraw
img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle([12, 12, 244, 244], radius=52, fill=(9, 9, 11, 255), outline=(63, 63, 70, 255), width=6)
d.rounded_rectangle([58, 66, 198, 98], radius=10, fill=(250, 250, 250, 255))
d.rounded_rectangle([110, 94, 146, 194], radius=10, fill=(250, 250, 250, 255))
img.save(sys.argv[1], format="ICO", sizes=[(256, 256), (64, 64), (48, 48), (32, 32), (16, 16)])
'@ | & .venv\Scripts\python.exe - $IconPath

$Entry = Join-Path $env:TEMP "tinsel_beta_entry.py"
@"
import os
from tinsel_connect.beta_app import main
if "$RelayUrl" and not os.environ.get("TINSEL_RELAY_URL"):
    os.environ["TINSEL_RELAY_URL"] = "$RelayUrl"
main()
"@ | Set-Content -Path $Entry -Encoding UTF8

# Exclude heavy dev/ML packages from .venv so the .exe stays slim (~25-35 MB)
& .venv\Scripts\pyinstaller.exe `
    --noconfirm `
    --onefile `
    --windowed `
    --name TinselConnectBeta `
    --icon $IconPath `
    --exclude-module pytest `
    --exclude-module _pytest `
    --exclude-module ruff `
    --exclude-module numpy `
    --exclude-module ctranslate2 `
    --exclude-module av `
    --exclude-module faster_whisper `
    --exclude-module onnxruntime `
    --exclude-module tokenizers `
    --exclude-module huggingface_hub `
    --exclude-module sounddevice `
    --collect-data certifi `
    --add-data "src\tinsel_connect\hub\static;tinsel_connect\hub\static" `
    --add-data "src\tinsel_connect\hub\static_beta;tinsel_connect\hub\static_beta" `
    $Entry

$Exe = Get-Item "$RepoRoot\dist\TinselConnectBeta.exe"
$SizeMB = [math]::Round($Exe.Length / 1MB, 1)
Write-Host ""
Write-Host "Built: $($Exe.FullName) ($SizeMB MB)"
Write-Host "Send TinselConnectBeta.exe to friends — double-click to launch and scan the QR code!"
