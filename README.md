<<<<<<< HEAD
# Super Agent 最小可运行闭环（FastAPI + super-agent-sdk + SSE + Vue 3）

一个**零凭证即可跑通**的 Agent 演示工程：Python 侧用真实 `super-agent-sdk` 驱动 Agent 主循环，
把事件流转换成 SSE 推给 Vue 前端；前端手写 SSE 解析，呈现打字机文本、工具调用时间线、取消与错误。

> 目标不是生产上线，而是把记忆里的「先本地把玩验证，再生产集成」这一步做实：
> **协议已实测、回路已跑通、接真实模型只需换环境变量。**

---

## 1. 现已验证到什么程度

| 项 | 状态 | 证据 |
|---|---|---|
| 真实 `super-agent-sdk` 0.0.39 被真实运行 | ✅ | `docs/sdk-notes.md` §2 逐事件原始样例 |
| SSE 帧格式/顺序/终态/409/abort | ✅ | `python scripts/verify_e2e.py --mode mock` → `ALL CHECKS PASSED` |
| 后端单测 | ✅ | `cd backend && python -m pytest` → 20 passed |
| 前端类型检查 + 构建 | ✅ | `npm run build`（`vue-tsc --noEmit` strict）exit 0 |
| 前端解析器单测 | ✅ | `npm test` → 19 passed |
| **真实浏览器 + 真实后端 + 真实 SDK 全栈闭环** | ✅ | 打字机文本、`read` 工具卡（含真实文件预览）、取消 → `POST /agent/{sid}/abort 200` → `已取消→空闲` |
| **真实模型 + 真实工具调用（`AGENT_MODE=real`，本地 vLLM `qwen3.8-27b`，零 API key）** | ✅ | `python scripts/verify_e2e.py --mode real` → `ALL CHECKS PASSED`；浏览器实测 `ls`/`read` 两张工具卡 + 真实回答（`.evidence/ui-local-model.png`） |
| 云端 provider（deepseek/openai/...） | ❌ 未验证 | 本机无云端凭证；需 key，配置见 §4 |
| **Cordis 插件桥（A+C：Linux 用 pycordis / 本机用 Node sidecar）** | ✅ 本机 sidecar 全链路验证 | 主智能体经 MCP 工具 `execute_cordis_tool` 调只读插件 `system_info`，返回**真机真值**（`win32 / cpu_count=16 / node=v24.16.0 / AMD Ryzen 7 7840H / 真实 pid`）；桥调用计数 0→1。子智能体工具集只有 `read,ls,grep,find`（无 `mcp`）→ 调用即"未知工具"，**桥计数零增长**。`CORDIS_ENABLED` 默认 0，关闭时工具根本不出现。证据 `scripts/verify_cordis.py` |
| **主智能体带子智能体（并发上限 8，只读 + 禁递归）** | ✅ 真实端到端 | 主模型经 MCP 工具 `spawn_agent/check_agents/wait_agents/send_message` 派发；每个子智能体=独立受限 SDK 会话（`read,ls,grep,find`）。实测：派 3 个 → 面板 `3/8 运行中` → 各自结果与真实计数一致（9/5/3）；派 10 个 → 2 个被拒且模型零重试；父回合结束未完成的自动落 `failed`。证据 `.evidence/ui-subagents.png` / `scripts/verify_subagents.py` |
| **AI 反问用户（选项 + 自定义输入，同一回合继续）** | ✅ 真实端到端 | 模型经 MCP 工具 `ask_user` 提问 → SSE `question` 帧 → 前端提问卡片 → 点选项 → `POST /agent/{sid}/answer` → 答案作为工具结果回到**同一回合**。真实浏览器实测：流式中卡片可见可点，提交后模型在同一回合说出所选。截图 `.evidence/ui-ask-question.png` |
| **用量面板（`GET /agent/{sid}/stats`）**：tokens in/out/cache、上下文占用与百分比、消息/工具计数、cost、自动压缩开关 | ✅ 真实数据 | 真实后端实测 `7,399 / 262,144 tokens · 2.8%`，tokens `in 2,728 · out 103 · cache read 11,200`，与 SDK `session_stats()` 一致 |
| **上下文压缩（`/compact`）** | ⚠️ 诚实失败 | SDK 0.0.39 在本环境**始终拒绝压缩**（`compaction_end.error="Nothing to compact"`，即使上下文已超声明窗口 220%）。面板据实显示「未压缩：SDK 拒绝（Nothing to compact）」，不伪装成功。证据见 `docs/sdk-notes.md` §11 |
| **边跑边插话（steering）**：`POST /agent/{sid}/steer` + `queue` 事件 + 前端队列胶囊 | ✅ 机制全栈验证 | 队列快照逐条入队/消费实测（`docs/sdk-notes.md` §9）；三条插话全部被执行的证据见 §9.2 尝试 1；**模型是否照做不确定**，见 §9.2 |
| `reasoning` 事件 | ❌ 未观测 | 本地 mock provider 无推理通道，映射分支已就绪 |

