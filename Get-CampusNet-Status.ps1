$ErrorActionPreference='Stop'
$dir=Join-Path $env:LOCALAPPDATA 'CampusNetAutoLogin'
$receipt=Join-Path $dir 'last-run.json'
if (Test-Path -LiteralPath (Join-Path $dir 'lab-settings.json')) {
    $task = Get-ScheduledTask -TaskName 'CampusNet Auto Login' -ErrorAction SilentlyContinue
    Write-Host ("校园网与实验室 Wi-Fi 自动巡检    计划任务 " + $task.State)
    if (Test-Path -LiteralPath $receipt) {
        $last = Get-Content -LiteralPath $receipt -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($last.completed) {
            $when = [DateTimeOffset]::Parse($last.finishedUtc).LocalDateTime
            Write-Host ("最近巡检 " + $when.ToString('yyyy-MM-dd HH:mm:ss') + "    " + $last.ssid + "    " + $last.outcome)
            if ($last.measured) { Write-Host ("外网探测通过 " + $last.measured.ok + "/" + $last.measured.total + "    响应中位数 " + $last.measured.ms + " ms") }
            if ($last.lastSuccessfulAuthUtc) {
                Write-Host ("最近校园网认证 " + [DateTimeOffset]::Parse($last.lastSuccessfulAuthUtc).LocalDateTime.ToString('yyyy-MM-dd HH:mm:ss'))
            }
        } else { Write-Host '正在巡检或逐个比较网络。' }
    }
    $comparisonPath = Join-Path $dir 'lab-comparison.json'
    if (Test-Path -LiteralPath $comparisonPath) {
        $comparison = Get-Content -LiteralPath $comparisonPath -Raw -Encoding UTF8 | ConvertFrom-Json
        Write-Host ("最近完整比较 " + [DateTimeOffset]::FromUnixTimeSeconds($comparison.at).LocalDateTime.ToString('yyyy-MM-dd HH:mm:ss') + "    选中 " + $comparison.selected)
        $comparison.networks.PSObject.Properties | ForEach-Object {
            $row = $_.Value
            $probes = if ($row.result -eq 'association-failed') { '未连上' } else { [string]$row.ok + '/' + $row.total }
            [pscustomobject]@{'网络'=$_.Name; '探测通过'=$probes; '响应毫秒'=$row.ms; '可用'=$row.usable}
        } | Format-Table -AutoSize
    }
    exit 0
}
if (-not (Test-Path -LiteralPath $receipt)) { Write-Host 'No v3 execution receipt exists.'; exit 1 }
$r=Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
if (-not $r.completed) { Write-Host "Check is running: $($r.runId), started $($r.startedUtc)"; exit 0 }
$finished=[DateTimeOffset]::Parse($r.finishedUtc)
[pscustomobject]@{Version=$r.version;LastCheck=$finished.LocalDateTime;MinutesSinceCheck=[math]::Round(([DateTimeOffset]::UtcNow-$finished).TotalMinutes,1);Completed=$r.completed;Result=$r.outcome;ExitCode=$r.exitCode;RunId=$r.runId} | Format-List
if ($r.lastSuccessfulAuthUtc) {
    $auth=[DateTimeOffset]::Parse($r.lastSuccessfulAuthUtc)
    [pscustomobject]@{LastAuthentication=$auth.LocalDateTime;NextAuthentication=$auth.AddHours(12).LocalDateTime} | Format-List
}
if (([DateTimeOffset]::UtcNow-$finished).TotalMinutes -gt 3) { Write-Warning 'No fresh check in the last 3 minutes. The PC may have been asleep, logged out, or the task may have failed.' }
Get-Content -LiteralPath (Join-Path $dir 'campusnet.log') -Tail 8 -Encoding UTF8
