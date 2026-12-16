"""三种模式 + 两档工作权限的门控表（契约 §3.9）：mode/permission -> MCP 服务器 / SDK 工具 / 提示词后缀。

为什么单独一个模块：一次选择同时决定三件事——生成的 `.mcp.json` 里允许出现哪些
MCP server、SDK 会话拿到哪些工具、模型被告知自己有什么能力；前端还要从
`GET /agent/{sid}/state` 把结果读回去。三者放在一张表里才不会各自漂移。

**门控是后端强制的，不靠提示词**：契约 v1.8.2 的 `chat` 只挂 `ask` 一个 server、工具面只有
`mcp`——纯对话不给读写/搜索/子智能体，但"AI 向你提问"必须留着，否则 HITL（人机确认）在 chat
场景整条断掉。没有可连的 server 时 SDK 会把 `mcp` 从工具面下掉（实测见 docs/sdk-notes §24：
`tools=[]` + `mcpServers:{}` 得到的工具面就是空数组），所以"有 mcp 工具"和"至少一个 server"
必须同时成立。
"""

from __future__ import annotations

from dataclasses import dataclass

CHAT = "chat"
WORK = "work"
OUTBOUND = "outbound"

# 契约 §3.9 的三个合法值，顺序即文档顺序（错误消息、OpenAPI 都按这个顺序展示）。
MODES: tuple[str, ...] = (CHAT, WORK, OUTBOUND)
DEFAULT_MODE = WORK

# 契约 v1.8.3 §3.9「工作权限」——与会话模式并列的第二个维度。
# read = 只读（默认，什么都不追加）；write = 额外挂 `fs` 服务器，写入范围由那个进程自己钉在仓库根内。
READ = "read"
WRITE = "write"
PERMISSIONS: tuple[str, ...] = (READ, WRITE)
DEFAULT_PERMISSION = READ
# 只有 write 权限才出现的 MCP 服务器：SDK 自带的 write/edit **不做 cwd 约束**（实测见契约 §3.9），
# 所以"工作区内修改"必须走这个自带路径校验的服务器。
FS_SERVER = "fs"
# chat + write 不是"降级成 read"，而是**拒绝**：chat 的产品承诺是纯对话、不碰文件。
# 这句话同时是 422 的 detail 原文（前端直接展示），所以写成常量。
WRITE_IN_CHAT_MESSAGE = "chat mode does not support write permission; use mode=work"

# work 挂载的 MCP 服务器：AI 反问 / 子智能体 / Cordis 插件桥（"业务 MCP" 指的就是 cordis）
# + 联网检索（契约 v1.3 P1）。search 就是"双路"里的直连那一路。
BASE_SERVERS: tuple[str, ...] = ("ask", "agents", "cordis", "search")
# outbound 在 work 之上再挂语音外呼 server（P1 提供，未就绪时后端照常写配置，该 server 起不来不影响其余）。
VOICE_SERVER = "voice"

# 有工具的模式统一用只读集 + mcp：不开 bash（会执行 shell 命令）。
WORK_TOOLS: tuple[str, ...] = ("read", "ls", "grep", "find", "mcp")

# chat 只留一条通道：ask。工具面因此是 ("mcp",) 而不是空——"能向你提问"是 chat 场景下
# 唯一被保留的动作（契约 v1.8.2 表：chat = 只有 ask + 工具面只有 mcp）。
CHAT_SERVERS: tuple[str, ...] = ("ask",)
CHAT_TOOLS: tuple[str, ...] = ("mcp",)

