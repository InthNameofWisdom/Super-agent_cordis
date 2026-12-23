<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import {
  Alert,
  Button,
  Collapse,
  CollapsePanel,
  Dropdown,
  Input,
  Menu,
  message,
  Modal,
  Popconfirm,
  Progress,
  Segmented,
  Spin,
  Tag,
  Typography,
} from "ant-design-vue";
import {
  CloseCircleOutlined,
  DeleteOutlined,
  EditOutlined,
  FolderOutlined,
  HistoryOutlined,
  PlusOutlined,
  SearchOutlined,
  SettingOutlined,
} from "@ant-design/icons-vue";
import { contextBarPercent, formatContext, formatCost, formatCount, formatPercent } from "../lib/usage";
import { MODE_OPTIONS } from "../lib/call";
import {
  DELETE_BUSY,
  DELETE_GONE,
  GROUP_PREVIEW_LIMIT,
  HISTORY_PAGE_SIZE,
  MODE_LABELS,
  SEARCH_DEBOUNCE_MS,
  deleteConfirmText,
  deleteSession,
  displayTitle,
  formatMessageCount,
  groupSessionsByTime,
  groupSessionsByWorkspace,
  loadMoreText,
  matchesSessionQuery,
  pruneSessions,
  pruneSuccessText,
  relativeTime,
  renameSession,
  retentionLine,
  searchEmptyText,
  sessionsCapacityLine,
} from "../lib/sessions";
import type { SessionEntry } from "../lib/sessions";
import { applySettingsChoice, settingsMenuItems } from "../theme/settingsMenu";
import type { AgentMode, SessionStats } from "../types";
import type { TurnHistoryItem, TurnStatus } from "../viewModels";

/**
 * 左栏（M2，Codex 式）：最上方三个入口（新聊天 / 会话历史 / 设置）+ 搜索框
 * + 「项目」按工作目录分组的会话 + 「最近」按时间分组（今天/昨天/本周/更早，每页 50 条）
 * + 折叠的本会话回合 + 底部上下文占用。
 * 入口只放**现在真实存在**的功能，不放任何占位或假条目。
 */
const props = defineProps<{
  sessionId: string | null;
  turns: TurnHistoryItem[];
  stats: SessionStats | null;
  phase: string;
  statusLabel: string;
  sessions: SessionEntry[];
  sessionsLoading: boolean;
  sessionsError: string;
  /** 正在切换/新建：列表点击与改名入口先禁掉，避免半切换。 */
  busy: boolean;
  /** 正在切换的目标会话（行内 Spin）。 */
  switchingTo: string | null;
  apiBase: string;
  /** 契约 v1.7 §3.8：0 = 关闭自动清理（清理按钮禁用），null = 后端没给。 */
  retentionDays: number | null;
  totalBytes: number | null;
}>();

const emit = defineEmits<{
  "select-turn": [key: string];
  "new-session": [];
  "select-session": [sessionId: string];
  "retry-sessions": [];
  renamed: [];
  /** 列表需要刷新；id 是刚被删掉（或已经不在了）的会话，父组件据此判断是否要回空态。 */
  deleted: [sessionId: string];
  /** 清理完成后要刷新；removedIds 用于判断当前会话是否已被清掉。 */
  pruned: [removedIds: string[]];
}>();

const STATE_LABEL: Record<TurnStatus, string> = {
  running: "进行中",
  done: "完成",
  error: "出错",
  cancelled: "已取消",
};

/** 「本会话回合」默认折叠，避免左栏两个长列表互相挤。 */
const turnPanels = ref<string[]>([]);
/** 新聊天是"还没开始"的当前态：没有 sessionId 就是选中它。 */
const newChatActive = computed(() => props.sessionId === null);
const settingsItems = computed(() => settingsMenuItems());

/** /stats 真值（用量面板回报）：没有会话时一律破折号，不编数字。 */
const barPercent = computed(() => (props.stats ? contextBarPercent(props.stats.context) : 0));
const contextText = computed(() => (props.stats ? formatContext(props.stats.context) : "—"));
const tokensText = computed(() => (props.stats ? formatCount(props.stats.tokens.total) : "—"));
const costText = computed(() => formatCost(props.stats?.cost ?? null));
const usagePercent = computed(() => (props.stats ? formatPercent(props.stats.context.percent) : "—"));
const turnHeader = computed(() => "本会话回合 · " + props.turns.length);

/** 列表按模式筛选：全部 / 对话 / 执行 / 外呼，纯本地过滤，不发新请求。 */
type ModeFilter = "all" | AgentMode;
const MODE_FILTERS: { label: string; value: ModeFilter }[] = [
  { label: "全部", value: "all" },
  ...MODE_OPTIONS.map((option) => ({ label: option.label, value: option.value as ModeFilter })),
];
const modeFilter = ref<ModeFilter>("all");

