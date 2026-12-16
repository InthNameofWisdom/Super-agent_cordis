<#
  由 dev.ps1 调起：启动后端 FastAPI(8000)。
  也可以单独运行：pwsh -File scripts\run-backend.ps1
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$env:PYTHONIOENCODING = "utf-8"
# 语音外呼（契约 §3.9）：真模型下缺这三项，voice 一律 fail closed（申请令牌 → 409 voice is disabled，
# 插件侧 → secret_missing）。下面只是开发默认值，仅开发用；生产必须用 secret 注入，不要照抄。
$env:VOICE_ENABLED = "1"                          # 打开授权签发；仅开发用，生产用 secret 注入
$env:VOICE_APPROVAL_SECRET = "dev-voice-secret"    # 固定 HMAC 密钥；仅开发用，生产必须用 secret 注入
$env:VOICE_ALLOWED_NUMBERS = "+8613800000000"      # 明显是测试号的号码白名单；仅开发用，生产用 secret 注入
Set-Location -LiteralPath (Join-Path $root "backend")
Write-Host "[backend] cwd = $(Get-Location)" -ForegroundColor DarkGray
Write-Host "[backend] uvicorn app.main:app --port 8000 --reload" -ForegroundColor Cyan
python -m uvicorn app.main:app --port 8000 --reload
