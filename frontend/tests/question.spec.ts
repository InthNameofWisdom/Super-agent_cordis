// @vitest-environment node
import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  QUESTION_PENDING_LABEL,
  QUESTION_TURN_ENDED_LABEL,
  QUESTION_TURN_ENDED_NOTE,
  buildAnswerPayload,
  decodeQuestionData,
  decodeQuestionOption,
  describeAnswerFailure,
  describeAnswerNetworkFailure,
  describeAnswerSummary,
  describeQuestionStatus,
  hasAnswer,
  isAskUserToolStart,
  submitAnswer,
} from "../src/lib/question";
import { decodeFrame, streamAgent } from "../src/lib/sseClient";
import type { StreamOutcome } from "../src/lib/sseClient";
import type { AgentEvent, AnswerPayload, QuestionData } from "../src/types";

const fixture = (name: string): string => readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8");

function streamResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const queue = [...chunks];
  const stream = new ReadableStream<Uint8Array>({
    pull(controller) {
      const next = queue.shift();
      if (next === undefined) {
        controller.close();
        return;
      }
      controller.enqueue(encoder.encode(next));
    },
  });
  return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
}

async function collect(
  generator: AsyncGenerator<AgentEvent, StreamOutcome, void>,
): Promise<{ events: AgentEvent[]; outcome: StreamOutcome }> {
  const events: AgentEvent[] = [];
  for (;;) {
    const step = await generator.next();
    if (step.done) return { events, outcome: step.value };
    events.push(step.value);
  }
}

function stubFetch(handler: (url: string, init: RequestInit | undefined) => Promise<Response>) {
  const mock = vi.fn(handler);
  vi.stubGlobal("fetch", mock);
  return mock;
}

