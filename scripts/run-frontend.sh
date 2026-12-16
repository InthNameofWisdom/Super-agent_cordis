#!/usr/bin/env bash
# 只起前端 Vite(5173)。与 scripts/run-frontend.ps1 对齐；首次运行会先 npm install。
# 首次使用： chmod +x scripts/*.sh
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root/frontend"
if [ ! -d node_modules ]; then
  echo "[frontend] 首次运行，先 npm install ..."
  npm install
fi
echo "[frontend] cwd = $(pwd)"
echo "[frontend] npm run dev"
exec npm run dev
