// @vitest-environment happy-dom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import MessageText from "../src/components/MessageText.vue";
import Timeline from "../src/components/Timeline.vue";
import ToolStep from "../src/components/ToolStep.vue";
import type { TurnView } from "../src/lib/turnModel";

/**
 * M4：对话区打磨。
 * 工具步骤三态卡（默认折叠/失败默认展开）、代码块+复制、长消息默认全展开（不折叠）、
 * 流式指示、整轮失败重试、三种空态统一视觉 —— 每条都对着真实 DOM 与真实事件。
 */

const TOOL_DONE_PREVIEW = "README.md 第一行：super agent";

const mountTool = (props: Record<string, unknown> = {}) =>
  mount(ToolStep, {
    props: { name: "read", args: { path: "README.md" }, state: "done", preview: TOOL_DONE_PREVIEW, ...props },
  });

const source = (relative: string): string => readFileSync(resolve(process.cwd(), relative), "utf8");

describe("工具步骤卡：三态图标与状态文案", () => {
  it("运行中转圈 / 成功打勾 / 失败画叉，状态文案跟着 state 走", () => {
    const running = mountTool({ state: "running", preview: "" });
    expect(running.find(".tool__icon .anticon-loading").exists()).toBe(true);
    expect(running.find(".tool__state").attributes("data-state")).toBe("running");
    expect(running.find(".tool__state").text()).toBe("运行中");

    const done = mountTool({ state: "done" });
    expect(done.find(".tool__icon .anticon-check-circle").exists()).toBe(true);
    expect(done.find(".tool__state").text()).toBe("已完成");

    const error = mountTool({ state: "error", preview: "boom" });
    expect(error.find(".tool__icon .anticon-close-circle").exists()).toBe(true);
    expect(error.find(".tool__state").text()).toBe("失败");
    // 三张卡的根节点用同一个属性表达状态：失败态能一眼挑出来。
    expect(error.find(".tool").attributes("data-state")).toBe("error");
  });

  it("失败态用 error 色描边 + --sa-err-bg 底（与成功态可分的依据）", () => {
    const css = source("src/components/ToolStep.vue");
    const start = css.indexOf('.tool[data-state="error"]');
    expect(start).toBeGreaterThan(-1);
    const block = css.slice(start, css.indexOf("}", start));
    expect(block).toContain("var(--sa-err-fg");
    expect(block).toContain("var(--sa-err-bg");
  });
});

describe("工具步骤卡：折叠与展开", () => {
  it("成功态默认折叠，失败态默认展开", () => {
    const done = mountTool({ state: "done" });
    expect(done.find(".tool__preview").exists()).toBe(false);
    expect(done.find(".tool").attributes("data-open")).toBe("false");

    const error = mountTool({ state: "error", preview: "命令退出码 1" });
    expect(error.find(".tool__preview").text()).toBe("命令退出码 1");
    expect(error.find(".tool").attributes("data-open")).toBe("true");
  });

  it("点头部在折叠/展开之间切换", async () => {
    const done = mountTool({ state: "done" });
    expect(done.find(".tool__preview").exists()).toBe(false);

    await done.find(".tool__head").trigger("click");
    expect(done.find(".tool__preview").text()).toBe(TOOL_DONE_PREVIEW);
    expect(done.find(".tool__head").attributes("aria-expanded")).toBe("true");

    await done.find(".tool__head").trigger("click");
    expect(done.find(".tool__preview").exists()).toBe(false);
    expect(done.find(".tool__head").attributes("aria-expanded")).toBe("false");
  });

  it("没有任何输出时也不空着：给一句原因，而不是一个空 pre", () => {
    const running = mountTool({ state: "running", preview: "" });
    expect(running.find(".tool").attributes("data-open")).toBe("false");
    expect(running.find(".tool__preview").exists()).toBe(false);

    const error = mountTool({ state: "error", preview: "" });
    expect(error.find(".tool__preview").exists()).toBe(false);
    expect(error.find(".tool__empty").text()).toBe("后端没有给出输出预览");
  });

  it("参数摘要在头部一行截断，完整 JSON 走 title；无参数写破折号", () => {
    const long = { path: "a".repeat(200) };
    const card = mountTool({ args: long });
    const args = card.find(".tool__args");
    expect(args.text().endsWith("…")).toBe(true);
    expect(args.text().length).toBeLessThanOrEqual(121);
    expect(args.attributes("title")).toBe(JSON.stringify(long));

    expect(mountTool({ args: {} }).find(".tool__args").text()).toBe("—");
  });
});

