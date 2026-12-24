#!/usr/bin/env python3
"""真机验收：跑一次 `comfy_status` + 文生图（+ 可选 i2v/r2v 提交），并确认 `GET /media` 能取回产物。

为什么要这个脚本：`tests/test_comfy.py` 全程不联网（假 ComfyUI），它证明的是**我们自己**的逻辑；
"服务器上那些权重文件名还在不在、图提交得进去吗、产物真的能通过 /media 预览吗"只能在真机上验。
它复用 `backend/mcp/comfy_server.py`（按路径加载，就是被测的那份文件），一个字都不改它。

三条用法：

    python scripts/verify_comfy.py                 # 状态 + 文生图 + i2v/r2v 各提交一次（提交完就取消）
    python scripts/verify_comfy.py --skip-video    # 只跑图（快）
    python scripts/verify_comfy.py --check-models  # 只核对 workflow 里的权重名还在不在服务器上

`/media` 这一环是**在进程内**拉起的 FastAPI 应用（`httpx.ASGITransport`）：脚本不要求后端已经起着，
但走的是真的 `GET /media/{sid}/{path}` 路由。

令牌从哪来：`COMFYUI_API_KEY` 环境变量 → `backend/.env` → `~/.dsh/.credentials.yaml`
（**都不打印**；逐个试 `/system_stats`，哪一份拿到 200 就用哪一份并说明来源）。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
SERVER_PATH = BACKEND / "mcp" / "comfy_server.py"
WORKFLOW_DIR = BACKEND / "mcp" / "comfy_workflows"
CREDENTIALS = Path.home() / ".dsh" / ".credentials.yaml"


def load_server():
    sys.path.insert(0, str(BACKEND))
    spec = importlib.util.spec_from_file_location("comfy_server_for_verify", SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def env_file_values() -> dict[str, str]:
    path = BACKEND / ".env"
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def credentials_values() -> dict[str, str]:
    values: dict[str, str] = {}
    if not CREDENTIALS.is_file():
        return values
    for line in CREDENTIALS.read_text(encoding="utf-8", errors="replace").splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def candidate_keys() -> list[tuple[str, str]]:
    """(来源, 令牌) —— 只是候选，谁能用由 /system_stats 决定。"""
    out: list[tuple[str, str]] = []
    if (os.getenv("COMFYUI_API_KEY") or "").strip():
        out.append(("env:COMFYUI_API_KEY", os.environ["COMFYUI_API_KEY"].strip()))
    env = env_file_values()
    if env.get("COMFYUI_API_KEY"):
        out.append(("backend/.env", env["COMFYUI_API_KEY"]))
    creds = credentials_values()
    if creds.get("COMFYUI_API_KEY"):
        out.append(("~/.dsh/.credentials.yaml", creds["COMFYUI_API_KEY"]))
    return out


def resolve_base_url() -> str:
    raw = (os.getenv("COMFYUI_BASE_URL") or env_file_values().get("COMFYUI_BASE_URL") or "").strip()
    return raw.rstrip("/")


def pick_key(comfy, base: str) -> str:
    """试每一份候选令牌，选第一个 `/system_stats` 回 200 的；全都不行就报错（不回显令牌）。"""
    os.environ[comfy.BASE_URL_ENV] = base
    last = ""
    for source, token in candidate_keys():
        os.environ[comfy.API_KEY_ENV] = token
        try:
            payload, is_error = call(comfy, "comfy_status", {})
        except Exception as exc:  # noqa: BLE001 - 候选令牌失败只是"换下一份"
            last = f"{source}: {exc}"
            continue
        if not is_error:
            print(f"令牌来源：{source}（已用它拿到 {payload.get('version')}）")
            return token
        last = f"{source}: {payload['error']['code']} {payload['error']['message'][:120]}"
    raise SystemExit(
        "没有一份可用的 ComfyUI 令牌。最后一次失败：" + last + "\n"
        "→ 在 backend/.env 里把 COMFYUI_API_KEY 换成服务器当前认的那个（本脚本不打印任何令牌）。"
    )


def call(comfy, name: str, arguments: dict | None = None) -> tuple[dict, bool]:
    result = comfy.call_tool(name, arguments or {}, ROOT)
    return json.loads(result["content"][0]["text"]), bool(result["isError"])


# -- 各步骤 -------------------------------------------------------------------------


def step_status(comfy) -> dict:
    payload, is_error = call(comfy, "comfy_status", {})
    if is_error:
        raise SystemExit(f"comfy_status 失败：{payload['error']}")
    print(
        f"[status] reachable={payload['reachable']} version={payload['version']} "
        f"vram_free={payload['vram_free_gb']}GB/{payload['vram_total_gb']}GB "
        f"queue_running={payload['queue_running']} queue_pending={payload['queue_pending']}"
    )
    print(f"[status] device={payload.get('device')}")
    return payload


def step_check_models(comfy) -> int:
    """把每个 workflow 里的 Loader 取值拿去 `/object_info` 对一遍（不改任何文件）。"""
    object_info = json.loads(comfy.download("/object_info", {}).decode("utf-8", "replace"))
    fields = {
        "UNETLoader": ("unet_name", "unet_name"),
        "CLIPLoader": ("clip_name", "clip_name"),
        "VAELoader": ("vae_name", "vae_name"),
        "LoraLoaderModelOnly": ("lora_name", "lora_name"),
        "LoraLoader": ("lora_name", "lora_name"),
        "CheckpointLoaderSimple": ("ckpt_name", "ckpt_name"),
    }
    problems = 0
    for path in sorted(WORKFLOW_DIR.glob("*.json")):
        graph = json.loads(path.read_text(encoding="utf-8"))
        print(f"[models] {path.name}")
        for node_id, node in graph.items():
            spec = fields.get(node.get("class_type"))
            if not spec:
                continue
            field, object_field = spec
            value = node["inputs"].get(field)
            node_def = object_info.get(node["class_type"]) or {}
            allowed = ((node_def.get("input") or {}).get("required") or {}).get(object_field)
            allowed = allowed[0] if isinstance(allowed, list) and allowed else allowed
            ok = isinstance(allowed, list) and value in allowed
            print(f"    {'OK     ' if ok else 'MISSING'} {node_id}.{field} = {value}")
            problems += 0 if ok else 1
    print(f"[models] 缺失 {problems} 项")
    return 1 if problems else 0


def step_video(comfy, image_rel: str, keep_running: bool) -> None:
    """i2v 与 r2v 各提交一次：证明图被接受（prompt_id 非空 + 队列里看得见），然后取消。"""
    jobs: list[tuple[str, str]] = []
    for kind, tier in (("i2v", "balanced"), ("r2v", "fast")):
        payload, is_error = call(
            comfy,
            "comfy_generate_video",
            {
                "kind": kind,
                "tier": tier,
                "prompt": (
                    "A red cube sits on a white table; slow push-in, studio light, soft shadow. "
                    "Ambient room tone only."
                ),
                "image_path": image_rel,
                "wait_seconds": 0,
            },
        )
        if is_error:
            print(f"[video] {kind}:{tier} 提交失败：{payload['error']}")
            continue
        print(
            f"[video] {kind}:{tier} job_id={payload['job_id']} status={payload['status']} "
            f"length={payload['length']} {payload['width']}x{payload['height']} steps={payload['steps']} "
            f"uploaded={payload['uploaded']}"
        )
        jobs.append((f"{kind}:{tier}", payload["job_id"]))
    time.sleep(5)
    status, _ = call(comfy, "comfy_status", {})
    print(
        f"[video] 队列：running={status['queue_running']} pending={status['queue_pending']} "
        f"ids={status['running_job_ids']}"
    )
    for tag, job in jobs:
        payload, _ = call(comfy, "comfy_job", {"job_id": job})
        print(f"[video] {tag} 状态={payload['status']}（提交成功，图被 ComfyUI 接受）")
    if keep_running:
        print("[video] --keep-running：作业留在队列里（会真的占用显卡跑到出片）")
        return
    for tag, job in jobs:
        payload, _ = call(comfy, "comfy_cancel", {"job_id": job})
        print(
            f"[video] {tag} 取消 cancelled={payload['cancelled']} still_queued={payload['still_queued']} "
            f"interrupt_sent={payload['interrupt_sent']} delete_sent={payload['delete_sent']}"
        )


def e2e(comfy, args, base: str) -> int:
    """起进程内后端 → 建会话 → 用那个 sid 生成 → `GET /media` 取回 →（可选）提交视频。"""
    import httpx

    from app.config import Settings
    from app.main import create_app

    os.environ[comfy.WORKSPACE_ENV] = str(ROOT)
    os.environ[comfy.OUT_ROOT_ENV] = str(ROOT / "comfy_out")
    comfy_out = ROOT / "comfy_out"

    async def run() -> int:
        settings = Settings(
            mode="fake",
            provider="fake",
            model="fake-1",
            tools=("read", "mcp"),
            fake_step_delay=0.01,
            heartbeat=5.0,
            turn_timeout=30.0,
            session_ttl=1800.0,
            sweep_interval=3600.0,
            session_persist=False,
        )
        app = create_app(settings)
        await app.state.runtime.start()
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://verify"
        )
        try:
            response = await client.post(
                "/agent/stream", json={"prompt": "hi", "workspace": str(ROOT)}
            )
            sid = None
            for line in response.text.splitlines():
                if line.startswith("data:"):
                    frame = json.loads(line[5:].strip())
                    sid = frame.get("session_id") or sid
                    if sid:
                        break
            if not sid:
                raise SystemExit(f"没拿到会话 id：{response.status_code} {response.text[:200]}")
            print(f"[app] 进程内后端已就绪，会话 {sid}（workspace={ROOT}）")
            # 用后端签发的 sid 生成 —— `/media/<sid>/comfy_out/...` 里的 sid 就是它。
            os.environ[comfy.SESSION_ENV] = sid

            started = time.time()
            payload, is_error = call(
                comfy,
                "comfy_generate_image",
                {
                    "prompt": "a red cube on a white table, studio light",
                    "width": 768,
                    "height": 768,
                    "steps": 8,
                    "wait_seconds": 300,
                },
            )
            if is_error:
                raise SystemExit(f"comfy_generate_image 失败：{payload['error']}")
            job = payload["job_id"]
            print(f"[image] job_id={job} status={payload['status']} t={time.time() - started:.1f}s")
            while payload["status"] in ("queued", "running"):
                time.sleep(5)
                payload, is_error = call(comfy, "comfy_job", {"job_id": job})
                if is_error:
                    raise SystemExit(f"comfy_job 失败：{payload['error']}")
                print(f"[image] 轮询 status={payload['status']} t={time.time() - started:.1f}s")
            if payload["status"] != "done":
                raise SystemExit(f"作业没成功：{payload.get('error')}")
            first = payload["outputs"][0]
            target = ROOT / first["path"]
            print(
                f"[image] 产物 path={first['path']} url={first['url']} kind={first['kind']} "
                f"bytes={first['bytes']} 落盘={target.is_file()} "
                f"在 comfy_out/ 下={target.resolve().is_relative_to(comfy_out.resolve())}"
            )
            print(f"[image] 总用时 {time.time() - started:.1f}s")

            fetched = await client.get(first["url"])
            print(f"[media] GET {first['url']} -> {fetched.status_code} bytes={len(fetched.content)}")
            if fetched.status_code != 200:
                raise SystemExit(f"/media 没取回产物：{fetched.status_code} {fetched.text[:200]}")
            print(f"[media] Content-Type={fetched.headers.get('content-type')}")

            if not args.skip_video:
                step_video(comfy, first["path"], args.keep_running)
            return 0
        finally:
            await client.aclose()
            await app.state.runtime.aclose()

    return asyncio.run(run())


def main() -> int:
    parser = argparse.ArgumentParser(description="ComfyUI 真机验收（comfy MCP server + /media）")
    parser.add_argument("--skip-video", action="store_true", help="只跑文生图，不提交视频")
    parser.add_argument("--check-models", action="store_true", help="只核对 workflow 里的权重名")
    parser.add_argument("--keep-running", action="store_true", help="视频作业留在队列里（默认提交后取消）")
    args = parser.parse_args()

    comfy = load_server()
    base = resolve_base_url()
    if not base:
        raise SystemExit("没找到 COMFYUI_BASE_URL（环境变量或 backend/.env）")
    print(f"ComfyUI: {base}")
    pick_key(comfy, base)

    step_status(comfy)
    if args.check_models:
        return step_check_models(comfy)
    code = e2e(comfy, args, base)
    if code == 0:
        print("OK")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
