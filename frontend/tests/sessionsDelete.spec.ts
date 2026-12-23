// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h } from "vue";
import { ConfigProvider, message, Modal } from "ant-design-vue";
import { appTheme } from "../src/theme/appTheme";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import SideNav from "../src/components/SideNav.vue";
import {
  DELETE_BUSY,
  DELETE_GONE,
  deleteConfirmText,
  deleteSession,
  formatBytes,
  pruneSessions,
  pruneSuccessText,
  retentionLine,
  sessionsCapacityLine,
} from "../src/lib/sessions";
import type { SessionEntry } from "../src/lib/sessions";

// 吐司：断言文案，不依赖 antd 的挂载时序（真 message 会往 body 里塞 DOM）。
vi.mock("ant-design-vue", async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return {
    ...actual,
    message: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  };
});

const makeEntry = (overrides: Partial<SessionEntry> = {}): SessionEntry => ({
  session_id: "s-old",
  title: "旧会话",
  created_at: 1750000000,
  updated_at: 1750000100,
  message_count: 6,
  session_file: "/x/old.jsonl",
  active: false,
  mode: "work",
  permission: "read",
  // 契约 v1.8.6：/sessions 每行都带 workspace；这里给仓库根，方便覆盖成别的目录。
  workspace: "C:\\repo",
  ...overrides,
});

const ok = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;
const fail = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

interface Call {
  url: string;
  init?: RequestInit;
}

const stubFetch = (handler: (url: string, init?: RequestInit) => Response): Call[] => {
  const calls: Call[] = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    return handler(url, init);
  });
  vi.stubGlobal("fetch", mock);
  return calls;
};

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  Modal.destroyAll();
  document.body.innerHTML = "";
});

/** 应用里 ConfigProvider 的 autoInsertSpaceInButton=false；弹窗按钮文案不该出现「删 除」这样的空格。 */
const mountInProviders = (content: () => ReturnType<typeof h>) =>
  mount(
    defineComponent({
      render() {
        return h(ConfigProvider, { theme: appTheme, autoInsertSpaceInButton: false }, { default: content });
      },
    }),
  );

describe("容量与保留策略文案（纯函数）", () => {
  it("formatBytes 自适应 B/KB/MB/GB，缺失值不编数字", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(999)).toBe("999 B");
    expect(formatBytes(1024)).toBe("1 KB");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(1024 * 1024 * 12)).toBe("12 MB");
    expect(formatBytes(1024 * 1024 * 1024 * 2)).toBe("2 GB");
    expect(formatBytes(null)).toBe("—");
    expect(formatBytes(-1)).toBe("—");
  });

  it("容量行与保留策略小字：0 天要说「未开启自动清理」", () => {
    expect(sessionsCapacityLine(3, 1024 * 1024 * 2)).toBe("共 3 条 · 2 MB");
    expect(sessionsCapacityLine(0, null)).toBe("共 0 条");
    expect(retentionLine(30)).toBe("保留 30 天，超期自动清理");
    expect(retentionLine(0)).toBe("未开启自动清理");
    expect(retentionLine(null)).toBe("保留策略未知（后端未提供）");
  });

  it("删除确认文案带标题片段 + 不可恢复，超长截断", () => {
    expect(deleteConfirmText(makeEntry())).toBe("「旧会话」及其历史消息将被删除，不可恢复。");
    expect(deleteConfirmText(makeEntry({ title: "" }))).toContain("未命名会话");
    const long = deleteConfirmText(makeEntry({ title: "x".repeat(60) }));
    expect(long).toContain("…");
    expect(long).toContain("不可恢复");
  });

  it("prune 成功文案带条数与跳过数", () => {
    expect(pruneSuccessText({ removed_ids: ["a"], removed_count: 1, removed_files: 2, skipped_active: ["b"], retention_days: 30, cutoff: 1 })).toBe(
      "已清理 1 条（跳过 1 条进行中的会话）",
    );
  });
});

