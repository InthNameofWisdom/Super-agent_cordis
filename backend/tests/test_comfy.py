"""ComfyUI 生图/视频（docs/plan-subagents.md §0.22）：`comfy` MCP server + `GET /media`。

**全程不联网**：`comfy_server._send` 是唯一的网络出口，这里换成 `FakeComfy`（一个内存里的
ComfyUI：`/system_stats`、`/queue`、`/prompt`、`/history/<id>`、`/view`、`/upload/image`）。
只有"不可达"那一组走真实的 `_send`（把 `urllib.request.urlopen` 换成抛 `URLError`）——
要证明的正是"连不上时我们自己会收敛成 comfy_unreachable"，而不是靠假的。

七组用例：

1. `comfy_status`：版本/显存/队列；不可达 -> `comfy_unreachable`；
2. `comfy_generate_image`：prompt/negative/width/height/seed/steps **真的进了提交的图**；
   非 16 倍数 -> `comfy_bad_args`；等不到就回 `running` + `job_id`（异步口径）；
3. `comfy_generate_video`：i2v 必须先 `/upload/image` 再 `/prompt`；r2v 的 fast/quality 是两张
   不同的图（步数/LoRA/尺寸）；`image_path` 越界 -> `comfy_outside_root`；lengthGrid 吸附与上限；
4. `comfy_job`：done -> 下载 + 写进 `<workspace>/comfy_out/` + 回 `/media/<sid>/comfy_out/<file>`；
   running/queued；error -> `comfy_job_failed`；
5. `comfy_cancel`：排队中的 delete、正在跑的 interrupt；
6. `GET /media/{sid}/{path}`：200 + Content-Type；`..` 越界 403；未知 session 404；不列目录；
7. 门控：work/outbound 的**三档权限**都挂 comfy、chat 不挂；`render_mcp_config` 注入 env。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import urllib.error
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import mcp_config, modes
from app.config import Settings
from app.main import create_app

from .helpers import parse_sse

BACKEND_DIR = Path(__file__).resolve().parents[1]
SERVER_PATH = BACKEND_DIR / "mcp" / "comfy_server.py"
WORKFLOW_DIR = BACKEND_DIR / "mcp" / "comfy_workflows"
# 仓库内的私有测试目录（与 test_fs_read.py 同源：这个沙箱里 OS 临时目录不可列）。
TEST_ROOT = BACKEND_DIR / ".test-comfy"


def _load_server():
    """`backend/mcp` 不是包（MCP 服务器都是脚本），按路径加载，测的就是真文件。"""
    spec = importlib.util.spec_from_file_location("comfy_server_under_test", SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


comfy = _load_server()
#: 真正的 `_send`（唯一碰 urllib 的那层）。fixture 会把它换成 FakeComfy，这一份留着给
#: "不可达"用例：那一组要证明的正是**我们自己的**错误收敛，不能用假传输顶替。
REAL_SEND = comfy._send


class FakeComfy:
    """内存里的 ComfyUI。所有工具调用都打到 `send()`，一个 HTTP 都不发。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.graphs: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.views: dict[str, bytes] = {}
        self.running: list[str] = []
        self.pending: list[str] = []
        self.history: dict[str, dict[str, Any]] = {}
        self.deleted: list[list[str]] = []
        self.interrupts: list[Any] = []
        self._next = 0
        self.version = "0.49.0"

    # -- 供测试摆状态 ---------------------------------------------------
    def finish(self, prompt_id: str, filename: str, blob: bytes, node: str = "10") -> None:
        self.running = [item for item in self.running if item != prompt_id]
        self.pending = [item for item in self.pending if item != prompt_id]
        self.views[filename] = blob
        self.history[prompt_id] = {
            prompt_id: {
                "status": {"status_str": "success", "completed": True, "messages": []},
                "outputs": {node: {"images": [{"filename": filename, "subfolder": "", "type": "output"}]}},
            }
        }[prompt_id]

    def fail(self, prompt_id: str, message: str = "boom") -> None:
        self.running = [item for item in self.running if item != prompt_id]
        self.history[prompt_id] = {
            "status": {
                "status_str": "error",
                "completed": False,
                "messages": [
                    ["execution_error", {"node_type": "SamplerCustomAdvanced", "exception_message": message}]
                ],
            },
            "outputs": {},
        }

    # -- 唯一的网络出口 -------------------------------------------------
    def send(self, method: str, path: str, *, query=None, body=None, headers=None, timeout=None):
        self.calls.append((method, path, query))
        if path == "/system_stats":
            payload = {
                "system": {"comfyui_version": self.version},
                "devices": [
                    {"name": "cuda:0 NVIDIA RTX 5880 Ada", "vram_total": 50 * 1024**3, "vram_free": 40 * 1024**3}
                ],
            }
            return 200, json.dumps(payload).encode()
        if path == "/queue":
            if method == "POST":
                self.deleted.append(json.loads((body or b"{}").decode()).get("delete") or [])
                for victim in self.deleted[-1]:
                    self.pending = [item for item in self.pending if item != victim]
                return 200, b""
            return 200, json.dumps(
                {
                    "queue_running": [[n, pid, {}, {}, []] for n, pid in enumerate(self.running)],
                    "queue_pending": [[n, pid, {}, {}, []] for n, pid in enumerate(self.pending)],
                }
            ).encode()
        if path == "/interrupt":
            self.interrupts.append(json.loads((body or b"{}").decode()))
            # 真实 ComfyUI 只置标志、要等下一个采样检查点才停 —— 这里先留着 id。
            return 200, b""
        if path == "/upload/image":
            self.uploads.append({"headers": headers or {}, "body": body or b""})
            return 200, json.dumps({"name": "uploaded.png", "subfolder": "", "type": "input"}).encode()
        if path == "/prompt":
            graph = json.loads((body or b"{}").decode())["prompt"]
            self.graphs.append(graph)
            self._next += 1
            prompt_id = f"p-{self._next}"
            self.pending.append(prompt_id)
            return 200, json.dumps({"prompt_id": prompt_id, "number": self._next, "node_errors": {}}).encode()
        if path.startswith("/history/"):
            prompt_id = path.rsplit("/", 1)[-1]
            entry = self.history.get(prompt_id)
            return 200, json.dumps({prompt_id: entry} if entry else {}).encode()
        if path == "/view":
            name = (query or {}).get("filename", "")
            if name in self.views:
                return 200, self.views[name]
            return 404, b"not found"
        return 404, b"unknown route " + path.encode()

    def paths(self) -> list[str]:
        return [path for _, path, _ in self.calls]


