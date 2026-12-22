# UI 优化实施方案（2026-12，**已与你对齐，尚未开工**）

> 用户选定的方向：**E 主题与字号 / D 顶栏与右侧面板 / C 对话区打磨 / B 会话历史**
> 主目标：**好看（视觉质感）**。附加：键盘快捷键、暗色 + 字号偏好。
> 约束：**"token 为主 + 少量自定变量"**（②档）；**允许顺手轻拆** `TopBar` / `Composer` / `Timeline` 三个子组件（不做纯重构）。
> 基线：前端 **237 passed / 12 files**，`npm run build` exit 0。

---

## 0. 现状（开工前的体检数字）

| 文件 | 大小 | 行数 |
|---|---|---|
| `src/components/AgentPlayground.vue` | 82 KB | **2115** ← 顶栏/首屏/时间线/输入框/状态条全在一个文件 |
| `src/components/SideNav.vue` | 25 KB | 757 |
| `src/components/QuestionCard.vue` | 10.5 KB | 322 |
| `src/components/UsagePanel.vue` | 11.2 KB | 310 |
| `src/components/TracePanel.vue` | 7.2 KB | 245 |
| `src/components/AgentsPanel.vue` / `CallPanel.vue` / `ToolStep.vue` | 5.6 / 4.8 / 2.2 KB | 182 / 151 / 88 |
| `src/theme/{appTheme.ts, tokenVars.ts, ThemeVars.ts}` | 2.9 KB | — |

**没有的**：会话搜索 0 · 暗色 0 · 键盘快捷键 0 · 列表虚拟滚动/分页 0 · i18n 0。
**已有**：Ant token 变量化（`tokenVars.ts` 把 ConfigProvider token 展开成 `--ant-*`）、模式徽标+筛选、三档权限 chip、DSH 风格卡片输入框、提问卡片、三个面板。

---

## 1. 设计变量体系（"token 为主 + 少量自定"的落地方式）

新增 `src/theme/saTokens.ts`，只加**一组具名的设计变量**（前缀 `--sa-`），亮/暗各一套值：

| 组 | 变量 | 用途 |
|---|---|---|
| 面层 | `--sa-surface`, `--sa-surface-raised`, `--sa-surface-overlay` | 页面底 / 卡片 / 浮层 |
| 海拔 | `--sa-elev-1..3`（阴影） | 卡片、下拉、抽屉三级 |
| 描边 | `--sa-border-subtle`, `--sa-border-strong` | 分隔线、聚焦环 `--sa-ring` |
| 代码块 | `--sa-code-bg`, `--sa-code-fg` | 等宽块 / 工具输出 |
| 状态 | `--sa-ok/--sa-warn/--sa-err` 的 bg/fg 对 | 只做语义色，不做装饰 |

规则不变：**禁止 hex 直接写进 .vue**（统一引用 `--ant-*` 或 `--sa-*`）；仍然 **禁止渐变 / 毛玻璃 / emoji / 花哨动效**；`prefers-reduced-motion` 下关闭过渡。

## 2. E：主题与字号（先做，其它三块都建在它上面）

- `appTheme.ts` 支持 `theme.darkAlgorithm` / `defaultAlgorithm` 切换；`ConfigProvider` 的 `theme` 由 `themeStore`（`src/theme/themeStore.ts`）驱动；
- 偏好存 `localStorage`：`{ mode: 'light'|'dark'|'system', fontSize: 'sm'|'md'|'lg', density: 'comfy'|'compact' }`；
- 首屏防闪烁：`index.html` 内联一小段脚本先打 `data-theme` 到 `<html>`；
- 字号三档 → 同时调 token `fontSize` 与 `controlHeight`（不是 `zoom`）；
- 设置入口：顶栏右侧一个图标按钮（`SettingOutlined`）→ 下拉：明/暗/跟随系统、字号三档、密度；
- **前置审计**：把现有 `.vue` 里凡是不走 token 的阴影/透明度/边框找出来换成 `--sa-*`（暗色不翻车的先决条件）。

