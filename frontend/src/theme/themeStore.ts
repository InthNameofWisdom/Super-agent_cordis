import { computed, reactive, ref, watch } from "vue";
import { applySaTokens } from "./saTokens";
import type { SaThemeMode } from "./saTokens";

/** 外观三选一：`system` 跟随系统（用 matchMedia 的实时值，不是启动时的快照）。 */
export type ThemeMode = "light" | "dark" | "system";
export type FontSizeKey = "sm" | "md" | "lg";
export type DensityKey = "comfy" | "compact";

export interface UiPrefs {
  mode: ThemeMode;
  fontSize: FontSizeKey;
  density: DensityKey;
}

/** localStorage 的 key：index.html 里的防闪脚本读同一个 key（改这里必须同步改 index.html）。 */
export const PREFS_STORAGE_KEY = "sa-ui-prefs";

export const THEME_MODES: readonly ThemeMode[] = ["light", "dark", "system"];
export const FONT_SIZE_KEYS: readonly FontSizeKey[] = ["sm", "md", "lg"];
export const DENSITY_KEYS: readonly DensityKey[] = ["comfy", "compact"];

export const DEFAULT_PREFS: UiPrefs = { mode: "system", fontSize: "md", density: "comfy" };

export const THEME_MODE_LABELS: Record<ThemeMode, string> = {
  light: "亮色",
  dark: "暗色",
  system: "跟随系统",
};
export const FONT_SIZE_LABELS: Record<FontSizeKey, string> = { sm: "小", md: "标准", lg: "大" };
export const DENSITY_LABELS: Record<DensityKey, string> = { comfy: "舒适", compact: "紧凑" };

const isThemeMode = (value: unknown): value is ThemeMode =>
  typeof value === "string" && (THEME_MODES as readonly string[]).includes(value);
const isFontSize = (value: unknown): value is FontSizeKey =>
  typeof value === "string" && (FONT_SIZE_KEYS as readonly string[]).includes(value);
const isDensity = (value: unknown): value is DensityKey =>
  typeof value === "string" && (DENSITY_KEYS as readonly string[]).includes(value);

/** 坏值一律丢回默认：偏好是装饰，不该因为 localStorage 里一个脏字段白屏。 */
export function normalizePrefs(raw: unknown): UiPrefs {
  const source = (raw ?? {}) as Partial<Record<keyof UiPrefs, unknown>>;
  return {
    mode: isThemeMode(source.mode) ? source.mode : DEFAULT_PREFS.mode,
    fontSize: isFontSize(source.fontSize) ? source.fontSize : DEFAULT_PREFS.fontSize,
    density: isDensity(source.density) ? source.density : DEFAULT_PREFS.density,
  };
}

export function readPrefs(): UiPrefs {
  try {
    const raw = localStorage.getItem(PREFS_STORAGE_KEY);
    return normalizePrefs(raw ? (JSON.parse(raw) as unknown) : null);
  } catch {
    return { ...DEFAULT_PREFS };
  }
}

export function writePrefs(prefs: UiPrefs): void {
  try {
    localStorage.setItem(PREFS_STORAGE_KEY, JSON.stringify(prefs));
  } catch {
    /* 隐私模式/配额满：偏好不落盘也照常工作。 */
  }
}

const mediaQuery = (): MediaQueryList | null =>
  typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-color-scheme: dark)")
    : null;

/** 系统当前是不是暗色；matchMedia 不可用（极老环境/无 DOM）时按亮色算。 */
const systemPrefersDark = ref(mediaQuery()?.matches ?? false);

export const prefs = reactive<UiPrefs>(readPrefs());

/** 把 mode='system' 解析成真实外观。 */
export const resolveThemeMode = (mode: ThemeMode, systemDark: boolean): SaThemeMode =>
  mode === "system" ? (systemDark ? "dark" : "light") : mode;

/** 真实生效的外观：亮还是暗只由它说了算。 */
export const resolvedMode = computed<SaThemeMode>(() => resolveThemeMode(prefs.mode, systemPrefersDark.value));

/** 主题落地：`<html data-theme>` 给 CSS 用，`--sa-*` 变量给组件用。 */
export function applyTheme(mode: SaThemeMode): void {
  if (typeof document === "undefined") return;
  document.documentElement.setAttribute("data-theme", mode);
  applySaTokens(mode);
}

export function setThemeMode(mode: ThemeMode): void {
  prefs.mode = mode;
}
export function setFontSize(fontSize: FontSizeKey): void {
  prefs.fontSize = fontSize;
}
export function setDensity(density: DensityKey): void {
  prefs.density = density;
}

/** 测试用：直接整份替换并落盘（等价于用户在设置里点了一遍）。 */
export function setPrefs(next: Partial<UiPrefs>): void {
  Object.assign(prefs, next);
}

// 单一实例的副作用接线：外观变化（含系统亮暗实时翻转）→ 落主题；三档偏好变化 → 落 localStorage。
if (mediaQuery() && typeof mediaQuery()?.addEventListener === "function") {
  mediaQuery()!.addEventListener("change", (event) => {
    systemPrefersDark.value = event.matches;
  });
}

// flush: "sync"：设置一点就立刻落到 <html> 与 --sa-*，没有一帧的旧色（也不需要等 nextTick）。
watch(resolvedMode, (mode) => applyTheme(mode), { immediate: true, flush: "sync" });
watch(prefs, (value) => writePrefs({ ...value }), { deep: true, flush: "sync" });
