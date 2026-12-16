// @vitest-environment node
import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SseFrameParser, decodeFrame, streamAgent } from "../src/lib/sseClient";
import type { RawFrame, StreamOutcome } from "../src/lib/sseClient";
import type { AgentEvent } from "../src/types";

const fixture = (name: string): string => readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8");

const splitChunks = (text: string, size: number): string[] => {
  const chunks: string[] = [];
  for (let index = 0; index < text.length; index += size) chunks.push(text.slice(index, index + size));
  return chunks;
};

const parseAll = (chunks: string[]): RawFrame[] => {
  const parser = new SseFrameParser();
  const frames: RawFrame[] = [];
  for (const chunk of chunks) frames.push(...parser.push(chunk));
  return frames;
};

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

interface StreamStubOptions {
  chunks: string[];
  keepOpen?: boolean;
  onCancel?: () => void;
  signal?: AbortSignal | undefined;
}

function streamResponse(options: StreamStubOptions): Response {
  const encoder = new TextEncoder();
  const queue = [...options.chunks];
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      options.signal?.addEventListener(
        "abort",
        () => {
          try {
            controller.error(new DOMException("aborted", "AbortError"));
          } catch {
            return;
          }
        },
        { once: true },
      );
    },
    pull(controller) {
      const next = queue.shift();
      if (next !== undefined) {
        controller.enqueue(encoder.encode(next));
        return;
      }
      if (!options.keepOpen) controller.close();
    },
    cancel() {
      options.onCancel?.();
    },
  });
  return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
}

type FetchHandler = (url: string, init: RequestInit | undefined) => Promise<Response>;

