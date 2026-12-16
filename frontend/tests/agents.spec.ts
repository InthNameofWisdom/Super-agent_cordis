// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import {
  AGENT_FAILED_NO_ERROR,
  AGENT_UNKNOWN_OUTCOME_LABEL,
  concurrencyLabel,
  decodeAgentData,
  decodeAgentsSnapshot,
  describeAgentFailure,
  describeAgentState,
  describeAgentStatus,
  formatAgentMeta,
  isUnknownOutcome,
  summarizeAgents,
  truncateText,
  upsertAgent,
} from "../src/lib/agents";
import { fetchAgents } from "../src/lib/agentsApi";
import { decodeFrame } from "../src/lib/sseClient";
import type { AgentInfo, AgentState } from "../src/types";

function makeAgent(overrides: Partial<AgentInfo> = {}): AgentInfo {
  return {
    id: "sub-1",
    name: "researcher-1",
    state: "running",
    task: "统计 docs 下章节数",
    result: null,
    error: null,
    turns: 0,
    duration_ms: 0,
    model: null,
    running: 0,
    limit: 0,
    started_at: 0,
    ...overrides,
  };
}

const agentFrame = (payload: Record<string, unknown>): string => `event: agent\ndata: ${JSON.stringify(payload)}\n\n`;

describe("upsertAgent（快照语义 reducer）", () => {
  it("按 id 覆盖而不是追加，并保持首次出现顺序", () => {
    const first = makeAgent({ id: "a", name: "alpha" });
    const second = makeAgent({ id: "b", name: "beta" });
    const list = upsertAgent(upsertAgent([], first), second);

    const updated = upsertAgent(list, { ...first, state: "finished", result: "done" });

    expect(updated).toHaveLength(2);
    expect(updated.map((agent) => agent.id)).toEqual(["a", "b"]);
    expect(updated[0].state).toBe("finished");
    expect(updated[0].result).toBe("done");
  });

  it("乱序到达：旧 id 的更新不挪位置，新 id 追加到末尾", () => {
    let list: AgentInfo[] = [];
    list = upsertAgent(list, makeAgent({ id: "b", state: "spawned" }));
    list = upsertAgent(list, makeAgent({ id: "a", state: "spawned" }));
    list = upsertAgent(list, makeAgent({ id: "b", state: "running" }));
    list = upsertAgent(list, makeAgent({ id: "c", state: "finished" }));

    expect(list.map((agent) => agent.id)).toEqual(["b", "a", "c"]);
    expect(list[0].state).toBe("running");
  });

  it("是纯函数：不修改传入的列表", () => {
    const original = [makeAgent({ id: "a" })];
    const next = upsertAgent(original, { ...original[0], state: "failed", error: "boom" });

    expect(original[0].state).toBe("running");
    expect(next[0].state).toBe("failed");
    expect(next).not.toBe(original);
  });
});

describe("agent 帧解码", () => {
  it("合法帧解出全部字段", () => {
    const frame = decodeFrame({
      event: "agent",
      data: JSON.stringify({
        id: "sub-1",
        name: "researcher-1",
        state: "finished",
        task: "统计 docs 下章节数",
        result: "共 12 节",
        error: null,
        turns: 2,
        duration_ms: 8200,
        model: "qwen3.8-27b",
        running: 3,
        limit: 8,
        started_at: 1750000000,
      }),
    });
    expect(frame?.type).toBe("agent");
    if (frame?.type !== "agent") return;
    expect(frame.data).toEqual({
      id: "sub-1",
      name: "researcher-1",
      state: "finished",
      task: "统计 docs 下章节数",
      result: "共 12 节",
      error: null,
      turns: 2,
      duration_ms: 8200,
      model: "qwen3.8-27b",
      running: 3,
      limit: 8,
      started_at: 1750000000,
    });
  });

  it("state 不在四值内 → 丢帧（不断流）", () => {
    const invalid: Array<unknown> = ["paused", "", 0, null, undefined, "RUNNING"];
    for (const state of invalid) {
      expect(decodeFrame({ event: "agent", data: JSON.stringify({ id: "sub-1", state }) })).toBeNull();
      expect(decodeAgentData({ id: "sub-1", state })).toBeNull();
    }
    expect(decodeFrame({ event: "agent", data: JSON.stringify({ id: "sub-1", state: "spawned" }) })).not.toBeNull();
  });

  it("缺 id / 非对象 → 丢帧", () => {
    expect(decodeAgentData({ state: "running" })).toBeNull();
    expect(decodeAgentData({ id: "", state: "running" })).toBeNull();
    expect(decodeAgentData("nope")).toBeNull();
    expect(decodeFrame({ event: "agent", data: "not json" })).toBeNull();
  });

  it("其余字段容错回落 null/0", () => {
    const agent = decodeAgentData({ id: "sub-9", state: "running" });
    expect(agent).not.toBeNull();
    if (!agent) return;
    expect(agent.name).toBeNull();
    expect(agent.task).toBeNull();
    expect(agent.result).toBeNull();
    expect(agent.error).toBeNull();
    expect(agent.model).toBeNull();
    expect(agent.turns).toBe(0);
    expect(agent.duration_ms).toBe(0);
    expect(agent.running).toBe(0);
    expect(agent.limit).toBe(0);
    expect(agent.started_at).toBe(0);
  });

  it("数字字段非有限值按 0 处理，小数截断", () => {
    const agent = decodeAgentData({ id: "sub-9", state: "finished", turns: "2", duration_ms: 1200.7, running: null });
    expect(agent?.turns).toBe(0);
    expect(agent?.duration_ms).toBe(1200);
    expect(agent?.running).toBe(0);
  });
});

