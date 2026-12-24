# SSE 契约（冻结，前后端共同遵守）

> 本文件是前后端唯一接口真相。任何改动需由调度方更新本文件后同步两侧。
> 版本：v1.8 · **v1.8 引入「模式」与「外呼授权」**：`POST /agent/stream` 新增 `mode`（`chat|work|outbound`，切模式=新会话）；新增 `POST /agent/{sid}/voice/approval` 签发 HMAC 授权令牌；新增通话事件 `call_start/call_turn/call_end`。
> 版本：v1.7 · **v1.7 增加会话删除与过期清理**（`DELETE /sessions/{sid}` · `POST /sessions/prune` · `SESSION_RETENTION_DAYS` 自动清理），并明确 `toolResult.tool` 的字段来源。
> 版本：v1.6.1 · v1.6.1 把 `/agent/{sid}/messages` 的 role 白名单从 user/assistant **扩到含 `toolResult`**（SDK 实际会返回工具结果消息，历史里应当可见）。
> 版本：v1.6 · **v1.6 增加「多会话历史」**（`/sessions` · `/agent/{sid}/messages` · 会话落盘与恢复；SDK 实测支持 `session="create"` 落盘 + `session="open:<file>"` 恢复历史与上下文）。
> 版本：v1.5 · **v1.5 增加 Cordis 插件桥**（`/health` 增 `cordis` 段；主会话经 MCP 工具 `execute_cordis_tool` 调用插件；**子智能体永不暴露该能力**）。
> 版本：v1.4 · **v1.4 增加「主智能体带子智能体」**（`agent` 快照事件 + `/agent/{sid}/agents` + 内部 `/internal/agents`；实现 = 自建 MCP 工具 + 后端托管子会话，原因见 docs/sdk-notes.md §13）
> 版本：v1.3.1 · **v1.3.1 增加错误码 `ask_unavailable`**（AI 提问的工具调用 15s 内没到达后端时，后端主动发该终态并 abort，避免 UI 永久"等待首包"，见 §3.3）。
> 版本：v1.3 · v1.2.1 修 compaction 字段；**v1.3 增加「AI 反问用户」**（`question` 事件 + `/answer` + 内部 `/internal/questions`，实现方式 = 项目 `.mcp.json` 里的 MCP 工具 `ask_user`）。
> 版本历史：v1.2.1 · v1 冻结于本次闭环验证；v1.1 增加 `queue` + `/steer`（边跑边插话）；v1.2 增加 `compaction` 事件与用量/压缩端点；v1.2.1 **按 SDK 实测字段修正** compaction 事件形状（原猜的 contextTokens/contextWindow 在事件里不存在）+ `/compact` 增加 `reason`。
> 原则：**SSE 事件名是本项目自定义的稳定契约**，与 super-agent-sdk 内部事件名解耦；
> SDK 事件 → SSE 事件的映射只在后端 `sdk_bridge` 一处实现。

## 1. 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/agent/stream` | 发起一轮对话，返回 `text/event-stream` |
| POST | `/agent/{session_id}/steer` | **边跑边插话**：把一条补充要求排进当前回合的队列 |
| POST | `/agent/{session_id}/abort` | 中断该会话当前回合 |
| GET | `/agent/{session_id}/state` | 会话状态快照 |
| GET | `/agent/{session_id}/stats` | **用量快照**：tokens / 上下文占用 / 消息与工具计数 / 自动压缩开关 |
| POST | `/agent/{session_id}/compact` | **手动压缩上下文**，返回压缩前后的用量 |
| POST | `/agent/{session_id}/auto-compaction` | 开关自动压缩 |
| DELETE | `/agent/{session_id}` | 关闭并回收会话 |
| POST | `/agent/{session_id}/answer` | **回答 AI 的提问**（前端点选项或自定义输入后调用） |
| POST | `/internal/questions` | **仅供 MCP 进程调用**（loopback）：登记一个提问并长轮询等答案，答案作为工具结果回到 Agent |
| GET | `/agent/{session_id}/agents` | **子智能体快照**：`{session_id, limit, running, agents:[…]}`（面板刷新只靠它重建） |
| POST | `/internal/agents` | **仅供 MCP 进程调用（仅回环）**：`spawn` / `list` / `wait` / `message` |
| GET | `/sessions` | **会话列表**（落盘索引）：id/标题/时间/消息数，按 updated_at 倒序 |
| PATCH | `/sessions/{session_id}` | **重命名会话** `{"title":"…"}`（标题持久化） |
| GET | `/agent/{session_id}/messages` | **历史消息**（归一化后供前端渲染历史回合） |
| DELETE | `/sessions/{session_id}` | **删除一条历史会话**（索引行 + jsonl 文件；活会话先关闭） |
| POST | `/sessions/prune` | **立即清理过期会话**（按保留天数；跳过正在流式的会话） |
| POST | `/agent/{session_id}/voice/approval` | **签发外呼授权令牌**（用户点了"拨"之后才调用） |
| GET | `/health` | `{"ok":true,"sdk_version":"0.0.39","provider":"mock"}` |
| GET | `/models` | 可用模型列表（可选实现，失败返回空数组） |

CORS 允许来源：`http://localhost:5173`、`http://127.0.0.1:5173`。

## 2. POST /agent/stream

请求体（JSON）：

```json
{ "session_id": "s-1a2b3c", "prompt": "列出当前目录的文件" }
```

- `prompt` 必填，非空字符串。
- `session_id` 可选；缺省时后端新建会话并在首个 `session` 事件回传。
- 同一 `session_id` 正在流式输出时再次 POST → **HTTP 409**，body `{"detail":"session busy"}`（不是 SSE）。

响应头：`Content-Type: text/event-stream; charset=utf-8`、`Cache-Control: no-cache`、`X-Accel-Buffering: no`。

## 3. 事件格式

每个事件严格为：

```
event: <name>\n
data: <单行 JSON>\n
\n
```

`data` 必须是**单行** JSON（不换行、不缩进），`ensure_ascii=False`。