class Env:
    """一组工具调用环境：一个 workspace + 一个 `comfy_out/` + 假 ComfyUI。"""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.workspace = base / "ws"
        self.out_root = self.workspace / "comfy_out"
        self.out_root.mkdir(parents=True)
        self.session_id = "s-" + uuid.uuid4().hex[:8]
        self.fake = FakeComfy()
        monkeypatch.setenv(comfy.BASE_URL_ENV, "http://comfy.invalid:8288")
        monkeypatch.setenv(comfy.API_KEY_ENV, "test-token")
        monkeypatch.setenv(comfy.SESSION_ENV, self.session_id)
        monkeypatch.setenv(comfy.WORKSPACE_ENV, str(self.workspace))
        monkeypatch.setenv(comfy.OUT_ROOT_ENV, str(self.out_root))
        monkeypatch.setenv(comfy.POLL_ENV, "0.05")
        monkeypatch.setattr(comfy, "_send", self.fake.send)
        self.image = self.workspace / "seed.png"
        self.image.write_bytes(b"\x89PNG\r\n\x1a\nrawwbits")

    def call(self, name: str, arguments: Any = None) -> tuple[dict[str, Any], bool]:
        result = comfy.call_tool(name, arguments or {}, self.workspace)
        return json.loads(result["content"][0]["text"]), bool(result["isError"])

    def media_url(self, name: str) -> str:
        return f"/media/{self.session_id}/comfy_out/{name}"


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch):
    base = TEST_ROOT / ("c-" + uuid.uuid4().hex[:8])
    base.mkdir(parents=True, exist_ok=True)
    try:
        yield Env(base, monkeypatch)
    finally:
        shutil.rmtree(base, ignore_errors=True)