_CHAT_PROMPT = (
    "本会话运行在 chat 模式：只有对话能力，没有读写文件、没有联网搜索、没有子智能体、没有"
    "插件桥、没有语音（read/ls/grep/find 与 search/agents/cordis/voice 都没有挂载）。"
    "需要动手时告诉用户切到 work 模式并开新会话（模式在会话生命周期内固定）。\n"
    "唯一例外是 ask：需要用户确认、做取舍、补充只有他知道的信息时，可以（也应该）经 mcp 调用 "
    'ask 的 ask_user 向用户提问——调用形状 {"action":"call","server":"ask","name":"ask_user",'
    '"arguments":{"question":"...","header":"...","options":[{"label":"...",'
    '"description":"..."}]}}。宁可提问也不要替用户假设答案：猜错再改的代价比问一句大。'
)
# 决策 A（docs/plan-subagents.md §0.6.5 的实测结论）：SDK 只把 mcp 这一个网关工具交给模型，
# 服务器名和工具名**不在模型的工具清单里**，必须先 action=list/describe 才看得到 ——
# "按 description 自主路由"因此不成立（实测首调命中 1/4、16 回合里 7 个根本没调工具）。
# 所以渠道清单必须写进系统提示：这是让它知道"往哪个 server 送哪次调用"的唯一入口。
# 三件事缺一不可：①两个渠道的 server key 与 tool name；②调用形状；③禁止编造检索。
_CHANNELS = (
    '可用联网渠道（都经 mcp 工具调用，调用形状 {"action":"call","server":<key>,'
    '"name":<tool>,"arguments":{...}}）：\n'
    '- server "search" / tool "web_search_fast"，arguments {"query":"...","max_results":5}：'
    "单点事实、最新单条信息（某个数是几、今天的天气、刚发布的公告）。一次查询返回一组结果，"
    "不需要交叉核对时它就是最短的路。\n"
    '- server "cordis" / tool "execute_cordis_tool"，arguments '
    '{"name":"search","arguments":{"query":"...","max_results":5}}：多源交叉核查——需要 ≥2 个'
    "独立来源互相印证、或需要把多个来源链接并列给用户时用；它并发查多个不同的搜索引擎，"
    '返回体里的 results[].engines / cross_engine_hits 会告诉你"哪几条被几个引擎同时命中"，'
    "skipped 会告诉你哪个引擎没成（engine + code + reason）。\n"
    "两个渠道的返回体都带 ok 字段：ok 为 false 表示这次**没有**检索成功（error.code 说明原因），"
    "此时不得声称已检索/已核对；某个引擎被 skipped 时，剩下的结果仍然是真的，只要如实说明"
    "覆盖范围（例如「只有一个来源返回了结果」）。\n"
    "规则：需要联网时必须真实调用工具；没有成功调用工具，不得声称「已检索/已核对」；"
    "工具返回错误就如实说明失败原因，不许用记忆冒充检索结果。"
)

_WORK_PROMPT = (
    "本会话运行在 work 模式：可用工具是 read/ls/grep/find 加 mcp（mcp 下有 ask 反问、"
    "agents 子智能体、cordis 插件桥、search 联网检索）。本模式没有语音能力；需要外呼请让用户"
    "切到 outbound 模式并开新会话（模式在会话生命周期内固定）。\n\n" + _CHANNELS
)
_OUTBOUND_PROMPT = (
    "本会话运行在 outbound 模式：工具面与 work 相同（read/ls/grep/find + mcp），另挂 voice "
    "外呼 server。打电话是**不可撤销**的动作：只有用户明确要求、并且前端已经带着后端签发的"
    "授权令牌调用 voice 工具时才拨号；缺令牌、令牌过期、号码与令牌不一致，都不许拨号，"
    "改为让用户在前端点\"拨\"重新授权。\n\n" + _CHANNELS
)

# 权限后缀（契约 v1.8.3）：mode 决定"有什么能力"，permission 决定"能不能落盘"。
# write 的说法必须把边界说透：模型不知道边界时会换着写法绕（相对路径试试、绝对路径试试），
# 而这里的每一次越界都是被拒的——与其让它试三次，不如一次讲清"根外没有替代写法"。
_WRITE_PROMPT = (
    "本会话的工作权限是 write（工作区内修改）：可以经 mcp 调用 fs 服务器的两个工具落盘，"
    '调用形状 {\"action\":\"call\",\"server\":\"fs\",\"name\":\"fs_write\",\"arguments\":{...}}：\n'
    '- tool "fs_write"，arguments {"path":"scripts/x.py","content":"<完整文件内容>","overwrite":true}：'
    "新建或整文件覆盖；\n"
    '- tool "fs_edit"，arguments {"path":"scripts/x.py","edits":[{"oldText":"...","newText":"..."}]}：'
    "按原文精确替换（oldText 一字不差，找不到就整次失败，文件不会被改）。\n"
    "写入范围**只限于仓库根之内**：绝对路径指向仓库根之外、路径里含 `..` 逃逸、仓库内的符号链接"
    "指向根外，一律被拒绝（返回 ok:false 与 error.code=fs_outside_root，什么都没写）。"
    "越界时不要换写法重试：仓库根之外没有可用路径（没有 bash，也不能写 %TEMP% 或其它盘符），"
    "请如实告诉用户该改的是仓库内的哪个文件。"
)
_READ_PROMPT = (
    "本会话的工作权限是 read（仅可查看）：**没有任何写入能力**（write/edit 类工具一个都没有挂载，"
    "改了文件也看不到效果）。需要修改文件时告诉用户开一个新会话并选择 write 权限"
    "（权限和模式一样，在会话生命周期内固定）。不要声称自己已经写入或修改了文件。"
)