帧分隔符（实测后冻结）：`sse_starlette` 的 `EventSourceResponse` 默认用 `\r\n`，后端**显式传 `sep="\n"`**，因此服务端发出的帧严格为 `event: X\ndata: {...}\n\n`（全 LF、无 CR）；`verify_e2e.py` 用 `b"\r\n" not in raw` 断言守着这条。
前端仍应做防御性归一化：按 `/\r\n\r\n|\n\n/` 切块、行尾按 `/\r\n|\n|\r/` 处理（前端已实现并有 CRLF 用例）。

### 事件清单

| event | data 字段 | 说明 |
|---|---|---|
| `session` | `{"session_id":str,"created":bool}` | **首事件，必发** |
| `heartbeat` | `{"ts":int}` | 保活，约 15s 一次，UI 忽略 |
| `delta` | `{"text":str}` | 助手文本增量，前端追加即可 |
| `reasoning` | `{"text":str}` | 思考文本增量（可选，可能不出现） |
| `tool_start` | `{"id":str,"name":str,"args":object}` | 工具开始执行 |
| `tool_end` | `{"id":str,"name":str,"is_error":bool,"preview":str}` | 工具执行结束，`preview` 为结果前 500 字符 |
| `queue` | `{"steering":str[],"follow_up":str[]}` | 插话队列快照；入队/被消费/清空都推一次 |
| `compaction` | `{"phase":"start"\|"end","auto":bool\|null,"error":str\|null,"tokens_before":int\|null,"summary_chars":int\|null}` | 压缩开始/结束（手动或自动都推）。字段来自 SDK `compaction_start{auto}` / `compaction_end{summary,tokensBefore,error}` |
| `done` | `{"session_id":str,"stop_reason":"settled"\|"aborted"\|"timeout"}` | **终态** |
| `error` | `{"code":str,"message":str}` | **终态**，`code` ∈ `sdk_error`/`busy`/`internal`/`ask_unavailable` |

### 顺序与终态约束

1. 第一个事件必须是 `session`。
2. `delta`/`reasoning`/`tool_start`/`tool_end` 可任意交错、可为零个。
3. 最后一个事件**恰好是** `done` **或** `error` 之一，之后立即关闭流。
4. `tool_start` 的 `id` 与对应 `tool_end` 的 `id` 一致且成对（异常中断时允许未闭合）。
   **并行工具调用时事件是交错的，`tool_end` 的顺序不保证与 `tool_start` 一致** —— 前后端都必须按 `id` 配对，不得依赖顺序（真实模型已实测到 `ls`/`read` 并发、结束顺序颠倒）。
5. 后端不得把 `heartbeat` 放在终态之后。

## 3.1 插话（steering）语义

- `POST /agent/{sid}/steer`，body `{"message":"补充要求"}`：会话不存在 → **404**；当前没有回合在跑 → **409 `{"detail":"session idle"}`**；受理 → `200 {"ok":true,"session_id":"…","message":"…"}`。
- **受理只代表入队，不代表已被执行。** 消费时机由 SDK 决定（当前回合的工具调用之后），所以前端必须靠 `queue` 事件显示进度，不能用 HTTP 码判断"已生效"。
- `queue.steering` 是**当前队列快照**（不是增量）；被消费后数组变短直至清空。
- 实测（super-agent-sdk 0.0.39 + 本地 qwen3.8-27b）：回合中连发 3 条插话，`queue_update` 依次出现 1/2/3 条，随后逐条消费，最终答案里三条要求全部执行（MARK-A/B/C 全部出现）。

## 3.2 用量与压缩（v1.2）

### GET /agent/{session_id}/stats -> 200

```json
{
  "session_id": "s-1a2b3c",
  "tokens": {"input": 3393, "output": 503, "cache_read": 9600, "cache_write": 0, "total": 13496},
  "context": {"used": 7423, "window": 262144, "percent": 2.8},
  "messages": {"user": 1, "assistant": 2, "total": 4},
  "tools": {"calls": 1, "results": 1},
  "cost": 0.0,
  "auto_compaction": true
}
```

- 字段口径来自 SDK `session_stats()`（`context.used` = `contextUsage.tokens`，`context.percent` 保留 1 位小数）。
- 会话不存在 → **404**。此端点**不要求**有空闲回合（只读）。

### POST /agent/{session_id}/compact -> 200

body：`{"instructions": "保留关键结论与文件清单"}`（`instructions` 可省略/为 null）。

```json
{"session_id":"s-1a2b3c","before":{"used":7423,"window":262144,"percent":2.8},
 "after":{"used":7423,"window":262144,"percent":2.8},"compacted":false,
 "reason":"Nothing to compact"}
```

- 不存在 → **404**；当前有回合在跑 → **409** `{"detail":"session busy"}`（压缩会调模型，不能与回合并发）。
- `compacted`：`after.used < before.used` 时为 true。**SDK 判定无可压缩内容时直接跳过（无操作），此时 compacted=false，不是错误。**
- `reason`：SDK 给出的拒绝原因（取自同一次压缩的 `compaction_end.error`，实测值为 `"Nothing to compact"`），无原因时为 `null`。**前端必须把原因显示出来**，不能只说"跳过"。
- 压缩期间 SSE 侧会收到 `compaction` 事件（`phase="start"` / `"end"`）。

### POST /agent/{session_id}/auto-compaction -> 200

body `{"enabled": true|false}` -> `{"session_id":"s-1a2b3c","auto_compaction":true}`；不存在 404，回合进行中 409。

### 字段必填性（v1.2 冻结，前后端口径一致）

- `compaction` 帧**只把 `phase` 当必填**：`phase` 缺失或不是 `start`/`end` → 丢弃该帧；`auto`/`error`/`tokens_before`/`summary_chars` 缺失一律回落 `null`，**不丢帧**（丢了就没有"压缩中"指示了）。
- `compaction` 事件**不携带**压缩后的上下文数字（SDK 事件里没有这两个字段）。**真实数字一律走 `GET /stats`**。
- `POST /compact` 的 `compacted` **必须是显式布尔**：缺失判为坏帧并提示"响应形状不符合契约"，不要猜成 `false`——把有损压缩误报成"跳过"比报错更糟。
- `/stats` 的 `session_id` 必须有；其余计数缺失一律回落 0，`context` 三项缺失回落 `null`。

### 前端面板刷新约定

