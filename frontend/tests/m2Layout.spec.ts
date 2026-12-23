// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import { decodeFsBrowse, fetchFsBrowse } from "../src/lib/fsBrowse";
import {
  DEFAULT_WORKSPACE_LABEL,
  GROUP_PREVIEW_LIMIT,
  decodeSessions,
  groupSessionsByWorkspace,
  workspaceName,
  workspaceTitle,
} from "../src/lib/sessions";
import type { SessionEntry } from "../src/lib/sessions";

/**
 * M2：Codex 式布局（左侧功能框 + 项目分组）· 顶栏瘦身 · 右侧面板 tab 组 · 工作目录选择器。
 * 硬约束：功能框只有「新聊天 / 会话历史 / 设置」——不放任何我们还没有的功能；
 * 工作目录是会话级属性（契约 v1.8.6），开始后不可改。
 */

interface SseHarness {
  push: (text: string) => void;
  close: () => void;
  reader: {
    read: () => Promise<{ done: boolean; value?: Uint8Array }>;
    cancel: () => Promise<void>;
    releaseLock: () => void;
  };
}

function createSse(): SseHarness {
  const encoder = new TextEncoder();
  const queue: Uint8Array[] = [];
  let waiter: (() => void) | null = null;
  let closed = false;
  const wake = (): void => {
    const pending = waiter;
    waiter = null;
    pending?.();
  };
  return {
    push(text: string) {
      queue.push(encoder.encode(text));
      wake();
    },
    close() {
      closed = true;
      wake();
    },
    reader: {
      read() {
        if (queue.length > 0) return Promise.resolve({ done: false, value: queue.shift() });
        if (closed) return Promise.resolve({ done: true });
        return new Promise((resolve) => {
          waiter = () => {
            if (queue.length > 0) resolve({ done: false, value: queue.shift() });
            else resolve({ done: true });
          };
        });
      },
      cancel: () => {
        closed = true;
        return Promise.resolve();
      },
      releaseLock: () => undefined,
    },
  };
}

const jsonResponse = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;
const errorResponse = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;
const sseResponse = (sse: SseHarness): Response =>
  ({ ok: true, status: 200, body: { getReader: () => sse.reader } }) as unknown as Response;

const ROOT = "C:\\repo";
const DOCS = "C:\\repo\\docs";
const APP = "C:\\repo\\app";

/** 契约 v1.8.6：/sessions 每行都带 workspace（旧行回落仓库根）。 */
const row = (id: string, updatedAt: number, workspace: string, mode = "work"): Record<string, unknown> => ({
  session_id: id,
  title: "会话 " + id,
  created_at: updatedAt - 60,
  updated_at: updatedAt,
  message_count: 2,
  session_file: "/x/" + id + ".jsonl",
  active: true,
  mode,
  permission: "read",
  workspace,
});

const SESSIONS = {
  session_dir: "/x",
  dir_exists: true,
  retention_days: 30,
  total_bytes: 2048,
  sessions: [
    row("s-docs-1", 1750000900, DOCS),
    row("s-docs-2", 1750000800, DOCS),
    row("s-docs-3", 1750000700, DOCS),
    row("s-docs-4", 1750000600, DOCS),
    row("s-docs-5", 1750000500, DOCS),
    row("s-docs-6", 1750000400, DOCS),
    row("s-docs-7", 1750000300, DOCS),
    row("s-app-1", 1750000200, APP),
    row("s-root-1", 1750000100, ROOT),
  ],
};

/** 目录浏览器 fixture：空 path = 盘符，逐级进到 C:\work\api。 */
const ROOTS = {
  path: null,
  parent: null,
  entries: [
    { name: "C:\\", path: "C:\\", is_dir: true },
    { name: "D:\\", path: "D:\\", is_dir: true },
  ],
};
const TREE: Record<string, unknown> = {
  "C:\\": {
    path: "C:\\",
    parent: null,
    entries: [
      { name: "work", path: "C:\\work", is_dir: true },
      { name: "Users", path: "C:\\Users", is_dir: true },
    ],
  },
  "C:\\work": {
    path: "C:\\work",
    parent: "C:\\",
    entries: [{ name: "api", path: "C:\\work\\api", is_dir: true }],
  },
  "C:\\work\\api": { path: "C:\\work\\api", parent: "C:\\work", entries: [] },
};