describe("GET /agent/{sid}/agents 解码与重建", () => {
  const snapshot = {
    session_id: "s-dom",
    limit: 8,
    running: 1,
    agents: [
      { id: "sub-1", name: "researcher-1", state: "running", turns: 1 },
      { id: "sub-2", name: "bad", state: "paused" },
      { id: "sub-3", name: "writer", state: "finished", result: "ok" },
    ],
  };

  it("坏条目丢弃，其余解出", () => {
    const decoded = decodeAgentsSnapshot(snapshot);
    expect(decoded?.session_id).toBe("s-dom");
    expect(decoded?.limit).toBe(8);
    expect(decoded?.agents.map((agent) => agent.id)).toEqual(["sub-1", "sub-3"]);
  });

  it("session_id 缺失或 agents 非数组 → null", () => {
    expect(decodeAgentsSnapshot({ agents: [] })).toBeNull();
    expect(decodeAgentsSnapshot({ session_id: "s", agents: "nope" })).toBeNull();
  });

  it("fetchAgents 直接请求该端点并解出快照", async () => {
    const calls: string[] = [];
    const stub = (async (url: string) => {
      calls.push(url);
      return { ok: true, status: 200, json: async () => snapshot } as unknown as Response;
    }) as unknown as typeof fetch;

    const result = await fetchAgents("/base/", "s-dom", stub);
    expect(calls).toEqual(["/base/agent/s-dom/agents"]);
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.data.running).toBe(1);
    expect(result.data.agents).toHaveLength(2);
  });

  it("后端未就绪（404）→ ok:false", async () => {
    const stub = (async () =>
      ({ ok: false, status: 404, json: async () => ({ detail: "Not Found" }) }) as unknown as Response) as unknown as typeof fetch;
    expect(await fetchAgents("", "s-dom", stub)).toEqual({ ok: false, status: 404 });
  });
});

describe("面板文案", () => {
  it("四态文案", () => {
    const states: AgentState[] = ["spawned", "running", "finished", "failed"];
    expect(states.map(describeAgentState)).toEqual(["已派发", "运行中", "已完成", "失败"]);
  });

  it("失败态必须带 error 原文", () => {
    expect(describeAgentFailure(makeAgent({ state: "failed", error: "超时 120s" }))).toBe("失败原因：超时 120s");
    expect(describeAgentFailure(makeAgent({ state: "failed", error: "  " }))).toBe(AGENT_FAILED_NO_ERROR);
    expect(describeAgentFailure(makeAgent({ state: "finished" }))).toBeNull();
  });

  it("回合结束后残留 running → 未知结果", () => {
    const agent = makeAgent({ state: "running" });
    expect(isUnknownOutcome(agent, true)).toBe(true);
    expect(describeAgentStatus(agent, true)).toEqual({ tone: "unknown", label: AGENT_UNKNOWN_OUTCOME_LABEL });
    expect(AGENT_UNKNOWN_OUTCOME_LABEL).toBe("回合已结束，未知结果");
    expect(describeAgentStatus(agent, false)).toEqual({ tone: "running", label: "运行中" });
    // 已结束的条目不受回合结束影响
    expect(describeAgentStatus(makeAgent({ state: "finished" }), true)).toEqual({ tone: "finished", label: "已完成" });
  });

  it("元信息 turns / duration / model，缺失跳过", () => {
    expect(formatAgentMeta(makeAgent({ turns: 2, duration_ms: 8200, model: "qwen3.8-27b" }))).toBe(
      "2 轮 · 8.2s · qwen3.8-27b",
    );
    expect(formatAgentMeta(makeAgent({ duration_ms: 720 }))).toBe("720ms");
    expect(formatAgentMeta(makeAgent({ duration_ms: 120000, turns: 1 }))).toBe("1 轮 · 120s");
    expect(formatAgentMeta(makeAgent())).toBe("—");
  });

  it("并发文案与汇总", () => {
    expect(concurrencyLabel(3, 8)).toBe("3/8 运行中");
    expect(concurrencyLabel(0, 8)).toBe("0/8 运行中");
    expect(concurrencyLabel(3, 0)).toBe("3 运行中");
    const stat = summarizeAgents([
      makeAgent({ id: "a", state: "spawned" }),
      makeAgent({ id: "b", state: "running" }),
      makeAgent({ id: "c", state: "finished" }),
      makeAgent({ id: "d", state: "failed" }),
    ]);
    expect(stat).toEqual({ total: 4, running: 1, finished: 1, failed: 1 });
  });

  it("result 只展示前 300 字", () => {
    expect(truncateText("a".repeat(301)).length).toBe(301);
    expect(truncateText("a".repeat(301)).endsWith("…")).toBe(true);
    expect(truncateText(null)).toBe("");
  });
});

