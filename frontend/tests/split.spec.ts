import { describe, expect, it } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import Composer from "../src/components/Composer.vue";
import Timeline from "../src/components/Timeline.vue";
import TopBar from "../src/components/TopBar.vue";
import type { TurnView } from "../src/lib/turnModel";

/**
 * M1 轻拆的三个展示型子组件：props 进 / emits 出，状态留在 AgentPlayground。
 * 这里按 props 契约做快照（防回归）——拆完之后三个组件各自能独立渲染到正确形状。
 */

const TAB_OPTIONS: { label: string; value: "chat" | "trace" }[] = [
  { label: "对话", value: "chat" },
  { label: "轨迹", value: "trace" },
];

const mountTopBar = (props: Record<string, unknown> = {}) =>
  mount(TopBar, {
    props: {
      phase: "streaming",
      statusLabel: "流式接收中",
      modelLabel: "fake-1",
      mode: "work",
      modeLabel: "执行",
      permission: "write",
      permissionLabel: "工作区内修改",
      tab: "chat",
      tabOptions: TAB_OPTIONS,
      ...props,
    },
  });

const composerProps = (props: Record<string, unknown> = {}) => ({
  variant: "hero" as const,
  value: "",
  mode: "work" as const,
  modeLabel: "执行",
  permission: "read" as const,
  permissionLabel: "仅可查看",
  permissionChipLabel: "仅可查看",
  ...props,
});

const mountComposer = (props: Record<string, unknown> = {}, attachTo?: HTMLElement) =>
  mount(Composer, { props: composerProps(props), ...(attachTo ? { attachTo } : {}) });

const turnView = (over: Partial<TurnView> = {}): TurnView => ({
  key: "k1",
  prompt: "列出当前目录的文件",
  ended: true,
  rows: [],
  toolSteps: 0,
  ...over,
});

describe("TopBar：模式 / 权限两枚只读 Tag", () => {
  it("渲染模式与权限两枚 Tag，状态灯跟着 phase 走", () => {
    const wrapper = mountTopBar();

    expect(wrapper.find(".topbar__modeTag").text()).toBe("模式 执行");
    expect(wrapper.find(".topbar__permissionTag").text()).toBe("工作区内修改");
    expect(wrapper.find(".topbar__permissionTag").attributes("data-permission")).toBe("write");
    expect(wrapper.find(".pill").attributes("data-phase")).toBe("streaming");
    expect(wrapper.find(".pill").text()).toBe("流式接收中");
    expect(wrapper.find(".model").text()).toBe("fake-1");
  });

  it("面板入口按 hasTools 出现，设置入口与标签页恒在", async () => {
    const chat = mountTopBar();
    expect(chat.findAll(".topbar__entry")).toHaveLength(1);
    expect(chat.findAll(".topbar input[type=radio]")).toHaveLength(2);
    expect(chat.find(".topbar__settings").exists()).toBe(true);

    const work = mountTopBar({ hasTools: true, agentsLimit: 4, agentsRunningLabel: 2 });
    expect(work.findAll(".topbar__entry")).toHaveLength(2);
    expect(work.find(".topbar__entryBadge").text()).toBe("2/4");

    // 面板入口只发事件：状态（panelOpen/panelFocus）还在父组件
    await work.findAll(".topbar__entry")[1].trigger("click");
    expect(work.emitted("open-panel")?.[0]).toEqual(["usage"]);
    await work.findAll(".topbar__entry")[0].trigger("click");
    expect(work.emitted("open-panel")?.[1]).toEqual(["agents"]);
  });
});