## 2. 目录结构

```
backend/          FastAPI 执行层
  app/main.py         HTTP 端点 + SSE 出口 + 心跳/超时/断连中止
  app/sdk_bridge.py   唯一的 SDK 事件 → SSE 契约事件映射点
  app/sessions.py     会话注册表（每会话一把 asyncio.Lock 单飞、TTL 回收）
  app/mock_llm.py     进程内 OpenAI 兼容 mock 服务 + 生成 models.json
  app/fake_session.py 同形假会话（不用 SDK 的兜底模式）
  app/config.py       环境变量配置
  tests/              pytest（10 映射 + 10 端点/流）
frontend/         Vue 3 + TS + Vite
  src/lib/sseClient.ts       手写 SSE 解析（getReader + TextDecoder）
  src/components/AgentPlayground.vue
  scripts/exec-compat.cjs    Windows 沙箱适配（勿删，见 §9）
scripts/
  verify_e2e.py       端到端契约验证（自起 uvicorn 或 --reuse 复用）
  sdk_event_probe.py  SDK 事件探针（产出 docs/sdk-notes.md 的证据）
docs/
  sse-contract.md     前后端唯一接口真相（冻结 v1）
  sdk-notes.md        SDK 0.0.39 实测笔记
```

## 3. 快速开始（零 key）

### 3.1 一键启动（推荐）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev.ps1      # 后端 8000 + 前端 5173
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-dev.ps1 # 停止全部
```

也可双击 `scripts\dev.cmd`。脚本会等后端 `/health` 通过、等前端 5173 起来，日志写到 `.dev-logs\`（`backend.err.log` / `frontend.out.log`），失败时直接告诉你去看哪个日志。
只起一侧用 `-BackendOnly` / `-FrontendOnly`；需要热重载加 `-Reload`（见 §3.3）。

### 3.2 手动两个终端

```powershell
# 终端 1：后端（默认 AGENT_MODE=real，本地 vLLM，不需要任何 API key）
cd backend
python -m uvicorn app.main:app --port 8000