1. 组件挂载后、每个 `done`/`error` 之后、每次 `compact` 返回之后，都调一次 `GET /stats` 刷新。
2. 面板按钮只在 `phase !== "streaming"` 时可用（后端会 409）。
3. 收到 `compaction` `phase="start"` 时给"压缩中…"提示，`phase="end"` 时刷新 `/stats`。
4. `compact` 返回 `compacted=false` 时**必须显示 `reason` 原文**（如"未压缩：SDK 拒绝（Nothing to compact）"）；`reason` 为 `null` 时退化为"当前上下文不满足 SDK 压缩条件"。**任何情况下都不能显示成压缩成功。**

## 3.3 AI 反问用户（v1.3）

### 实现骨架（为什么长这样）

1. 仓库根有 `.mcp.json`，声明一个 stdio MCP 服务器（`backend/mcp/ask_server.py`），工具名 `ask_user`。
2. Agent 调它时，MCP 进程 `POST /internal/questions` 登记问题并**长轮询**等答案；Agent 的回合因此暂停（实测 SDK 会一直等到工具返回，20s 慢工具已验）。
3. 后端把问题通过 SSE `question` 事件推给前端；用户点选项/输入后前端 `POST /agent/{sid}/answer`。
4. 后端把答案回给 MCP 进程 → 作为 `tools/call` 的结果回到 Agent → **同一回合内继续**，不是新回合。

### SSE event: `question`

```json
{"question_id":"q-1a2b","header":"重启方式","question":"需要重启应用，您希望怎么重启？",
 "options":[{"label":"我从 IDE 重启","description":"推荐"},{"label":"你来停旧进程并起新实例","description":"需要本地 MySQL"}],
 "multi_select":false,"allow_custom":true}
```

- `options` 可为空数组（表示只能自由输入）；`description` 可为 `null`。
- 事件**插入在回合中途**，不是终态；前端渲染成提问卡片，回合仍处于 `streaming`。
- 与 `tool_start`/`tool_end` 的关系：Agent 仍会推一条 `tool_start`，其 `name` 为 `"mcp"`、`args.name` 为 `"ask_user"`。**前端应把这一对工具卡替换成提问卡片**（不要再重复显示普通工具卡）。

### 超时与失败兜底（v1.3.1）

- Agent 调了 `ask_user` 但 `ASK_GUARD_SECONDS`（默认 15s）内没有请求到达 `/internal/questions` → 后端推 **`error{code:"ask_unavailable"}`** 终态并 abort 该回合。前端应当把它当作普通 `error` 显示（不要静默）。
- 用户一直不回答 → `/internal/questions` 到 TTL（默认 300s）返回 `status="timeout"`，工具结果是「用户未在超时时间内回答。」，回合**正常收尾**（不是错误）。
- 超时层级（必须严格递增）：后端 TTL 上限 900s < MCP 子进程等待 930s < `.mcp.json` 的 `requestTimeoutMs` 960s。

### POST /agent/{session_id}/answer -> 200

body：`{"question_id":"q-1a2b","labels":["我从 IDE 重启"],"custom":null}`（`labels` 与 `custom` 至少给一个）。

```json
{"ok":true,"question_id":"q-1a2b","answer":{"labels":["我从 IDE 重启"],"custom":null}}
```

- 未知/已过期 `question_id` → **404 `{"detail":"question not found"}`**；重复回答 → **409 `{"detail":"already answered"}`**。

### POST /internal/questions -> 200（MCP 专用，长轮询）

body：`{"question":"…","header":"…","options":[…],"multi_select":false,"allow_custom":true,"timeout_seconds":300}`。

```json
{"question_id":"q-1a2b","status":"answered|timeout|rejected","answer":{"labels":["…"],"custom":null}}
```

- 当前**没有任何回合在流式** → **409 `{"detail":"no active turn"}`**（MCP 进程把它转成工具错误文本，模型照常收尾）。
- 超时（默认 300s，可被 `timeout_seconds` 覆盖，上限 900s）→ `status="timeout"`，`answer` 为 `null`。
- 多个会话同时在流式时：问题**广播给所有 streaming 会话**，任一前端用 `question_id` 回答即生效（回答按 `question_id` 全局解析，不按 session 区分）。
- 该端点只接受来自回环地址的请求；非回环 → **403**。

## 3.5 子智能体（v1.4）

### SSE 事件 `agent` —— **快照语义**（每次状态变化推全量，不是增量）

```json
{"id":"sub-3f2a1b","name":"researcher-1","state":"spawned|running|finished|failed",
 "task":"统计 docs 下章节数","result":"…≤300字…","error":null,"turns":2,
 "duration_ms":8200,"model":"qwen3.8-27b","running":3,"limit":8,"started_at":1750000000}
```

- `id` 是 **reducer 的 key**（唯一）；`name` 只用于展示，主模型可能复用名字；
- `state` 只允许四值；`failed` **必须**带 `error`（超时/异常/取消都落这里，不允许"永远 running"）；
- 不参与终态判定，不进回合 `blocks`；并发上限默认 8，超限由 `spawn_agent` 返回 `isError` 文本告知模型（**不排队**）。

### 模型可见的工具（`backend/mcp/agents_server.py`）

| 工具 | 入参 | 说明 |
|---|---|---|
| `spawn_agent` | `name, task` | 立即返回 `{id,name,state}`；超限 → `isError` 原文（含当前 running 名单） |
| `check_agents` | `names?` | 快照列表，用于查进度/取结果 |
| `wait_agents` | `names?, timeout_seconds` | 长轮询到全部结束或超时 |
| `send_message` | `name, message` | 对运行中子智能体插话（steer） |

### 子智能体策略（不可协商的默认值）

- 工具集 = `read,ls,grep,find`：**只读**，且不含任何 agent 工具 → **递归天然被禁**；
- 每个子智能体是独立 SDK 会话，模型与父会话相同；回合超时 120s；
- `/stats` 的 `subagents.tokens_included` 必须如实反映是否已聚合子会话用量。

## 3.6 Cordis 插件桥（v1.5）

### 平台事实（决定了实现分叉，不要改）

