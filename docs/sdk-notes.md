# super-agent-sdk 0.0.39 实测笔记（后端 sdk_bridge 的依据）

> 所有内容均为**真实运行观测**，不是从 README 推测。唯一证据来源是本仓库里的
> `scripts/sdk_event_probe.py`（内部用 `super_sdk.Session` 起真实会话），运行输出保存在
> `backend/.evidence/` 下。环境：Windows / Python 3.14.6 / super-agent-sdk 0.0.39 / 无任何 LLM key。

复现命令（工作目录 = 仓库根）：

```powershell
$env:PYTHONIOENCODING='utf-8'
python scripts/sdk_event_probe.py --provider own                    # 本进程 mock 服务 + 真实 SDK
python scripts/sdk_event_probe.py --provider sdk                    # SDK 自带的 MockProvider + 真实 SDK
python scripts/sdk_event_probe.py --provider own --abort-after 0.08  # 中断行为
```

---

## 1. models.json 的字段结构（已探明）

0.0.39 的原生扩展里有一个未在 `__init__.py` 导出的 `super_sdk._super.MockProvider`
（docstring：*Start the scripted offline provider used by the tests and the demo. 
`directory` receives a `models.json` naming the provider.*）。`await start(directory, script)` 后
返回对象，其 `catalog_path` 就是生成的 `models.json` —— 这是文件结构的权威样本：

```json
{
  "providers": {
    "mock": {
      "name": "Mock",
      "baseUrl": "http://127.0.0.1:51915/v1",
      "api": "openai-completions",
      "apiKey": "mock-key",
      "compat": {
        "supportsUsageInStreaming": true,   // 实测可开，见 §10
        "supportsDeveloperRole": false,
        "supportsReasoningEffort": false
      },
      "models": [
        { "id": "mock-1", "name": "Mock Model", "contextWindow": 128000, "maxTokens": 4096 }
      ]
    }
  }
}
```

- 顶层键 `providers`（对象，键 = provider 名，与 `Session.create(provider=...)` 对应）。
- provider 内：`name` / `baseUrl`（OpenAI 兼容基址，含 `/v1`）/ `api`（本次用 `openai-completions`）/
  `apiKey` / `compat`（流式能力开关）/ `models`（数组，元素含 `id` `name` `contextWindow` `maxTokens`）。
- `Session.create(models_file=<models.json 完整路径>, provider="mock", model="mock-1", api_key="mock-key")`
  即可把 SDK 指向任意本地 OpenAI 兼容服务。`backend/app/mock_llm.py` 就是按上述结构生成
  `models.json` 并起本地服务的；证据是 `backend/.evidence/sdk_probe_own.txt` 开头那段
  “models.json written by our mock server”。
- `MockProvider.start` 的 script 形状：`[[{"text": "..."}, {"toolCall": {"id","name","arguments"}}], [ ... ]]`
  —— 最外层是 turn 列表，每个 turn 是 piece 列表。三条实测报错印证了这个层次：
  `the script must be a list of turns` / `each turn must be a list of pieces` /
  `each piece must have a 'text' or 'toolCall' key`。

## 2. 实测到的 SDK 事件类型清单

一次正常回合（文本 + 一次 read 工具调用 + 收尾）的事件类型与次数：

```
{ "agent_start": 1, "turn_start": 2, "message_start": 3, "message_update": 25,
  "tool_execution_start": 1, "tool_execution_end": 1, "message_end": 3,
  "turn_end": 2, "agent_end": 1, "agent_settled": 1, "queue_update": 3 }
```

证据：`backend/.evidence/sdk_probe_own.txt` 的 `event type inventory:` 段。

`message_update` 的 payload 是 `{"assistantMessageEvent": {...}}`，实测子类型：

```
{ "text_start": 2, "text_delta": 18, "text_end": 2,
  "toolcall_start": 1, "toolcall_delta": 1, "toolcall_end": 1 }
```

逐事件原始样例（同文件 `event stream (one compact JSON line per event):` 段，已按 UTF-8 原样转录）：

```
{"type": "message_update", "data": {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "（mock）"}}}
{"type": "message_update", "data": {"type": "message_update", "assistantMessageEvent": {"type": "toolcall_start", "contentIndex": 1, "id": "call_mock_1", "toolName": "read"}}}
{"type": "message_update", "data": {"type": "message_update", "assistantMessageEvent": {"type": "toolcall_delta", "contentIndex": 1, "delta": "{\"path\": \"docs/sse-contract.md\"}"}}}
{"type": "message_update", "data": {"type": "message_update", "assistantMessageEvent": {"type": "toolcall_end", "contentIndex": 1, "toolCall": {"id": "call_mock_1", "name": "read", "arguments": {"path": "docs/sse-contract.md"}}}}}
{"type": "tool_execution_start", "data": {"type": "tool_execution_start", "toolCallId": "call_mock_1", "toolName": "read", "args": {"path": "docs/sse-contract.md"}}}
{"type": "tool_execution_end", "data": {"type": "tool_execution_end", "toolCallId": "call_mock_1", "toolName": "read", "result": {"content": [{"type": "text", "text": "# SSE 契约（冻结，前后端共同遵守）..."}], "details": null}, "isError": false}}
{"type": "agent_settled", "data": {"type": "agent_settled"}}
```

要点：

- 工具事件名就是契约 §5 猜的 `tool_execution_start` / `tool_execution_end`；
  `tool_execution_update` 在本次实测中从未出现，不需要它兜底。
- `tool_start` 的 id 来自 `toolCallId`，名字来自 `toolName`，参数来自 `args`（已经是 dict）。
- `tool_end` 的错误标志是驼峰 `isError`；结果正文在 `result.content[*].text`（text block 数组），
  `result.details` 可能为 `null`。`sdk_bridge._preview()` 拼接这些 text block 后截前 500 字符。
- 终态判据用 `agent_settled`：每回合结束都会发一次。
- `queue_update` / `agent_start` / `agent_end` / `turn_start` / `turn_end` / `message_start` /
  `message_end` / `event_lag` 都是**未映射**事件，后端记 debug 后丢弃（不中断流）。

## 3. 中断（abort）的真实行为

在 0.08s 时 `await session.execute({"type": "abort"})`（慢速 mock）后观测到的完整序列：

```
agent_start, turn_start, message_start,
message_update × 8  (text_start + text_delta × 7),
message_end        (text = "（mock）收到请求：读取 docs/sse-contract.md 看看契约。我先"),
turn_end, agent_end, agent_settled
```

证据：`backend/.evidence/sdk_probe_abort.txt`。
结论：**中断不抛异常，也不会阻止 `agent_settled` 到达**，只是把这一轮消息截断。
所以后端不能靠事件本身判断“是否被中断”，必须自己记 `abort_requested`，并在
`agent_settled → done` 时把 `stop_reason` 改写成 `aborted`（实现见 `backend/app/main.py`
的 `Runtime.event_stream` 与 `POST /agent/{sid}/abort`）。

## 4. 0.0.39 的两个坑（已规避）

1. `session.prompt_detached(text)` 在纯 asyncio 事件循环里直接 panic：

   ```
   thread '<unnamed>' panicked at .../super-sdk/src/session.rs:514:9:
   there is no reactor running, must be called from the context of a Tokio 1.x runtime
   pyo3_runtime.PanicException
   ```

   因此后端**不用** `prompt_detached`，改为 `asyncio.create_task(session.prompt(text))` 并发跑回合，
   事件流用 `session.events()` 单独消费（与 README Quick start 的写法一致）。
2. 后端统一用异步逃生舱 `await session.execute({"type": "abort"})` 而不是同步的 `session.abort()`，
   实测正常（见 §3）。

## 5. 与契约 §5 的差异 / 补充

| 契约 §5 写的 | 实测 | 后端处理 |
|---|---|---|
| `message_update` + `text_delta` → `delta` | 一致（取 `assistantMessageEvent.delta`） | 原样映射 |
| thinking / reasoning 语义 → `reasoning` | **未观测到**：本地 mock provider 没有推理通道，本轮 0 次 thinking 事件 | 按子类型名含 `thinking`/`reasoning` 映射；代码就绪但属**未真实验证**分支 |
| `tool_execution_start`（或 `tool_execution_update` 首次出现）→ `tool_start` | `tool_execution_start` 存在，`tool_execution_update` 从未出现 | 只映射 `_start` / `_end` |
| `tool_execution_end` → `tool_end` | 一致 | preview 取 `result.content[*].text` 前 500 字符 |
| `agent_settled` → `done(settled)` | 一致 | 被中断时改写为 `aborted` |
| 未识别事件记 debug 后忽略 | 一致 | `map_event` 整体 try/except，异常也不会冒泡 |
| `SuperError` → `error(code="sdk_error")` | 事件泵 / 回合任务上的 `except Exception` 落到同一出口 | 见 `Runtime.event_stream` 的 `("error", exc)` 分支 |

契约未写明、实现里定义的细节：

- **会话创建失败**（`Session.create` 抛错）发生在 SSE 开始之前，后端返回
  `503 {"detail":"session_init_failed: ..."}`（JSON，不是 SSE）。
- **`GET /agent/{sid}/state`** 返回 SDK `SessionState` 字段展开，外加 `session_id` 与 `busy`
  （`busy=true` 表示该会话正在流式中，此时再 POST 会得 409）。
  `busy` 由 `SessionEntry.lock.locked()` 得出，不是 SDK 的 `is_streaming`（后者在回合收尾后仍是异步的）。

## 6. 传输层注意（对前端有影响）

`sse_starlette.EventSourceResponse` 的 `DEFAULT_SEPARATOR` 是 `"\r\n"`。后端显式传了 `sep="\n"`
（`backend/app/main.py`），因此帧严格是 `event: X\ndata: {...}\n\n`，全 LF、无 CR。
`scripts/verify_e2e.py` 里有硬断言 `b"\r\n" not in raw` 守着这条（PASS 见
`backend/.evidence/verify_mock.txt`）。前端仍建议做一次 `\r\n → \n` 归一化以防回归。

## 7. 已知未验证项

- `AGENT_MODE=real`（真实 provider + key）代码路径与 mock 完全一致（只有 `Session.create` 参数不同），
  但本环境没有任何 LLM 凭证，**real 模式未做真实联网验证**。
- `reasoning` 事件分支未在真实运行中出现过（见 §5）。
- 多会话并发上限、大 payload 下的 `event_lag` 行为未测。

---

## 8. real 模式实测：本地 vLLM（零 API key）

这是本工程第一次用**真实模型 + 真实工具调用**跑通全链路，补上了 §7 里 "real 未验证" 的缺口（云端 provider 仍未验证）。

环境事实（探针命令：`curl.exe http://<host>/v1/models` 等）：

| 服务 | 地址 | 协议 | 结论 |
|---|---|---|---|
| vLLM 0.29.0（`qwen3.8-27b`，`max_model_len=262144`，system_fingerprint `vllm-0.29.0-tp2`） | `http://10.138.50.151:8000/v1` | OpenAI 兼容 | ✅ 流式、`tools`/`tool_choice=auto` 函数调用均可用 |
| Ollama 风格服务（`qwen3.8-27b`、`bge-m3`） | `http://10.138.50.151:11434/api` | Ollama 原生 | ⚠️ `/api/tags` 200，但 **`/v1/models` → 404**（未挂 OpenAI 兼容层），SDK 无法直连 |

接入方式（不改一行业务代码，只加一个目录文件 + 环境变量）：

```json
// backend/models.local.json
{"providers":{"local":{"name":"Local vLLM","baseUrl":"http://10.138.50.151:8000/v1",
 "api":"openai-completions","apiKey":"local-no-key",
 "compat":{"supportsUsageInStreaming":true,"supportsDeveloperRole":false,"supportsReasoningEffort":false},
 "models":[{"id":"qwen3.8-27b","name":"Qwen3.8 27B (vLLM)","contextWindow":262144,"maxTokens":8192}]}}}
```

`Session.create(models_file=..., provider="local", model="qwen3.8-27b", api_key="local-no-key", tools=["read","ls"])`；
后端对应 `AGENT_MODE=real` + `AGENT_MODELS_FILE`（`main.py` 在 real 分支同样透传 `models_file`，见 `main.py:94`）。

一次真实回合的事件清单（`_probe_sdk_local.py` 探针，任务「列出文件 + 读契约第一行」）：

```
{"agent_start":1,"turn_start":2,"message_start":4,"message_update":41,
 "tool_execution_start":2,"tool_execution_end":2,"message_end":4,
 "turn_end":2,"queue_update":3,"agent_end":1,"agent_settled":1}
```

真实工具调用样例：

```
["start","ls",{}]
["start","read",{"path":"docs/sse-contract.md","limit":1}]
["end","read",false,"# SSE 契约（冻结，前后端共同遵守）\n\n[More lines remain. Use offset=2 to continue.]"]
["end","ls",false,".evidence/\nbackend/\ndocs/\nfrontend/\nscripts/\n..."]
```

### 8.1 真实模型暴露出的一个契约漏洞（已修）

**并行工具调用时，`tool_end` 的顺序不保证与 `tool_start` 一致**（上面 `read` 的 end 先于 `ls` 的 end 到达）。
`scripts/verify_e2e.py` 原来用有序列表比较 `start_ids == end_ids`，在真实模型下必然假失败；已改成
「每个 `tool_end` 必须有对应 `tool_start`（无 orphan）+ 未中断时每个 `tool_start` 必须闭合」，
并写进 `docs/sse-contract.md` §3 规则 4。前端本来就按 `id` 配对（`AgentPlayground.vue` 用 `find`），不受影响。

### 8.2 真实模式下的验收

```
python scripts/verify_e2e.py --mode real   -> ALL CHECKS PASSED (exit 0)
curl.exe http://127.0.0.1:8000/health      -> {"ok":true,"sdk_version":"0.0.39","provider":"local"}
```

浏览器全栈（真实后端 + 真实前端 + 本地 27B）：`ls` 与 `read` 两张工具卡均 `done`，含真实 args 与结果预览，
回答内容正确复述目录列表与契约标题。证据：`.evidence/ui-local-model.png`。

### 8.3 真实模型的节奏参数（已写进 `.env`）

- 首 token 延迟约 8s，单轮「两工具 + 收尾」约 36–40s → `TURN_TIMEOUT_SECONDS` 必须放宽（当前 300）。
- `verify_e2e.py --mode real` 现在默认 `--expect-tools auto`：mock/fake 要求出现工具事件，real 不强制（真模型可能直接作答）。
- 仍未观测到 `reasoning` 事件：vLLM 的 `qwen3.8-27b` 未开推理通道输出，映射分支依旧属未验证代码。
---

## 9. 插话（steering）实测：机制确定，效果看模型

这一节是为回答「这套东西跟普通 agent 应用有什么区别」而补的实测，三条结论分开说，不要混为一谈。

### 9.1 机制：完全确定可用（已全栈验证）

- `session.steer(text)` 在**回合进行中**调用即入队；SDK 通过 `queue_update` 事件推送**队列快照**（`steering` / `followUp` 两个数组）。
- 后端把 `queue_update` 映射成契约 `queue` 事件；前端渲染成"插话队列 · N"的胶囊。真实浏览器里已看到胶囊出现与消失。
- 队列是**一条一条被消费**的（默认 `steering_mode=one-at-a-time`）：实测快照依次为 `[]` → `["A"]` → `["A","B"]` → `["A","B","C"]` → `["B","C"]` → `["C"]` → `[]`。
- 新增端点 `POST /agent/{sid}/steer`；会话不存在 404，当前无回合在跑 409 `session idle`，受理 200。三种情况都有 pytest 覆盖（`tests/test_steer.py`）。

### 9.2 效果：模型是否照做，不确定

同一套代码、同一个本地 `qwen3.8-27b`，三次尝试：

| 尝试 | 任务 | 插话 | 结果 |
|---|---|---|---|
| 1 | 读 3 个 md 并复述章节 | 5s/10s/16s 各一条（各带一个 MARK 标记） | ✅ 最终答案里 MARK-A/B/C **全部出现**，三条要求都执行了 |
| 2 | 读 4 个源文件全文 | 6s/14s 各一条 | ⚠️ 队列被正常消费（快照被清空），但答案里**没有** MARK |
| 3 | 读 3 个 md（浏览器全栈） | 6s 一条 | ⚠️ 同上：队列消费干净，模型没照做 |

结论：**插话的投递、入队、消费是确定的；"模型把这条补充要求当回事"取决于模型与上下文长度**。27B 本地模型在长上下文里的指令跟随会衰减，这是模型能力问题，不是管道问题——换成强模型（Claude/GPT 级别）命中率会不一样，可以自己验证。