# 终端 2：前端
cd frontend
npm install      # 首次
npm run dev      # http://localhost:5173
```

### 3.3 「起不来」的三种常见原因（都踩过）

| 现象 | 原因 | 解决 |
|---|---|---|
| `ModuleNotFoundError: No module named 'app'` | 在**仓库根**跑了 `uvicorn app.main:app`，而包在 `backend/app` 下 | `cd backend` 再启动，或从仓库根用 `python -m uvicorn app.main:app --app-dir backend --port 8000` |
| 后端反复崩溃、日志暴涨、端口起不来，错误里有 `CreateNamedPipe` | `--reload` 依赖多进程命名管道，**受限沙箱里被拒绝**并进入崩溃循环 | 去掉 `--reload`（`scripts\dev.ps1` 默认就不加）；你自己机器的普通终端里加它是正常的，或用 `-Reload` |
| 页面白屏、控制台无报错 | 大量改动后 vite dev 的文件监听可能失效（日志里 `EBUSY ... .tmpdir`） | `scripts\stop-dev.ps1` → `scripts\dev.ps1` 重启前端 |

### 3.4 自检与验证

```powershell
curl.exe http://127.0.0.1:8000/health   # {"ok":true,"sdk_version":"0.0.39","provider":"local"}
cd backend; python -m pytest            # 73 passed
cd ..; python scripts/verify_e2e.py --mode mock   # 自起服务；或 --reuse --port 8000
```

## 4. 三种运行模式

| `AGENT_MODE` | 用什么 | 需要 key | 用途 |
|---|---|---|---|
| `mock`（默认） | **真实 SDK** + 进程内 OpenAI 兼容 mock 服务 + 生成的 `models.json` | 否 | 验证协议、前端联调、CI |
| `fake` | 不用 SDK 的脚本化假会话 | 否 | SDK 装不上/想隔离 SDK 时兜底 |
| `real` | 真实模型（本机已接本地 vLLM，零 key；也可接云端 provider） | 视 provider | 真实 Agent 能力 |

### 4.1 接本地 AI（本机已配好，零 API key）

本机内网有两个模型服务：

| 服务 | 地址 | 协议 | 能否直接用 |
|---|---|---|---|
| vLLM 0.29.0（tp2），模型 id `qwen3.8-27b`，别名 `qwen3.8:27b-q8_0`，`max_model_len=262144`（256K） | `http://10.138.50.151:8000/v1` | OpenAI 兼容 | ✅ **本工程当前使用**；流式、函数调用、**流式 token 计量**均已实测 |
| Ollama | `http://10.138.50.151:11434/api` | Ollama 原生 | ⚠️ 该服务**没挂载 `/v1`**（`/v1/models` → 404），SDK 无法直连；且其 `qwen3.8-27b` 与 vLLM 是同一个模型，没有额外收益 |

已生成两个文件，**开箱可用，不需要再配**：

- `backend/models.local.json` —— 模型目录，声明 `provider=local` 的 `baseUrl` / `api=openai-completions`，以及**两个真实模型 id**（`qwen3.8-27b` 与别名 `qwen3.8:27b-q8_0`，都标 `contextWindow: 262144`）。
  目录里的 `compat.supportsUsageInStreaming` 实测可开为 `true` —— 开了之后 token 计量是真的（input/output/contextUsage.percent），见 `docs/sdk-notes.md` §10。
  `GET /models` 会从这个目录直接返回 `baseUrl/contextWindow/maxTokens` 真实值，前端顶栏因此显示 `qwen3.8-27b · 262,144 ctx`。
- `AGENT_SYSTEM_PROMPT`：把真实模型与窗口写进 system prompt。不写这句，模型被问"你是什么模型"会按训练印象乱答（实测出现过自称 Claude、声称 1M/200K），见 `docs/sdk-notes.md` §10.4。
  这份 `models.json` 是 SDK 里**唯一能指定 baseUrl 的入口**（`Session.create(models_file=...)`），所以接任何 OpenAI 兼容网关（内网 vLLM、OneAPI、公司模型平台）都走这条路。
- `backend/.env`：

```ini
AGENT_MODE=real
AGENT_PROVIDER=local
AGENT_MODEL=qwen3.8-27b
AGENT_MODELS_FILE=<绝对路径>\backend\models.local.json
AGENT_API_KEY=local-no-key      # vLLM 不校验，占位即可
AGENT_TOOLS=read,ls,grep,find   # 只读工具集，不开放 bash
AGENT_CWD=<工程目录>
TURN_TIMEOUT_SECONDS=300        # 本机 27B 首 token 约 8s，整轮可达 40s
```

验证：

```powershell
curl.exe http://127.0.0.1:8000/health     # {"ok":true,"sdk_version":"0.0.39","provider":"local"}
python scripts/verify_e2e.py --mode real  # ALL CHECKS PASSED
```

换模型/换机器：只改 `models.local.json` 的 `baseUrl` 与 `models[].id`，再改 `.env` 的 `AGENT_MODEL`。
想走 Ollama 原生 `/api`：需要在它前面加一层把 `/api/chat` 翻成 `/v1/chat/completions` 的适配（约 60 行），本工程未做——同一个模型已经能从 vLLM 的 `/v1` 直接用。

### 4.2 接云端模型

```powershell
# backend/.env
AGENT_MODE=real
AGENT_PROVIDER=deepseek       # 或 openai / anthropic / ...
AGENT_MODEL=deepseek-chat
DEEPSEEK_API_KEY=sk-...
```