- `pycordis-sdk`（PyPI 1.0.1）在本机 Windows **起不来**：`AssertionError: pass_fds not supported on Windows`，其 `_bridge.py` 用 `os.pipe()+pass_fds`（POSIX 专有），上游文档也只写 Linux/macOS。
- 因此采用 **A+C**：生产 Linux 用 `pycordis` 后端；本机/Windows 用**自研 Node sidecar**（NDJSON stdio，实测往返 0.224 ms/次）。两者藏在同一层 `backend/app/cordis_bridge.py` 后面，**换实现只换传输层**。

### 对外可见面

- `GET /health` 增 `"cordis": {"enabled": true|false, "backend": "sidecar"|"pycordis"|null}`；
- **只给主会话**一个 MCP 工具（server key `cordis`）：

```
execute_cordis_tool(name: str, arguments: dict | None) -> 插件返回值（文本或 JSON 字符串）
```

- 工具失败（插件不存在/参数错/运行时不可用）一律转成 MCP `isError:true` 文本，**不得**把异常抛进 SSE 循环；
- 配置开关 `CORDIS_ENABLED=0|1`（**默认 0**）与 `CORDIS_BACKEND=sidecar|pycordis`；未启用时该工具**不出现**，`/health` 里 `enabled=false`。

### 安全边界（硬约束，写死）

1. Cordis 能力**只挂在主会话的工具集上**；
2. 子智能体工具集固定 `read,ls,grep,find`，**不含 `mcp`**，因此任何 MCP 工具（含 `execute_cordis_tool`）对子智能体都是**未知工具**；
3. 验收必须同时断言两件事：子智能体 `get_tools` 里没有该工具 **且** 桥侧调用计数没有增加（不能只看报错文案）；
4. 涉及写权限/破坏性的 Cordis 插件**一律不注册**（白名单制），与 D2 一致。

### 异步约束

桥调用是**同步阻塞**的（pycordis 文档原文 "Every cross-runtime call blocks"），后端必须 `await asyncio.to_thread(...)`（或专用线程池），**禁止**在事件循环里直接调用。

### 生命周期

- 运行时**只在 FastAPI `lifespan`** 里起停（startup 启、shutdown 关），不依赖 GC；
- sidecar 侧必须实现"父进程消失即自退"（stdin EOF → 退出），作为 lifespan 之外的第二道保险；
- 本机不要用 `uvicorn --reload`（受限沙箱禁命名管道，见 README §3.3）。

## 3.7 多会话历史（v1.6）

### 落盘与恢复（SDK 实测行为，不要重新猜）

- `Session.create(session="create", session_dir=<dir>, session_name=<name>)` → SDK 生成 `<dir>/<encoded-cwd>/<YYYY-MM-DD-HH-mm-ss>_<sessionId>.jsonl`，`state().session_file` 给出路径；
- `Session.create(session="open:<file>")` → **历史消息与上下文都恢复**（实测：先让它记住 7391，重开后问"刚才那数字"，答 7391），`session_id` 不变；
- 因此本项目的"历史"是**真历史**：不是 UI 假装，后端会真的把旧会话重新打开。

### GET /sessions -> 200

```json
{"sessions":[{"session_id":"s-1a2b3c","title":"统计 docs 目录…","created_at":1750000000,
  "updated_at":1750000900,"message_count":8,"session_file":"…jsonl","active":true,"mode":"work",
  "permission":"read","workspace":"C:\\…\\super agent","transcript":true}],
 "session_dir":".sessions","dir_exists":true}
```

- `mode`（v1.8.2）：该会话创建时锁定的模式（`chat|work|outbound`）。**会话建立后不可改**；列表要按模式展示/筛选。旧会话（索引里没有 mode）返回 `"mode":"work"` 作为历史默认值。
- `permission`（v1.8.3）：`read|write|full`，同样会话内不可改；旧行回落 `"read"`。
- `workspace`（v1.8.6）：该会话的**工作目录**（绝对路径），会话内不可改；旧行回落仓库根。侧栏按它分组（Codex 的"项目"）。
- `transcript`（v1.8.4）：`session_file` 指向的文件**是否还在**。`false` = 台账还有这行、但记录已被清理（UI 要显示"记录已不在磁盘上"，不要装作会话是空的）。

- `title`：**首条用户消息截断**（默认 40 字，去换行）；用户可用 PATCH 覆盖；
- `active`：该会话当前是否在内存 registry 中（false = 已 TTL 回收或被重启，但仍可从 `session_file` 恢复）；
- 排序：`updated_at` 倒序。**不返回已被删除文件的条目**。

### PATCH /sessions/{session_id} -> 200

body `{"title":"我给这条会话起的名字"}` → `{"session_id":"…","title":"…"}`；未知 id → **404**；空标题 → **422**。

### GET /agent/{session_id}/messages -> 200

```json
{"session_id":"s-1a2b3c","messages":[
  {"role":"user","text":"…"},
  {"role":"assistant","text":"…","tools":[{"name":"read","args":{},"is_error":false,"preview":"…"}]},
  {"role":"toolResult","text":"ls 的输出…","tool":{"name":"ls","is_error":false}}
]}
```

- **role 白名单（v1.6.1）**：`user` | `assistant` | `toolResult`；未知 role 由前端忽略（不得崩）；
- `toolResult` 是**只读历史回放**：前端渲染成「工具结果」块（等宽、可折叠），**不可交互**；它不参与"当前回合"状态机；
- `tool` 可缺省（缺省时只显示文本）；

- 只做**只读归一化**（SDK `get_messages`），供前端在切换到旧会话时重建回合；
- **三级查找（v1.8.4）**：① 内存 registry → live 消息；② 台账行命中 → 读 `session_file`（文件不在 → **409 `{"detail":"session file missing"}`**）；③ 台账没命中 → 在 `SESSION_DIR` **本层 + 一层子目录**里按文件名后缀 `_{session_id}.jsonl` 查找（多命中取 mtime 最新），找到即读；
- ①②③ 都失败 → **404**，且 body 可区分"记录真的没了"与"参数错"：
  ```json
  {"detail":"transcript missing","reason":"session_row_and_file_missing"}
  ```
  前端遇到它要显示「记录已不在磁盘上（可能被清理）」，**不得**回落成"新会话首屏"。

### 切换语义（重要）