### 9.3 一个真实的语义陷阱（已在前端兜底）

**回合结束时队列里还剩的插话会被直接丢弃**，不会自动变成下一轮。所以前端在 `done` 之后如果发现队列非空，会显示「本轮已结束，但上面 N 条插话没有被执行」并给一个「作为新回合发送」按钮，而不是假装它们生效了。

### 9.4 可靠演示配方（想稳定看到效果就用这个）

1. 任务选**中等长度**（2–3 次工具调用，别超过 4 个文件全文）；
2. 在**第一个工具调用之后**就插话，不要等到收尾；
3. 一次给**多条**插话（模型在下一轮的注意力更容易被多条短指令命中）；
4. 插话内容写成**可机械检查的产物**（例如"最后单独一行写 MARK-A"），便于一眼确认是否生效。
---

## 10. 本地 vLLM 的真实参数与 Token 计量（原先"tokens 恒为 0"的结论已作废）

### 10.1 真实模型与参数（`/v1/models` 原样）

```json
[{"id":"qwen3.8-27b","object":"model","owned_by":"vllm","root":"/home/user/.local/share/qwen38-vllm/model","max_model_len":262144},
 {"id":"qwen3.8:27b-q8_0","object":"model","owned_by":"vllm","max_model_len":262144}]
```

- 服务：vLLM 0.29.0，`system_fingerprint` = `vllm-0.29.0-tp2-9a5b95fc`（张量并行 2）。
- **两个 id 都可用**：实测用 `qwen3.8:27b-q8_0` 发请求返回 200，响应里 `model` 归一写成 `qwen3.8-27b`（同权重别名）。
- 上下文窗口以 `max_model_len=262144` 为准（256K），**不是** 1M、也不是 200K。目录 `backend/models.local.json` 里两个 id 都写了 `contextWindow: 262144`。

### 10.2 之前为什么 tokens 全是 0 —— 是我们把 compat 写保守了

初版目录里写了 `"supportsUsageInStreaming": false`，于是 SDK 不去要流式 usage，`session_stats()` 的 tokens/cost 全是 0。
实测这个 vLLM **支持** `stream_options.include_usage`（会额外发一个带 `usage` 的 chunk），把标志改成 `true` 后：

```
TOKENS: {"input": 5919, "output": 2, "cacheRead": 0, "cacheWrite": 0, "total": 5921}
CONTEXT: {"tokens": 5921, "contextWindow": 262144, "percent": 2}
```

结论：**真实 token 计量可用**，`contextUsage.percent` 也能算（上限就是 262144）。后续做「上下文压缩 + 用量面板」不需要再找计量来源，直接用 `session_stats()`。
注意 `cost` 仍是 0：vLLM 自带模型不像云端那样带单价，成本项对本地模型无意义。

### 10.3 `/models` 现在返回真实参数

后端在没有活跃会话时也直接读 SDK 实际使用的目录文件，不再只回三个字段：

```json
[{"id":"qwen3.8-27b","name":"Qwen3.8 27B (vLLM, 262144 ctx)","provider":"local",
  "baseUrl":"http://10.138.50.151:8000/v1","contextWindow":262144,"maxTokens":8192}, …]
```

前端顶栏据此显示 `qwen3.8-27b · 262,144 ctx`，不再有"这个应用到底跑的什么模型"的歧义。
### 10.4 模型的"自我认知"必须显式注入

不注入时，本地模型被问"你是什么模型"会按训练印象回答（实测出现过自称 Claude、声称窗口 1M / 200K 的情况），因为它看不到自己的部署参数。
修法：`Session.create(..., append_system_prompt=...)`（后端已通过 `AGENT_SYSTEM_PROMPT` 环境变量支持），把真实事实写进去：

```
AGENT_SYSTEM_PROMPT=运行时事实：你由内网本地 vLLM 服务提供，模型 id 是 qwen3.8-27b（别名 qwen3.8:27b-q8_0），
上下文窗口 262144 tokens（约 256K）。回答关于自身模型、上下文窗口、定价的问题时一律以此为准；
不要自称 Claude/GPT，也不要声称窗口是 1M 或 200K。
```

注入后实测回答："我是 Qwen3.8-27B（模型 ID `qwen3.8-27b`，别名 `qwen3.8:27b-q8_0`），由内网本地 vLLM 服务提供。上下文窗口为 262144 tokens（约 256K）。"

线索来源：模型在未注入时还提到过 `Codex-api（Anthropic SDK）` 技能文档——它的上下文里有 SDK 自带的技能清单，容易把"别人的模型参数"当成自己的。注入一句事实最省事。

---

## 11. 上下文压缩实测（super-agent-sdk 0.0.39 + 本地 vLLM）

本节回答一个问题：**这台机器上到底能不能真的把上下文压小？** 结论先说：压缩**管线**（事件、开关、返回值）全部可用，
但 **0.0.39 在当前 provider 下始终拒绝真正压缩**（`error="Nothing to compact"`），所以 `compacted=true` 在我试过的
所有场景里都拿不到。下面是原始证据，不是推测。

### 11.1 Python 侧 API（已核实签名）

| 调用 | 返回 | 说明 |
|---|---|---|
| `await session.compact(instructions: str\|None)` | `{"contextTokens": int, "contextWindow": int}` | 返回值是**压缩后的上下文占用**，压缩被跳过时原样回传压缩前的值 |
| `await session.session_stats()` | dict（驼峰） | 见 §11.2 实样 |
| `await session.set_auto_compaction(bool)` | `None` | 开关本身无返回；用 `(await session.state()).auto_compaction_enabled` 读回，默认 `True` |

`session_stats()` 的原样输出（`contextWindow` 是我在 `models.local.json` 里声明成 12000 的 demo provider）：

```json
{"sessionFile": null, "sessionId": "265feacb-…", "userMessages": 1, "assistantMessages": 4,
 "toolCalls": 3, "toolResults": 3, "totalMessages": 8,
 "tokens": {"input": 8193, "output": 2041, "cacheRead": 25600, "cacheWrite": 0,
            "cacheWrite1h": 0, "cacheReadAvailable": true, "total": 35834},
 "cost": 0.0,
 "contextUsage": {"tokens": 11510, "contextWindow": 12000, "percent": 95}}
```

- 属性名是**驼峰**（`contextUsage` / `cacheRead` / `contextTokens`），契约 §3.2 要的是下划线口径 →
  归一化统一放在 `backend/app/sessions.py` 的 `AgentSession.stats()` / `compact()` 里做，缺字段一律 0 / 0.0 / null，不抛 KeyError。
- `contextUsage.percent` 是 SDK 自己算的整数百分比（上例 95）；契约要求 1 位小数，后端用 `used/window*100` 重算并 `round(...,1)`。

### 11.2 事件：只有 `compaction_start` / `compaction_end`，且**不带压缩后的上下文数字**

直接读 SDK 原始事件（`scripts/compaction_sdk_probe.py`、`scripts/compaction_sdk_turns.py`）：

```
compaction_start Event({'type': 'compaction_start', 'auto': True})
compaction_end   Event({'type': 'compaction_end', 'summary': '', 'tokensBefore': 8351, 'error': 'Nothing to compact'})
```

要点：

1. `compaction_end` **没有** `contextTokens` / `contextWindow` 字段。`{"contextTokens","contextWindow"}` 是
   `compact()` 的**返回值**，不是事件字段 —— 这是我实测推翻契约 v1.2 假设的那一条，v1.2.1 已按实测改形。
2. 实际字段：`compaction_start{auto: bool}`（自动压缩 true、手动压缩 false）、
   `compaction_end{summary: str, tokensBefore: int, error: str}`（跳过时 `summary=""`、`error` 非空）。
3. 事件在**每回合收尾时**自动推一对 —— 实测每轮结束都出现 `start`+`end`，即使什么都没压缩
   （一次 64.6s 的回合里出现了 2 对，即两个工具阶段各一次）。

映射后的 SSE 帧（契约 v1.2.1 §3，实测取自 `scripts/compact_probe.py` 打出的真实 HTTP 帧）：

```
event: compaction
data: {"phase":"start","auto":true,"error":null,"tokens_before":null,"summary_chars":null}

event: compaction
data: {"phase":"end","auto":null,"error":"Nothing to compact","tokens_before":15932,"summary_chars":0}
```

| SDK 事件字段 | 契约 compaction 帧字段 | 缺失时 |
|---|---|---|
| `type=compaction_start` / `compaction_end` | `phase` = `"start"` / `"end"` | phase 不可用 → **丢弃该帧** |
| `auto`（只在 start 上有） | `auto` | `null` |
| `error` | `error` | `null`（空串也归一成 null） |
| `tokensBefore` | `tokens_before` | `null` |
| `summary` | `summary_chars` = len(summary) | `null`（空串是 0，不是 null） |

**压缩后的真实数字一律走 `GET /stats`**：事件里没有，别指望它带。

### 11.3 实测结论：**SDK 0.0.39 在本环境拒绝压缩**（不是"窗口太大"）

原先在 262144 窗口下（`local` provider）7k 上下文时 `compact()` 0.0s 直接返回、无任何操作，容易被读成"因为窗口太大"。
把小窗口 demo provider（声明 `contextWindow: 12000`）接上去后看到真相——**超了窗口也一样拒绝**：

| 场景（`local-demo-smallctx`，真实 vLLM） | contextUsage | 自动压缩事件 | `compaction_end` |
|---|---|---|---|
| 单轮 1 次 read | 9128 / 12000（76%） | 1 对 | `error="Nothing to compact"` |
| 单轮 3 次 read | 11510 / 12000（96%） | 1 对 | 同上 |
| 单轮 6 次 read（并行） | 26418 / 12000（220%） | 2 对 | 同上 |
| 4 轮 × 各 1 次 read | 21168 / 12000（176%） | 每轮 1 对 | 同上 |
| 1 轮 2 次 read（HTTP 全链路） | 23518 / 12000（196%） | 2 对 | 同上，`/compact` 回 `reason="Nothing to compact"` |
| 1 轮 2 次 read（HTTP 全链路，复跑） | 22894 / 12000（190.8%） | 2 对 | 同上 |

另一组独立复现（调度方在同一 provider 上跑的 8 轮 × 每轮一次 read）：context 从 **51% 长到 63%**，
每轮都推 `compaction_start`/`compaction_end`，`error` 全程 `"Nothing to compact"`；
其中「一轮 6 次 read」到 220% 同样不压缩。两条独立观测一致。

手动压缩也一样：`POST /compact`（或 `await session.compact(...)`）**0.0s 返回**，
返回 `{"contextTokens": 21168, "contextWindow": 12000}` —— 与压缩前的 `contextUsage.tokens` **完全相同**，
`contextUsage` 不降反升（只是本轮新增消息），`totalMessages` 也没有被汇总消息替换（16 → 16）。

**因此：本环境（0.0.39 + openai-completions + 本地 vLLM）下 `/compact` 只会返回 `compacted=false`**，
且同一次调用的 `reason` 恒为 `"Nothing to compact"`（后端从这次压缩窗口内的 `compaction_end.error` 取，见 §11.5）。
面板必须把 `reason` 显示给用户（"SDK 判定无可压缩内容"），不能只说"跳过了"，更不能假装成功。
`compacted=true` 这条分支在本环境**只有 fake 模式能造出来**（见 §11.5 最后一条），真实链路没有正样本。

### 11.4 可复现配方（想自己看这两个结论）

```powershell
cd backend
$env:AGENT_PROVIDER="local-demo-smallctx"; $env:AGENT_MODE="real"
python -m uvicorn app.main:app --port 8010

# 另一个终端（仓库根）：真实 HTTP 走 2–4 轮把上下文顶到 70%+，再 POST /compact
python scripts/compact_probe.py --base http://127.0.0.1:8010 --target-percent 70
# 想直接看 SDK 原始事件 payload（含 error / tokensBefore）：
python scripts/compaction_sdk_turns.py local-demo-smallctx
```

`local-demo-smallctx` 与 `local` **同一个 baseUrl、同一个模型、同一个 apiKey，只把 `contextWindow` 声明改成 12000**，
所以它测的是同一套真实 vLLM，只是让百分比变得可见（`percent` 会超过 100%）。真实窗口仍是 262144，
不要拿 12000 当模型的真实上限。

实测输出片段（`scripts/compact_probe.py`）：

```
turn 1: 64.6s events=1411 compaction=4 context={"used":22894,"window":12000,"percent":190.8}
POST /compact -> 200 in 0.0s
compact body: {"session_id":"s-4434a523",
               "before":{"used":22894,"window":12000,"percent":190.8},
               "after":{"used":22894,"window":12000,"percent":190.8},
               "compacted":false,"reason":"Nothing to compact"}
```

### 11.5 后端实现要点（v1.2.1 端点）

- `GET /agent/{sid}/stats`：只读，不要求空闲；`session_id` 用注册表里的 id（SDK 的 `sessionId` 是它自己的 uuid）。
  缺字段容错：计数回落 0，`context` 三项回落 `null`（不假装 0）。
- `POST /agent/{sid}/compact`：不存在 404；**先拿该会话的 turn lock**（`SessionRegistry.begin_turn`），
  拿不到 → 409 `{"detail":"session busy"}`，拿不到就绝不并发压缩；结束时在 `finally` 里 `end_turn` 释放。
  压缩本体：`before = stats().context` → `await sdk.compact(instructions)` → `after = stats().context`，
  `compacted = after.used < before.used`（两侧都拿得到数字才算）。异步 SDK 调用，不阻塞事件循环。
- `reason` 的取法（本次调用窗口，不带上一轮的旧 error）：`compact()` 之前先起一个任务订阅
  `session.events()`，只认 `compaction_end`，且必须满足「本次窗口内先见过 `compaction_start`」或
  「`compact()` 仍在飞行中」才采纳，取到即返回；`compact()` 返回后最多再等 5s
  （`AgentSession.compaction_event_timeout`），随后取消订阅任务，绝不留后台消费者抢下一回合的事件。
- `POST /agent/{sid}/auto-compaction`：同上 404/409（同一把 lock）；写入后读回 `auto_compaction_enabled` 再返回，
  所以 `/stats.auto_compaction` 会跟着变（pytest 已覆盖）。
- fake 模式（`app/fake_session.py`）自带一套会**真的变小**的 `compact()`（上下文降到 40%，下限 900），
  用来测 `compacted=true` 分支（`reason=null`）；连续压第二次因为已在下限而返回
  `compacted=false, reason="Nothing to compact"`，两条分支都有测试。
- 真实模式的 reason 与归一化另有一组 stub-SDK 单测（`tests/test_sessions.py`），用实测到的事件形状
  （`compaction_start{auto}` / `compaction_end{summary,tokensBefore,error}`）驱动，不依赖网络。

### 11.6 未证实的推测（不要当结论用）

**以下是推测依据，不是结论**：SDK 二进制（`_super.cp314-win_amd64.pyd`）里的字符串常量有
`kept {}, truncated {}, and removed {} of {} older tool interactions`、`estimatedTokensBefore / estimatedTokensAfter`、
`[The following is the earlier part of the still-active task turn:]`，看起来 0.0.39 的压缩是
"保留最近 tool 交互、截断/删除更早的 tool 交互"。至于它为什么在本环境始终判定 `Nothing to compact`
（可能与 provider 协议 / 模型 / in-memory session（`sessionFile: null`）有关），**我没有拿到证据，不下结论**。

顺带记录一个坑：用 `Session.create(session="create", session_dir=…)` 起文件会话时，
实测每回合只产生 6 个事件、`totalMessages` 恒为 0、`contextUsage.tokens` 恒为 0（模型根本没被调用），
该路径不可用于验证压缩；`session="in-memory"`（默认）才有正常统计。

## 12. MCP 原生可用：AI 反问用户（契约 §3.3 的实现依据）

结论先行：**0.0.39 原生支持项目级 MCP**，仓库根放一个 `.mcp.json` 即可；工具会被暴露成**一个**名为
`mcp` 的工具。所以「AI 停下来等我回答」不需要任何伪协议：让工具调用（`tools/call`）**阻塞**到用户回答即可，
SDK 会一直等（慢工具实测见 12.2）。

### 12.1 配置形状（已实测可用）

```json
{
  "mcpServers": {
    "ask": {
      "command": "python",
      "args": ["backend/mcp/ask_server.py"],
      "requestTimeoutMs": 330000
    }
  }
}
```

