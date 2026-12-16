// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";
import { decodeFrame, streamAgent } from "../src/lib/sseClient";
import type { RawFrame, StreamOutcome } from "../src/lib/sseClient";
import { fetchStats, requestCompact, setAutoCompaction } from "../src/lib/usageApi";
import {
  EMPTY_COMPACTION_TALLY,
  contextBarPercent,
  decodeAutoCompaction,
  decodeCompactResult,
  decodeStats,
  describeCompactResult,
  describeCompactionTally,
  describeUsageHttpFailure,
  describeUsageNetworkFailure,
  formatContext,
  formatCost,
  formatCount,
  formatPercent,
  refreshReasonFor,
  tallyCompaction,
} from "../src/lib/usage";
import type { AgentEvent, CompactResult, CompactionData } from "../src/types";

const frame = (data: string): RawFrame => ({ event: "compaction", data });

afterEach(() => {
  vi.unstubAllGlobals();
});

const stubFetch = (status: number, body: unknown) => {
  const mock = vi.fn(async (_url: string, _init?: RequestInit) =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }),
  );
  vi.stubGlobal("fetch", mock);
  return mock;
};

describe("compaction event decoding", () => {
  it("decodes the real SDK-shaped end frame", () => {
    expect(
      decodeFrame(frame('{"phase":"end","auto":null,"error":"Nothing to compact","tokens_before":8351,"summary_chars":0}')),
    ).toEqual({
      type: "compaction",
      data: { phase: "end", auto: null, error: "Nothing to compact", tokens_before: 8351, summary_chars: 0 },
    });
  });

  it("decodes a start frame that only carries auto", () => {
    expect(decodeFrame(frame('{"phase":"start","auto":true}'))).toEqual({
      type: "compaction",
      data: { phase: "start", auto: true, error: null, tokens_before: null, summary_chars: null },
    });
  });

  it("falls back to null when a nullable field is missing or of the wrong type", () => {
    expect(decodeFrame(frame('{"phase":"end"}'))).toEqual({
      type: "compaction",
      data: { phase: "end", auto: null, error: null, tokens_before: null, summary_chars: null },
    });
    expect(
      decodeFrame(frame('{"phase":"start","auto":"yes","error":5,"tokens_before":"8351","summary_chars":null}')),
    ).toEqual({
      type: "compaction",
      data: { phase: "start", auto: null, error: null, tokens_before: null, summary_chars: null },
    });
  });

  it("truncates fractional counters to integers", () => {
    expect(decodeFrame(frame('{"phase":"end","tokens_before":8351.9,"summary_chars":2.2}'))).toEqual({
      type: "compaction",
      data: { phase: "end", auto: null, error: null, tokens_before: 8351, summary_chars: 2 },
    });
  });

  it("drops frames with a missing or invalid phase", () => {
    expect(decodeFrame(frame('{"auto":true,"error":"x"}'))).toBeNull();
    expect(decodeFrame(frame('{"phase":"middle","tokens_before":1}'))).toBeNull();
    expect(decodeFrame(frame('{"phase":null}'))).toBeNull();
    expect(decodeFrame(frame("[]"))).toBeNull();
  });

  it("keeps the stream alive across a compaction frame inside a turn", async () => {
    const chunks = [
      'event: session\ndata: {"session_id":"s-c","created":true}\n\n',
      'event: delta\ndata: {"text":"a"}\n\n',
      'event: compaction\ndata: {"phase":"start","auto":true}\n\n',
      'event: compaction\ndata: {"phase":"end","tokens_before":8351,"error":"Nothing to compact"}\n\n',
      'event: compaction\ndata: {"phase":"nope"}\n\n',
      'event: delta\ndata: {"text":"b"}\n\n',
      'event: done\ndata: {"session_id":"s-c","stop_reason":"settled"}\n\n',
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(chunks.join(""), { status: 200, headers: { "content-type": "text/event-stream" } })),
    );
    const events: AgentEvent[] = [];
    let outcome: StreamOutcome | null = null;
    const iterator = streamAgent({ prompt: "go" });
    for (;;) {
      const step = await iterator.next();
      if (step.done) {
        outcome = step.value;
        break;
      }
      events.push(step.value);
    }
    expect(events.map((event) => event.type)).toEqual([
      "session",
      "delta",
      "compaction",
      "compaction",
      "delta",
      "done",
    ]);
    const end = events.find(
      (event): event is Extract<AgentEvent, { type: "compaction" }> =>
        event.type === "compaction" && event.data.phase === "end",
    );
    expect(end?.data.error).toBe("Nothing to compact");
    expect(outcome).toEqual({ status: "done", sessionId: "s-c" });
  });
});

