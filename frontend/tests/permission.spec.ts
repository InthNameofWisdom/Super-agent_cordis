// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AgentPlayground from "../src/components/AgentPlayground.vue";
import { decodeSessions } from "../src/lib/sessions";
import {
  CHAT_PERMISSION_HINT,
  DEFAULT_AGENT_PERMISSION,
  PERMISSION_HINTS,
  PERMISSION_LABELS,
  PERMISSION_OPTIONS,
  decodePermission,
} from "../src/lib/permission";

/**
 * 契约 §3.9「工作权限」的前端五件事（三档 read / write / full）：
 * 1) 首屏三档可选，选中 write/full 请求体才带 permission（read 省略，既有 body 断言不破）；
 * 2) chat 模式下控件禁用并强制 read（后端 chat + write/full 都是 422，不能让用户点到再吃报错）；
 * 3) 会话开始后首屏消失，权限只剩只读文字（同会话换 permission 是 409）；
 * 4) 会话内权限来自 /sessions 的自己那一行，不沿用本地残留；
 * 5) 历史行缺 permission 一律按 read。
 */

const sessionsPayload = {
  sessions: [
    {
      session_id: "s-write",
      title: "写文件会话",
      created_at: 1750000000,
      updated_at: 1750000900,
      message_count: 2,
      session_file: "/x/write.jsonl",
      active: false,
      mode: "work",
      permission: "write",
    },
    {
      session_id: "s-read",
      title: "只读会话",
      created_at: 1750000500,
      updated_at: 1750000800,
      message_count: 2,
      session_file: "/x/read.jsonl",
      active: false,
      mode: "work",
      permission: "read",
    },
    {
      // 三档里的最高档：full 会多挂 shell MCP。
      session_id: "s-full",
      title: "完全权限会话",
      created_at: 1750000400,
      updated_at: 1750000850,
      message_count: 2,
      session_file: "/x/full.jsonl",
      active: false,
      mode: "work",
      permission: "full",
    },
    {
      // 契约 v1.8.3 之前写下的行：没有 permission 键。
      session_id: "s-legacy",
      title: "旧会话",
      created_at: 1750000100,
      updated_at: 1750000700,
      message_count: 2,
      session_file: "/x/legacy.jsonl",
      active: false,
      mode: "work",
    },
  ],
  session_dir: ".sessions",
  dir_exists: true,
  retention_days: 30,
  total_bytes: 2048,
};

const messagesOf = (sessionId: string) => ({
  session_id: sessionId,
  messages: [
    { role: "user", text: `历史问题@${sessionId}` },
    { role: "assistant", text: `历史回答@${sessionId}` },
  ],
});

