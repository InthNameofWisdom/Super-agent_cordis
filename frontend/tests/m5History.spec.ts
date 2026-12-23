// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import {
  HISTORY_PAGE_SIZE,
  SEARCH_DEBOUNCE_MS,
  groupSessionsByTime,
  loadMoreText,
  matchesSessionQuery,
  searchEmptyText,
  timeBucketOf,
} from "../src/lib/sessions";
import type { SessionEntry } from "../src/lib/sessions";

/**
 * M5：会话历史体验——本地搜索（防抖 + 清除）/ 时间分组 / 每页 50 条加载更多 / 键盘导航 / Ctrl+K。
 * 一律纯本地：搜索与分组都只吃 /sessions 已有的字段，不新增任何请求。
 */

const DAY_MS = 24 * 3600 * 1000;
const todayStartMs = ((): number => {
  const day = new Date();
  day.setHours(0, 0, 0, 0);
  return day.getTime();
})();

/** 相对「今天本地 0 点」造时间戳（秒）：daysAgo=0 今天、1 昨天、3 最近 7 天内、20 更早。 */
const at = (daysAgo: number, hour = 12): number =>
  Math.floor((todayStartMs - daysAgo * DAY_MS + hour * 3600 * 1000) / 1000);

const row = (
  id: string,
  updatedAt: number,
  workspace: string | null,
  options: { mode?: string; title?: string } = {},
): Record<string, unknown> => ({
  session_id: id,
  title: options.title ?? `会话 ${id}`,
  created_at: updatedAt - 60,
  updated_at: updatedAt,
  message_count: 2,
  session_file: `/x/${id}.jsonl`,
  active: true,
  mode: options.mode ?? "work",
  permission: "read",
  workspace,
});

const payloadOf = (sessions: Record<string, unknown>[]): Record<string, unknown> => ({
  sessions,
  session_dir: "/x",
  dir_exists: true,
  retention_days: 30,
  total_bytes: 2048,
});

const jsonResponse = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;
const errorResponse = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  calls: string[];
}

const wrappers: Array<{ unmount: () => void }> = [];

function mountApp(sessions: Record<string, unknown>[], attach = false): Mounted {
  const calls: string[] = [];
  const mock = vi.fn(async (url: string) => {
    calls.push(url);
    if (url.endsWith("/models")) return jsonResponse([]);
    if (url.endsWith("/sessions")) return jsonResponse(payloadOf(sessions));
    if (url.includes("/messages")) return jsonResponse({ session_id: "s-x", messages: [] });
    if (url.endsWith("/state")) return errorResponse(404, { detail: "session not found" });
    if (url.includes("/stats")) return jsonResponse({ session_id: "s-x" });
    if (url.includes("/agents")) return errorResponse(404, { detail: "Not Found" });
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, {
    global: { stubs: { UsagePanel: true } },
    ...(attach ? { attachTo: document.body } : {}),
  });
  wrappers.push(wrapper);
  return { wrapper, calls };
}

afterEach(() => {
  for (const wrapper of wrappers.splice(0)) wrapper.unmount();
  vi.unstubAllGlobals();
});

const wait = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));
/** 等防抖真正落地（250ms + 一点余量），再让 DOM 跟上。 */
const settleSearch = async (): Promise<void> => {
  await wait(SEARCH_DEBOUNCE_MS + 60);
  await nextTick();
  await flushPromises();
};

const searchInput = (wrapper: Mounted["wrapper"]) => wrapper.find(".side__searchInput");
const rows = (wrapper: Mounted["wrapper"]) => wrapper.findAll(".sess__item");
const rowIds = (wrapper: Mounted["wrapper"]): string[] =>
  rows(wrapper).map((item) => item.attributes("data-session-id") ?? "");
const highlighted = (wrapper: Mounted["wrapper"]): string | null =>
  wrapper.find(".sess__item.is-highlight").exists()
    ? (wrapper.find(".sess__item.is-highlight").attributes("data-session-id") ?? null)
    : null;

/** 按本地时间造 5 条：今天 2、昨天 1、最近 7 天内 1、更早 1（updated_at 倒序）。 */
const BUCKET_ROWS = [
  row("s-today-1", at(0, 12), "C:\\repo\\today", { title: "今天的第一条" }),
  row("s-today-2", at(0, 11), "C:\\repo\\today", { title: "今天的第二条" }),
  row("s-yest-1", at(1), "C:\\repo\\yest", { title: "昨天那条" }),
  row("s-week-1", at(3), "C:\\repo\\week", { title: "本周那条" }),
  row("s-old-1", at(20), "C:\\repo\\old", { title: "更早那条" }),
];

