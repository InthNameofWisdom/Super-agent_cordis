import type { AutoCompactionResult, CompactResult, SessionStats } from "../types";
import {
  decodeAutoCompaction,
  decodeCompactResult,
  decodeStats,
  describeUsageDecodeFailure,
  describeUsageHttpFailure,
  describeUsageNetworkFailure,
} from "./usage";
import type { UsageAction } from "./usage";

export type ApiFailureKind = "http" | "network" | "decode";

export interface ApiFailure {
  kind: ApiFailureKind;
  status: number | null;
  message: string;
}

export type ApiResult<T> = { ok: true; data: T } | { ok: false; error: ApiFailure };

const baseOf = (apiBase: string): string => apiBase.replace(/\/+$/, "");

const sessionUrl = (apiBase: string, sessionId: string, suffix: string): string =>
  `${baseOf(apiBase)}/agent/${encodeURIComponent(sessionId)}${suffix}`;

async function readJson(response: Response): Promise<unknown> {
  try {
    return (await response.json()) as unknown;
  } catch {
    return null;
  }
}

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
  const data = decode(await readJson(response));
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
