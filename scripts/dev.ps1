<#
  一键启动 Agent Playground：后端 FastAPI(8000) + 前端 Vite(5173)
  用法（第 3 行开始）：
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev.ps1 -BackendOnly
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev.ps1 -FrontendOnly
  停止： powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-dev.ps1
  日志： .dev-logs\backend.*.log / .dev-logs\frontend.*.log
#>
param(
    [switch]$BackendOnly,
    [switch]$FrontendOnly,
    [switch]$Reload
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root ".dev-logs"
if (-not (Test-Path -LiteralPath $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }

function Test-Listening([int]$port) {
    return [bool](Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

function Wait-Http([string]$url, [int]$seconds) {
    for ($i = 0; $i -lt $seconds; $i++) {
        $code = & curl.exe -s -m 2 -o NUL -w "%{http_code}" $url 2>$null
        if ($code -eq "200") { return $true }
        Start-Sleep -Seconds 1
    }
    return $false
}

if (-not $FrontendOnly) {
    if (Test-Listening 8000) {
        Write-Host "[skip ] 8000 已在监听，后端似乎已在运行" -ForegroundColor Yellow
    } else {
        Write-Host "[start] 后端 FastAPI -> http://127.0.0.1:8000" -ForegroundColor Cyan
        $env:PYTHONIOENCODING = "utf-8"
        # 语音外呼（契约 §3.9）：不配这三项，真模型下 voice 一律 fail closed（申请令牌 → 409
        # voice is disabled，插件侧 → error.code=secret_missing）。以下全是开发默认值，仅开发用；
        # 生产必须用 secret 注入（K8s Secret / 环境变量），不要把这里的明文当配置。
        $env:VOICE_ENABLED = "1"                        # 打开授权签发；仅开发用，生产用 secret 注入
        $env:VOICE_APPROVAL_SECRET = "dev-voice-secret"  # 固定 HMAC 密钥；仅开发用，生产必须用 secret 注入
        $env:VOICE_ALLOWED_NUMBERS = "+8613800000000"    # 明显是测试号的号码白名单；仅开发用，生产用 secret 注入
        # 注意：uvicorn 的 --reload 依赖 multiprocessing 命名管道，在受限沙箱里会反复崩溃，
        # 所以默认不加；需要热重载时显式加 -Reload（在你自己的普通终端里通常没问题）。
        $uvicornArgs = @("-m", "uvicorn", "app.main:app", "--port", "8000")
        if ($Reload) { $uvicornArgs += "--reload" }
        $backendArgs = @{
            NoNewWindow = $true
            PassThru = $true
            FilePath = "python"
            WorkingDirectory = (Join-Path $root "backend")
            ArgumentList = $uvicornArgs
            RedirectStandardOutput = (Join-Path $logDir "backend.out.log")
            RedirectStandardError = (Join-Path $logDir "backend.err.log")
        }
        $backend = Start-Process @backendArgs
        $pids = @{}; if (Test-Path -LiteralPath (Join-Path $logDir "pids.json")) { try { $old = Get-Content -LiteralPath (Join-Path $logDir "pids.json") -Raw | ConvertFrom-Json; foreach ($k in $old.PSObject.Properties.Name) { $pids[$k] = $old.$k } } catch {} }
        $pids["backend"] = $backend.Id
        $pids | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $logDir "pids.json") -Encoding utf8
        Write-Host "        pid=$($backend.Id)  日志: .dev-logs\backend.err.log" -ForegroundColor DarkGray
    }
}

if (-not $BackendOnly) {
    if (Test-Listening 5173) {
        Write-Host "[skip ] 5173 已在监听，前端似乎已在运行" -ForegroundColor Yellow
    } else {
        Write-Host "[start] 前端 Vite -> http://localhost:5173" -ForegroundColor Cyan
        $feDir = Join-Path $root "frontend"
        if (-not (Test-Path -LiteralPath (Join-Path $feDir "node_modules"))) {
            Write-Host "[init ] 首次运行：先 npm install（可能要几分钟）" -ForegroundColor Yellow
            Push-Location $feDir; npm install; Pop-Location
        }
        $feArgs = @{
            NoNewWindow = $true
            PassThru = $true
            FilePath = "npm.cmd"
            WorkingDirectory = $feDir
            ArgumentList = @("run", "dev")
            RedirectStandardOutput = (Join-Path $logDir "frontend.out.log")
            RedirectStandardError = (Join-Path $logDir "frontend.err.log")
        }
        $frontend = Start-Process @feArgs
        $pids = @{}; if (Test-Path -LiteralPath (Join-Path $logDir "pids.json")) { try { $old = Get-Content -LiteralPath (Join-Path $logDir "pids.json") -Raw | ConvertFrom-Json; foreach ($k in $old.PSObject.Properties.Name) { $pids[$k] = $old.$k } } catch {} }
        $pids["frontend"] = $frontend.Id
        $pids | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $logDir "pids.json") -Encoding utf8
        Write-Host "        pid=$($frontend.Id)  日志: .dev-logs\frontend.out.log" -ForegroundColor DarkGray
    }
}

if (-not $FrontendOnly) {
    Write-Host "[wait ] 等待后端 /health ..." -ForegroundColor DarkGray
    if (Wait-Http "http://127.0.0.1:8000/health" 45) {
        Write-Host "[ ok  ] 后端就绪" -ForegroundColor Green
    } else {
        Write-Host "[fail ] 后端 45s 内没起来，看 .dev-logs\backend.err.log" -ForegroundColor Red
    }
}

if (-not $BackendOnly) {
    Write-Host "[wait ] 等待前端 ..." -ForegroundColor DarkGray
    if (Wait-Http "http://localhost:5173/" 90) {
        Write-Host "[ ok  ] 打开 http://localhost:5173" -ForegroundColor Green
    } else {
        Write-Host "[fail ] 前端 90s 内没起来，看 .dev-logs\frontend.out.log" -ForegroundColor Red
    }
}

Write-Host ""
Write-Host "停止全部: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-dev.ps1" -ForegroundColor DarkGray