- 前端切换会话 = 之后每次 `POST /agent/stream` 都带该 `session_id`；
- 后端 `get_or_create` 发现内存里没有、但索引里有 `session_file` → **用 `session="open:<file>")` 重建会话**（历史与上下文都在），而不是新建一个空会话；
- `session` 事件形状**保持不变**（不加字段，避免破坏既有断言）；是否需要"这是恢复的会话"由 `GET /agent/{sid}/state` 的 `resumed_from_file` 提供。

### 配置

- `SESSION_PERSIST`（默认 `1`）、`SESSION_DIR`（默认 `<repo>/.sessions`）、`SESSION_TITLE_MAX`（默认 40）；
- 索引文件落在 `SESSION_DIR` 下的 `index.json`（id/title/时间/消息数），**重启后仍在**。

## 3.8 会话删除与过期清理（v1.7）

### DELETE /sessions/{session_id} -> 200

```json
{"session_id":"s-1a2b3c","deleted_files":["…jsonl"],"active_closed":false}
```

- 语义：**删索引行 + 尽力删 jsonl**；若该会话还在内存 registry 里，先按 `DELETE /agent/{sid}` 的语义关闭，再删账本；
- **正在流式** → **409 `{"detail":"session busy"}`**（不许在回合中途拽掉会话）；
- 未知 id（索引与内存都没有）→ **404**；
- 文件删不掉（权限/占用）→ 仍 200，但 `deleted_files` 里不含该路径，并在 `warnings` 里给原因（**不 500**）。

### POST /sessions/prune -> 200

body `{"older_than_days": 30}`（可省略，默认取 `SESSION_RETENTION_DAYS`）。

```json
{"removed":[{"session_id":"s-x","title":"…","updated_at":1750000000}],
 "removed_files":3,"skipped_active":["s-busy"],"retention_days":30,"cutoff":1750000000}
```

- `older_than_days=0` → **422**（0 表示"关闭自动清理"，不接受"删全部"这种危险语义；要删光请逐条 DELETE）；
- **跳过当前正在流式的会话**，并把它列进 `skipped_active`（不静默跳过）；
- 也清理**孤儿 jsonl**（目录里有、索引里没有，且 mtime 早于 cutoff），计入 `removed_files`。

### 自动清理策略

- 新配置 `SESSION_RETENTION_DAYS`（默认 **30**，`0` = 关闭自动清理）；
- 复用 registry 已有的清理循环（每 `SESSION_SWEEP_SECONDS` 一次）顺带扫盘；**默认开启**，日志一行一条（`session pruned id=… age_days=…`）；
- 清理**永不触碰**正在流式的会话，也永不删索引文件本身。

### `/sessions` 增两个字段

`{"sessions":[…],"session_dir":"…","dir_exists":true,"retention_days":30,"total_bytes":1234567}`（UI 用它显示"共 N 条 · x MB · 30 天后自动清理"）。

### `toolResult.tool` 的字段来源（实测 SDK 落盘形状，别再猜）

会话 jsonl 里工具结果消息原文：

```json
{"role":"toolResult","toolCallId":"chatcmpl-tool-a53a…","toolName":"find",
 "content":[{"type":"text","text":"docs/…"}],"details":{"resultLimitReached":null},"isError":false}
```

→ 归一化时 **必须** 映射成 `{"role":"toolResult","text":"<content 里 text 拼接>","tool":{"name":toolName,"is_error":isError}}`；
缺 `toolName` 时 `tool` 为 `null`（前端已有回落文案）。

## 3.9 模式与外呼授权（v1.8）

### 模式（mode）

- `POST /agent/stream` 的 body 增加 `mode: "chat" | "work" | "outbound"`（省略 = `"work"`）；未知值 **422**；
- **模式在会话生命周期内固定**：切模式 = 开新会话（产品决定，不是技术限制）；
- `GET /agent/{sid}/state` 增加 `mode` 与 `mcp_servers`（该会话快照里实际挂载的 MCP 服务器名列表）；
- 三种模式的默认挂载（后端强制，不靠提示词）：

| mode | MCP 服务器 | 工具 |
|---|---|---|
| `chat` | 只有 `ask`（纯对话不给读写/搜索能力，但**必须能向你提问确认**，否则 HITL 在 chat 场景整条断掉） | `mcp` |
| `work` | `ask` / `agents` / 业务 MCP | `read,ls,grep,find,mcp` |
| `outbound` | `work` 的全部 + `voice` | `work` 的全部 |

### 工作权限（permission，v1.8.3 / 三档自 v1.8.5）

`POST /agent/stream` body 增加 `permission: "read" | "write" | "full"`（省略 = `"read"`）；未知值 **422**；
`GET /agent/{sid}/state` 与 `GET /sessions` 每条都返回 `permission`；**与会话模式一样，会话建立后不可改**（中途改 → **409 `permission is fixed for this session; start a new session to switch`**）。

| permission | 额外挂载 | 说明 |
|---|---|---|
| `read`（仅可查看，v1.8.7） | MCP 服务器 `fs`（**只有 4 个只读工具**：`fs_read` / `fs_ls` / `fs_grep` / `fs_find`；`FS_ALLOW_WRITE=0`） | 工具面只有 `mcp`；**不提供任何写能力**。读也受 workspace 约束（越界同样申请） |
| `write`（工作区内修改） | 上面 `fs` + 写工具 `fs_write` / `fs_edit`（`FS_ALLOW_WRITE=1`） | 写/读/列/搜**只允许 workspace（工作目录）之内**：绝对路径出界、`..`、符号链接逃逸一律拒绝 |
| `full`（完全权限，v1.8.5） | 上面 `fs` **再加** MCP 服务器 `shell`（工具 `shell_run`） | 可执行命令。Windows → PowerShell，POSIX → bash；`cwd` 默认 workspace 且必须落在其内；**白名单前缀自动放行，其余每条都要人确认** |

**`chat` + `write`/`full` → 422**（`chat mode does not support write|full permission; use mode=work`）。

**为什么不用 SDK 自带的 `read`/`ls`/`grep`/`find`/`write`/`edit`/`bash`**：实测（2026-12）SDK 对 `write/edit/read` **完全不做 cwd 约束**——把文件写到 `%TEMP%`、改 `%TEMP%` 下的文件、读 `C:\Windows\win.ini` 全部成功且零报错；SDK 的 `bash` 走 Git bash，而本机沙箱里 Git bash 起不来（`couldn't create signal pipe, Win32 error 5`）。所以**读、写、执行全部**由我们自己的 `fs` / `shell` 服务器实现，SDK 的内建文件/命令工具一律不进工具面（v1.8.7 起）。

