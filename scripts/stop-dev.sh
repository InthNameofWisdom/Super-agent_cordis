#!/usr/bin/env bash
# 停掉 Agent Playground：按端口杀（lsof / fuser），不依赖 .dev-logs/pids.json。
# ps1 版本先读 pids.json 再退 netstat；这里只按端口 —— 后端/前端都是"谁占着 8000/5173 就是谁"。
#
# 首次使用： chmod +x scripts/*.sh
# 用法： scripts/stop-dev.sh [port ...]        默认 8000 5173
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ports=("$@")
if [ ${#ports[@]} -eq 0 ]; then ports=(8000 5173); fi

pids_on_port() {
  local port="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -ti:"$port" 2>/dev/null || true
    return 0
  fi
  if command -v fuser >/dev/null 2>&1; then
    fuser -n tcp "$port" 2>/dev/null | tr -s ' ' '\n' | grep -E '^[0-9]+$' || true
    return 0
  fi
  echo "[warn ] 既没有 lsof 也没有 fuser：装一个（apt install lsof）或用 ss -ltnp 手动找 pid" >&2
  return 1
}

for port in "${ports[@]}"; do
  found="$(pids_on_port "$port" | grep -E '^[0-9]+$' || true)"
  if [ -z "$found" ]; then
    echo "[skip] $port 没有监听进程"
    continue
  fi
  for pid in $found; do
    echo "[stop] pid=$pid (port:$port)"
    kill -TERM "$pid" 2>/dev/null || true
  done
  sleep 1
  for pid in $found; do
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
done

# ps1 时代留下的产物：本脚本不写也不读，顺手清掉免得误导。
rm -f "$root/.dev-logs/pids.json"
echo "完成。"