其余可调项见 `backend/.env.example`（TTL、回合超时、心跳、CORS、mock 工具与分片延时等）。

## 5. HTTP / SSE 协议

端点：`POST /agent/stream`、`POST /agent/{sid}/abort`、`GET /agent/{sid}/state`、
`DELETE /agent/{sid}`、`GET /health`、`GET /models`。完整字段与顺序约束见
**`docs/sse-contract.md`**（唯一真相，改协议先改那份）。要点：

```
POST /agent/stream  {"session_id":"s-xxx","prompt":"..."}   -- session_id 可省略
event: session    {"session_id":"s-xxx","created":true}      -- 必然第一个
event: delta      {"text":"..."}                             -- 可 0..n 个，交错出现
event: tool_start {"id":"call_1","name":"read","args":{...}}
event: tool_end   {"id":"call_1","name":"read","is_error":false,"preview":"..."}
event: done       {"session_id":"s-xxx","stop_reason":"settled|aborted|timeout"}  -- 或 error，且必然是最后一个
```

- 同一 `session_id` 流式中再 POST → **HTTP 409 `{"detail":"session busy"}`**（JSON，不是 SSE）。
- 帧分隔符：后端显式 `sep="\n"`，全 LF 无 CR（`verify_e2e` 有硬断言守着）；前端同时兼容 CRLF。
- 心跳两条并存：契约 `heartbeat` 事件（永不出现在终态之后）+ sse_starlette 的 `: ping` 注释行。

## 6. 实测的 SDK 事实（踩过的坑，别重犯）

1. **`session.prompt_detached()` 在纯 asyncio 循环里会 panic**（`there is no reactor running, must be called from the context of a Tokio 1.x runtime`）。改为 `asyncio.create_task(session.prompt(text))` 并发跑回合，事件用独立的 `session.events()` 消费。
2. **中断不会抛异常，也挡不住 `agent_settled`**：abort 后仍会收到 `message_end/turn_end/agent_end/agent_settled`，只是消息被截断。所以后端自己记 `abort_requested`，把 `agent_settled` 映射的 `done` 改写成 `stop_reason="aborted"`。
3. **`models.json` 结构**（0.0.39 未导出 `super_sdk._super.MockProvider` 的 `catalog_path` 是权威样本）：`{"providers":{"<key>":{"name","baseUrl","api":"openai-completions","apiKey","compat":{...},"models":[{"id","name","contextWindow","maxTokens"}]}}}`，配 `Session.create(models_file=..., provider=<key>, model=<models[0].id>, api_key=...)`。这就是接**任意 OpenAI 兼容网关**（自建 vLLM / OneAPI / 公司内网模型）的入口。
4. 事件名：`message_update`+`assistantMessageEvent.type=="text_delta"`、`tool_execution_start`/`tool_execution_end`（`toolCallId`/`toolName`/`args`/`result.content[*].text`/`isError`）、终态 `agent_settled`。其余（`queue_update`/`turn_start`/`event_lag` 等）后端记 debug 后丢弃。
5. 细节与逐事件原始样例：`docs/sdk-notes.md`。

## 7. 前端要点

