// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";

/**
 * 回归用例的目标：抓"响应式失效"这类纯函数测试抓不到的 bug。
 * 做法是让流里只出现**一种**事件，杜绝其它 ref（phase/sessionId/queue/statsTick）
 * 顺带触发的整树重渲染，然后断言 DOM 已经变了。
 */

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
  ({
    ok: false,
    status,
    json: async () => payload,
    text: async () => JSON.stringify(payload),
  }) as unknown as Response;

const sseResponse = (sse: SseHarness): Response =>
  ({ ok: true, status: 200, body: { getReader: () => sse.reader } }) as unknown as Response;

const sessionFrame = (id: string): string => `event: session\ndata: {"session_id":"${id}","created":true}\n\n`;

const ASK_TOOL_START =
  'event: tool_start\ndata: {"id":"t-ask","name":"mcp","args":{"action":"call","server":"ask","name":"ask_user","arguments":{}}}\n\n';

const QUESTION_FRAME =
  'event: question\ndata: {"question_id":"q-dom","header":"重启方式","question":"需要重启应用，您希望怎么重启？","options":[{"label":"我从 IDE 重启","description":"推荐"},{"label":"你来停旧进程并起新实例","description":null}],"multi_select":false,"allow_custom":true}\n\n';

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  sse: SseHarness;
  answerCalls: Array<{ url: string; body: unknown }>;
}

