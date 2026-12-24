import { decodeAgentsSnapshot } from "./agents";
import { readJsonBody } from "./readBody";
import type { AgentsSnapshot } from "../types";

export type AgentsFetchResult =
  | { ok: true; data: AgentsSnapshot }
  | { ok: false; status: number | null };

/**
 * GET /agent/{sid}/agents（契约 v1.4 §3.5）：面板刷新时唯一的重建来源。
 * 失败一律返回 ok:false（后端未就绪时调用方静默保留已有数据，不打断流式回合）。
 */
export async function fetchAgents(
  apiBase: string,
  sessionId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<AgentsFetchResult> {
  const base = apiBase.replace(/\/+$/, "");
  const url = `${base}/agent/${encodeURIComponent(sessionId)}/agents`;
  let response: Response;
  try {
    response = await fetchImpl(url, { method: "GET", headers: { Accept: "application/json" } });
  } catch {
    return { ok: false, status: null };
  }
  if (!response.ok) return { ok: false, status: response.status };
  const body = await readJsonBody(response);
  if (!body.ok) return { ok: false, status: response.status };
  const data = decodeAgentsSnapshot(body.payload);
  if (!data) return { ok: false, status: response.status };
  return { ok: true, data };
}
