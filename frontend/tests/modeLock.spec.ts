// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import { MODE_LABELS, decodeSessions } from "../src/lib/sessions";

/**
 * 契约 v1.8.2「同会话换 mode → 409」的前端三件事：
 * 1) 切会话 / 新建会话要清掉 composer 草稿（草稿属于写它的那条会话）；
 * 2) 模式只在空会话首屏的胶囊分段里可选，会话一开始首屏就消失（后端 409 不允许混用）；
 * 3) 会话列表按模式区分（徽标 + 本地筛选）。
 */

const sessionsPayload = {
  sessions: [
    {
      session_id: "s-chat",
      title: "聊天会话",
      created_at: 1750000000,
      updated_at: 1750000900,
      message_count: 2,
      session_file: "/x/chat.jsonl",
      active: false,
      mode: "chat",
    },
    {
      session_id: "s-work",
      title: "执行会话",
      created_at: 1750000500,
      updated_at: 1750000800,
      message_count: 4,
      session_file: "/x/work.jsonl",
      active: false,
      mode: "work",
    },
    {
      session_id: "s-out",
      title: "外呼会话",
      created_at: 1750000100,
      updated_at: 1750000700,
      message_count: 2,
      session_file: "/x/out.jsonl",
      active: false,
      mode: "outbound",
    },
  ],
  session_dir: ".sessions",
  dir_exists: true,
  retention_days: 30,
  total_bytes: 2048,
};

const messagesOf = (sessionId: string) => ({
  session_id: sessionId,
  messages: [
    { role: "user", text: `历史问题@${sessionId}` },
    { role: "assistant", text: `历史回答@${sessionId}` },
  ],
});

const ok = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

const fail = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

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
  calls: string[];
}

function mountApp(sessions: unknown = sessionsPayload): Mounted {
  const sse = createSse();
  const calls: string[] = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push(url);
    if (url.endsWith("/models")) return ok([]);
    if (url.endsWith("/health")) return ok({ status: "ok" });
    if (url.endsWith("/sessions")) return ok(sessions);
    if (url.includes("/messages")) return ok(messagesOf(url.split("/agent/")[1]?.split("/")[0] ?? "s"));
    if (url.endsWith("/agent/stream")) {
      void init;
      return sseResponse(sse);
    }
    if (url.includes("/stats")) return ok({ session_id: "s-work" });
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

const flat = (wrapper: Mounted["wrapper"]): string => wrapper.text().replace(/\s+/g, " ");
const composer = (wrapper: Mounted["wrapper"]): HTMLTextAreaElement =>
  wrapper.find("textarea").element as HTMLTextAreaElement;
const modeInputs = (wrapper: Mounted["wrapper"]) => wrapper.findAll(".hero__modes input[type=radio]");
const filterInputs = (wrapper: Mounted["wrapper"]) => wrapper.findAll(".side__filter input[type=radio]");

async function submitPrompt(wrapper: Mounted["wrapper"], text: string): Promise<void> {
  await wrapper.find("textarea").setValue(text);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
}

/** 空会话首屏里点中胶囊分段的某一态（antd 把 change 挂在 radio input 上）。 */
async function pickMode(wrapper: Mounted["wrapper"], index: number): Promise<void> {
  await modeInputs(wrapper)[index]?.trigger("change");
  await flushPromises();
}

async function pickFilter(wrapper: Mounted["wrapper"], index: number): Promise<void> {
  await filterInputs(wrapper)[index]?.trigger("change");
  await flushPromises();
}

describe("composer 草稿跟着会话走", () => {
  it("切换会话清空输入框里的文字（草稿不串会话）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await wrapper.find("textarea").setValue("这是给当前会话的草稿");
    expect(composer(wrapper).value).toBe("这是给当前会话的草稿");

    await wrapper.find('[data-session-id="s-chat"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".status__session").text()).toContain("s-chat");
    expect(composer(wrapper).value).toBe("");
  });

  it("新建会话清空输入框与插话队列草稿", async () => {
    const { wrapper, sse } = mountApp();
    await flushPromises();

    await submitPrompt(wrapper, "第一回合");
    sse.push('event: session\ndata: {"session_id":"s-live","created":true}\n\n');
    sse.push('event: queue\ndata: {"steering":["补一句：先别改配置"]}\n\n');
    await flushPromises();
    expect(wrapper.findAll(".queue__chip")).toHaveLength(1);

    sse.push('event: done\ndata: {"session_id":"s-live","stop_reason":"settled"}\n\n');
    sse.close();
    await flushPromises();

    await wrapper.find("textarea").setValue("半截草稿");
    await wrapper.find(".side__new").trigger("click");
    await flushPromises();

    expect(composer(wrapper).value).toBe("");
    expect(wrapper.findAll(".queue__chip")).toHaveLength(0);
    expect(wrapper.find(".queue").exists()).toBe(false);
    expect(wrapper.find(".status__session").text()).toContain("—");
  });
});

describe("模式只在空会话可选", () => {
  it("还没开始时首屏胶囊三态可点：选对话后状态条就是对话", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    // 首屏承载模式选择，顶栏不再有任何交互式模式控件
    expect(wrapper.find(".hero").exists()).toBe(true);
    expect(wrapper.find(".hero__welcome").text()).toContain("有什么我能帮你的吗？");
    expect(wrapper.find(".topbar__mode").exists()).toBe(false);
    // M2：顶栏只剩状态灯 / 模式·权限只读 Tag / 模型徽标 / 面板开关，一个单选项都没有
    // （「对话 / 轨迹」与「子智能体 / 用量 / 通话」搬进了右侧面板的 tab）。
    expect(wrapper.findAll(".topbar input[type=radio]")).toHaveLength(0);

    expect(modeInputs(wrapper)).toHaveLength(3);
    for (const input of modeInputs(wrapper)) expect(input.attributes("disabled")).toBeUndefined();
    expect(wrapper.find(".hero__locked").exists()).toBe(false);

    await pickMode(wrapper, 0);
    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("chat");
  });

  it("每个模式给一句说明，选中哪个就显示哪句（切到外呼后文案变化）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    expect(wrapper.find(".hero__hint").text()).toBe("读写文件、搜索、派子智能体，工具都在这一步里用");

    await pickMode(wrapper, 0);
    // chat 不是"零工具"：它挂着 ask（可以向你提问确认），只是没有读写/搜索/子智能体。
    expect(wrapper.find(".hero__hint").text()).toBe(
      "只聊天：不读写文件、不联网搜索，但可以向你提问确认",
    );

    await pickMode(wrapper, 2);
    const hint = wrapper.find(".hero__hint");
    expect(hint.text()).toBe("在「执行」的基础上再加语音外呼，打电话前要先授权");
    expect(hint.attributes("data-mode")).toBe("outbound");
    // 说明文字只是辅助：不承载控件的可点状态
    expect(hint.element.tagName.toLowerCase()).not.toBe("button");
  });

  it("会话一开始首屏就消失，顶栏与状态条只剩只读文案", async () => {
    const { wrapper, sse } = mountApp();
    await flushPromises();

    await submitPrompt(wrapper, "跑个命令");
    sse.push('event: session\ndata: {"session_id":"s-live","created":true}\n\n');
    await flushPromises();

    // 首屏（含胶囊分段）整块不存在：会话内没有可点的模式控件
    expect(wrapper.find(".hero").exists()).toBe(false);
    expect(wrapper.findAll(".hero__modes input[type=radio]")).toHaveLength(0);

    const tag = wrapper.find(".topbar__modeTag");
    expect(tag.exists()).toBe(true);
    expect(tag.text()).toBe("模式 执行");
    expect(tag.attributes("title")).toContain("换模式请点「新会话」");
    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("work");
  });

  it("打开 chat 模式的历史会话：首屏消失、只读文案显示对话（不沿用本地残留状态）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    // 先在空会话里把本地状态选成「外呼」，再打开一条 chat 历史会话
    await pickMode(wrapper, 2);
    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("outbound");

    await wrapper.find('[data-session-id="s-chat"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("chat");
    expect(wrapper.find(".topbar__modeTag").text()).toBe("模式 对话");
    expect(wrapper.find(".hero").exists()).toBe(false);
    expect(wrapper.findAll(".hero__modes input[type=radio]")).toHaveLength(0);
  });

  it("打开外呼模式的历史会话：首屏消失、只读文案显示外呼，不是默认的执行", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await wrapper.find('[data-session-id="s-out"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("outbound");
    expect(wrapper.find(".topbar__modeTag").text()).toBe("模式 外呼");
    expect(flat(wrapper)).not.toContain("模式 执行（会话内固定");
  });
});

