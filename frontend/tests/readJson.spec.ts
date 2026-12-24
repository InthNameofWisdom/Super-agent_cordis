import { describe, expect, it } from "vitest";
import { fetchMessages, fetchSessions } from "../src/lib/sessions";
import { fetchFsBrowse } from "../src/lib/fsBrowse";
import { fetchStats } from "../src/lib/usageApi";

const bodyOf = (text: string | (() => Promise<string>)): Response =>
  ({
    ok: true,
    status: 200,
    text: typeof text === "function" ? text : async () => text,
  }) as unknown as Response;

const stubFetch = (response: Response): typeof fetch => (async () => response) as unknown as typeof fetch;

const networkFailure = async (): Promise<string> => {
  throw new TypeError("Failed to fetch");
};

describe("读响应体的三条失败路径必须能区分（不能被说成形状不符）", () => {
  it("读响应体抛错 → 「读取响应失败」+ 原始错误（不是形状不符）", async () => {
    const result = await fetchSessions("", stubFetch(bodyOf(networkFailure)));
    expect(result.ok).toBe(false);
    if (result.ok) return;
    expect(result.error.message).toContain("读取响应失败");
    expect(result.error.message).toContain("TypeError: Failed to fetch");
    expect(result.error.message).not.toContain("形状不符合契约");
  });

  it("响应体不是合法 JSON → 「响应不是合法 JSON」+ 原始错误", async () => {
    const result = await fetchSessions("", stubFetch(bodyOf("<html>502 Bad Gateway</html>")));
    expect(result.ok).toBe(false);
    if (result.ok) return;
    expect(result.error.message).toContain("响应不是合法 JSON");
    expect(result.error.message).toContain("SyntaxError");
    expect(result.error.message).not.toContain("形状不符合契约");
  });

  it("合法 JSON 但字段缺失 → 仍然是「响应形状不符合契约 §3.7」", async () => {
    const result = await fetchSessions("", stubFetch(bodyOf(JSON.stringify({ nope: true }))));
    expect(result.ok).toBe(false);
    if (result.ok) return;
    expect(result.error.message).toBe("读取会话列表失败：响应形状不符合契约 §3.7");
    expect(result.error.message).not.toContain("读取响应失败");
    expect(result.error.message).not.toContain("不是合法 JSON");
  });
});

describe("三条路径的文案覆盖到其它调用方", () => {
  it("fetchMessages：读响应体抛错 → 保留原始错误", async () => {
    const result = await fetchMessages("", "s-1", stubFetch(bodyOf(networkFailure)));
    if (result.ok) throw new Error("expected failure");
    expect(result.error.message).toContain("读取历史消息失败：读取响应失败：TypeError: Failed to fetch");
  });

  it("fetchFsBrowse：非 JSON 不再被报成形状不符", async () => {
    const result = await fetchFsBrowse("", "", stubFetch(bodyOf("not json")));
    if (result.ok) throw new Error("expected failure");
    expect(result.error.message).toContain("读取目录失败：响应不是合法 JSON：SyntaxError");
    expect(result.error.message).not.toContain("形状不符合契约");
  });

  it("fetchStats：读响应体抛错 → kind=read，非 JSON → kind=json，形状不符 → kind=decode", async () => {
    const original = globalThis.fetch;
    const stub = (response: Response): void => {
      globalThis.fetch = (async () => response) as unknown as typeof fetch;
    };
    try {
      stub(bodyOf(networkFailure));
      const failed = await fetchStats("", "s-1");
      if (failed.ok) throw new Error("expected failure");
      expect(failed.error.kind).toBe("read");
      expect(failed.error.message).toContain("读取响应失败：TypeError: Failed to fetch");

      stub(bodyOf("nope"));
      const badJson = await fetchStats("", "s-1");
      if (badJson.ok) throw new Error("expected failure");
      expect(badJson.error.kind).toBe("json");
      expect(badJson.error.message).toContain("响应不是合法 JSON");

      stub(bodyOf("{}"));
      const shape = await fetchStats("", "s-1");
      if (shape.ok) throw new Error("expected failure");
      expect(shape.error.kind).toBe("decode");
      expect(shape.error.message).toContain("§3.2");
    } finally {
      globalThis.fetch = original;
    }
  });
});