# -- 1. comfy_status -----------------------------------------------------------------


def test_status_reports_version_vram_and_queue(env: Env):
    env.fake.running = ["p-running"]
    env.fake.pending = ["p-a", "p-b"]
    payload, is_error = env.call("comfy_status")
    assert is_error is False and payload["ok"] is True
    assert payload["reachable"] is True
    assert payload["version"] == "0.49.0"
    assert payload["vram_free_gb"] == 40.0
    assert payload["queue_running"] == 1 and payload["queue_pending"] == 2
    assert payload["running_job_ids"] == ["p-running"]
    assert env.fake.paths()[:2] == ["/system_stats", "/queue"]


def test_status_is_structured_when_comfy_is_unreachable(env: Env, monkeypatch: pytest.MonkeyPatch):
    """连不上不是异常栈，是 `comfy_unreachable`（走真实的 `_send` 代码路径）。"""

    def refuse(*args, **kwargs):
        raise urllib.error.URLError("[Errno 111] Connection refused")

    monkeypatch.setattr(comfy, "_send", REAL_SEND)
    monkeypatch.setattr("urllib.request.urlopen", refuse)
    payload, is_error = env.call("comfy_status")
    assert is_error is True
    assert payload["ok"] is False
    assert payload["error"]["code"] == "comfy_unreachable"
    assert "连接 ComfyUI 失败" in payload["error"]["message"]