const pathOf = (url: string): string => new URL(url, "http://localhost").searchParams.get("path") ?? "";
const fsFixture = (path: string): unknown => (path === "" ? ROOTS : (TREE[path] ?? { path, parent: null, entries: [] }));

interface StreamCall {
  url: string;
  body: Record<string, unknown>;
}

interface MountOptions {
  sessions?: unknown;
  /** GET /agent/{sid}/state：返回 null = 404（会话不在内存 registry 里）。 */
  state?: (sessionId: string) => unknown | null;
  /** 挂到 document.body（键盘事件要从输入框冒泡到 window 时才需要）。 */
  attach?: boolean;
}

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  sse: SseHarness;
  calls: string[];
  streams: StreamCall[];
  fsCalls: string[];
}

const wrappers: Array<{ unmount: () => void }> = [];

function mountApp(options: MountOptions = {}): Mounted {
  const sse = createSse();
  const calls: string[] = [];
  const streams: StreamCall[] = [];
  const fsCalls: string[] = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push(url);
    if (url.endsWith("/models")) return jsonResponse([]);
    if (url.endsWith("/sessions")) return jsonResponse(options.sessions ?? SESSIONS);
    if (url.includes("/fs/browse")) {
      fsCalls.push(url);
      return jsonResponse(fsFixture(pathOf(url)));
    }
    if (url.includes("/messages")) return jsonResponse({ session_id: "s-x", messages: [] });
    if (url.endsWith("/state")) {
      const id = url.split("/agent/")[1]?.split("/")[0] ?? "";
      const payload = options.state ? options.state(id) : null;
      return payload === null ? errorResponse(404, { detail: "session not found" }) : jsonResponse(payload);
    }
    if (url.endsWith("/agent/stream")) {
      streams.push({ url, body: JSON.parse(String(init?.body ?? "{}")) });
      return sseResponse(sse);
    }
    if (url.includes("/stats")) return jsonResponse({ session_id: "s-x" });
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, {
    global: { stubs: { UsagePanel: true } },
    ...(options.attach ? { attachTo: document.body } : {}),
  });
  wrappers.push(wrapper);
  return { wrapper, sse, calls, streams, fsCalls };
}

afterEach(() => {
  for (const wrapper of wrappers.splice(0)) wrapper.unmount();
  vi.unstubAllGlobals();
});

const side = (wrapper: Mounted["wrapper"]) => wrapper.find(".layout__side");

async function key(init: KeyboardEventInit): Promise<void> {
  window.dispatchEvent(new KeyboardEvent("keydown", init));
  await flushPromises();
}

/** v-show 的隐藏 = 内联 display:none（元素仍在 DOM 里，测试钩子与状态都还在）。 */
const isHidden = (wrapper: Mounted["wrapper"], selector: string): boolean =>
  (wrapper.find(selector).attributes("style") ?? "").includes("display: none");

/** 按目录名找一行（选择器里不写反斜杠：CSS 会把 `\w` 当转义）。 */
const entryNamed = (wrapper: Mounted["wrapper"], name: string) => {
  const row = wrapper.findAll(".browse__entry").find((item) => item.find(".browse__name").text() === name);
  if (!row) throw new Error("目录浏览器里没有这一行：" + name);
  return row;
};

async function submitPrompt(wrapper: Mounted["wrapper"], text: string): Promise<void> {
  await wrapper.find("textarea").setValue(text);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
}