describe("代码块：等宽 + 复制", () => {
  it("``` 块单独成块，右上角有复制按钮，正文不再当普通文本", () => {
    const wrapper = mount(MessageText, {
      props: { text: "看这段：\n```ts\nconst a = 1;\n```\n就这些。" },
    });

    const block = wrapper.find(".codeblock");
    expect(block.exists()).toBe(true);
    expect(wrapper.find(".codeblock__lang").text()).toBe("ts");
    expect(wrapper.find(".codeblock__code").text()).toBe("const a = 1;");
    expect(wrapper.find(".codeblock__copy").text()).toBe("复制");
    // 代码块之外的两段正文还在，且各有自己的 .text
    expect(wrapper.findAll(".text")).toHaveLength(2);
    expect(wrapper.text()).toContain("看这段：");
  });

  it("点「复制」调 navigator.clipboard.writeText（传的就是那段代码）", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    const wrapper = mount(MessageText, { props: { text: "```sh\nls -la\n```" } });
    await wrapper.find(".codeblock__copy").trigger("click");
    await flushPromises();

    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText).toHaveBeenCalledWith("ls -la");
    expect(wrapper.find(".codeblock__copy").attributes("data-copied")).toBe("true");
  });

  it("剪贴板不可用时静默失败：不抛错、不乱标已复制", async () => {
    const writeText = vi.fn(async () => {
      throw new Error("clipboard blocked");
    });
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    const wrapper = mount(MessageText, { props: { text: "```sh\nls\n```" } });
    await wrapper.find(".codeblock__copy").trigger("click");
    await flushPromises();

    expect(writeText).toHaveBeenCalledTimes(1);
    expect(wrapper.find(".codeblock__copy").attributes("data-copied")).toBeUndefined();
  });

  it("行内 code 单独上色，正文文字一个不少", () => {
    const wrapper = mount(MessageText, { props: { text: "先看 `saTokens.ts` 再改 `tokens`。" } });

    const inline = wrapper.findAll(".inlinecode");
    expect(inline.map((node) => node.text())).toEqual(["saTokens.ts", "tokens"]);
    expect(wrapper.find(".codeblock").exists()).toBe(false);
    expect(wrapper.text()).toBe("先看 saTokens.ts 再改 tokens。");
  });
});

describe("长消息默认全展开", () => {
  const lines = (count: number): string =>
    Array.from({ length: count }, (_, index) => `第 ${index + 1} 行`).join("\n");

  it("12 行与 20 行同等对待：一律全展开，没有「展开全部」按钮可点", () => {
    const short = mount(MessageText, { props: { text: lines(12) } });
    expect(short.find(".msg__fold").exists()).toBe(false);
    expect(short.find(".msg__body").attributes("data-folded")).toBeUndefined();

    // 超长消息不再有折叠态：默认就是全部内容，不需要用户点「展开全部」
    const long = mount(MessageText, { props: { text: lines(20) } });
    expect(long.find(".msg__fold").exists()).toBe(false);
    expect(long.find(".msg__body").attributes("data-folded")).toBeUndefined();
    expect(long.text()).toContain("第 1 行");
    expect(long.text()).toContain("第 20 行");
  });

  it("折叠的裁剪实现已从组件里删除（.msg__body 不再有 max-height 裁切）", () => {
    const css = source("src/components/MessageText.vue");
    // 根因就是 .msg__body[data-folded] 上的 max-height 把含图片/视频的整段 prose 一起裁了
    expect(css).not.toContain("FOLD_LINE_LIMIT");
    expect(css).not.toContain('data-folded="true"');
    expect(css).not.toContain("msg__fold");
    expect(css).not.toContain("max-height: calc(12 * 1.6em)");
  });
});

describe("三种空态统一视觉", () => {
  const turnView = (over: Partial<TurnView> = {}): TurnView => ({
    key: "k1",
    prompt: "读一下 README.md 第一行",
    ended: true,
    rows: [],
    toolSteps: 0,
    ...over,
  });

  it("加载骨架 / 记录已不在磁盘上 / 还没有回合 都走同一个 EmptyState 结构", () => {
    const loading = mount(Timeline, { props: { turns: [turnView()], loading: true } });
    const loadingCard = loading.find('[data-testid="history-loading"]');
    expect(loadingCard.exists()).toBe(true);
    expect(loadingCard.classes()).toContain("emptystate");
    expect(loadingCard.text()).toContain("加载中…");
    expect(loadingCard.find(".emptystate__icon .emptystate__bar").exists()).toBe(true);

    const missing = mount(Timeline, { props: { turns: [], historyMissing: true, sessionId: "s-gone" } });
    const missingCard = missing.find('[data-testid="history-missing"]');
    expect(missingCard.exists()).toBe(true);
    expect(missingCard.classes()).toContain("emptystate");
    expect(missingCard.find(".emptystate__glyph .anticon-history").exists()).toBe(true);
    expect(missingCard.text()).toContain("没有可回放的历史");
    expect(missingCard.text()).toContain("s-gone");

    const empty = mount(Timeline, { props: { turns: [] } });
    const emptyCard = empty.find('[data-testid="history-empty"]');
    expect(emptyCard.exists()).toBe(true);
    expect(emptyCard.classes()).toContain("emptystate");
    expect(emptyCard.find(".emptystate__glyph .anticon-message").exists()).toBe(true);
    expect(emptyCard.text()).toContain("还没有回合");
    // 三处都是"图标 + 主文案 + 说明"，没有第二套视觉
    expect(loadingCard.find(".emptystate__title").text()).toBe("加载中…");
    expect(missingCard.find(".emptystate__title").text()).toBe("没有可回放的历史");
    expect(emptyCard.find(".emptystate__title").text()).toBe("还没有回合");
  });
});