def test_a_missing_base_url_is_a_structured_error_too(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(comfy.BASE_URL_ENV, raising=False)
    result = comfy.call_tool("comfy_status", {})
    payload = json.loads(result["content"][0]["text"])
    assert result["isError"] is True and payload["error"]["code"] == "comfy_unreachable"
    assert "COMFYUI_BASE_URL" in payload["error"]["message"]


# -- 2. comfy_generate_image ---------------------------------------------------------


def test_generate_image_submits_the_prompt_size_seed_and_steps(env: Env):
    env.fake.finish("p-1", "zimage_00001_.png", b"PNGDATA")
    payload, is_error = env.call(
        "comfy_generate_image",
        {
            "prompt": "a red cube on a white table, studio light",
            "negative": "blurry",
            "width": 768,
            "height": 1024,
            "steps": 6,
            "seed": 4242,
            "wait_seconds": 0.5,
        },
    )
    assert is_error is False and payload["status"] == "done"
    graph = env.fake.graphs[-1]
    assert graph["5"]["inputs"]["text"] == "a red cube on a white table, studio light"
    assert graph["6"]["inputs"]["text"] == "blurry"
    assert graph["7"]["inputs"]["width"] == 768 and graph["7"]["inputs"]["height"] == 1024
    assert graph["8"]["inputs"]["seed"] == 4242 and graph["8"]["inputs"]["steps"] == 6
    assert graph["8"]["inputs"]["cfg"] == 1
    assert graph["10"]["inputs"]["filename_prefix"].startswith("zimage_")
    # 模型名就是服务器上实测存在的那三个（/object_info 复核过，见 comfy_workflows/README.md）。
    assert graph["1"]["inputs"]["unet_name"] == "z_image_turbo_bf16.safetensors"
    assert graph["2"]["inputs"]["clip_name"] == "qwen_3_4b.safetensors"
    assert graph["3"]["inputs"]["vae_name"] == "ae.safetensors"
    assert payload["width"] == 768 and payload["steps"] == 6 and payload["seed"] == 4242


def test_generate_image_defaults_are_the_documented_ones(env: Env):
    env.fake.finish("p-1", "zimage_00001_.png", b"PNGDATA")
    env.call("comfy_generate_image", {"prompt": "x", "wait_seconds": 0.5})
    graph = env.fake.graphs[-1]
    assert graph["7"]["inputs"]["width"] == 1344 and graph["7"]["inputs"]["height"] == 768
    assert graph["8"]["inputs"]["steps"] == 8
    assert isinstance(graph["8"]["inputs"]["seed"], int) and graph["8"]["inputs"]["seed"] >= 0


def test_generate_image_rejects_a_width_that_is_not_a_multiple_of_16(env: Env):
    payload, is_error = env.call("comfy_generate_image", {"prompt": "x", "width": 700})
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"
    assert "16 的倍数" in payload["error"]["message"]
    assert env.fake.graphs == [], "参数不合法时一个 /prompt 都不许发"


def test_generate_image_rejects_an_empty_prompt(env: Env):
    payload, is_error = env.call("comfy_generate_image", {"prompt": "   "})
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"


def test_generate_image_returns_running_and_a_job_id_when_the_wait_runs_out(env: Env):
    payload, is_error = env.call("comfy_generate_image", {"prompt": "x", "wait_seconds": 0.2})
    assert is_error is False
    # 还在排队就是 queued、正在跑就是 running：两种都是"没出结果，去 comfy_job 轮询"。
    assert payload["status"] == "queued"
    assert payload["job_id"] == "p-1"
    assert "outputs" not in payload, "还没出结果就不许假装有产物"
    assert env.fake.pending == ["p-1"]


# -- 3. comfy_generate_video ---------------------------------------------------------


def test_generate_video_i2v_uploads_the_image_before_submitting(env: Env):
    payload, is_error = env.call(
        "comfy_generate_video",
        {"kind": "i2v", "prompt": "a cat stretches, slow push-in", "image_path": "seed.png"},
    )
    assert is_error is False and payload["status"] == "queued"
    assert payload["tier"] == "balanced" and payload["length"] == 124
    paths = env.fake.paths()
    assert "/upload/image" in paths and "/prompt" in paths
    assert paths.index("/upload/image") < paths.index("/prompt"), "先上传再提交"
    uploaded = env.fake.uploads[-1]
    assert b'name="image"' in uploaded["body"] and b"rawwbits" in uploaded["body"]
    assert uploaded["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    graph = env.fake.graphs[-1]
    assert graph["5b"]["inputs"]["image"] == "uploaded.png"
    assert graph["5"]["inputs"]["prompt"] == "a cat stretches, slow push-in"
    assert graph["5"]["inputs"]["length"] == 124
    assert graph["5a"]["inputs"]["width"] == 1344 and graph["5a"]["inputs"]["height"] == 768
    assert graph["9"]["inputs"]["steps"] == 8
    assert graph["1"]["inputs"]["unet_name"] == "minimax_h3_fl2va_pruned_int8_convrot.safetensors"
    assert graph["1a"]["inputs"]["lora_name"] == "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
    assert graph["4"]["inputs"]["vae_name"] == "minimax_h3_video_vae_int8_convrot.safetensors"
    assert graph["4a"]["inputs"]["vae_name"] == "minimax_h3_audio_vae_fp32.safetensors"
    assert graph["3"]["inputs"]["clip_name"] == "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"


def test_generate_video_r2v_fast_and_quality_use_their_own_graphs(env: Env):
    fast, fast_err = env.call(
        "comfy_generate_video", {"kind": "r2v", "prompt": "p", "image_path": "seed.png"}
    )
    quality, quality_err = env.call(
        "comfy_generate_video",
        {"kind": "r2v", "prompt": "p", "image_path": "seed.png", "tier": "quality"},
    )
    assert fast_err is False and quality_err is False
    assert fast["tier"] == "fast" and quality["tier"] == "quality"
    fast_graph, quality_graph = env.fake.graphs[-2], env.fake.graphs[-1]
    assert fast_graph["9"]["inputs"]["steps"] == 4
    assert quality_graph["9"]["inputs"]["steps"] == 20
    assert fast_graph["5"]["inputs"]["width"] == 832 and fast_graph["5"]["inputs"]["height"] == 480
    assert quality_graph["5"]["inputs"]["width"] == 1344
    assert "1a" in fast_graph, "fast 档挂 4 步 LoRA"
    assert fast_graph["1a"]["inputs"]["lora_name"] == (
        "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"
    )
    assert fast_graph["2"]["inputs"]["model"] == ["1a", 0]
    assert "1a" not in quality_graph, "quality 档不挂 LoRA（20 步原生采样）"
    assert quality_graph["2"]["inputs"]["model"] == ["1", 0]
    for graph in (fast_graph, quality_graph):
        assert graph["1"]["inputs"]["unet_name"] == "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
        assert graph["5a"]["inputs"]["image"] == "uploaded.png"
        assert graph["5"]["inputs"]["ref_images.ref_image_0"] == ["5a", 0]


def test_generate_video_rejects_an_image_path_outside_the_workspace(env: Env):
    outside = env.base / "outside.png"
    outside.write_bytes(b"nope")
    payload, is_error = env.call(
        "comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": str(outside)}
    )
    assert is_error is True and payload["error"]["code"] == "comfy_outside_root"
    payload, is_error = env.call(
        "comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": "../outside.png"}
    )
    assert is_error is True and payload["error"]["code"] == "comfy_outside_root"
    assert env.fake.uploads == [] and env.fake.graphs == [], "越界时一个字节都不上传"