/**
 * M5 搜索：输入框是即时回显的 searchInput，真正参与过滤的是**防抖后**的 searchQuery，
 * 免得每敲一个字就把 100+ 行重排一遍。空关键词 = 不过滤。
 */
const searchInput = ref("");
const searchQuery = ref("");
const searchInputEl = ref<HTMLInputElement | null>(null);
let searchTimer: ReturnType<typeof setTimeout> | null = null;

function cancelSearchTimer(): void {
  if (searchTimer !== null) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
}

watch(searchInput, (value) => {
  cancelSearchTimer();
  searchTimer = setTimeout(() => {
    searchTimer = null;
    searchQuery.value = value;
  }, SEARCH_DEBOUNCE_MS);
});

onBeforeUnmount(cancelSearchTimer);

const searchActive = computed(() => searchQuery.value.trim().length > 0);

function clearSearch(): void {
  cancelSearchTimer();
  searchInput.value = "";
  searchQuery.value = "";
}

/** Esc：清空并失焦。只在这个输入框里拦（不冒泡到 window 的「Esc 关右侧面板」）。 */
function onSearchKeydown(event: KeyboardEvent): void {
  if (event.key !== "Escape") return;
  event.stopPropagation();
  clearSearch();
  searchInputEl.value?.blur();
}

/** Ctrl+K 的落点：聚焦搜索框。返回是否真的拿到焦点（侧栏被媒体查询藏起来时为 false）。 */
function focusSearch(): boolean {
  const node = searchInputEl.value;
  if (!node) return false;
  node.focus();
  node.select();
  return document.activeElement === node;
}

defineExpose({ focusSearch });

/** 模式筛选 + 关键词搜索，两个条件都纯本地，结果仍按 updated_at 倒序（props.sessions 已排好）。 */
const visibleSessions = computed(() =>
  props.sessions.filter(
    (entry) =>
      (modeFilter.value === "all" || entry.mode === modeFilter.value) &&
      matchesSessionQuery(entry, searchQuery.value),
  ),
);
/** 有会话但当前筛选一条都没有：给空态文案，别让人以为历史被清空了。 */
const filteredEmpty = computed(
  () => !searchActive.value && props.sessions.length > 0 && visibleSessions.value.length === 0,
);
/** 搜索无结果：说的是「没有匹配「x」的会话」，和模式筛选的空态分开。 */
const searchEmpty = computed(
  () => searchActive.value && props.sessions.length > 0 && visibleSessions.value.length === 0,
);
const filterLabel = computed(() => (modeFilter.value === "all" ? "全部" : MODE_LABELS[modeFilter.value]));

function pickFilter(value: string | number): void {
  if (value === "all" || value === "chat" || value === "work" || value === "outbound") modeFilter.value = value;
}

/**
 * 分页：默认只渲染前 50 条（105 条也不一次铺满 DOM），底部「加载更多」再 +50。
 * 搜索 / 筛选变化时重置回第 1 页。不用虚拟滚动库（无新依赖）。
 */
const pageLimit = ref(HISTORY_PAGE_SIZE);
const pageRows = computed(() => visibleSessions.value.slice(0, pageLimit.value));
const remainingRows = computed(() => Math.max(0, visibleSessions.value.length - pageRows.value.length));

function loadMore(): void {
  pageLimit.value += HISTORY_PAGE_SIZE;
}

/** 时间分组：今天 / 昨天 / 本周 / 更早，按本地时间换算 updated_at（秒）。 */
const timeGroups = computed(() => groupSessionsByTime(pageRows.value));

/** 键盘导航：在渲染出来的行里 ↑ / ↓ 移动高亮，Enter 打开（和当前会话的 is-active 是两回事）。 */
const highlightId = ref<string | null>(null);
const listRef = ref<HTMLElement | null>(null);
const rowIds = computed(() => pageRows.value.map((entry) => entry.session_id));

watch([searchQuery, modeFilter], () => {
  pageLimit.value = HISTORY_PAGE_SIZE;
  highlightId.value = null;
});

watch(visibleSessions, () => {
  highlightId.value = null;
});

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

function scrollHighlightIntoView(): void {
  const host = listRef.value;
  const id = highlightId.value;
  if (!host || id === null) return;
  const node = Array.from(host.querySelectorAll<HTMLElement>("[data-session-id]")).find(
    (item) => item.dataset.sessionId === id,
  );
  if (node && typeof node.scrollIntoView === "function") node.scrollIntoView({ block: "nearest" });
}