- 键名集合（从 SDK 二进制常量确认）：`command` `args` `env` `cwd` `headers` `auth` `lifecycle` `idleTimeout` `requestTimeoutMs` `includeTools` `excludeTools` `disabledMcpServers`。
- `Session.create(cwd=<仓库根>)` 会读到这个文件；后端必须把 `mcp` 放进 `AGENT_TOOLS`（本项目 `backend/.env` 已加），
  否则 Agent 拿不到这个工具。
- 工具调用形状（实测 `tool_execution_start` 的 `args`）：`{"action":"call","server":"ask","name":"ask_user","arguments":{...}}`；
  另有 `{"action":"status"}` 查各 server 状态（返回 name/state/tools/resources/prompts/error）。
- 结果形状（实测 `tool_execution_end`）：`{"content":[{"type":"text","text":"…"}],"details":{…,"isError":false}}`，
  错误时 `isError:true`（文本照样回到模型，进程不会崩）。

### 12.2 两个必须知道的实测坑（本次踩到并已修）

1. **MCP 子进程的 cwd = 后端进程的 cwd，不是 session 的 `cwd`。**
   证据：后端进程 `cwd=backend/`（契约 §6 的启动方式）、`Session.create(cwd=<仓库根>)` 时，
   子进程里 `os.getcwd()` 打印 `…\super agent\backend`，于是 `backend/mcp/ask_server.py` 不存在，
   进程秒退，工具调用返回 `connection closed: initialize response`（MCP server `state:"failed"`）。
   同步验证：进程 cwd 换成仓库根，子进程 cwd 就是仓库根，一切正常。
   → 后端启动时把 cwd 钉到仓库根（`Runtime._pin_working_directory()`），这样 `.mcp.json` 里保持
   「相对仓库根」的干净写法，无论 uvicorn 从哪儿启动都能解析。`pytest` 有守护用例。
2. **`cwd` 配置键按「进程 cwd」解析，不是按 session cwd**（实测 `{"cwd":"."}` 在 `cwd=backend/` 下仍是 `backend/`），
   所以它**不能**用来兜这个相对路径。别指望用 `{"cwd":".."}` 兼容两种启动位置（从仓库根启动就错了）。

其他实测：

- **懒连接**：`Session.create` 阶段 `status` 显示 `state:"not-connected"`、**不** spawn；第一次真正
  `action:"call"` 才 spawn + `initialize`。所以「配置写错」不会在启动时暴露，只在第一次工具调用时暴露
  （这也是上面那个坑藏得深的原因）。
- **env 继承**：子进程继承后端进程的完整环境（实测 62 个变量），因此 `ASK_BACKEND_URL` 由后端进程导出即可被
  ask_server 读到（不设则用默认 `http://127.0.0.1:8000`）。`env` 键可以额外注入/覆盖。
- **SDK 一直等慢工具**：`tools/call` 里 sleep 20s，`tool_execution_end` 在 20.1s 后才到，Agent 随后正确复述工具返回
  （父任务实测）。本项目把这个特性用成「长轮询等人」。
- **stdio 帧格式**：每行一个 JSON-RPC 对象（不是 LSP 的 `Content-Length` 帧）；最小实现只需 `initialize`
  （回 `protocolVersion:"2024-11-05"` + `capabilities.tools`）、`notifications/initialized`（不回）、
  `tools/list`、`tools/call`。
- **Windows 编码坑**：子进程 stdout 默认不是 UTF-8，中文工具结果会 `UnicodeEncodeError`（等于 MCP 会话崩）。
  `ask_server.py` 启动即把 stdin/stdout/stderr `reconfigure(encoding="utf-8")`，实测即使父进程给了
  `PYTHONIOENCODING=cp936`，输出仍是 UTF-8 字节。
- **`requestTimeoutMs` 与后端 TTL 的关系**：本项目设 330000ms（330s）> 后端默认 TTL 300s，所以默认路径安全；
  但契约允许 `timeout_seconds` 升到 900s，**超过约 320s 的等待会先被 MCP 客户端超时掐断**（模型收到工具错误，
  而不是「用户未回答」文本）。要支持更长提问，把 `requestTimeoutMs` 提到 960000 以上。

### 12.3 ask_user 全链路（本次实现）

```
模型调 mcp{action:call,server:ask,name:ask_user,args{question,...}}
  → backend/mcp/ask_server.py POST /internal/questions（长轮询，HTTP 超时 900s）
  → 后端登记 question(asyncio.Future) + 用 SSE 把 question 帧广播给所有正在 streaming 的会话
  → 前端 POST /agent/{sid}/answer（按 question_id 全局解析）
  → 后端 set_result → 长轮询返回 {status:"answered",answer:{labels,custom}}
  → ask_server 把答案变成一句话 → tools/call 结果 → 同一回合接着跑（不是新回合）
```

后端要点：

- 提问表在 `app/questions.py`（进程内 `asyncio.Future`，默认 TTL 300s、上限 900s）。`/answer`：未知/过期
  404 `question not found`；重复回答 409 `already answered`（已答记录保留 60s 后才过期转 404）。
- SSE 注入点：`sessions.StreamHub` 是 registry 级广播钩子。`event_stream` 一进来就把自己的 `asyncio.Queue`
  注册进去（注册集合 == 正在 streaming 的会话集合），`/internal/questions` 往集合里每个队列 `put_nowait` 一个
  `(\"sse\", frame)`；主循环多一个 `kind == "sse"` 分支直接吐帧。心跳/超时/断连/终态逻辑一行没改
  （`question` 帧不是终态）。
- `question` 帧的构造只在 `sdk_bridge.question_event()`（保持「SSE 事件唯一映射点」的约定）。
- 只接受回环来源（`is_loopback`：`127.0.0.0/8`、`::1`、`localhost`），否则 403。
- 没有任何回合在 streaming → 409 `no active turn`（由 StreamHub 是否为空判定，比 session 的 turn lock 更贴近
  「真的有人在收事件」）。

### 12.4 可复现配方

```powershell
cd backend; python -m pytest -q      # 契约 §3.3 的登记表/接口/协议/注入用例
python scripts/verify_ask.py         # 真实模型端到端：模型真调 ask_user → 脚本扮演前端回答 → 同一回合复述选择
python scripts/verify_ask.py --label "你来停旧进程并起新实例" --attempts 3
```

`verify_ask.py` 断言：SSE 里有 `question` 帧且字段与契约逐字一致 → `/answer` 200 → `tool_end` 的 preview 里
带着所选选项文本 → 最终回答里也出现该选项 → 整轮只有一次终态事件。实测（本地 qwen3.8-27b）：attempt 1 通过，
工具结果原文 `用户选择：我从 IDE 重启；自定义补充：无`，最终回答 `好的，已收到您的选择。您选的是「我从 IDE 重启」。`

### 12.5 排障开关、静默卡住的兜底，以及一次真实「浏览器路径卡死」的定位结论

#### 观测开关（默认关闭，不影响生产）

- `ASK_DEBUG_LOG=<path>`（给 MCP 子进程）：`backend/mcp/ask_server.py` 逐行写 JSONL ——
  `start`（pid/cwd/argv/backend/python 版本）、`recv`（每条 JSON-RPC）、`tools/call`（参数前 400 字）、
  `ask_request`（URL/选项数/超时）、`ask_response`（HTTP 状态 + 毫秒）、`ask_failed`、`exit`。
  靠它可以一眼分清「子进程根本没起来 / 起来了但没收到 initialize / 收到了但 HTTP 没回来 / HTTP 回来了但状态不对」。
- `APP_LOG_LEVEL=DEBUG`（后端）：`app.*` 的日志原本被 uvicorn 的 logging 配置挡住（只有 uvicorn.* 有 handler），
  现在 `create_app()` 里显式给 `app` logger 挂 handler；DEBUG 会打印每个 SDK 事件、每帧 SSE、每次广播的命中队列。

#### ⚠️ 一个会骗人的证据：uvicorn 访问日志是「响应完成后」才打印的

`POST /internal/questions` 是**长轮询**：只有问到答案/超时后才回 200。
所以「日志里没有 POST /internal/questions」**不能**证明 MCP 没发请求 —— 请求可能正挂在长轮询里。
要看「有没有到」，请用上面的 `ASK_DEBUG_LOG`（`ask_request` 一行）或后端 `app.main ask registered ...` 那一行。
本次排障就踩了这个坑：一度以为「MCP 没回调」，实际上请求早就登记成功并在等答案。

#### 静默永久卡住的兜底（后端）

- 出现 `tool_start(name="mcp", args.name="ask_user")` 后，如果 `ASK_GUARD_SECONDS`（默认 15s）内没有
  `POST /internal/questions` 登记成功，后端会主动推 `error{code:"ask_unavailable"}` 终态并 abort 该回合 ——
  前端必须显示"提问工具不可用"而不是无限「等待首包…」。
  这是对契约 §3 错误码集合（`sdk_error/busy/internal`）的一次**扩充**，需要契约 owner 同步 §3。
- 即便用户就是不回答（前端没渲染出卡片等），回合也不会永久挂着：`/internal/questions` 到 TTL（默认 300s）返回
  `status="timeout"`，工具结果变成「用户未在超时时间内回答。」，回合正常收尾。
- `ask_server` 侧：连接失败（拒绝/不可达）立刻返回 `isError:true` 文本；接受但永不响应的服务由
  `ASK_HTTP_TIMEOUT_SECONDS`（默认 930s）兜底。超时阶梯：
  **后端 TTL ≤ 900s < ask_server 930s < .mcp.json requestTimeoutMs 960s**，每层都比内层长，
  所以永远是后端先裁决，不会出现"某层超时悄悄接管了卡住的回合"。

#### 一次真实「浏览器发起就卡死」的定位（结论：前端 Vue 响应式，不是后端/SSE/MCP）

复现环境：真前端（vite 5190 + `VITE_API_BASE=http://127.0.0.1:8010`）+ 带 `ASK_DEBUG_LOG` 的后端 +
真实 qwen3.8-27b。证据链：

1. 从**页面上下文**直接 `fetch('/agent/stream')` 跑完整提问：`session → tool_start → question → answer 200 →
   tool_end → delta → done` 全在 4.1s 内到达（证明浏览器 ↔ 后端 ↔ MCP 子进程 ↔ 回答 全链路是通的）。
2. 用 `window.fetch` tap 截获**前端自己的请求**：字节里确实有 `session`、`tool_start`、`question` 三帧。
3. 但同一时刻 DOM 里 `document.querySelectorAll('button')` 没有任何选项按钮，页面停在「等待首包…」；
   而模板里「等待首包…」的渲染条件是 `!turn.blocks.length` —— 说明 `turn.blocks` 一直是空的。
4. 回合结束（`phase/statsTick` 这些 `ref` 变化触发整树重渲染）之后，提问卡片、工具卡、文本才一起出现，
   并且卡片显示「本轮已结束，未回答」—— 与「流式期间从来没渲染」完全吻合。

根因（`frontend/src/components/AgentPlayground.vue`，**前端侧，本后端子任务不改**）：
`send()` 里 `const turn: Turn = { ... }; turns.value.push(turn);`，之后所有事件都用**这个原始对象**做
`turn.blocks.push(...)`（`applyEvent`)。`turns` 是 `ref<Turn[]>`：`push` 进数组的是原始对象，
Vue 只有在**通过响应式代理读取**时才建立依赖；直接改原始对象不会触发依赖更新 ⇒ 流式期间模板永不重渲染。
两种等效修法：把 `turn` 建成 `reactive<Turn>({...})` 再 push；或 `push` 之后
`const live = turns.value[turns.value.length - 1]` 并把 `live` 传给 `applyEvent`/`finally`。改完应当满足：
流式期间（回合未结束）提问卡片即可见、可点、点完 `POST /agent/{sid}/answer` 成功。

顺带记一个契约层面的观感问题：契约 §3.3 规定问题广播给**所有** streaming 会话、回答按 `question_id` 全局解析；
所以两个浏览器标签同时开回合时，每个标签都会看到对方的提问卡片。这是契约明文行为，不是 bug，
但前端最好按 `session_id` 区分展示（当前实现会把它挂在当前回合里）。
---

## 13. 子智能体（subagents）能力边界实测 —— 嵌入方**用不了**内核实现

内核确实有子智能体：`crates/super-coding/src/subagents.rs`，以及给模型暴露的 4 个工具（二进制里的描述原文）：
`spawn_agent`（"Start a named child coding agent in the background. Fresh context is the default."）、
`send_message`（"Send steering guidance to a queued or running child agent."）、
`followup_task`（"Start a new turn in an idle child agent and keep its existing context."）、
`run_workflow`（"Run a dynamic workflow: a script that starts many child agents…"）。

### 13.1 但 Python 嵌入方开不出来（三条硬证据）

1. **工具名被静默丢弃**：`Session.create(tools=["read","ls","spawn_agent","send_message","followup_task"])` → `session.tools()` 只有 `["read","ls"]`；只传三件套 → `[]`。传不存在的名字同样静默丢弃（不报错、不枚举合法值）。
2. **RPC 命令表里没有任何子智能体命令**。`execute({"type":"x"})` 的报错把完整枚举打了出来（33 条，原文）：
   `prompt, steer, follow_up, abort, clear_queue, new_session, get_state, get_messages, get_entries, get_tree, get_last_assistant_text, get_session_stats, set_session_name, set_model, get_available_models, set_thinking_level, get_available_thinking_levels, set_steering_mode, set_follow_up_mode, compact, set_auto_compaction, set_auto_retry, bash, abort_bash, get_tools, export_html, switch_session, fork, get_fork_messages, get_approvals, answer_approval, ping`
   —— 没有 spawn/get_subagents，也没有"等待子智能体"。
3. **settings 开关无效**：试过 `.super/settings.json` 的四种形状（`{"subagents":{"enabled":true}}`、加 `maxConcurrent`、`{"subagents":true}`、再叠加 `workflows`），`session.tools()` 都没出现子智能体工具（唯一的副作用是默认工具集从 `read/write/edit/bash/mcp` 变成 `read/write/edit/bash`）。

**结论**：内核的子智能体需要宿主（TUI）注入 runtime —— 二进制里那句 `assertion failed: session.subagents.set(runtime).is_ok()` 就是证据；Python 嵌入路径没有这条通道。
所以"主智能体带子智能体"这件事**必须由我们自己在嵌入层实现**（做法见 `docs/plan-subagents.md` v1.1：我们自己的 MCP 工具 + 后端管理的子会话）。

### 13.2 顺带测掉的并发容量（回应"8 并发会不会排队"的担忧）

直接压 vLLM（`qwen3.8-27b`，tp2，`max_tokens=24` 短请求），测首字延迟：

| 并发 | TTFT 最小 | TTFT 最大 | TTFT 平均 |
|---|---|---|---|
| 1 | 0.22s | 0.22s | 0.22s |
| 4 | 0.11s | 0.24s | 0.21s |
| 8 | 0.12s | 0.64s | 0.36s |
| 9 | 0.14s | 0.72s | 0.41s |

**结论**：9 路并发下 TTFT 仍 < 1s，看不到"排队灾难"；不需要动 `--max-num-seqs` / `--enable-chunked-prefill`。
注意这只说明**短请求**的首字延迟；真正长上下文 + 长输出（子智能体读大文件）时仍会互相拖慢，所以计划里保留"首批用 3 个验收、8 是上限不是建议值"。

---

## 14. 子智能体实现（嵌入层自研，契约 v1.4 §3.5）

背景见 §13：内核那条路在 Python 嵌入方走不通，所以**子智能体是我们自己实现的**，与内核同名同语义，但完全由后端托管。

### 14.1 取舍：为什么是"MCP 工具 + 后端托管子会话"

| 方案 | 结果 |
|---|---|
| 内核 `spawn_agent` 三件套 | 不可用（§13.1：工具名被静默丢弃、RPC 无命令、settings 四种形状无效） |
| 在父会话里用提示词"假装分身" | 没有独立上下文，等于不并行，pass |
| **我们自己的 MCP server + 后端创建的独立 SDK 会话** | **采用**：子会话是我们亲手 `Session.create` 的，工具集、超时、token 都能自己控 |

因此三件事被结构性地保证，而不是靠提示词：

1. **禁递归**：子会话工具集写死为 `read,ls,grep,find` —— 没有任何 agent 工具，也就没有派发能力；
2. **可计量**：子会话是普通 SDK 会话，`session_stats()` 直接读，token 真聚合（不是估算）；
3. **可兜底**：父回合结束时，后端对自己创建的子会话有完全的取消/关闭权。

### 14.2 子会话的创建参数（原文）