describe("refresh timing mapping", () => {
  it("asks for a stats refresh after a turn settles or on compaction end", () => {
    expect(refreshReasonFor({ type: "done", data: { session_id: "s", stop_reason: "settled" } })).toBe("turn-end");
    expect(refreshReasonFor({ type: "error", data: { code: "internal", message: "x" } })).toBe("turn-end");
    expect(
      refreshReasonFor({
        type: "compaction",
        data: { phase: "end", auto: null, error: null, tokens_before: 8351, summary_chars: 0 },
      }),
    ).toBe("compaction-end");
  });

  it("does not refresh for mid-stream events", () => {
    expect(refreshReasonFor({ type: "delta", data: { text: "x" } })).toBeNull();
    expect(refreshReasonFor({ type: "queue", data: { steering: [], follow_up: [] } })).toBeNull();
    expect(
      refreshReasonFor({
        type: "compaction",
        data: { phase: "start", auto: true, error: null, tokens_before: null, summary_chars: null },
      }),
    ).toBeNull();
  });
});

describe("compaction tally", () => {
  const start = (auto: boolean | null): CompactionData => ({
    phase: "start",
    auto,
    error: null,
    tokens_before: null,
    summary_chars: null,
  });
  const end = (error: string | null): CompactionData => ({
    phase: "end",
    auto: null,
    error,
    tokens_before: 8351,
    summary_chars: 0,
  });

  it("counts one auto attempt per start/end pair and keeps the last reason", () => {
    const tally = tallyCompaction(tallyCompaction(EMPTY_COMPACTION_TALLY, start(true)), end("Nothing to compact"));
    expect(tally.autoAttempts).toBe(1);
    expect(tally.manualAttempts).toBe(0);
    expect(tally.lastReason).toBe("Nothing to compact");
    expect(describeCompactionTally(tally)).toBe("自动压缩尝试 1 次 · 最近：Nothing to compact");
  });

  it("does not count a start frame on its own", () => {
    const tally = tallyCompaction(EMPTY_COMPACTION_TALLY, start(true));
    expect(tally.autoAttempts).toBe(0);
    expect(describeCompactionTally(tally)).toBe("");
  });

  it("accumulates across turns, as the SDK retries every turn", () => {
    let tally = EMPTY_COMPACTION_TALLY;
    for (let round = 0; round < 3; round += 1) {
      tally = tallyCompaction(tally, start(true));
      tally = tallyCompaction(tally, end("Nothing to compact"));
    }
    expect(describeCompactionTally(tally)).toBe("自动压缩尝试 3 次 · 最近：Nothing to compact");
  });

  it("separates manual attempts reported with auto=false", () => {
    let tally = tallyCompaction(EMPTY_COMPACTION_TALLY, start(false));
    tally = tallyCompaction(tally, end("Nothing to compact"));
    expect(tally.manualAttempts).toBe(1);
    expect(describeCompactionTally(tally)).toBe("压缩尝试 1 次 · 最近：Nothing to compact");

    tally = tallyCompaction(tally, start(true));
    tally = tallyCompaction(tally, end("Nothing to compact"));
    expect(describeCompactionTally(tally)).toBe("自动压缩尝试 1 次（含手动 1 次） · 最近：Nothing to compact");
  });

  it("omits the reason when the end frame has none", () => {
    let tally = tallyCompaction(EMPTY_COMPACTION_TALLY, start(true));
    tally = tallyCompaction(tally, end(null));
    expect(tally.lastReason).toBeNull();
    expect(describeCompactionTally(tally)).toBe("自动压缩尝试 1 次");
    expect(describeCompactionTally(EMPTY_COMPACTION_TALLY)).toBe("");
  });
});

