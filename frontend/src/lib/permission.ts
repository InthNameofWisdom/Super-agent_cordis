/**
 * 契约 v1.8.3 §3.9「工作权限」：与会话模式并列的第二个维度，会话建立后同样不可改。
 * read  = 仅可查看（默认，什么都不追加）；
 * write = 工作区内修改（额外挂 fs MCP 服务器，写入范围由那个进程钉死在仓库根内）。
 * 没有「完全权限」档：唯一实现（bash）在本机起不来，所以不提供这个选项。
 */

export type AgentPermission = "read" | "write";

export const AGENT_PERMISSIONS: readonly AgentPermission[] = ["read", "write"];
export const DEFAULT_AGENT_PERMISSION: AgentPermission = "read";

export function isAgentPermission(value: unknown): value is AgentPermission {
  return typeof value === "string" && (AGENT_PERMISSIONS as readonly string[]).includes(value);
}

export interface PermissionOption {
  label: string;
  value: AgentPermission;
}

/** 顶栏两态：只有「看」和「在工作区里改」，不出现第三档。 */
export const PERMISSION_OPTIONS: PermissionOption[] = [
  { label: "仅可查看", value: "read" },
  { label: "工作区内修改", value: "write" },
];

export const PERMISSION_LABELS: Record<AgentPermission, string> = {
  read: "仅可查看",
  write: "工作区内修改",
};

/**
 * 每档的一句话说明：照后端语义如实写，不美化。
 * read 那档没有任何写能力；write 那档的边界是仓库根，出界一律被拒。
 */
export const PERMISSION_HINTS: Record<AgentPermission, string> = {
  read: "仅可查看：工具是 read / ls / grep / find / mcp，没有任何写能力",
  write:
    "工作区内修改：额外挂一个 fs MCP 服务器（fs_write / fs_edit），只允许写仓库根之内；绝对路径出界、.. 与符号链接逃逸一律被拒，父目录不存在会自动建",
};

/** chat 模式的权限是钉死的 read，不是"降级"：这里给一句为什么控件不可点。 */
export const CHAT_PERMISSION_HINT = "对话模式不写文件";
export const CHAT_PERMISSION_LOCK_HINT = "对话模式不写文件：要改文件请选「执行」并开新会话";

export function describePermission(permission: AgentPermission): string {
  return PERMISSION_LABELS[permission];
}

/** 缺字段 / 坏值一律回落 read（后端对历史行也是这么处理的，绝不猜 write）。 */
export function decodePermission(value: unknown): AgentPermission {
  return isAgentPermission(value) ? value : DEFAULT_AGENT_PERMISSION;
}