#### `fs` 服务器的只读工具（v1.8.7）

| 工具 | 参数 | 返回 |
|---|---|---|
| `fs_read` | `{path, offset?: int(行), limit?: int(行)}` | `{ok, path, content, lines, truncated}`；>1MB → `fs_too_large`（不截断）；二进制/非 UTF-8 → `fs_binary` |
| `fs_ls` | `{path?}` | `{ok, path, entries:[{name, is_dir, size?}]}`（≤500 条）；非目录 → `fs_not_a_directory` |
| `fs_grep` | `{pattern, path?, glob?, max_results?}` | `{ok, matches:[{path,line,text}], truncated}`；默认 200 条（上限 1000）；非法正则 → `fs_bad_args` |
| `fs_find` | `{name_glob, path?, max_results?}` | `{ok, matches:[...], truncated}`；深度上限 8、访问 ≤20000 文件 |

- **越界规则与写完全一致**（同一 `resolve_target` + 同一 grant 流程）：根内直接成功、不弹问题；根外先查 `GET /internal/grants`，未命中 → `POST /internal/questions`（`grant` 字段同写），「允许」→ 执行并记本会话，「拒绝」/超时/无通道 → `fs_outside_root`；
- `FS_ALLOW_WRITE`（由 `mcp_config` 按 permission 注入）缺失/`0` 时 `tools/list` 只有这 4 个，且**硬调 `fs_write`/`fs_edit` 也会被拒**（双保险，不只靠清单）。

#### SDK `cwd` 与 workspace 的关系（v1.8.7 修）

SDK 在 `Session.create(cwd=…)` 时读 `<cwd>/.mcp.json` 快照（sdk-notes §24）。**所以 SDK 的 `cwd` 固定为 `.mcp.json` 所在目录（仓库根 / `MCP_CONFIG_PATH` 的父目录），不是会话的 workspace**。
曾经把 `cwd` 设成 workspace 时：那个目录里没有 `.mcp.json` → `session.tools() == []` → **整个会话一个工具都没有**（读工具现在全走 `fs`）。"工作目录"的语义由 `fs` 的 `FS_WRITE_ROOT` / `shell` 的 `SHELL_ROOT`（按 workspace 渲染）承担。

#### `shell` 服务器（v1.8.5）

- 工具 **`shell_run {command, timeout_ms?（默认 30000，上限 300000）, cwd?（默认仓库根）}`**；
- 平台：`os.name == "nt"` → `powershell -NoProfile -NonInteractive -Command <command>`；否则 `/bin/bash -lc <command>`；`SHELL_BIN` 可覆盖；
- 返回（成功）：`{"ok":true,"command","cwd","exit_code","timed_out","duration_ms","auto_approved","stdout","stderr"}`；stdout/stderr 各截 **32 KB**（带 `…[truncated N bytes]` 标记）；超时**杀进程树**且 `timed_out=true`、`exit_code=null`；
- **白名单**：`SHELL_ALLOW_PREFIXES`（逗号分隔；**显式留空 = 一个都不放行**）。默认约 20 条只读命令（`ls,cat,pwd,echo,git status,pytest,python -m pytest,Get-ChildItem,Get-Content,…`）；
  - 命中前缀 **且** 命令不含 shell 元字符（`; | & > < \`` `$(` 换行）才自动放行；
  - 前缀必须落在**词边界**（`ls` 不放行 `lsof`）；
  - **`python <script>` / `python -c` 不在白名单**（等于任意代码执行且不含元字符），一律走确认；
- **人工确认（HITL）**：非白名单命令 → 子进程 `POST /internal/questions`（与 ask 同一条通道）：`header="执行命令？"`、`options=[{"label":"允许一次"},{"label":"拒绝"}]`、`allow_custom=false`；
  - 答「允许一次」→ 执行；答「拒绝」/ 超时 / **未配置 `MCP_ASK_BACKEND_URL`** → `shell_denied`（fail closed，**未执行**）；
- 错误码：`shell_bad_args / shell_cwd_outside / shell_spawn_failed / shell_timeout / shell_denied`，全部 `isError:true` + `{"ok":false,"error":{"code","message"}}`；
- 超时阶梯：后端 question TTL 300s < shell 的 HTTP 等待 540s，加上命令上限 300s = 840s < `.mcp.json` 的 `requestTimeoutMs = 900s`。

> ⚠️ `full` **不做文件系统沙箱**：白名单里的 `pytest` / `git branch` 仍会执行仓库内可恢复的破坏性动作（`git branch -D`、pytest 会 import 仓库代码）。要更严就缩 `SHELL_ALLOW_PREFIXES`。

### 工作目录（workspace，v1.8.6）

- `POST /agent/stream` body 新增 `workspace: str | null`（**绝对路径**；省略 = 仓库根）；校验：非绝对 → 422 `must be an absolute path`；不存在 → 422 `does not exist`；是文件 → 422 `not a directory`；归一化 `Path(...).resolve()`；
- **会话内固定**：同会话换 workspace → **409 `workspace is fixed for this session; start a new session to switch`**（判定顺序 mode → permission → workspace）；
- `GET /agent/{sid}/state` 与 `GET /sessions` 每行返回 `workspace`；旧行缺字段 → 仓库根；
- 后端接线：`Session.create(cwd=workspace)`；`fs` 的 `FS_WRITE_ROOT` = workspace；`shell` 的 `SHELL_ROOT` = workspace（cwd 默认取它，cwd 参数必须解析在其内）。

#### 目录外访问：申请权限（所有档位可申请 · 本会话记住）

