/**
 * 契约 v1.8.6：`GET /fs/browse?path=<abs|空>` —— 服务端目录浏览器（docs/plan-ui.md §7.5.4）。
 * 只列目录（后端已过滤文件）；空 path = 根列表（Windows 盘符 / POSIX `/`）。
 * 本文件只负责取数与解码，"选中哪个目录"是调用方的事。
 */

import { describeBodyFailure, readJsonBody } from "./readBody";

export interface FsEntry {
  name: string;
  path: string;
  is_dir: boolean;
}

export interface FsBrowseSnapshot {
  /** 当前目录的绝对路径；盘符/根列表时为 null。 */
  path: string | null;
  /** 上一级；已经在根上时为 null（按钮据此禁用）。 */
  parent: string | null;
  entries: FsEntry[];
}

export interface FsBrowseFailure {
  status: number | null;
  message: string;
}

export type FsBrowseResult = { ok: true; data: FsBrowseSnapshot } | { ok: false; error: FsBrowseFailure };

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";

const nonEmpty = (value: unknown): string | null =>
  isString(value) && value.trim().length > 0 ? value : null;

/** 容错：坏条目丢弃；缺 path/parent 按 null（根列表就是这个形状）。 */
export function decodeFsBrowse(payload: unknown): FsBrowseSnapshot | null {
  if (!isRecord(payload)) return null;
  const list = payload.entries;
  if (!Array.isArray(list)) return null;
  const entries: FsEntry[] = [];
  for (const raw of list) {
    if (!isRecord(raw)) continue;
    const name = nonEmpty(raw.name);
    const path = nonEmpty(raw.path);
    if (name === null || path === null) continue;
    entries.push({ name, path, is_dir: raw.is_dir !== false });
  }
  return { path: nonEmpty(payload.path), parent: nonEmpty(payload.parent), entries };
}

/** 404 = 不存在或不是目录；403 = 列不动；422 = 传了相对路径（正常 UI 走不到）。 */
export function describeFsBrowseHttpFailure(status: number, detail = ""): string {
  const suffix = detail.trim().length > 0 ? `：${detail.trim().slice(0, 160)}` : "";
  if (status === 404) return "这个目录不存在或不是目录（HTTP 404）";
  if (status === 403) return "没有权限列出这个目录（HTTP 403）";
  if (status === 422) return `路径不可用，必须是绝对路径（HTTP 422）${suffix}`;
  return `读取目录失败（HTTP ${status}）${suffix}`;
}

export function describeFsBrowseNetworkFailure(cause: unknown): string {
  const reason = cause instanceof Error ? cause.message || cause.name : String(cause);
  return `读取目录失败：无法连接后端（${reason}）`;
}

export const FS_BROWSE_DECODE_FAILURE = "读取目录失败：响应形状不符合契约（需要 entries 数组）";

/** 读 body 失败 / 非 JSON：和形状不符分开报（否则真实原因被"形状不符合契约"盖住）。 */
export function describeFsBrowseReadFailure(kind: "read" | "json", reason: string): string {
  return describeBodyFailure("读取目录失败：", kind, reason);
}

function baseOf(apiBase: string): string {
  let out = apiBase;
  while (out.endsWith("/")) out = out.slice(0, -1);
  return out;
}

async function readDetail(response: Response): Promise<string> {
  try {
    const payload: unknown = await response.json();
    if (isRecord(payload) && isString(payload.detail)) return payload.detail;
  } catch {
    return "";
  }
  return "";
}

/**
 * GET /fs/browse?path=（空 path 省略查询串 = 根列表）。
 * 失败一律 ok:false（调用方把 message 摆到弹窗里 + 给「重试」），不抛异常。
 */
export async function fetchFsBrowse(
  path: string,
  apiBase = "",
  fetchImpl: typeof fetch = fetch,
): Promise<FsBrowseResult> {
  const trimmed = path.trim();
  const query = trimmed.length > 0 ? `?path=${encodeURIComponent(trimmed)}` : "";
  let response: Response;
  try {
    response = await fetchImpl(`${baseOf(apiBase)}/fs/browse${query}`, {
      method: "GET",
      headers: { Accept: "application/json" },
    });
  } catch (cause) {
    return { ok: false, error: { status: null, message: describeFsBrowseNetworkFailure(cause) } };
  }
  if (!response.ok) {
    const detail = await readDetail(response);
    return { ok: false, error: { status: response.status, message: describeFsBrowseHttpFailure(response.status, detail) } };
  }
  let payload: unknown;
  const body = await readJsonBody(response);
  if (!body.ok) {
    return {
      ok: false,
      error: { status: response.status, message: describeFsBrowseReadFailure(body.kind, body.reason) },
    };
  }
  payload = body.payload;
  const data = decodeFsBrowse(payload);
  if (!data) return { ok: false, error: { status: response.status, message: FS_BROWSE_DECODE_FAILURE } };
  return { ok: true, data };
}