describe("contract payload decoders", () => {
  const stats = {
    session_id: "s-1",
    tokens: { input: 3393, output: 503, cache_read: 9600, cache_write: 0, total: 13496 },
    context: { used: 7423, window: 262144, percent: 2.8 },
    messages: { user: 1, assistant: 2, total: 4 },
    tools: { calls: 1, results: 1 },
    cost: 0.0,
    auto_compaction: true,
  };

  it("decodes the stats payload from contract §3.2", () => {
    expect(decodeStats(stats)).toEqual(stats);
  });

  it("defaults missing sub-objects instead of throwing", () => {
    expect(decodeStats({ session_id: "s-1" })).toEqual({
      session_id: "s-1",
      tokens: { input: 0, output: 0, cache_read: 0, cache_write: 0, total: 0 },
      context: { used: null, window: null, percent: null },
      messages: { user: 0, assistant: 0, total: 0 },
      tools: { calls: 0, results: 0 },
      cost: null,
      auto_compaction: false,
    });
  });

  it("rejects payloads without a session_id", () => {
    expect(decodeStats({ tokens: {} })).toBeNull();
    expect(decodeStats("nope")).toBeNull();
    expect(decodeStats(null)).toBeNull();
  });

  it("decodes a compact result and requires an explicit compacted flag", () => {
    const compacted: CompactResult = {
      session_id: "s-1",
      before: { used: 7423, window: 262144, percent: 2.8 },
      after: { used: 512, window: 262144, percent: 0.2 },
      compacted: true,
      reason: null,
    };
    expect(decodeCompactResult(compacted)).toEqual(compacted);
    expect(decodeCompactResult({ ...compacted, compacted: undefined })).toBeNull();
    expect(decodeCompactResult({ ...compacted, session_id: undefined })).toBeNull();
  });

  it("keeps the reason verbatim and treats a blank reason as none", () => {
    const base = {
      session_id: "s-1",
      before: { used: 7423, window: 262144, percent: 2.8 },
      after: { used: 7423, window: 262144, percent: 2.8 },
      compacted: false,
    };
    expect(decodeCompactResult({ ...base, reason: "Nothing to compact" })?.reason).toBe("Nothing to compact");
    expect(decodeCompactResult({ ...base, reason: "  " })?.reason).toBeNull();
    expect(decodeCompactResult(base)?.reason).toBeNull();
    expect(decodeCompactResult({ ...base, reason: 42 })?.reason).toBeNull();
  });

  it("decodes the auto-compaction payload", () => {
    expect(decodeAutoCompaction({ session_id: "s-1", auto_compaction: false })).toEqual({
      session_id: "s-1",
      auto_compaction: false,
    });
    expect(decodeAutoCompaction({ session_id: "s-1" })).toBeNull();
  });
});

describe("usage formatting", () => {
  it("formats counts with separators and a dash for null", () => {
    expect(formatCount(13496)).toBe("13,496");
    expect(formatCount(0)).toBe("0");
    expect(formatCount(null)).toBe("—");
  });

  it("formats the context percent with one decimal", () => {
    expect(formatPercent(2.8)).toBe("2.8%");
    expect(formatPercent(2)).toBe("2.0%");
    expect(formatPercent(-1)).toBe("0.0%");
    expect(formatPercent(null)).toBe("—");
  });

  it("formats cost and the full context line", () => {
    expect(formatCost(0)).toBe("0.0000");
    expect(formatCost(null)).toBe("—");
    expect(formatContext({ used: 7423, window: 262144, percent: 2.8 })).toBe("7,423 / 262,144 tokens · 2.8%");
    expect(formatContext({ used: null, window: null, percent: null })).toBe("—");
  });

  it("derives the progress bar width and clamps it", () => {
    expect(contextBarPercent({ used: 7423, window: 262144, percent: 2.8 })).toBe(2.8);
    expect(contextBarPercent({ used: null, window: null, percent: 42.55 })).toBe(42.6);
    expect(contextBarPercent({ used: 300000, window: 262144, percent: 114.4 })).toBe(100);
    expect(contextBarPercent({ used: 0, window: 262144, percent: 0 })).toBe(0);
    expect(contextBarPercent({ used: null, window: null, percent: null })).toBe(0);
  });
});

describe("compact feedback", () => {
  it("reports a real reduction as before → after", () => {
    const feedback = describeCompactResult({
      session_id: "s-1",
      before: { used: 7423, window: 262144, percent: 2.8 },
      after: { used: 512, window: 262144, percent: 0.2 },
      compacted: true,
      reason: null,
    });
    expect(feedback.tone).toBe("ok");
    expect(feedback.title).toContain("压缩完成");
    expect(feedback.title).toContain("6,911");
    expect(feedback.detail).toBe("7,423 → 512 tokens（2.8% → 0.2%）");
  });

  it("shows the SDK rejection reason verbatim when nothing was compacted", () => {
    const feedback = describeCompactResult({
      session_id: "s-1",
      before: { used: 7423, window: 262144, percent: 2.8 },
      after: { used: 7423, window: 262144, percent: 2.8 },
      compacted: false,
      reason: "Nothing to compact",
    });
    expect(feedback.tone).toBe("warn");
    expect(feedback.title).toBe("未压缩：SDK 拒绝（Nothing to compact）");
    expect(feedback.detail).toBe("7,423 → 7,423 tokens（2.8% → 2.8%） · compacted=false 不是错误");
  });

  it("falls back to a neutral skip message when no reason is given", () => {
    const feedback = describeCompactResult({
      session_id: "s-1",
      before: { used: 7423, window: 262144, percent: 2.8 },
      after: { used: 7423, window: 262144, percent: 2.8 },
      compacted: false,
      reason: null,
    });
    expect(feedback.tone).toBe("warn");
    expect(feedback.title).toBe("未压缩：当前上下文不满足 SDK 压缩条件");
  });
});

