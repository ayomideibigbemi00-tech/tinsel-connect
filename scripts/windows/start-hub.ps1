# Start the Tinsel Connect hub (listens on 127.0.0.1:8765 only).
$Repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")
& (Join-Path $Repo ".venv\Scripts\tinsel-hub.exe") serve
