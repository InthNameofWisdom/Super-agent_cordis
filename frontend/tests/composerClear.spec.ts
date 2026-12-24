// @vitest-environment happy-dom
import { defineComponent, h, ref } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import type { VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import Composer from "../src/components/Composer.vue";
import { Sender } from "ant-design-x-vue";

/**
 * 发送后输入框必须清空。
 *
 * 真实浏览器里 Enter 提交之后，Chrome 会对 textarea 补发一次原生 change（e.target.value 还是旧文本），
 * ant-design-vue 的 TextArea 把它当新输入经 Sender 的 update:value 回写给 v-model ——
 * 父组件刚清空的 prompt 又被填回旧文本。这里把三条提交路径与两条回归路径都钉死。
 */

const textareaOf = (wrapper: VueWrapper): HTMLTextAreaElement =>
  wrapper.find("textarea").element as HTMLTextAreaElement;

/** 和 AgentPlayground 一样用 v-model:value 把 Composer 接成受控，send 时清空 prompt（真实现场）。 */
const Host = defineComponent({
  props: { allowSend: { type: Boolean, default: true } },
  setup() {
    const value = ref("发送前的内容");
    return { value };
  },
  render() {
    return h(Composer, {
      value: this.value,
      "onUpdate:value": (next: string) => {
        this.value = next;
      },
      // allowSend=false ⇒ 父组件的 canSend 恒为假（等价于流式中 send() 直接 return、prompt 不清）
      canSend: this.allowSend && this.value.trim().length > 0,
      onSend: () => {
        if (this.allowSend) this.value = "";
      },
      mode: "work",
      modeLabel: "执行",
      permission: "read",
      permissionLabel: "仅可查看",
      permissionChipLabel: "仅可查看",
    });
  },
});

const mountHost = (allowSend = true): VueWrapper =>
  mount(Host, { props: { allowSend } }) as unknown as VueWrapper;

/** Sender 拿到的受控值（父组件 -> Composer -> Sender 这一条链上的 value）。 */
const senderValue = (wrapper: VueWrapper): string => {
  const sender = wrapper.findComponent(Sender);
  return String(sender.props("value") ?? "");
};

describe("发送后输入框清空", () => {
  it("form submit（点发送按钮）：textarea 的 DOM 值与 Sender 的受控值都归零", async () => {
    const wrapper = mountHost();
    expect(textareaOf(wrapper).value).toBe("发送前的内容");

    await wrapper.find("form").trigger("submit");
    await flushPromises();

    expect(wrapper.findComponent(Composer).emitted("send")).toHaveLength(1);
    expect(textareaOf(wrapper).value).toBe("");
    expect(senderValue(wrapper)).toBe("");
  });

  it("Enter（Sender 自己的 keydown 提交）：同样清空，不留下上次输入的内容", async () => {
    const wrapper = mountHost();
    const textarea = wrapper.find("textarea");
    await textarea.setValue("回车发送的内容");
    expect(textareaOf(wrapper).value).toBe("回车发送的内容");

    await textarea.trigger("keydown", { key: "Enter" });
    await flushPromises();

    expect(wrapper.findComponent(Composer).emitted("send")).toHaveLength(1);
    expect(textareaOf(wrapper).value).toBe("");
    expect(senderValue(wrapper)).toBe("");
  });

  it("不放行发送（canSend=false，例如流式中）时不动 DOM：草稿不被吃掉", async () => {
    const wrapper = mountHost(false);
    const textarea = wrapper.find("textarea");
    await textarea.setValue("流式中的半截草稿");

    await textarea.trigger("keydown", { key: "Enter" });
    await flushPromises();

    expect(textareaOf(wrapper).value).toBe("流式中的半截草稿");
  });
});

/* ---------- 真实现场：AgentPlayground 里 retryTurn / switchSession 两条回归 ---------- */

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
      mode: "work",
    },
  ],
  session_dir: ".sessions",
  dir_exists: true,
  retention_days: 30,
  total_bytes: 1024,
};

interface Mounted {
  wrapper: VueWrapper;
  streams: SseHarness[];
  bodies: Array<Record<string, unknown>>;
}

function mountApp(): Mounted {
  const streams: SseHarness[] = [];
  const bodies: Array<Record<string, unknown>> = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/models")) return jsonResponse([]);
    if (url.endsWith("/sessions")) return jsonResponse(sessionsPayload);
    if (url.includes("/messages")) return jsonResponse({ session_id: "s-chat", messages: [] });
    if (url.includes("/stats")) return jsonResponse({ session_id: "s-live" });
    if (url.endsWith("/agent/stream")) {
      bodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      const sse = createSse();
      streams.push(sse);
      return { ok: true, status: 200, body: { getReader: () => sse.reader } } as unknown as Response;
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } }) as unknown as VueWrapper;
  return { wrapper, streams, bodies };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("回归：重试 / 切会话 两条路径", () => {
  it("retryTurn 先把原 prompt 塞回输入框再 send()：重试仍把原 prompt 发出去，且发完输入框是空的", async () => {
    const { wrapper, streams, bodies } = mountApp();
    await flushPromises();

    await wrapper.find("textarea").setValue("重试用的 prompt");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(bodies).toHaveLength(1);
    expect(textareaOf(wrapper).value).toBe("");

    streams[0]?.push('event: session\ndata: {"session_id":"s-live","created":true}\n\n');
    streams[0]?.push('event: error\ndata: {"code":"internal","message":"后端炸了"}\n\n');
    streams[0]?.close();
    await flushPromises();

    await wrapper.find('[data-testid="turn-retry"]').trigger("click");
    await flushPromises();

    // 重试走的就是普通发送：原 prompt 照样出门
    expect(bodies).toHaveLength(2);
    expect(bodies[1]?.prompt).toBe("重试用的 prompt");
    // send() 里的清空照常生效：输入框不留上次输入的内容
    expect(textareaOf(wrapper).value).toBe("");

    streams[1]?.close();
    await flushPromises();
  });

  it("switchSession 仍清空 composer 草稿（老行为不变）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await wrapper.find("textarea").setValue("这是给当前会话的草稿");
    expect(textareaOf(wrapper).value).toBe("这是给当前会话的草稿");

    await wrapper.find('[data-session-id="s-chat"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".status__session").text()).toContain("s-chat");
    expect(textareaOf(wrapper).value).toBe("");
  });

  it("newSession 仍清空 composer 草稿（老行为不变）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await wrapper.find("textarea").setValue("半截草稿");
    await wrapper.find(".side__new").trigger("click");
    await flushPromises();

    expect(textareaOf(wrapper).value).toBe("");
    expect(wrapper.find(".status__session").text()).toContain("—");
  });
});