function moveHighlight(step: number): void {
  const ids = rowIds.value;
  if (ids.length === 0) return;
  const current = highlightId.value === null ? -1 : ids.indexOf(highlightId.value);
  const next =
    current < 0
      ? step > 0
        ? 0
        : ids.length - 1
      : Math.min(ids.length - 1, Math.max(0, current + step));
  highlightId.value = ids[next] ?? null;
  scrollHighlightIntoView();
}

function openEntry(sessionId: string): void {
  highlightId.value = sessionId;
  emit("select-session", sessionId);
}

function openHighlighted(): void {
  const id = highlightId.value;
  if (id === null || props.busy) return;
  emit("select-session", id);
}

/** 列表内的方向键 / Enter：输入框（搜索框、筛选 radio）里的方向键归它们自己，不在这里抢。 */
function onListKeydown(event: KeyboardEvent): void {
  if (isEditableTarget(event.target)) return;
  if (event.ctrlKey || event.altKey || event.metaKey) return;
  // 「加载更多」自己有 Enter 语义（click），别被下面的高亮打开抢走。
  if (event.target instanceof HTMLElement && event.target.closest(".sess__more")) return;
  if (event.key === "ArrowDown") {
    event.preventDefault();
    moveHighlight(1);
    return;
  }
  if (event.key === "ArrowUp") {
    event.preventDefault();
    moveHighlight(-1);
    return;
  }
  if (event.key === "Enter") {
    // 有高亮就自己开（preventDefault 掉行按钮的原生 click，避免开两次）；没高亮就让浏览器自己去点。
    if (highlightId.value === null) return;
    event.preventDefault();
    openHighlighted();
  }
}

/**
 * 「项目」= 一个工作目录一组（后端 /sessions 每行都带 workspace，不需要新请求）。
 * 组内按 updated_at 倒序，默认只露前 5 条；多出来的点「展开显示」，状态只在本组件。
 */
const groups = computed(() => groupSessionsByWorkspace(visibleSessions.value));
const expandedGroups = ref<string[]>([]);

function groupKey(path: string | null): string {
  return path ?? "";
}

function groupRows(path: string | null, entries: SessionEntry[]): SessionEntry[] {
  return expandedGroups.value.includes(groupKey(path)) ? entries : entries.slice(0, GROUP_PREVIEW_LIMIT);
}

function toggleGroup(path: string | null): void {
  const key = groupKey(path);
  expandedGroups.value = expandedGroups.value.includes(key)
    ? expandedGroups.value.filter((item) => item !== key)
    : [...expandedGroups.value, key];
}

/** 「会话历史」入口：把「最近」那一段滚进视线（它一直都在，这里只是跳转，不做隐藏/假数据）。 */
const recentRef = ref<HTMLElement | null>(null);

function focusHistory(): void {
  const node = recentRef.value;
  if (node && typeof node.scrollIntoView === "function") node.scrollIntoView({ block: "start", behavior: "smooth" });
}

const renameTarget = ref<SessionEntry | null>(null);
const renameDraft = ref("");
const renameError = ref("");
const renameBusy = ref(false);
const renameOpen = computed(() => renameTarget.value !== null);

function openRename(entry: SessionEntry): void {
  renameTarget.value = entry;
  renameDraft.value = entry.title;
  renameError.value = "";
}

function closeRename(): void {
  if (renameBusy.value) return;
  renameTarget.value = null;
  renameError.value = "";
}

/** 容量信息 + 保留策略小字（都用 /sessions 的真值，缺字段不编数字）。 */
const capacityLine = computed(() => sessionsCapacityLine(props.sessions.length, props.totalBytes));
const retentionNote = computed(() => retentionLine(props.retentionDays));
const pruneDisabled = computed(() => props.retentionDays === 0);
/** 0 天是"关闭自动清理"，要把原因说出来，而不是给个哑掉的按钮。 */
const pruneHint = computed(() => (props.retentionDays === 0 ? "自动清理已关闭（SESSION_RETENTION_DAYS=0）" : ""));
const prunePrompt = computed(() =>
  props.retentionDays !== null && props.retentionDays > 0
    ? `将删除超过 ${props.retentionDays} 天的会话（不可恢复）`
    : "将删除过期的会话（不可恢复）",
);

/** 待确认删除的会话（null = 弹窗关闭）；危险操作放进受控 Modal，不进浮层 Popconfirm。 */
const pendingDelete = ref<SessionEntry | null>(null);
const deleting = ref(false);
const pruneBusy = ref(false);

/**
 * 删除确认必须是组件内声明式 <Modal>：命令式的 Modal.confirm 不继承 ConfigProvider 上下文，
 * 会渲染成「删 除」「取 消」（antd 的 CJK 自动插空格）且用默认主题。
 */
function askDelete(entry: SessionEntry): void {
  if (props.busy || deleting.value) return;
  pendingDelete.value = entry;
}

function closeDelete(): void {
  if (deleting.value) return;
  pendingDelete.value = null;
}