- **不用 `EventSource`**（要 POST + 要中途取消），用 `fetch` + `body.getReader()` + `TextDecoder` 手写解析，见 `src/lib/sseClient.ts`。
- 三段式：`SseFrameParser.push(chunk)`（纯函数、可单测、处理跨 chunk 半截帧）→ `decodeFrame()`（按 `types.ts` 的 discriminated union 校验）→ `streamAgent()`（AsyncGenerator，终态即 `return` 并在 `finally` 里 `reader.cancel()`）。
- 取消是双通道：`AbortController` 断本地读取 **+** `POST /agent/{sid}/abort` 让后端停 SDK 回合。
- **边跑边插话**：回合进行中输入框可用，提交后走 `POST /agent/{sid}/steer`，队列状态由 `queue` 事件驱动渲染。**回合结束仍未执行的插话**不会被 SDK 自动续做，UI 会明确告警并给「作为新回合发送」按钮（见 `docs/sdk-notes.md` §9.3）。
- **用量面板**（`UsagePanel.vue`）：挂载后、每个回合终态后、`compact` 返回后、`compaction phase="end"` 后各刷新一次 `GET /stats`。真实数字**只从 `/stats` 取**，绝不由 `compaction` 事件推断（该事件不携带上下文数字）。
- **AI 反问**（`QuestionCard.vue`）：`question` 事件到达时在**回合内**渲染卡片（header + 选项 + 自定义输入）；Agent 同时推的 `mcp`/`ask_user` 那对工具卡被去重替换。
  实现要点：提问走仓库根 `.mcp.json` 注册的 stdio MCP 服务器（`backend/mcp/ask_server.py`），`AGENT_TOOLS` **必须包含 `mcp`**；MCP 子进程由 SDK 用**后端进程的 cwd** spawn，所以后端启动时会把 cwd 钉到仓库根（否则相对路径的 ask_server.py 找不到）。
  超时梯队必须严格递增：后端提问 TTL 900s < MCP 等待 930s < `.mcp.json` 的 `requestTimeoutMs` 960s。
  观测开关：`ASK_DEBUG_LOG=<path>`（MCP 子进程 JSONL 轨迹）、`APP_LOG_LEVEL=DEBUG`（`app.*` 日志；默认会被 uvicorn 的 logging 配置吞掉）。
- **Vue 响应式陷阱（踩过，已修）**：把普通对象 push 进 `ref<Turn[]>` 之后继续改那个**原始对象**，Vue 不会重渲染 —— 症状是流式期间页面停在"等待首包…"、提问卡片永不出现，回合结束时才一次性刷出全部内容。修法是 `const turn = reactive<Turn>({...})` 后再 push。回归用例在 `tests/playground.spec.ts`（把修复改回原写法会有 5/7 条失败）。
- **压缩按钮**：`compacted=false` 时按 `reason` 原文提示「未压缩：SDK 拒绝（Nothing to compact）」；自动压缩每轮都会尝试并可能每轮被拒，所以面板还显示「自动压缩尝试 N 次 · 最近：<原因>」——把 SDK 的真实行为暴露出来，而不是闪一下"压缩中…"就完事。
- dev 代理把 `/agent` `/health` `/models` 转到 `127.0.0.1:8000`；也可用 `VITE_API_BASE` 指绝对地址。

## 7.5 子智能体（v1.4）

**先说结论**：`super-agent-sdk 0.0.39` 内核**确实有**子智能体（`spawn_agent`/`send_message`/`followup_task`/`run_workflow`），但**对 Python 嵌入方不可用**（工具名被静默丢弃、RPC 33 条命令无子智能体、settings 四种形状无效，见 `docs/sdk-notes.md` §13）。所以本项目在嵌入层自建同名同语义的实现。

```
模型 ──► MCP agents_server(4 工具) ──► 后端子会话名册（并发闸门 8 / 状态机 / token 聚合）
                                          └─► 每个子智能体 = 独立 SDK 会话 tools=[read,ls,grep,find]
前端 AgentsPanel ◄── SSE agent(快照) ──┘   ◄── GET /agent/{sid}/agents（刷新即重建）
```

| 工具 | 作用 |
|---|---|
| `spawn_agent(name, task)` | 立即返回、后台跑；**超限不排队**，回 `isError` 原文（含当前 running 名单）让模型自行减批 |
| `check_agents(names?)` | 查进度/取已完成结果 |
| `wait_agents(names?, timeout_seconds)` | 长轮询到全部结束或超时 |
| `send_message(name, message)` | 对运行中子智能体插话（复用了 steering） |

不可协商的默认值：子智能体**只读**（无 `bash`/`write`/`edit`）、**工具集不含 agent 工具 → 递归天然被禁**、回合超时 120s、并发上限 8、`agent` 事件是**快照**（并发会放大 `event_lag`，增量会丢）。

失败语义（不允许"永远转圈"）：超时 / 异常 / 取消 / 父回合结束未完成 → 一律 `state="failed"` 且 `error` 非空。

实测数据：派 3 个 → 面板 `3/8 运行中`，三个结果与真实文件计数完全一致（`.py`=9、`.vue`=5、`.md`=3）；派 10 个 → 第 9、10 个被拒、峰值 running 恰好 8、模型零重试；2s 超时的子任务落 `failed/error="timeout after 2s"`。
## 7.6 Cordis 插件桥（v1.5，A+C 方案）

