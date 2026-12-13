# Start the Tinsel Connect Windows agent. Run it in your normal (non-admin) session so it
# can open apps and take screenshots on your desktop.
$Repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")
& (Join-Path $Repo ".venv\Scripts\tinsel-agent.exe") run