function mountPlayground(
  answerResponse: () => Response = () => jsonResponse({ ok: true, question_id: "q-dom", answer: { labels: [], custom: null } }),
): Mounted {
  const sse = createSse();
  const answerCalls: Array<{ url: string; body: unknown }> = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/models")) return jsonResponse([]);
    if (url.includes("/stats")) return jsonResponse({ session_id: "s-dom" });
    if (url.endsWith("/agent/stream")) return sseResponse(sse);
    if (url.endsWith("/answer")) {
      answerCalls.push({ url, body: JSON.parse(String(init?.body ?? "{}")) });
      return answerResponse();
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
  return { wrapper, sse, answerCalls };
}

async function submitPrompt(wrapper: Mounted["wrapper"], text: string): Promise<void> {
  await wrapper.find("textarea").setValue(text);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
}

const text = (wrapper: Mounted["wrapper"]): string => wrapper.text().replace(/\s+/g, " ");

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("turn rendering (响应式回归)", () => {
  it("re-renders on a bare delta with no other reactive change", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "列出文件");
    // 让 phase=streaming 的首次渲染先落定：之后 DOM 只能靠 delta 变化
    sse.push(sessionFrame("s-dom"));
    await flushPromises();
    expect(wrapper.find(".pill").attributes("data-phase")).toBe("streaming");
    expect(text(wrapper)).toContain("等待首包");

    sse.push('event: delta\ndata: {"text":"第一段文本"}\n\n');
    await flushPromises();

    expect(text(wrapper)).toContain("第一段文本");
    expect(wrapper.findAll(".text")).toHaveLength(1);

    sse.push('event: delta\ndata: {"text":"，接着第二段"}\n\n');
    await flushPromises();
    expect(text(wrapper)).toContain("第一段文本，接着第二段");
    sse.close();
    await flushPromises();
  });

  it("re-renders on a bare tool_start with no other reactive change", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "跑个命令");
    sse.push(sessionFrame("s-dom"));
    await flushPromises();

    sse.push('event: tool_start\ndata: {"id":"t1","name":"shell","args":{"cmd":"ls"}}\n\n');
    await flushPromises();

    expect(wrapper.findAll(".tool")).toHaveLength(1);
    expect(wrapper.find(".tool__name").text()).toBe("shell");
    expect(wrapper.find(".tool__state").attributes("data-state")).toBe("running");
    sse.close();
    await flushPromises();
  });

  it("shows the question card while the turn is still streaming, and hides the ask_user tool card", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "重启一下");
    sse.push(sessionFrame("s-dom"));
    await flushPromises();

    sse.push(ASK_TOOL_START);
    sse.push(QUESTION_FRAME);
    await flushPromises();

    // 回合尚未结束
    expect(wrapper.find(".pill").attributes("data-phase")).toBe("streaming");
    expect(wrapper.find(".asking")).toBeTruthy();
    expect(text(wrapper)).toContain("AI 正在等你回答");

    const card = wrapper.find(".ask");
    expect(card.exists()).toBe(true);
    expect(card.find(".ask__header").text()).toBe("重启方式");
    expect(card.find(".ask__question").text()).toContain("需要重启应用");
    const options = card.findAll(".ask__option");
    expect(options).toHaveLength(2);
    expect(options[0]?.text()).toContain("我从 IDE 重启");
    expect(options[0]?.text()).toContain("推荐");
    // mcp/ask_user 那一对工具卡被提问卡片覆盖
    expect(wrapper.findAll(".tool")).toHaveLength(0);
    // 还没选任何东西 → 提交按钮禁用
    expect(card.find(".ask__submit").attributes("disabled")).toBeDefined();
    expect(card.find(".ask__note").exists()).toBe(false);
  });

  it("answers over POST /agent/{sid}/answer and shows the submitted state", async () => {
    const { wrapper, sse, answerCalls } = mountPlayground();
    await submitPrompt(wrapper, "重启一下");
    sse.push(sessionFrame("s-dom"));
    sse.push(ASK_TOOL_START);
    sse.push(QUESTION_FRAME);
    await flushPromises();

    await wrapper.findAll(".ask__option")[0]?.trigger("click");
    expect(wrapper.find(".ask__submit").attributes("disabled")).toBeUndefined();
    await wrapper.find(".ask__submit").trigger("click");
    await flushPromises();

    expect(answerCalls).toHaveLength(1);
    expect(answerCalls[0]?.url).toContain("/agent/s-dom/answer");
    expect(answerCalls[0]?.body).toEqual({ question_id: "q-dom", labels: ["我从 IDE 重启"], custom: null });
    expect(wrapper.find(".ask__badge").text()).toBe("已提交：我从 IDE 重启");
    expect(wrapper.find(".asking").exists()).toBe(false);
    expect(wrapper.find(".ask__submit").exists()).toBe(false);
    sse.close();
    await flushPromises();
  });

  it("shows the 409 copy in the card when the question was already answered elsewhere", async () => {
    const { wrapper, sse } = mountPlayground(() => errorResponse(409, { detail: "already answered" }));
    await submitPrompt(wrapper, "重启一下");
    sse.push(sessionFrame("s-dom"));
    sse.push(ASK_TOOL_START);
    sse.push(QUESTION_FRAME);
    await flushPromises();

    await wrapper.findAll(".ask__option")[0]?.trigger("click");
    await wrapper.find(".ask__submit").trigger("click");
    await flushPromises();

    const badge = wrapper.find(".ask__badge").text();
    expect(badge).toContain("已经回答过了");
    expect(badge).toContain("HTTP 409");
    expect(wrapper.find(".ask").attributes("data-tone")).toBe("err");
    sse.close();
    await flushPromises();
  });

  it("marks an unanswered question as ended once the turn settles", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "重启一下");
    sse.push(sessionFrame("s-dom"));
    sse.push(ASK_TOOL_START);
    sse.push(QUESTION_FRAME);
    await flushPromises();

    sse.push('event: done\ndata: {"session_id":"s-dom","stop_reason":"settled"}\n\n');
    sse.close();
    await flushPromises();

    expect(wrapper.find(".ask__badge").text()).toBe("本轮已结束，未回答");
    expect(wrapper.find(".ask__note").text()).toContain("可能已在其它标签页回答");
    expect(wrapper.findAll(".ask__option")[0]?.attributes("disabled")).toBeDefined();
    expect(wrapper.find(".ask__submit").exists()).toBe(false);
    expect(wrapper.find(".asking").exists()).toBe(false);
  });

  it("renders the ask_unavailable terminal error instead of silently idling", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "重启一下");
    sse.push(sessionFrame("s-dom"));
    sse.push('event: error\ndata: {"code":"ask_unavailable","message":"AI 提问未在 15s 内到达后端"}\n\n');
    sse.close();
    await flushPromises();

    expect(text(wrapper)).toContain("ask_unavailable");
    expect(text(wrapper)).toContain("15s");
    expect(wrapper.find(".pill").attributes("data-phase")).toBe("error");
  });
});