**先说平台事实**：`pycordis-sdk`（PyPI 1.0.1）在本机 Windows **起不来** —— `AssertionError: pass_fds not supported on Windows`，其内部用 `os.pipe()+pass_fds`（POSIX 专有），上游文档也只写 Linux/macOS。Node v24.16 / Python 3.14 版本都达标，卡的是传输层。

所以采用 **A+C**，两腿藏在同一接口后面：

```
backend/app/cordis_bridge.py
  ├─ SidecarBridge   ← 默认；backend/cordis/sidecar.mjs（NDJSON over stdio，实测往返 0.224ms/次）
  └─ PycordisBridge  ← 生产 Linux；CORDIS_BACKEND=pycordis 时启用
```

主智能体拿到的工具（MCP server key `cordis`，只有一个）：`execute_cordis_tool(name, arguments?)`。

| 约束 | 落地方式 |
|---|---|
| **只给主智能体** | 工具挂在 MCP 上；子会话工具集固定 `read,ls,grep,find`，**不含 `mcp`** → 对子智能体就是"未知工具" |
| 安全边界可证明 | 验收**同时**断言：子会话 `get_tools()` 无该工具 **且桥 `calls` 计数零增长**（不看报错文案） |
| 同步阻塞不进事件循环 | 所有桥调用走 `asyncio.to_thread`；有测试验证 0.3s 阻塞期间 loop 仍在 tick |
| 生命周期 | 只在 FastAPI `lifespan` 起停；sidecar 另做"stdin EOF 即自退" |
| 开关 | `CORDIS_ENABLED`（默认 **0**）、`CORDIS_BACKEND=sidecar|pycordis`、`CORDIS_TIMEOUT_SECONDS` |
| 白名单 | 只注册 `system_info`（只读）；写权限/破坏性插件**不注册** |

关闭态（默认）实测：`/health.cordis={enabled:false,backend:null}`、`POST /internal/cordis`→**409**、MCP `tools/list`→`[]`（工具根本不出现）、硬调得 `isError` "未启用" 且 stdio 不死。

**未验证的红线（必须记住）**：`PycordisBridge` 在 Windows 上无法真跑，它的 `connect/Client` + `call_tool/call/invoke` 入口形状是**按上游文档约定**的，单测用注入假模块覆盖。**Linux 首次部署必须按 pycordis 真实 API 校正这一段**，不能当成已验证。

**制度提醒**：`system_info` 只是把通路打通的最小只读样本。往白名单里加业务插件是**你方的安全评审问题**——机制上只能保证"默认关闭 + 子智能体不可见 + 只挂主会话"，不能替你判断某个插件是否安全。
## 8. Java / Spring Boot 治理层怎么接（下一步，未实现）

Agent 主循环留在 Python（`super-agent-sdk` 是 Python 原生异步事件模型，事件粒度最完整）；Java 不做主循环，只做三件事：

1. **工具提供方**：把业务能力封装成语义工具，二选一——
   - *MCP*：Spring 侧暴露 MCP server（如租户查询、库存校验），Python 侧通过 SDK 的 `mcp` 工具接入；
   - *REST*：Spring 暴露 `POST /tools/{name}`，Python 写一个薄封装工具，入参/出参用同一份 JSON Schema。
   两者都要：只暴露有业务语义的细粒度工具，**不要**把原始 shell/SQL 直接给模型。
2. **SSE 网关代理**：`/agent/stream` 经过 Spring Cloud Gateway（或自写 filter），在此处做鉴权、租户配额、审计落库、限流；注意 `X-Accel-Buffering: no`、关闭响应缓冲、超时要不小于后端回合超时。
3. **会话元数据**：Python 的内存注册表不适合生产，把 `session_id / 标题 / 状态 / 归属租户 / token 用量` 落到 Java 侧库（后端已在 `GET /agent/{sid}/state` 暴露 `busy`、`message_count` 等可同步字段）。

WebSocket 只有在**前端需要实时插话/中断且延迟敏感**时才值得上；本项目的取消已经能用 HTTP abort 解决。

## 9. 本机环境坑（Windows + DSH 沙箱）