- **默认只能碰 workspace 内**。越界写（`fs_write` / `fs_edit`）或 shell 的 `cwd` 出界时：
  1. 先 `GET /internal/grants`（loopback，按**当前活跃 turn** 的会话返回 `{"grants": [...]}`；无活跃 turn → 409 `no active turn`；≥2 个活跃会话 → 空列表 + warning，不猜）；
  2. 命中已授权路径（`is_relative_to`）→ 直接放行；
  3. 未命中 → `POST /internal/questions`，`header="访问工作目录外的路径？"`、`options=[{"label":"允许"},{"label":"拒绝"}]`、`allow_custom=false`，并带
     `grant: {"kind":"outside_path","path":"<目标路径>"}`；
  4. 答「允许」→ 后端把该 `path` 记进**该会话**的 grants（内存，会话关闭即失效，`_on_session_closed` 里 pop）；「拒绝」/ 超时 / 无确认通道 → `fs_outside_root`（message 写明「未获授权」，**不得**换写法重试同一路径）；
- **授权粒度 = 被请求的那个路径**（最小权限）：同一目标再写直接放行，换目标再问；
- **能力按当前 permission 档**：`read` 档没有 `fs`/`shell`（天然只读）；`write` 可批读写；`full` 可批读写 + 执行；

#### GET /fs/browse?path=<abs|空> -> 200

```json
{"path":"C:\\…\\super agent","parent":"C:\\…","entries":[{"name":"backend","path":"C:\\…\\backend","is_dir":true}]}
```
- **只列目录**（不列文件内容）；空 `path` → Windows 盘符列表 / POSIX `/`；相对路径 422；不存在或是文件 404；列不动 403；**不受 workspace 限制**（它是"选目录"用的，必须能到处看）。
- ⚠️ 该端点没有额外鉴权（依赖本机回环）；把后端暴露到非回环之前必须先收口。

> ⚠️ **已知限制（v1.8.7 更新）**：
> - **读也已经管起来了**：SDK 自带 `read / ls / grep / find` 已从工具面摘掉（`WORK_TOOLS = ("mcp",)`），模型改用 `fs_read / fs_ls / fs_grep / fs_find`，与写同一把尺子（workspace + grant 申请）。
> - **仍未受约束的只有子智能体**：`backend/app/agents.py` 的子会话用 SDK 内建 `read/ls/grep/find`（不给它们 `mcp`——否则 `agents` server 可达，"递归构造上不可能"失效）。所以子智能体读得到 workspace 之外的文件。
> - `/messages` 读历史 transcript 的 `_spawn_session` 仍用 `settings.cwd`（不改历史行为）。
> - `.mcp.json` 是"最后一台会话赢了"的共享快照（`Session.create` 的快照仍由 create 锁保护，不会挂错 server）。
> - 真实 SDK 的 `cwd` 必须指向 `.mcp.json` 所在目录（见上一节"SDK `cwd` 与 workspace 的关系"）——否则会话一个工具都没有。

### ComfyUI 生图 / 视频（v1.8.8）

MCP 服务器 **`comfy`**（挂在 **work / outbound 的三档 permission 都挂**，`chat` 不挂）。后端地址与凭据来自后端环境：`COMFYUI_BASE_URL`、`COMFYUI_API_KEY`（**不要写进仓库**；`mcp_config` 渲染时注入，key 为空就不写这个键）。

| 工具 | 作用 |
|---|---|
| `comfy_status` | 探活：`{ok, reachable, version, vram_free_gb?, queue_running, queue_pending}`；不可达 → `comfy_unreachable` / `comfy_http_error` |
| `comfy_generate_image {prompt, negative?, width?, height?, steps?, seed?, wait_seconds?}` | Z-Image Turbo（默认 1344×768、8 步）；`width/height` 必须是 **16 的倍数**否则 `comfy_bad_args`；**`wait_seconds` 默认 180**（到点没出结果就返回 `status` + `job_id`） |
| `comfy_generate_video {kind:"i2v"\|"r2v", prompt, image_path, tier?, length?, seed?, wait_seconds?}` | `i2v` 只支持 `balanced`（H3 fl2va + 8 步 LoRA）；`r2v` 支持 `fast`（4 步 LoRA，默认）/ `quality`（20 步，实测约 21 分钟）；`image_path` 必须是 workspace 内图片（先 `POST /upload/image`）；**`wait_seconds` 默认 0**（提交即返回 `job_id`） |
| `comfy_job {job_id}` | 查状态：`queued / running / done / error`；`done` 时把产物下载到 `<workspace>/comfy_out/` 并返回 `{path, url:"/media/{sid}/comfy_out/…", kind}` |
| `comfy_cancel {job_id}` | `POST /interrupt` + `/queue` 删除；如实区分 `interrupt_sent/delete_sent` 与 `cancelled/still_queued`（这两个 API 是异步生效的） |

- **`job_id` 就是 ComfyUI 的 `prompt_id`**；状态真源是 ComfyUI 的 `/history` 与 `/queue`（MCP 子进程重启后仍可按 id 查到）；
- **`length` 约束**：H3 图的 `lengthGrid = [17, 5]` → 合法帧数 `17k + 5`（`124 = 17×7+5` ≈ 5s@24fps）；非网格值**向上吸附**；超过 `maxDurationFrames = 310`（吸附后上限 294）→ `comfy_bad_args`；
- 错误码：`comfy_unreachable / comfy_http_error / comfy_bad_args / comfy_outside_root / comfy_not_found / comfy_graph_rejected / comfy_job_failed / comfy_io_error`（全部 `isError:true` + `{"ok":false,"error":{code,message}}`）；
- **权重名以 `/object_info` 为准**（zimage：`z_image_turbo_bf16` + `qwen_3_4b`(type=lumina2) + `ae`；i2v balanced：`minimax_h3_fl2va_pruned_int8_convrot` + LoRA `minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16` + CLIP `qwen3vl_32b_minimax_h3_nvfp4_awq` + VAE `minimax_h3_video_vae_int8_convrot` + audio `minimax_h3_audio_vae_fp32`；r2v：`minimax_h3_ref2va_pruned_int8_convrot`，fast 加 LoRA `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16`）；
- 三个 graph 的来源写在 `backend/mcp/comfy_workflows/README.md`（zimage 来自交接文档 §5.1；h3 三张改编自 DSH `dsh-short-video-studio` 的 manifest，并替换了服务器上没有的 VAE/LoRA 文件名、删掉了服务器没装的 `OpenH3SaveRefinedLatent` 节点）。

#### GET /media/{session_id}/{path:path} -> 200