function stubFetch(handler: FetchHandler) {
  const mock = vi.fn(handler);
  vi.stubGlobal("fetch", mock);
  return mock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("SseFrameParser", () => {
  it("splits several events delivered in one chunk", () => {
    const frames = parseAll([fixture("turn-tools.sse")]);
    expect(frames.map((frame) => frame.event)).toEqual([
      "session",
      "reasoning",
      "tool_start",
      "delta",
      "tool_end",
      "tool_start",
      "tool_end",
      "done",
    ]);
    expect(frames[2]?.data).toBe('{"id":"t1","name":"shell","args":{"cmd":"ls"}}');
  });

  it("reassembles events split across chunk boundaries", () => {
    const text = fixture("turn-basic.sse");
    const whole = parseAll([text]);
    const dribbled = parseAll(splitChunks(text, 1));
    const staggered = parseAll(splitChunks(text, 7));
    expect(dribbled).toEqual(whole);
    expect(staggered).toEqual(whole);
    expect(whole).toHaveLength(6);
  });

  it("keeps an incomplete trailing event in the buffer", () => {
    const parser = new SseFrameParser();
    expect(parser.push('event: delta\ndata: {"text":"半截"}')).toEqual([]);
    expect(parser.pending).toContain("半截");
    const frames = parser.push("\n\n");
    expect(frames).toHaveLength(1);
    expect(parser.pending).toBe("");
  });

  it("handles CRLF separators used by sse_starlette", () => {
    const crlf = fixture("turn-tools.sse").replace(/\n/g, "\r\n");
    const frames = parseAll(splitChunks(crlf, 5));
    expect(frames).toHaveLength(8);
    expect(frames[0]?.event).toBe("session");
    expect(frames[0]?.data).toBe('{"session_id":"s-tool","created":true}');
  });

  it("skips comment lines and empty blocks", () => {
    const parser = new SseFrameParser();
    const frames = parser.push(': keep-alive\n\nevent: delta\n: note\ndata: {"text":"a"}\n\n');
    expect(frames).toEqual([{ event: "delta", data: '{"text":"a"}' }]);
  });
});

describe("decodeFrame", () => {
  it("ignores unknown event names", () => {
    expect(decodeFrame({ event: "mystery", data: '{"a":1}' })).toBeNull();
  });

  it("survives invalid JSON without throwing", () => {
    expect(decodeFrame({ event: "delta", data: "{not json" })).toBeNull();
    expect(decodeFrame({ event: "delta", data: "" })).toBeNull();
    expect(decodeFrame({ event: "delta", data: "[1,2,3]" })).toBeNull();
    expect(decodeFrame({ event: "delta", data: "null" })).toBeNull();
  });

  it("rejects payloads missing required fields", () => {
    expect(decodeFrame({ event: "session", data: '{"session_id":"s"}' })).toBeNull();
    expect(decodeFrame({ event: "tool_start", data: '{"id":"t"}' })).toBeNull();
    expect(decodeFrame({ event: "done", data: '{"session_id":"s","stop_reason":"weird"}' })).toBeNull();
    expect(decodeFrame({ event: "error", data: '{"code":"x"}' })).toBeNull();
  });

  it("decodes the contract event union", () => {
    expect(decodeFrame({ event: "heartbeat", data: '{"ts":5}' })).toEqual({ type: "heartbeat", data: { ts: 5 } });
    expect(decodeFrame({ event: "delta", data: '{"text":"hi"}' })).toEqual({ type: "delta", data: { text: "hi" } });
    expect(decodeFrame({ event: "tool_end", data: '{"id":"t","name":"n","is_error":true,"preview":"p"}' })).toEqual({
      type: "tool_end",
      data: { id: "t", name: "n", is_error: true, preview: "p" },
    });
    expect(decodeFrame({ event: "done", data: '{"session_id":"s","stop_reason":"timeout"}' })).toEqual({
      type: "done",
      data: { session_id: "s", stop_reason: "timeout" },
    });
  });
});

describe("streamAgent", () => {
  it("streams a full turn over arbitrary chunk borders", async () => {
    stubFetch(async () => streamResponse({ chunks: splitChunks(fixture("turn-basic.sse"), 9) }));
    const { events, outcome } = await collect(streamAgent({ prompt: "列出文件" }));
    expect(outcome).toEqual({ status: "done", sessionId: "s-basic" });
    expect(events.map((event) => event.type)).toEqual([
      "session",
      "heartbeat",
      "delta",
      "delta",
      "heartbeat",
      "done",
    ]);
    const text = events
      .filter((event) => event.type === "delta")
      .map((event) => (event.type === "delta" ? event.data.text : ""))
      .join("");
    expect(text).toBe("当前目录有 3 个文件。");
  });

  it("stops reading and releases the reader after the terminal event", async () => {
    let cancelled = 0;
    stubFetch(async () =>
      streamResponse({ chunks: [fixture("turn-extra-after-done.sse")], keepOpen: true, onCancel: () => { cancelled += 1; } }),
    );
    const { events, outcome } = await collect(streamAgent({ prompt: "go" }));
    expect(outcome).toEqual({ status: "done", sessionId: "s-late" });
    expect(events.map((event) => event.type)).toEqual(["session", "delta", "done"]);
    const text = events.filter((event) => event.type === "delta").map((event) => event.data.text).join("");
    expect(text).toBe("正文");
    expect(cancelled).toBe(1);
  });

  it("stops on a backend error event and keeps the partial answer", async () => {
    let cancelled = 0;
    stubFetch(async () =>
      streamResponse({ chunks: [fixture("turn-error.sse")], keepOpen: true, onCancel: () => { cancelled += 1; } }),
    );
    const { events, outcome } = await collect(streamAgent({ prompt: "go" }));
    expect(events.map((event) => event.type)).toEqual(["session", "delta", "error"]);
    if (outcome.status !== "error") throw new Error("expected error outcome");
    expect(outcome.code).toBe("sdk_error");
    expect(outcome.message).toBe("模型调用失败");
    expect(cancelled).toBe(1);
  });

  it("ignores unknown and malformed frames mid-stream", async () => {
    stubFetch(async () => streamResponse({ chunks: [fixture("turn-unknown.sse")] }));
    const { events, outcome } = await collect(streamAgent({ prompt: "go" }));
    expect(events.map((event) => event.type)).toEqual(["session", "delta", "delta", "done"]);
    const text = events.filter((event) => event.type === "delta").map((event) => event.data.text).join("");
    expect(text).toBe("ok，继续");
    expect(outcome).toEqual({ status: "done", sessionId: "s-odd" });
  });

  it("reports HTTP 409 as a readable busy error", async () => {
    stubFetch(async () =>
      new Response(JSON.stringify({ detail: "session busy" }), {
        status: 409,
        headers: { "content-type": "application/json" },
      }),
    );
    const { events, outcome } = await collect(streamAgent({ prompt: "go", sessionId: "s-1" }));
    expect(events).toHaveLength(1);
    const first = events[0];
    if (!first || first.type !== "error") throw new Error("expected error event");
    expect(first.data.code).toBe("busy");
    expect(first.data.message).toContain("409");
    expect(first.data.message).toContain("session busy");
    if (outcome.status !== "error") throw new Error("expected error outcome");
    expect(outcome.code).toBe("busy");
  });

  it("reports an unexpected HTTP status as a readable internal error", async () => {
    stubFetch(async () => new Response("boom", { status: 500 }));
    const { events, outcome } = await collect(streamAgent({ prompt: "go" }));
    const first = events[0];
    if (!first || first.type !== "error") throw new Error("expected error event");
    expect(first.data.message).toContain("500");
    expect(first.data.message).toContain("boom");
    if (outcome.status !== "error") throw new Error("expected error outcome");
    expect(outcome.code).toBe("internal");
  });

  it("reports a network failure as a readable internal error", async () => {
    stubFetch(async () => {
      throw new TypeError("fetch failed");
    });
    const { events, outcome } = await collect(streamAgent({ prompt: "go" }));
    const first = events[0];
    if (!first || first.type !== "error") throw new Error("expected error event");
    expect(first.data.message).toContain("无法连接后端");
    expect(first.data.message).toContain("fetch failed");
    if (outcome.status !== "error") throw new Error("expected error outcome");
    expect(outcome.code).toBe("internal");
  });

  it("aborts locally and notifies the backend", async () => {
    const controller = new AbortController();
    let captured: Response | undefined;
    const mock = stubFetch(async (_url, init) => {
      captured = streamResponse({
        chunks: ['event: session\ndata: {"session_id":"s-abort","created":true}\n\n'],
        keepOpen: true,
        signal: init?.signal ?? undefined,
      });
      return captured;
    });
    const generator = streamAgent({ prompt: "go", sessionId: "s-abort", signal: controller.signal });
    const first = await generator.next();
    expect(first.done).toBe(false);
    controller.abort();
    const second = await generator.next();
    if (!second.done) throw new Error("expected terminal outcome");
    expect(second.value.status).toBe("aborted");
    expect(captured?.body?.locked).toBe(false);
    const abortCall = mock.mock.calls.find((call) => call[0].endsWith("/agent/s-abort/abort"));
    expect(abortCall?.[1]?.method).toBe("POST");
  });

  it("reuses the session id on follow-up turns", async () => {
    const bodies: unknown[] = [];
    stubFetch(async (_url, init) => {
      bodies.push(JSON.parse(String(init?.body ?? "")));
      return streamResponse({ chunks: [fixture("turn-basic.sse")] });
    });
    await collect(streamAgent({ prompt: "第一轮" }));
    await collect(streamAgent({ prompt: "第二轮", sessionId: "s-basic" }));
    expect(bodies[0]).toEqual({ prompt: "第一轮" });
    expect(bodies[1]).toEqual({ prompt: "第二轮", session_id: "s-basic" });
  });

  it("reports a stream that ends without a terminal event", async () => {
    stubFetch(async () =>
      streamResponse({ chunks: ['event: session\ndata: {"session_id":"s-cut","created":true}\n\n'] }),
    );
    const { events, outcome } = await collect(streamAgent({ prompt: "go" }));
    const last = events[events.length - 1];
    if (!last || last.type !== "error") throw new Error("expected error event");
    expect(last.data.message).toContain("终态事件前结束");
    if (outcome.status !== "error") throw new Error("expected error outcome");
  });
});

describe("queue event (steering)", () => {
  it("decodes steering and follow_up lists", () => {
    const frames = parseAll(['event: queue\ndata: {"steering":["补一句"],"follow_up":["再补一句"]}\n\n']);
    expect(frames).toHaveLength(1);
    const event = decodeFrame(frames[0] as RawFrame);
    expect(event).toEqual({
      type: "queue",
      data: { steering: ["补一句"], follow_up: ["再补一句"] },
    });
  });

  it("falls back to empty lists for missing or non-string entries", () => {
    const frames = parseAll(['event: queue\ndata: {"steering":[3,null]}\n\n']);
    const event = decodeFrame(frames[0] as RawFrame);
    expect(event).toEqual({ type: "queue", data: { steering: [], follow_up: [] } });
  });

  it("accepts the empty drain frame", () => {
    const frames = parseAll(['event: queue\ndata: {"steering":[],"follow_up":[]}\n\n']);
    const event = decodeFrame(frames[0] as RawFrame);
    expect(event).toEqual({ type: "queue", data: { steering: [], follow_up: [] } });
  });
});