- 沙箱下**任何带管道的 `child_process` spawn 都 EPERM**（`exec`/`spawn`）。Vite 8 启动会执行 `net use`（Windows realpath 优化）→ 直接崩。已用 `frontend/.npmrc` 的 `node-options=--require ./scripts/exec-compat.cjs` 预加载，把那一条变成 no-op。**`frontend/.npmrc` 与 `frontend/scripts/exec-compat.cjs` 不要删**。
- Vitest 默认 `forks` 池会 spawn → 已改 `test.pool: "threads"`。
- npm 全局缓存目录在工作区外被拒 → `.npmrc` 里 `cache=./.npm-cache`。
- PowerShell 的 `Invoke-WebRequest` 可能报「读取控制台输出缓冲区 Access is denied」→ 用 `curl.exe` 或 node/python 的 HTTP 客户端。
- 后端验证脚本用 `subprocess.Popen` **继承** stdio 起 uvicorn（不捕获管道），因此不受该限制；也可 `--reuse` 复用已在跑的服务。

### Ubuntu 部署（双平台收敛）

这一节是「把 Windows 上跑通的东西搬到 Ubuntu」时要先知道的事，按会让人白查半天的顺序排。

1. **Python 必须是 3.11–3.15**。`super-agent-sdk==0.0.39` 是按 *Python 版本 × 平台* 发 wheel 的（本机装到的就是 `cp314-win_amd64`）；Ubuntu 上只有落在 3.11–3.15 才拿得到 manylinux 轮子，**3.10 及以下装不上**（没有源码分发可退）。
2. **`python` vs `python3`（最脆的一处，已修）**。Ubuntu 常常只有 `python3`，而 `.mcp.json` 原来三个 MCP server 的 `command` 都是裸 `python` —— 起不来时三块功能（AI 反问 / 子智能体 / Cordis 桥）会整体哑掉，错误还埋在 SDK 日志里。现在 **`.mcp.json` 是生成的**：后端启动时由 `backend/app/mcp_config.py` 渲染，`command` 写**当前解释器的绝对路径**（`sys.executable`），`mkstemp + os.replace` 原子落盘、内容相同就不重写。入库的是可读样例 `.mcp.json.example`，`.mcp.json` 已进 `.gitignore`；要改 server 列表就改 `mcp_config.SERVERS`。
3. **脚本**：`scripts/*.ps1` 在 Linux 上用不了，等价物是同目录的 `*.sh`（`dev.sh` / `stop-dev.sh` / `run-backend.sh` / `run-frontend.sh` / `run-verify-all.sh`）。执行位在 Windows 上提交不了，到 Linux 上自己补一次：`chmod +x scripts/*.sh`。
4. **`--reload` 在 Linux 上可用**。Windows 沙箱里 uvicorn 的 `--reload` 依赖 multiprocessing 命名管道会反复崩，所以 `dev.ps1` 默认不加；`dev.sh` 默认就带（要关：`--no-reload`）。
5. **`pycordis`（Cordis 桥）只有 Linux/macOS 能跑**：它用 `os.pipe() + pass_fds`，Windows 上必然失败，所以 `CORDIS_BACKEND=pycordis` 一直是「未验证」的腿 —— 到 Ubuntu 装上 `pip install pycordis-sdk` 才是它第一次真跑。跨平台默认仍是自研 Node sidecar。
6. **`.sessions/` 不要跨平台搬**。索引（`.sessions/index.json`）里存的是**绝对 jsonl 路径**，目录名还带 cwd 编码 —— 整目录搬过去只会得到一串「有记录、文件不在」。换机器就重新开始，或只搬 `*.jsonl` 并接受索引重建。
7. `frontend/.npmrc` 的 `node-options=--require ./scripts/exec-compat.cjs` 是 Windows 沙箱的 workaround：Linux 上无害、也没必要，但**别删**（删了 Windows 那台就起不来），它不影响构建产物。
8. `GET /health` 与 `/internal/*` 的 loopback 限制在 Ubuntu 的 IPv6-only 环境里同样生效（`127.0.0.1` / `::1` 都算本机）。

## 10. 安全

