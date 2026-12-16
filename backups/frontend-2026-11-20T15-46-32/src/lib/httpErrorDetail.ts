const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** 后端错误体统一是 {"detail":"…"}；读不到就退回原始文本（截断 200 字）。 */
export async function readErrorDetail(response: Response): Promise<string> {
  try {
    const text = (await response.text()).trim();
    if (!text) return "";
    try {
      const parsed: unknown = JSON.parse(text);
      if (isRecord(parsed) && typeof parsed.detail === "string") return parsed.detail;
    } catch {
      return text.slice(0, 200);
    }
    return text.slice(0, 200);
  } catch {
    return "";
  }
}
