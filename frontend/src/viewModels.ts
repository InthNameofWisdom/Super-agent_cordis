/**
 * 视图模型类型：把 SSE 状态机的原始块转成 SideNav / TracePanel 需要的形状。
 * 只描述展示，不含任何状态机逻辑（turns / blocks 仍是唯一数据源）。
 */
export type TraceKind = "text" | "reasoning" | "tool" | "toolResult" | "question" | "call" | "error";

export interface TraceItem {
  key: string;
  kind: TraceKind;
  title: string;
  detail: string;
  /** 只有工具项带状态（running / done / error）。 */
  state?: "running" | "done" | "error";
}

export interface TraceTurn {
  key: string;
  prompt: string;
  ended: boolean;
  items: TraceItem[];
}

/** 一个回合的终态：进行中 / 完成 / 出错 / 已取消。 */
export type TurnStatus = "running" | "done" | "error" | "cancelled";

/** 左栏「本会话回合」的一行（真实来自 turns 数组）。 */
export interface TurnHistoryItem {
  key: string;
  /** 1 起的回合序号。 */
  index: number;
  prompt: string;
  status: TurnStatus;
  active: boolean;
}

/** GET /health 的探测结果：unknown 只在首次探测完成前出现。 */
export type HealthState = "unknown" | "online" | "offline";
