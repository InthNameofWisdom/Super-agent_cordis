import json, httpx, threading, time

import os
BASE = os.environ.get("PROBE_BASE", "http://127.0.0.1:8000")
PROMPT = """请立刻调用 ask_user 工具向我提一个问题，然后等我的回答，不要自己编造答案。

工具名是 mcp，参数形状是：
{"action":"call","server":"ask","name":"ask_user","arguments":{"question":"...","header":"...","options":[{"label":"..."}]}}

这次必须提问的内容（原样使用）：
- header: 重启方式
- question: 需要重启应用，您希望怎么重启？
- options: [{"label":"我从 IDE 重启","description":"推荐"},{"label":"你来停旧进程并起新实例","description":"需要本地 MySQL"}]

拿到工具结果后，在回答的最后用一句话明确写出我选的是哪个选项。"""

def watch(client):
    time.sleep(1)

with httpx.Client(timeout=300) as c:
    t0 = time.monotonic()
    sid = None
    with c.stream("POST", BASE + "/agent/stream", json={"prompt": PROMPT}) as r:
        for raw in r.iter_lines():
            if raw.startswith("event:"):
                name = raw.split(":", 1)[1].strip()
                el = round(time.monotonic() - t0, 1)
                print(f"[{el:>5}s] {name}")
            elif raw.startswith("data:"):
                data = json.loads(raw[5:].strip())
                if "session_id" in data and sid is None:
                    sid = data["session_id"]
                if "question_id" in data:
                    print("   QUESTION:", json.dumps(data, ensure_ascii=False)[:200])
                    ans = {"question_id": data["question_id"], "labels": [data["options"][0]["label"]], "custom": None}
                    resp = c.post(f"{BASE}/agent/{sid}/answer", json=ans)
                    print("   ANSWER ->", resp.status_code, resp.text[:120])
                if "stop_reason" in data:
                    print("   DONE:", data.get("stop_reason"))
print("session:", sid)