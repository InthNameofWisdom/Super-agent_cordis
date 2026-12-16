#!/usr/bin/env bash
# 依次跑五个验收脚本（与 scripts/run-verify-all.ps1 对齐）。
#
# 刻意**不**加 set -e：一个脚本红了也要把后面的跑完，最后按失败个数给退出码，
# 免得"第一个红了=后面全没跑"被误读成"后面都过了"。
#
# 首次使用： chmod +x scripts/*.sh
# 用法： scripts/run-verify-all.sh
set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
export PYTHONIOENCODING=utf-8
export PYTHONUNBUFFERED=1
unset SESSION_PERSIST || true

python_bin="${PYTHON:-}"
if [ -z "$python_bin" ]; then
  if command -v python3 >/dev/null 2>&1; then python_bin=python3; else python_bin=python; fi
fi

failed=0
run_one() {
  local label="$1"
  shift
  "$python_bin" "$@" 2>&1
  local code=$?
  echo "===== END $label exit=$code ====="
  if [ "$code" -ne 0 ]; then failed=$((failed + 1)); fi
}

run_one verify_sessions scripts/verify_sessions.py
run_one verify_e2e_mock scripts/verify_e2e.py --mode mock
run_one verify_ask scripts/verify_ask.py
run_one verify_subagents scripts/verify_subagents.py
run_one verify_cordis scripts/verify_cordis.py
echo "ALL SCRIPTS DONE failed=$failed"
[ "$failed" -eq 0 ]
