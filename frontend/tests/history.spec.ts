// @vitest-environment happy-dom
/**
 * 历史回放（实测回归）：点左栏历史会话时
 *  - 真的调用 GET /agent/{sid}/messages 并把记录渲染成时间线；
 *  - 模式/权限以 GET /agent/{sid}/state 为权威（/sessions 行只兜底）；
 *  - /messages 404 = 记录已不在磁盘上 → 空态，绝不冒充「新会话首屏」；
 *  - 输入框至少三行（首屏）/两行（会话坞）。
 */
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import { decodeSessionState, isHistoryGone } from "../src/lib/sessions";

const sessionsPayload = {
  sessions: [
    { session_id: "s-old", title: "旧会话", updated_at: 1750000100, message_count: 2, session_file: "/x/old.jsonl", active: true },
    // 记录已被清理的那条：列表里还看得见，/messages 却是 404。
    { session_id: "s-23ceeeeb", title: "已被清理的会话", updated_at: 1750000050, message_count: 4, session_file: null, active: false },
    // 只用来验证「/state 拿不到 → 回落到这一行」：行里写的是 chat。
    { session_id: "s-chat", title: "对话模式会话", mode: "chat", updated_at: 1750000000, message_count: 2, session_file: "/x/chat.jsonl", active: true },
  ],
  session_dir: ".sessions",
  dir_exists: true,
};

const messagesPayload = {
  session_id: "s-old",
  messages: [
    { role: "user", text: "老问题：统计 docs" },
    {
      role: "assistant",
      text: "老回答：共 3 篇",
      tools: [{ name: "read", args: { path: "docs/a.md" }, is_error: false, preview: "3 files" }],
    },
    { role: "toolResult", text: "docs/a.md 共 3 篇", tool: { name: "read", is_error: false } },
  ],
};

const ok = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

const fail = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

interface SseHarness {
  reader: {
    read: () => Promise<{ done: boolean; value?: Uint8Array }>;
    cancel: () => Promise<void>;
    releaseLock: () => void;
  };
  close: () => void;
}