const ok = (payload: unknown): Response =>
  ({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

const fail = (status: number, payload: unknown): Response =>
  ({ ok: false, status, json: async () => payload, text: async () => JSON.stringify(payload) }) as unknown as Response;

interface SseHarness {
  push: (text: string) => void;
  close: () => void;
  reader: { read: () => Promise<{ done: boolean; value?: Uint8Array }>; cancel: () => Promise<void>; releaseLock: () => void };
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

const sseResponse = (sse: SseHarness): Response =>
  ({ ok: true, status: 200, body: { getReader: () => sse.reader } }) as unknown as Response;

interface StreamCall {
  url: string;
  body: Record<string, unknown>;
}

interface Mounted {
  wrapper: ReturnType<typeof mount>;
  sse: SseHarness;
  streams: StreamCall[];
}

const wrappers: Array<{ unmount: () => void }> = [];

function mountApp(sessions: unknown = sessionsPayload): Mounted {
  const sse = createSse();
  const streams: StreamCall[] = [];
  const mock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/models")) return ok([]);
    if (url.endsWith("/health")) return ok({ status: "ok" });
    if (url.endsWith("/agent/stream")) {
      streams.push({ url, body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown> });
      return sseResponse(sse);
    }
    if (url.endsWith("/sessions")) return ok(sessions);
    if (url.includes("/messages")) return ok(messagesOf(url.split("/agent/")[1]?.split("/")[0] ?? "s"));
    if (url.includes("/stats")) return ok({ session_id: "s-write" });
    if (url.includes("/agents")) return fail(404, { detail: "Not Found" });
    return ok({});
  });
  vi.stubGlobal("fetch", mock);
  const wrapper = mount(AgentPlayground, { global: { stubs: { UsagePanel: true } } });
  wrappers.push(wrapper);
  return { wrapper, sse, streams };
}

afterEach(() => {
  for (const wrapper of wrappers.splice(0)) wrapper.unmount();
  vi.unstubAllGlobals();
});

const permissionChip = (wrapper: Mounted["wrapper"]) => wrapper.find(".composer__permission");

/** 权限从「胶囊行」搬进了卡片底部的 chip：先点开 Dropdown，菜单项在 body 的浮层里。 */
const permissionMenuItems = (): HTMLElement[] =>
  Array.from(document.querySelectorAll(".composer__permissionOverlay .ant-dropdown-menu-item")) as HTMLElement[];

async function openPermissionMenu(wrapper: Mounted["wrapper"]): Promise<HTMLElement[]> {
  await permissionChip(wrapper).trigger("click");
  await flushPromises();
  return permissionMenuItems();
}

const modeInputs = (wrapper: Mounted["wrapper"]) => wrapper.findAll(".hero__modes input[type=radio]");

async function pickPermission(wrapper: Mounted["wrapper"], index: number): Promise<void> {
  const items = await openPermissionMenu(wrapper);
  items[index]?.click();
  await flushPromises();
}

async function pickMode(wrapper: Mounted["wrapper"], index: number): Promise<void> {
  await modeInputs(wrapper)[index]?.trigger("change");
  await flushPromises();
}

async function submitPrompt(wrapper: Mounted["wrapper"], text: string): Promise<void> {
  await wrapper.find("textarea").setValue(text);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
}

describe("首屏三档权限", () => {
  it("空会话首屏有 read/write/full 三档，默认「仅可查看」并显示只读语义的说明句", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    // 权限 chip 在输入卡片的下行工具条里，点开是三个选项
    expect(permissionChip(wrapper).text()).toBe("仅可查看");
    const items = await openPermissionMenu(wrapper);
    expect(items).toHaveLength(3);
    expect(items.map((item) => item.textContent)).toEqual(["仅可查看", "工作区内修改", "完全权限"]);
    expect(permissionChip(wrapper).attributes("aria-label")).toBe("工作权限");
    expect(permissionChip(wrapper).attributes("disabled")).toBeUndefined();

    // 默认 read：选中项与说明句都按 read 那份显示
    expect(wrapper.find(".hero").attributes("data-permission")).toBe("read");
    expect(wrapper.find(".hero__permissionHint").text()).toBe(PERMISSION_HINTS.read);
    expect(wrapper.find(".hero__permissionHint").text()).toContain("没有任何写能力");
    // 模式和权限各占一行说明，不挤在同一段里
    expect(wrapper.find(".hero__hint").text()).not.toBe(wrapper.find(".hero__permissionHint").text());
    expect(wrapper.findAll(".hero__hints > *")).toHaveLength(2);
  });

  it("选「工作区内修改」请求体带 permission=write，说明句换成仓库根边界那句", async () => {
    const { wrapper, streams, sse } = mountApp();
    await flushPromises();

    await pickPermission(wrapper, 1);
    expect(permissionChip(wrapper).text()).toBe("工作区内修改");
    expect(wrapper.find(".hero__permissionHint").text()).toBe(PERMISSION_HINTS.write);
    expect(wrapper.find(".hero__permissionHint").attributes("data-permission")).toBe("write");

    await submitPrompt(wrapper, "改一下 README");
    expect(streams[0]?.body.permission).toBe("write");
    // 会话建立后首屏整块消失，权限控件不再存在（同会话换 permission 是 409）
    sse.push('event: session\ndata: {"session_id":"s-live","created":true}\n\n');
    await flushPromises();
    expect(wrapper.find(".hero").exists()).toBe(false);
    expect(wrapper.find(".composer__permission").exists()).toBe(false);
  });

  it("权限 chip 是 Dropdown：当前档位打勾，选中另一档后 chip 文案与请求体一起换", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    const items = await openPermissionMenu(wrapper);
    expect(items).toHaveLength(3);
    // 选中项打勾（对勾是状态，不是另一套配色）
    expect(items[0]?.querySelector(".anticon-check")).not.toBeNull();
    expect(items[1]?.querySelector(".anticon-check")).toBeNull();
    expect(items[2]?.querySelector(".anticon-check")).toBeNull();

    items[1]?.click();
    await flushPromises();

    expect(permissionChip(wrapper).text()).toBe(PERMISSION_LABELS.write);
    expect(permissionChip(wrapper).attributes("data-permission")).toBe("write");
    expect(wrapper.find(".hero").attributes("data-permission")).toBe("write");
    // 打勾跟着换到 write 那一项
    const reopened = await openPermissionMenu(wrapper);
    expect(reopened[0]?.querySelector(".anticon-check")).toBeNull();
    expect(reopened[1]?.querySelector(".anticon-check")).not.toBeNull();

    await submitPrompt(wrapper, "在工作区里改点东西");
    expect(streams[0]?.body.permission).toBe("write");
  });

  it("默认 read 时请求体不含 permission 字段（既有 body 断言不受影响）", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await submitPrompt(wrapper, "看看目录");

    expect(streams).toHaveLength(1);
    expect("permission" in (streams[0]?.body ?? {})).toBe(false);
    // mode 也仍旧保持"默认值不发"的老规矩
    expect("mode" in (streams[0]?.body ?? {})).toBe(false);
  });
});

