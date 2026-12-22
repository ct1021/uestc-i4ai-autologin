[CmdletBinding()]
param([ValidateSet('Compare','Account')][string]$Action = 'Compare')
$ErrorActionPreference = 'Stop'
$folder = Join-Path $env:LOCALAPPDATA 'CampusNetAutoLogin'
$settings = Get-Content -LiteralPath (Join-Path $folder 'lab-settings.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($Action -eq 'Compare') {
    [IO.File]::WriteAllText((Join-Path $folder 'lab-compare.request'), [guid]::NewGuid().ToString('N'))
    Start-ScheduledTask -TaskName 'CampusNet Auto Login'
    Write-Host '已安排逐个试连。完成后可以从“查看状态”看到每个网络的结果。'
} else {
    $choice = Read-Host '1 选用原校园网账号，2 选用备用账号，3 更新口令或录入备用账号'
    $mode = switch ($choice) { '1' {'saved'} '2' {'spare'} '3' {'setup'} default {exit 0} }
    & $settings.python -E -s -B (Join-Path $folder 'lab_wifi.py') $mode --data-dir $folder
    exit $LASTEXITCODE
}