function createSse(): SseHarness {
  const queue: Uint8Array[] = [];
  let closed = false;
  let waiter: (() => void) | null = null;
  return {
    close: () => {
      closed = true;
      waiter?.();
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

const sseResponse = (sse: SseHarness): Response =>
  ({ ok: true, status: 200, body: { getReader: () => sse.reader } }) as unknown as Response;

interface Stub {
  state?: (sessionId: string) => Response;
  messages?: (sessionId: string) => Response;
}

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  calls: Array<{ url: string; init?: RequestInit }>;
  sse: SseHarness;
}

function mountApp(stub: Stub = {}): Mounted {
  const sse = createSse();
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    const id = url.split("/agent/")[1]?.split("/")[0] ?? "";
    if (url.endsWith("/models")) return ok([]);
    if (url.endsWith("/health")) return ok({ status: "ok" });
    if (url.endsWith("/sessions")) return ok(sessionsPayload);
    if (url.endsWith("/state")) {
      if (stub.state) return stub.state(id);
      return ok({ session_id: id, mode: "work", permission: "read", mcp_servers: [], busy: false });
    }
    if (url.endsWith("/messages")) {
      if (stub.messages) return stub.messages(id);
      return ok(messagesPayload);
    }
    if (url.endsWith("/agent/stream")) return sseResponse(sse);
    if (url.includes("/stats")) return ok({ session_id: id });
    if (url.includes("/agents")) return fail(404, { detail: "Not Found" });
    return ok({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
  return { wrapper, calls, sse };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const flat = (wrapper: Mounted["wrapper"]): string => wrapper.text().replace(/\s+/g, " ");

const clickSession = async (wrapper: Mounted["wrapper"], id: string): Promise<void> => {
  await wrapper.find(`[data-session-id="${id}"]`).trigger("click");
  await flushPromises();
};

/** 内联 min-height 的像素值（没写就是 0）。 */
const inlinePx = (value: string): number => {
  const match = /^(\d+(?:\.\d+)?)px$/.exec(value.trim());
  return match ? Number(match[1]) : 0;
};

describe("历史回放：/messages + /state（实测回归）", () => {
  it("点历史会话 → 并发请求 /state 与 /messages，并渲染用户文本与工具步骤计数", async () => {
    const { wrapper, calls, sse } = mountApp();
    await flushPromises();

    await clickSession(wrapper, "s-old");

    const urls = calls.map((call) => call.url);
    expect(urls).toContain("/agent/s-old/state");
    expect(urls).toContain("/agent/s-old/messages");

    const body = flat(wrapper);
    expect(body).toContain("老问题：统计 docs");
    expect(body).toContain("老回答：共 3 篇");
    // 历史回放只读，但要给出"用了几次工具"的实数：1 个 tool 块 + 1 个 toolResult 块。
    expect(wrapper.find(".turn__tools").text()).toBe("2 个工具步骤");
    expect(wrapper.find(".status__session").text()).toContain("s-old");
    sse.close();
  });

  it("/state 返回 outbound 时顶栏显示「模式 外呼」（/sessions 行写的是 work）", async () => {
    const { wrapper, sse } = mountApp({
      state: (id) => ok({ session_id: id, mode: "outbound", permission: "write", mcp_servers: ["fs"], busy: false }),
    });
    await flushPromises();

    await clickSession(wrapper, "s-old");

    expect(wrapper.find(".topbar__modeTag").text()).toContain("外呼");
    // 权限同样以 /state 为准：行里没有 permission 字段（回落 read），这里是 write。
    expect(wrapper.find(".topbar__permissionTag").text()).toContain("工作区内修改");
    expect(wrapper.find(".status__mode").text()).toContain("模式 外呼");
    sse.close();
  });

  it("/messages 404（记录已不在磁盘上）→ 空态文案，且不显示首屏 hero", async () => {
    const { wrapper, sse } = mountApp({
      state: () => fail(404, { detail: "session not found" }),
      messages: () => fail(404, { detail: "transcript missing", reason: "session_row_and_file_missing" }),
    });
    await flushPromises();

    await clickSession(wrapper, "s-23ceeeeb");

    const card = wrapper.find('[data-testid="history-missing"]');
    expect(card.exists()).toBe(true);
    expect(card.text()).toContain("记录已不在磁盘上");
    // 关键回归：绝不是「新会话首屏」——hero 与快捷指令都不能出现。
    expect(wrapper.find(".hero").exists()).toBe(false);
    expect(wrapper.findAll(".turn")).toHaveLength(0);
    // 404 不是"切换失败"：id 已经落地，也没有报错条。
    expect(wrapper.find(".status__session").text()).toContain("s-23ceeeeb");
    expect(wrapper.find(".switch__error").exists()).toBe(false);
    sse.close();
  });

  it("切换过程中显示「加载中…」骨架，而不是先闪一屏空页", async () => {
    const gate: { release: (() => void) | null } = { release: null };
    const { wrapper, sse } = mountApp({
      messages: () =>
        ({
          ok: true,
          status: 200,
          json: () =>
            new Promise((resolve) => {
              gate.release = () => resolve(messagesPayload);
            }),
        }) as unknown as Response,
    });
    await flushPromises();

    await wrapper.find('[data-session-id="s-old"]').trigger("click");
    await flushPromises();

    const loading = wrapper.find('[data-testid="history-loading"]');
    expect(loading.exists()).toBe(true);
    expect(loading.text()).toContain("加载中");
    expect(wrapper.find(".hero").exists()).toBe(false);

    gate.release?.();
    await flushPromises();

    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(false);
    expect(flat(wrapper)).toContain("老问题：统计 docs");
    sse.close();
  });

  it("/state 拿不到（404）→ 回落到 /sessions 那一行的模式与权限", async () => {
    const { wrapper, sse } = mountApp({
      state: () => fail(404, { detail: "session not found" }),
    });
    await flushPromises();

    await clickSession(wrapper, "s-chat");

    // 行里写的是 chat：兜底必须用它，而不是钉死 work。
    expect(wrapper.find(".topbar__modeTag").text()).toContain("对话");
    expect(wrapper.find(".topbar__permissionTag").text()).toContain("仅可查看");
    sse.close();
  });

  it("空态会话仍可继续：发一条消息后让位给新一轮时间线", async () => {
    const { wrapper, sse } = mountApp({
      state: () => fail(404, { detail: "session not found" }),
      messages: () => fail(404, { detail: "transcript missing" }),
    });
    await flushPromises();

    await clickSession(wrapper, "s-23ceeeeb");
    expect(wrapper.find('[data-testid="history-missing"]').exists()).toBe(true);

    await wrapper.find("textarea").setValue("接着说");
    await wrapper.find("form").trigger("submit");
    await flushPromises();

    expect(wrapper.findAll(".turn")).toHaveLength(1);
    expect(wrapper.find('[data-testid="history-missing"]').exists()).toBe(false);
    sse.close();
  });

  it("首屏输入框至少三行高（内联 min-height ≥ 120px）", async () => {
    const { wrapper, sse } = mountApp();
    await flushPromises();

    const hero = wrapper.find(".hero__composer");
    expect(hero.exists()).toBe(true);
    const textarea = hero.find("textarea");
    const minHeight = inlinePx((textarea.element as HTMLTextAreaElement).style.minHeight);
    expect(minHeight).toBeGreaterThanOrEqual(120);
    sse.close();
  });

  it("会话态底部输入框至少两行高（内联 min-height ≥ 80px）", async () => {
    const { wrapper, sse } = mountApp();
    await flushPromises();

    await clickSession(wrapper, "s-old");

    const dock = wrapper.find(".dock .composer__input");
    expect(dock.exists()).toBe(true);
    const textarea = dock.find("textarea");
    const minHeight = inlinePx((textarea.element as HTMLTextAreaElement).style.minHeight);
    expect(minHeight).toBeGreaterThanOrEqual(80);
    sse.close();
  });
});

describe("decodeSessionState / isHistoryGone", () => {
  it("mode/permission 缺失回落到 null（不回落到 work/read）", () => {
    expect(decodeSessionState({ session_id: "s1" })).toEqual({
      session_id: "s1",
      mode: null,
      permission: null,
      mcp_servers: [],
      busy: false,
      resumed_from_file: false,
      // 契约 v1.8.6：workspace 同理 —— 老后端没给就是 null，调用方回落 /sessions 那一行。
      workspace: null,
    });
    expect(decodeSessionState({ session_id: "s1", mode: "outbound", permission: "write" })?.mode).toBe("outbound");
    expect(decodeSessionState({ session_id: "s1", workspace: "C:\\repo" })?.workspace).toBe("C:\\repo");
    expect(decodeSessionState({ messages: [] })).toBeNull();
  });

  it("只有 404 算「记录没了」；409 / 网络故障都不算", () => {
    expect(isHistoryGone({ status: 404, message: "x", detail: "transcript missing" })).toBe(true);
    expect(isHistoryGone({ status: 404, message: "x", detail: "session not found" })).toBe(true);
    expect(isHistoryGone({ status: 409, message: "x" })).toBe(false);
    expect(isHistoryGone({ status: null, message: "x" })).toBe(false);
  });
});