async function confirmDelete(): Promise<void> {
  const entry = pendingDelete.value;
  if (!entry || deleting.value) return;
  deleting.value = true;
  const result = await deleteSession(props.apiBase, entry.session_id);
  deleting.value = false;
  // 成功 / 409 / 404 / 网络失败四条路径都要把弹窗状态清干净，避免下次打开残留上一条的标题。
  pendingDelete.value = null;
  if (result.ok) {
    message.success("已删除该会话");
    emit("deleted", entry.session_id);
    return;
  }
  // 409：这一轮还没结束，行与当前会话都不许动。
  if (result.error.status === 409) {
    message.warning(DELETE_BUSY);
    return;
  }
  // 404：幽灵行，给提示并让父组件刷新列表把它清掉。
  if (result.error.status === 404) {
    message.info(DELETE_GONE);
    emit("deleted", entry.session_id);
    return;
  }
  message.error(result.error.message);
}

/** 清理过期：不传 older_than_days，用后端 SESSION_RETENTION_DAYS 的口径。 */
async function runPrune(): Promise<void> {
  if (pruneDisabled.value || pruneBusy.value) return;
  pruneBusy.value = true;
  const result = await pruneSessions(props.apiBase);
  pruneBusy.value = false;
  if (!result.ok) {
    message.error(result.error.message);
    return;
  }
  message.success(pruneSuccessText(result.data));
  emit("pruned", result.data.removed_ids);
}

async function submitRename(): Promise<void> {
  const target = renameTarget.value;
  if (!target || renameBusy.value) return;
  renameBusy.value = true;
  renameError.value = "";
  const result = await renameSession(props.apiBase, target.session_id, renameDraft.value);
  renameBusy.value = false;
  if (!result.ok) {
    renameError.value = result.error.message;
    return;
  }
  renameTarget.value = null;
  emit("renamed");
}
</script>

