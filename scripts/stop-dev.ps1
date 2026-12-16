<#
  停止 Agent Playground：结束监听 8000 / 5173 的进程
  用法： powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-dev.ps1
  优先读 .dev-logs\pids.json（dev.ps1 写入）；读不到就退回按端口找 PID（netstat）。
#>
param([int[]]$Ports = @(8000, 5173))

$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root ".dev-logs\pids.json"
$killed = @()

function Stop-ByPid([int]$procId, [string]$why) {
    try {
        $proc = Get-Process -Id $procId -ErrorAction Stop
        Stop-Process -Id $procId -Force -ErrorAction Stop
        Write-Host "[stop] $($proc.ProcessName) (pid=$procId, $why)" -ForegroundColor Cyan
        return $true
    } catch {
        Write-Host "[skip] pid=$procId ($why) 已不存在" -ForegroundColor DarkGray
        return $false
    }
}

if (Test-Path -LiteralPath $pidFile) {
    try {
        $saved = Get-Content -LiteralPath $pidFile -Raw | ConvertFrom-Json
        foreach ($key in @("backend", "frontend")) {
            if ($saved.$key) { Stop-ByPid ([int]$saved.$key) "pids.json:$key" | Out-Null }
        }
    } catch {
        Write-Host "[warn] pids.json 解析失败，改用端口查找" -ForegroundColor Yellow
    }
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
}

foreach ($port in $Ports) {
    $line = (netstat -ano | Select-String "LISTENING" | Select-String ":$port\s") | Select-Object -First 1
    if (-not $line) {
        Write-Host "[skip] $port 没有监听进程" -ForegroundColor DarkGray
        continue
    }
    $procId = ($line.Line.Trim() -split "\s+")[-1]
    Stop-ByPid ([int]$procId) "port:$port" | Out-Null
}

Write-Host "完成。" -ForegroundColor Green
