<#
  由 dev.ps1 调起：启动前端 Vite(5173)。
  也可以单独运行：pwsh -File scripts\run-frontend.ps1
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath (Join-Path $root "frontend")
if (-not (Test-Path -LiteralPath "node_modules")) {
    Write-Host "[frontend] 首次运行，先 npm install ..." -ForegroundColor Yellow
    npm install
}
Write-Host "[frontend] cwd = $(Get-Location)" -ForegroundColor DarkGray
Write-Host "[frontend] npm run dev" -ForegroundColor Cyan
npm run dev
