"""给前端注入一通演练电话：真帧走 POST /internal/call-events，用于看通话时间轴/音频。

用法：
    python scripts/simulate_call.py [session_id]
    SIMULATE_BASE=http://127.0.0.1:8011 python scripts/simulate_call.py   # 指向别的后端端口

不带 session_id 时取 /sessions 里最新的一条。
后端地址读环境变量 SIMULATE_BASE，缺省 http://127.0.0.1:8000
（8000 是 UI 代理写死指向的端口，即 run-backend-fake.ps1 / dev.ps1 起的后端）。
"""
import json, os, sys, urllib.request, urllib.error

BASE = os.environ.get("SIMULATE_BASE", "http://127.0.0.1:8000").rstrip("/")
CALL = "c-543d187c"   # 这通电话在 .evidence/call/ 下有真实音频文件

def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read() or b"{}")

def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")

sid = sys.argv[1] if len(sys.argv) > 1 else (get("/sessions")["sessions"][0]["session_id"])
print("target base:", BASE)
print("target session:", sid)

frames = [
    ("call_start", {"call_id": CALL}),
    ("call_turn", {"call_id": CALL, "role": "assistant", "text": "您好，这里是智能外呼中心。",
                   "at_ms": 0, "audio_path": f".evidence/call/{CALL}/play_00.wav"}),
    ("call_turn", {"call_id": CALL, "role": "merchant", "text": "[按键 1]", "at_ms": 3200}),
    ("call_end", {"call_id": CALL, "outcome": "completed", "duration_ms": 65000,
                  "transcript_path": f".evidence/call/{CALL}.jsonl"}),
]
for name, data in frames:
    st, body = post("/internal/call-events", {"event": name, "session_id": sid, **data})
    print(f"{name:11s} -> {st} {json.dumps(body, ensure_ascii=False)[:70]}")
