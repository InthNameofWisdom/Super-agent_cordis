"""三种模式 + 三档工作权限的门控表（契约 §3.9）：mode/permission -> MCP 服务器 / SDK 工具 / 提示词后缀。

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

# 契约 v1.8.3 §3.9「工作权限」——与会话模式并列的第二个维度。三档，由弱到强：
#   read  = 只读（默认，什么都不追加）
#   write = 额外挂 `fs` 服务器，写入范围由那个进程自己钉在**本会话的工作目录**内
#   full  = 完全权限（可执行命令）：write 的全部 + `shell` 服务器（`shell_run`）
READ = "read"
WRITE = "write"
FULL = "full"
PERMISSIONS: tuple[str, ...] = (READ, WRITE, FULL)
DEFAULT_PERMISSION = READ
# work/outbound 的三档权限**都**挂的 MCP 服务器（§0.21）：SDK 自带的 write/edit/read/ls/grep/find
# 全都**不做 cwd 约束**（实测见契约 §3.9），所以"工作区内读写"只能走这个自带路径校验的服务器。
# 档位差别在 `FS_ALLOW_WRITE`：read 档只给 4 个只读工具，write/full 才有 fs_write / fs_edit。
FS_SERVER = "fs"
# 只有 full 才出现的 MCP 服务器（shell_run）：白名单前缀自动放行，其余弹人工确认。
# 为什么不用 SDK 自带的 bash：它不做 cwd 约束，而且本机 Git bash 起不来（见 §0.17 / §0.19）。
SHELL_SERVER = "shell"
# ComfyUI 生图/生视频（docs/plan-subagents.md §0.22）：与 fs 同档位——work/outbound 的
# **三档 permission 都挂**（它既不是"写本地文件"也不是"执行命令"，而是往外部服务提交作业；
# 产物由它自己写进 workspace 的 comfy_out/，不碰其余文件）。chat 不挂（纯对话不出图）。
COMFY_SERVER = "comfy"
# chat + write 不是"降级成 read"，而是**拒绝**：chat 的产品承诺是纯对话、不碰文件。
# 这句话同时是 422 的 detail 原文（前端直接展示），所以写成常量。
WRITE_IN_CHAT_MESSAGE = "chat mode does not support write permission; use mode=work"
# chat + full 同理：能执行命令的纯对话会话不存在，门在表里，不在提示词里。
FULL_IN_CHAT_MESSAGE = "chat mode does not support full permission; use mode=work"

# work 挂载的 MCP 服务器：AI 反问 / 子智能体 / Cordis 插件桥（"业务 MCP" 指的就是 cordis）
# + 联网检索（契约 v1.3 P1）。search 就是"双路"里的直连那一路。
BASE_SERVERS: tuple[str, ...] = ("ask", "agents", "cordis", "search")
# outbound 在 work 之上再挂语音外呼 server（P1 提供，未就绪时后端照常写配置，该 server 起不来不影响其余）。
VOICE_SERVER = "voice"

# 有工具的模式**只有一个网关工具 mcp**（§0.21）：SDK 自带的 read/ls/grep/find 全部摘掉。
# 为什么：SDK 对它们**不做任何 cwd 校验**（§0.17 实测 read 能读 C:\Windows\win.ini），
# 而我们自己的 `fs` server 有路径规则与越界申请。留着它们等于留一条绕过 workspace 的路。
# 读和写现在都走 `fs`（`fs_read`/`fs_ls`/`fs_grep`/`fs_find` + write/full 档的 `fs_write`/`fs_edit`）。
WORK_TOOLS: tuple[str, ...] = ("mcp",)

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

# 文件读写工具面（§0.21）：SDK 自带的 read/ls/grep/find **全部摘掉**，读也走 fs 服务器。
# 三个理由都要写进提示词：①工具名与调用形状（模型只有 mcp 网关，不点名就猜不到）；
# ②参数形状（offset/limit 是行，grep 要 glob，find 要 name_glob）；
# ③读也受工作目录约束 —— 只有它知道这件事，它才不会绕路或说假话。
_FS_TOOLS = (
    "文件工具都在 mcp 下的 fs 服务器（**本会话没有 SDK 自带的 read/ls/grep/find**，那四个已被门控"
    "摘掉），调用形状 {\"action\":\"call\",\"server\":\"fs\",\"name\":<tool>,\"arguments\":{...}}：\n"
    '- tool "fs_read"，arguments {"path":"backend/app/modes.py","offset":1,"limit":200}：读文本文件，'
    "offset/limit 按**行**切（offset 从 1 起，省略 offset 就是从头，省略 limit 就是读到尾）；"
    "返回 {ok,path,content,lines,truncated}，lines 是文件总行数，truncated=true 表示只拿到其中一段。"
    "单文件上限 1MB（超过报 fs_too_large，不截断），二进制报 fs_binary。\n"
    '- tool "fs_ls"，arguments {"path":"backend"}：列一个目录的一层；path 省略 = 工作目录根；'
    "返回 {ok,path,entries:[{name,is_dir,size}]}。子目录也在 entries 里，要进去就再 fs_ls 一次。\n"
    '- tool "fs_grep"，arguments {"pattern":"fs_outside_root","path":"backend","glob":"*.py",'
    '"max_results":200}：按正则逐行匹配，返回 {ok,matches:[{path,line,text}],truncated}（line 从 1 起）；'
    "纯 Python 实现，默认最多 200 条、truncated=true 表示被截断；正则写错返回 fs_bad_args。\n"
    '- tool "fs_find"，arguments {"name_glob":"*.py","path":"backend","max_results":200}：按**文件名**找，'
    "返回 {ok,matches:[路径...],truncated}；name_glob 是 glob，pattern 则当正则用；深度有上限。\n"
    "读和写是同一把尺子：这四个工具的 path（以及 grep/find 的扫描起点）解析后必须在工作目录之内，"
    "越界会先弹给用户当场批准（答「允许」后本会话内记住这个路径）；用户拒绝、超时或没有确认通道时"
    "返回 ok:false 与 error.code=fs_outside_root。**被拒之后不要换写法重试同一个路径，也不要说"
    "「工作目录外的文件我读不到」**——想读外面就直接调工具让用户点头；不许改用任何别的工具绕过。"
)

_WORK_PROMPT = (
    "本会话运行在 work 模式：可用工具只有 mcp 网关（SDK 自带的 read/ls/grep/find 已被摘掉），"
    "mcp 下有 fs 文件工具、ask 反问、agents 子智能体、cordis 插件桥、search 联网检索。"
    "本模式没有语音能力；需要外呼请让用户切到 outbound 模式并开新会话（模式在会话生命周期内固定）。\n\n"
    + _FS_TOOLS
    + "\n\n"
    + _CHANNELS
)
_OUTBOUND_PROMPT = (
    "本会话运行在 outbound 模式：工具面与 work 相同（只有 mcp 网关：fs 文件工具 + ask/agents/cordis/"
    "search），另挂 voice 外呼 server。打电话是**不可撤销**的动作：只有用户明确要求、并且前端已经"
    "带着后端签发的授权令牌调用 voice 工具时才拨号；缺令牌、令牌过期、号码与令牌不一致，都不许拨号，"
    "改为让用户在前端点\"拨\"重新授权。\n\n" + _FS_TOOLS + "\n\n" + _CHANNELS
)

# ComfyUI 生图 / 生视频（docs/plan-subagents.md §0.22）：work/outbound 的**三档 permission 都挂**
# `comfy`。四件事必须写进提示词，否则模型只会瞎猜：①工具名与调用形状（只有 mcp 网关可见）；
# ②**先探活**再提交（不可达时它容易改参数重试，白烧时间）；③视频是异步的、要 comfy_job 轮询；
# ④产物在 workspace/comfy_out，用 /media 链接给用户预览 —— 以及"用户没要求就别生图"。
_COMFY_TOOLS = (
    "生图 / 生视频走 mcp 下的 comfy 服务器（ComfyUI；本会话挂了它），调用形状 "
    '{"action":"call","server":"comfy","name":<tool>,"arguments":{...}}：\n'
    '- tool "comfy_status"，arguments {}：探活 + 看队列，返回 {ok, reachable, version, vram_free_gb,'
    " queue_running, queue_pending}。**生成前先调它**：返回 error.code=comfy_unreachable 时服务不可达，"
    "如实告诉用户（别接着提交，也别声称已经生成）。\n"
    '- tool "comfy_generate_image"，arguments {"prompt":"a red cube on a white table, studio light",'
    '"width":1344,"height":768,"steps":8}：文生图（Z-image Turbo，默认 1344×768、8 步、约 2 分钟）。'
    "width/height 必须是 16 的倍数；wait_seconds 默认 180 秒，超时返回 job_id 与 status=running，"
    "此时用 comfy_job 轮询，**不要重复提交同一个 prompt**。\n"
    '- tool "comfy_generate_video"，arguments {"kind":"i2v","prompt":"<画面内容/动作/镜头>",'
    '"image_path":"comfy_out/xxx.png","length":124}：生成带音频的视频（MiniMax H3）。'
    "kind=i2v（首帧生成视频，tier 只有 balanced）或 kind=r2v（参考图生成视频，tier=fast 默认 / "
    "quality 20+ 分钟）；image_path 必须是本会话工作目录内的图片路径；length 是帧数（24fps，"
    "124≈5 秒，合法 = 17k+5）。**它默认提交即返回 job_id（不等待）**——视频要几分钟到几十分钟。\n"
    '- tool "comfy_job"，arguments {"job_id":"<prompt_id>"}：查作业状态 {status: queued|running|done|error,'
    " outputs}。轮询它（每次间隔几十秒，别连打）；status=done 时产物已经落在本会话工作目录的 "
    "comfy_out/ 下，outputs[].url 形如 /media/<session_id>/comfy_out/<file>，**把这个链接给用户**"
    "就能在对话里预览；status=error 时 error.message 是服务端给的原因，照实说。\n"
    '- tool "comfy_cancel"，arguments {"job_id":"<prompt_id>"}：取消作业（不可撤销，只在用户要求时用）。\n'
    "规矩：**用户没有要求时不要生成图片或视频**（一次视频是几分钟到几十分钟的卡时），"
    "也不要为了\"看看效果\"自行抽卡；prompt 要按用户的原意写具体（主体 + 动作 + 镜头 + 光线/氛围）。"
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
    "写入范围**原则上限于本会话的工作目录之内**（工作目录在创建会话时选定，默认是仓库根）："
    "绝对路径指向工作目录之外、路径里含 `..` 逃逸、工作目录内的符号链接指向外面，"
    "会先**弹给用户当场批准**（用户答「允许」后本会话内记住这个路径）。"
    "用户拒绝、超时或没有确认通道时返回 ok:false 与 error.code=fs_outside_root，什么都没写。"
    "被拒（fs_outside_root）之后不要换写法重试同一个目标：如实告诉用户这个路径在工作目录之外、"
    "需要他批准（或把新会话的工作目录选在那里）。"
    "读也用这把尺子：fs_read/fs_ls/fs_grep/fs_find 的越界路径同样会先弹给用户批准、被拒同样是 "
    "fs_outside_root；本会话没有 SDK 自带的 read/ls/grep/find，所以没有绕过工作目录的旁路可走。"
)
_READ_PROMPT = (
    "本会话的工作权限是 read（仅可查看）：**没有任何写入能力**（fs 只挂了 fs_read/fs_ls/fs_grep/"
    "fs_find 四个只读工具，写文件的工具一个都没挂载，改了也看不到效果）。"
    "需要修改文件时告诉用户开一个新会话并选择 write 权限"
    "（权限和模式一样，在会话生命周期内固定）。不要声称自己已经写入或修改了文件。"
)
# 第三档 full（契约 v1.8.3 §3.9 的续档）：能执行命令，但**不是**"想跑什么跑什么"。
# 三件必须讲清的事：①工具名与调用形状（模型只有 mcp 网关，不点名就猜不到）；
# ②白名单自动放行、其余弹确认 —— 被拒的语义是"用户没批准"，所以**不许换写法重试**；
# ③cwd 默认就是仓库根，根外一律 shell_cwd_outside（和 fs 的边界是同一句话）。
_SHELL_PROMPT = (
    "本会话的工作权限是 full（完全权限，可执行命令）：除 fs 的读写工具外，还挂了 shell 服务器，"
    '调用形状 {"action":"call","server":"shell","name":"shell_run","arguments":{...}}：\n'
    '- tool "shell_run"，arguments {"command":"python scripts/hello_shell.py","timeout_ms":30000,'
    '"cwd":"."}：在本会话的工作目录内执行一条 shell 命令（Windows 上是 PowerShell，其它平台是 bash）；'
    "cwd 省略就是工作目录（创建会话时选定，默认是仓库根），timeout_ms 默认 30000、上限 300000。\n"
    "闸门（不是建议，是后端强制的）：只有**白名单内的单条命令**（ls/cat/echo/pwd/git status/git log/"
    "git diff/python -m pytest/Get-ChildItem/Write-Output 等）自动放行；**其余任何命令都会弹给用户"
    "确认**，用户拒绝、超时或无人应答时返回 error.code=shell_denied 且进程根本不会启动。"
    "命令里带 `;` `|` `&` `>` `<` `` ` `` `$(` 或换行时，即使前缀在白名单里也**必须**经过确认——"
    "所以别想用 `ls; rm -rf x` 这种拼接过关。\n"
    "被拒（shell_denied）之后不要换写法重试同一条命令，也不要绕道别的工具达到同样目的："
    "如实告诉用户这条命令被拒绝了、需要什么，让用户自己决定。\n"
    "输出：stdout/stderr 各截断到 32KB（截断处有 …[truncated N bytes] 标记，看到它就不要声称"
    "拿到了完整输出）；超时返回 timed_out=true 与 exit_code=null（整棵进程树已被终止）。"
    "shell_run 是非交互的：REPL、分页器、要人输入的命令会一路挂到超时，请用非交互写法"
    "（例如 python scripts/x.py，而不是裸 python -i）。\n"
    "边界与 write 相同：cwd 必须在工作目录之内；出界会先请用户批准（答「允许」后本会话记住），"
    "未获批准返回 shell_cwd_outside。**命令本身不做沙箱隔离** —— 这就是为什么非白名单命令"
    "必须由人点一次允许：命令里写什么路径它就能碰到什么路径，别声称「工作目录外我碰不到」。"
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
    """请求里的 permission 不是 read/write/full 之一（契约 v1.8.3 §3.9：未知值 422）。"""


class ModePermissionConflict(ValueError):
    """mode 与 permission 的组合不被允许（chat + write、chat + full）。契约 §3.9：**422**，不降级。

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

    默认必须是 **read**：写权限/执行权限永远要前端明确要求，不能靠省略拿到的。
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
    """给一个基线 spec 叠加权限维度：三档都挂 `fs`（读也受管，§0.21）+ `comfy`（§0.22），
    写工具只在 write/full 档的 `tools/list` 里出现（`FS_ALLOW_WRITE`）；full 再追加 `shell` +
    执行闸门说明。

    叠加总是从**模式基线**（`SPECS[name]`）重算，不是在传入的 spec 上累加：所以
    `with_permission(write_spec, "read")` 会得到干净的 read 档，`fs` 不会被叠两遍。

    `comfy` 为什么三档都挂（与 fs 同一条理由的镜像）：它不读写本会话以外的任何文件，
    产物只落在 `<workspace>/comfy_out/` 里由它自己写；把"能不能出图"绑到"能不能写文件"上
    只会让 read 档的会话在用户要一张图时哑掉。档位差别仍在 fs（写）与 shell（执行）上。

    chat + write / chat + full **都不产生 spec**，抛 `ModePermissionConflict`（端点 422）。
    门在这里而不是在提示词里：组合本身就不该存在，任何调用方（含直接渲染 `.mcp.json` 的人）
    都必须撞上同一道墙。full 是 write 的**超集**（fs 与 shell 两个 server 都在），不是替代。
    chat + read 也不挂 fs/comfy：chat 的产品承诺是纯对话，连只读工具都不给。
    """
    perm = normalize_permission(permission)
    if perm != READ and spec.name == CHAT:
        raise ModePermissionConflict(
            FULL_IN_CHAT_MESSAGE if perm == FULL else WRITE_IN_CHAT_MESSAGE
        )
    base = SPECS[spec.name] if spec.name in SPECS else spec
    if base.name == CHAT:
        return ModeSpec(CHAT, base.mcp_servers, base.tools, base.prompt_suffix, READ)
    # 顺序即契约：comfy 排在 fs 前面，fs 永远是权限档追加的最后一个（full 再由 shell 收尾）。
    servers = base.mcp_servers + (COMFY_SERVER, FS_SERVER)
    prompt = base.prompt_suffix + "\n\n" + _COMFY_TOOLS
    if perm == READ:
        return ModeSpec(base.name, servers, base.tools, prompt + "\n\n" + _READ_PROMPT, READ)
    if perm == WRITE:
        return ModeSpec(base.name, servers, base.tools, prompt + "\n\n" + _WRITE_PROMPT, WRITE)
    return ModeSpec(
        base.name,
        servers + (SHELL_SERVER,),
        base.tools,
        prompt + "\n\n" + _WRITE_PROMPT + "\n\n" + _SHELL_PROMPT,
        FULL,
    )


def spec_for(value: object = None, permission: object = None) -> ModeSpec:
    return with_permission(SPECS[normalize(value)], permission)


def as_spec(value: "ModeSpec | str | None" = None, permission: object = None) -> ModeSpec:
    """Idempotent: a spec passes through (permission 只在显式给出时才叠加)。"""
    if isinstance(value, ModeSpec):
        return value if permission is None else with_permission(value, permission)
    return spec_for(value, permission)