describe("会话列表按模式区分", () => {
  it("每行渲染模式徽标（对话 / 执行 / 外呼各一条）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    const badges = wrapper.findAll(".sess__mode");
    expect(badges.map((badge) => badge.text())).toEqual(["对话", "执行", "外呼"]);
    expect(badges.map((badge) => badge.attributes("data-mode"))).toEqual(["chat", "work", "outbound"]);
  });

  it("筛选「执行」后只剩 work 行（本地过滤，不新增请求）", async () => {
    const { wrapper, calls } = mountApp();
    await flushPromises();
    const requestsBefore = calls.length;

    await pickFilter(wrapper, 2);

    const rows = wrapper.findAll(".sess__item");
    expect(rows).toHaveLength(1);
    expect(rows[0]?.attributes("data-session-id")).toBe("s-work");
    expect(rows[0]?.attributes("data-mode")).toBe("work");
    expect(calls.length).toBe(requestsBefore);
  });

  it("筛选结果为空时给空态文案（而不是空白列表）", async () => {
    const { wrapper } = mountApp({
      ...sessionsPayload,
      sessions: sessionsPayload.sessions.filter((entry) => entry.mode !== "outbound"),
    });
    await flushPromises();

    await pickFilter(wrapper, 3);

    expect(wrapper.findAll(".sess__item")).toHaveLength(0);
    const empty = wrapper.find(".side__filterEmpty");
    expect(empty.exists()).toBe(true);
    expect(empty.text()).toContain("没有「外呼」模式的会话");
  });
});

describe("mode 字段契约（v1.8.2）", () => {
  it("缺失 / 坏值一律按 work 处理，合法值原样保留", () => {
    const decoded = decodeSessions({
      sessions: [
        { session_id: "a" },
        { session_id: "b", mode: "chat" },
        { session_id: "c", mode: "outbound" },
        { session_id: "d", mode: "nonsense" },
      ],
    });
    const byId = new Map(decoded?.sessions.map((entry) => [entry.session_id, entry.mode]));
    expect(byId.get("a")).toBe("work");
    expect(byId.get("d")).toBe("work");
    expect(byId.get("b")).toBe("chat");
    expect(byId.get("c")).toBe("outbound");
    expect(MODE_LABELS).toEqual({ chat: "对话", work: "执行", outbound: "外呼" });
  });
});