`backend/app/main.py::Runtime._create_child_session` 与父会话共用一个工厂（`_spawn_session`），只有两处不同：

    kwargs = {
        "cwd": settings.cwd,
        "tools": ["read", "ls", "grep", "find"],   # settings.subagent_tools；不含 mcp，不含任何 agent 工具
        "no_context_files": True,
        "event_capacity": settings.event_capacity,
        "append_system_prompt": agents.CHILD_SYSTEM_PROMPT,
        # provider/model/api_key/models_file 与父会话完全一致（契约要求"模型与父会话相同"）
    }
    session = AgentSession(await super_sdk.Session.create(**kwargs))

- 回合超时 **120s**（`SUBAGENT_TIMEOUT_SECONDS`），实现为 `asyncio.wait_for(整个子回合)`；
- 结果裁剪到 **300 字**（`SUBAGENT_RESULT_CHARS`），按契约 §3.5 的 `result` 上限；
- 子回合内部：`asyncio.create_task(events 消费)` + `asyncio.create_task(prompt)` 并行跑，
  `FIRST_COMPLETED` 之后给另一方 `SETTLE_GRACE=5s` 收尾，避免"事件流不结束导致挂死"。

### 14.3 并发上限与拒绝文本（原文）

上限 **8**（`SUBAGENT_LIMIT`），**不排队**：超限时后端返回 **429**，MCP server 转成 `isError:true` 的工具结果，文本原文：

    sub-agent limit reached (limit=8, running: alpha, beta, gamma). Use wait_agents or reduce the fan-out.

即"上限 + 当前 running 名单 + 两条可用出路"，让模型在同一回合自我纠正（实测见 §14.7）。
`running` 的口径 = 状态为 `spawned`/`running` 的 agent 数，按父会话分别计数。

### 14.4 id 与 name 的语义（明确定义）

- `id`：`sub-xxxxxxxx`（`secrets.token_hex(4)`），**唯一**，是 reducer 的 key；
- `name`：**只是展示名，允许重复**。同名规则：
  - 目标名**正在跑** → 拒绝（409）：`sub-agent '<name>' is still running (id=..., state=...). Use check_agents/wait_agents for it, or pick another name.`
    （不做"复用正在跑的那个"：否则父模型既无法表达"我要 N 个同名并发"，也不会察觉自己派了重复任务）
  - 目标名**已经结束**（finished/failed）→ **新建一个 agent（新 id）**，旧记录保留：
    这就是"同名 = 重跑/复用这条记录名"的定义，`GET /agents` 里能看到同一 name 的多次尝试；
- `check_agents`/`wait_agents`/`send_message` 的 `names` 既能传 name 也能传 id；同名多条时优先取仍在跑的那条，否则取最新一条。

### 14.5 父会话结束如何处理未完成的子智能体

`Runtime.event_stream` 的 `finally` 里无条件调用 `agents.fail_unfinished(sid, "parent turn ended")`：

1. 仍在 `spawned`/`running` 的子智能体**立即置** `state="failed"`、`error="parent turn ended"`（先写状态、再取消 task，保证不会出现"永远 running"）；
2. 取消其 runner task，并 `aclose()` 子会话（不留进程/连接）；
3. `_fail()` 对已是终态的对象幂等，所以"父回合结束"不会覆盖 "timeout"/"exception" 这类更精确的原因。

其余兜底同样落 `failed` + 非空 `error`：`timeout after 120s` / `exception: <Type>: <msg>` /
`cancelled` / `spawn failed: <Type>: <msg>`（子会话创建就失败）/ `child returned no text`。

### 14.6 其他实现要点

- **wait 是长轮询**：`AgentRoster` 维护一个 `asyncio.Event`，每次状态变化"换一个新 Event 并 set 旧的"，
  等待方 `capture → 检查终态 → await`，既不 sleep 轮询也不会丢唤醒；等待上限 300s。
- **token 聚合**：子会话完成时读一次 `stats()` 存进该 agent；`GET /agent/{sid}/agents` 返回
  `tokens_included: true` + 求和后的 `tokens`；`/stats` 增加 `subagents: {count, running, limit, tokens_included, tokens}`。
- **父会话归属**：MCP 子进程是独立进程、不带 session id，所以父会话由后端解析（`Runtime.resolve_parent`）：
  显式 `session_id` → 唯一 streaming 会话 → 最近一次 `tool_start(mcp)` 的参数匹配（name/task）→ 兜底取最新 streaming 会话并打 WARNING。
  单会话使用（当前唯一前端形态）下是确定的；多会话并发时最后一级是猜测，日志里有 `sub-agent parent guessed` 可查。
- **快照而非增量**：每次状态变化把全量 `agent` 帧广播给**所有** streaming 会话（与 `question` 同一做法），
  面板刷新只靠 `GET /agent/{sid}/agents` 重建。
- **两条契约外的扩展**（只加在 HTTP 侧，SSE 帧严格照契约字段）：
  1. `GET /agent/{sid}/agents` 的每个 agent 额外带 `tools`（子会话 `session.tools()` 的真实结果，验收脚本据此断言只读工具集）与 `tokens`（该子会话用量）；
  2. `POST /internal/agents` 的 `spawn` 接受可选 `timeout_seconds`（1..600），只用于内部/验收构造"必然超时"的子任务；
     模型可见的 `spawn_agent` 工具**没有**这个参数。
- **MCP 侧**：`backend/mcp/agents_server.py`（key=`agents`，在 `.mcp.json` 里与 `ask` 并列），
  纯标准库，4 个工具 `spawn_agent`/`check_agents`/`wait_agents`/`send_message`，任何异常都转 `isError` 文本，绝不崩 stdio。
- **会话回收**：`SessionRegistry` 新增 `on_close` 钩子（删除/被 TTL 回收时都会触发），
  后端据此 `agents.forget(sid)` 释放名册与残留子会话。

### 14.7 已实测（`scripts/verify_subagents.py`，真模型 qwen3.8-27b）

## 15. Cordis 插件桥（契约 v1.5 §3.6，A+C 方案）

### 15.1 平台事实（不是推测，是实测结论）

| 事实 | 证据 |
|---|---|
| `pycordis-sdk` 1.0.1 在 PyPI 存在 | `pip index`/PyPI 页面 |
| 在 Windows **起不来** | `AssertionError: pass_fds not supported on Windows`，来源 `pycordis/_bridge.py:180` 的 `os.pipe() + pass_fds`（POSIX 专有）；上游文档只写 Linux/macOS |
| 自研 Node sidecar 的往返 | NDJSON over stdio，**0.224 ms/次**（300 次共 67 ms） |

所以是 **A+C**：生产 Linux 上 `CORDIS_BACKEND=pycordis`；本机/Windows 上 `CORDIS_BACKEND=sidecar`（默认）。
两者都藏在 `backend/app/cordis_bridge.py` 后面，**换实现只换传输层**，上层（`/internal/cordis`、MCP 工具）一行不改。

### 15.2 传输层接口（`backend/app/cordis_bridge.py`）

    CordisBridge (抽象)
      ├── SidecarBridge   # 默认；Windows/Linux 都能跑；NDJSON over stdio
      └── PycordisBridge  # CORDIS_BACKEND=pycordis；可选导入，缺了就 CordisUnavailable

    await start() / await close() / await call(tool, arguments) -> str / stats() -> {calls, failures, backend}

三条实现约束（都写死在代码里，不靠自觉）：

1. **阻塞调用一律进工作线程**：`call()` 里是 `await asyncio.to_thread(self._call_blocking, ...)`。
   pycordis 文档原文 "Every cross-runtime call blocks"；sidecar 的 read/write 同样是阻塞 IO。
   单测 `test_blocking_call_does_not_block_the_event_loop` 用 0.3s 的假阻塞体做技术验证：
   同一段时间里事件循环 ticker 跑了 ≥10 次，且阻塞体的线程 id ≠ 事件循环线程 id。
2. **白名单制**：`PLUGIN_ALLOWLIST = ("system_info",)`。不在名单里的插件在**到达任何运行时之前**被拒
   （`CordisToolNotAllowed`，错误文本里带上白名单原文）。写权限/破坏性插件一律不注册，与 D2 一致。
3. **失败只降级不崩**：`CordisUnavailable`（import 失败、node 缺失、连接失败）在 `lifespan` 里被
   捕获并记 ERROR，`/health.cordis` 于是 `{"enabled": false, "backend": null}`，后端照常跑；
   调用级失败（插件报错、超时、sidecar 退出）返回 `{ok:false, error}`，由 MCP server 转成 `isError`。

sidecar 侧的工程细节：stdout 由后台线程搬进 `queue.Queue`，调用方 `queue.get(timeout=...)`——
超时是真的超时（并顺手 kill 重启 sidecar），而不是把一个线程永久卡在 `readline()` 上；
stderr 也由后台线程抽干（否则管道写满会把 sidecar 顶住），失败时用于报错文本。

### 15.3 sidecar 协议（`backend/cordis/sidecar.mjs`）

    stdin  : {"id":1,"tool":"system_info","arguments":{}}
    stdout : {"id":1,"ok":true,"result":{...}}   |   {"id":1,"ok":false,"error":"..."}

- `id` 原样回显（数字/字符串都行），未识别的输出行被调用方忽略，不影响协议；
- `system_info` 是**真的读系统**：`os.platform()/os.arch()/os.cpus()/os.totalmem()/os.freemem()/
  os.release()/os.hostname()/process.version/process.cwd()/process.pid`。
  实测本机返回：`{"platform":"win32","arch":"x64","cpu_count":16,"cpu_model":"AMD Ryzen 7 7840H …","node":"v24.16.0","os_release":"10.0.26200","hostname":"nahida-desktop","memory_total_mb":28357,…}`；
- 任何异常（含坏 JSON）→ `{ok:false,error}`，进程不死；未注册插件同样走这条；
- **父进程消失即自退**：`readline` 的 `close`、`stdin end/close/error`、`SIGHUP` 全部 `process.exit(0)`。
  这是 lifespan 之外的第二道保险（lifespan 里关的是正常路径，kill -9 时靠 stdin EOF）。

### 15.4 后端接线

| 位置 | 内容 |
|---|---|
| `config.py` | `CORDIS_ENABLED`（默认 **0**，`_env_flag`）、`CORDIS_BACKEND`（`sidecar`/`pycordis`，默认 sidecar）、`CORDIS_TIMEOUT_SECONDS`（默认 10） |
| `Runtime.start/_start_cordis` | 关闭时**一行都不启动**（日志 `cordis bridge disabled (CORDIS_ENABLED=0): nothing started`）；开启时构造+启动，失败只记 ERROR |
| `Runtime.aclose` | `finally` 里 `_close_cordis()`：正常退出、异常退出都会关（先关自己 created 的东西，再关桥） |
| `/health` | `"cordis": {"enabled": bool, "backend": "sidecar"\|"pycordis"\|null}`，`enabled` 反映**真的跑起来了** |
| `POST /internal/cordis` | 仅回环（非回环 403）；桥未启用 → **409**；成功 `{ok:true,result}`；插件失败 `{ok:false,error}`（200，让 MCP 转 isError，不冒 500） |
| `GET /internal/cordis/stats` | **契约外的验收辅助**：仅回环，返回 `{enabled, backend, calls, failures, allowlist}`。`scripts/verify_cordis.py` 靠它读"桥的 calls 前后值"（桥在 uvicorn 进程内，验收脚本必须跨进程取证） |

### 15.5 模型可见面与安全边界

- `.mcp.json` 追加第三个 server key **`cordis`**（`requestTimeoutMs: 60000`），与 `ask`/`agents` 并列；
- `backend/mcp/cordis_server.py`（纯标准库，写法与 `ask_server.py`/`agents_server.py` 一致）只暴露一个工具：
  `execute_cordis_tool(name, arguments?)` → `POST /internal/cordis`；未启用时错误文本是
  `Cordis 插件桥未启用（cordis disabled (CORDIS_ENABLED=0)）…`，不是 500、不崩 stdio；
- **未启用时工具不出现**（契约原文）：`tools/list` 先探一次 `/health`，只有后端明确
  `cordis.enabled == false` 才返回空表；探不到（后端还没起、`/health` 形状变了）则照常列出——
  一次探测失败不该让整个会话永久失去这个工具，那时调用本身会给出清楚错误（fail-open 到"可见"）；
- **子智能体结构性拿不到**：子会话工具集固定 `read,ls,grep,find`（不含 `mcp`），所以 `execute_cordis_tool`
  对子智能体是"未知工具"。**没有**为了这个功能给子会话加 mcp——验收脚本同时断言两件事：
  子会话 `session.tools()` 里没有 `mcp`（快照 `agents[].tools` 就是它的真实结果）**且** 桥的 `calls` 计数一点没动。

### 15.6 已实测（`python scripts/verify_cordis.py`，真模型 end-to-end）

- 主智能体回合：`execute_cordis_tool(name="system_info")` 真调用了，返回内容与脚本独立取值逐项一致
  （node / platform / cpu_count / hostname / cwd / pid），桥 `calls` 从 **0** 走到非零；
- 子智能体回合：快照里子会话 `tools == ["read","ls","grep","find"]`（无 `mcp`），子智能体的原话是
  "无法调用/未知工具"一类，桥 `calls` **前后零增长**（不是只看报错文案）；
- **回合 2 不是"空转通过"**：先自检 `agents_server.py` 的 `tools/list`（必须含 `spawn_agent`），再跑派发回合；
  每次尝试都是**新会话**、最多 3 次，每次打印 `mcp` 工具调用序列与模型原文。若最终仍 0 个子智能体，
  判 **FAIL**，原文：`无法证明安全边界：根本没派出去（0 个子智能体；没有子智能体时 calls 不变不算证据）`。
  这条闸门用负向测试验证过（把 `TURN_SPAWN_PROBE` 换成"别调工具"）：rc=1、两条 FAIL、retry 真的触发。
- 三个 MCP server 的端口必须跟随被测后端：`ASK_BACKEND_URL` / `AGENTS_BACKEND_URL` / `CORDIS_BACKEND_URL`
  全部注入 `http://127.0.0.1:<本次端口>`（否则 SDK 拉起的 MCP server 会去敲默认 `:8000`，主模型就没有
  `spawn_agent`——症状是"模型老实说我没有这个工具"）；脚本现在把这三个 URL 打进日志。
- `CORDIS_ENABLED=0` 那一段是**另起的新进程**（脚本打印并断言两个 pid 不同），不是同一进程状态被重置；
  后端照常 `ok=true`、`/health.cordis = {"enabled": false, "backend": null}`、
  `POST /internal/cordis` → **409**、`tools/list` 返回**空表**（工具根本不出现）、
  硬调那次返回 `isError:true` 且文案是"未启用"，同一 stdio 会话继续应答 `ping`。

### 15.7 未验证项（说清楚，别当成已验证）

- **`pycordis` 后端的真实调用没有在本机跑过**（它在 Windows 上根本起不来）。`PycordisBridge` 只约定了
  入口形状：优先 `pycordis.connect(plugins=[...])`、退化到 `pycordis.Client(...)`，客户端对象上按
  `call_tool` → `call` → `invoke` 顺序找可调用属性。单测用注入的假模块覆盖了这条路径
  （`test_pycordis_adapter_calls_the_client_off_the_loop`），**Linux 上第一次接入时需要按真实 API 校正这一段**。
- 插件白名单目前只有一个 `system_info`。新增插件要同时改 `PLUGIN_ALLOWLIST`（Python 侧）与
  `sidecar.mjs` 的 `PLUGIN_ALLOWLIST/PLUGINS`（sidecar 侧各有一份，双保险）。
## 16. 多会话历史（契约 v1.6 §3.7，本次实现并实测）

### 16.1 SDK 事实（实测，别重探）

- `Session.create(session="create", session_dir=..., session_name=...)` 落盘，路径由 SDK 生成：
  `<SESSION_DIR>/<encoded-cwd>/<YYYY-MM-DD-HH-mm-ss>_<sessionId>.jsonl`。本次实测的真实路径（注意编码后的
  cwd 连空格都保留）：
  `.sessions\verify-20261121-005303\-C--Users-Thinkbook16pro-Desktop-super agent-\2026-11-20-16-53-04_02ed4c33-d9a4-42c2-803c-5179426e1cf5.jsonl`
- `state()` 给出 `sessionFile / sessionId / sessionName / messageCount / isStreaming` 等字段（Python 侧 dataclass 是
  snake_case，所以 `state().session_file` 就是上面那条路径）。
- `Session.create(session="open:<file>")` **恢复历史与上下文，`sessionId` 不变**。本次跨进程实测：重启后端前让它
  记住 `1995`，重启后用同一个 `session_id` 发"我刚让你记的数字是多少"，模型答 **1995**
  （`scripts/verify_sessions.py` 打印原文）。
