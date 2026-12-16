# 起 fake 后端在 8000（前端 UI 代理默认指向这里）；真模型用 dev.ps1
# 等价物：fake 模型 + VOICE_ENABLED=1 + qwen-stub TTS，打通话/语音链路时用这个
# 端口默认 8000 且不要随便改：frontend/vite.config.ts 的代理 target 写死指向 8000。
# -Port 只用于「本机 8000 已被占用，临时验证脚本本身」：scripts\run-backend-fake.ps1 -Port 8021
param([int]$Port = 8000)
$env:AGENT_MODE = "fake"
$env:FAKE_STEP_DELAY_SECONDS = "1.2"
$env:VOICE_ENABLED = "1"
$env:VOICE_APPROVAL_SECRET = "p3b-verify-secret"
$env:VOICE_ALLOWED_NUMBERS = "+8613800000000"
$env:TTS_PROVIDER = "qwen-stub"
$env:PYTHONIOENCODING = "utf-8"
Set-Location "C:\Users\Thinkbook16pro\Desktop\super agent\backend"
python -m uvicorn app.main:app --port $Port --log-level warning
