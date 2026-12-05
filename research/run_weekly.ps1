# 주간 연구 파이프라인: 1) 데이터 증분 갱신(mcp .venv) → 2) 주간 연구(.research-venv)
# 로그: mcp-market-data\.cache\weekly_research.log  /  종료 코드: 둘 다 성공 0, 갱신 실패 1, 연구 실패 2
# 갱신이 실패해도 연구는 돌린다(가진 데이터로). 연구 결과 JSON에 데이터 날짜와 갱신 상태가 남는다.
$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot
$Mcp = Join-Path $Root 'mcp-market-data'
$Log = Join-Path $Mcp '.cache\weekly_research.log'
$PyMcp = Join-Path $Mcp '.venv\Scripts\python.exe'
$PyRes = Join-Path $Root '.research-venv\Scripts\python.exe'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

function Write-Log([string]$msg) {
    $line = "[{0:yyyy-MM-dd HH:mm:ss}] {1}" -f (Get-Date), $msg
    Add-Content -Path $Log -Value $line -Encoding UTF8
}

Set-Location $Root
Write-Log '=== weekly pipeline start ==='
$t0 = Get-Date

Write-Log 'step 1: weekly_update_data.py'
& $PyMcp (Join-Path $PSScriptRoot 'weekly_update_data.py') *>&1 | ForEach-Object { Add-Content -Path $Log -Value "$_" -Encoding UTF8 }
$rc1 = $LASTEXITCODE
Write-Log "step 1 exit $rc1"

Write-Log 'step 2: weekly_research.py'
& $PyRes (Join-Path $PSScriptRoot 'weekly_research.py') *>&1 | ForEach-Object { Add-Content -Path $Log -Value "$_" -Encoding UTF8 }
$rc2 = $LASTEXITCODE
Write-Log "step 2 exit $rc2"

$min = [math]::Round(((Get-Date) - $t0).TotalMinutes, 1)
Write-Log "=== weekly pipeline end ($min min) update=$rc1 research=$rc2 ==="
if ($rc2 -ne 0) { exit 2 }
if ($rc1 -ne 0) { exit 1 }
exit 0