- `Session.messages()` 返回 `list[MessageData]`（`{role, content, timestamp…}`）；本轮实测 user/assistant 的
  `content` 都是**纯字符串**，但归一化代码同时容忍 block 列表（text / tool_use / tool_result），因为
  `MessageData.content` 的类型是 `Any`，SDK 并没有把它钉死。
- 模型可见的 `session` SSE 事件形状**没动**：`{session_id, created}`。唯一变化是**取值语义**——从文件恢复的会话
  `created=false`（它不是新会话）；"这是恢复的"由 `GET /agent/{sid}/state` 的 `resumed_from_file` 单独表达，
  与契约 §3.7 的分工一致。

### 16.2 实现（Python 侧）

| 位置 | 职责 |
| --- | --- |
| `backend/app/session_store.py` | `index.json` 账本：标题规则、原子写、损坏自愈 |
| `backend/app/sessions.py` | `AgentSession.messages()/set_session_name()`；`SessionEntry.resumed_from_file`；registry 的 `lookup_file` 恢复钩子 |
| `backend/app/sdk_bridge.py` | `normalize_messages()`：SDK 消息 → `{role, text, tools?}` |
| `backend/app/main.py` | 落盘参数、三个端点、`resumed_from_file`、每回合更新账本 |
| `backend/app/fake_session.py` | 离线 `fake` 模式也写同形 jsonl，`FakeSession.open()` 负责恢复（pytest 因此不需要真模型） |

- **落盘参数**：主会话 `session="create", session_dir=settings.session_dir, session_name=<首条消息标题>`；
  账本里已有 `session_file` → `session="open:<file>"`（`registry.get_or_create` 在内存未命中时先查账本）。
- **子智能体不落盘**：子会话是一次性工人，结果被折叠进父回合，UI 既不列出也无法恢复它；若落盘，`.sessions`
  会被大量"没有人发起过"的会话淹没，还会和父会话争夺 `GET /sessions` 的注意力。因此
  `_create_child_session` 显式 `persist=False`。
- **标题**：首条用户消息 → `" ".join(text.split())`（去换行、压空白、去首尾空白），超过 `SESSION_TITLE_MAX`
  （默认 40）截断并加 `…`（总长 41）。之后每回合只更新 `updated_at / message_count`，**不覆盖已有标题**，
  所以 `PATCH` 改的名字不会被下一轮冲掉。
- **原子写**：同目录 `mkstemp + fsync + os.replace`；读到坏文件 → 先 `os.replace(index.json, index.json.bak)`
  再按空账本重建，`GET /sessions` 不会因为账本坏掉而 500。
- **只读打开**：`GET /agent/{sid}/messages` 在内存未命中时用 `open:<file>` 临时开一个会话，读完立即 `aclose()`，
  **不放进 registry**（一次只读查询不该搅动 TTL 与并发锁）。
- **不在内存的会话**：`GET /agent/{sid}/state` 仍然 404——恢复只发生在真正要发回合的时候，契约未要求扩展这里。
- `DELETE /agent/{sid}` 顺手删掉账本行，否则"删掉的会话"下次刷新又出现在列表里；jsonl 本体保留在盘上（不静默销毁）。

### 16.3 已实测证据

- `cd backend && python -m pytest` → **139 passed**（基线 127 + 新增 12，见 `backend/tests/test_history.py`）。
- `python scripts/verify_sessions.py` → **exit 0 / ALL CHECKS PASSED**（真模型 qwen3.8-27b），关键原文：

```
GET /sessions -> {"sessions": [{"session_id": "s-c054b8c8",
  "title": "请记住下面这个数字，我后面还会问你：1995。这一轮只需要回复“已记住”三个字，…",
  "message_count": 2, "active": true, "updated_at": 1795193585, "session_file": "…_02ed4c33….jsonl"}],
  "session_dir": ".sessions\\verify-20261121-005303", "dir_exists": true}

===== restart the backend process =====
GET /sessions after restart -> 两条都在，但 "active": false（内存已空、文件仍在）
  s-187a27f0（"这一轮只回复“你好”两个字…"）、s-c054b8c8（标题=首条消息截断）

GET /agent/s-c054b8c8/messages -> 200 roles=['user','assistant']   ← 冷会话，直接读文件
  session=s-c054b8c8 created=False
  assistant: 1995                                                    ← 重启后仍记得
GET /agent/s-c054b8c8/state -> resumed_from_file=True message_count=4
PATCH /sessions/s-c054b8c8 -> 200 {"session_id": "s-c054b8c8", "title": "我改的名字-1995"}
title before='请记住下面这个数字，我后面还会问你：1995。…' after='我改的名字-1995'
```

### 16.4 边界与未做

- `session="continue"` / `fork:<path>` 两条 SDK 能力**没有用到**（本项目只用 create / open）。
- 账本不记录 token 用量与模型名（`/stats` 仍是现场问 SDK）；`index.json` 只答"有哪些会话、叫什么、多少消息"。
- **没有垃圾回收**：`.sessions` 只增不减，旧 jsonl 需要人工清理（删会话只删账本行，不删文件）。
  → **v1.7 已补上**（`SESSION_RETENTION_DAYS` 自动清理 + `DELETE /sessions/{id}` 删文件，见 §17）。
- `PATCH` 会同步 `set_session_name`，但只在会话当前在内存时；冷会话改名的下一次恢复以账本标题为准
  （SDK 文件里的 `sessionName` 保留旧值，不影响任何端点）。
- 本机 pytest 的 `tmp_path` 不可用（沙箱下 OS 临时目录 `scandir` → WinError 5），新测试改用
  `backend/.test-sessions/<uuid>`（已进 `backend/.gitignore`）；`backend/conftest.py` 保持原样，没有动全局 basetemp。


## 17. 会话删除、过期清理与 toolResult 元信息（契约 v1.7 §3.8 + §3.7 尾巴）

### 17.1 实测事实（别重探）

- **工具结果消息是顶层 role，不是 content block**。会话 jsonl 里一条工具结果的原样形状是：

  ```json
  {"role":"toolResult","toolCallId":"chatcmpl-tool-a53a…","toolName":"find",
   "content":[{"type":"text","text":"docs/…"}],"details":{"resultLimitReached":null},"isError":false}
  ```

  所以 `toolName / isError` 只能从**消息本身**读，`content` 里没有这两项；`text` 由 `content` 里各 block 的
  `text` 拼接而成（`details` 是 SDK 的内部附加，不对外暴露）。
- `state().session_file` 给出的 jsonl 路径形如 `<SESSION_DIR>/<encoded-cwd>/<ts>_<sessionId>.jsonl`；
  编码后的 cwd 连空格都保留，因此**删文件只能用账本里存的那条绝对路径**，不能自己拼。
- 会话目录里除了账本行指向的 jsonl，还可能有：`fake` 模式留下的转写、崩溃残留、以及删除中途失败留下的文件。
  “目录里有、索引里没有”这一条只能靠**逐文件比对账本**判断，不能靠命名规则猜。

### 17.2 实现（Python 侧）

| 位置 | 职责 |
| --- | --- |
| `backend/app/session_store.py` | `prune_sessions()`（纯函数，可直调）、`delete_file()`、`SessionStore.remove_many()/total_bytes()/jsonl_files()` |
| `backend/app/sessions.py` | registry 的 `sweep_hook` + `sweep_once()`（把“清理循环”从定时器里拆出来，测试可直接驱动） |
| `backend/app/main.py` | `DELETE /sessions/{id}`、`POST /sessions/prune`、`/sessions` 两个新字段、`_auto_prune()` |
| `backend/app/sdk_bridge.py` | `normalize_messages()` 给 `toolResult` 补 `tool:{name,is_error}`（缺 `toolName` → `null`） |
| `backend/app/config.py` | `SESSION_RETENTION_DAYS`（默认 30，0 = 关闭自动清理） |

- **顺序固定为“先账本、再文件”**：账本用一次原子写（`remove_many`）删掉所有过期行，只有真的写成功了才去删
  对应 jsonl。中途崩掉最坏留下一个**孤儿文件**，下一轮 sweep 会收走它；绝不会留下“账本有行、文件没了”的
  半死状态（那会让 `GET /agent/{id}/messages` 只能回 409）。
- **正在流式的会话一律不动**：`skip_ids = registry.streams.session_ids()`（这个集合就是“当前有回合在跑”的
  权威来源），被跳过的 id 写进 `skipped_active` 而不是静默跳过；`DELETE` 命中同一个集合时直接 409
  `{"detail":"session busy"}`。
- **文件删不掉不是错误**：`delete_file()` 返回原因字符串 → 放进 `warnings`，仍然 200，`deleted_files` 里不含它。
- **自动清理挂在已有循环上**：`SessionRegistry._reap_forever()` 每 `SESSION_SWEEP_SECONDS` 调一次
  `sweep_once()`（先 TTL 回收，再 `sweep_hook`）。`Runtime._auto_prune()` 在 `retention_days <= 0` 时直接返回，
  所以 `SESSION_RETENTION_DAYS=0` 是真的关掉，不是“每轮扫一遍但什么都不做”。
- **日志一行一条**：`session pruned id=… age_days=…`（`app.session_store`），另有汇总行
  `session prune pass retention_days=… rows=… files=… skipped_active=…`（`app.main`）。
- **`/sessions` 增 `retention_days` 与 `total_bytes`**：`total_bytes` 是账本行指向的那些 jsonl 的字节和
  （不统计孤儿——孤儿不算“这个人的会话占了多少”）。
- **`older_than_days=0` 是 422，不是“删全部”**：路由层先拒；`prune_sessions()` 自己也 `raise ValueError`，
  两道闸都关着，误传不可能变成清库。另外“省略 body 且 `SESSION_RETENTION_DAYS=0`”也是 422（没有可用的
  默认窗口，拒绝比猜安全）。

### 17.3 本次实测证据

- `cd backend && python -m pytest` → **162 passed**（基线 140 + 新增 22：13 条 retention、3 条 toolResult、5 条归因、1 条 turn-lock）。
- 五个脚本全部 `ALL CHECKS PASSED`（exit 0）：sessions 43 条 / e2e 72 条 / ask 16 条 / subagents 31 条 /
  cordis 41 条 `[PASS]`，0 条 FAIL；`verify_sessions` 末尾新增 DELETE / prune / 孤儿清理三段。
- 下面是**一次实测原文**（mock 模式、临时把 `SESSION_RETENTION_DAYS` 设成 0.00002 天来触发自动清理；
  正常配置下这个字段是 30.0，`verify_sessions` 打印的就是 `"retention_days": 30.0`）：

```
--- GET /sessions (200) ---
{"sessions":[{"session_id":"s-33089fd0","title":"第二条会话","message_count":4,
   "session_file":"…\\<ts>_e2a1351d….jsonl","active":true}, …],
 "session_dir":"backend\\.test-sessions\\retention-demo-ccbfe1","dir_exists":true,
 "retention_days":2e-05,"total_bytes":56972}

--- POST /sessions/prune {older_than_days: 0} -> 422 ---
{"detail":"older_than_days must be greater than 0 (0 disables automatic pruning; delete sessions one by one instead)"}

--- DELETE /sessions/s-33089fd0 -> 200 ---
{"session_id":"s-33089fd0","deleted_files":["…\\2026-11-20-17-32-16_e2a1351d-d7ed-49c6-a2b9-2bf7d124e4b0.jsonl"],
 "active_closed":true}
--- DELETE the same id again -> 404 {"detail": "session not found"}

--- POST /sessions/prune {} -> 200 ---
{"removed":[],"removed_files":0,"skipped_active":[],"retention_days":0.00002,"cutoff":1795195935}

--- 自动清理（SESSION_RETENTION_DAYS=0.00002, SESSION_SWEEP_SECONDS=1，等 5 秒） ---
2026-11-21 01:32:18,740 INFO app.session_store session pruned id=s-dd268b8a age_days=0.0
2026-11-21 01:32:18,742 INFO app.main session prune pass retention_days=2e-05 rows=1 files=1 skipped_active=[]
```

- `verify_sessions.py` 里 prune 那段用的是**真孤儿**：往 SESSION_DIR 写一个 `orphan-old.jsonl` 再把 mtime 推到
  40 天前，`POST /sessions/prune {}` 回 `{"removed": [], "removed_files": 1, …}`，孤儿消失、新鲜会话留下。
  账本行删除的证据在 pytest（`tests/test_retention.py`），那里不依赖时钟。

### 17.4 一次“归因错误”的修正（`scripts/verify_cordis.py` 自己曾经会误报）

- **原来的断言是错的**：phase 2 用**绝对计数**（“calls 停在 1”）证明“子智能体没打进来”。但主智能体自己在这个
  回合里重试时又调了一次 `execute_cordis_tool`（没有 spawn），计数 1→2，于是把“主智能体自己的第二次调用”
  误判成“子智能体打进来了”。**这是测试的 bug，不是被测系统的 bug。**
- **新口径**：基线取在**确认 spawn 成功的那一刻**（在读到 `tool_start(name="mcp", args.name="spawn_agent")` 时立刻
  读一次 `/internal/cordis/stats`，此刻子智能体还不可能存在），回合结束后再读一次，把增量拆成两半：
  基线之后主智能体自己的 `execute_cordis_tool` → `explained`；剩下的 → `unexplained`（只能来自子智能体）。
  判定 `unexplained == 0`，并且 `spawned` 必须为真（没派出去就什么也证明不了）。
- 失败文案因此能自己说清是谁抬高的计数：`子智能体打进来了：calls 基线 1（spawn 成功那一刻）-> 结束 3；
  主智能体自己只能解释 0 次，仍有 2 次…`，同时打印两个时间点的计数、spawn 在 mcp 序列里的位置、以及整条
  mcp 调用序列。
- 这套口径是**纯函数**（`attribute_cordis_calls()`），所以“主智能体自己又调了一次”这个误判场景被
  `backend/tests/test_verify_cordis_attribution.py` 钉死了（5 条，不需要真模型）。
- 基线读失败（`/internal/cordis/stats` 拿不到）→ 判定为“无证据”而不是 PASS，避免出现“证明不了却全绿”。

### 17.5 边界与未做

- **孤儿判定只看 mtime**（契约原文）：默认 30 天下，一个正在写的首回合 jsonl（账本行还没写）mtime 是“刚刚”，
  不可能被扫到；只有把 retention 配到**分钟级以下**、又恰好有回合在跑时才有这个理论窗口。要更保守就得给孤儿
  加固定宽限期，那会偏离契约，暂不做。
- `DELETE /agent/{id}`（§3.7 时代的老端点）行为**没变**：只关内存会话 + 删账本行，不动 jsonl。要删文件请用
  `DELETE /sessions/{id}`（§3.8）。
- `age_days` 按 1 位小数打日志，分钟级的 retention 会打出 `age_days=0.0`（只是显示，判定用整数秒 cutoff）。
- prune **不删索引文件本身**，也不会把 `SESSION_DIR` 里的非 jsonl 文件当孤儿。
- 前端没有参与到本轮：`/sessions` 的两个新字段是**追加**的，旧字段与顺序都没动。


---

## 18. 语音能力 P0：TtsProvider 抽象 + GSVI 真实 provider + Qwen 桩（本次实现并实测）

### 18.1 这个"本地 TTS"到底是什么（实测纠正）

计划里写的 `api_v2.py` 在这个地址上**不存在**，服务是 **GSVI = GPT-SoVITS-Inference**：

| 端点 | 实测结果 |
|---|---|
| `GET /version` | 200 `{"support_versions":["v2","v2Pro","v2ProPlus","v3","v4"]}`（228ms） |
| `GET /v1/models` | `GSVI-v2 / v2Pro / v2ProPlus / v3 / v4` |
| `GET /models/v4` | 说话人 `卡提希娅_ZH`、`原神-中文-纳西妲_ZH`(中立/开心)、`弗洛洛_ZH` |
| `POST /tts` | **405**（旧版 api_v2 风格的端点不存在，别再试） |
| `POST /v1/audio/speech` | **可用**（OpenAI 兼容 `openaiLikeInfer`），本次实现走它 |

请求体形状（实测可用的最小集）：

```json
{"model":"GSVI-v4","input":"...","voice":"卡提希娅_ZH","response_format":"mp3","speed":1.0,
 "other_params":{"text_lang":"中英混合","prompt_lang":"中文","emotion":"默认"}}
```

### 18.2 两个必须记住的坑

