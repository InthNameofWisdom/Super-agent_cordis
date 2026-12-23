// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import UsagePanel from "../src/components/UsagePanel.vue";
import {
  decodeMessages,
  decodeSessions,
  describeSessionsHttpFailure,
  displayTitle,
  fetchMessages,
  fetchSessions,
  formatMessageCount,
  relativeTime,
  renameSession,
} from "../src/lib/sessions";

const NOW = 1_760_000_000_000; // ms

const sessionsPayload = {
  sessions: [
    { session_id: "s-old", title: "旧会话", created_at: 1750000000, updated_at: 1750000100, message_count: 6, session_file: "/x/old.jsonl", active: false },
    { session_id: "s-new", title: "新会话", created_at: 1750000500, updated_at: 1750000900, message_count: 2, session_file: "/x/new.jsonl", active: true },
  ],
  session_dir: ".sessions",
  dir_exists: true,
};

const messagesPayload = {
  session_id: "s-old",
  messages: [
    { role: "user", text: "老问题：统计 docs" },
    { role: "assistant", text: "老回答：共 3 篇", tools: [{ name: "read", args: { path: "docs/a.md" }, is_error: false, preview: "3 files" }] },
  ],
};

const ok = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

const fail = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

describe("decodeSessions（契约 v1.6 §3.7）", () => {
  it("解出完整字段", () => {
    const decoded = decodeSessions(sessionsPayload);
    expect(decoded?.session_dir).toBe(".sessions");
    expect(decoded?.dir_exists).toBe(true);
    expect(decoded?.sessions).toHaveLength(2);
    expect(decoded?.sessions[0]?.session_id).toBe("s-new");
    expect(decoded?.sessions[0]?.message_count).toBe(2);
    expect(decoded?.sessions[1]?.session_file).toBe("/x/old.jsonl");
  });

  it("坏条目丢弃、缺字段回落，并按 updated_at 倒序", () => {
    const decoded = decodeSessions({
      sessions: [
        { session_id: "a", updated_at: 30 },
        { session_id: "", title: "空 id" },
        { title: "没有 id" },
        "nope",
        null,
        { session_id: "b", title: 42, updated_at: "x", message_count: -3, active: "yes" },
      ],
    });
    expect(decoded?.sessions.map((item) => item.session_id)).toEqual(["a", "b"]);
    expect(decoded?.sessions[1]).toMatchObject({ title: "", updated_at: null, message_count: 0, active: false });
    expect(decoded?.dir_exists).toBe(false);
    expect(decoded?.session_dir).toBeNull();
  });

  it("非对象或 sessions 不是数组 → null", () => {
    expect(decodeSessions(null)).toBeNull();
    expect(decodeSessions({})).toBeNull();
    expect(decodeSessions({ sessions: "x" })).toBeNull();
  });
});

describe("decodeMessages（契约 v1.6 §3.7）", () => {
  it("解出 user / assistant 与 tools", () => {
    const decoded = decodeMessages(messagesPayload);
    expect(decoded?.session_id).toBe("s-old");
    expect(decoded?.messages).toHaveLength(2);
    expect(decoded?.messages[1]?.tools[0]).toEqual({
      name: "read",
      args: { path: "docs/a.md" },
      is_error: false,
      preview: "3 files",
    });
  });

  it("未知角色、空消息、坏 tools 一律丢弃", () => {
    const decoded = decodeMessages({
      session_id: "s",
      messages: [
        { role: "system", text: "系统" },
        { role: "assistant", text: "" },
        { role: "user", text: "留下我" },
        { role: "assistant", text: "带工具", tools: [{ args: {} }, { name: "ls", is_error: "x" }, "junk"] },
      ],
    });
    expect(decoded?.messages.map((message) => message.text)).toEqual(["留下我", "带工具"]);
    expect(decoded?.messages[1]?.tools).toEqual([{ name: "ls", args: {}, is_error: false, preview: "" }]);
  });

  it("缺 session_id 或 messages 非数组 → null", () => {
    expect(decodeMessages({ messages: [] })).toBeNull();
    expect(decodeMessages({ session_id: "s", messages: {} })).toBeNull();
  });
});