interface SseHarness {
  push: (text: string) => void;
  close: () => void;
  reader: { read: () => Promise<{ done: boolean; value?: Uint8Array }>; cancel: () => Promise<void>; releaseLock: () => void };
}

function createSse(): SseHarness {
  const encoder = new TextEncoder();
  const queue: Uint8Array[] = [];
  let waiter: (() => void) | null = null;
  let closed = false;
  const wake = (): void => {
    const pending = waiter;
    waiter = null;
    pending?.();
  };
  return {
    push(text: string) {
      queue.push(encoder.encode(text));
      wake();
    },
    close() {
      closed = true;
      wake();
    },
    reader: {
      read() {
        if (queue.length > 0) return Promise.resolve({ done: false, value: queue.shift() });
        if (closed) return Promise.resolve({ done: true });
        return new Promise((resolve) => {
          waiter = () => {
            if (queue.length > 0) resolve({ done: false, value: queue.shift() });
            else resolve({ done: true });
          };
        });
      },
      cancel: () => {
        closed = true;
        return Promise.resolve();
      },
      releaseLock: () => undefined,
    },
  };
}

const jsonResponse = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

const errorResponse = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

const sessionFrame = (id: string): string => `event: session\ndata: {"session_id":"${id}","created":true}\n\n`;

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  sse: SseHarness;
  calls: string[];
}