describe("deleteSession / pruneSessions（契约 v1.7 §3.8）", () => {
  it("DELETE /sessions/{id} 并解出 deleted_files / active_closed", async () => {
    const calls = stubFetch(() => ok({ session_id: "s-old", deleted_files: ["/x/old.jsonl"], active_closed: true }));
    const result = await deleteSession("/base/", "s-old");
    expect(calls[0]?.url).toBe("/base/sessions/s-old");
    expect(calls[0]?.init?.method).toBe("DELETE");
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.data).toEqual({ session_id: "s-old", deleted_files: ["/x/old.jsonl"], active_closed: true });
  });

  it("409 是「正在流式」、404 是「已被删除」，两条都给人话", async () => {
    stubFetch(() => fail(409, { detail: "session busy" }));
    const busy = await deleteSession("", "s-old");
    expect(busy.ok).toBe(false);
    if (busy.ok) return;
    expect(busy.error.status).toBe(409);
    expect(busy.error.message).toBe(DELETE_BUSY);
    expect(busy.error.message).toContain("等这一轮结束再删");

    stubFetch(() => fail(404, { detail: "session not found" }));
    const gone = await deleteSession("", "s-old");
    expect(gone.ok).toBe(false);
    if (gone.ok) return;
    expect(gone.error.message).toBe(DELETE_GONE);
  });

  it("POST /sessions/prune 默认不传天数，解出 removed / skipped_active", async () => {
    const calls = stubFetch(() =>
      ok({
        removed: [{ session_id: "s-x", title: "旧", updated_at: 1 }],
        removed_files: 3,
        skipped_active: ["s-busy"],
        retention_days: 30,
        cutoff: 1750000000,
      }),
    );
    const result = await pruneSessions("");
    expect(calls[0]?.url).toBe("/sessions/prune");
    expect(calls[0]?.init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0]?.init?.body))).toEqual({});
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.data.removed_ids).toEqual(["s-x"]);
    expect(result.data.skipped_active).toEqual(["s-busy"]);
    expect(result.data.retention_days).toBe(30);

    const calls2 = stubFetch(() => ok({ removed: [], removed_files: 0, skipped_active: [] }));
    await pruneSessions("", 7);
    expect(JSON.parse(String(calls2[0]?.init?.body))).toEqual({ older_than_days: 7 });
  });
});

const SESSIONS = [makeEntry({ session_id: "s-old", title: "旧会话" }), makeEntry({ session_id: "s-new", title: "新会话", updated_at: 1750000900 })];

interface MountedNav {
  /** 整个树（含 ConfigProvider）：找 DOM 用它。 */
  wrapper: ReturnType<typeof mount>;
  /** SideNav 本体：断言 emit 用它。 */
  nav: ReturnType<typeof mount>;
}

function mountNav(overrides: Record<string, unknown> = {}): MountedNav {
  const props = {
    sessionId: null,
    modelLabel: "qwen3.8-27b",
    health: "online",
    turns: [],
    stats: null,
    phase: "idle",
    statusLabel: "空闲",
    sessions: SESSIONS,
    sessionsLoading: false,
    sessionsError: "",
    busy: false,
    switchingTo: null,
    apiBase: "",
    retentionDays: 30,
    totalBytes: 1024 * 1024 * 2,
    ...overrides,
  };
  // props 是宽松对象（用例要按需覆盖个别字段），这里只关掉 SFC 的严格 props 校验，不改变运行行为。
  const wrapper = mountInProviders(() => h(SideNav as never, props as never));
  return { wrapper, nav: wrapper.findComponent(SideNav) };
}

/** 声明式 <Modal> 的底部按钮（取消、确定）。 */
const modalButtons = (): HTMLElement[] =>
  Array.from(document.querySelectorAll<HTMLElement>(".ant-modal-footer button"));

const modalText = (): string => (document.querySelector(".ant-modal-content")?.textContent ?? "").replace(/\s+/g, " ");

async function clickConfirmOk(): Promise<void> {
  const buttons = modalButtons();
  buttons[buttons.length - 1]?.click();
  await flushPromises();
  await flushPromises();
}

