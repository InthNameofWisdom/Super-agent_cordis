// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import QuestionCard from "../src/components/QuestionCard.vue";
import {
  applyApprovalToken,
  describeCallOutcome,
  extractPhone,
  formatCallClock,
  questionPhone,
  voiceAudioUrl,
} from "../src/lib/call";
import type { AgentMode, QuestionData } from "../src/types";

/**
 * P3b 回归用例：模式切换（切=新会话）、通话时间轴归约、音频地址拼装、外呼授权。
 * 组件用例沿用 playground.spec.ts 的做法：只往流里推一种事件，断言 DOM 真的变了。
 */

interface SseHarness {
  push: (text: string) => void;
  close: () => void;
  reader: {
    read: () => Promise<{ done: boolean; value?: Uint8Array }>;
    cancel: () => Promise<void>;
    releaseLock: () => void;
  };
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
const sseResponse = (sse: SseHarness): Response =>
  ({ ok: true, status: 200, body: { getReader: () => sse.reader } }) as unknown as Response;

const sessionFrame = (id: string): string => `event: session\ndata: {"session_id":"${id}","created":true}\n\n`;

const CALL_ID = "c-1a2b3c4d";

const callStartFrame = (callId: string): string => `event: call_start\ndata: {"call_id":"${callId}"}\n\n`;

function callTurnFrame(payload: Record<string, unknown>): string {
  return "event: call_turn\ndata: " + JSON.stringify(payload) + "\n\n";
}

function callEndFrame(payload: Record<string, unknown>): string {
  return "event: call_end\ndata: " + JSON.stringify(payload) + "\n\n";
}

const wrappers: Array<{ unmount: () => void }> = [];

function track<T extends { unmount: () => void }>(wrapper: T): T {
  wrappers.push(wrapper);
  return wrapper;
}

interface StreamCall {
  url: string;
  body: Record<string, unknown>;
}

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  sse: SseHarness;
  streams: StreamCall[];
}

function mountPlayground(): Mounted {
  const sse = createSse();
  const streams: StreamCall[] = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/models")) return jsonResponse([]);
    if (url.includes("/stats")) return jsonResponse({ session_id: "s-call" });
    if (url.endsWith("/agent/stream")) {
      streams.push({ url, body: JSON.parse(String(init?.body ?? "{}")) });
      return sseResponse(sse);
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = track(mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } }));
  return { wrapper, sse, streams };
}

async function submitPrompt(wrapper: Mounted["wrapper"], text: string): Promise<void> {
  await wrapper.find("textarea").setValue(text);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
}

/** 切模式 = 点中空会话首屏胶囊分段的单选项（antd 把 change 挂在 input 上）。 */
async function pickMode(wrapper: Mounted["wrapper"], index: number): Promise<void> {
  const inputs = wrapper.findAll(".hero__modes input[type=radio]");
  await inputs[index]?.trigger("change");
  await flushPromises();
}

const flat = (wrapper: Mounted["wrapper"]): string => wrapper.text().replace(/\s+/g, " ");

const CALL_QUESTION: QuestionData = {
  question_id: "q-call",
  header: "外呼确认",
  question: "需要跟商家确认发货时间，现在打过去吗？",
  options: [
    { label: "现在打", description: "商家号码 +8613800000000，已同意接听" },
    { label: "先发短信", description: null },
  ],
  multi_select: false,
  allow_custom: true,
};

interface CardCalls {
  approvals: StreamCall[];
  answers: StreamCall[];
}

function mountCard(options: {
  mode?: AgentMode;
  approval?: () => Response;
  answer?: () => Response;
  question?: QuestionData;
}): { wrapper: ReturnType<typeof mount>; calls: CardCalls } {
  const calls: CardCalls = { approvals: [], answers: [] };
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("/voice/approval")) {
      calls.approvals.push({ url, body: JSON.parse(String(init?.body ?? "{}")) });
      return options.approval ? options.approval() : jsonResponse({ token: "v1.token-abc", expires_at: 1, to: "+8613800000000" });
    }
    if (url.endsWith("/answer")) {
      calls.answers.push({ url, body: JSON.parse(String(init?.body ?? "{}")) });
      return options.answer ? options.answer() : jsonResponse({ ok: true });
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = track(
    mount(QuestionCard, {
      props: {
        question: options.question ?? CALL_QUESTION,
        sessionId: "s-call",
        apiBase: "",
        mode: options.mode ?? "outbound",
      },
    }),
  );
  return { wrapper, calls };
}