<template>
  <div class="side">
    <!-- 功能框（Codex 式左上角）：只有现在真实存在的三项，不放占位条目。 -->
    <nav class="side__nav" aria-label="功能入口">
      <button
        type="button"
        class="side__entry side__new"
        :class="{ 'is-active': newChatActive }"
        :disabled="busy"
        @click="emit('new-session')"
      >
        <PlusOutlined class="side__entryIcon" />
        <span class="side__entryText">新聊天</span>
      </button>
      <button type="button" class="side__entry side__history" @click="focusHistory">
        <HistoryOutlined class="side__entryIcon" />
        <span class="side__entryText">会话历史</span>
      </button>
      <!-- 设置：点开就是顶栏同一份「外观 / 字号 / 密度」菜单，读写 themeStore。 -->
      <Dropdown :trigger="['click']" placement="topLeft" overlay-class-name="side__settingsOverlay">
        <button type="button" class="side__entry side__settings" aria-haspopup="menu">
          <SettingOutlined class="side__entryIcon" />
          <span class="side__entryText">设置</span>
        </button>
        <template #overlay>
          <Menu class="side__settingsMenu" :items="settingsItems" @click="applySettingsChoice" />
        </template>
      </Dropdown>
    </nav>

    <!-- 搜索：纯本地过滤（Ctrl+K 聚焦），输入框有清除按钮，Esc 清空并失焦。 -->
    <div class="side__search">
      <SearchOutlined class="side__searchIcon" />
      <input
        ref="searchInputEl"
        v-model="searchInput"
        class="side__searchInput"
        type="text"
        placeholder="搜索会话（Ctrl+K）"
        aria-label="搜索会话"
        autocomplete="off"
        spellcheck="false"
        @keydown="onSearchKeydown"
      />
      <button
        v-if="searchInput.length > 0"
        type="button"
        class="side__searchClear"
        aria-label="清除搜索"
        title="清除搜索"
        @click="clearSearch"
      >
        <CloseCircleOutlined />
      </button>
    </div>

    <section v-if="groups.length" class="side__projects" aria-label="项目">
      <Typography.Text class="side__label" type="secondary">项目</Typography.Text>
      <div v-for="group in groups" :key="group.path ?? '__root__'" class="proj" :data-workspace="group.path ?? ''">
        <div class="proj__head" :title="group.title">
          <FolderOutlined class="proj__icon" />
          <span class="proj__name">{{ group.name }}</span>
          <span class="proj__count">{{ group.sessions.length }}</span>
        </div>
        <ol class="proj__list">
          <li v-for="entry in groupRows(group.path, group.sessions)" :key="entry.session_id" class="proj__row">
            <button
              type="button"
              class="proj__item"
              :class="{ 'is-active': entry.session_id === sessionId }"
              :data-proj-session="entry.session_id"
              :aria-current="entry.session_id === sessionId ? 'true' : undefined"
              :disabled="busy"
              :title="displayTitle(entry)"
              @click="emit('select-session', entry.session_id)"
            >
              <span class="proj__title">{{ displayTitle(entry) }}</span>
              <span class="proj__meta">{{ relativeTime(entry.updated_at) }}</span>
            </button>
            <Spin v-if="switchingTo === entry.session_id" size="small" />
          </li>
        </ol>
        <button
          v-if="group.sessions.length > GROUP_PREVIEW_LIMIT"
          type="button"
          class="proj__more"
          @click="toggleGroup(group.path)"
        >
          {{ expandedGroups.includes(group.path ?? "") ? "收起" : "展开显示" }}
        </button>
      </div>
    </section>

    <section ref="recentRef" class="side__sessions" aria-label="最近">
      <div class="side__row side__head">
        <Typography.Text class="side__label" type="secondary">最近</Typography.Text>
        <span class="side__spacer"></span>
        <div class="side__headRight">
          <span class="side__count">{{ capacityLine }}</span>
          <Popconfirm
            title="清理过期会话？"
            :description="prunePrompt"
            ok-text="清理"
            cancel-text="取消"
            :disabled="pruneDisabled"
            @confirm="runPrune"
          >
            <Button
              class="side__prune"
              size="small"
              :disabled="pruneDisabled"
              :loading="pruneBusy"
              :title="pruneHint || undefined"
            >
              清理过期
            </Button>
          </Popconfirm>
        </div>
      </div>
      <Typography.Text class="side__note side__retention" type="secondary">{{ retentionNote }}</Typography.Text>

      <Segmented
        class="side__filter"
        size="small"
        :value="modeFilter"
        :options="MODE_FILTERS"
        aria-label="按模式筛选会话"
        @change="pickFilter"
      />

      <div v-if="sessionsLoading" class="side__loading">
        <Spin size="small" />
        <Typography.Text class="side__note" type="secondary">读取会话列表…</Typography.Text>
      </div>

      <Alert v-else-if="sessionsError" class="side__error" type="warning" :message="sessionsError" show-icon>
        <template #action>
          <button type="button" class="side__link" @click="emit('retry-sessions')">重试</button>
        </template>
      </Alert>

      <Typography.Text v-else-if="!sessions.length" class="side__note" type="secondary">
        还没有历史会话（发一条消息就会自动存下来）
      </Typography.Text>

      <div v-else-if="searchEmpty" class="sess__empty">
        <Typography.Text class="side__note sess__emptyText" type="secondary">
          {{ searchEmptyText(searchQuery) }}
        </Typography.Text>
        <button type="button" class="side__link sess__emptyClear" @click="clearSearch">清除搜索</button>
      </div>

      <Typography.Text v-else-if="filteredEmpty" class="side__note side__filterEmpty" type="secondary">
        没有「{{ filterLabel }}」模式的会话，切回「全部」看看
      </Typography.Text>

      <div v-else class="sess" @keydown="onListKeydown">
        <div ref="listRef" class="sess__scroll">
          <section v-for="group in timeGroups" :key="group.bucket" class="sess__group" :data-bucket="group.bucket">
            <div class="sess__groupHead">
              <span class="sess__groupName">{{ group.label }}</span>
              <span class="sess__groupCount">{{ group.sessions.length }}</span>
            </div>
            <ol class="sess__list">
              <li v-for="entry in group.sessions" :key="entry.session_id" class="sess__row">
                <button
                  type="button"
                  class="sess__item"
                  :class="{
                    'is-active': entry.session_id === sessionId,
                    'is-highlight': entry.session_id === highlightId,
                  }"
                  :data-session-id="entry.session_id"
                  :data-mode="entry.mode"
                  :aria-current="entry.session_id === sessionId ? 'true' : undefined"
                  :disabled="busy"
                  :title="entry.title"
                  @mouseenter="highlightId = entry.session_id"
                  @focus="highlightId = entry.session_id"
                  @click="openEntry(entry.session_id)"
                >
                  <span class="sess__head">
                    <Tag class="sess__mode" :data-mode="entry.mode" :bordered="false">{{ MODE_LABELS[entry.mode] }}</Tag>
                    <span class="sess__title">{{ displayTitle(entry) }}</span>
                  </span>
                  <span class="sess__meta">
                    {{ relativeTime(entry.updated_at) }} · {{ formatMessageCount(entry.message_count) }}
                  </span>
                  <Spin v-if="switchingTo === entry.session_id" size="small" />
                </button>
                <button
                  type="button"
                  class="sess__rename"
                  :aria-label="'重命名 ' + displayTitle(entry)"
                  @click="openRename(entry)"
                >
                  <EditOutlined />
                </button>
                <button
                  type="button"
                  class="sess__delete"
                  :aria-label="'删除 ' + displayTitle(entry)"
                  :disabled="busy"
                  @click.stop="askDelete(entry)"
                >
                  <DeleteOutlined />
                </button>
              </li>
            </ol>
          </section>
        </div>
        <!-- 「加载更多」钉在滚动区下方：不用先把 50 行滚到底才知道还有多少条。 -->
        <button v-if="remainingRows > 0" type="button" class="sess__more" @click="loadMore">
          {{ loadMoreText(remainingRows) }}
        </button>
      </div>
    </section>

    <Collapse v-model:activeKey="turnPanels" class="side__turns" ghost>
      <CollapsePanel key="turns" :header="turnHeader">
        <Typography.Text v-if="!turns.length" class="side__note" type="secondary">
          这一会话还没有回合
        </Typography.Text>
        <ol v-else class="hl">
          <li v-for="item in turns" :key="item.key">
            <button
              type="button"
              class="hl__item"
              :class="{ 'is-active': item.active }"
              :data-state="item.status"
              :aria-current="item.active ? 'true' : undefined"
              @click="emit('select-turn', item.key)"
            >
              <span class="hl__index">{{ item.index }}</span>
              <span class="hl__prompt">{{ item.prompt }}</span>
              <span class="hl__state">{{ STATE_LABEL[item.status] }}</span>
            </button>
          </li>
        </ol>
      </CollapsePanel>
    </Collapse>

    <div class="side__foot">
      <div class="side__row">
        <Typography.Text class="side__label" type="secondary">上下文占用</Typography.Text>
        <span class="side__spacer"></span>
        <Typography.Text class="side__note" type="secondary">{{ usagePercent }}</Typography.Text>
      </div>
      <Progress class="side__bar" :percent="barPercent" :show-info="false" size="small" />
      <Typography.Text class="side__note side__ctx" type="secondary">{{ contextText }}</Typography.Text>
      <div class="side__row">
        <Typography.Text class="side__note" type="secondary">tokens {{ tokensText }}</Typography.Text>
        <span class="side__spacer"></span>
        <Typography.Text class="side__note" type="secondary">cost {{ costText }}</Typography.Text>
      </div>
      <div class="side__row side__state" :data-phase="phase">
        <span class="side__dot" :data-phase="phase"></span>
        <Typography.Text class="side__note">{{ statusLabel }}</Typography.Text>
      </div>
    </div>

    <Modal
      :open="renameOpen"
      title="重命名会话"
      ok-text="保存"
      cancel-text="取消"
      :confirm-loading="renameBusy"
      @ok="submitRename"
      @cancel="closeRename"
    >
      <div class="rename">
        <Input
          v-model:value="renameDraft"
          :maxlength="60"
          placeholder="给这条会话起个名字"
          @press-enter="submitRename"
        />
        <Alert v-if="renameError" class="rename__error" type="error" :message="renameError" show-icon />
      </div>
    </Modal>

    <!-- 声明式受控 Modal：在组件树里才能继承 ConfigProvider / XProvider（按钮不插空格、走我们的 token）。 -->
    <Modal
      :open="pendingDelete !== null"
      title="删除这条会话？"
      ok-text="删除"
      ok-type="danger"
      cancel-text="取消"
      :confirm-loading="deleting"
      @ok="confirmDelete"
      @cancel="closeDelete"
    >
      <Typography.Text class="confirm" type="secondary">
        {{ pendingDelete ? deleteConfirmText(pendingDelete) : "" }}
      </Typography.Text>
    </Modal>
  </div>