describe("对话模式不写文件", () => {
  it("chat 模式下权限 chip 禁用并显示「对话模式不写文件、不跑命令」", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await pickMode(wrapper, 0);

    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("chat");
    const chip = permissionChip(wrapper);
    expect(chip.attributes("disabled")).toBeDefined();
    expect(chip.text()).toBe(CHAT_PERMISSION_HINT);
    // 禁用就是真的打不开：菜单项一个都不出
    expect(await openPermissionMenu(wrapper)).toHaveLength(0);
    expect(wrapper.find(".hero__permissionHint").text()).toBe(CHAT_PERMISSION_HINT);
    expect(wrapper.find(".hero__permissionHint").attributes("data-locked")).toBe("true");
  });

  it("chat 模式下即使先选过 write，发出去的请求仍是 read（不会吃 422）", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await pickPermission(wrapper, 1);
    expect(wrapper.find(".hero__permissionHint").attributes("data-permission")).toBe("write");

    await pickMode(wrapper, 0);
    // 控件显示回 read：内部已强制，不需要用户手动改回来
    expect(wrapper.find(".hero").attributes("data-permission")).toBe("read");

    // 禁用态下再点 write 也不生效
    await pickPermission(wrapper, 1);
    expect(wrapper.find(".hero").attributes("data-permission")).toBe("read");

    await submitPrompt(wrapper, "只是聊聊");
    expect(streams[0]?.body.mode).toBe("chat");
    expect("permission" in (streams[0]?.body ?? {})).toBe(false);
  });
});

