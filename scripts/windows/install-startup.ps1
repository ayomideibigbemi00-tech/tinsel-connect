# Start the hub and agent automatically when you log in (per-user, no admin rights).
# Remove with: scripts\windows\install-startup.ps1 -Remove
param([switch]$Remove)
$Repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$names = @("TinselConnectHub", "TinselConnectAgent")
if ($Remove) {
    foreach ($n in $names) { Unregister-ScheduledTask -TaskName $n -Confirm:$false -ErrorAction SilentlyContinue }
    Write-Host "Removed startup tasks."
    exit 0
}
$pyw = Join-Path $Repo ".venv\Scripts\pythonw.exe"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$hub = New-ScheduledTaskAction -Execute $pyw -Argument "-m tinsel_connect.hub serve" -WorkingDirectory $Repo
$agent = New-ScheduledTaskAction -Execute $pyw -Argument "-m tinsel_connect.agent run" -WorkingDirectory $Repo
Register-ScheduledTask -TaskName "TinselConnectHub" -Action $hub -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Register-ScheduledTask -TaskName "TinselConnectAgent" -Action $agent -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Write-Host "Hub and agent will start at logon (hidden, normal user rights)."
Write-Host "Start now:  Start-ScheduledTask TinselConnectHub; Start-ScheduledTask TinselConnectAgent"
Write-Host "Stop:       scripts\windows\stop.ps1"
