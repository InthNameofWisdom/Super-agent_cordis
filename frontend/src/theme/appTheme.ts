import { theme } from "ant-design-vue";

/**
 * 主题定制只走 ConfigProvider（这里由 XProvider 转交）：算法按外观在 dark / default 之间切，
 * 字体回落系统栈（刻意不含 Inter/Roboto），不写任何自创色值——色值只有 `saTokens.ts` 一处。
 *
 * 不写死类型注：XProvider 的 theme 声明为带索引签名的宽结构，
 * 对象字面量推断出的类型才同时满足 ConfigProvider 的 ThemeConfig 与它。
 */

/** 字号三档：同时改 `fontSize` 与 `controlHeight`（不是 zoom/transform，布局随之重排）。 */
export interface FontSizePreset {
  fontSize: number;
  controlHeight: number;
}
export const FONT_SIZE_PRESETS: Record<"sm" | "md" | "lg", FontSizePreset> = {
  sm: { fontSize: 13, controlHeight: 28 },
  md: { fontSize: 14, controlHeight: 32 },
  lg: { fontSize: 16, controlHeight: 40 },
};

/** 密度两档：只收紧留白与行高相关的 spacing token，字号不跟着变。 */
export interface DensityPreset {
  padding: number;
  paddingLG: number;
  paddingSM: number;
  paddingXS: number;
  margin: number;
  marginLG: number;
  marginMD: number;
  marginSM: number;
  marginXS: number;
}
export const DENSITY_PRESETS: Record<"comfy" | "compact", DensityPreset> = {
  comfy: { padding: 16, paddingLG: 24, paddingSM: 12, paddingXS: 8, margin: 16, marginLG: 24, marginMD: 20, marginSM: 12, marginXS: 8 },
  compact: { padding: 12, paddingLG: 16, paddingSM: 8, paddingXS: 6, margin: 10, marginLG: 16, marginMD: 12, marginSM: 8, marginXS: 6 },
};

const FONT_FAMILY =
  "system-ui, -apple-system, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', 'Helvetica Neue', sans-serif";

export type AppThemeMode = "light" | "dark";
export type AppFontSize = keyof typeof FONT_SIZE_PRESETS;
export type AppDensity = keyof typeof DENSITY_PRESETS;

/**
 * 按「外观 / 字号 / 密度」算出一份 ConfigProvider 能直接吃的 theme。
 * 纯函数：同样的输入永远给出同样的 token（单测可以只断言它，不必挂组件）。
 */
export function buildAppTheme(mode: AppThemeMode, fontSize: AppFontSize, density: AppDensity) {
  const size = FONT_SIZE_PRESETS[fontSize];
  const space = DENSITY_PRESETS[density];
  return {
    algorithm: mode === "dark" ? theme.darkAlgorithm : theme.defaultAlgorithm,
    token: {
      fontFamily: FONT_FAMILY,
      fontSize: size.fontSize,
      controlHeight: size.controlHeight,
      ...space,
    },
  };
}

/** 缺省（亮色 / 标准 / 舒适）那一份：不带状态码的地方（单测、App 之外）照旧能拿到一个主题。 */
export const appTheme = buildAppTheme("light", "md", "comfy");