/** antd message 直接挂到 body：用它当「用户确实看到了提示」的证据。 */
const messageCount = (): number => document.querySelectorAll(".ant-message-notice-content").length;

function newMessageText(before: number): string {
  const nodes = Array.from(document.querySelectorAll(".ant-message-notice-content")).slice(before);
  return nodes.map((node) => node.textContent ?? "").join(" | ");
}

const failureDetail = (wrapper: ReturnType<typeof mount>): string => {
  const events = wrapper.emitted("failed") ?? [];
  const first = events[0] as unknown[] | undefined;
  return String(first?.[0] ?? "");
};

afterEach(() => {
  for (const wrapper of wrappers.splice(0)) wrapper.unmount();
  vi.unstubAllGlobals();
});

describe("模式切换", () => {
  it("默认 work：请求体不带 mode 字段，会话开始后模式锁定", async () => {
    const { wrapper, sse, streams } = mountPlayground();
    await submitPrompt(wrapper, "第一回合");
    sse.push(sessionFrame("s-call"));
    sse.push('event: done\ndata: {"session_id":"s-call","stop_reason":"settled"}\n\n');
    sse.close();
    await flushPromises();
    expect(streams).toHaveLength(1);
    // 默认 work：不发 mode 字段（后端默认值就是 work）
    expect(streams[0]?.body.mode).toBeUndefined();
    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("work");
    // 会话已开始：首屏（模式胶囊）整块消失，顶栏只留只读文字说明这是什么模式
    expect(wrapper.find(".hero").exists()).toBe(false);
    expect(wrapper.findAll(".hero__modes input[type=radio]")).toHaveLength(0);
    expect(wrapper.find(".topbar__modeTag").text()).toBe("模式 执行");
  });

  it("空会话里选外呼：下一条流请求体带 mode", async () => {
    const { wrapper, sse, streams } = mountPlayground();
    await pickMode(wrapper, 2);
    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("outbound");
    expect(flat(wrapper)).toContain("模式 外呼");
    // 还没开始：既没有回放回合，也没有 sessionId
    expect(wrapper.findAll(".turn")).toHaveLength(0);
    expect(wrapper.find(".status__session").text()).toContain("—");

    await submitPrompt(wrapper, "打给商家");
    expect(streams).toHaveLength(1);
    expect(streams[0]?.body.mode).toBe("outbound");
    expect(streams[0]?.body.session_id).toBeUndefined();
    sse.close();
    await flushPromises();
  });

  it("chat 模式隐藏子智能体入口（没有工具就不给假入口）", async () => {
    const { wrapper } = mountPlayground();
    // M2：「子智能体」是右侧面板的一个 tab —— work 模式在，chat 模式整页不存在。
    expect(wrapper.find('.panelpane[data-tab="agents"]').exists()).toBe(true);
    await pickMode(wrapper, 0);
    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("chat");
    expect(wrapper.find('.panelpane[data-tab="agents"]').exists()).toBe(false);
    expect(wrapper.find('.panelpane[data-tab="trace"]').exists()).toBe(true);
  });
});