describe("toolResult 历史回放（契约 v1.6.1）", () => {
  it("解出 role=toolResult 与 tool 元信息", () => {
    const decoded = decodeMessages({
      session_id: "s-tr",
      messages: [
        { role: "user", text: "列文件" },
        { role: "toolResult", text: "a.md\nb.md", tool: { name: "ls", is_error: false } },
      ],
    });
    expect(decoded?.messages).toHaveLength(2);
    expect(decoded?.messages[1]).toEqual({
      role: "toolResult",
      text: "a.md\nb.md",
      tools: [],
      tool: { name: "ls", is_error: false },
    });
  });

  it("tool 缺省或形状不对 → tool 为 null（标题回落「工具结果」）", () => {
    const decoded = decodeMessages({
      session_id: "s-tr",
      messages: [
        { role: "toolResult", text: "只有输出" },
        { role: "toolResult", text: "tool 不是对象", tool: "ls" },
        { role: "toolResult", text: "tool 是空对象", tool: {} },
      ],
    });
    expect(decoded?.messages).toHaveLength(3);
    expect(decoded?.messages[0]?.tool).toBeNull();
    expect(decoded?.messages[1]?.tool).toBeNull();
    expect(decoded?.messages[2]?.tool).toEqual({ name: "", is_error: false });
  });

  it("is_error:true 被保留；非 toolResult 消息的 tool 恒为 null", () => {
    const decoded = decodeMessages({
      session_id: "s-tr",
      messages: [
        { role: "toolResult", text: "报错了", tool: { name: "shell", is_error: true } },
        { role: "assistant", text: "回答", tool: { name: "ignored", is_error: true } },
      ],
    });
    expect(decoded?.messages[0]?.tool).toEqual({ name: "shell", is_error: true });
    expect(decoded?.messages[1]?.tool).toBeNull();
  });

  it("未知 role 被忽略，其余消息（含 toolResult）照常解出", () => {
    const decoded = decodeMessages({
      session_id: "s-tr",
      messages: [
        { role: "system", text: "系统提示" },
        { role: "user", text: "问题" },
        { role: "toolResult", text: "输出", tool: { name: "read" } },
        { role: "assistant", text: "答案" },
        { role: "weird", text: "???" },
      ],
    });
    expect(decoded?.messages.map((message) => message.role)).toEqual(["user", "toolResult", "assistant"]);
  });
});

describe("时间与计数格式化", () => {
  it("relativeTime 五档", () => {
    const now = NOW;
    expect(relativeTime(now / 1000, now)).toBe("刚刚");
    expect(relativeTime(now / 1000 - 5 * 60, now)).toBe("5 分钟前");
    expect(relativeTime(now / 1000 - 3 * 3600, now)).toBe("3 小时前");
    expect(relativeTime(now / 1000 - 2 * 86400, now)).toBe("2 天前");
    const old = relativeTime(now / 1000 - 400 * 86400, now);
    expect(old).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(relativeTime(null, now)).toBe("—");
  });

  it("formatMessageCount / displayTitle", () => {
    expect(formatMessageCount(8)).toBe("8 条消息");
    expect(formatMessageCount(null)).toBe("—");
    expect(formatMessageCount(-3)).toBe("0 条消息");
    expect(displayTitle({ session_id: "s", title: "", created_at: null, updated_at: null, message_count: 0, session_file: null, active: false, mode: "work", permission: "read", workspace: null })).toBe("未命名会话");
  });
});

describe("HTTP 文案", () => {
  it("404 / 409 / 422 分开说人话", () => {
    expect(describeSessionsHttpFailure("rename", 404)).toContain("会话不存在");
    expect(describeSessionsHttpFailure("rename", 422)).toContain("标题不能为空");
    expect(describeSessionsHttpFailure("messages", 404)).toContain("无法切换");
    expect(describeSessionsHttpFailure("messages", 409)).toContain("会话文件已丢失");
    expect(describeSessionsHttpFailure("list", 500)).toContain("HTTP 500");
  });
});

