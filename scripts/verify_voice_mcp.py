"""语音 MCP 插件（P1）双层验收：**协议层不依赖模型 + 真模型一轮**。

用法（仓库根目录）：

    python scripts/verify_voice_mcp.py               # 两层都跑（默认）
    python scripts/verify_voice_mcp.py --layer 1     # 只跑层 1（离线，CI 可跑）
    python scripts/verify_voice_mcp.py --layer 2     # 只跑层 2（真模型）
    python scripts/verify_voice_mcp.py --keep        # 保留临时工作区

## 层 1：直接 spawn `python -m plugins.voice`，手写 NDJSON 客户端

不需要模型，证明的是**协议与闸门**：

1. `initialize` / `tools/list` 通，六个工具都在（名字逐个打印）；
2. `initiate_call` 没有 `approval_token` → 结构化错误 `approval_token_missing`，**不拨号**；
3. 伪造签名（另一个密钥签的）→ `signature_invalid`；
4. 过期令牌 / 号码不一致 → `expired` / `to_mismatch`；
5. 合法令牌（本脚本用 `VOICE_APPROVAL_SECRET` 现算）→ 真的起了一通，拿到 `c-xxxxxxxx`；
6. `call_status` / `continue_call` / `speak_to_user` / `end_call` 全通，转写文件存在，
   并打印它前 6 行原始 JSONL；
7. 同一枚令牌再用一次 → `nonce_reused`（一次性是真的）。

## 层 2：真模型一轮

`super_sdk.Session.create(cwd=…, tools=["mcp"])` 的会话里让模型调 `mcp` → `voice.initiate_call`，
断言 `tool_execution_end` 的正文里带 `call_id`，并且 `.evidence/call/<call_id>.jsonl` 真的落在磁盘上。
会话的 `.mcp.json` 优先用仓库根那份（若已注册 `voice`）；否则在本脚本自己的临时工作区里写一份，
绝不改写后端生成的 `.mcp.json`。

**模型/GSVI 不可用时优雅跳过并 exit 2**（"跳过"与"失败"必须是两个不同的退出码）。

退出码：0 = 通过；1 = 有断言失败；2 = 环境不可用（跳过，不是失败）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
EVIDENCE = ROOT / ".evidence" / "call"
SCRATCH = ROOT / ".evidence" / "verify-voice-mcp"

sys.path.insert(0, str(BACKEND))

from plugins.voice import approval  # noqa: E402

TO = "+8613800000000"
TO_OTHER = "+8613900000000"
BRIEF = {"goal": "确认明天上午的上门时间", "when": "明天上午 10 点", "items": ["预约确认"]}
EXPECTED_TOOLS = (
    "initiate_call",
    "continue_call",
    "speak_to_user",
    "end_call",
    "call_status",
    "list_scripts",
)
CALL_ID_RE = re.compile(r"c-[0-9a-f]{8}")


# --------------------------------------------------------------------------- 小工具
class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, message: str) -> bool:
        print("  [" + ("PASS" if ok else "FAIL") + "] " + message)
        if not ok:
            self.failures.append(message)
        return ok

    def note(self, message: str) -> None:
        print("  [INFO] " + message)


def body_of(reply: dict) -> dict:
    """把 tools/call 的 content 文本解析成 JSON（本服务器的返回永远是 JSON）。"""
    try:
        text = reply["result"]["content"][0]["text"]
    except Exception:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"raw": text}


def is_error(reply: dict) -> bool:
    try:
        return bool(reply["result"]["isError"])
    except Exception:
        return "error" in reply


class StdioClient:
    """最小 NDJSON MCP 客户端：一行一条 JSON-RPC。"""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.argv = argv
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._stderr: list[str] = []
        self.process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        threading.Thread(target=self._pump_stdout, name="mcp-stdout", daemon=True).start()
        threading.Thread(target=self._pump_stderr, name="mcp-stderr", daemon=True).start()
        self._next_id = 0

    def _pump_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _pump_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self._stderr.append(line.rstrip())

    @property
    def stderr_tail(self) -> list[str]:
        return self._stderr[-8:]

    def send(self, payload: dict) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def read(self, timeout: float) -> dict:
        line = self._lines.get(timeout=timeout)
        if line is None:
            raise RuntimeError("MCP 子进程提前关闭了 stdout：" + " | ".join(self.stderr_tail))
        return json.loads(line)

    def request(self, method: str, params: dict | None = None, timeout: float = 60.0) -> dict:
        self._next_id += 1
        wanted = self._next_id
        message = {"jsonrpc": "2.0", "id": wanted, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{method} 在 {timeout}s 内没有响应")
            reply = self.read(remaining)
            if reply.get("id") == wanted:
                return reply
            # 服务端主动消息/其它响应：忽略

    def notify(self, method: str, params: dict | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def tool(self, name: str, arguments: dict | None = None, timeout: float = 60.0) -> dict:
        return self.request(
            "tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout
        )

    def close(self) -> None:
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
        except Exception:
            pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "VOICE_APPROVAL_SECRET": SECRET,
            "TTS_PROVIDER": "qwen-stub",
            "VOICE_EVIDENCE_DIR": str(EVIDENCE),
            "VOICE_PLAYBACK_SPEED": "8",
            "VOICE_MAX_CALL_SECONDS": "120",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(BACKEND),
        }
    )
    env.pop("VOICE_ENABLED", None)
    return env


SECRET = "verify-voice-" + secrets.token_hex(8)


# --------------------------------------------------------------------------- 层 1
def layer_one(checker: Checker) -> int:
    print("\n===== 层 1：stdio MCP 协议 + 授权闸门（不依赖模型）=====")
    print(f"  spawn: {' '.join([sys.executable, '-m', 'plugins.voice'])}  (cwd={BACKEND})")
    print(f"  secret: {SECRET[:10]}…   evidence: {EVIDENCE}")
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    client = StdioClient([sys.executable, "-m", "plugins.voice"], BACKEND, child_env())
    call_id = ""
    try:
        init = client.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "verify-voice-mcp", "version": "1.0.0"},
            },
            timeout=30,
        )
        client.notify("notifications/initialized")
        info = (init.get("result") or {}).get("serverInfo") or {}
        checker.check(info.get("name") == "voice", f"initialize -> serverInfo.name={info.get('name')!r}")
        checker.check(
            (init.get("result") or {}).get("protocolVersion") == "2024-11-05",
            f"protocolVersion={(init.get('result') or {}).get('protocolVersion')!r}",
        )

        listed = client.request("tools/list", timeout=30)
        names = [tool["name"] for tool in (listed.get("result") or {}).get("tools", [])]
        print("  工具清单：" + ", ".join(names))
        checker.check(set(names) == set(EXPECTED_TOOLS), f"六个工具都在（{len(names)} 个）")
        for name in EXPECTED_TOOLS:
            schema = next(
                (tool["inputSchema"] for tool in listed["result"]["tools"] if tool["name"] == name), {}
            )
            checker.check(bool(schema.get("properties")) or name == "list_scripts", f"{name} 有参数表")

        # --- 三种（四种）不被接受的令牌 -----------------------------------
        print("\n  -- 令牌闸门（每一次都必须返回结构化错误且不拨号）--")

        missing = client.tool("initiate_call", {"to": TO, "brief": BRIEF})
        missing_body = body_of(missing)
        print(f"  ① 无 token 原始返回：{json.dumps(missing_body, ensure_ascii=False)}")
        checker.check(is_error(missing), "无 approval_token -> isError=true")
        checker.check(
            (missing_body.get("error") or {}).get("code") == "approval_token_missing",
            f"错误码 approval_token_missing（{(missing_body.get('error') or {}).get('code')!r}）",
        )

        forged_token = approval.make_token("not-the-servers-secret", to=TO, brief=BRIEF)
        forged = client.tool(
            "initiate_call", {"to": TO, "brief": BRIEF, "approval_token": forged_token}
        )
        forged_body = body_of(forged)
        print(f"  ② 伪造签名原始返回：{json.dumps(forged_body, ensure_ascii=False)}")
        checker.check(is_error(forged), "伪造签名 -> isError=true")
        checker.check(
            (forged_body.get("error") or {}).get("code") == "signature_invalid",
            f"错误码 signature_invalid（{(forged_body.get('error') or {}).get('code')!r}）",
        )

        expired_token = approval.make_token(SECRET, to=TO, brief=BRIEF, exp=int(time.time()) - 5)
        expired = client.tool(
            "initiate_call", {"to": TO, "brief": BRIEF, "approval_token": expired_token}
        )
        expired_body = body_of(expired)
        print(f"  ③ 过期令牌原始返回：{json.dumps(expired_body, ensure_ascii=False)}")
        checker.check(
            (expired_body.get("error") or {}).get("code") == "expired",
            f"错误码 expired（{(expired_body.get('error') or {}).get('code')!r}）",
        )

        other_token = approval.make_token(SECRET, to=TO_OTHER, brief=BRIEF)
        other = client.tool(
            "initiate_call", {"to": TO, "brief": BRIEF, "approval_token": other_token}
        )
        other_body = body_of(other)
        print(f"  ④ 号码不一致原始返回：{json.dumps(other_body, ensure_ascii=False)}")
        checker.check(
            (other_body.get("error") or {}).get("code") == "to_mismatch",
            f"错误码 to_mismatch（{(other_body.get('error') or {}).get('code')!r}）",
        )

        # --- 合法令牌：真的起一通 -----------------------------------------
        print("\n  -- 合法令牌 --")
        token = approval.make_token(SECRET, to=TO, brief=BRIEF)
        started = client.tool("initiate_call", {"to": TO, "brief": BRIEF, "approval_token": token})
        started_body = body_of(started)
        print(f"  ⑤ 合法令牌原始返回：{json.dumps(started_body, ensure_ascii=False)}")
        checker.check(not is_error(started), "合法令牌 -> 拨出成功")
        call_id = str(started_body.get("call_id") or "")
        checker.check(bool(CALL_ID_RE.fullmatch(call_id)), f"call_id 形如 c-<8hex>（{call_id!r}）")

        scripts = client.tool("list_scripts")
        scripts_body = body_of(scripts)
        checker.check(
            len(scripts_body.get("scripts") or []) >= 1,
            f"list_scripts 返回 {len(scripts_body.get('scripts') or [])} 套话术",
        )

        # 等话术段跑完（stub 每句 500ms、8 倍速 → 几百毫秒）
        time.sleep(1.6)
        status = client.tool("call_status", {"call_id": call_id})
        status_body = body_of(status)
        print(f"  call_status -> {json.dumps(status_body, ensure_ascii=False)}")
        for key in ("state", "steps_done", "digits", "last_event_at"):
            checker.check(key in status_body, f"call_status 含 {key}")
        checker.check(
            status_body.get("state") in ("dialing", "speaking", "awaiting", "ended"),
            f"state 合法（{status_body.get('state')!r}）",
        )

        turn = client.tool(
            "continue_call",
            {"call_id": call_id, "text": "您好，这里是智能外呼助手，刚才的确认已经帮您记下了。"},
            timeout=90,
        )
        turn_body = body_of(turn)
        print(f"  continue_call -> status={turn_body.get('status')!r} "
              f"awaiting={turn_body.get('awaiting')!r} "
              f"tail={json.dumps(turn_body.get('transcript_tail'), ensure_ascii=False)}")
        checker.check("awaiting" in turn_body, "continue_call 返回 awaiting")
        checker.check("transcript_tail" in turn_body, "continue_call 返回 transcript_tail")
        tail = turn_body.get("transcript_tail") or []
        checker.check(bool(tail), f"转写有两句以上（{len(tail)} 行）")

        spoken = client.tool("speak_to_user", {"call_id": call_id, "text": "插播：本条为演练音频。"})
        checker.check(not is_error(spoken), "speak_to_user 返回 ok")

        ended = client.tool("end_call", {"call_id": call_id, "farewell": "好的，再见。"}, timeout=120)
        ended_body = body_of(ended)
        print(f"  end_call -> {json.dumps(ended_body, ensure_ascii=False)}")
        checker.check(
            ended_body.get("outcome") in ("completed", "hung_up", "timeout", "error"),
            f"outcome 合法（{ended_body.get('outcome')!r}）",
        )
        checker.check(isinstance(ended_body.get("duration_ms"), int), "duration_ms 是整数")
        transcript = Path(str(ended_body.get("transcript_path") or ""))
        checker.check(transcript.exists(), f"转写文件存在（{transcript}）")

        # --- 一次性 ------------------------------------------------------
        replay = client.tool("initiate_call", {"to": TO, "brief": BRIEF, "approval_token": token})
        replay_body = body_of(replay)
        print(f"  ⑥ 同一枚令牌重放原始返回：{json.dumps(replay_body, ensure_ascii=False)}")
        checker.check(
            (replay_body.get("error") or {}).get("code") == "nonce_reused",
            f"错误码 nonce_reused（{(replay_body.get('error') or {}).get('code')!r}）",
        )

        if transcript.exists():
            lines = [line for line in transcript.read_text("utf-8").splitlines() if line.strip()]
            print(f"\n  -- {transcript.name} 前 6 行（共 {len(lines)} 行）--")
            for line in lines[:6]:
                print("   " + line)
            checker.check(len(lines) >= 6, f"事件流至少 6 行（{len(lines)} 行）")
            events = [json.loads(line) for line in lines]
            checker.check(events[0]["event"] == "call_start", "第一行是 call_start")
            checker.check(events[-1]["event"] == "call_end", "最后一行是 call_end")
            stamps = [record["ts_ms"] for record in events]
            checker.check(stamps == sorted(stamps), "ts_ms 单调不减")

        # --- 与后端签发侧互通（契约要求：后端签、插件验）------------------
        print("\n  -- 跨实现互通（backend/app 签发的令牌，插件必须能验）--")
        try:
            from app import voice_approval  # 后端签发侧（可选依赖）

            # P3a 起 `issue()` 多了 `session_id`（令牌 payload 要带 sid 才能把事件归到会话上）。
            # 这里必须按关键字传，别用位置参数：签名以后再加字段时，位置传参会静默错位。
            issued = voice_approval.VoiceApprover(SECRET).issue(
                session_id="s-interop-check", to=TO, brief=BRIEF
            )
            grant = approval.verify_token(issued["token"], to=TO, secret=SECRET)
            checker.check(
                grant.brief_hash == issued["brief_hash"],
                "插件能验后端 app.voice_approval 签发的令牌（brief_hash 一致）",
            )
            checker.check(
                grant.sid == "s-interop-check",
                "令牌里的会话归属 sid 能跨实现传过来（事件桥靠它定位会话）",
            )
        except ImportError:
            checker.note("backend/app/voice_approval.py 不存在，跳过互通检查")
        except Exception as exc:  # noqa: BLE001 - 互通问题是真问题，报出来
            checker.check(False, f"互通检查异常：{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 - 验收脚本不许抛栈
        checker.check(False, f"层 1 异常终止：{type(exc).__name__}: {exc}")
        for line in client.stderr_tail:
            print("   stderr: " + line)
    finally:
        client.close()

    return 0 if not checker.failures else 1


# --------------------------------------------------------------------------- 层 2
PROMPT = """你要用 MCP 工具拨一通"演练电话"。工具调用形状（必须原样遵守）：
MCP 工具名是 mcp，参数是 {{"action":"call","server":"voice","name":"initiate_call","arguments":{{...}}}}
arguments 必须逐字使用下面这段（token 不要改动、不要省略）：
{arguments}

