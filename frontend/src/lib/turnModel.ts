import { h } from "vue";
import type { VNode } from "vue";
import ToolStep from "../components/ToolStep.vue";
import type { TurnStatus } from "../viewModels";
import type { CallView } from "./call";
import type { QuestionOutcome } from "./question";
import type { QuestionData } from "../types";

/**
 * 回合视图模型：`AgentPlayground` 的状态机与 `Timeline` 的展示共用同一份类型与纯函数。
 * 这里没有任何状态——只是把 blocks 折成「渲染行」的规则，放这儿是为了让展示组件不必反向依赖父组件。
 */

export type ToolState = "running" | "done" | "error";

export interface TextBlock {
  kind: "text";
  key: string;
  text: string;
}
export interface ReasoningBlock {
  kind: "reasoning";
  key: string;
  text: string;
}
export interface ToolBlock {
  kind: "tool";
  key: string;
  toolId: string;
  name: string;
  args: Record<string, unknown>;
  state: ToolState;
  preview: string;
}
export interface ErrorBlock {
  kind: "error";
  key: string;
  code: string;
  message: string;
}
/** 契约 v1.3 §3.3：提问卡片替代 mcp/ask_user 那一对工具卡，形状按 question_id 去重。 */
export interface QuestionBlock {
  kind: "question";
  key: string;
  question: QuestionData;
  outcome: QuestionOutcome;
  detail: string;
}
/** 契约 v1.6.1 §3.7：历史回放里的工具结果，只读、可折叠，不进 ThoughtChain 状态机。 */
export interface ToolResultBlock {
  kind: "toolResult";
  key: string;
  name: string;
  isError: boolean;
  text: string;
}
/** 契约 §3.9：一次外呼是一块，块内按到达顺序放通话轮次（文字与音频）。 */
export interface CallBlock {
  kind: "call";
  key: string;
  call: CallView;
}
export type Block = TextBlock | ReasoningBlock | ToolBlock | ToolResultBlock | ErrorBlock | QuestionBlock | CallBlock;

export interface Turn {
  key: string;
  prompt: string;
  blocks: Block[];
  /** done/error/abort 之后置 true：未回答的提问据此标成「本轮已经结束，未回答」。 */
  ended: boolean;
  /** 左栏回合历史用它标注终态：同一份数据，不另建状态。 */
  status: TurnStatus;
}

/**
 * 渲染行：连续的 tool 块合并成一条 ThoughtChain（多步执行），
 * 其余块保持原始顺序。行只是视图，状态机仍然写在 blocks 上（一份数据）。
 */
export type Row =
  | { kind: "text"; key: string; block: TextBlock | ReasoningBlock }
  | { kind: "chain"; key: string; items: ToolBlock[] }
  | { kind: "question"; key: string; block: QuestionBlock }
  | { kind: "toolResult"; key: string; block: ToolResultBlock }
  | { kind: "call"; key: string; block: CallBlock }
  | { kind: "error"; key: string; block: ErrorBlock };

export interface TurnView {
  key: string;
  prompt: string;
  ended: boolean;
  rows: Row[];
  /** 这一回合的工具步骤数（历史回放要给出"用了几次工具"，不只画卡片）。 */
  toolSteps: number;
  /**
   * 这一轮的终态（来自 SSE：done / error 帧）。只有 error 才在回合下给「重试」——
   * 可选是因为历史回放的视图模型与部分测试只造展示字段，缺省一律按"不是失败"处理。
   */
  status?: TurnStatus;
}

/** ThoughtChain 的一项：状态交给链去画图标，内容用我们自己的工具卡。 */
export interface ChainItem {
  key: string;
  status: "loading" | "success" | "error";
  content: VNode;
}

export function buildRows(turn: Turn): Row[] {
  const rows: Row[] = [];
  for (const block of turn.blocks) {
    if (block.kind === "tool") {
      const last = rows[rows.length - 1];
      if (last && last.kind === "chain") {
        last.items.push(block);
        continue;
      }
      rows.push({ kind: "chain", key: block.key, items: [block] });
      continue;
    }
    if (block.kind === "text" || block.kind === "reasoning") {
      rows.push({ kind: "text", key: block.key, block });
      continue;
    }
    if (block.kind === "question") {
      rows.push({ kind: "question", key: block.key, block });
      continue;
    }
    if (block.kind === "toolResult") {
      rows.push({ kind: "toolResult", key: block.key, block });
      continue;
    }
    if (block.kind === "call") {
      rows.push({ kind: "call", key: block.key, block });
      continue;
    }
    rows.push({ kind: "error", key: block.key, block });
  }
  return rows;
}

export function chainItems(items: ToolBlock[]): ChainItem[] {
  return items.map((item) => ({
    key: item.key,
    status: item.state === "running" ? "loading" : item.state === "done" ? "success" : "error",
    content: h(ToolStep, { name: item.name, args: item.args, state: item.state, preview: item.preview }),
  }));
}