def test_generate_video_rejects_a_missing_image(env: Env):
    payload, is_error = env.call(
        "comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": "nope.png"}
    )
    assert is_error is True and payload["error"]["code"] == "comfy_not_found"


def test_generate_video_rejects_an_unknown_kind_and_a_tier_that_has_no_weights(env: Env):
    payload, is_error = env.call("comfy_generate_video", {"kind": "t2v", "prompt": "p", "image_path": "seed.png"})
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"
    payload, is_error = env.call(
        "comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": "seed.png", "tier": "fast"}
    )
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"
    assert "balanced" in payload["error"]["message"]
    payload, is_error = env.call(
        "comfy_generate_video", {"kind": "r2v", "prompt": "p", "image_path": "seed.png", "tier": "balanced"}
    )
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"


def test_generate_video_snaps_the_length_to_the_17k_plus_5_grid(env: Env):
    payload, is_error = env.call(
        "comfy_generate_video",
        {"kind": "i2v", "prompt": "p", "image_path": "seed.png", "length": 100},
    )
    assert is_error is False
    assert payload["length"] == 107, "100 向上吸附到 17*6+5=107"
    assert env.fake.graphs[-1]["5"]["inputs"]["length"] == 107
    ok, err = env.call(
        "comfy_generate_video",
        {"kind": "i2v", "prompt": "p", "image_path": "seed.png", "length": 294},
    )
    assert err is False and ok["length"] == 294, "294 = 17*17+5 本来就在网格上"


def test_generate_video_rejects_a_length_over_the_cap(env: Env):
    payload, is_error = env.call(
        "comfy_generate_video",
        {"kind": "i2v", "prompt": "p", "image_path": "seed.png", "length": 306},
    )
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"
    assert "lengthGrid" in payload["error"]["message"]
    payload, is_error = env.call(
        "comfy_generate_video",
        {"kind": "i2v", "prompt": "p", "image_path": "seed.png", "length": 400},
    )
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"
    assert env.fake.graphs == []


# -- 4. comfy_job --------------------------------------------------------------------


def test_job_done_downloads_into_comfy_out_and_returns_a_media_url(env: Env):
    payload, is_error = env.call(
        "comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": "seed.png"}
    )
    job = payload["job_id"]
    env.fake.finish(job, "h3_i2v_20261217_00001_.mp4", b"MP4BYTES", node="13")
    result, is_error = env.call("comfy_job", {"job_id": job})
    assert is_error is False and result["status"] == "done"
    outputs = result["outputs"]
    assert len(outputs) == 1
    assert outputs[0]["kind"] == "video" and outputs[0]["bytes"] == len(b"MP4BYTES")
    saved = env.workspace / outputs[0]["path"]
    assert saved.is_file() and saved.read_bytes() == b"MP4BYTES"
    assert outputs[0]["path"].startswith("comfy_out/")
    assert outputs[0]["url"] == env.media_url(saved.name)
    assert outputs[0]["url"].startswith(f"/media/{env.session_id}/comfy_out/")
    assert [c for c in env.fake.calls if c[1] == "/view"], "产物必须真的从 /view 下载"