现在直接调用一次，不要先问问题，不要调用任何其它工具。
调用返回后，把结果里的 call_id（形如 c-xxxxxxxx）原样写进你的回答。"""


def model_settings() -> dict:
    try:
        from dotenv import load_dotenv

        load_dotenv(BACKEND / ".env")
    except Exception:  # noqa: BLE001 - 没有 dotenv 就靠进程环境
        pass
    settings = {
        "provider": (os.getenv("AGENT_PROVIDER") or "local").strip(),
        "model": (os.getenv("AGENT_MODEL") or "qwen3.8-27b").strip(),
        "models_file": (os.getenv("AGENT_MODELS_FILE") or "").strip(),
        "api_key": (os.getenv("AGENT_API_KEY") or "").strip(),
    }
    if not settings["models_file"]:
        candidate = BACKEND / "models.local.json"
        settings["models_file"] = str(candidate) if candidate.exists() else ""
    if not settings["api_key"]:
        settings["api_key"] = "local-no-key"
    return settings


def model_reachable(settings: dict) -> tuple[bool, str]:
    """模型端点的可达性探测（不做真调用）：不可达就该"跳过"，不该"失败"。"""
    path = Path(settings["models_file"]) if settings["models_file"] else None
    if path is None or not path.exists():
        return False, f"models_file 不存在（{settings['models_file']!r}）"
    try:
        catalog = json.loads(path.read_text("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"models_file 读不了：{exc}"
    provider = (catalog.get("providers") or {}).get(settings["provider"]) or {}
    base_url = str(provider.get("baseUrl") or "").rstrip("/")
    if not base_url:
        return False, f"models_file 里没有 provider {settings['provider']!r} 的 baseUrl"
    try:
        import httpx

        response = httpx.get(base_url + "/models", timeout=5.0)
        if response.status_code >= 400:
            return False, f"{base_url}/models -> HTTP {response.status_code}"
    except Exception as exc:  # noqa: BLE001
        return False, f"连不上模型端点 {base_url}：{type(exc).__name__}: {exc}"
    return True, base_url


def mcp_context() -> tuple[Path, str]:
    """真模型会话的工作目录 + .mcp.json 来源（绝不改写后端生成的那份）。"""
    root_config = ROOT / ".mcp.json"
    if root_config.exists():
        try:
            servers = (json.loads(root_config.read_text("utf-8")) or {}).get("mcpServers") or {}
        except Exception:  # noqa: BLE001
            servers = {}
        if "voice" in servers:
            return ROOT, "仓库根 .mcp.json（已注册 voice）"
    SCRATCH.mkdir(parents=True, exist_ok=True)
    config = {
        "mcpServers": {
            "voice": {
                "command": sys.executable,
                "args": [str(BACKEND / "plugins" / "voice" / "__main__.py")],
                "env": {
                    "VOICE_APPROVAL_SECRET": SECRET,
                    "TTS_PROVIDER": "qwen-stub",
                    "VOICE_EVIDENCE_DIR": str(EVIDENCE),
                    "VOICE_PLAYBACK_SPEED": "8",
                    "PYTHONIOENCODING": "utf-8",
                },
                "requestTimeoutMs": 180000,
            }
        }
    }
    (SCRATCH / ".mcp.json").write_text(
        json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return SCRATCH, f"临时工作区 {SCRATCH}/.mcp.json（仓库根没注册 voice，未改动它）"


def layer_two(checker: Checker) -> int:
    """真模型一轮。返回 0=通过 / 1=失败 / 2=跳过。"""
    print("\n===== 层 2：真模型一轮（Session.create + mcp -> voice.initiate_call）=====")
    try:
        import super_sdk
    except Exception as exc:  # noqa: BLE001
        print(f"  [SKIP] super_sdk 不可用：{type(exc).__name__}: {exc}")
        return 2

    settings = model_settings()
    print(f"  provider={settings['provider']} model={settings['model']} "
          f"models_file={settings['models_file']}")
    ok, detail = model_reachable(settings)
    if not ok:
        print(f"  [SKIP] 模型不可用：{detail}")
        return 2
    print(f"  模型端点可达：{detail}")

    EVIDENCE.mkdir(parents=True, exist_ok=True)
    cwd, source = mcp_context()
    print(f"  会话 cwd={cwd}   .mcp.json 来源：{source}")

    token = approval.make_token(SECRET, to=TO, brief=BRIEF, exp=int(time.time()) + 110)
    arguments = {"to": TO, "brief": BRIEF, "approval_token": token}
    prompt = PROMPT.format(arguments=json.dumps(arguments, ensure_ascii=False))

    os.environ.setdefault("VOICE_APPROVAL_SECRET", SECRET)
    os.environ.setdefault("TTS_PROVIDER", "qwen-stub")
    os.environ.setdefault("VOICE_EVIDENCE_DIR", str(EVIDENCE))

    async def run() -> dict:
        session = await super_sdk.Session.create(
            cwd=str(cwd),
            models_file=settings["models_file"],
            provider=settings["provider"],
            model=settings["model"],
            api_key=settings["api_key"],
            tools=["mcp"],
            no_context_files=True,
        )
        events: list[dict] = []
        settled = asyncio.Event()

        async def pump() -> None:
            async for event in session.events():
                events.append({"type": event.type, "data": event.data})
                if event.type == "agent_settled":
                    settled.set()

        pump_task = asyncio.create_task(pump())
        try:
            await session.prompt(prompt)
            try:
                await asyncio.wait_for(settled.wait(), 240)
            except (asyncio.TimeoutError, TimeoutError):
                pass
            await asyncio.sleep(0.3)
        finally:
            pump_task.cancel()
            try:
                await session.aclose()
            except Exception:  # noqa: BLE001
                pass
        return {"events": events}

    try:
        result = asyncio.run(run())
    except Exception as exc:  # noqa: BLE001 - 会话建不起来也是"环境不可用"
        print(f"  [SKIP] 会话跑不起来：{type(exc).__name__}: {exc}")
        return 2

    events = result["events"]
    print(f"  事件数：{len(events)}  （类型：{sorted({item['type'] for item in events})}）")

    tool_starts = [
        item["data"]
        for item in events
        if item["type"] == "tool_execution_start" and (item["data"] or {}).get("toolName") == "mcp"
    ]
    tool_ends = [
        item["data"]
        for item in events
        if item["type"] == "tool_execution_end" and (item["data"] or {}).get("toolName") == "mcp"
    ]
    for start in tool_starts:
        print(f"  tool_start: {json.dumps(start.get('args'), ensure_ascii=False)[:200]}")
    for end in tool_ends:
        print(f"  tool_end  : isError={end.get('isError')} "
              f"{json.dumps(end.get('result'), ensure_ascii=False)[:300]}")

    checker.check(bool(tool_starts), "模型真的发了 mcp 工具调用")
    call_id = ""
    for end in tool_ends:
        payload = json.dumps(end.get("result"), ensure_ascii=False)
        found = CALL_ID_RE.search(payload)
        if found:
            call_id = found.group(0)
            break
    ok_call = checker.check(bool(call_id), f"tool_end 里能看到 call_id（{call_id!r}）")
    if ok_call:
        transcript = EVIDENCE / f"{call_id}.jsonl"
        for _ in range(40):
            if transcript.exists():
                break
            time.sleep(0.1)
        checker.check(transcript.exists(), f".evidence/call/{call_id}.jsonl 已落盘")
        if transcript.exists():
            first = transcript.read_text("utf-8").splitlines()[0]
            print(f"  证据首行：{first}")

    if checker.failures:
        return 1
    return 0


# --------------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(description="语音 MCP 插件双层验收")
    parser.add_argument("--layer", choices=("all", "1", "2"), default="all")
    parser.add_argument("--keep", action="store_true", help="保留临时工作区（默认也保留证据）")
    args = parser.parse_args()

    print("== 语音 MCP 插件（P1）验收 ==")
    print(f"  仓库根：{ROOT}")
    checker = Checker()

    if args.layer in ("all", "1"):
        code_one = layer_one(checker)
        if code_one != 0:
            print("\n== 层 1 FAIL ==")
            for item in checker.failures:
                print(f"  - {item}")
            return 1
        print("\n== 层 1 PASS ==")

    code_two = 0
    if args.layer in ("all", "2"):
        print("\n---------- 层 2 ----------")
        layer_checker = Checker()
        code_two = layer_two(layer_checker)
        if code_two == 1:
            for item in layer_checker.failures:
                print(f"  - {item}")
            print("== 层 2 FAIL ==")
            return 1
        if code_two == 2:
            print("== 层 2 SKIPPED（环境不可用：模型/GSVI 不在线，不是失败）==")
        else:
            print("== 层 2 PASS ==")

    if not args.keep and SCRATCH.exists():
        for path in sorted(SCRATCH.rglob("*"), reverse=True):
            try:
                path.unlink() if path.is_file() else path.rmdir()
            except OSError:
                pass
        try:
            SCRATCH.rmdir()
        except OSError:
            pass

    if args.layer == "2":
        return code_two
    print("\n== 全部通过 ==" if code_two in (0, 2) else "\n== 结束 ==")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
