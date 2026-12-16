# Cordis 插件树：可行性与代价对照（2026-12，只做评估，未动代码）

> 本文回答一个问题：**超级智能体项目要不要"跑在 Cordis 插件树上"**，以及三条路各自要付什么价。
> 所有事实均取自本机可复核的取证（npm registry / PyPI / 本仓库代码 / 运行中后端），文末给出复核命令。

---

## 0. 结论摘要

| 路线 | 一句话 | 时间 | 风险 | 对现有资产的影响 |
|---|---|---|---|---|
| **A 保持现状** | 自写 sidecar + 白名单两个只读工具 | 0 | 低 | 无（577 后端 / 222 前端测试不动） |
| **B Cordis 当"能力宿主"** | 独立 Node 进程跑真 Cordis + 白名单插件，stdio/MCP 桥给 Python | **3–5 天** | **中高**（插件=任意代码） | 桥接口不变，Python 侧几乎零改动 |
| **C 后端迁到 Cordis/Node** | 后端重写成 Cordis 插件 | **数周** | 高 | 重写 FastAPI 层，**丢掉 577 条 Python 测试** |

**建议：先留在 A**；只有当"要接的第三方插件本身就是你要的能力"时才走 B。
**不建议 C**：我们的价值在门控层（模式/权限/白名单）与 Python 业务，不在"用哪个插件框架跑"。

---

## 1. 取证（可复核，非推测）

### 1.1 Cordis 真实存在，且是活跃框架

| 包 | 最新版 | 说明 |
|---|---|---|
| `cordis` | `4.0.0-rc.14` | "Meta-framework of spatiotemporal composability"（**仍是 release candidate**） |
| `@cordisjs/core` | `3.18.1` | 上一代核心包 |
| `koishi` | `4.18.11` | 基于 Cordis 的聊天机器人框架（生态最大的 Cordis 使用者） |
| `@cordisjs/plugin-server` | `1.7.0` | HTTP server 插件 |
| `@cordisjs/plugin-http` | `1.5.2` | axios 风格 HTTP 客户端插件 |

### 1.2 DSH 自己就是一棵 Cordis 插件树

npm 上存在 DeepSeek 自家的 Cordis 插件包：

```
@deepseek-ai/cordis-plugin-loader   1.1.0   插件加载器
@deepseek-ai/cordis-plugin-include  1.1.0   配置文件 include
@deepseek-ai/cordis-plugin-group    1.1.0   插件分组
@deepseek-ai/cordis-plugin-timer    1.2.0   定时器服务
@agi-fans/dsh-tui                   0.30.0  "Library-only Cordis plugin suite for DeepSeek Harness"
beauticode-dsh                      1.0.30  "Cordis plugin: … for DeepSeek Harness Web and Desktop"
```

这解释了为什么 DSH 的第三方插件（例如本机装着的 `@linxin666/dsh-liangshen`）用 `cordis.patch.yml` 的自描述来挂载、并能向宿主的 `agentPresets` 注册表**声明 preset**——**"模式"在 DSH 里就是 Cordis 插件的一种产物**。

### 1.3 Python 侧绑定的真实约束

- **`pycordis` 不在 PyPI 上**（`https://pypi.org/pypi/pycordis/json` → **404**）——它只能从源码/仓库装，没有公开发行版；
- 它用 `os.pipe() + pass_fds`，**POSIX 专有**；本机实测：
  `AssertionError: pass_fds not supported on Windows`（`pycordis/_bridge.py:180`）；
- 因此"Python 直连真 Cordis"在 Windows 上**不可行**，在 Linux 上可行但依赖一个非 PyPI 发行。

### 1.4 我们当前的真实状态

| 检查 | 值 |
|---|---|
| `backend/app/config.py` | `cordis_enabled: bool = False`（默认关） |
| 运行中后端 `/health` | `"cordis": {"enabled": false, "backend": null}` |
| `backend/cordis/` 目录 | **只有** `sidecar.mjs`（27.6 KB），无 Cordis 运行时、无插件目录、无 `node_modules` |
| 插件白名单（两侧硬编码） | `PLUGIN_ALLOWLIST = ("system_info", "search")` |
| sidecar 自述 | "为什么自己写：pycordis 在 Windows 上起不来…换回 pycordis 只换传输层" |

**结论**：sidecar 里的 `system_info` / `search` 是**我们手写的函数**，不是 Cordis 插件。它只复制了 Cordis 的调用形状（NDJSON、`{id,tool,arguments}`、错误语义）。
**本项目跑在 `super-agent-sdk + MCP` 上，不是跑在 Cordis 上。**

---

## 2. 三条路线对照

### A. 保持现状（自写 sidecar + 白名单）

```
FastAPI ── cordis_bridge.py ──(stdio NDJSON)── sidecar.mjs
                                                ├─ system_info()  手写
                                                └─ search()       手写（多引擎聚合）
```

- **代价**：0。加一个新能力 = 在 sidecar 里写一个函数 + 两侧白名单登记 + 测试。
- **优点**：安全边界最清楚（只有我们写过的代码）；延迟极低（实测往返 0.22–2.5 ms）；无外部版本漂移。
- **缺点**：吃不到任何 Cordis 生态；每个能力都要自己实现。