const fullFrame: QuestionData = {
  question_id: "q-1a2b",
  header: "重启方式",
  question: "需要重启应用，您希望怎么重启？",
  options: [
    { label: "我从 IDE 重启", description: "推荐" },
    { label: "你来停旧进程并起新实例", description: null },
  ],
  multi_select: false,
  allow_custom: true,
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("decodeQuestionData", () => {
  it("decodes the full contract §3.3 frame", () => {
    expect(decodeQuestionData(JSON.parse(JSON.stringify(fullFrame)))).toEqual(fullFrame);
  });

  it("tolerates a minimal frame: header null, options [], booleans false", () => {
    expect(decodeQuestionData({ question_id: "q-2", question: "要吗？" })).toEqual({
      question_id: "q-2",
      header: null,
      question: "要吗？",
      options: [],
      multi_select: false,
      allow_custom: false,
    });
  });

  it("turns a non-array options field into an empty list", () => {
    const data = decodeQuestionData({ question_id: "q", question: "x", options: { label: "a" } });
    expect(data?.options).toEqual([]);
  });

  it("drops broken option entries and nulls a missing description", () => {
    const data = decodeQuestionData({
      question_id: "q",
      question: "x",
      options: [{ label: "a" }, { label: 3 }, "b", null, { description: "没有 label" }],
    });
    expect(data?.options).toEqual([{ label: "a", description: null }]);
  });

  it("ignores non-string header and non-boolean flags", () => {
    const data = decodeQuestionData({
      question_id: "q",
      question: "x",
      header: 42,
      multi_select: "yes",
      allow_custom: 1,
    });
    expect(data).toEqual({
      question_id: "q",
      header: null,
      question: "x",
      options: [],
      multi_select: false,
      allow_custom: false,
    });
  });

  it("rejects frames missing a required field", () => {
    expect(decodeQuestionData({ question: "x" })).toBeNull();
    expect(decodeQuestionData({ question_id: "", question: "x" })).toBeNull();
    expect(decodeQuestionData({ question_id: 7, question: "x" })).toBeNull();
    expect(decodeQuestionData({ question_id: "q" })).toBeNull();
    expect(decodeQuestionData({ question_id: "q", question: null })).toBeNull();
    expect(decodeQuestionData(null)).toBeNull();
    expect(decodeQuestionData([1, 2])).toBeNull();
  });

  it("decodeQuestionOption keeps an empty label but rejects a non-string one", () => {
    expect(decodeQuestionOption({ label: "" })).toEqual({ label: "", description: null });
    expect(decodeQuestionOption({ label: null })).toBeNull();
    expect(decodeQuestionOption("a")).toBeNull();
  });
});

describe("question frames through the SSE client", () => {
  it("decodes an event: question frame via decodeFrame", () => {
    const event = decodeFrame({ event: "question", data: JSON.stringify(fullFrame) });
    expect(event).toEqual({ type: "question", data: fullFrame });
    expect(decodeFrame({ event: "question", data: '{"question":"缺 id"}' })).toBeNull();
    expect(decodeFrame({ event: "question", data: "not json" })).toBeNull();
  });

  it("delivers the question mid-turn and keeps the turn streaming", async () => {
    stubFetch(async () => streamResponse([fixture("turn-question.sse")]));
    const { events, outcome } = await collect(streamAgent({ prompt: "重启一下" }));
    expect(events.map((event) => event.type)).toEqual([
      "session",
      "delta",
      "tool_start",
      "question",
      "tool_end",
      "delta",
      "done",
    ]);
    const question = events.find((event) => event.type === "question");
    expect(question).toEqual({ type: "question", data: fullFrame });
    expect(outcome).toEqual({ status: "done", sessionId: "s-ask" });
  });

  it("drops a malformed question frame without breaking the stream", async () => {
    stubFetch(async () =>
      streamResponse([
        [
          'event: session\ndata: {"session_id":"s-bad","created":true}\n\n',
          'event: question\ndata: {"question":"没有 question_id"}\n\n',
          'event: question\ndata: {broken\n\n',
          'event: delta\ndata: {"text":"照常继续"}\n\n',
          'event: done\ndata: {"session_id":"s-bad","stop_reason":"settled"}\n\n',
        ].join(""),
      ]),
    );
    const { events, outcome } = await collect(streamAgent({ prompt: "go" }));
    expect(events.map((event) => event.type)).toEqual(["session", "delta", "done"]);
    expect(outcome).toEqual({ status: "done", sessionId: "s-bad" });
  });
});

describe("answer payload", () => {
  it("builds a labels-only payload", () => {
    expect(buildAnswerPayload("q-1", { labels: ["我从 IDE 重启"], custom: "" })).toEqual({
      question_id: "q-1",
      labels: ["我从 IDE 重启"],
      custom: null,
    });
  });

  it("builds a custom-only payload with an empty labels list", () => {
    expect(buildAnswerPayload("q-1", { labels: [], custom: "  用 docker 重启  " })).toEqual({
      question_id: "q-1",
      labels: [],
      custom: "用 docker 重启",
    });
  });

  it("keeps both for multi-select plus a supplement", () => {
    expect(buildAnswerPayload("q-1", { labels: ["A", "B"], custom: "还有 C" })).toEqual({
      question_id: "q-1",
      labels: ["A", "B"],
      custom: "还有 C",
    });
  });

  it("trims labels and drops blank ones", () => {
    expect(buildAnswerPayload("q-1", { labels: [" A ", "   "], custom: "   " })).toEqual({
      question_id: "q-1",
      labels: ["A"],
      custom: null,
    });
  });

  it("refuses an empty submission so the submit button stays disabled", () => {
    expect(buildAnswerPayload("q-1", { labels: [], custom: "" })).toBeNull();
    expect(buildAnswerPayload("q-1", { labels: ["  "], custom: "\n" })).toBeNull();
    expect(hasAnswer({ labels: [], custom: "" })).toBe(false);
    expect(hasAnswer({ labels: [], custom: "x" })).toBe(true);
    expect(hasAnswer({ labels: ["x"], custom: "" })).toBe(true);
  });
});

describe("answer copy", () => {
  it("describes the submitted answer in three shapes", () => {
    expect(describeAnswerSummary({ question_id: "q", labels: ["A"], custom: null })).toBe("已提交：A");
    expect(describeAnswerSummary({ question_id: "q", labels: [], custom: "自己说" })).toBe("已提交：自己说");
    expect(describeAnswerSummary({ question_id: "q", labels: ["A", "B"], custom: "补一句" })).toBe(
      "已提交：A、B（补充：补一句）",
    );
  });

  it("explains 404 as an expired question and keeps the detail", () => {
    const message = describeAnswerFailure(404, "question not found");
    expect(message).toContain("已过期");
    expect(message).toContain("HTTP 404");
    expect(message).toContain("question not found");
  });

  it("explains 409 as already answered", () => {
    const message = describeAnswerFailure(409, "already answered");
    expect(message).toContain("已经回答过了");
    expect(message).toContain("HTTP 409");
    expect(message).toContain("already answered");
  });

  it("falls back to a generic HTTP message for other statuses", () => {
    expect(describeAnswerFailure(500, "")).toBe("提交回答失败（HTTP 500）");
    expect(describeAnswerFailure(503, "boom")).toContain("boom");
  });

  it("explains a network failure", () => {
    expect(describeAnswerNetworkFailure(new TypeError("fetch failed"))).toContain("无法连接后端");
    expect(describeAnswerNetworkFailure("offline")).toContain("offline");
  });
});

describe("submitAnswer", () => {
  const payload: AnswerPayload = { question_id: "q-1", labels: ["A"], custom: null };

  it("POSTs the contract body to /agent/{sid}/answer", async () => {
    const mock = stubFetch(async () =>
      new Response(JSON.stringify({ ok: true, question_id: "q-1", answer: { labels: ["A"], custom: null } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    const result = await submitAnswer({ sessionId: "s-1", payload, apiBase: "http://api/" });
    expect(result).toEqual({ ok: true });
    expect(mock.mock.calls[0]?.[0]).toBe("http://api/agent/s-1/answer");
    const init = mock.mock.calls[0]?.[1];
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body))).toEqual(payload);
  });

  it("maps 404 to the expired code", async () => {
    stubFetch(async () =>
      new Response(JSON.stringify({ detail: "question not found" }), {
        status: 404,
        headers: { "content-type": "application/json" },
      }),
    );
    const result = await submitAnswer({ sessionId: "s-1", payload });
    if (result.ok) throw new Error("expected failure");
    expect(result.code).toBe("expired");
    expect(result.message).toContain("HTTP 404");
  });

  it("maps 409 to the already-answered code", async () => {
    stubFetch(async () =>
      new Response(JSON.stringify({ detail: "already answered" }), {
        status: 409,
        headers: { "content-type": "application/json" },
      }),
    );
    const result = await submitAnswer({ sessionId: "s-1", payload });
    if (result.ok) throw new Error("expected failure");
    expect(result.code).toBe("answered");
    expect(result.message).toContain("already answered");
  });

  it("maps other statuses to the http code", async () => {
    stubFetch(async () => new Response("boom", { status: 500 }));
    const result = await submitAnswer({ sessionId: "s-1", payload });
    if (result.ok) throw new Error("expected failure");
    expect(result.code).toBe("http");
    expect(result.message).toContain("500");
    expect(result.message).toContain("boom");
  });

  it("maps a network rejection to the network code", async () => {
    stubFetch(async () => {
      throw new TypeError("fetch failed");
    });
    const result = await submitAnswer({ sessionId: "s-1", payload });
    if (result.ok) throw new Error("expected failure");
    expect(result.code).toBe("network");
    expect(result.message).toContain("无法连接后端");
  });
});

describe("ask_user tool-card dedupe", () => {
  it("recognises the mcp/ask_user tool_start that the question card overrides", () => {
    expect(isAskUserToolStart("mcp", { action: "call", server: "ask", name: "ask_user" })).toBe(true);
  });

  it("leaves every other tool card alone", () => {
    expect(isAskUserToolStart("mcp", { name: "other" })).toBe(false);
    expect(isAskUserToolStart("mcp", {})).toBe(false);
    expect(isAskUserToolStart("shell", { name: "ask_user" })).toBe(false);
  });
});

describe("ask_unavailable terminal error (契约 v1.3.1)", () => {
  it("decodes the new error code instead of dropping it as unknown", () => {
    expect(decodeFrame({ event: "error", data: '{"code":"ask_unavailable","message":"AI 提问未在 15s 内到达后端"}' })).toEqual({
      type: "error",
      data: { code: "ask_unavailable", message: "AI 提问未在 15s 内到达后端" },
    });
  });
});

describe("question status copy", () => {
  it("marks a live question as waiting for the user", () => {
    expect(describeQuestionStatus("pending", "", false)).toEqual({ tone: "ask", label: QUESTION_PENDING_LABEL });
  });

  it("marks an unanswered question after the turn ended", () => {
    expect(describeQuestionStatus("pending", "", true)).toEqual({ tone: "warn", label: QUESTION_TURN_ENDED_LABEL });
    expect(QUESTION_TURN_ENDED_LABEL).toBe("本轮已结束，未回答");
    // 提问会广播给所有 streaming 会话：答案可能在别的标签页里给过，本端无从得知。
    expect(QUESTION_TURN_ENDED_NOTE).toContain("可能已在其它标签页回答");
  });

  it("shows the submitted summary and the failure message", () => {
    expect(describeQuestionStatus("answered", "已提交：A", true)).toEqual({ tone: "ok", label: "已提交：A" });
    expect(describeQuestionStatus("answered", "", false).label).toBe("已提交");
    expect(describeQuestionStatus("failed", "回答未生效：这个问题已经回答过了（HTTP 409）", false)).toEqual({
      tone: "err",
      label: "回答未生效：这个问题已经回答过了（HTTP 409）",
    });
    expect(describeQuestionStatus("failed", "", false).label).toBe("回答提交失败");
  });
});