describe("通话时间轴", () => {
  it("call_start 渲染通话中卡片：只有 call_id 尾号与计时，没有号码", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "给商家打电话");
    sse.push(sessionFrame("s-call"));
    await flushPromises();

    sse.push(callStartFrame(CALL_ID));
    await flushPromises();

    const card = wrapper.find(".call");
    expect(card.exists()).toBe(true);
    expect(card.find(".call__state").text()).toBe("通话中");
    expect(card.find(".call__tail").text()).toContain("3c4d");
    expect(card.find(".call__timer").text()).toBe("00:00");
    expect(card.find("footer").exists()).toBe(false);
    expect(flat(wrapper)).not.toContain("+86");
  });

  it("merchant 气泡标「对方」靠右，assistant 标「助手」靠左", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "给商家打电话");
    sse.push(sessionFrame("s-call"));
    sse.push(callStartFrame(CALL_ID));
    sse.push(
      callTurnFrame({
        call_id: CALL_ID,
        role: "assistant",
        text: "您好，我想确认今天的发货时间。",
        at_ms: 1200,
        audio_path: ".evidence/call/" + CALL_ID + "/play_00.wav",
      }),
    );
    sse.push(callTurnFrame({ call_id: CALL_ID, role: "merchant", text: "今天下午四点前发出。", at_ms: 5200 }));
    await flushPromises();

    // M2：同一份通话数据在右侧面板「通话」tab 里也画一遍，这里只数时间线上的那张卡。
    const turns = wrapper.findAll(".turn .call__turn");
    expect(turns).toHaveLength(2);
    expect(turns[0]?.attributes("data-role")).toBe("assistant");
    expect(turns[0]?.find(".call__who").text()).toBe("助手");
    expect(turns[1]?.attributes("data-role")).toBe("merchant");
    expect(turns[1]?.find(".call__who").text()).toBe("对方");
    expect(turns[1]?.text()).toContain("今天下午四点前发出");
  });

  it("有 audio_path 时播放器地址拼成 {apiBase}/voice/audio/{call_id}/{basename}", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "给商家打电话");
    sse.push(sessionFrame("s-call"));
    sse.push(callStartFrame(CALL_ID));
    sse.push(
      callTurnFrame({
        call_id: CALL_ID,
        role: "assistant",
        text: "您好。",
        at_ms: 0,
        audio_path: ".evidence/call/" + CALL_ID + "/play_00.wav",
      }),
    );
    await flushPromises();

    const players = wrapper.findAll(".turn .call__turn audio");
    expect(players).toHaveLength(1);
    expect(players[0]?.attributes("src")).toBe("/voice/audio/" + CALL_ID + "/play_00.wav");
    expect(players[0]?.attributes("controls")).toBeDefined();
  });

  it("audio_path 缺失时不给播放器（不编造地址）", async () => {
    const { wrapper, sse } = mountPlayground();
    await submitPrompt(wrapper, "给商家打电话");
    sse.push(sessionFrame("s-call"));
    sse.push(callStartFrame(CALL_ID));
    sse.push(callTurnFrame({ call_id: CALL_ID, role: "merchant", text: "喂？", at_ms: 900 }));
    await flushPromises();

    expect(wrapper.findAll(".turn .call__turn")).toHaveLength(1);
    expect(wrapper.findAll(".turn .call__turn audio")).toHaveLength(0);
  });

  const OUTCOMES: Array<{ outcome: string; copy: string }> = [
    { outcome: "completed", copy: "已完成" },
    { outcome: "hung_up", copy: "对方挂机" },
    { outcome: "timeout", copy: "超时" },
    { outcome: "error", copy: "出错" },
  ];

  for (const item of OUTCOMES) {
    it(`call_end outcome=${item.outcome} 显示「${item.copy}」+ 时长 + 录音文件名`, async () => {
      const { wrapper, sse } = mountPlayground();
      await submitPrompt(wrapper, "给商家打电话");
      sse.push(sessionFrame("s-call"));
      sse.push(callStartFrame(CALL_ID));
      sse.push(callTurnFrame({ call_id: CALL_ID, role: "assistant", text: "您好。", at_ms: 0 }));
      sse.push(
        callEndFrame({
          call_id: CALL_ID,
          outcome: item.outcome,
          duration_ms: 65000,
          transcript_path: ".evidence/call/" + CALL_ID + "/transcript.jsonl",
        }),
      );
      await flushPromises();

      const card = wrapper.find(".call");
      expect(card.find(".call__state").text()).toBe("通话已结束");
      expect(card.find(".call__outcome").text()).toBe(item.copy);
      expect(card.find(".call__duration").text()).toContain("01:05");
      // 录音文本只显示文件名：不给点不动的假链接
      expect(card.find(".call__transcript").text()).toContain("transcript.jsonl");
      expect(card.find(".call__transcript").text()).not.toContain(".evidence");
      expect(card.findAll("a")).toHaveLength(0);
    });
  }
});