</template>

<style scoped>
.side {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
  min-height: 100%;
  padding: var(--ant-padding-md);
  background: var(--sa-surface, var(--ant-color-bg-layout));
}

/* ── 功能框：三项竖排，一列一个小胶囊（选中那项填充成主色底） ── */
.side__nav {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
}

.side__entry {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  width: 100%;
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius);
  background: transparent;
  color: var(--ant-color-text);
  font: inherit;
  font-size: var(--ant-font-size);
  text-align: left;
  cursor: pointer;
}

.side__entry:hover {
  background: var(--ant-color-fill-secondary);
}

.side__entry.is-active,
.side__entry.is-active:hover {
  border-color: var(--ant-color-primary-border);
  background: var(--ant-color-primary-bg);
  color: var(--ant-color-primary);
  font-weight: 600;
}

.side__entry:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.side__entryIcon,
.side__entryText {
  flex: none;
  font-size: var(--ant-font-size);
}

.side__entryText {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ── 搜索：本地过滤，Ctrl+K 聚焦；清除按钮只在有输入时出现 ── */
.side__search {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  padding: 0 var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.side__search:focus-within {
  border-color: var(--ant-color-primary-border);
}

.side__searchIcon {
  flex: none;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.side__searchInput {
  flex: 1 1 auto;
  min-width: 0;
  padding: var(--ant-padding-xxs) 0;
  border: none;
  background: transparent;
  color: var(--ant-color-text);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  outline: none;
}

.side__searchInput::placeholder {
  color: var(--ant-color-text-quaternary);
}

.side__searchClear {
  flex: none;
  display: flex;
  align-items: center;
  padding: 0;
  border: none;
  background: transparent;
  color: var(--ant-color-text-tertiary);
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

.side__searchClear:hover,
.side__searchClear:focus-visible {
  color: var(--ant-color-text-secondary);
}

/* ── 项目：按工作目录分组，组头一行（目录名 + 条数），组内 5 条封顶 ── */
.side__projects {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  min-height: 0;
}

.side__label,
.side__note {
  font-size: var(--ant-font-size-sm);
}

.side__label {
  padding-left: var(--ant-padding-xxs);
}

.proj {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  padding: var(--ant-padding-xs) var(--ant-padding-sm) var(--ant-padding-xxs);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.proj__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  min-width: 0;
}

.proj__icon {
  flex: none;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.proj__name {
  min-width: 0;
  overflow: hidden;
  font-size: var(--ant-font-size-sm);
  font-weight: 600;
  color: var(--ant-color-text);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.proj__count {
  flex: none;
  margin-left: auto;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.proj__list {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  margin: 0;
  padding: 0;
  list-style: none;
}

.proj__row {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  min-width: 0;
}

.proj__item {
  display: flex;
  flex: 1 1 auto;
  align-items: center;
  gap: var(--ant-margin-xxs);
  min-width: 0;
  overflow: hidden;
  padding: var(--ant-padding-xxs) var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius-sm);
  background: transparent;
  color: var(--ant-color-text);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  text-align: left;
  cursor: pointer;
}

.proj__item:hover {
  background: var(--ant-color-fill-secondary);
}

.proj__item.is-active,
.proj__item.is-active:hover {
  border-color: var(--ant-color-primary-border);
  background: var(--ant-color-primary-bg);
  color: var(--ant-color-primary);
}

.proj__item:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.proj__title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.proj__meta {
  flex: none;
  margin-left: auto;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.proj__more {
  align-self: flex-start;
  padding: 0;
  border: none;
  background: transparent;
  color: var(--ant-color-primary);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

/* ── 最近：不分组的时间倒序（模式徽标弱化成次要色小字） ── */
.side__sessions {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  min-height: 0;
  flex: 1 1 auto;
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.side__row {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  min-width: 0;
}

.side__spacer {
  flex: 1;
}

.side__count {
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
  white-space: nowrap;
}

.side__link {
  padding: 0;
  border: none;
  background: transparent;
  color: var(--ant-color-primary);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

.side__loading {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
}

.side__error {
  margin: 0;
}

.side__dot {
  flex: none;
  width: var(--ant-size-xxs);
  height: var(--ant-size-xxs);
  border-radius: 50%;
  background: var(--ant-color-text-tertiary);
}

.side__state[data-phase="streaming"] .side__dot {
  background: var(--ant-color-primary);
}

.side__state[data-phase="done"] .side__dot {
  background: var(--ant-color-success);
}

.side__state[data-phase="error"] .side__dot {
  background: var(--ant-color-error);
}

.side__state[data-phase="cancelled"] .side__dot {
  background: var(--ant-color-warning);
}

.sess {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  min-height: 0;
}

.sess__scroll {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  max-height: 34vh;
  overflow-x: hidden;
  overflow-y: auto;
}

.sess__group {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
}

/* 时间分组标题：小字 + 条数（不抢注意力，但能一眼看出这一组有多少条）。 */
.sess__groupHead {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  padding: 0 var(--ant-padding-xxs);
}

.sess__groupName {
  font-size: var(--ant-font-size-sm);
  font-weight: 600;
  color: var(--ant-color-text-secondary);
}

.sess__groupCount {
  margin-left: auto;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.sess__list {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  margin: 0;
  padding: 0;
  list-style: none;
}

/* 「加载更多（还有 N 条）」：一行小字按钮，不做成主按钮（主按钮只有一个）。 */
.sess__more {
  align-self: flex-start;
  padding: var(--ant-padding-xxs) var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius-sm);
  background: transparent;
  color: var(--ant-color-primary);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

.sess__more:hover {
  background: var(--ant-color-fill-secondary);
}

/* 搜索无结果：一句文案 + 清除按钮（不是空列表，也不编造内容）。 */
.sess__empty {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--ant-margin-xxs);
}

.sess__emptyText {
  display: block;
}

.sess__row {
  display: flex;
  align-items: stretch;
  gap: var(--ant-margin-xxs);
  min-width: 0;
}

.sess__item {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  min-width: 0;
  overflow: hidden;
  padding: var(--ant-padding-xxs) var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius-sm);
  background: transparent;
  color: var(--ant-color-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.sess__item:hover {
  background: var(--ant-color-fill-secondary);
}

.sess__item.is-active,
.sess__item.is-active:hover {
  border-color: var(--ant-color-primary-border);
  background: var(--ant-color-primary-bg);
  color: var(--ant-color-primary);
}

/* 键盘 / 鼠标导航的高亮：和「当前会话」不是一回事——只描边，不填主色。 */
.sess__item.is-highlight {
  border-color: var(--ant-color-primary-border);
  background: var(--ant-color-fill-tertiary);
}

.sess__item:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.sess__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  min-width: 0;
}

/* 「最近」里的模式徽标：更轻——次要色小字，不带底色块（筛选靠文字，不靠色块抢注意力）。 */
.sess__mode {
  flex: none;
  margin: 0;
  padding: 0 var(--ant-padding-xxs);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  font-size: var(--ant-font-size-sm);
  line-height: var(--ant-line-height-sm);
  color: var(--ant-color-text-tertiary);
  background: transparent;
}

.sess__mode[data-mode="chat"] {
  color: var(--ant-color-text-tertiary);
}

.sess__mode[data-mode="work"] {
  color: var(--ant-color-text-secondary);
}

.sess__mode[data-mode="outbound"] {
  color: var(--ant-color-text-secondary);
}

.side__filter {
  align-self: flex-start;
  max-width: 100%;
}

.side__filterEmpty {
  display: block;
}

.sess__title {
  min-width: 0;
  overflow: hidden;
  font-size: var(--ant-font-size-sm);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sess__meta {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  min-width: 0;
  overflow: hidden;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 重命名和删除一样平时不出现（不抢注意力），hover / 键盘 focus 才显现。 */
.sess__rename {
  flex: none;
  align-self: center;
  padding: var(--ant-padding-xxs);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius-sm);
  background: transparent;
  color: var(--ant-color-text-tertiary);
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
  opacity: 0;
}

.sess__row:hover .sess__rename,
.sess__rename:focus,
.sess__rename:focus-visible {
  opacity: 1;
}

.sess__rename:hover,
.sess__rename:focus-visible {
  border-color: var(--ant-color-border-secondary);
  color: var(--ant-color-primary);
}

/* 删除入口平时不可见（不抢注意力），hover 或键盘 focus 时显现；无样式 hex，全走 token。 */
.sess__delete {
  flex: none;
  align-self: center;
  padding: var(--ant-padding-xxs);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius-sm);
  background: transparent;
  color: var(--ant-color-text-tertiary);
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
  opacity: 0;
}

.sess__row:hover .sess__delete,
.sess__delete:focus,
.sess__delete:focus-visible {
  opacity: 1;
}

.sess__delete:hover,
.sess__delete:focus-visible {
  border-color: var(--ant-color-error-border);
  color: var(--ant-color-error);
}

.sess__delete:disabled {
  cursor: not-allowed;
}

.side__head {
  flex-wrap: wrap;
  row-gap: var(--ant-margin-xxs);
}

.side__headRight {
  display: flex;
  flex: none;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--ant-margin-xxs);
}

.side__prune {
  flex: none;
}

.side__retention {
  display: block;
}

.side__turns {
  flex: none;
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.hl {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  max-height: 32vh;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
}

.hl__item {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  width: 100%;
  padding: var(--ant-padding-xxs) var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius-sm);
  background: transparent;
  color: var(--ant-color-text);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  text-align: left;
  cursor: pointer;
}

.hl__item:hover {
  background: var(--ant-color-fill-secondary);
}

.hl__item.is-active,
.hl__item.is-active:hover {
  border-color: var(--ant-color-primary-border);
  background: var(--ant-color-primary-bg);
  color: var(--ant-color-primary);
}

.hl__index {
  flex: none;
  min-width: var(--ant-font-size-lg);
  font-family: var(--ant-font-family-code, monospace);
  color: var(--ant-color-text-tertiary);
}

.hl__prompt {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.hl__state {
  flex: none;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.hl__item[data-state="running"] .hl__state {
  color: var(--ant-color-primary);
}

.hl__item[data-state="done"] .hl__state {
  color: var(--ant-color-success);
}

.hl__item[data-state="error"] .hl__state {
  color: var(--ant-color-error);
}

.hl__item[data-state="cancelled"] .hl__state {
  color: var(--ant-color-warning);
}

.side__foot {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  margin-top: auto;
  padding-top: var(--ant-padding-sm);
  border-top: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
}

.side__bar {
  margin: 0;
}

.side__ctx {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rename {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
}

.rename__error {
  margin: 0;
}

.confirm {
  display: block;
}
</style>