const SEARCH_ROWS = [
  row("s-a", at(0, 12), "C:\\repo\\alpha", { title: "部署 Nginx 笔记" }),
  row("s-b", at(0, 11), "C:\\repo\\Docs-Beta", { title: "数据库迁移" }),
  row("s-c", at(0, 10), "C:\\repo\\gamma", { title: "闲聊一会儿" }),
];

/** 65 条（60 work + 5 chat）：验证每页 50 与「加载更多」。 */
const MANY_ROWS = [
  ...Array.from({ length: 60 }, (_, index) =>
    row(`s-w-${String(index).padStart(3, "0")}`, at(0, 12) - index, "C:\\repo\\many", { title: `批量会话 ${index}` }),
  ),
  ...Array.from({ length: 5 }, (_, index) =>
    row(`s-c-${String(index).padStart(3, "0")}`, at(0, 12) - 60 - index, "C:\\repo\\many", {
      title: `对话会话 ${index}`,
      mode: "chat",
    }),
  ),
];

describe("M5 纯逻辑：搜索口径 / 时间桶 / 分组", () => {
  it("timeBucketOf：今天 / 昨天 / 本周 / 更早（本地时间），无时间戳落更早", () => {
    // 固定在本地「今天 10:00」，其余时间都相对它算，和跑测试的钟点无关。
    const now = todayStartMs + 10 * 3600 * 1000;
    expect(timeBucketOf(Math.floor((now - 60_000) / 1000), now)).toBe("today");
    expect(timeBucketOf(at(1), now)).toBe("yesterday");
    expect(timeBucketOf(at(3), now)).toBe("week");
    expect(timeBucketOf(at(20), now)).toBe("earlier");
    expect(timeBucketOf(null, now)).toBe("earlier");
  });

  it("matchesSessionQuery：title 与 workspace 子串匹配，大小写不敏感；空关键词不过滤", () => {
    const [nginx, db, chat] = SEARCH_ROWS.map((item) => item as unknown as SessionEntry) as [
      SessionEntry,
      SessionEntry,
      SessionEntry,
    ];
    expect(matchesSessionQuery(nginx, "nginx")).toBe(true);
    expect(matchesSessionQuery(nginx, "NGINX")).toBe(true);
    expect(matchesSessionQuery(db, "nginx")).toBe(false);
    // workspace 也参与匹配（大小写不敏感）
    expect(matchesSessionQuery(db, "beta")).toBe(true);
    expect(matchesSessionQuery(db, "DOCS-BETA")).toBe(true);
    expect(matchesSessionQuery(chat, "  ")).toBe(true);
    expect(matchesSessionQuery(chat, "")).toBe(true);
    expect(matchesSessionQuery(nginx, "  部署  ")).toBe(true);
  });

  it("groupSessionsByTime：桶按 今天→更早 排，桶内保持原顺序，空桶不出现", () => {
    const entries = [
      { ...(SEARCH_ROWS[0] as unknown as SessionEntry), updated_at: at(0, 12), session_id: "g-today" },
      { ...(SEARCH_ROWS[1] as unknown as SessionEntry), updated_at: at(1), session_id: "g-yest" },
      { ...(SEARCH_ROWS[2] as unknown as SessionEntry), updated_at: at(20), session_id: "g-old" },
    ];
    const groups = groupSessionsByTime(entries);
    expect(groups.map((group) => group.label)).toEqual(["今天", "昨天", "更早"]);
    expect(groups.map((group) => group.sessions.length)).toEqual([1, 1, 1]);
    expect(groups.map((group) => group.bucket)).toEqual(["today", "yesterday", "earlier"]);
    expect(loadMoreText(15)).toBe("加载更多（还有 15 条）");
    expect(searchEmptyText("  nginx  ")).toBe("没有匹配「nginx」的会话");
  });
});

