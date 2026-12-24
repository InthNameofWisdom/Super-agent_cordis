/**
 * 读响应体的**唯一**入口。
 * 以前各 api 文件把 `await response.json()` 的异常吞成 null，调用方只能拿 null 去解码，
 * 于是「读 body 抛了（网络断/流被掐）」被报成「响应形状不符合契约」——误导。
 * 这里把「读 body 失败」与「body 不是合法 JSON」分开返回，形状不符由调用方的 decode 判。
 */

export type ReadBodyOutcome =
  | { ok: true; payload: unknown }
  /** read = 读 body 时抛了；json = 读到了 body 但 JSON.parse 失败。 */
  | { ok: false; kind: "read" | "json"; reason: string };

/** 原始错误文本：`type.name: message`，超长截断（不编造内容，只截断）。 */
export function causeText(cause: unknown): string {
  const raw = cause instanceof Error ? `${cause.name}: ${cause.message}` : String(cause);
  return raw.length > 160 ? `${raw.slice(0, 160)}…` : raw;
}

export async function readJsonBody(response: Response): Promise<ReadBodyOutcome> {
  let text: string;
  try {
    // 真 Response 一定有 text()；只有测试桩可能只实现 json()，退回它做同一件事。
    text = typeof response.text === "function" ? await response.text() : JSON.stringify(await response.json());
  } catch (cause) {
    return { ok: false, kind: cause instanceof SyntaxError ? "json" : "read", reason: causeText(cause) };
  }
  try {
    return { ok: true, payload: JSON.parse(text) as unknown };
  } catch (cause) {
    return { ok: false, kind: "json", reason: causeText(cause) };
  }
}

/** 三条路径共用的文案规则：读 body 失败 / 非 JSON 两种都由这里出，形状不符另有各自的话术。 */
export function describeBodyFailure(head: string, kind: "read" | "json", reason: string): string {
  return kind === "read" ? `${head}读取响应失败：${reason}` : `${head}响应不是合法 JSON：${reason}`;
}
