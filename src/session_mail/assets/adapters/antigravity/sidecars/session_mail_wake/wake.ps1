# Waits for Session Mail and passes wake-up notices to the target Antigravity conversation.
# Calls the binary directly: batch wrappers can truncate multi-line text.
# Rate limits and the pause switch live in session_mail.store.
$mailExe = {{PS_EXE}}
$mailPrefix = @({{PS_PREFIX_ARGS}})
$logDir = if ($env:ANTIGRAVITY_EXECUTABLE_DATA_DIR) { $env:ANTIGRAVITY_EXECUTABLE_DATA_DIR } else { $env:TEMP }
$log = Join-Path $logDir 'session-mail-wake.log'

function Write-Log($t) {
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 1MB) { Move-Item $log "$log.old" -Force }
    Add-Content -Path $log -Encoding utf8 -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss ') + $t)
}

Write-Log 'started'
$version = (Get-Item $PSCommandPath).LastWriteTimeUtc
while ($true) {
    if ((Get-Item $PSCommandPath).LastWriteTimeUtc -ne $version) { Write-Log 'updated, restarting'; exit 0 }
    $LASTEXITCODE = 0
    $line = $null
    try {
        $line = & $mailExe @mailPrefix next-antigravity 60 | Select-Object -Last 1
        $ok = $? -and ($LASTEXITCODE -eq 0)
    } catch {
        $ok = $false
    }
    if (-not $ok) { Write-Log "mailbox not reachable, exit $LASTEXITCODE"; Start-Sleep 30; continue }
    if (-not $line) { continue }
    $m = $line | ConvertFrom-Json
    & $env:ANTIGRAVITY_AGENTAPI_EXE agentapi send-message --title=Session-Mail $m.conversation $m.text | Out-Null
    if ($LASTEXITCODE -eq 0) { Write-Log "woke $($m.name) for $($m.ids)" }
    else {
        Write-Log "could not wake $($m.name), exit $LASTEXITCODE"
        & $mailExe @mailPrefix unclaim $m.name $m.ids
        Start-Sleep 60
    }
}