describe("fetchSessions / renameSession / fetchMessages", () => {
  it("fetchSessions 打到 /sessions 并解出快照", async () => {
    const calls: string[] = [];
    const stub = (async (url: string) => {
      calls.push(url);
      return ok(sessionsPayload);
    }) as unknown as typeof fetch;
    const result = await fetchSessions("/base/", stub);
    expect(calls).toEqual(["/base/sessions"]);
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.data.sessions).toHaveLength(2);
  });

  it("fetchSessions 非 2xx → ok:false + 可读文案", async () => {
    const stub = (async () => fail(500, { detail: "boom" })) as unknown as typeof fetch;
    const result = await fetchSessions("", stub);
    expect(result.ok).toBe(false);
    if (result.ok) return;
    expect(result.error.status).toBe(500);
    expect(result.error.message).toContain("HTTP 500");
  });

  it("renameSession PATCH 到 /sessions/{id}，body 只有 title", async () => {
    const calls: Array<{ url: string; init?: RequestInit }> = [];
    const stub = (async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return ok({ session_id: "s-1", title: "新名字" });
    }) as unknown as typeof fetch;
    const result = await renameSession("", "s-1", "  新名字  ", stub);
    expect(result.ok).toBe(true);
    expect(calls[0]?.url).toBe("/sessions/s-1");
    expect(calls[0]?.init?.method).toBe("PATCH");
    expect(JSON.parse(String(calls[0]?.init?.body))).toEqual({ title: "新名字" });
  });

  it("renameSession 空标题不发请求，直接按后端口径报 422", async () => {
    const stub = vi.fn() as unknown as typeof fetch;
    const result = await renameSession("", "s-1", "   ", stub);
    expect(result.ok).toBe(false);
    expect(stub).not.toHaveBeenCalled();
    if (result.ok) return;
    expect(result.error.status).toBe(422);
  });

  it("fetchMessages 打到 /agent/{sid}/messages", async () => {
    const calls: string[] = [];
    const stub = (async (url: string) => {
      calls.push(url);
      return ok(messagesPayload);
    }) as unknown as typeof fetch;
    const result = await fetchMessages("/base/", "s-old", stub);
    expect(calls).toEqual(["/base/agent/s-old/messages"]);
    expect(result.ok).toBe(true);
  });

  it("fetchMessages 409（session file missing）→ 可读文案", async () => {
    const stub = (async () => fail(409, { detail: "session file missing" })) as unknown as typeof fetch;
    const result = await fetchMessages("", "s-old", stub);
    expect(result.ok).toBe(false);
    if (result.ok) return;
    expect(result.error.status).toBe(409);
    expect(result.error.message).toContain("会话文件已丢失");
  });

  it("fetchMessages 网络异常 → ok:false（status null）", async () => {
    const stub = (async () => {
      throw new Error("offline");
    }) as unknown as typeof fetch;
    const result = await fetchMessages("", "s-old", stub);
    expect(result.ok).toBe(false);
    if (result.ok) return;
    expect(result.error.status).toBeNull();
    expect(result.error.message).toContain("无法连接后端");
  });
});

const EMPTY_TALLY = { autoAttempts: 0, manualAttempts: 0, lastReason: null, pendingAuto: null };

describe("用量面板的 404 文案分两种（v1.6.1 之后）", () => {
  it("磁盘上有、只是未恢复（active:false）→ info 文案", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => fail(404, { detail: "session not found" })));
    const wrapper = mount(UsagePanel, { props: { sessionId: "s-1", tally: EMPTY_TALLY, sessionActive: false } });
    await flushPromises();

    const alert = wrapper.find(".usage__error");
    expect(alert.exists()).toBe(true);
    expect(alert.text()).toContain("该会话尚未恢复，发一条消息即可续聊");
    expect(alert.text()).not.toContain("会话不存在");
    expect(alert.classes()).toContain("ant-alert-info");
  });

  it("列表里也查不到（sessionActive:null）→ 保持「会话不存在」warning", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => fail(404, { detail: "session not found" })));
    const wrapper = mount(UsagePanel, { props: { sessionId: "s-ghost", tally: EMPTY_TALLY, sessionActive: null } });
    await flushPromises();

    const alert = wrapper.find(".usage__error");
    expect(alert.text()).toContain("会话不存在（HTTP 404）");
    expect(alert.classes()).toContain("ant-alert-warning");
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

const sseResponse = (sse: SseHarness): Response =>
  ({ ok: true, status: 200, body: { getReader: () => sse.reader } }) as unknown as Response;

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  sse: SseHarness;
  calls: Array<{ url: string; init?: RequestInit }>;
}

