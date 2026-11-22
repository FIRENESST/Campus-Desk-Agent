$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "process_tree.ps1")
$runDirectory = Join-Path $PSScriptRoot ".run"
$pidFile = Join-Path $runDirectory "processes.json"

if (-not (Test-Path $pidFile)) {
    Write-Host "没有由 start_all.ps1 启动的模拟环境。"
    exit 0
}

$recordedBefore = (Get-Item -LiteralPath $pidFile).LastWriteTimeUtc.Ticks
$processes = @(ConvertFrom-Json (Get-Content -LiteralPath $pidFile -Raw))
for ($i = $processes.Count - 1; $i -ge 0; $i--) {
    Stop-RecordedSimulationProcess -Entry $processes[$i] -RecordedBefore $recordedBefore
}
Remove-Item -LiteralPath $pidFile -Force
Write-Host "已停止五个后端及 MINTA 网关。"