- 默认 `AGENT_TOOLS=read`，**没有**开 `bash`。`bash` 意味着模型能在跑后端的机器上执行 shell——只在本地临时目录实验，别在有敏感数据/生产凭据的环境里开。
- `AGENT_CWD` 限定 Agent 可读写的工程目录。
- 生产：只暴露封装好的业务工具 + 权限控制 + 审计 + 沙箱隔离；SSE 入口放在网关后面做鉴权与配额。

## 11. 下一步建议

1. `AGENT_MODE=real` 接一个真实 key，跑一次多步任务，确认 `reasoning` 事件与真实工具事件的行为。
2. 前端补 `/models` 下拉与 `/agent/{sid}/state` 面板（代理已配好，只差 UI）。
3. `docs/sse-contract.md` 升 v2：补 `/models` 响应结构、`state` 字段、`503 session_init_failed`，把契约里「`busy` 可能以 SSE error 出现」改成已实现的「409 JSON」。
4. 把 Java 侧第一个业务工具（REST 或 MCP）接通过来，形成「Java 提供工具 → Python 编排 → Vue 展示」的完整样本。

## 12. 本地联调速查

三条命令，按「你要做什么」挑一条：

```powershell
# 1) fake 后端（8000）：不打真模型、秒回；打通话/语音/TTS 链路、看时间轴时用它
#    8000 已被占用时加 -Port 8021 临时验证脚本本身（默认仍是 8000，别拿它常驻换端口）
pwsh -File scripts\run-backend-fake.ps1

# 2) 本地前端（5175）：和上面那条配对——不注入 VITE_API_BASE，走相对路径由 vite 代理到 8000
pwsh -File scripts\run-frontend-local.ps1

# 3) 注入一通演练电话：往某个 session 灌 call_start / call_turn / call_end 真帧，在 UI 上看通话时间轴
#    缺省打 8000、取 /sessions 里最新的一条；换端口：SIMULATE_BASE=http://127.0.0.1:PORT python scripts\simulate_call.py
python scripts\simulate_call.py
```

要**真模型**（本地 vLLM）就用 `scripts\dev.ps1`（后端 8000 + 前端 5173，见 §3.1），别和上面两条混着起。

端口表：

| 端口 | 谁在用 | 说明 |
| --- | --- | --- |
| `8000` | 后端 FastAPI | `dev.ps1` / `run-backend.ps1` / `run-backend-fake.ps1` 都起在这里；**`frontend/vite.config.ts` 的代理 target 硬编码指向它** |
| `5175` | 前端 | 本文档推荐的联调端口（`run-frontend-local.ps1`），不注入 `VITE_API_BASE` |
| `5173` | 前端 | `dev.ps1` 真模型模式用的端口，走同一条 vite 代理 |

> ⚠️ **不要给前端注入 `VITE_API_BASE` 指向非 8000 的端口**（比如 `http://127.0.0.1:8011`）。vite 的 proxy target（写死 8000）和前端代码里的绝对地址是**两套东西**：两者不一致就会「页面能开、一用就 502」——请求/SSE 按绝对地址打到别处去了。真要换后端端口，就连 `frontend/vite.config.ts` 的 target 一起改。

> ⚠️ **在本宿主里，用 `Start-Process` 起的后端会被回收**（实测：起来后几秒 8000 就变 `000`）。要常驻就用**后台作业**（DSH 的 `run_in_background`）或前台终端跑；判断"它还在不在"永远用 `curl /health` 或 `netstat`，不要只看进程列表。
=======
# Super-agent_cordis
基于 dsh 架构的校园多模态智能体 面对商用AI助手“不懂校园、API昂贵、易生幻觉”的痛点，我们打造了一款专属校园的 AI Agent。 项目以 dsh 的 Super Agent 为大脑，Cordis 为插件底座，将复杂的校园服务全部重构为 MCP 微服务（查空教室、食堂推荐等），彻底解决大模型“胡编乱造”的执行断链问题。 交互层采用 Live2D + Edge-TTS，带来极低延迟、拟人化的多模态语音陪伴体验。基于本地服务器算力部署开源大模型，实现零 API 成本的精准推理。 我们正从单一工具向“深信特色个人智能体”生态演进，真正实现 AI 在校园场景的产业落地。
>>>>>>> 471d0e0d277c06763dc9182a9c66ef587d7faacb