describe("Composer：一个组件两处输入", () => {
  it("首屏变体：+ / 权限 chip / 模式·模型 chip / 圆形发送都在，提交 emit send", async () => {
    const wrapper = mountComposer({ value: "写点东西", canSend: true, modelLabel: "fake-1" });

    expect(wrapper.find(".composer__plus").exists()).toBe(true);
    expect(wrapper.find(".composer__permission").text()).toBe("仅可查看");
    expect(wrapper.find(".composer__mode").text()).toBe("执行");
    expect(wrapper.find(".composer__model").text()).toBe("fake-1");
    expect(wrapper.find(".composer__send").classes()).toContain("ant-btn-circle");

    await wrapper.find("form").trigger("submit");
    expect(wrapper.emitted("send")).toHaveLength(1);

    // 输入本身不是本组件的状态：改动一律 update:value 回父组件
    await wrapper.find("textarea").setValue("新内容");
    expect(wrapper.emitted("update:value")?.at(-1)).toEqual(["新内容"]);
  });

  it("两个变体的最小高度不同（首屏 ≥120px / 底部坞 ≥80px），高度靠内联 min-height", () => {
    const hero = mountComposer();
    const heroMin = parseInt((hero.find("textarea").element as HTMLTextAreaElement).style.minHeight, 10);
    expect(heroMin).toBeGreaterThanOrEqual(120);

    const dock = mountComposer({ variant: "dock" });
    const dockMin = parseInt((dock.find("textarea").element as HTMLTextAreaElement).style.minHeight, 10);
    expect(dockMin).toBeGreaterThanOrEqual(80);
    expect(dockMin).toBeLessThan(heroMin);
    // 底部坞那条不带权限 chip：会话内权限只读，界面不再给第二个入口
    expect(dock.find(".composer__permission").exists()).toBe(false);
  });

  it("权限 chip 是 #overlay + Menu：选另一档回传 perm-change", async () => {
    const host = document.createElement("div");
    document.body.appendChild(host);
    const wrapper = mountComposer({}, host);

    await wrapper.find(".composer__permission").trigger("click");
    await flushPromises();
    const items = Array.from(
      document.querySelectorAll(".composer__permissionOverlay .ant-dropdown-menu-item"),
    ) as HTMLElement[];
    expect(items.map((item) => item.textContent)).toEqual(["仅可查看", "工作区内修改", "完全权限"]);

    items[2]?.click();
    await flushPromises();
    expect(wrapper.emitted("perm-change")?.[0]).toEqual(["full"]);

    wrapper.unmount();
    host.remove();
  });
});

describe("Timeline：三种态各一条", () => {
  it("有回合：prompt 气泡 + 工具步骤计数 + 文本块", () => {
    const wrapper = mount(Timeline, {
      props: {
        turns: [
          turnView({
            toolSteps: 2,
            rows: [{ kind: "text", key: "b1", block: { kind: "text", key: "b1", text: "这是回答正文" } }],
          }),
        ],
      },
    });

    const rows = wrapper.findAll(".turn");
    expect(rows).toHaveLength(1);
    expect(rows[0]?.attributes("data-turn")).toBe("k1");
    expect(rows[0]?.attributes("data-tool-steps")).toBe("2");
    expect(wrapper.find(".turn__promptText").text()).toBe("列出当前目录的文件");
    expect(wrapper.find(".turn__tools").text()).toBe("2 个工具步骤");
    expect(wrapper.find("pre.text").text()).toBe("这是回答正文");
    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="history-missing"]').exists()).toBe(false);
  });

  it("historyMissing：只读空态，不冒充新会话首屏", () => {
    const wrapper = mount(Timeline, {
      props: { turns: [], historyMissing: true, sessionId: "s-gone" },
    });

    expect(wrapper.find('[data-testid="history-missing"]').exists()).toBe(true);
    expect(wrapper.text()).toContain("没有可回放的历史");
    expect(wrapper.text()).toContain("s-gone");
    expect(wrapper.findAll(".turn")).toHaveLength(0);
  });

  it("loading：只给骨架，回合列表让位（哪怕手里还攥着上一批 turns）", () => {
    const wrapper = mount(Timeline, { props: { turns: [turnView()], loading: true } });

    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(true);
    expect(wrapper.findAll(".turn")).toHaveLength(0);
    expect(wrapper.find('[data-testid="history-missing"]').exists()).toBe(false);
  });
});