describe("M5 搜索：纯本地过滤 + 防抖 + 清除", () => {
  it("按标题过滤：输入后防抖窗口内列表不动，250ms 后才收敛到匹配的行", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS);
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(3);

    await searchInput(wrapper).setValue("nginx");
    // 还没到防抖点：一条都不该被筛掉（否则就是每敲一个字重排一次）
    expect(rows(wrapper)).toHaveLength(3);

    await settleSearch();
    expect(rowIds(wrapper)).toEqual(["s-a"]);
    // 纯本地：整个过程没有任何新的 /sessions 请求
    const sessionCalls = (vi.mocked(fetch) as unknown as { mock: { calls: string[][] } }).mock.calls.filter(
      (call) => String(call[0]).endsWith("/sessions"),
    );
    expect(sessionCalls).toHaveLength(1);
  });

  it("按 workspace 匹配（大小写不敏感），标题不含关键词也能命中", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS);
    await flushPromises();

    await searchInput(wrapper).setValue("BETA");
    await settleSearch();
    expect(rowIds(wrapper)).toEqual(["s-b"]);

    await searchInput(wrapper).setValue("repo");
    await settleSearch();
    expect(rowIds(wrapper)).toEqual(["s-a", "s-b", "s-c"]);
  });

  it("无结果时空态文案回显关键词；点「清除搜索」恢复全部并清空输入框", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS);
    await flushPromises();

    await searchInput(wrapper).setValue("查无此会话");
    await settleSearch();
    expect(rows(wrapper)).toHaveLength(0);
    expect(wrapper.find(".sess__empty").text()).toContain("没有匹配「查无此会话」的会话");

    await wrapper.find(".sess__emptyClear").trigger("click");
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(3);
    expect((searchInput(wrapper).element as HTMLInputElement).value).toBe("");
    expect(wrapper.find(".sess__empty").exists()).toBe(false);
  });

  it("输入框右侧有清除按钮；Esc 清空并失焦", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS, true);
    await flushPromises();
    // 没输入时没有清除按钮
    expect(wrapper.find(".side__searchClear").exists()).toBe(false);

    await searchInput(wrapper).setValue("nginx");
    await settleSearch();
    expect(wrapper.find(".side__searchClear").exists()).toBe(true);

    await wrapper.find(".side__searchClear").trigger("click");
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(3);

    await searchInput(wrapper).setValue("nginx");
    await settleSearch();
    const input = searchInput(wrapper);
    (input.element as HTMLInputElement).focus();
    expect(document.activeElement).toBe(input.element);
    await input.trigger("keydown", { key: "Escape" });
    await flushPromises();
    expect((input.element as HTMLInputElement).value).toBe("");
    expect(rows(wrapper)).toHaveLength(3);
    expect(document.activeElement).not.toBe(input.element);
  });
});

describe("M5 Ctrl+K：聚焦搜索框并展开折叠的侧栏", () => {
  it("侧栏折叠时按 Ctrl+K：先展开再聚焦搜索框", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS, true);
    await flushPromises();

    window.dispatchEvent(new KeyboardEvent("keydown", { key: "b", ctrlKey: true }));
    await flushPromises();
    expect(wrapper.find(".layout").classes()).toContain("layout--side-off");

    const before = document.activeElement;
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true }));
    await flushPromises();
    await nextTick();
    await flushPromises();

    expect(wrapper.find(".layout").classes()).not.toContain("layout--side-off");
    expect(document.activeElement).toBe(searchInput(wrapper).element);
    expect(document.activeElement).not.toBe(before);
  });

  it("输入框里已经在打字时不再抢（不重复拦截）；Ctrl+B 仍照旧折叠侧栏", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS, true);
    await flushPromises();

    const textarea = wrapper.find("textarea");
    (textarea.element as HTMLTextAreaElement).focus();
    textarea.element.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true }));
    await flushPromises();
    // 焦点还在原来的输入框里：Ctrl+K 没有把它抢到搜索框
    expect(document.activeElement).toBe(textarea.element);

    // Ctrl+B 的老行为不受影响
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "b", ctrlKey: true }));
    await flushPromises();
    expect(wrapper.find(".layout").classes()).toContain("layout--side-off");
  });
});

describe("M5 时间分组（DOM）", () => {
  it("今天 / 昨天 / 本周 / 更早 各一组，组标题带条数，今天的组里就是今天的行", async () => {
    const { wrapper } = mountApp(BUCKET_ROWS);
    await flushPromises();

    const groups = wrapper.findAll(".sess__group");
    expect(groups.map((group) => group.find(".sess__groupName").text())).toEqual([
      "今天",
      "昨天",
      "本周",
      "更早",
    ]);
    expect(groups.map((group) => group.find(".sess__groupCount").text())).toEqual(["2", "1", "1", "1"]);
    expect(groups.map((group) => group.attributes("data-bucket"))).toEqual([
      "today",
      "yesterday",
      "week",
      "earlier",
    ]);
    expect(groups[0]?.findAll(".sess__item").map((item) => item.attributes("data-session-id"))).toEqual([
      "s-today-1",
      "s-today-2",
    ]);
    // 时间分组的出现不改变整体倒序
    expect(rowIds(wrapper)).toEqual(["s-today-1", "s-today-2", "s-yest-1", "s-week-1", "s-old-1"]);
  });

  it("搜索结果也按时间分组；模式筛选的老行为保留", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS);
    await flushPromises();

    await searchInput(wrapper).setValue("repo");
    await settleSearch();
    expect(wrapper.findAll(".sess__groupName").map((item) => item.text())).toEqual(["今天"]);
    expect(wrapper.find(".sess__groupCount").text()).toBe("3");

    // 清空搜索后模式筛选仍然可用（全部 / 对话 / 执行 / 外呼）
    await wrapper.find(".side__searchClear").trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".side__filter input[type=radio]")).toHaveLength(4);
  });
});