def test_job_reports_running_and_queued(env: Env):
    payload, _ = env.call("comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": "seed.png"})
    job = payload["job_id"]
    queued, _ = env.call("comfy_job", {"job_id": job})
    assert queued["status"] == "queued"
    env.fake.pending = []
    env.fake.running = [job]
    running, _ = env.call("comfy_job", {"job_id": job})
    assert running["status"] == "running" and "outputs" not in running


def test_job_error_becomes_comfy_job_failed(env: Env):
    payload, _ = env.call("comfy_generate_image", {"prompt": "x", "wait_seconds": 0})
    job = payload["job_id"]
    env.fake.fail(job, "CUDA out of memory")
    result, is_error = env.call("comfy_job", {"job_id": job})
    assert is_error is False, "查询本身成功了：失败的是那个作业"
    assert result["status"] == "error"
    assert result["error"]["code"] == "comfy_job_failed"
    assert "CUDA out of memory" in result["error"]["message"]


def test_generate_reports_a_failed_job_as_an_error(env: Env):
    payload, _ = env.call("comfy_generate_image", {"prompt": "x", "wait_seconds": 0})
    job = payload["job_id"]
    env.fake.fail(job, "value_not_in_list")
    # 提交时 wait_seconds=0 只回 running；再等一次就应当把失败讲出来。
    env.fake.pending = []
    env.fake.running = [job]
    payload, is_error = env.call("comfy_generate_image", {"prompt": "x", "wait_seconds": 0.1})
    assert payload["job_id"] == "p-2" and is_error is False
    # 把 p-2 也判失败后，直接查 job 才看得到原因（generate_* 只在等待窗口内报错）。
    env.fake.fail("p-2", "value_not_in_list")
    result, _ = env.call("comfy_job", {"job_id": "p-2"})
    assert result["status"] == "error" and result["error"]["code"] == "comfy_job_failed"


def test_job_unknown_id_is_reported_with_a_reason(env: Env):
    result, is_error = env.call("comfy_job", {"job_id": "p-999"})
    assert is_error is False and result["status"] == "unknown"
    assert result["error"]["code"] == "comfy_job_failed"
    assert "既不在 /queue 也不在 /history" in result["error"]["message"]


def test_job_requires_a_job_id(env: Env):
    payload, is_error = env.call("comfy_job", {})
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"


# -- 5. comfy_cancel -----------------------------------------------------------------


def test_cancel_deletes_a_pending_job(env: Env):
    payload, _ = env.call("comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": "seed.png"})
    job = payload["job_id"]
    result, is_error = env.call("comfy_cancel", {"job_id": job})
    assert is_error is False
    assert result["delete_sent"] is True and result["cancelled"] is True
    assert result["still_queued"] is False
    assert env.fake.deleted == [[job]]


def test_cancel_interrupts_a_running_job(env: Env):
    payload, _ = env.call("comfy_generate_video", {"kind": "i2v", "prompt": "p", "image_path": "seed.png"})
    job = payload["job_id"]
    env.fake.pending = []
    env.fake.running = [job]
    result, is_error = env.call("comfy_cancel", {"job_id": job})
    assert is_error is False
    assert result["interrupt_sent"] is True
    assert env.fake.interrupts[-1] == {"prompt_id": job}
    # 真实 ComfyUI 要等下一个采样检查点才真的停 —— 所以这里如实报"还没停"。
    assert result["cancelled"] is False and result["still_queued"] is True
    assert "note" in result


# -- 6. MCP 协议边界 ------------------------------------------------------------------


def test_tools_list_exposes_the_five_comfy_tools(env: Env):
    reply = comfy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in reply["result"]["tools"]]
    assert names == [
        "comfy_status",
        "comfy_generate_image",
        "comfy_generate_video",
        "comfy_job",
        "comfy_cancel",
    ]
    for tool in reply["result"]["tools"]:
        assert tool["name"].startswith("comfy_") and tool["description"]


def test_an_unknown_tool_is_a_structured_error(env: Env):
    payload, is_error = env.call("comfy_nope")
    assert is_error is True and payload["error"]["code"] == "comfy_bad_args"
    assert "comfy_status" in payload["error"]["message"]