describe("会话内权限只读", () => {
  it("打开一条 write 历史会话：只读显示「工作区内修改」，控件不存在", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await wrapper.find('[data-session-id="s-write"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".hero").exists()).toBe(false);
    expect(wrapper.find(".composer__permission").exists()).toBe(false);
    expect(wrapper.find(".topbar__permissionTag").text()).toBe("工作区内修改");
    expect(wrapper.find(".status__mode").text()).toBe("模式 执行 · 工作区内修改");
    expect(wrapper.find(".status__mode").attributes("data-permission")).toBe("write");
  });

  it("write 会话的后续回合仍带 permission=write（来自 /sessions，不是本地残留）", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await wrapper.find('[data-session-id="s-write"]').trigger("click");
    await flushPromises();
    await submitPrompt(wrapper, "继续改文件");

    expect(streams[0]?.body.session_id).toBe("s-write");
    expect(streams[0]?.body.permission).toBe("write");
  });

  it("本地选过 write 后打开一条只读会话：权限按那一行回落 read", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await pickPermission(wrapper, 1);
    await wrapper.find('[data-session-id="s-read"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".topbar__permissionTag").text()).toBe("仅可查看");
    expect(wrapper.find(".status__mode").text()).toBe("模式 执行 · 仅可查看");

    await submitPrompt(wrapper, "只读也能问");
    expect("permission" in (streams[0]?.body ?? {})).toBe(false);
  });

  it("permission 缺失的行按 read 处理（界面 + 解码两层一致）", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await wrapper.find('[data-session-id="s-legacy"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".topbar__permissionTag").text()).toBe("仅可查看");
    expect(wrapper.find(".status__mode").attributes("data-permission")).toBe("read");

    await submitPrompt(wrapper, "旧会话继续");
    expect("permission" in (streams[0]?.body ?? {})).toBe(false);
  });
});

describe("permission 字段契约（v1.8.3）", () => {
  it("缺字段 / 坏值一律回落 read，合法值原样保留", () => {
    expect(DEFAULT_AGENT_PERMISSION).toBe("read");
    expect(decodePermission(undefined)).toBe("read");
    expect(decodePermission(null)).toBe("read");
    expect(decodePermission("WRITE")).toBe("read");
    expect(decodePermission("admin")).toBe("read");
    expect(decodePermission("write")).toBe("write");
    expect(decodePermission("full")).toBe("full");

    const decoded = decodeSessions({
      sessions: [
        { session_id: "a" },
        { session_id: "b", permission: "write" },
        { session_id: "c", permission: "nonsense" },
        { session_id: "d", permission: "full" },
      ],
    });
    const byId = new Map(decoded?.sessions.map((entry) => [entry.session_id, entry.permission]));
    expect(byId.get("a")).toBe("read");
    expect(byId.get("b")).toBe("write");
    expect(byId.get("c")).toBe("read");
    expect(byId.get("d")).toBe("full");
  });

  it("decodePermission 认第三档 full，大小写与其它坏值仍回落 read", () => {
    expect(decodePermission("full")).toBe("full");
    expect(decodePermission("FULL")).toBe("read");
    expect(decodePermission("full ")).toBe("read");
    expect(decodePermission("")).toBe("read");
    expect(decodePermission(0)).toBe("read");
    expect(decodePermission({ permission: "full" })).toBe("read");
  });

  it("三档文案固定：read / write / full，措辞照后端语义不美化", () => {
    expect(PERMISSION_OPTIONS.map((option) => option.value)).toEqual(["read", "write", "full"]);
    expect(PERMISSION_OPTIONS.map((option) => option.label)).toEqual(["仅可查看", "工作区内修改", "完全权限"]);
    expect(PERMISSION_LABELS).toEqual({ read: "仅可查看", write: "工作区内修改", full: "完全权限" });
    // 说明句照后端语义写：read 无写能力，write 的边界是仓库根，full 是 shell 且每条非白名单命令要确认
    expect(PERMISSION_HINTS.read).toContain("read / ls / grep / find / mcp");
    expect(PERMISSION_HINTS.write).toContain("fs_write / fs_edit");
    expect(PERMISSION_HINTS.write).toContain("仓库根");
    expect(PERMISSION_HINTS.full).toContain("shell MCP");
    expect(PERMISSION_HINTS.full).toContain("shell_run");
    expect(PERMISSION_HINTS.full).toContain("PowerShell");
    expect(PERMISSION_HINTS.full).toContain("bash");
    expect(PERMISSION_HINTS.full).toContain("白名单");
    expect(PERMISSION_HINTS.full).toContain("允许一次 / 拒绝");
    expect(CHAT_PERMISSION_HINT).toBe("对话模式不写文件、不跑命令");
    expect(Object.keys(PERMISSION_LABELS)).toEqual(["read", "write", "full"]);
  });
});

