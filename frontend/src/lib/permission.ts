/**
 * 契约「工作权限」三档：与会话模式并列的第二个维度，会话建立后同样不可改（改 → 409）。
 * read  = 仅可查看（默认，什么都不追加）；
 * write = 工作区内修改（额外挂 fs MCP，写入范围由那个进程钉死在仓库根内）；
 * full  = 完全权限（write 之上再挂 shell MCP，命令白名单自动放行、其余每条确认）。
 * chat 模式只允许 read（chat + write/full 是 422），所以对话模式下一个选项都不给开。
 */

export type AgentPermission = "read" | "write" | "full";

export const AGENT_PERMISSIONS: readonly AgentPermission[] = ["read", "write", "full"];
export const DEFAULT_AGENT_PERMISSION: AgentPermission = "read";

export function isAgentPermission(value: unknown): value is AgentPermission {
  return typeof value === "string" && (AGENT_PERMISSIONS as readonly string[]).includes(value);
}

export interface PermissionOption {
  label: string;
  value: AgentPermission;
}

/** 顶栏三态：「看」→「在工作区里改」→「再能跑命令」。 */
export const PERMISSION_OPTIONS: PermissionOption[] = [
  { label: "仅可查看", value: "read" },
  { label: "工作区内修改", value: "write" },
  { label: "完全权限", value: "full" },
];

export const PERMISSION_LABELS: Record<AgentPermission, string> = {
  read: "仅可查看",
  write: "工作区内修改",
  full: "完全权限",
};

/**
 * 每档的一句话说明：照后端语义如实写，不美化。
 * read 那档没有任何写能力；write 那档的边界是仓库根；full 在 write 之上多一个 shell，但非白名单命令每条都要确认。
 */
export const PERMISSION_HINTS: Record<AgentPermission, string> = {
  read: "仅可查看：工具 read / ls / grep / find / mcp，没有任何写能力",
  write:
    "工作区内修改：额外挂一个 fs MCP 服务器（fs_write / fs_edit），只允许写仓库根之内；绝对路径出界、.. 与符号链接逃逸一律被拒，父目录不存在会自动建",
  full: "完全权限：在工作区内修改之上再挂一个 shell MCP 服务器（shell_run）——可执行命令（Windows 走 PowerShell、Linux 走 bash）；只读命令白名单自动放行，其余每条都要你点确认（会弹出提问卡片：允许一次 / 拒绝）",
};

/** chat 模式的权限是钉死的 read，不是"降级"：这里给一句为什么控件不可点。 */
export const CHAT_PERMISSION_HINT = "对话模式不写文件、不跑命令";
export const CHAT_PERMISSION_LOCK_HINT = "对话模式不写文件、不跑命令：要改文件或跑命令请选「执行」并开新会话";

export function describePermission(permission: AgentPermission): string {
  return PERMISSION_LABELS[permission];
}

/** 缺字段 / 坏值一律回落 read（后端对历史行也是这么处理的，绝不猜 write / full）。 */
export function decodePermission(value: unknown): AgentPermission {
  return isAgentPermission(value) ? value : DEFAULT_AGENT_PERMISSION;
}