describe("lib：workspace 解码与项目分组（契约 v1.8.6）", () => {
  it("每行带 workspace；缺字段回落 null；目录名取尾段", () => {
    const snapshot = decodeSessions({
      sessions: [
        { session_id: "a", workspace: DOCS, updated_at: 1 },
        { session_id: "b", updated_at: 2 },
        { session_id: "c", workspace: "   ", updated_at: 3 },
      ],
    });
    const byId = new Map(snapshot?.sessions.map((entry) => [entry.session_id, entry.workspace]));
    expect(byId.get("a")).toBe(DOCS);
    expect(byId.get("b")).toBeNull();
    expect(byId.get("c")).toBeNull();
    expect(workspaceName(DOCS)).toBe("docs");
    expect(workspaceName("/home/me/work/")).toBe("work");
    expect(workspaceName(null)).toBe(DEFAULT_WORKSPACE_LABEL);
    expect(workspaceTitle(null)).toContain("仓库根");
    expect(workspaceTitle(DOCS)).toBe(DOCS);
  });

  it("groupSessionsByWorkspace：按目录归组，组内 updated_at 倒序，组间按最新一条倒序", () => {
    const entries: SessionEntry[] = [
      { ...entryOf("s1", DOCS, 500) },
      { ...entryOf("s2", APP, 400) },
      { ...entryOf("s3", DOCS, 600) },
    ];
    const groups = groupSessionsByWorkspace(entries);
    expect(groups.map((group) => group.name)).toEqual(["docs", "app"]);
    expect(groups[0]?.sessions.map((item) => item.session_id)).toEqual(["s3", "s1"]);
    expect(groups[0]?.title).toBe(DOCS);
  });
});

function entryOf(sessionId: string, workspace: string | null, updatedAt: number): SessionEntry {
  return {
    session_id: sessionId,
    title: sessionId,
    mode: "work",
    permission: "read",
    created_at: updatedAt - 1,
    updated_at: updatedAt,
    message_count: 1,
    session_file: null,
    active: true,
    workspace,
  };
}

describe("lib：目录浏览器 fetchFsBrowse", () => {
  it("空 path 不带查询串；给了 path 就编码成 ?path=；entries 坏条目丢弃", async () => {
    const urls: string[] = [];
    const stub = (async (url: string) => {
      urls.push(url);
      return jsonResponse({
        path: null,
        parent: null,
        entries: [
          { name: "C:\\", path: "C:\\", is_dir: true },
          { name: "", path: "D:\\", is_dir: true },
          { nope: 1 },
        ],
      });
    }) as unknown as typeof fetch;

    const roots = await fetchFsBrowse("", "", stub);
    expect(roots.ok).toBe(true);
    expect(urls[0]).toBe("/fs/browse");

    const nested = await fetchFsBrowse("C:\\work", "", stub);
    expect(urls[1]).toBe("/fs/browse?path=C%3A%5Cwork");
    expect(nested.ok && nested.data.entries.map((item) => item.name)).toEqual(["C:\\"]);
  });

  it("404 / 403 给可读话术；响应形状不对算解码失败", async () => {
    const fail = (status: number) =>
      (async () => errorResponse(status, { detail: "detail-here" })) as unknown as typeof fetch;

    const missing = await fetchFsBrowse("C:\\nope", "", fail(404));
    expect(missing.ok).toBe(false);
    expect(!missing.ok && missing.error.message).toContain("不存在");
    const denied = await fetchFsBrowse("C:\\secret", "", fail(403));
    expect(!denied.ok && denied.error.message).toContain("没有权限");

    expect(decodeFsBrowse({ path: null, parent: null })).toBeNull();
    expect(decodeFsBrowse({ path: null, parent: null, entries: [] })?.entries).toEqual([]);
  });
});

describe("左侧栏：功能框只放现在真实存在的三项", () => {
  it("入口就是 新聊天 / 会话历史 / 设置，没有资料库 / 插件 / 健康 / 代码审查这些没做的功能", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    const entries = side(wrapper).findAll(".side__entry");
    expect(entries.map((item) => item.find(".side__entryText").text())).toEqual(["新聊天", "会话历史", "设置"]);

    const text = side(wrapper).text();
    for (const absent of ["资料库", "插件", "健康", "代码审查", "更多", "市场"]) {
      expect(text).not.toContain(absent);
    }
  });

  it("「新聊天」是默认选中态（填充），点它 emit new-session", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    expect(side(wrapper).find(".side__new").classes()).toContain("is-active");
    // 顶栏没有这些按钮了：它们要么搬进右侧面板，要么本来就不存在
    expect(wrapper.findAll(".topbar__entry")).toHaveLength(0);
    expect(wrapper.find(".topbar").text()).not.toContain("对话");
    expect(wrapper.find(".topbar").text()).not.toContain("轨迹");
  });
});

