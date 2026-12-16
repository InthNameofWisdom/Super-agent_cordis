# 语音能力插件（plugins/voice）

独立能力包：TTS provider 抽象 + GSVI 真实实现 + Qwen 桩 + 分句/预取/缓存流水线，
以及外呼演练编排（CallScript / 模拟通道 / 事件日志）。

- **默认不启用**：`backend/app/main.py` 不 import 本包，后端启动、SSE 契约都与它无关。
- **核心不得反向依赖**：`backend/app/**` 里不许出现 `plugins.voice`
  （`grep -r "plugins.voice" backend/app` 必须为空）。
- **不依赖 FastAPI**：只用标准库 + httpx，可以脱离 web 层单独跑。

## 布局

    plugins/voice/engine/tts/    provider 抽象、GSVI、Qwen 桩、分句、预合成、LRU 缓存
    plugins/voice/engine/voice/  外呼脚本、模拟通道、事件日志、演练编排

## 单独运行（import 前缀是 plugins.voice.*，从 backend/ 起）

    cd backend
    python -c "from plugins.voice.engine.tts import list_providers; print(list_providers())"
    python -m pytest tests/test_tts.py tests/test_tts_pipeline.py tests/test_voice_rehearsal.py

真机/联调走仓库脚本（脚本自己把 backend/ 加进 sys.path，在仓库根目录跑）：

    python scripts/verify_tts.py            # 单 provider 真机自检（GSVI 掉线时优雅失败）
    python scripts/verify_tts_pipeline.py   # 分句 + 预取 + 首块时间
    python scripts/verify_call_rehearsal.py --tts stub   # 外呼演练三场景

## 外呼 MCP server（P1：模型自己拨号）

    backend/plugins/voice/server.py     # 六个工具的 MCP 外壳（stdio / NDJSON）
    backend/plugins/voice/calls.py      # 通话会话管理器（后台 asyncio.Task 跑 RehearsalRunner）
    backend/plugins/voice/approval.py   # HMAC 令牌校验 + 一次性 nonce（无密钥即拒绝）

起一个 stdio MCP server（`VOICE_ENABLED=0` 时打一行原因 exit 0）：

    cd backend && python -m plugins.voice
    python backend/plugins/voice/__main__.py     # 等价：没有包上下文也能跑

工具：`initiate_call`（必须带 `approval_token`）/ `continue_call` / `speak_to_user` /
`end_call` / `call_status` / `list_scripts`。令牌格式、半双工边界、并发上限（单进程 3 通）
写在 `docs/sdk-notes.md` §23。

验收（层 1 离线 / 层 2 真模型）：

    python scripts/verify_voice_mcp.py --layer 1   # 协议 + 授权闸门，不依赖模型
    python scripts/verify_voice_mcp.py --layer 2   # 真模型一轮；环境不可用 exit 2（跳过 ≠ 失败）
    python -m pytest tests/test_voice_mcp.py       # 不联网、不起子进程
