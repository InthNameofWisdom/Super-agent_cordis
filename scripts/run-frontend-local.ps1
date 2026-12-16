# 起本地前端在 5175，不注入 VITE_API_BASE：前端走相对路径，由 vite 代理到 8000（和 run-backend-fake.ps1 配对）
Set-Location "C:\Users\Thinkbook16pro\Desktop\super agent\frontend"
# 不设 VITE_API_BASE：让前端走相对路径 → 由 vite 代理到 127.0.0.1:8000
Remove-Item Env:VITE_API_BASE -ErrorAction SilentlyContinue
npm run dev -- --port 5175 --host localhost