- **只服务该会话 workspace 下 `comfy_out/` 里的文件**：`(workspace / path).resolve()` 必须 `is_relative_to(workspace / "comfy_out")`；越界（`..`、绝对路径、符号链接逃逸）→ **403**；session 不存在 → **404**；目录 → **404**（不列目录）；未知扩展名 → 404；
- `Content-Type` 按扩展名（png/jpg/webp/gif/mp4/webm）；`FileResponse` 原生支持 **Range**（视频拖动 → **206**）；
- 前端在 5175 走 vite 代理 `/media`（**新增的代理前缀要同步进 `vite.config.ts`**）。

### 外呼授权令牌（HMAC，无共享状态）

#### POST /agent/{session_id}/voice/approval -> 200

body `{"to":"+8613800000000","brief":{"goal":"…","items":["…"],"when":"2026-11-24T18:00+08:00"}}` →

```json
{"token":"v1.<payload_b64>.<sig_b64>","expires_at":1795450000,"to":"+8613800000000","brief_hash":"sha256:…"}
```

- **只有用户点了"拨"之后前端才调用**；backend 用 `VOICE_APPROVAL_SECRET` 对 `{to, brief_hash, exp, nonce}` 做 HMAC-SHA256；
- 有效期 **120 秒**、**一次性**（插件侧记住已用 nonce）；
- `mode != "outbound"` → **409 `{"detail":"voice is not enabled in this mode"}`**；
- 未配置 `VOICE_APPROVAL_SECRET`（或 `VOICE_ENABLED=0`）→ **409 `{"detail":"voice is disabled"}`**；
- 号码不在 `VOICE_ALLOWED_NUMBERS` 白名单 → **403**。

- 插件侧 `initiate_call` 必须校验：签名、`exp`、`to` 与实拨号码一致、nonce 未用过；任一失败 → 结构化错误，**不许拨号**。

### 通话事件（SSE，新增三类）

```json
{"event":"call_start","data":{"call_id":"c-1a2b","to":"+861380…","mode":"outbound","brief_hash":"sha256:…"}}
{"event":"call_turn","data":{"call_id":"c-1a2b","role":"assistant|merchant","text":"…","at_ms":1200,
  "audio_path":".evidence/call/c-1a2b/play_01.wav","tts_latency_ms":4800}}
{"event":"call_end","data":{"call_id":"c-1a2b","outcome":"completed|hung_up|timeout|error",
  "duration_ms":46120,"transcript_path":".evidence/call/c-1a2b.jsonl","result":{"ordered":true,"notes":"…"}}}
```

- 前端把 `call_turn` 渲染成**普通对话气泡**（`merchant` 标"对方"），`call_end` 渲染成结果卡；音频由后端只读端点提供（见 §3.9.4）；
- **会话归属（v1.8.1）**：通话事件必须落到"发起这次外呼的那个会话"。归属来自授权令牌新增的 `sid`（= 会话 id）；插件上报时带 `session_id`，后端据此写进该会话的 SSE 流——**不允许广播给所有会话**。
- **上报通道（v1.8.1）**：语音插件是独立子进程，事件经 `POST /internal/call-events`（**loopback-only**）回传；该端点**只接受白名单字段**（`session_id / call_id / event / role / text / at_ms / audio_path / outcome / duration_ms / transcript_path`），**额外字段（音频字节、密钥、query）一律 422 且不回显其值**（与 `/internal/search-events` 同一套手写校验，不依赖框架默认 422）。
- **令牌 payload 扩展**：`{to, brief_hash, exp, nonce, sid}`。签发侧 `app/voice_approval.py` 与校验侧 `plugins/voice/approval.py` 同步；旧令牌（无 `sid`）仍可验签，但插件**不得**在缺 `sid` 时上报事件（只写本地 JSONL 并返回 warning）。
- 音频字节 **不走 MCP、不走 SSE**，只传路径。

### 音频只读端点

`GET /voice/audio/{call_id}/{name}` → 返回 `.evidence/call/` 下对应文件（`audio/mpeg` 或 `audio/wav`）；
路径必须做白名单校验（只允许 `YYYYMMDD-HHMMSS_<safe>.mp3|wav` 这类文件名，**拒绝任何 `..` 或路径分隔符**），否则路径穿越。

## 4. 前端消费约定

- 用 `fetch` + `response.body.getReader()` + `TextDecoder` 手写解析，**不使用 EventSource**（需要 POST）。
- 按 `/\r\n\r\n|\n\n/` 切分事件块（两种行尾都兼容），允许跨 chunk 边界残留（缓冲区拼接）。
- 解析 `event:` 与 `data:` 行；未知 event 名忽略。
- 用 `AbortController` 实现本地取消，**同时**调用 `POST /agent/{id}/abort` 通知后端。
- 状态机：`idle → streaming → done | error`，取消时 `streaming → cancelled → idle`。

## 5. 后端映射规则（SDK → SSE）

以 super-agent-sdk 0.0.39 为准（`super_sdk`，事件对象支持 `event.type` 与 `event["key"]`）：

- `message_update` + `assistantMessageEvent.type == "text_delta"` → `delta`（取 `assistantMessageEvent["delta"]`）
- `assistantMessageEvent.type` 含 thinking/reasoning 语义 → `reasoning`
- `tool_execution_start`（或等价 `tool_execution_update` 首次出现）→ `tool_start`
- `tool_execution_end` → `tool_end`
- `agent_settled` → `done(stop_reason="settled")` 并结束流
- `compaction_start` / `compaction_end` → `compaction`（`phase` 分别为 `start` / `end`；`compaction_end` 的 `contextTokens`/`contextWindow` 映射到 `context_tokens`/`context_window`）
- 未识别事件 → 记录 debug 日志后忽略，**不得中断流**
- SDK 抛 `SuperError` → `error(code="sdk_error")`

> 上述 SDK 事件名以 0.0.39 README 为依据（`message_update`/`text_delta`/`agent_settled` 已确认）；
> 工具事件名需在实现时用真实运行/源码核对，发现不一致**以后端实际探明为准并在此处更新**。

## 6. 运行

- 后端：`uvicorn app.main:app --reload --port 8000`（工作目录 `backend/`）
- 前端：`npm run dev`（工作目录 `frontend/`，端口 5173）