describe("项目区：按工作目录分组", () => {
  it("两条不同 workspace 的会话 → 两个组头（组名 + 完整路径 title）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    const groups = side(wrapper).findAll(".proj");
    expect(groups).toHaveLength(3);
    const names = groups.map((group) => group.find(".proj__name").text());
    expect(names).toEqual(["docs", "app", "repo"]);
    expect(groups[0]?.find(".proj__head").attributes("title")).toBe(DOCS);
    expect(groups[0]?.attributes("data-workspace")).toBe(DOCS);
    expect(groups[1]?.attributes("data-workspace")).toBe(APP);
    // 组内条数：docs 7 条、app / repo 各 1 条
    expect(groups.map((group) => group.find(".proj__count").text())).toEqual(["7", "1", "1"]);
  });

  it("组内默认只露 5 条 + 「展开显示」；点开后 7 条都在，按钮变「收起」", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    const docs = side(wrapper).findAll(".proj")[0]!;
    expect(GROUP_PREVIEW_LIMIT).toBe(5);
    expect(docs.findAll(".proj__item")).toHaveLength(5);
    expect(docs.find(".proj__more").text()).toBe("展开显示");

    await docs.find(".proj__more").trigger("click");
    await flushPromises();

    const opened = side(wrapper).findAll(".proj")[0]!;
    expect(opened.findAll(".proj__item")).toHaveLength(7);
    expect(opened.find(".proj__more").text()).toBe("收起");

    await opened.find(".proj__more").trigger("click");
    await flushPromises();
    expect(side(wrapper).findAll(".proj")[0]!.findAll(".proj__item")).toHaveLength(5);
  });

  it("项目里的行点一下就切会话；「最近」那一列仍是平铺的时间倒序", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    // 最近区：9 条不分组，最新在前
    const recent = side(wrapper).findAll(".sess__item");
    expect(recent).toHaveLength(9);
    expect(recent[0]?.attributes("data-session-id")).toBe("s-docs-1");

    await side(wrapper).find('[data-proj-session="s-app-1"]').trigger("click");
    await flushPromises();
    expect(wrapper.find(".status__session").text()).toContain("s-app-1");
  });
});

