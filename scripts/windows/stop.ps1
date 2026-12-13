# Stop the hub and agent (frees all their memory). Ollama unloads its model by itself
# after 5 idle minutes; to stop it completely, quit Ollama from the system tray.
foreach ($n in @("TinselConnectHub", "TinselConnectAgent")) {
    Stop-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
}
Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -match "tinsel_connect|tinsel-hub|tinsel-agent" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; Write-Host "Stopped PID $($_.ProcessId)" }