describe("failure messages", () => {
  it("maps 404 and 409 per endpoint", () => {
    expect(describeUsageHttpFailure("stats", 404)).toBe("会话不存在（HTTP 404）");
    expect(describeUsageHttpFailure("compact", 409)).toBe("回合进行中，无法压缩（HTTP 409）");
    expect(describeUsageHttpFailure("compact", 404)).toBe("会话不存在（HTTP 404）");
    expect(describeUsageHttpFailure("auto-compaction", 409)).toBe("回合进行中，无法切换自动压缩（HTTP 409）");
    expect(describeUsageHttpFailure("stats", 500)).toBe("读取用量失败（HTTP 500）");
  });

  it("describes network failures", () => {
    expect(describeUsageNetworkFailure("stats", new TypeError("fetch failed"))).toBe(
      "读取用量失败：无法连接后端（fetch failed）",
    );
  });
});

describe("usage API client", () => {
  it("GETs stats and decodes it", async () => {
    const mock = stubFetch(200, {
      session_id: "s-1",
      tokens: { input: 1, output: 2, cache_read: 3, cache_write: 4, total: 10 },
      context: { used: 5, window: 100, percent: 5 },
      messages: { user: 1, assistant: 1, total: 2 },
      tools: { calls: 1, results: 1 },
      cost: 0,
      auto_compaction: true,
    });
    const result = await fetchStats("", "s-1");
    expect(mock.mock.calls[0]?.[0]).toBe("/agent/s-1/stats");
    if (!result.ok) throw new Error("expected ok");
    expect(result.data.context.used).toBe(5);
  });

  it("maps 404 on stats to 会话不存在", async () => {
    stubFetch(404, { detail: "Not Found" });
    const result = await fetchStats("", "gone");
    if (result.ok) throw new Error("expected failure");
    expect(result.error.kind).toBe("http");
    expect(result.error.message).toContain("会话不存在");
  });

  it("posts compact with optional instructions and keeps the reason", async () => {
    const mock = stubFetch(200, {
      session_id: "s-1",
      before: { used: 7423, window: 262144, percent: 2.8 },
      after: { used: 7423, window: 262144, percent: 2.8 },
      compacted: false,
      reason: "Nothing to compact",
    });
    const result = await requestCompact("", "s-1", " 保留关键结论 ");
    expect(mock.mock.calls[0]?.[0]).toBe("/agent/s-1/compact");
    const init = mock.mock.calls[0]?.[1] ?? {};
    expect(JSON.parse(String(init.body))).toEqual({ instructions: "保留关键结论" });
    if (!result.ok) throw new Error("expected ok");
    expect(result.data.compacted).toBe(false);
    expect(result.data.reason).toBe("Nothing to compact");
  });

  it("reports 409 from compact as 回合进行中", async () => {
    stubFetch(409, { detail: "session busy" });
    const result = await requestCompact("", "s-1");
    if (result.ok) throw new Error("expected failure");
    expect(result.error.message).toBe("回合进行中，无法压缩（HTTP 409）");
  });

  it("posts the auto-compaction toggle body", async () => {
    const mock = stubFetch(200, { session_id: "s-1", auto_compaction: false });
    const result = await setAutoCompaction("/api", "s-1", false);
    expect(mock.mock.calls[0]?.[0]).toBe("/api/agent/s-1/auto-compaction");
    const init = mock.mock.calls[0]?.[1] ?? {};
    expect(JSON.parse(String(init.body))).toEqual({ enabled: false });
    if (!result.ok) throw new Error("expected ok");
    expect(result.data.auto_compaction).toBe(false);
  });

  it("reports network failures and off-contract payloads", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => {
      throw new TypeError("fetch failed");
    }));
    const network = await fetchStats("", "s-1");
    if (network.ok) throw new Error("expected failure");
    expect(network.error.kind).toBe("network");
    expect(network.error.message).toContain("无法连接后端");

    stubFetch(200, { nope: true });
    const decode = await setAutoCompaction("", "s-1", true);
    if (decode.ok) throw new Error("expected failure");
    expect(decode.error.kind).toBe("decode");
    expect(decode.error.message).toContain("§3.2");
  });
});