## 3. 顺手轻拆（行为一字不改）

从 `AgentPlayground.vue` 抽出三个子组件，**props 进 / emits 出，不搬状态**：

| 子组件 | 承接 | 关键 props / emits |
|---|---|---|
| `TopBar.vue` | 状态灯、模式/权限只读标签、模型、面板入口、设置 | `state / mode / permission / modelLabel`；`emit('open-panel', tab)` |
| `Composer.vue` | 空态卡片 + 底部 dock 两处输入（**仍只有一份 textarea**） | `value / disabled / mode / permission / placeholder`；`emit('send') / ('perm-change')` |
| `Timeline.vue` | 回合列表、工具步骤、流式指示、空态三选一（首屏 / 记录缺失 / 加载中） | `turns / loading / historyMissing`；`emit('retry')` |

验收：**237 条测试一条不破**，加一条"子组件 props 契约"快照测试（防回归）。

## 4. D：顶栏与右侧面板（信息层级重排）

- 顶栏只留"当前会话的身份"：`模式` `权限` `模型` `状态灯` + 右侧面板开关 + 设置；
- `轨迹 / 子智能体 / 用量 / 通话` → 右侧面板 **tab 组**（`Alt+1..4` 切换）；
- 每个 tab 统一：`加载 / 空态 / 错误 + 重试` 三段（复用同一套 `PanelState` 组件——顺手把"错误态不统一"这个旧账还掉）；
- 快捷键：`Ctrl+K` 搜会话、`Ctrl+B` 折叠左侧栏、`Alt+1..4` 切 tab、`Esc` 关面板；
- 主次：整页只有一个主按钮（发送 / 停止），其余 ghost。

## 5. C：对话区打磨

- **工具步骤卡片**：状态图标（运行中转圈 / 成功 / 失败）+ 名称 + 耗时 + 参数摘要，可折叠看输出；失败态 `colorError` 描边 + 图标（**失败和成功一眼能分**）；
- **流式**：助手气泡内"正在输出"轻量指示 + 独立醒目的停止按钮；
- **代码块**：等宽 + `--sa-code-bg` + 复制按钮；长消息折叠；整轮失败可重试；
- **空态三选一**统一视觉：首屏 hero / 「历史记录已不在磁盘上」/ 加载骨架。

## 6. B：会话历史

- 顶部**搜索框**（本地过滤 + 防抖，**不新增请求**）；`Ctrl+K` 聚焦；
- 按时间**分组**：今天 / 昨天 / 本周 / 更早；
- **加载更多**（每页 50，默认只渲染第一页；157 条不再一次全渲染）；
- 每条：标题 + 模式徽标 + 时间 + 消息数；键盘上下选中、回车打开。

## 7. 里程碑与门禁

| 里程碑 | 内容 | 门禁 |
|---|---|---|
| **M0** | 修截图通道（`ego_screenshot` 反复 `CDP timeout`）+ 自定义颜色审计 | 能稳定拍出亮/暗两张图 |
| **M1** | 设计变量 + 主题/字号/密度（E）+ 轻拆三子组件 | 237 条不破；亮/暗双截图 |
| **M2** | 顶栏 + 右侧 tab 面板 + 快捷键（D） | +N 测试；截图；DOM 断言（tab 切换、快捷键） |
| **M3** | 对话区（C） | +N 测试；失败态/折叠/流式的截图各一 |
| **M4** | 会话历史（B） | +N 测试；157 条场景的"搜索/分组/加载更多"实测 |

**每一档都要过**：`npm test` 不破且新增、`npm run build` exit 0、五连 grep（hex/渐变/毛玻璃/emoji/any）**仍为 0**、亮+暗双截图。

## 7.5 Codex 风格布局 + 工作目录/项目（2026-12 追加，来自视频 `20261222_230409.mp4` 0–20s）