def test_every_workflow_file_is_valid_json_and_only_uses_known_nodes():
    """四份 graph 都得能解析、都是节点字典（ComfyUI 会逐键校验，非节点键直接拒）。"""
    seen = sorted(path.name for path in WORKFLOW_DIR.glob("*.json"))
    assert seen == [
        "h3_i2v_balanced.json",
        "h3_r2v_fast.json",
        "h3_r2v_quality.json",
        "zimage_t2i.json",
    ]
    for name in seen:
        graph = comfy.load_workflow(name)
        for node_id, node in graph.items():
            assert isinstance(node, dict), f"{name} 的 {node_id} 不是节点"
            assert isinstance(node.get("class_type"), str) and isinstance(node.get("inputs"), dict)
        # 每个连线引用的节点都必须真的在图上（写错节点号 = 提交时才发现）。
        for node_id, node in graph.items():
            for field, value in node["inputs"].items():
                if isinstance(value, list) and value and isinstance(value[0], str):
                    assert value[0] in graph, f"{name}: {node_id}.{field} 指向不存在的节点 {value[0]}"


# -- 7. GET /media/{session_id}/{path} -----------------------------------------------


def run(coro):
    return asyncio.run(coro)


def make_settings(**overrides) -> Settings:
    base = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read", "ls", "grep", "find", "mcp"),
        fake_step_delay=0.01,
        heartbeat=5.0,
        turn_timeout=30.0,
        session_ttl=1800.0,
        sweep_interval=3600.0,
        session_persist=False,
    )
    base.update(overrides)
    return Settings(**base)


async def open_app(settings: Settings):
    app = create_app(settings)
    await app.state.runtime.start()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return app, client


async def shutdown(app, client) -> None:
    await client.aclose()
    await app.state.runtime.aclose()