describe("删除入口（DOM）", () => {
  it("每行都有删除按钮，aria-label 可读；点击弹出声明式 Modal（标题 + 片段 + 不可恢复，按钮无 CJK 空格）", async () => {
    const { wrapper } = mountNav();
    const buttons = wrapper.findAll(".sess__delete");
    expect(buttons).toHaveLength(2);
    expect(buttons[0]?.attributes("aria-label")).toBe("删除 旧会话");

    await buttons[0]?.trigger("click");
    await flushPromises();

    const dialog = document.querySelector(".ant-modal");
    expect(dialog).not.toBeNull();
    // 标题与正文：标题片段 + 不可恢复
    expect(document.querySelector(".ant-modal-title")?.textContent?.trim()).toBe("删除这条会话？");
    const text = modalText();
    expect(text).toContain("旧会话");
    expect(text).toContain("不可恢复");
    // 按钮文案必须是「取消」「删除」（ConfigProvider autoInsertSpaceInButton=false，不能是「取 消」）
    expect(modalButtons().map((button) => (button.textContent ?? "").trim())).toEqual(["取消", "删除"]);
  });

  it("确认后 DELETE 成功 → 吐司成功 + 通知父组件刷新，弹窗状态被清空", async () => {
    const calls = stubFetch(() => ok({ session_id: "s-old", deleted_files: ["/x/old.jsonl"], active_closed: false }));
    const { wrapper, nav } = mountNav();

    await wrapper.findAll(".sess__delete")[0]?.trigger("click");
    await flushPromises();
    await clickConfirmOk();

    const del = calls.find((call) => call.init?.method === "DELETE");
    expect(del?.url).toBe("/sessions/s-old");
    expect(vi.mocked(message.success)).toHaveBeenCalledWith("已删除该会话");
    expect(nav.emitted("deleted")?.[0]).toEqual(["s-old"]);
    // 关闭后不能残留旧会话：再点第二条，正文必须是新标题
    await wrapper.findAll(".sess__delete")[1]?.trigger("click");
    await flushPromises();
    expect(modalText()).toContain("新会话");
    expect(modalText()).not.toContain("旧会话");
  });

  it("409 busy → 提示等这一轮结束，列表与当前会话都不动", async () => {
    stubFetch(() => fail(409, { detail: "session busy" }));
    const { wrapper, nav } = mountNav({ sessionId: "s-old" });

    await wrapper.findAll(".sess__delete")[0]?.trigger("click");
    await flushPromises();
    await clickConfirmOk();

    expect(vi.mocked(message.warning)).toHaveBeenCalledWith(DELETE_BUSY);
    expect(nav.emitted("deleted")).toBeUndefined();
    expect(wrapper.findAll(".sess__item")).toHaveLength(2);
    expect(wrapper.find(".sess__item.is-active").attributes("data-session-id")).toBe("s-old");
    // 弹窗关闭（状态清空）
    expect(wrapper.findComponent(SideNav).find(".ant-modal").exists()).toBe(false);
  });

  it("404 幽灵行 → 提示已被删除，并仍要求刷新列表", async () => {
    stubFetch(() => fail(404, { detail: "session not found" }));
    const { wrapper, nav } = mountNav();

    await wrapper.findAll(".sess__delete")[0]?.trigger("click");
    await flushPromises();
    await clickConfirmOk();

    expect(vi.mocked(message.info)).toHaveBeenCalledWith(DELETE_GONE);
    expect(nav.emitted("deleted")?.[0]).toEqual(["s-old"]);
  });

  it("取消按钮关闭弹窗且不发请求，状态清空后下次打开仍是正确标题", async () => {
    const calls = stubFetch(() => ok({ session_id: "s-old", deleted_files: [], active_closed: false }));
    const { wrapper, nav } = mountNav();

    await wrapper.findAll(".sess__delete")[0]?.trigger("click");
    await flushPromises();
    modalButtons()[0]?.click();
    await flushPromises();

    expect(calls).toHaveLength(0);
    expect(nav.emitted("deleted")).toBeUndefined();

    await wrapper.findAll(".sess__delete")[1]?.trigger("click");
    await flushPromises();
    expect(modalText()).toContain("新会话");
  });

  it("网络失败 → 可读提示，不误报成功也不通知刷新", async () => {
    stubFetch(() => {
      throw new Error("offline");
    });
    const { wrapper, nav } = mountNav();

    await wrapper.findAll(".sess__delete")[0]?.trigger("click");
    await flushPromises();
    await clickConfirmOk();

    expect(vi.mocked(message.error)).toHaveBeenCalled();
    expect(String(vi.mocked(message.error).mock.calls[0]?.[0])).toContain("无法连接后端");
    expect(nav.emitted("deleted")).toBeUndefined();
  });
});