### B. Cordis 当"能力宿主"（推荐给"要生态"的场景）

```
FastAPI ── cordis_bridge.py ──(stdio/MCP)── node host（真 Cordis app）
                                             ├─ @cordisjs/plugin-http
                                             ├─ @cordisjs/plugin-timer
                                             ├─ @cordisjs/plugin-group
                                             └─ 第三方插件（逐个白名单）
```

- **语言/进程**：Node 进程承载 Cordis（**Windows 也可行**——受限于 `pycordis` 的只是 Python 直连，不是 Cordis 本身）。
- **能吃到**：DSH 同源的那批插件（http/timer/group/loader/include）与 Koishi 生态；插件的 config schema、服务注入、生命周期由框架管。
- **代价（3–5 天）**：
  1. Node 宿主骨架 + Cordis app 装配（1 天）；
  2. 桥协议改造：现有 NDJSON 自定协议 → 与 Cordis 插件的调用/返回语义对齐（1 天）；
  3. **逐插件白名单 + 启动期校验**（1 天，含拒绝路径测试）；
  4. 生命周期与 FastAPI lifespan 对齐（热重载不留僵尸进程，1 天，已有 P0-4b 经验）；
  5. 文档与验收脚本（半天）。
- **风险（中高）**：见 §3。

### C. 后端整体迁到 Cordis/Node

- **代价**：数周。FastAPI 的会话/模式/权限/审计/577 条测试全部要在 Node 重写；`super-agent-sdk` 的 Python 绑定用不上，得换 JS 版或自建。
- **收益**：架构"纯粹"——真的一棵树。
- **判断**：**不建议**。这是"为了架构一致性牺牲掉全部已验证资产"。

---

## 3. 安全影响（B 路线最大的代价）

**Cordis 插件是任意 Node 代码**：可读写任意路径、开端口、发网络请求、起子进程。

| 我们现有的保证 | 插件树会怎样破坏它 |
|---|---|
| `permission=read` 会话没有任何写工具 | 插件自己写文件，与工具面无关 |
| `permission=write` 只能写仓库根内（`fs_outside_root` 拦截） | 插件绕过 `fs_server`，直接 `fs.writeFile` |
| MCP 白名单（`PLUGIN_ALLOWLIST` 两个名字） | 一棵插件树的默认语义是"装了就生效" |
| 子智能体只读、无递归 | 插件可自行调用任何东西 |

**若走 B，必须同时做到**（否则等于放弃上面四条）：
1. **逐插件登记**，永不"自动安装/自动发现"；
2. **每个插件独立子进程**（或 worker）+ 固定 `cwd` + 无网络/受限网络，崩溃不带走宿主；
3. 启动期**快照式校验**（装了什么、版本、来源），变更即拒绝启动；
4. 审计：每次插件调用记 `{plugin, args 摘要, 结果码, 耗时}`，与现有 `/health`、JSONL 事件同族。

---

## 4. 什么时候值得从 A 切到 B

满足**任意两条**再切：

1. 需要的能力**已经在 Cordis 生态里存在且被维护**（例：`plugin-http` 的重试/代理策略、`plugin-timer` 的 cron、`plugin-group` 的分组启停）；
2. 自己实现该能力的成本 > 3 天；
3. 你能接受"插件代码在进程内运行"的风险，或愿意为隔离再付 2–3 天；
4. 目标部署环境确定（Linux 服务器 vs Windows 开发机），且能接受 `cordis@4.0.0-rc` 的**预发布版本**风险。

**反例（不该切）**：只是想让"搜索/系统信息/文件读写"看起来更像插件——这三个我们已经写好且验证过，切过去是纯损失。

---

## 5. 若将来走 B：最小落地清单（不含代码）

1. `backend/cordis/host/`：Cordis app 装配（`cordis` + 白名单插件），stdio NDJSON 出口保持与今天**同一份协议**（这样 `CordisBridge` 一行不用改）；
2. `PLUGIN_ALLOWLIST` 从"函数名"改成"包名 + 版本 + 调用签名"三元组；
3. `scripts/verify_cordis.py` 增加三项断言：未登记插件不可调用、插件崩溃不影响宿主、宿主随 lifespan 起停无僵尸；
4. 保留 `CORDIS_ENABLED=0` 默认，且**默认部署不安装任何第三方插件**。

---

## 6. 复核命令（任何人可跑）

```powershell
# 1) Cordis 生态版本
python -c "import json,urllib.request as u;print(json.load(u.urlopen('https://registry.npmjs.org/cordis'))['dist-tags'])"

# 2) pycordis 是否在 PyPI（预期 404）
curl.exe -s -o NUL -w "%{http_code}`n" https://pypi.org/pypi/pycordis/json

# 3) 本项目的 cordis 状态
curl.exe -s http://127.0.0.1:8000/health   # 看 "cordis" 字段
Get-ChildItem backend\cordis               # 预期只有 sidecar.mjs
Select-String -Path backend\app\cordis_bridge.py -Pattern "PLUGIN_ALLOWLIST"
```