@dataclass(frozen=True, slots=True)
class ModeSpec:
    """一个模式 + 一个权限的完整门控结果；`mcp_servers` 的顺序即配置文件里的顺序。"""

    name: str
    mcp_servers: tuple[str, ...]
    tools: tuple[str, ...]
    prompt_suffix: str
    permission: str = DEFAULT_PERMISSION

    def as_dict(self) -> dict[str, object]:
        return {
            "mode": self.name,
            "permission": self.permission,
            "mcp_servers": list(self.mcp_servers),
            "tools": list(self.tools),
        }


# 表里存的是**只读**基线：权限在 spec_for 里叠加，表本身不写两遍（write = 基线 + fs）。
SPECS: dict[str, ModeSpec] = {
    CHAT: ModeSpec(CHAT, CHAT_SERVERS, CHAT_TOOLS, _CHAT_PROMPT),
    WORK: ModeSpec(WORK, BASE_SERVERS, WORK_TOOLS, _WORK_PROMPT),
    OUTBOUND: ModeSpec(OUTBOUND, BASE_SERVERS + (VOICE_SERVER,), WORK_TOOLS, _OUTBOUND_PROMPT),
}


class UnknownMode(ValueError):
    """请求里的 mode 不是三个合法值之一（契约 §3.9：未知值 422）。"""


class UnknownPermission(ValueError):
    """请求里的 permission 不是 read/write 之一（契约 v1.8.3 §3.9：未知值 422）。"""


class ModePermissionConflict(ValueError):
    """mode 与 permission 的组合不被允许（chat + write）。契约 §3.9 v1.8.3：**422**，不降级。

    chat 的产品承诺是"纯对话、不碰文件"，所以这条约束必须是**门控**而不是提示词：
    靠 `_WRITE_PROMPT` 里的一句话让模型"自己别写"等于把门禁交给被门禁的对象。
    """

    def __init__(self, message: str = WRITE_IN_CHAT_MESSAGE) -> None:
        super().__init__(message)


def normalize(value: object) -> str:
    """省略（None / 空串 / 纯空白）= work；其余必须逐字等于一个合法值（不做大小写宽容，免得前端漂移）。"""
    if value is None:
        return DEFAULT_MODE
    text = str(value)
    if not text.strip():
        return DEFAULT_MODE
    if text not in SPECS:
        raise UnknownMode(f"mode must be one of {list(MODES)}, got {text!r}")
    return text


def normalize_permission(value: object = None) -> str:
    """省略（None / 空串 / 纯空白）= read；未知值抛 UnknownPermission（端点答 422）。

    默认必须是 **read**：写权限永远要前端明确要求，不能靠省略拿到的。
    """
    if value is None:
        return DEFAULT_PERMISSION
    text = str(value)
    if not text.strip():
        return DEFAULT_PERMISSION
    if text not in PERMISSIONS:
        raise UnknownPermission(f"permission must be one of {list(PERMISSIONS)}, got {text!r}")
    return text


def with_permission(spec: ModeSpec, permission: object = None) -> ModeSpec:
    """给一个基线 spec 叠加权限维度：write 追加 `fs` 服务器 + 写入边界说明，read 原样返回。

    chat + write **不产生 spec**，抛 `ModePermissionConflict`（端点 422）。门在这里而不是在提示词里：
    组合本身就不该存在，任何调用方（含直接渲染 `.mcp.json` 的人）都必须撞上同一道墙。
    """
    perm = normalize_permission(permission)
    if perm == spec.permission:
        return spec
    if perm == WRITE:
        if spec.name == CHAT:
            raise ModePermissionConflict()
        return ModeSpec(
            spec.name,
            spec.mcp_servers + (FS_SERVER,),
            spec.tools,
            spec.prompt_suffix + "\n\n" + _WRITE_PROMPT,
            WRITE,
        )
    return ModeSpec(spec.name, spec.mcp_servers, spec.tools, spec.prompt_suffix + "\n\n" + _READ_PROMPT, READ)


def spec_for(value: object = None, permission: object = None) -> ModeSpec:
    return with_permission(SPECS[normalize(value)], permission)


def as_spec(value: "ModeSpec | str | None" = None, permission: object = None) -> ModeSpec:
    """Idempotent: a spec passes through (permission 只在显式给出时才叠加)。"""
    if isinstance(value, ModeSpec):
        return value if permission is None else with_permission(value, permission)
    return spec_for(value, permission)