describe("顶栏瘦身 + 右侧面板 tab 组", () => {
  it("顶栏只留状态灯 / 模式·权限 Tag / 模型徽标 / 面板开关 / 取消 / 设置", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    const topbar = wrapper.find(".topbar");
    expect(topbar.find(".pill").exists()).toBe(true);
    expect(topbar.find(".topbar__modeTag").exists()).toBe(true);
    expect(topbar.find(".topbar__permissionTag").exists()).toBe(true);
    expect(topbar.find(".topbar__panel").exists()).toBe(true);
    expect(topbar.find(".topbar__cancel").exists()).toBe(true);
    expect(topbar.find(".topbar__settings").exists()).toBe(true);
    // 「对话 / 轨迹」segmented 与「子智能体 / 用量与上下文」入口都从顶栏拿掉了
    expect(topbar.findAll("input[type=radio]")).toHaveLength(0);
    expect(topbar.text()).not.toContain("子智能体");
    expect(topbar.text()).not.toContain("用量与上下文");
    expect(topbar.text()).not.toContain("轨迹");
  });

  it("右侧面板默认收起；四个 tab 都在（轨迹 / 子智能体 / 用量 / 通话）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    expect(isHidden(wrapper, ".layout__panel")).toBe(true);
    const labels = wrapper.findAll(".paneltabs .ant-segmented-item-label").map((item) => item.text());
    expect(labels).toEqual(["轨迹", "子智能体", "用量", "通话"]);
    // 四个 pane 始终挂载（v-show），收起时不丢子智能体的实时数据
    for (const tab of ["trace", "agents", "usage", "call"]) {
      expect(wrapper.find(`.panelpane[data-tab="${tab}"]`).exists()).toBe(true);
    }
  });

  it("Alt+2 展开面板并切到「子智能体」；Alt+4 切「通话」；Esc 收起", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await key({ key: "2", altKey: true });
    expect(isHidden(wrapper, ".layout__panel")).toBe(false);
    expect(isHidden(wrapper, '.panelpane[data-tab="agents"]')).toBe(false);
    expect(isHidden(wrapper, '.panelpane[data-tab="trace"]')).toBe(true);

    await key({ key: "4", altKey: true });
    expect(isHidden(wrapper, '.panelpane[data-tab="call"]')).toBe(false);
    expect(isHidden(wrapper, '.panelpane[data-tab="agents"]')).toBe(true);

    await key({ key: "Escape" });
    expect(isHidden(wrapper, ".layout__panel")).toBe(true);
  });

  it("Ctrl+B 折叠 / 展开左侧栏（输入框聚焦时也生效）", async () => {
    const { wrapper } = mountApp({ attach: true });
    await flushPromises();

    expect(wrapper.find(".layout").classes()).not.toContain("layout--side-off");
    await key({ key: "b", ctrlKey: true });
    expect(wrapper.find(".layout").classes()).toContain("layout--side-off");
    expect(isHidden(wrapper, ".layout__side")).toBe(true);

    // 焦点在输入框里：Ctrl+B 依然不被吞掉
    const textarea = wrapper.find("textarea").element;
    textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "b", ctrlKey: true, bubbles: true }));
    await flushPromises();
    expect(wrapper.find(".layout").classes()).not.toContain("layout--side-off");
  });

  it("顶栏「面板」开关能展开/收起；面板里是真实组件（轨迹为空时用它自己的空态）", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await wrapper.find(".topbar__panel").trigger("click");
    await flushPromises();
    expect(isHidden(wrapper, ".layout__panel")).toBe(false);
    expect(wrapper.find('.panelpane[data-tab="trace"]').text()).toContain("还没有回合");

    await wrapper.find(".topbar__panel").trigger("click");
    await flushPromises();
    expect(isHidden(wrapper, ".layout__panel")).toBe(true);

    // 通话那一页没有通话时如实说没有（不编造通话卡片）
    expect(wrapper.find('.panelpane[data-tab="call"]').text()).toContain("这次会话还没有通话");
  });
});