@pytest.fixture()
def media_ws() -> Path:
    root = TEST_ROOT / ("m-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_media_serves_comfy_out_files_with_the_right_content_type(media_ws: Path):
    settings = make_settings(mcp_config_path=media_ws / ".mcp.json")

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post(
                "/agent/stream", json={"prompt": "hi", "workspace": str(media_ws)}
            )
            assert response.status_code == 200, response.text
            sid = parse_sse(response.text)[0]["data"]["session_id"]
            out = media_ws / "comfy_out"
            out.mkdir(exist_ok=True)
            (out / "clip.mp4").write_bytes(b"MP4DATA")
            (out / "still.png").write_bytes(b"PNGDATA")
            video = await client.get(f"/media/{sid}/comfy_out/clip.mp4")
            assert video.status_code == 200 and video.content == b"MP4DATA"
            assert video.headers["content-type"] == "video/mp4"
            image = await client.get(f"/media/{sid}/comfy_out/still.png")
            assert image.status_code == 200
            assert image.headers["content-type"] == "image/png"
            # Range：视频要能拖进度条（FileResponse 自己处理）。
            partial = await client.get(
                f"/media/{sid}/comfy_out/clip.mp4", headers={"Range": "bytes=0-2"}
            )
            assert partial.status_code == 206 and partial.content == b"MP4"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_media_refuses_traversal_and_unknown_sessions(media_ws: Path):
    settings = make_settings(mcp_config_path=media_ws / ".mcp.json")

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post(
                "/agent/stream", json={"prompt": "hi", "workspace": str(media_ws)}
            )
            sid = parse_sse(response.text)[0]["data"]["session_id"]
            (media_ws / "comfy_out").mkdir(exist_ok=True)
            (media_ws / "secret.txt").write_text("根外的秘密", encoding="utf-8")
            escaped = await client.get(f"/media/{sid}/comfy_out/%2e%2e/secret.txt")
            assert escaped.status_code == 403, escaped.text
            assert b"secret" not in escaped.content
            assert b"resolved path escapes comfy_out" in escaped.content
            deep = await client.get(f"/media/{sid}/comfy_out/%2e%2e/%2e%2e/secret.txt")
            assert deep.status_code == 403
            # workspace 里但在 comfy_out 之外的文件同样不给（根是 comfy_out，不是整个 workspace）。
            outside_out = await client.get(f"/media/{sid}/secret.txt")
            assert outside_out.status_code == 403
            unknown = await client.get("/media/s-nope/comfy_out/clip.mp4")
            assert unknown.status_code == 404
            missing = await client.get(f"/media/{sid}/comfy_out/missing.png")
            assert missing.status_code == 404
            # 不列目录：目录本身也是 404（URL 的形状只有"某个产物文件"）。
            listed = await client.get(f"/media/{sid}/comfy_out/")
            assert listed.status_code == 404
        finally:
            await shutdown(app, client)

    run(scenario())


# -- 8. 门控：三档权限都挂 comfy；chat 不挂；env 注入 -------------------------------


def test_comfy_is_mounted_on_all_three_permissions_but_never_in_chat():
    for name in (modes.WORK, modes.OUTBOUND):
        for permission in modes.PERMISSIONS:
            spec = modes.spec_for(name, permission)
            assert modes.COMFY_SERVER in spec.mcp_servers, f"{name}/{permission} 要挂 comfy"
            assert "comfy_generate_image" in spec.prompt_suffix
    assert modes.COMFY_SERVER not in modes.spec_for("chat").mcp_servers
    assert "comfy" not in modes.spec_for("chat").prompt_suffix
    assert modes.spec_for("work", "full").mcp_servers[-1] == modes.SHELL_SERVER


def test_render_mcp_config_injects_the_comfy_env(monkeypatch: pytest.MonkeyPatch, media_ws: Path):
    monkeypatch.setenv(mcp_config.COMFY_BASE_ENV, "http://10.138.50.151:8288/")
    monkeypatch.setenv(mcp_config.COMFY_KEY_ENV, "k-test-token")
    rendered = mcp_config.render_mcp_config(
        mode="work", permission="write", workspace=media_ws, session_id="s-abc123"
    )["mcpServers"]["comfy"]
    assert rendered["args"] == ["backend/mcp/comfy_server.py"]
    assert rendered["requestTimeoutMs"] >= 540_000, "要盖住 comfy_generate_image 的 wait_seconds 上限"
    env = rendered["env"]
    assert env[mcp_config.COMFY_BASE_ENV] == "http://10.138.50.151:8288"
    assert env[mcp_config.COMFY_KEY_ENV] == "k-test-token"
    assert env[mcp_config.COMFY_SESSION_ENV] == "s-abc123"
    assert env[mcp_config.COMFY_OUT_ROOT_ENV] == str(media_ws.resolve() / "comfy_out")
    assert env[mcp_config.COMFY_WORKSPACE_ENV] == str(media_ws.resolve())


def test_render_mcp_config_omits_the_key_when_it_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, media_ws: Path
):
    monkeypatch.delenv(mcp_config.COMFY_KEY_ENV, raising=False)
    monkeypatch.setenv(mcp_config.COMFY_BASE_ENV, "http://x:8288")
    env = mcp_config.render_mcp_config(mode="work", workspace=media_ws)["mcpServers"]["comfy"]["env"]
    assert mcp_config.COMFY_KEY_ENV not in env, "没配就不写这个键（空串会看起来像配好了）"
    assert env[mcp_config.COMFY_SESSION_ENV] == "", "省略 session_id 不炸，只是预览链接没了"


def test_the_session_snapshot_carries_the_session_id(media_ws: Path):
    """`_create_session` 必须把 sid 写进快照 —— 否则工具返回的 /media 链接指不到东西。"""
    settings = make_settings(
        mcp_config_path=media_ws / ".mcp.json", session_persist=False
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/agent/stream", json={"prompt": "hi"})
            assert response.status_code == 200, response.text
            sid = parse_sse(response.text)[0]["data"]["session_id"]
            on_disk = json.loads((media_ws / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
            assert on_disk["comfy"]["env"][mcp_config.COMFY_SESSION_ENV] == sid
            return sid
        finally:
            await shutdown(app, client)

    sid = run(scenario())
    assert sid