describe("流式指示与整轮失败重试（Timeline 契约）", () => {
  const turnView = (over: Partial<TurnView> = {}): TurnView => ({
    key: "k1",
    prompt: "读一下 README.md 第一行",
    ended: false,
    rows: [],
    toolSteps: 0,
    ...over,
  });

  it("流式中：助手侧给三点 + 一句；回合 ended 之后指示消失", async () => {
    const wrapper = mount(Timeline, { props: { turns: [turnView()], streaming: true } });
    const indicator = wrapper.find('[data-testid="streaming-indicator"]');
    expect(indicator.exists()).toBe(true);
    expect(indicator.findAll(".streaming__dots i")).toHaveLength(3);
    expect(indicator.text()).toContain("等待首包…");

    await wrapper.setProps({ turns: [turnView({ ended: true })] });
    expect(wrapper.find('[data-testid="streaming-indicator"]').exists()).toBe(false);
  });

  it("只有终态是 error 的回合才有重试按钮，点它把原 prompt 回传给父组件", async () => {
    const ok = mount(Timeline, { props: { turns: [turnView({ ended: true, status: "done" })] } });
    expect(ok.find('[data-testid="turn-retry"]').exists()).toBe(false);

    const failed = mount(Timeline, { props: { turns: [turnView({ ended: true, status: "error" })] } });
    const retry = failed.find('[data-testid="turn-retry"]');
    expect(retry.exists()).toBe(true);
    await retry.trigger("click");
    expect(failed.emitted("retry")?.[0]).toEqual(["读一下 README.md 第一行"]);
  });
});

/* ---------- 整轮失败 → 重试：走真实 send 路径，断言请求体 ---------- */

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

const mountApp = () => {
  const streams: SseHarness[] = [];
  const bodies: Array<Record<string, unknown>> = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/models")) return jsonResponse([]);
    if (url.includes("/stats")) return jsonResponse({ session_id: "s-m4" });
    if (url.endsWith("/agent/stream")) {
      bodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      const sse = createSse();
      streams.push(sse);
      return { ok: true, status: 200, body: { getReader: () => sse.reader } } as unknown as Response;
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
  return { wrapper, streams, bodies };
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("整轮失败可重试", () => {
  it("后端 error 帧把回合标成失败 → 出现「重试这一轮」；点它用同一 prompt 再发一次", async () => {
    const { wrapper, streams, bodies } = mountApp();
    await flushPromises();

    await wrapper.find("textarea").setValue("读一下 README.md 第一行");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(bodies).toHaveLength(1);

    streams[0]?.push('event: session\ndata: {"session_id":"s-m4","created":true}\n\n');
    streams[0]?.push('event: error\ndata: {"code":"internal","message":"后端炸了"}\n\n');
    streams[0]?.close();
    await flushPromises();

    // 失败是后端给的终态（error 帧），不是界面上猜出来的
    expect(wrapper.find('[data-turn-status="error"]').exists()).toBe(true);
    expect(wrapper.find(".block__error").exists()).toBe(true);
    const retry = wrapper.find('[data-testid="turn-retry"]');
    expect(retry.exists()).toBe(true);

    await retry.trigger("click");
    await flushPromises();

    expect(bodies).toHaveLength(2);
    expect(bodies[1]?.prompt).toBe("读一下 README.md 第一行");
    // 重试走的就是普通发送：除了"这次已经有会话了"带上的 session_id，没有别的特供字段
    const withoutSession = (body: Record<string, unknown> | undefined): string[] =>
      Object.keys(body ?? {}).filter((key) => key !== "session_id").sort();
    expect(withoutSession(bodies[1])).toEqual(withoutSession(bodies[0]));
    expect(bodies[1]?.session_id).toBe("s-m4");

    streams[1]?.close();
    await flushPromises();
  });
});
