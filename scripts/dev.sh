#!/usr/bin/env bash
# 一键启动 Agent Playground：后端 FastAPI(8000) + 前端 Vite(5173)。与 scripts/dev.ps1 行为对齐。
#
# 与 ps1 的一处刻意差别：这里**默认带 uvicorn --reload**。Windows 沙箱下 --reload 依赖
# multiprocessing 命名管道，会反复崩溃，所以 ps1 默认不加；Linux 上没有这个限制，热重载是
# 白拿的（README §9「Ubuntu 部署」）。不想要：scripts/dev.sh --no-reload
#
# 首次使用（Windows 上无法提交执行位，得在 Linux 上自己补一次）：
#   chmod +x scripts/*.sh
#
# 用法： scripts/dev.sh [--backend-only|--frontend-only] [--no-reload]
# 日志： .dev-logs/backend.{out,err}.log / .dev-logs/frontend.{out,err}.log
# 停止： scripts/stop-dev.sh
set -euo pipefail

port_backend=8000
port_frontend=5173
reload=1
backend_only=0
frontend_only=0
for arg in "$@"; do
  case "$arg" in
    --no-reload) reload=0 ;;
    --backend-only) backend_only=1 ;;
    --frontend-only) frontend_only=1 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
log_dir="$root/.dev-logs"
mkdir -p "$log_dir"

# Ubuntu 常常只有 python3（没有裸 python）：这里优先 python3，$PYTHON 可覆盖。
python_bin="${PYTHON:-}"
if [ -z "$python_bin" ]; then
  if command -v python3 >/dev/null 2>&1; then python_bin=python3; else python_bin=python; fi
fi

port_listening() {
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

http_ok() {
  local url="$1"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS -m 2 -o /dev/null "$url" 2>/dev/null
  else
    "$python_bin" - "$url" <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as response:
        sys.exit(0 if response.status < 400 else 1)
except Exception:
    sys.exit(1)
PY
  fi
}

wait_http() {
  local url="$1" seconds="$2" i=0
  while [ "$i" -lt "$seconds" ]; do
    if http_ok "$url"; then return 0; fi
    i=$((i + 1))
    sleep 1
  done
  return 1
}

if [ "$frontend_only" -eq 0 ]; then
  if port_listening "$port_backend"; then
    echo "[skip ] $port_backend 已在监听，后端似乎已在运行"
  else
    echo "[start] 后端 FastAPI -> http://127.0.0.1:$port_backend"
    uvicorn_args=(-m uvicorn app.main:app --port "$port_backend")
    if [ "$reload" -eq 1 ]; then uvicorn_args+=(--reload); fi
    (
      cd "$root/backend"
      PYTHONIOENCODING=utf-8 "$python_bin" "${uvicorn_args[@]}"
    ) >"$log_dir/backend.out.log" 2>"$log_dir/backend.err.log" &
    echo "        pid=$!  日志: .dev-logs/backend.err.log"
  fi
fi

if [ "$backend_only" -eq 0 ]; then
  if port_listening "$port_frontend"; then
    echo "[skip ] $port_frontend 已在监听，前端似乎已在运行"
  else
    echo "[start] 前端 Vite -> http://localhost:$port_frontend"
    if [ ! -d "$root/frontend/node_modules" ]; then
      echo "[init ] 首次运行：先 npm install（可能要几分钟）"
      ( cd "$root/frontend" && npm install )
    fi
    ( cd "$root/frontend" && npm run dev ) \
      >"$log_dir/frontend.out.log" 2>"$log_dir/frontend.err.log" &
    echo "        pid=$!  日志: .dev-logs/frontend.out.log"
  fi
fi

if [ "$frontend_only" -eq 0 ]; then
  echo "[wait ] 等待后端 /health ..."
  if wait_http "http://127.0.0.1:$port_backend/health" 45; then
    echo "[ ok  ] 后端就绪"
  else
    echo "[fail ] 后端 45s 内没起来，看 .dev-logs/backend.err.log"
  fi
fi

if [ "$backend_only" -eq 0 ]; then
  echo "[wait ] 等待前端 ..."
  if wait_http "http://localhost:$port_frontend/" 90; then
    echo "[ ok  ] 打开 http://localhost:$port_frontend"
  else
    echo "[fail ] 前端 90s 内没起来，看 .dev-logs/frontend.out.log"
  fi
fi

echo ""
echo "停止全部: scripts/stop-dev.sh"