function mountApp(messagesResponse: () => Response = () => ok(messagesPayload)): Mounted {
  const sse = createSse();
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    if (url.endsWith("/models")) return ok([]);
    if (url.endsWith("/health")) return ok({ status: "ok" });
    if (url.endsWith("/sessions")) return ok(sessionsPayload);
    if (url.includes("/messages")) return messagesResponse();
    if (url.endsWith("/agent/stream")) return sseResponse(sse);
    if (url.includes("/stats")) return ok({ session_id: "s-old" });
    if (url.includes("/agents")) return fail(404, { detail: "Not Found" });
    return ok({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
  return { wrapper, sse, calls };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const text = (wrapper: Mounted["wrapper"]): string => wrapper.text().replace(/\s+/g, " ");

describe("左栏会话历史（DOM）", () => {
  it("渲染后端列表（标题 + 相对时间 + 消息数），点击后高亮当前会话", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    const items = wrapper.findAll(".sess__item");
    expect(items).toHaveLength(2);
    expect(items[0]?.attributes("data-session-id")).toBe("s-new");
    expect(items[0]?.text()).toContain("新会话");
    expect(items[0]?.text()).toContain("2 条消息");
    expect(wrapper.findAll(".sess__item.is-active")).toHaveLength(0);

    await wrapper.find('[data-session-id="s-old"]').trigger("click");
    await flushPromises();

    const active = wrapper.find(".sess__item.is-active");
    expect(active.attributes("data-session-id")).toBe("s-old");
    expect(active.attributes("aria-current")).toBe("true");
  });

  it("切换会话后把历史消息重建成只读回合，且下一轮请求带该 session_id", async () => {
    const { wrapper, sse, calls } = mountApp();
    await flushPromises();

    await wrapper.find('[data-session-id="s-old"]').trigger("click");
    await flushPromises();

    // 老问题 → 用户气泡；老回答 → 助手气泡；老工具 → ThoughtChain 里的工具卡
    expect(text(wrapper)).toContain("老问题：统计 docs");
    expect(text(wrapper)).toContain("老回答：共 3 篇");
    expect(wrapper.findAll(".tool")).toHaveLength(1);
    expect(wrapper.find(".tool__name").text()).toBe("read");
    expect(wrapper.find(".status__session").text()).toContain("s-old");

    await wrapper.find("textarea").setValue("继续");
    await wrapper.find("form").trigger("submit");
    await flushPromises();

    const stream = calls.find((call) => call.url.endsWith("/agent/stream"));
    expect(JSON.parse(String(stream?.init?.body))).toEqual({ prompt: "继续", session_id: "s-old" });
    sse.close();
    await flushPromises();
  });

  it("切换失败（409 会话文件已丢失）不落地：sessionId 不变且给可读提示", async () => {
    const { wrapper } = mountApp(() => fail(409, { detail: "session file missing" }));
    await flushPromises();

    await wrapper.find('[data-session-id="s-old"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".switch__error").text()).toContain("会话文件已丢失");
    expect(wrapper.findAll(".sess__item.is-active")).toHaveLength(0);
    expect(wrapper.find(".status__session").text()).toContain("—");
    expect(wrapper.findAll(".turn")).toHaveLength(0);
  });

  it("「新会话」只清本地：清空回合、不动后端（没有 DELETE）", async () => {
    const { wrapper, sse, calls } = mountApp();
    await flushPromises();

    await wrapper.find("textarea").setValue("第一条");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    sse.push('event: session\ndata: {"session_id":"s-new","created":true}\n\n');
    sse.push('event: done\ndata: {"session_id":"s-new","stop_reason":"settled"}\n\n');
    sse.close();
    await flushPromises();
    expect(wrapper.findAll(".turn")).toHaveLength(1);

    await wrapper.find(".side__new").trigger("click");
    await flushPromises();

    expect(wrapper.findAll(".turn")).toHaveLength(0);
    expect(wrapper.find(".status__session").text()).toContain("—");
    // 历史必须还在（旧会话没被删），只是当前不再是它
    expect(wrapper.findAll(".sess__item")).toHaveLength(2);
    expect(wrapper.findAll(".sess__item.is-active")).toHaveLength(0);
    expect(calls.some((call) => String(call.init?.method ?? "").toUpperCase() === "DELETE")).toBe(false);
  });

  it("列表读取失败一次 → 自动重试成功，不打扰用户", async () => {
    const sse = createSse();
    let first = true;
    const mock = vi.fn(async (url: string) => {
      if (url.endsWith("/models")) return ok([]);
      if (url.endsWith("/health")) return ok({ status: "ok" });
      if (url.includes("/agents")) return fail(404, { detail: "Not Found" });
      if (url.includes("/stats")) return ok({ session_id: "s" });
      if (url.endsWith("/sessions")) {
        if (first) {
          first = false;
          return fail(500, { detail: "boom" });
        }
        return ok(sessionsPayload);
      }
      return sseResponse(sse) as unknown as Response;
    });
    vi.stubGlobal("fetch", mock);
    const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
    await flushPromises();
    // 自动重试有 800ms 退避
    await new Promise((resolve) => setTimeout(resolve, 900));
    await flushPromises();

    // 重试成功 => 列表有数据、且不显示错误条（一次抖动不该惊动用户）
    expect(wrapper.findAll(".sess__item")).toHaveLength(2);
    expect(wrapper.find(".side__error").exists()).toBe(false);
    sse.close();
  });

  it("列表持续失败 → 警告 + 重试按钮重新请求", async () => {
    const sse = createSse();
    let attempts = 0;
    let recovered = false;
    const mock = vi.fn(async (url: string) => {
      if (url.endsWith("/models")) return ok([]);
      if (url.endsWith("/health")) return ok({ status: "ok" });
      if (url.includes("/agents")) return fail(404, { detail: "Not Found" });
      if (url.includes("/stats")) return ok({ session_id: "s" });
      if (url.endsWith("/sessions")) {
        attempts += 1;
        if (!recovered) return fail(500, { detail: "boom" });
        return ok(sessionsPayload);
      }
      return sseResponse(sse) as unknown as Response;
    });
    vi.stubGlobal("fetch", mock);
    const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
    await flushPromises();
    await new Promise((resolve) => setTimeout(resolve, 900));
    await flushPromises();

    // 首屏一次 + 自动重试一次，都没成功 => 才显示错误
    expect(attempts).toBeGreaterThanOrEqual(2);
    expect(wrapper.find(".side__error").text()).toContain("HTTP 500");
    expect(wrapper.findAll(".sess__item")).toHaveLength(0);

    recovered = true;
    await wrapper.find(".side__error .side__link").trigger("click");
    await flushPromises();

    expect(wrapper.findAll(".sess__item")).toHaveLength(2);
    expect(wrapper.find(".side__error").exists()).toBe(false);
    sse.close();
    await flushPromises();
  });

  it("历史里的 toolResult 渲染成只读折叠块，is_error 走 danger 色", async () => {
    const { wrapper } = mountApp(() =>
      ok({
        session_id: "s-old",
        messages: [
          { role: "user", text: "列文件" },
          { role: "toolResult", text: "a.md\nb.md", tool: { name: "ls", is_error: false } },
          { role: "assistant", text: "共 2 个文件" },
          { role: "user", text: "再跑一次" },
          { role: "toolResult", text: "boom", tool: { name: "shell", is_error: true } },
          { role: "toolResult", text: "没有 tool 字段的裸输出" },
        ],
      }),
    );
    await flushPromises();
    await wrapper.find('[data-session-id="s-old"]').trigger("click");
    await flushPromises();

    const blocks = wrapper.findAll(".toolresult");
    expect(blocks).toHaveLength(3);
    expect(blocks[0]?.find(".toolresult__head").text()).toContain("工具结果 · ls");
    expect(blocks[0]?.attributes("data-tone")).toBe("ok");
    expect(blocks[0]?.find(".toolresult__body").text()).toBe("a.md\nb.md");
    expect(blocks[1]?.attributes("data-tone")).toBe("err");
    expect(blocks[1]?.find(".toolresult__head").text()).toContain("shell");
    expect(blocks[2]?.find(".toolresult__head").text()).toContain("工具结果");
    expect(blocks[2]?.find(".toolresult__head").text()).not.toContain("·");
    // 只读回放：块内没有任何按钮 / 输入
    expect(wrapper.findAll(".toolresult button")).toHaveLength(0);
    expect(wrapper.findAll(".toolresult input")).toHaveLength(0);
  });
});