describe("清理入口（DOM）", () => {
  it("标题栏显示条数与体积，下方一行保留策略", async () => {
    const { wrapper } = mountNav();
    expect(wrapper.find(".side__count").text()).toBe("共 2 条 · 2 MB");
    expect(wrapper.find(".side__retention").text()).toBe("保留 30 天，超期自动清理");
  });

  it("点击「清理过期」打开 Popconfirm，确认后 POST prune 并给成功文案", async () => {
    const calls = stubFetch(() =>
      ok({
        removed: [{ session_id: "s-x", title: "更老的", updated_at: 1 }],
        removed_files: 1,
        skipped_active: ["s-busy"],
        retention_days: 30,
        cutoff: 1750000000,
      }),
    );
    const { wrapper, nav } = mountNav();

    await wrapper.find(".side__prune").trigger("click");
    await flushPromises();
    expect((document.body.textContent ?? "").replace(/\s+/g, " ")).toContain("清理过期会话？");

    const popButtons = Array.from(document.querySelectorAll<HTMLElement>(".ant-popover-buttons button, .ant-popconfirm-buttons button"));
    popButtons[popButtons.length - 1]?.click();
    await flushPromises();

    expect(calls.some((call) => call.url === "/sessions/prune" && call.init?.method === "POST")).toBe(true);
    expect(vi.mocked(message.success)).toHaveBeenCalledWith("已清理 1 条（跳过 1 条进行中的会话）");
    expect(nav.emitted("pruned")?.[0]).toEqual([["s-x"]]);
  });

  it("retention_days=0 → 按钮禁用并说明原因", async () => {
    const { wrapper } = mountNav({ retentionDays: 0 });
    const button = wrapper.find(".side__prune");
    expect(button.attributes("disabled")).toBeDefined();
    expect(button.attributes("title")).toBe("自动清理已关闭（SESSION_RETENTION_DAYS=0）");
    expect(wrapper.find(".side__retention").text()).toBe("未开启自动清理");
  });
});

interface SseReader {
  read: () => Promise<{ done: boolean; value?: Uint8Array }>;
  cancel: () => Promise<void>;
  releaseLock: () => void;
}

function streamResponse(): Response {
  const reader: SseReader = {
    read: () => Promise.resolve({ done: true }),
    cancel: () => Promise.resolve(),
    releaseLock: () => undefined,
  };
  return { ok: true, status: 200, body: { getReader: () => reader } } as unknown as Response;
}

const sessionsPayload = (withOld: boolean) => ({
  sessions: withOld ? SESSIONS : [SESSIONS[1]],
  session_dir: ".sessions",
  dir_exists: true,
  retention_days: 30,
  total_bytes: 1024 * 1024 * 2,
});

describe("删掉的正是当前会话 → 回空态（AgentPlayground 集成）", () => {
  it("DELETE 200 后列表刷新，当前会话清空，不留在已删会话上", async () => {
    let deleted = false;
    const calls: Call[] = [];
    const mock = vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      if (url.endsWith("/models")) return ok([]);
      if (url.endsWith("/health")) return ok({ status: "ok" });
      if (url === "/sessions/s-old" && init?.method === "DELETE") {
        deleted = true;
        return ok({ session_id: "s-old", deleted_files: [], active_closed: true });
      }
      if (url.endsWith("/sessions")) return ok(sessionsPayload(!deleted));
      if (url.includes("/messages")) {
        return ok({ session_id: "s-old", messages: [{ role: "user", text: "老问题：统计 docs" }] });
      }
      if (url.includes("/agents")) return fail(404, { detail: "Not Found" });
      if (url.includes("/stats")) return ok({ session_id: "s-old" });
      if (url.endsWith("/agent/stream")) return streamResponse();
      return ok({});
    });
    vi.stubGlobal("fetch", mock);

    const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
    await flushPromises();

    await wrapper.find('[data-session-id="s-old"]').trigger("click");
    await flushPromises();
    expect(wrapper.find(".status__session").text()).toContain("s-old");
    expect(wrapper.findAll(".turn")).toHaveLength(1);

    const row = wrapper.findAll(".sess__row").find((item) => item.text().includes("旧会话"));
    await row?.find(".sess__delete").trigger("click");
    await flushPromises();
    await clickConfirmOk();

    expect(deleted).toBe(true);
    expect(calls.some((call) => call.init?.method === "DELETE" && call.url === "/sessions/s-old")).toBe(true);
    // 回空态：当前会话、回合都清掉，列表里也没有那条幽灵行
    expect(wrapper.find(".status__session").text()).toContain("—");
    expect(wrapper.findAll(".turn")).toHaveLength(0);
    expect(wrapper.findAll(".sess__item")).toHaveLength(1);
    expect(wrapper.text()).not.toContain("旧会话");
  });
});