describe("M5 加载更多：每页 50 条", () => {
  it("默认只渲染 50 条；点一次「加载更多（还有 15 条）」后 65 条全在，按钮消失", async () => {
    const { wrapper } = mountApp(MANY_ROWS);
    await flushPromises();

    expect(HISTORY_PAGE_SIZE).toBe(50);
    expect(rows(wrapper)).toHaveLength(50);
    expect(wrapper.find(".sess__more").text()).toBe("加载更多（还有 15 条）");
    // 「共 65 条」的容量文案还在（不是只报渲染出来的 50 条）
    expect(wrapper.find(".side__count").text()).toContain("共 65 条");

    await wrapper.find(".sess__more").trigger("click");
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(65);
    expect(wrapper.find(".sess__more").exists()).toBe(false);
  });

  it("搜索关键词变化后分页重置回 50", async () => {
    const { wrapper } = mountApp(MANY_ROWS);
    await flushPromises();

    await wrapper.find(".sess__more").trigger("click");
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(65);

    // 「批量」命中 60 条 → 重新只渲染前 50
    await searchInput(wrapper).setValue("批量");
    await settleSearch();
    expect(rows(wrapper)).toHaveLength(50);
    expect(wrapper.find(".sess__more").text()).toBe("加载更多（还有 10 条）");
  });

  it("模式筛选变化后分页重置回 50", async () => {
    const { wrapper } = mountApp(MANY_ROWS);
    await flushPromises();

    await wrapper.find(".sess__more").trigger("click");
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(65);

    // 切到「对话」：只剩 5 条 chat
    const chat = wrapper.findAll(".side__filter input[type=radio]")[1];
    await chat?.setValue(true);
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(5);

    // 切回「全部」：60 条 work 在手，但只渲染第一页
    const all = wrapper.findAll(".side__filter input[type=radio]")[0];
    await all?.setValue(true);
    await flushPromises();
    expect(rows(wrapper)).toHaveLength(50);
    expect(wrapper.find(".sess__more").text()).toBe("加载更多（还有 15 条）");
  });
});

describe("M5 键盘导航：↑ / ↓ 高亮，Enter 打开", () => {
  it("↓ 依次下移高亮，Enter 打开高亮的那条会话", async () => {
    const { wrapper, calls } = mountApp(SEARCH_ROWS);
    await flushPromises();

    expect(highlighted(wrapper)).toBeNull();
    await wrapper.find(".sess").trigger("keydown", { key: "ArrowDown" });
    expect(highlighted(wrapper)).toBe("s-a");
    await wrapper.find(".sess").trigger("keydown", { key: "ArrowDown" });
    expect(highlighted(wrapper)).toBe("s-b");

    await wrapper.find(".sess").trigger("keydown", { key: "Enter" });
    await flushPromises();
    expect(calls.some((url) => url.endsWith("/agent/s-b/messages"))).toBe(true);
    expect(wrapper.find(".sess__item.is-active").attributes("data-session-id")).toBe("s-b");
    expect(wrapper.find(".status__session").text()).toContain("s-b");
  });

  it("↑ 从无到最后一个再往上；鼠标 hover 同步高亮；输入框里的 ↓ 不移动高亮", async () => {
    const { wrapper } = mountApp(SEARCH_ROWS);
    await flushPromises();

    await wrapper.find(".sess").trigger("keydown", { key: "ArrowUp" });
    expect(highlighted(wrapper)).toBe("s-c");
    await wrapper.find(".sess").trigger("keydown", { key: "ArrowUp" });
    expect(highlighted(wrapper)).toBe("s-b");
    // 到顶后再按 ↑ 不动
    await wrapper.find(".sess").trigger("keydown", { key: "ArrowUp" });
    await wrapper.find(".sess").trigger("keydown", { key: "ArrowUp" });
    expect(highlighted(wrapper)).toBe("s-a");

    // hover 同步高亮
    await rows(wrapper)[2]?.trigger("mouseenter");
    expect(highlighted(wrapper)).toBe("s-c");

    // 搜索框里的方向键归输入框（不抢、也不动高亮）
    await searchInput(wrapper).trigger("keydown", { key: "ArrowDown" });
    expect(highlighted(wrapper)).toBe("s-c");
  });
});
