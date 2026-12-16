#!/usr/bin/env bash
# 只起后端 FastAPI(8000)。dev.sh 用的是同一套命令；也可以单独跑。
#
# 与 scripts/run-backend.ps1 对齐，差别：默认带 --reload（Linux 可用；Windows 沙箱里会崩，
# 见 README §9）。首次使用： chmod +x scripts/*.sh
#
# 用法： scripts/run-backend.sh [--port N] [--no-reload]
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
port=8000
reload=1
while [ $# -gt 0 ]; do
  case "$1" in
    --port) port="$2"; shift 2 ;;
    --no-reload) reload=0; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

python_bin="${PYTHON:-}"
if [ -z "$python_bin" ]; then
  if command -v python3 >/dev/null 2>&1; then python_bin=python3; else python_bin=python; fi
fi

cd "$root/backend"
export PYTHONIOENCODING=utf-8
uvicorn_args=(-m uvicorn app.main:app --port "$port")
if [ "$reload" -eq 1 ]; then uvicorn_args+=(--reload); fi
echo "[backend] cwd = $(pwd)"
echo "[backend] $python_bin ${uvicorn_args[*]}"
exec "$python_bin" "${uvicorn_args[@]}"