**视频里看到的形态（抽帧）**：左侧栏自上而下 = `新聊天`（选中即胶囊）+ 几个入口 → `项目`（文件夹 → 该目录下的会话，可"展开显示"）→ `最近`；主区是**居中的 logo + 一句大标题**；底部输入框是一条**胶囊条**：顶部有 `此计算机 | 选择项目` 两个 chip，中间 placeholder，底部 `+ | 权限 | 模型 | 发送`。

### 7.5.1 左侧栏：只放**现在真实存在**的功能

| Codex 有 | 我们有吗 | 处置 |
|---|---|---|
| 新聊天 | ✅ 有（新会话） | 放**左上角第一项**，主按钮 |
| 资料库 / 代码审查 / 插件 / 健康 / 更多 | ❌ 没有 | **不显示**（用户明确：不放假功能） |
| 项目（文件夹 → 会话） | ⚠️ 只有会话没有"项目" | **新增**：按工作目录分组（见 7.5.2） |
| 最近 | ✅ 会话历史 | 保留，改为按时间分组 |
| 设置 | ⏳ 计划里（E 主题/字号） | 放在左下角（图标） |

> 右侧面板（轨迹 / 子智能体 / 用量与上下文）是**真实存在**的，保留为右侧 tab；**不进左侧功能框**（Codex 左侧是"功能入口"，右侧是"当前会话的上下文"）。

### 7.5.2 工作目录（项目）＝ 会话级属性（**已确认：会话内固定，不可改**）

- 空会话选的不是"项目名"，而是**一个真实目录**（Codex 的「选择项目」）；会话建立后**固定**（与 mode / permission 同性质，改 → 409）；
- `POST /agent/stream` 增加 `workspace`（绝对路径，默认仓库根）；`/state` 与 `/sessions` 返回；旧会话回落仓库根；
- 后端接线：`Session.create(cwd=workspace)`；`fs` 的 `FS_WRITE_ROOT` = workspace；`shell` 的 `cwd` = workspace（且必须解析在 workspace 内）；
- 前端：composer 顶部加 `工作目录 ▾` chip → 打开**服务端目录浏览器**（已确认）：`GET /fs/browse?path=` 列子目录，点选即设；
- 侧栏 `项目` 分组 = 按 `workspace` 归并；会话行显示在对应目录下，默认显示前 5 条 + 「展开显示」。

### 7.5.3 目录外访问要「申请权限」（**已确认：所有档位可申请 · 本会话记住**）

- 默认：**所有档位都只能碰 workspace 内**（现状 fs/shell 的根从仓库根改为 workspace）；
- 越界时（fs_write/fs_edit/shell_run/read 目标在 workspace 外）→ 走 **`/internal/questions`** 弹提问卡：`允许 / 拒绝` + 「本会话记住」勾选（复用现有 HITL 通道，新造闸门为 0）；
- 批准范围受当前 permission 档限制：`read` 档只批只读、`write` 档可批读写、`full` 档可批读写+执行（用户原话："当使用的是完全权限是可以选择性申请权限"）；
- 授权记录：**写进会话状态，仅本会话有效**（不跨会话）；**不做永久授权**（否则等于在后门开一扇常开的门）。

### 7.5.4 已确认的四条决策（2026-12）

| 问题 | 决定 |
|---|---|
| 工作目录能否会话内改 | **不可改**（改 → 409） |
| 越界申请 | **所有档位都可申请**；粒度 = **本会话记住**；能力按当前档位 |
| 左侧功能框入口 | **新聊天 / 会话历史 / 设置**（三项；不放假功能） |
| 选目录交互 | **服务端目录浏览器**（`GET /fs/browse`，不打浏览器原生目录 API） |

## 8. 风险与不做的事

- **不做**：换组件库、加路由、加 i18n、做移动端（用户未选）；
- **风险**：暗色下自定色失控 → 用 `--sa-*` 集中定义，逐屏校对；
- **风险**：轻拆时把状态搬进子组件导致回归 → 只搬"展示"，状态留在 `AgentPlayground` / composable；
- **风险**：截图通道修不好 → M0 先解决，否则"好看"无法验收。