function mountPlayground(agentsResponse: () => Response = () => errorResponse(404, { detail: "Not Found" })): Mounted {
  const sse = createSse();
  const calls: string[] = [];
  const mock = vi.fn(async (url: string) => {
    calls.push(url);
    if (url.endsWith("/models")) return jsonResponse([]);
    if (url.includes("/agents")) return agentsResponse();
    if (url.includes("/stats")) return jsonResponse({ session_id: "s-dom" });
    if (url.endsWith("/agent/stream")) return { ok: true, status: 200, body: { getReader: () => sse.reader } } as unknown as Response;
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
  return { wrapper, sse, calls };
}

async function submitPrompt(wrapper: Mounted["wrapper"], text: string): Promise<void> {
  await wrapper.find("textarea").setValue(text);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
}

const panelText = (wrapper: Mounted["wrapper"]): string =>
  (wrapper.find('[data-testid="agents-panel"]').text() || "").replace(/\s+/g, " ");

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("子智能体面板（DOM 响应式回归）", () => {
  it("空态文案", async () => {
    const { wrapper } = mountPlayground();
    await flushPromises();
    expect(panelText(wrapper)).toContain("还没有子智能体（主智能体可以自己决定派发）");
    expect(panelText(wrapper)).toContain("子智能体 · 0 运行中");
  });

  it("只有 session→agent 事件、没有任何其它 ref 变化时，面板行必须立刻出现", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "派个子智能体");

    // session 帧：先让面板拿到会话（此后本地状态只由 agent 帧驱动）
    sse.push(sessionFrame("s-dom"));
    await flushPromises();
    expect(wrapper.findAll(".agent")).toHaveLength(0);

    sse.push(
      agentFrame({
        id: "sub-1",
        name: "researcher-1",
        state: "running",
        task: "统计 docs 下章节数",
        running: 3,
        limit: 8,
        turns: 1,
        model: "qwen3.8-27b",
      }),
    );
    await flushPromises();

    expect(wrapper.findAll(".agent")).toHaveLength(1);
    expect(panelText(wrapper)).toContain("researcher-1");
    expect(panelText(wrapper)).toContain("运行中");
    expect(panelText(wrapper)).toContain("子智能体 · 3/8 运行中");
  });

  it("同一 id 的快照覆盖同一行（不新增行），状态徽标随之变化", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "派个子智能体");

    sse.push(agentFrame({ id: "sub-1", name: "researcher-1", state: "running", running: 1, limit: 8 }));
    await flushPromises();
    sse.push(
      agentFrame({ id: "sub-1", name: "researcher-1", state: "finished", result: "共 12 节", running: 0, limit: 8 }),
    );
    await flushPromises();

    expect(wrapper.findAll(".agent")).toHaveLength(1);
    expect(panelText(wrapper)).toContain("已完成");
    expect(panelText(wrapper)).toContain("完成 1");
  });

  it("非法 state 帧被丢弃但流不断，后续合法帧照常渲染", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "派个子智能体");

    sse.push(agentFrame({ id: "sub-1", name: "researcher-1", state: "paused", running: 1, limit: 8 }));
    await flushPromises();
    expect(wrapper.findAll(".agent")).toHaveLength(0);

    sse.push(agentFrame({ id: "sub-1", name: "researcher-1", state: "running", running: 1, limit: 8 }));
    await flushPromises();
    expect(wrapper.findAll(".agent")).toHaveLength(1);
  });

  it("可展开看 task / result，失败行直接给 error 原文", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "派个子智能体");

    sse.push(
      agentFrame({
        id: "sub-1",
        name: "researcher-1",
        state: "finished",
        task: "统计 docs 下章节数",
        result: "共 12 节",
        turns: 2,
        duration_ms: 8200,
        model: "qwen3.8-27b",
        running: 0,
        limit: 8,
      }),
    );
    await flushPromises();
    expect(wrapper.find(".agent__detail").exists()).toBe(false);

    await wrapper.find(".agent__row").trigger("click");
    expect(wrapper.find(".agent__detail").text()).toContain("统计 docs 下章节数");
    expect(wrapper.find(".agent__detail").text()).toContain("共 12 节");

    sse.push(agentFrame({ id: "sub-2", name: "writer", state: "failed", error: "超时 120s", running: 0, limit: 8 }));
    await flushPromises();
    expect(wrapper.find(".agent__error").text()).toContain("超时 120s");
    expect(panelText(wrapper)).toContain("失败 1");
  });

  it("回合结束后残留 running 标成未知结果，并用 GET /agent/{sid}/agents 重建", async () => {
    const { wrapper, sse, calls } = mountPlayground(() =>
      jsonResponse({
        session_id: "s-dom",
        limit: 8,
        running: 1,
        agents: [
          { id: "sub-1", name: "researcher-1", state: "running", turns: 1, running: 1, limit: 8 },
          { id: "sub-2", name: "writer", state: "finished", result: "ok", running: 1, limit: 8 },
        ],
      }),
    );
    await submitPrompt(wrapper, "派个子智能体");

    sse.push(sessionFrame("s-dom"));
    sse.push(agentFrame({ id: "sub-1", name: "researcher-1", state: "running", running: 1, limit: 8 }));
    await flushPromises();
    expect(panelText(wrapper)).toContain("运行中");

    sse.push('event: done\ndata: {"session_id":"s-dom","stop_reason":"settled"}\n\n');
    sse.close();
    await flushPromises();

    expect(calls.some((url) => url.endsWith("/agent/s-dom/agents"))).toBe(true);
    expect(wrapper.findAll(".agent")).toHaveLength(2);
    expect(panelText(wrapper)).toContain(AGENT_UNKNOWN_OUTCOME_LABEL);
  });

  it("刷新失败（后端未就绪）时面板保留已有行，不报错", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "派个子智能体");

    sse.push(sessionFrame("s-dom"));
    sse.push(agentFrame({ id: "sub-1", name: "researcher-1", state: "running", running: 1, limit: 8 }));
    await flushPromises();

    sse.push('event: done\ndata: {"session_id":"s-dom","stop_reason":"settled"}\n\n');
    sse.close();
    await flushPromises();

    expect(wrapper.findAll(".agent")).toHaveLength(1);
    expect(panelText(wrapper)).toContain(AGENT_UNKNOWN_OUTCOME_LABEL);
  });
});