1. **失败也是 HTTP 200**。body 是 `{"error":{"message":"请选择说话人","type":"processing_error"}}`
   或 `{"error":{"message":"参数错误"}}`，状态码完全看不出来。所以 `gsvi.py` 的成功判定是
   三条同时成立：状态 200 **且** content-type 以 `audio/` 或 `application/octet-stream` 开头
   **且** body 不是 error 信封：
   ```python
   if not _is_audio_ctype(ctype): raise TtsError(...)   # 先看类型
   detail = _error_message(body)                        # 再看 body 是不是 error 信封
   if detail is not None: raise TtsError(detail, raw=body[:200], ...)
   ```
   `_error_message` 同时容忍 content-type 谎报音频的情形（实测存在这种回包），因此**body 才是权威**。
2. **content-type 会说谎**：即使请求 `response_format=mp3`，回包也是 `content-type: audio/wav`，
   而实际字节是 `ID3` 开头的 **mp3**。所以 `TtsResult.mime` 记录服务端声明（audio/wav），
   真正判断格式要看魔数（`scripts/verify_tts.py` 就是按魔数命名的，落盘是 `.mp3`）。

**危险端点（本项目严禁调用）**：`/shutdown`、`/delete_model/{version}`、`/install_model`、`/upload`。
它们会停服或改动共享模型集，本模块里连字符串都没有出现。

### 18.3 真实延迟（本次两条证据链，同一台机器）

| 文本长度 | 第 1 轮 latency_ms / bytes | 第 2 轮 latency_ms / bytes |
|---|---|---|
| 短 14 字 | 5455 / 74924 | 4937 / 75500 |
| 中 50 字 | 9461 / 271340 | 8786 / 256364 |
| 长 198 字 | 27789 / 965420 | 28863 / 989612 |

p50 ≈ **8.8–9.5s**，p90 ≈ **24–25s**，区间 **4.9s ~ 28.9s**。
另一个实测数字：切换说话人（`原神-中文-纳西妲_ZH`）首次调用 **73.2s**（冷启动），
所以 `synthesize(timeout=...)` 的默认值给到 120s，别按 p50 给超时。
**结论：外呼场景不能同步等 TTS**，必须是"先接起、边播边合成/预合成缓存"。

### 18.4 抽象与切换

`backend/app/tts/base.py` 只有一个形状：`synthesize(text, *, voice, speed, fmt, timeout) -> TtsResult`、
`health() -> dict`（永不抛）、`describe() -> dict`。

```powershell
$env:TTS_PROVIDER = "gsvi"        # 默认，真实服务
$env:TTS_PROVIDER = "qwen-stub"   # 静音 WAV 桩
```

`get_tts_provider()` 按 `TTS_PROVIDER` 返回单例（缓存键含 provider 名 + GSVI base_url，
所以改环境变量会拿到新实例，配置不变则同一对象）；`list_providers()` 返回可用名单与各自 `describe()`。

### 18.5 Qwen 为什么只能是桩

本机没有 DashScope key，且 GitHub 不可达（`curl` 返回 000），装不了 `dsh-gsv-local` / `QwenPaw`
之类的参考实现。于是 `qwen.py` 用 `wave` 自己生成 0.5s / 16kHz / 单声道静音 WAV：
它能证明"调用路径通、mime 对、字节数对、播放器能吃"，但**它不产生语音**。
为了让这件事不可能被误认为真实实现：

* `describe()["stub"] is True`（同时有 `real: False` 和一行中文 note）；
* `health()` 也带 `stub: True`；
* `TTS_QWEN_STUB_FORBIDDEN=1` 时 `synthesize` 直接抛 `TtsError`（防上线）。

### 18.6 验收怎么跑

```powershell
cd backend; python -m pytest -q            # 基线 162 + 新增 19 = 181
python scripts/verify_tts.py               # 打真服务，exit 0 才算过
```

`verify_tts.py` 断言：mime 是音频、`bytes > 4000`、魔数是 `ID3`/`RIFF`、`latency_ms` 为正，
打印 p50/p90，音频落 `.evidence/tts/`，并**用同一个接口**跑一次 `qwen-stub` 做对比
（证明抽象是一套形状而不是两套）。测试侧不联网：pytest 里有 autouse fixture，
任何没注入 `httpx.MockTransport` 的 `httpx.AsyncClient` 会直接抛 `AssertionError`。

## 19. 语音 P0.1：分句 + 预合成 + 边播预取（本次实现并实测）

### 19.1 为什么只能这么做

GSVI 不支持流式合成：`POST /v1/audio/speech` 与 `/infer_single` 都是整句返回，OpenAPI 里
`/infer_single` 没有 streaming 字段（只有 `media_type`）。所以"首包快"只能靠**把文本变短**：
整段 198 字一次要 28.8s（本次实测 28787ms / 979820 bytes），而第一句 13 字只要 5.1s。

三个新模块（都在 `backend/app/tts/` 下，provider 层没动）：

| 文件 | 职责 | 关键不变量 |
|---|---|---|
| `segmenter.py` | 中英分句（纯函数） | 不丢字符：`''.join(segment_text(t)) == ''.join(t.split())` |
| `pipeline.py` | 有界预取 + 按序产出 + 取消 + 失败降级 | 同时在飞 <= prefetch+1；`aclose()` 后无后台任务 |
| `cache.py` | 内存 LRU（32 条 / 10 分钟 TTL） | 只缓存成功；命中 `latency_ms=0` 且 `cached=True` |

### 19.2 分句规则（`segment_text`）

* 断在 `。！？；…`、ASCII `.!?;`、换行；标点归前一句，连续标点一起吞（"好！！！" 是一块）；
* `3.14` / `e.g` 这种 ASCII 句点后面紧跟字母数字时不断句（否则会把小数点切开）；
* `min_chars=2` 判的是**内容长度**（去掉标点后），所以 "好。" 只有 1 个内容字，会被并进下一句；
  纯标点块（"……"）并进前一句——**并，不丢**；
* `max_chars=80`：超长句先在 `，,、` 二次切，窗口内没有可切点就硬切；
* 纯空白/纯标点文本返回 `[]`（没有可播报内容），这是唯一"输出比输入短"的合法情形，测试里写明了。

### 19.3 实测：首包 28.8s -> 5.1s

`python scripts/verify_tts_pipeline.py`（198 字 / 6 句，真打 GSVI）：

| 方式 | 首块 | 总时长 | 备注 |
|---|---|---|---|
| ① 整段一次 `synthesize` | **28787ms** | 28787ms | P0 行为 |
| ② pipeline（prefetch=2） | **5085ms** | 43740ms | 首块 = 基线 17.7% |
| ③ pipeline 第二次 | **1ms** | 1ms | 6/6 命中缓存，0 次合成调用 |

单句 `latency_ms`（②那轮）：5084 / 28279 / 28285 / 27568 / 15451 / 15422，字节 72k / 325k / 362k / 64k / 123k / 56k。
音频落 `.evidence/tts/pipeline_*.mp3`；③ 拼出来的音频与 ② 逐字节相同（顺带证明缓存没串味）。

### 19.4 预取深度的取舍（默认 2，代价也写在这里）

默认 `TTS_PIPELINE_PREFETCH=2`，含义是"第 i 块被消费时，i+1..i+2 已在后台合成"，同时在飞
**最多 3 路**。为什么是 2：一句的合成时间（5~28s）远大于它的播放时长量级，1 步预取只够把"下一句已经在做"
变成常态，2 步才能在下一句偏长时仍留一段缓冲。

代价必须说清：②那轮**总时长 43.7s > 整段 28.8s**。单卡 GSVI 上同时 3 路请求会排队/争用，总吞吐不会
因为并发而提升。所以这三个数字的交易是"首包 5.7 倍改善，换总时长 +52%"，不是"整体更快"。
总时长优先（离线批量预生成）就把 `TTS_PIPELINE_PREFETCH` 设成 0 或 1。

> 事故备注：验收通过后再跑一次 prefetch=0/1/2 的对比扫描时，26.10.87.97:8000 变成**不可达**
> （`/version` 超时，TCP 8000 关闭）。是否与"3 路并发"有关**没有证据**（我无法登录那台机器），
> 但建议先用 `TTS_PIPELINE_PREFETCH=1` 观察；服务恢复后重跑 `python scripts/verify_tts_pipeline.py` 复核。

### 19.5 取消（barge-in）为什么不留后台任务

`speak()` 是 async generator，在飞任务放在 `tasks` 字典里，`finally` 里做两件事：
**先 `cancel()`，再 `gather(..., return_exceptions=True)` 等它们真的结束**，然后清空字典。
只 cancel 不等，任务还会在事件循环里跑一步；等过之后 `asyncio.all_tasks()` 里只剩调用者本人。
测试钉死这一点（`backend/tests/test_tts_pipeline.py::test_aclose_cancels_every_in_flight_synthesis`）：

```python
    assert alive == 1, f"取消后仍有 {alive - 1} 个后台任务存活"
    assert cancelled >= 2, provider.cancelled
```

### 19.6 失败降级：不静默跳过

某句失败时先 yield 已成功的块，再抛 `TtsPipelineError`（`TtsError` 的子类），带
`failed_index` / `text` / `total` / `cause`。**绝不跳过**：跳过会让播报少一句而没人知道。
上层要恢复可以按 `failed_index` 换文案或转人工，不用重播整段。

### 19.7 验收怎么跑

```powershell
cd backend; python -m pytest -q                    # 基线 181 + P0.1 新增 63 = 244 passed
python scripts/verify_tts_pipeline.py              # 打真服务，exit 0 才算过
```

测试同样不联网：`httpx.AsyncClient` 没有注入 `httpx.MockTransport` 就直接 `AssertionError`；
分句/预取/取消/缓存全部用可控延迟的假 provider，没有一处真 sleep 4 秒。

## 20. 双平台事实与取舍（Windows 跑通 → Ubuntu 要能跑）

这一节不是"顺便支持一下 Linux"，而是把**只在 Windows 上成立**的 6 处假设逐条拆掉，并写清楚
哪些是改代码解决的、哪些只能写成文档让人别踩。

### 20.1 生成的 `.mcp.json`：把 MCP server 绑到"跑后端的那个解释器"

事实（§12 已实测，别重探）：SDK 用**后端进程的 cwd** spawn `.mcp.json` 里的 MCP server。原来的配置
把 `command` 写成裸 `python` —— Windows 上 PATH 里几乎总有它，Ubuntu 上常常只有 `python3`。
后果不是"少个工具"，而是 ask / agents / cordis **三块功能一起哑掉**，而且失败只出现在 SDK 日志里
（前端看到的是"模型不提问了"）。

取舍：**不在 `.mcp.json` 里塞 `python3`**（那只是把 Windows 弄坏），也**不做 `command` 的 shell
shim**（多一层进程、多一处平台差异）。改成生成：

- `backend/app/mcp_config.py`：`render_mcp_config(interpreter=sys.executable, backend_dir=...)`
  返回与样例同结构的 dict（三个 server，`args` 仍是**相对仓库根**的路径，`requestTimeoutMs`
  保持 960000 / 360000 / 60000，超时梯队一个数都没动）；
- `Runtime.start()` 调一次 `write_mcp_config()`：`mkstemp` + `os.replace` 原子替换，**内容逐字节相同
  就不重写**（mtime 不变，编辑器不跳），写成功打一行 info（含解释器绝对路径）；
- 仓库里入库的是可读样例 `.mcp.json.example`，真正的 `.mcp.json` 进 `.gitignore`。

为什么这是"最脆的一处"：它是唯一一处**平台差异表现为功能整体消失**的地方。所以验收不看
"文件长什么样"，看三条 MCP 验收脚本是否真的 ALL CHECKS PASSED（`verify_ask` / `verify_subagents` /
`verify_cordis`）—— 生成的配置能让 MCP 真起来，才算改对了。

副作用（好的）：`.mcp.json` 里再也不会出现"我这台机器能跑、你那台不能"的路径；`sys.executable`
就是后端自己，版本天然一致。

### 20.2 `scripts/*.sh`：行为对齐 ps1，允许两处刻意不同

五个 bash 等价物：`dev.sh` / `stop-dev.sh` / `run-backend.sh` / `run-frontend.sh` / `run-verify-all.sh`。
全部 `#!/usr/bin/env bash` + `set -euo pipefail`（`run-verify-all.sh` 只 `-uo`，它要让五个脚本都跑完），
全部 LF 换行，开头都写了 `chmod +x scripts/*.sh`（执行位在 Windows 上提交不了）。

两处与 ps1 不同，都是刻意的：

1. **`--reload` 默认开**。Windows 沙箱里它依赖 multiprocessing 命名管道会反复崩，所以 `dev.ps1`
   默认不加；Linux 没这个限制，热重载是白拿的（`--no-reload` 可关）。
2. **`stop-dev.sh` 只按端口杀**（`lsof -ti:PORT`，退 `fuser -n tcp`），不读 `.dev-logs/pids.json`。
   pid 文件在"后端自己 reload 换了子进程"之后本来就是错的，端口是真的。

诚实边界：**这五个脚本没有在 Linux 上实跑过**（本次环境是 Windows，bash 起不来）。做过的检查是
语法层面 + 结构层面，见 20.4。

### 20.3 CPU 真值探测：平台分支 + "拿不到真值就跳过"

`verify_cordis.py` 原来用 `Get-CimInstance Win32_Processor` 取核数 —— 这条在 Ubuntu 上必然失败，
于是 `truth["cpu_count"]` 只剩 `os.cpu_count()`，一旦它也返回 None，断言就**假红**。

现在：

- `detect_cpu_count(platform=sys.platform)` 是纯函数：Windows 走 CIM，Linux 读 `/proc/cpuinfo` 的
  `processor` 行；两个来源（含 `os.cpu_count()`）都保留成**集合**，容器里 4 vs 16 这种分歧不会误判；
- 两边都取不到时返回空集合，调用方打印
  `skip: 无法取得本机 CPU 核数（不影响其它断言）` 并**跳过**这条断言 —— 拿不到真值不等于被测方是错的；
- 三条单测钉住 win32 / linux 两个分支（互相禁止对方的分支被调用）+ 跳过路径（`checker.failures` 必须为空）。

### 20.4 本次没做到的（别当成已验证）

1. **`bash -n` 没跑成**。Git Bash 在 workspace-write 沙箱里起不来
   （`fatal error - couldn't create signal pipe, Win32 error 5`，与"受限模式禁命名管道"同源），
   WSL 未安装。替代检查：LF-only、shebang、`set -euo pipefail`、去掉字符串/注释/heredoc 后的
   引号与 `if/fi`、`for|while|until/done`、`case/esac`、`{}` 配平，五个脚本全过。
   **这不等价于 `bash -n`**：真到 Ubuntu 上第一件事是跑一遍 `bash -n scripts/*.sh`。
2. **`pycordis` 腿仍未验证**。它只支持 Linux/macOS（`os.pipe()+pass_fds`），Windows 上永远测不到；
   Ubuntu 上 `pip install pycordis-sdk` + `CORDIS_BACKEND=pycordis` 才是它第一次真跑。
   跨平台默认仍是 Node sidecar（`verify_cordis.py` 现在断言的也是 sidecar）。
3. **`.sessions/` 不跨平台搬**：索引存绝对 jsonl 路径、目录名含 cwd 编码。换机器就重新开，
   或只搬 `*.jsonl` 并接受索引重建。
4. **`frontend/.npmrc` 的 `exec-compat.cjs` 预加载**是 Windows 沙箱 workaround，Linux 上无害但没必要；
   按要求**只写文档不改代码**（改它没有构建收益，却会把 Windows 那台弄坏）。

## 21. 本地外呼演练（Call Rehearsal）：不需要电话账号就能把外呼编排跑通（P1，已实现+实测）

外呼最容易出错的不是"能不能合成语音"，而是**编排**：说到一半被打断怎么办、按了没配过的键怎么办、
一直没人按键怎么收尾、挂机之后还会不会继续念下一句。这些不需要电话账号就能验，只要把**传输层**
收成一个可替换的协议。

```
外呼话术(声明式) ──► RehearsalRunner ──► CallChannel(协议)
                          │                 ├─ SimulatedChannel（本期：本地模拟 DTMF/静音/挂机/播放）
                          └─ TtsPipeline    └─ TwilioMediaChannel（P2 再实现，同一协议）
```

四个模块：`backend/app/voice/{script,channel,rehearsal,log}.py`（+ `__init__.py`）。
验收脚本 `scripts/verify_call_rehearsal.py`，测试 `backend/tests/test_voice_rehearsal.py`（不联网）。

### 21.1 换传输层只需要满足 CallChannel 这五条语义

P2 写 `TwilioMediaChannel`（或任意 SIP 网关适配器）时，**话术与编排一行都不改**，但下面每一条都
必须逐条满足，否则上层行为会静默变形：