describe("三档权限：完全权限（full）", () => {
  it("选「完全权限」后请求体带 permission=full，chip 与说明句一起换", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await pickPermission(wrapper, 2);

    expect(permissionChip(wrapper).text()).toBe(PERMISSION_LABELS.full);
    expect(permissionChip(wrapper).text()).toBe("完全权限");
    expect(permissionChip(wrapper).attributes("data-permission")).toBe("full");
    expect(wrapper.find(".hero").attributes("data-permission")).toBe("full");
    expect(wrapper.find(".hero__permissionHint").text()).toBe(PERMISSION_HINTS.full);
    expect(wrapper.find(".hero__permissionHint").attributes("data-permission")).toBe("full");

    // 打勾跟着换到第三项（选中是状态，不是另一套配色）
    const reopened = await openPermissionMenu(wrapper);
    expect(reopened).toHaveLength(3);
    expect(reopened[2]?.querySelector(".anticon-check")).not.toBeNull();

    await submitPrompt(wrapper, "跑一下构建");
    expect(streams[0]?.body.permission).toBe("full");
  });

  it("打开一条 full 历史会话：只读显示「完全权限」，权限控件不存在", async () => {
    const { wrapper } = mountApp();
    await flushPromises();

    await wrapper.find('[data-session-id="s-full"]').trigger("click");
    await flushPromises();

    expect(wrapper.find(".hero").exists()).toBe(false);
    expect(wrapper.find(".composer__permission").exists()).toBe(false);
    expect(wrapper.find(".topbar__permissionTag").text()).toBe("完全权限");
    expect(wrapper.find(".topbar__permissionTag").attributes("data-permission")).toBe("full");
    expect(wrapper.find(".status__mode").text()).toBe("模式 执行 · 完全权限");
    expect(wrapper.find(".status__mode").attributes("data-permission")).toBe("full");
  });

  it("full 会话的后续回合仍带 permission=full（来自 /sessions，不是本地残留）", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await wrapper.find('[data-session-id="s-full"]').trigger("click");
    await flushPromises();
    await submitPrompt(wrapper, "继续跑命令");

    expect(streams[0]?.body.session_id).toBe("s-full");
    expect(streams[0]?.body.permission).toBe("full");
  });

  it("chat 模式下即使先选过「完全权限」，发出去的仍是 read 且 chip 写清原因", async () => {
    const { wrapper, streams } = mountApp();
    await flushPromises();

    await pickPermission(wrapper, 2);
    expect(wrapper.find(".hero").attributes("data-permission")).toBe("full");

    await pickMode(wrapper, 0);
    const chip = permissionChip(wrapper);
    expect(wrapper.find(".status__mode").attributes("data-mode")).toBe("chat");
    expect(chip.attributes("disabled")).toBeDefined();
    expect(chip.text()).toBe(CHAT_PERMISSION_HINT);
    expect(chip.text()).toBe("对话模式不写文件、不跑命令");
    expect(chip.attributes("data-permission")).toBe("read");
    expect(wrapper.find(".hero").attributes("data-permission")).toBe("read");
    expect(wrapper.find(".hero__permissionHint").text()).toBe(CHAT_PERMISSION_HINT);
    expect(wrapper.find(".hero__permissionHint").attributes("data-locked")).toBe("true");

    await submitPrompt(wrapper, "只是聊聊");
    expect(streams[0]?.body.mode).toBe("chat");
    expect("permission" in (streams[0]?.body ?? {})).toBe(false);
  });
});