describe("电话号识别与授权纯函数", () => {
  it("extractPhone：无号码 → null，多个号码取第一个", () => {
    expect(extractPhone("没有号码的一段话")).toBeNull();
    expect(extractPhone("短号 12345 不算")).toBeNull();
    expect(extractPhone("先打 +8613800000000 再打 13900000002")).toBe("+8613800000000");
    expect(extractPhone("号码 13900000002，备用 +8613800000000")).toBe("13900000002");
  });

  it("questionPhone 只认问题正文与已选选项", () => {
    expect(questionPhone(CALL_QUESTION, [])).toBeNull();
    expect(questionPhone(CALL_QUESTION, ["先发短信"])).toBeNull();
    expect(questionPhone(CALL_QUESTION, ["现在打"])).toBe("+8613800000000");
  });

  it("voiceAudioUrl：只取 basename 并去掉 apiBase 尾部斜杠，没有 audio_path 就是 null", () => {
    expect(voiceAudioUrl("", CALL_ID, ".evidence/call/" + CALL_ID + "/play_00.wav")).toBe(
      "/voice/audio/" + CALL_ID + "/play_00.wav",
    );
    expect(voiceAudioUrl("http://127.0.0.1:8000/", CALL_ID, "play_01.mp3")).toBe(
      "http://127.0.0.1:8000/voice/audio/" + CALL_ID + "/play_01.mp3",
    );
    expect(voiceAudioUrl("", CALL_ID, null)).toBeNull();
  });

  it("formatCallClock 与四种 outcome 文案", () => {
    expect(formatCallClock(0)).toBe("00:00");
    expect(formatCallClock(65000)).toBe("01:05");
    expect(formatCallClock(3600000)).toBe("60:00");
    expect(describeCallOutcome("completed")).toBe("已完成");
    expect(describeCallOutcome("hung_up")).toBe("对方挂机");
    expect(describeCallOutcome("timeout")).toBe("超时");
    expect(describeCallOutcome("error")).toBe("出错");
  });

  it("applyApprovalToken 把答案改写成「<原答案>；approval_token=<token>」", () => {
    const withToken = applyApprovalToken(
      { question_id: "q-call", labels: ["现在打"], custom: null },
      "v1.token-abc",
    );
    expect(withToken.labels).toEqual([]);
    expect(withToken.custom).toBe("现在打；approval_token=v1.token-abc");
  });
});