1. `async play(audio: bytes, mime: str) -> None` —— 把音频推给对端，**播放结束才返回**（不是"推完
   就返回"）。期间收到按键必须**立刻**打断：抛 `PlaybackInterrupted(digit, kind="dtmf",
   at_ms=..., played_ms=...)`，不能等整段播完再上报 —— 否则"说到一半被打断"永远测不出来。
2. `async wait_event(timeout_ms: int) -> ChannelEvent` —— 等一个事件，最多等 `timeout_ms`；
   **等不到就返回 `kind="timeout"`，不是抛异常、也不是返回 None**（超时是正常业务分支，不是错误）。
   `kind` 固定为 `dtmf` / `silence` / `hangup` / `timeout`；`digit` 只在 dtmf 时非空；
   `at_ms` 是"这件事发生在通话第几毫秒"。
3. `async hangup() -> None` —— 结束通话并把挂断推给对端；可重复调用，不抛异常。
4. `def subscribe(cb) -> None` —— 事件旁路一份给旁听者（日志/前端）。可以空实现，但签名要留，
   否则 P2 想旁路事件时会被迫改协议。
5. `async aclose() -> None` —— 释放传输资源（关 WebSocket / 停媒体流），不改变"通话已结束"这个事实。

两条隐含要求，P2 必须自己扛住：`play()` 必须**可取消**（barge-in 时上层会关掉 pipeline，play 不可
取消就会继续往对端推音频）；`wait_event()` 的超时必须按**真实墙钟**算（Simulated 用虚拟时钟是因为
它要把 8 倍速演练折算回去）。

### 21.2 话术是数据：`CallScript` / `CallStep`

`CallStep{id, text, wait_for, timeout_ms, retry, on_dtmf, on_timeout, on_retry_exhausted, next}`，
`CallScript{id, steps, start_id}`，`validate()` 是纯函数。校验失败抛 `CallScriptError`，消息带
**具体位置**（`steps[1](id='menu').on_dtmf['1'] -> 'ghost' 指向不存在的 step id（可用：[...]）`），
因为"校验失败"这句话没有任何可操作性。规则：step id 唯一、start_id 存在、所有跳转目标存在、
`on_dtmf` 的 key 必须是**单个字符**、`timeout_ms > 0`、`retry >= 0`、`text` 非空。

**为什么多了一个 `next`**：只靠"分支 + 声明顺序"不够。没有显式终止符时，两个分支（例如"确认"和
"改期"）都会顺着声明顺序往下串，把后面的步骤全部念一遍。所以：`next=None`（默认）= 按声明顺序走
下一步、最后一步即结束；`next=END_STEP`（`"end"`）= 立即结束；`next="<id>"` = 显式跳转。

### 21.3 边播边合成 + barge-in 取消

每步"取一个 SpeechChunk 就 `channel.play()` 一个"，不整段合成；"首音频延迟"因此是**第一句**合成完
的时间。`play()` 抛 `PlaybackInterrupted` 时 runner 立刻 `await stream.aclose()`：`TtsPipeline`
的 `finally` 会 cancel 掉已预取但还没播的句子任务并 `gather` 等它们落地 —— 所以"打断了还在烧 GPU"
不会发生，事件流里记着 `interrupted_digit` / `interrupted_at_ms` / `played_ms`。

分支规则（runner docstring 逐条对齐）：

* `wait_for="none"` —— 说完按声明顺序 / 显式 next 走；
* `wait_for="dtmf"` —— 播完等事件：命中 `on_dtmf[digit]` 跳转；**没匹配上**的按键 / `silence` /
  `timeout` 都算"这次没听明白"→ 重放本步（`retry` 次）→ 耗尽后走 `on_retry_exhausted`（未配置时
  退 `on_timeout`；都没配就 `channel.hangup()` 收尾，outcome=`timeout`）；
* 播放中收到按键（barge-in）：本步声明了 `wait_for="dtmf"` 且命中 `on_dtmf` 就**立即跳分支**，
  否则只把 digit 记进 `digits` 并继续（不吞掉按键，也不假装它匹配上了）；
* 任何时刻 `hangup`（播放中或等待中）→ 立即收尾 outcome=`hung_up`，后面一步都不执行；
* 编排层任何异常收敛成 outcome=`error`（`CancelledError` 除外，不能吞取消），原因写进
  `CallResult.error` —— 通话进程必须活着。

`CallResult{call_id, script_id, started_at, ended_at, duration_ms, first_audio_ms, steps[], digits,
outcome, error}`；每个 step 记 `{step_id, text, first_audio_ms, playback_ms, interrupted_digit,
interrupted_at_ms, digits_collected, matched_next, attempts}`。`playback_ms` 是**媒体时长**（与
playback_speed 无关），可直接拿去对账。

### 21.4 SimulatedChannel：虚拟时钟是刻意的

* `estimate_duration_ms(audio, mime)` 纯函数：WAV 用 `wave` 读真实帧数/采样率，其它（mp3）按
  128 kbps 估 = **16 bytes/ms**；空音频 0；WAV 头坏掉时退回按字节估，绝不抛异常；
* `playback_speed`（演练默认 8.0）把**等待时间**除以倍数；事件与超时里的毫秒数都是**虚拟媒体时间**，
  所以 8 倍速跑出来的 `playback_ms` 与 1 倍速一致，断言不依赖机器速度；
* 事件 `(kind, digit, at_ms[, anchor])`：`anchor="call"`（默认，从通话开始算）/ `"play"`
  （从当前 play 开始算，"播到 100 ms 时按键" = 打断）/ `"wait"`（从当前 wait_event 开始算，
  "开始等人 200 ms 后按键"）。`at_ms=None` = 紧跟前一个事件。**验收脚本一律用 play/wait 锚点**，
  否则事件时刻会随 TTS 速度漂移，stub 与真机就得写两套脚本；
* 诚实边界：Windows 定时器粒度约 15 ms，高速演练时"第 100 ms 被打断"实际可能在虚拟 200 ms 才被发现
  —— `at_ms`（事件到期）与 `played_ms`（实际停止）两个数都记在事件流里。

### 21.5 事件流：`.evidence/call/<call_id>.jsonl`

每行一个 JSON，事件名固定：`step_start / step_audio_first / step_end / dtmf / silence / timeout /
hangup / error / call_end`。每行必带 `ts_ms`（相对通话开始的毫秒，**单调不减**，同一毫秒内多事件也
不许回退）、`event`、`call_id`；`call_end` 唯一且在最后。逐行 flush：演练中途进程被杀，已经发生
的事件必须还在磁盘上。`CallLogger` 同时把事件留在内存（`logger.events`），测试直接比内存与文件一致。

### 21.6 怎么验收（本轮实测）

```powershell
cd backend; python -m pytest -o addopts="-p no:cacheprovider"   # 251 基线 + 44 新增 = 295
python scripts/verify_call_rehearsal.py --tts stub              # 离线，exit 0
python scripts/verify_call_rehearsal.py --tts gsvi              # 真机，exit 0
```

退出码：**0** 全部断言通过；**1** 有断言失败；**2** 环境不可用（GSVI 不可达 / 桩被
`TTS_QWEN_STUB_FORBIDDEN=1` 禁用）—— "没验过"和"验过但不通过"必须区分开。

三个场景（A 正常按键 / B 打断+超时 / C 挂机）在 stub 上实测：A `greet->menu->confirm` completed；
B 第 1 步播到 130 ms 被打断（`interrupted_digit=1`、pipeline 被 aclose、无残留任务），第 2 步
attempts=2 后走 `on_retry_exhausted=wrapup`；C `outcome=hung_up` 且只执行 1 步。真机 GSVI（1.0 倍
速）首音频延迟：greet 10489 ms / menu 10419 ms / confirm 10128 ms（单句 10 s 量级，与 §18.2
"不能流式"一致）。

### 21.7 本次没做到的（别当成已验证）

1. **TwilioMediaChannel 不存在**。P2 要写的是它；本节只保证协议语义写清楚了，没有任何一行 Twilio
   代码被跑过（没有账号）。
2. **SIP/RTP 未接触**。`estimate_duration_ms` 只认 mp3/wav；真实媒体流是 20 ms 一帧的 PCM，
   P2 应按帧数计时长，不要沿用字节估算。
3. **"静音检测"是脚本模拟的**，不是真 VAD。真实对端 silence 要网关侧能量检测，
   `ChannelEvent(kind="silence")` 就是给它留的位。
4. **沙箱里 `tempfile.mkdtemp` 建的目录不可用**（建得出、写不进、也删不掉）：pytest 的 `tmp_path`
   与本轮最初 `mkdtemp(dir=tests)` 都失败。测试改成把 JSONL 直接写在 `tests/` 下、结束即删；
   演练证据用 `Path.mkdir(parents=True)` 建目录就正常。另外 DSH 沙箱对**目录删除**有 Everyone 的
   deny：受限会话里创建出来的目录删不掉，只能由非受限的一侧清理。
### 21.8 修复：合成期间"聋"——长播报下的挂机/按键盲区（本轮返工）

复核时从 C 场景的事件流里抓到真问题：

```
{"ts_ms": 1,    "event": "step_start",       "step_id": "intro"}
{"ts_ms": 9221, "event": "step_audio_first", "first_audio_ms": 9220, "bytes": 70892}
{"ts_ms": 9329, "event": "hangup",           "during": "playback", "at_ms": 100, "played_ms": 108}
```

**对方第 100 ms 就挂机了，我们第 9220 ms 才知道。** 旧实现只有 `channel.play()` 里那一条 barge-in
通道，`wait_event()` 要等播放结束才被调用 —— 于是"合成的那 9 秒"完全聋：挂机、按 9 转人工、按 1 选
时段，全都要等第一块音频出来才被发现。真机上的代价很具体：对方已经挂了，我们还在花 9 秒合成（白烧
算力），对方那头听到的是 9 秒哑音（真实外呼里会被当成故障）。

修法（`rehearsal._speak_and_play`）：每步一开始就 `create_task(channel.wait_event(timeout_ms))` 挂
**看门狗**，与 `__anext__()` 取下一块音频用 `asyncio.wait(FIRST_COMPLETED)` 抢，**事件永远优先采纳**。
两个容易踩的细节：

1. **采纳顺序必须先事件、后音频块**。两个任务常在同一个循环 tick 里同时完成，先播块就会把已经到手的
   按键（尤其 silence / 未匹配按键）当成没发生过 —— 单元测试第一版就是这么红的。
2. 步骤结束时在飞的 chunk / 事件任务一律 `cancel()` + `gather(return_exceptions=True)`，一个都不许漏。

语义决定（都写进 `rehearsal.py` 模块 docstring）：

* 合成期收到 `hangup` → 立刻 `aclose()` 掉 pipeline（取消在飞合成）并收尾，`outcome="hung_up"`；
* 合成期收到 `dtmf`，本步 `wait_for="dtmf"` 且命中 `on_dtmf` → 立刻停合成、走分支；
* 合成期收到 `dtmf` 但本步 `wait_for="none"` → **记账后继续播完**（不吞按键，也不截断这段播报）；
  播放期被打断因为没有剩余音频可续，按原语义"本句到此为止、继续下一步"，但 `interrupted_digit`
  照样记账（播放确实被截断了，与这步接不接按键无关）；
* **合成/播放期的 `timeout` 不消耗重试预算**：那段时间根本没有"等"这回事，否则一句 9 秒播报配 1.5 秒
  超时会被立刻判成"没人按键"而重放（A/B 场景当场全错）。真正的等按键窗口仍是"播完之后"那一次
  `wait_event(timeout_ms)`，语义与修复前一致。

事件流新增两个字段，是排查这类问题时唯一有用的信息：

* `during`：`synthesis` / `playback` / `listen` —— 我们**在哪个阶段**发现的；
* `detected_ms`：我们发现的时刻（步骤相对毫秒）；配合 `at_ms`（对方动作时刻）就能直接读出
  "对方 100 ms 挂机、我们 25 ms 就发现了"。

模拟通道跟着改了两处（都不属于传输层契约，P2 不需要实现）：

* `begin_step(step_id)` 可选钩子 + `anchor="step:<id>"` 预设事件：现在每步一开头就有看门狗，
  `anchor="wait"` 会被**第一步**的看门狗抢走，想表达"对方在菜单那一步按键"必须按步骤定位；
* 播放期间（`_playing > 0`）`wait_event()` **不再抢事件**：这段时间由 `play()` 交付（barge-in），
  否则同一个按键可能被两个消费者分走，打断时刻就变成随机数。

验收（本轮实测）：`295 passed`（251 基线 + 44 语音演练；新增 6 条针对合成期事件的用例：合成期挂机 /
合成期命中按键 / 合成期未匹配按键 / 无任务泄漏 / timeout 不烧重试 + 经典等待窗口路径）；
`--tts stub` 与 `--tts gsvi` 均 exit 0；真机 C 场景 `hangup during="synthesis" at_ms=100`，
`detected_ms` 与 100 ms 同量级，而首音频要 9 s 之后 —— 修复前后的差距就是这 9 秒。

## 22. 语音引擎已抽离为 plugins/voice（P0，本次实现并实测）

语音能力不再放在核心 `app/` 下，而是独立插件目录：

    backend/plugins/__init__.py
    backend/plugins/voice/__init__.py
    backend/plugins/voice/engine/__init__.py
    backend/plugins/voice/engine/tts/     # 原 backend/app/tts，原样搬入
    backend/plugins/voice/engine/voice/   # 原 backend/app/voice，原样搬入

- 导入路径统一为 `plugins.voice.engine.tts.*` / `plugins.voice.engine.voice.*`；
  uvicorn 从 `backend/` 起，能直接 import `plugins`。
- **纯搬家**：文件内容基本原样移动，只改 import 路径（`tests/test_tts.py`、
  `test_tts_pipeline.py`、`test_voice_rehearsal.py` 与三个 `scripts/verify_*.py`），行为零变化。
- `backend/app/tts`、`backend/app/voice` 已删除，**不留兼容 shim**；`backend/app/main.py`
  本来就不引用语音代码，核心零改动。
- 核心不得反向依赖：`grep -r "plugins.voice" backend/app` 为空。
- 插件默认不启用、不依赖 FastAPI（标准库 + httpx），单独运行方式见
  `backend/plugins/voice/README.md`。

验收（本轮实测）：`cd backend && python -m pytest` -> `295 passed`；
`python scripts/verify_call_rehearsal.py --tts stub` -> exit 0（A completed / B completed / C hung_up）；
`python scripts/verify_tts_pipeline.py`（GSVI 在线）-> exit 0，首块 4796 ms（单发基线 28133 ms）；
GSVI 不可达时脚本优雅失败（打印原因后退出，不挂起）。


## 23. 语音 MCP 插件（P1）：外呼能力以一个独立 stdio MCP server 的身份接进来（本次实现并实测）

前面 §21 证明的是"编排层能在本地跑通"，§22 证明的是"引擎能被单独 import"。这一节补上第三块：
**模型要能自己拨号**。做法不是给后端加一个 HTTP 接口让模型去 POST，而是把外呼做成一个
**独立的 MCP server**（`backend/plugins/voice/server.py`）—— 与 `ask` / `agents` / `cordis`
同一种形态（stdlib 手写、NDJSON/stdio、一行一条 JSON-RPC），于是它天然只在 `outbound` 模式的
`.mcp.json` 快照里出现（契约 §3.9 的三种模式挂载表）。

### 23.1 交付物与分层

    backend/plugins/voice/
      __main__.py     # python -m plugins.voice → stdio server；VOICE_ENABLED=0 时打一行原因 exit 0
      server.py       # MCP 协议外壳 + 六个工具 + 常驻事件循环线程 + 授权闸门
      calls.py        # 通话会话管理器（进程内字典 + 每通一个后台 asyncio.Task 跑 RehearsalRunner）
      approval.py     # HMAC-SHA256 令牌校验 + 一次性 nonce（内存 LRU 1000）
      engine/**       # 已有引擎（tts / voice），本层一行都没改

六个工具：`initiate_call(to, brief, opening_text?, approval_token)` /
`continue_call(call_id, text?)` / `speak_to_user(call_id, text)` /
`end_call(call_id, farewell?)` / `call_status(call_id)` / `list_scripts()`。
返回体一律是"一段 JSON 文本"（`content[0].text`），失败时 `isError:true` 且正文是
`{"ok":false,"error":{"code":…,"message":…}}` —— 模型能读懂、程序能分支。

### 23.2 两个不显然的实现决定

1. **事件循环放在独立线程里**（`server.Runtime`）。MCP 是同步的一行一答循环，而一通电话是长期
   存在的 asyncio 任务。如果只在工具调用时 `run_until_complete` 一下主循环，通话就只在"模型发
   工具调用"的那几毫秒里推进，`asyncio.sleep` 到点后一次性快进 —— 播放时长、等按键窗口、
   `last_event_at` 全部失真。所以：常驻循环线程 + `run_coroutine_threadsafe(...).result(t)`。
   实测通话按墙钟推进（`call_status.duration_ms` 与真实时间一致）。
2. **`_DeferredHangupChannel` 把 hangup 推迟到整通结束**。`RehearsalRunner.run()` 收尾必调
   `channel.hangup()`（一次 run = 一次通话），而 `SimulatedChannel` 挂机后 `play()` 直接抛
   "通话已结束"。本层一次 run 只是**一段**（话术段 / 每一次注入发言），所以包装层把
   hangup/aclose 记成"本段结束"，真正的挂机由 `CallSession._finish()` 调 `real_hangup()`。
   这是唯一一处对传输层语义的推迟，引擎一行未改。
3. **一个 call_id 一个 JSONL**，逐段追加。`CallLogger.start()` 会 `open(...,"w")` 并重置相对
   时钟，所以段内用 `_SharedLogger` 把 start/close 压成空操作；会话级事件（`call_start` /
   `turn_queued` / `turn_end` / `segment_end` / `awaiting` / `call_end`）由 `CallSession` 自己发。
   `call_end` 只出现一次，`ts_ms` 全程单调不减（有测试钉住）。

### 23.3 授权令牌：后端签、插件验，两边必须逐字节一致

    v1.<payload_b64>.<sig_b64>

* `payload_b64` = urlsafe_b64(`{"to","brief_hash","exp","nonce"}` 的 UTF-8 JSON)**去掉 `=` 填充**；
* **签名对象是 `payload_b64` 这段 ASCII 文本本身**，不是解码后的 JSON —— 校验侧据此不需要
  "重新序列化再比签名"。别小看这条：键序 / 空格 / Unicode 转义写法任何一个不同，重序列化就对不上，
  而两边都觉得自己没错；
* `exp` 是 Unix 秒（120 秒，由签发侧掌握）；`nonce` 一次性，插件侧 `NonceStore(1000)` 记用过的；
* `brief_hash` = `sha256(`json.dumps(brief, sort_keys=True, separators=(",",":"), ensure_ascii=False)`)`。

实测互通（本次双向验证）：后端 `app/voice_approval.py` 的 `VoiceApprover.issue()` 签出的令牌，插件
`plugins/voice/approval.verify_token()` 能验；反过来插件 `make_token()` 签的令牌后端 `verify()` 也认，
`brief_hash` 两边逐字节相同。`scripts/verify_voice_mcp.py` 层 1 的最后一项就是这个互通检查
（后端模块不存在时打印 INFO 跳过，不影响层 1 结论）。

**fail closed**：没有 `VOICE_APPROVAL_SECRET`（含空串/纯空白）时一律拒绝，连"试一次"的机会都没有。

### 23.4 注册到 MCP 配置（首次真正挂载 voice 时的写法）

`.mcp.json` 的 `command` 必须是解释器绝对路径（§20 的老坑），`args` 写**相对仓库根**的脚本路径，
所以推荐用 `__main__.py` 的路径形态（它会把 `backend/` 塞进 `sys.path` 再按包导入，
没有包上下文也能跑）：

    "voice": {
      "command": "C:/…/python.exe",
      "args": ["backend/plugins/voice/__main__.py"],
      "env": {"VOICE_APPROVAL_SECRET": "…", "TTS_PROVIDER": "gsvi"},
      "requestTimeoutMs": 120000
    }

MCP 子进程的 cwd 是**后端进程的 cwd**（不是 session 的 cwd，见 §12.2 坑 1），后端启动时已钉在
仓库根，所以上面这个相对路径成立。`env` 是"额外注入/覆盖"，不是替换。

### 23.5 半双工：`continue_call` 能做什么、不能做什么

模拟通道没有 ASR，所以产品上把它定成**回合制半双工**：我方说一句 → 停 → 等一句 → 再说。

能做的：

* `continue_call(call_id, text)`：把 `text` 作为**下一句**播出去，**播完**（含被打断）才返回，
  返回 `{status, transcript_tail, awaiting}`；不传 `text` 就只是回读状态，不产生新回合；
* `speak_to_user(call_id, text)`：往队列里**插一句就返回**（不等播完），用于插播提醒；
  它和 `continue_call` 共用一条队列，所以顺序是确定的；
* `end_call(call_id, farewell)`：可选先说一句告别，然后真的挂机，返回 `outcome/duration_ms/
  transcript_path`。

做不到的（不是没实现，是这一层没有对应能力，写清楚免得后面误用）：

* **不能在对方说话时说自己**：没有并发播报，也没有"打断对方"这回事；队列里的句子严格串行。
  （唯一的"打断"是通道层的 barge-in：对方在我方播报**期间**按键，会截断当前这句 —— 那是
  `SimulatedChannel` 的事件语义，不是我方主动抢话。）
* **听不到内容**：对端只有 `dtmf / silence / hangup / timeout` 四类事件（模拟通道的预设脚本），
  所以 `transcript_tail` 里 `role="merchant"` 的行只是 `[按键 1]` / `[对方挂机]` 这种**事实记录**，
  不是对方说的话。真 ASR 接进来（P2）才能有真正的 `merchant` 文本。
* **不能流式**：一次 `continue_call` 就是完整一句，没有"说一半再追加"的接口。
* **不能在话术段中途插话**：`brief.auto_script=true`（默认）时，内置话术先自动跑完（开场白→
  等按键→分支），期间的 `continue_call` 只会排队，等话术段结束才播；想要全程由模型驱动就传
  `brief.auto_script=false`（只念开场白，剩下全交给 `continue_call`）。

### 23.6 并发与生命周期

* **单进程最多 3 通并发**，第 4 通立即返回 `{"code":"too_many_calls"}` 并带上 `limit/running/
  call_ids`，**不排队**（排队会让模型以为已经拨出去了）；
* `call_id` 形如 `c-<8hex>`；已结束的通话保留最近 16 条供 `call_status/end_call` 事后查询；
* 单通最长 `VOICE_MAX_CALL_SECONDS`（默认 600s），到点自动 `outcome="timeout"` 收尾；
* 后台任务的一切异常收敛成 `outcome="error"` + `error` 字段（含 TTS 不可达），**绝不抛回 stdio**；
* 环境变量：`VOICE_ENABLED` / `VOICE_APPROVAL_SECRET` / `TTS_PROVIDER` / `VOICE_EVIDENCE_DIR` /
  `VOICE_PLAYBACK_SPEED`（默认 8×，演练用）/ `VOICE_MAX_CALL_SECONDS` / `VOICE_TURN_WAIT_SECONDS` /
  `VOICE_DEBUG_LOG`。

### 23.7 验收（本次实测）

* `cd backend && python -m pytest` → **358 passed**（基线 295 + 本层新增 42 + 同期其它子任务）；
* `python scripts/verify_voice_mcp.py --layer 1` → exit 0：六个工具在、四种不被接受的令牌分别返回
  `approval_token_missing` / `signature_invalid` / `expired` / `to_mismatch`、合法令牌真的起了一通、
  `call_status / continue_call / speak_to_user / end_call` 全通、同一枚令牌重放返回 `nonce_reused`、
  与后端 `app.voice_approval` 双向互通；证据 `.evidence/call/c-*.jsonl` 首行 `call_start`、
  末行 `call_end`、`ts_ms` 单调不减；
* `python scripts/verify_voice_mcp.py --layer 2` → exit 0（真模型一轮）：`Session.create(cwd=…,
  tools=["mcp"])` 里模型发出 `{"action":"call","server":"voice","name":"initiate_call"}`，
  `tool_execution_end` 正文带 `call_id: c-bc49feca`，且 `.evidence/call/c-bc49feca.jsonl` 真的落盘。
  模型/GSVI 不可达时脚本 **exit 2 并打印跳过原因**（与"失败 = 1"严格区分），会话的 `.mcp.json`
  用本脚本自己的临时工作区，**不改写后端生成的那份**。

## 24. 三模式门控 + 外呼授权令牌的签发侧（契约 v1.8 §3.9，本次实现并实测）

语音插件侧（server / 校验侧）见 §23；这里是**后端侧**：哪个会话挂哪些 MCP server、哪些工具，
以及"用户点了拨"之后才签发的那枚令牌。

### 24.1 模式是后端强制的，不靠提示词

| mode | 生成的 `.mcp.json` | SDK 工具 | 后端怎么强制 |
|---|---|---|---|
| `chat` | `{"mcpServers": {}}` | `[]` | 创建会话前把配置写成空对象 + `tools=[]` |
| `work` | `ask` / `agents` / `cordis` | `read,ls,grep,find,mcp` | 三个 server 写进配置 |
| `outbound` | work 的全部 + `voice` | 同 work | 第四项 `voice` 指向 `backend/plugins/voice/__main__.py` |

实测（本轮，0.0.39）钉住两件事：

* `Session.create(tools=[], cwd=<mcpServers:{}>)` → `await session.tools()` **等于 `[]`**，
  所以 chat 是"真的没有工具"，不是"模型不肯用"；
* `tools=['read','ls','grep','find','mcp']` 但配置里没有任何 server → 工具面是
  `['read','ls','grep','find']`：**`mcp` 被 SDK 自己摘掉了**。加回 `ask` 之后 `mcp` 又出现。
  也就是说 `mcp` 这个工具的生死由 `mcpServers` 决定，光在 `tools` 里写它没有用。

### 24.2 三个模块，各自只有一件事

* `app/modes.py` —— 唯一一张表 `Mode` → `{mcp_servers, tools, prompt_suffix}`。`normalize()`
  只把 `None/空白` 当 work，**不做大小写宽容**（`"WORK"` 直接 422，免得前端漂移）。
  未知值抛 `UnknownMode(ValueError)`。
* `app/mcp_config.py` —— `render_mcp_config(mode=…)` 按模式裁剪；**不传 mode = 旧行为**
  （= work 的三个 server），旧的 `test_mcp_config.py` 一行没改仍然全绿。`SERVERS` 变成目录，
  `chat` 渲染出 `{"mcpServers": {}}` 而不是"少写几个 key"。`VOICE_MCP_SCRIPT` 可改写 voice
  脚本路径（P1 换位置不用动代码）。
* `app/voice_approval.py` —— HMAC 签发/校验，**不 import FastAPI**。校验规则与
  `plugins/voice/approval.py` 逐字节对齐：签名对象是 `payload_b64` 这段 ASCII 文本本身，
  所以两边**不需要**对 payload 的 JSON 键序达成一致（只要别在签名前重新序列化）。
  `test_modes.py::test_tokens_interoperate_with_the_plugin_side_verifier` 双向验过。

提示词后缀只是补充，不是闸门：即便模型"忘了"自己在 chat 模式，它也没有工具可调。

### 24.3 并发：写配置 + `Session.create` 必须在同一把锁里

P0.5 实测：SDK 每次 `Session.create()` **重读** `<cwd>/.mcp.json`，读成快照后会话期间不再读。
于是"两个模式并发建会话"就是一次**文件竞态**：A 写完 outbound 配置还没 create，B 把文件改成
chat，A 的会话最后挂到了 B 的 server 集合上。

`SessionRegistry.get_or_create` 的处理：

* 临界区**恰好**覆盖三件事：`prepare_mcp(spec)`（原子写 `.mcp.json`）→ `self._factory(…)`
  （内部就是 `Session.create`）→ 把 entry 发布进 `self._entries`（顺手记下
  `mode` 与真实的 `mcp_servers` 快照）。锁是全 registry 一把 `asyncio.Lock`，不做 per-id。
* **为什么不拖慢正常请求**：`if session_id in self._entries: return entry` 这条**热路径在锁外**
  （锁内还有一次 double-check 兜并发首建）。所以已有会话的每一条 `POST /agent/stream`、
  `/state`、`/stats` 都不会排在某人的 `Session.create` 后面。只有"真的新建会话"才进临界区，
  而新建本来就自带一次 SDK 冷启动（数百 ms 级），多出来的只有一次
  `mkstemp+os.replace`（内容相同连写都不写）。
* 同会话换模式在这里就 409（`SessionModeConflict`），不靠路由层自觉：
  `get_or_create(sid, mode=别的)` 直接抛，路由翻成 `409 {"detail":"mode is fixed for this session;
  start a new session to switch"}`。
* 测试用两个真并发（`asyncio.gather`）+ 慢 factory（`sleep 0.02`）把窗口放大：每个 factory
  在 create 前后各读一次文件，两次都必须是自己的模式；
  `test_lookup_of_a_live_session_never_queues_behind_a_creation` 用 `wait_for(…, 0.5)` 证明
  热路径不排队。

### 24.4 外呼授权令牌（签发侧）

`POST /agent/{sid}/voice/approval` body `{"to","brief"}` →

```json
{"token":"v1.<payload_b64>.<sig_b64>","expires_at":1795449435,"to":"+8613800000000",
 "brief_hash":"sha256:513ff7dc…"}
```

* `payload = {to, brief_hash, exp, nonce}`，`brief_hash = sha256:` + sha256(键排序、紧凑分隔符的 JSON)；
* HMAC-SHA256(**VOICE_APPROVAL_SECRET**, `payload_b64`)，TTL **120s**，`nonce` 由插件侧记一次性；
* 拒绝顺序（每一层都是"不拨号"，不是"拨了再报错"）：会话不存在 404 → 非 outbound
  **409 "voice is not enabled in this mode"** → `VOICE_ENABLED=0` 或无 secret
  **409 "voice is disabled"** → 号码不在 `VOICE_ALLOWED_NUMBERS` **403**；
  空白名单 = 全部拒绝，fail closed；
* 签发侧也自己判一次过期（`verify(now=exp+1)` → `expired`）与 TTL 上界
  （拿一枚 `ttl=3600` 的令牌 → `ttl_too_long`），所以 P1 换个签发实现也不会悄悄放宽时效。

### 24.5 新增环境变量

`VOICE_ENABLED`（默认 0）、`VOICE_APPROVAL_SECRET`、`VOICE_ALLOWED_NUMBERS`（逗号分隔，空 = 全拒）、
`VOICE_MCP_SCRIPT`（voice server 脚本，默认 `backend/plugins/voice/__main__.py`）、
`MCP_CONFIG_PATH`（把生成的 `.mcp.json` 指到别处，测试用它避免碰仓库根）。
已补进 `backend/.env.example`。

### 24.6 验收（本次实测，真模型 qwen3.8-27b @ local vLLM）

* `cd backend && python -m pytest` → **358 passed**（基线 295 + `tests/test_modes.py` 20 +
  `test_mcp_config.py` +1 + 同期语音 MCP 子任务 42）；
* 三条模式各一轮真模型（`tool_end` 原文）：
  * **chat**：整轮没有任何 `tool_start/tool_end`（工具面为空），`GET /state` →
    `{"mode":"chat","mcp_servers":[]}`；
  * **work**：`mcp` 可用 —— `tool_end {"name":"mcp","is_error":false,"preview":"用户选择：…"}`
    （真走完 `ask_user` → `POST /internal/questions` → 答案回给模型）；再让它调 `voice`：
    `tool_end {"name":"mcp","is_error":true,"preview":"MCP server \`voice\` is not configured"}`；
  * **outbound**：`voice` 在配置里，真 server 起来了 —— `tool_end` 里是插件返回的结构化拒绝
    `{"ok": false, "error": {"code": "approval_token_missing", …}}`（不是"未知 server"）。
* HTTP 级（同一套代码、两个端口）：非法 mode → `422 {"detail":"mode must be one of ['chat','work',
  'outbound'], got 'turbo'"}`；approval 四条拒绝各一条 —— 非 outbound 会话 409
  `voice is not enabled in this mode`、无 secret 的实例 409 `voice is disabled`、白名单外 403
  `number is not in VOICE_ALLOWED_NUMBERS`、未知会话 404；成功一条 200，token 三段、
  `expires_at` = 签发 +120、`brief_hash` 与验收脚本复算一致。

### 24.7 还没做的（别误以为有）

* `GET /voice/audio/{call_id}/{name}`（契约 §3.9.4 的音频只读端点）不在本次范围，未实现；
* 通话三类 SSE（`call_start/call_turn/call_end`）由插件侧写事件、前端渲染，后端侧本轮只保证
  "mode 与令牌"这两个闸门；MCP 子进程没有会话级 SSE 出口，接法留给通话层那一份设计。