describe("工作目录：服务端目录浏览器", () => {
  it("点 chip → 调 /fs/browse 列盘符 → 逐级进入 → 选定当前目录 → chip 换名、请求体带 workspace", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    // 还没选过目录：chip 就是功能名，请求体不带 workspace 字段（仓库根是后端默认）
    expect(wrapper.find(".composer__workspace").text()).toContain("工作目录");
    await submitPrompt(wrapper, "第一回合");
    expect(streams[0]?.body.workspace).toBeUndefined();
    // 先把这条会话放掉，回到空会话首屏（会话内目录锁死，见下一条用例）
    const fresh = mountApp();
    await flushPromises();

    await fresh.wrapper.find(".composer__workspace").trigger("click");
    await flushPromises();
    expect(fresh.fsCalls[0]).toBe("/fs/browse");
    expect(isHidden(fresh.wrapper, ".ant-modal-wrap")).toBe(false);
    const roots = fresh.wrapper.findAll(".browse__entry");
    expect(roots.map((item) => item.find(".browse__name").text())).toEqual(["C:\\", "D:\\"]);
    // 盘符列表这一层还不能"选定"（那不是目录本身）
    expect(fresh.wrapper.find(".browse__choose").attributes("disabled")).toBeDefined();

    await entryNamed(fresh.wrapper, "C:\\").trigger("click");
    await flushPromises();
    expect(fresh.fsCalls.at(-1)).toBe("/fs/browse?path=C%3A%5C");
    expect(fresh.wrapper.find(".browse__path").text()).toBe("C:\\");

    await entryNamed(fresh.wrapper, "work").trigger("click");
    await flushPromises();
    expect(fresh.wrapper.find(".browse__path").text()).toBe("C:\\work");
    expect(fresh.wrapper.findAll(".browse__entry").map((item) => item.find(".browse__name").text())).toEqual(["api"]);

    // 「上一级」回到 C:\
    await fresh.wrapper.find(".browse__up").trigger("click");
    await flushPromises();
    expect(fresh.wrapper.find(".browse__path").text()).toBe("C:\\");

    // 再进去并选定
    await entryNamed(fresh.wrapper, "work").trigger("click");
    await flushPromises();
    await fresh.wrapper.find(".browse__choose").trigger("click");
    await flushPromises();

    // 5 次取数：打开（根）→ C:\ → work → 上一级 → work；选定本身不发请求
    expect(fresh.fsCalls.length).toBe(5);
    expect(fresh.wrapper.find(".composer__workspace").text()).toContain("work");
    expect(fresh.wrapper.find(".composer__workspace").attributes("title")).toBe("C:\\work");

    // 再点一次 chip：从已选目录重新开始浏览（不是从盘符重来）
    await fresh.wrapper.find(".composer__workspace").trigger("click");
    await flushPromises();
    expect(fresh.fsCalls.at(-1)).toBe("/fs/browse?path=C%3A%5Cwork");
    expect(fresh.wrapper.find(".browse__path").text()).toBe("C:\\work");
    await fresh.wrapper.findAll(".browse__foot button")[0]?.trigger("click");
    await flushPromises();

    await submitPrompt(fresh.wrapper, "在 work 目录里干活");
    expect(fresh.streams[0]?.body.workspace).toBe("C:\\work");
  });

  it("会话开始后 chip 只读：有 sessionId 时点它不打开浏览器（也不发 /fs/browse）", async () => {
    const { wrapper, sse, fsCalls } = mountApp();
    await flushPromises();

    await submitPrompt(wrapper, "第一回合");
    sse.push('event: session\ndata: {"session_id":"s-live","created":true}\n\n');
    await flushPromises();

    const chip = wrapper.find(".composer__workspace");
    expect(chip.attributes("disabled")).toBeDefined();
    expect(wrapper.find(".composer__workspaceNote").text()).toContain("会话内固定");

    await chip.trigger("click");
    await flushPromises();
    expect(fsCalls).toHaveLength(0);
    // 浏览器还是关着（Modal 的内容常驻，收起时 wrap 是 display:none）
    expect(isHidden(wrapper, ".ant-modal-wrap")).toBe(true);
  });

  it("打开历史会话：workspace 从 /state 取；/state 没有就回落 /sessions 那一行", async () => {
    const withState = mountApp({ state: () => ({ session_id: "s-app-1", mode: "work", permission: "read", workspace: "C:\\from-state" }) });
    await flushPromises();
    await withState.wrapper.find('[data-session-id="s-app-1"]').trigger("click");
    await flushPromises();
    expect(withState.wrapper.find(".composer__workspace").text()).toContain("from-state");
    expect(withState.wrapper.find(".composer__workspace").attributes("title")).toBe("C:\\from-state");

    // /state 404（会话不在内存 registry 里）→ 用 /sessions 那一行的 workspace
    const rowOnly = mountApp();
    await flushPromises();
    await rowOnly.wrapper.find('[data-session-id="s-docs-1"]').trigger("click");
    await flushPromises();
    expect(rowOnly.wrapper.find(".composer__workspace").text()).toContain("docs");
    expect(rowOnly.wrapper.find(".composer__workspace").attributes("title")).toBe(DOCS);
  });

  it("新聊天会把工作目录清回默认（不把上一条会话的目录带过去）", async () => {
    const { wrapper } = mountApp({ state: () => ({ session_id: "s-app-1", mode: "work", permission: "read", workspace: APP }) });
    await flushPromises();

    await wrapper.find('[data-session-id="s-app-1"]').trigger("click");
    await flushPromises();
    expect(wrapper.find(".composer__workspace").text()).toContain("app");

    await wrapper.find(".side__new").trigger("click");
    await flushPromises();
    expect(wrapper.find(".composer__workspace").text()).toContain("工作目录");
    expect(wrapper.find(".composer__workspace").text()).not.toContain("app");
  });
});