describe("「拨号并回答」授权", () => {
  it("选中带号码的选项才出现按钮，点击后才去取 token 并带 token 提交答案", async () => {
    const { wrapper, calls } = mountCard({});
    expect(wrapper.find(".ask__dial").exists()).toBe(false);

    await wrapper.findAll(".ask__option")[0]?.trigger("click");
    const dial = wrapper.find(".ask__dial");
    expect(dial.exists()).toBe(true);
    expect(dial.text()).toContain("拨号并回答");
    expect(calls.approvals).toHaveLength(0);

    await dial.trigger("click");
    await flushPromises();

    expect(calls.approvals).toHaveLength(1);
    expect(calls.approvals[0]?.url).toContain("/agent/s-call/voice/approval");
    expect(calls.approvals[0]?.body.to).toBe("+8613800000000");
    expect(calls.approvals[0]?.body.brief).toEqual({
      goal: CALL_QUESTION.question,
      when: "现在打",
      items: ["现在打"],
    });
    expect(calls.answers).toHaveLength(1);
    expect(calls.answers[0]?.body.labels).toEqual([]);
    expect(String(calls.answers[0]?.body.custom)).toContain("现在打；approval_token=v1.token-abc");
    // 徽标不泄露 token
    expect(wrapper.find(".ask__badge").text()).not.toContain("approval_token");
  });

  it("403 白名单拒绝：给出明确提示且**不提交**回答", async () => {
    const { wrapper, calls } = mountCard({
      approval: () => errorResponse(403, { detail: "number not allowed" }),
    });
    await wrapper.findAll(".ask__option")[0]?.trigger("click");
    await wrapper.find(".ask__dial").trigger("click");
    await flushPromises();

    expect(calls.approvals).toHaveLength(1);
    expect(calls.answers).toHaveLength(0);
    expect(failureDetail(wrapper)).toContain("该号码不在允许的外呼白名单里");
    // 卡片仍可修改后再试（失败不是终态）
    expect(wrapper.find(".ask__dial").exists()).toBe(true);
  });

  it("409 分两种：模式不允许外呼 / 外呼未启用", async () => {
    const modeRefusal = mountCard({
      approval: () => errorResponse(409, { detail: "voice is not enabled in this mode" }),
    });
    await modeRefusal.wrapper.findAll(".ask__option")[0]?.trigger("click");
    await modeRefusal.wrapper.find(".ask__dial").trigger("click");
    await flushPromises();
    expect(modeRefusal.calls.answers).toHaveLength(0);
    expect(failureDetail(modeRefusal.wrapper)).toContain("当前模式不允许外呼");
    modeRefusal.wrapper.unmount();

    const disabled = mountCard({ approval: () => errorResponse(409, { detail: "voice is disabled" }) });
    await disabled.wrapper.findAll(".ask__option")[0]?.trigger("click");
    await disabled.wrapper.find(".ask__dial").trigger("click");
    await flushPromises();
    expect(disabled.calls.answers).toHaveLength(0);
    const copy = failureDetail(disabled.wrapper);
    expect(copy).toContain("外呼未启用");
    expect(copy).not.toContain("当前模式不允许外呼");
  });

  it("失败提示走 antd message（用户屏上真的看得见）", async () => {
    const before = messageCount();
    const { wrapper } = mountCard({ approval: () => errorResponse(403, { detail: "number not allowed" }) });
    await wrapper.findAll(".ask__option")[0]?.trigger("click");
    await wrapper.find(".ask__dial").trigger("click");
    await flushPromises();
    expect(newMessageText(before)).toContain("该号码不在允许的外呼白名单里");
  });

  it("404 说会话不存在，网络错误给可读提示", async () => {
    const missing = mountCard({ approval: () => errorResponse(404, { detail: "session not found" }) });
    await missing.wrapper.findAll(".ask__option")[0]?.trigger("click");
    await missing.wrapper.find(".ask__dial").trigger("click");
    await flushPromises();
    expect(missing.calls.answers).toHaveLength(0);
    expect(failureDetail(missing.wrapper)).toContain("会话不存在");
    missing.wrapper.unmount();

    const flaky = mountCard({
      approval: () => {
        throw new Error("network down");
      },
    });
    await flaky.wrapper.findAll(".ask__option")[0]?.trigger("click");
    await flaky.wrapper.find(".ask__dial").trigger("click");
    await flushPromises();
    expect(flaky.calls.answers).toHaveLength(0);
    expect(failureDetail(flaky.wrapper)).toContain("无法连接后端");
    expect(failureDetail(flaky.wrapper)).toContain("network down");
  });

  it("chat / work 模式不出现「拨号并回答」", async () => {
    const chat = mountCard({ mode: "chat" });
    await chat.wrapper.findAll(".ask__option")[0]?.trigger("click");
    expect(chat.wrapper.find(".ask__dial").exists()).toBe(false);
    // 普通提交流程不受影响
    await chat.wrapper.find(".ask__submit").trigger("click");
    await flushPromises();
    expect(chat.calls.answers).toHaveLength(1);
    expect(chat.calls.approvals).toHaveLength(0);
    chat.wrapper.unmount();

    const work = mountCard({ mode: "work" });
    await work.wrapper.findAll(".ask__option")[0]?.trigger("click");
    expect(work.wrapper.find(".ask__dial").exists()).toBe(false);
  });

  it("外呼模式但问题里没有电话号：零变化（只有原来的提交按钮）", async () => {
    const plain: QuestionData = { ...CALL_QUESTION, options: [{ label: "现在打", description: null }, { label: "先发短信", description: null }] };
    const { wrapper, calls } = mountCard({ question: plain });
    await wrapper.findAll(".ask__option")[0]?.trigger("click");
    expect(wrapper.find(".ask__dial").exists()).toBe(false);
    await wrapper.find(".ask__submit").trigger("click");
    await flushPromises();
    expect(calls.approvals).toHaveLength(0);
    expect(calls.answers[0]?.body.custom).toBeNull();
    expect(calls.answers[0]?.body.labels).toEqual(["现在打"]);
  });
});
