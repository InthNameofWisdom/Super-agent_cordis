import type { AutoCompactionResult, CompactResult, SessionStats } from "../types";
import { readJsonBody } from "./readBody";
import {
  decodeAutoCompaction,
  decodeCompactResult,
  decodeStats,
  describeUsageDecodeFailure,
  describeUsageHttpFailure,
  describeUsageNetworkFailure,
  describeUsageReadFailure,
} from "./usage";
import type { UsageAction } from "./usage";

/** read = 读响应体时抛了；json = 响应体不是合法 JSON；decode = 合法 JSON 但形状不符。 */
export type ApiFailureKind = "http" | "network" | "decode" | "read" | "json";

export interface ApiFailure {
  kind: ApiFailureKind;
  status: number | null;
  message: string;
}

export type ApiResult<T> = { ok: true; data: T } | { ok: false; error: ApiFailure };

const baseOf = (apiBase: string): string => apiBase.replace(/\/+$/, "");

const sessionUrl = (apiBase: string, sessionId: string, suffix: string): string =>
  `${baseOf(apiBase)}/agent/${encodeURIComponent(sessionId)}${suffix}`;

async function request<T>(
  url: string,
  init: RequestInit,
  action: UsageAction,
  decode: (payload: unknown) => T | null,
): Promise<ApiResult<T>> {
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch (cause) {
    return { ok: false, error: { kind: "network", status: null, message: describeUsageNetworkFailure(action, cause) } };
  }
  if (!response.ok) {
    return { ok: false, error: { kind: "http", status: response.status, message: describeUsageHttpFailure(action, response.status) } };
  }
  const body = await readJsonBody(response);
  if (!body.ok) {
    return {
      ok: false,
      error: { kind: body.kind, status: response.status, message: describeUsageReadFailure(action, body.kind, body.reason) },
    };
  }
  const data = decode(body.payload);
  if (data === null) {
    return { ok: false, error: { kind: "decode", status: response.status, message: describeUsageDecodeFailure(action) } };
  }
  return { ok: true, data };
}

export function fetchStats(apiBase: string, sessionId: string): Promise<ApiResult<SessionStats>> {
  return request(
    sessionUrl(apiBase, sessionId, "/stats"),
    { method: "GET", headers: { Accept: "application/json" } },
    "stats",
    decodeStats,
  );
}

export function requestCompact(
  apiBase: string,
  sessionId: string,
  instructions: string | null = null,
): Promise<ApiResult<CompactResult>> {
  const body: Record<string, unknown> = {};
  const trimmed = instructions?.trim() ?? "";
  if (trimmed) body.instructions = trimmed;
  return request(
    sessionUrl(apiBase, sessionId, "/compact"),
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
    "compact",
    decodeCompactResult,
  );
}

export function setAutoCompaction(
  apiBase: string,
  sessionId: string,
  enabled: boolean,
): Promise<ApiResult<AutoCompactionResult>> {
  return request(
    sessionUrl(apiBase, sessionId, "/auto-compaction"),
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled }) },
    "auto-compaction",
    decodeAutoCompaction,
  );
}
