/**
 * 唯一允许写具体色值的文件。
 *
 * 组件样式一律引用 `var(--ant-*)`（antd token 展开）或 `var(--sa-*)`（本文件定义）；
 * 其它 .vue / .ts 里出现 hex / rgb / hsl 就是违规——「不随 antd 算法翻转」的东西
 * （阴影、聚焦环、代码块底色、状态色）都在这里按亮/暗各定义一份。
 *
 * 仍然禁止：渐变 / 毛玻璃 / emoji / 花哨动效。这里只有平色与阴影层级。
 */

export type SaThemeMode = "light" | "dark";

/** 语义设计变量 → CSS 自定义属性。值只在本文件出现。 */
const LIGHT: Record<string, string> = {
  /* 面层：页面底 / 卡片 / 浮层 */
  "--sa-surface": "#f7f8fa",
  "--sa-surface-raised": "#ffffff",
  "--sa-surface-overlay": "#ffffff",
  /* 海拔：卡片 / 下拉 / 抽屉三级阴影 */
  "--sa-elev-1": "0 1px 2px rgba(15, 23, 42, 0.06)",
  "--sa-elev-2": "0 6px 16px rgba(15, 23, 42, 0.1)",
  "--sa-elev-3": "0 12px 32px rgba(15, 23, 42, 0.16)",
  /* 描边与聚焦环 */
  "--sa-border-subtle": "#e6e8eb",
  "--sa-border-strong": "#c9ced6",
  "--sa-ring": "0 0 0 3px rgba(22, 119, 255, 0.35)",
  /* 等宽代码块 / 工具输出 */
  "--sa-code-bg": "#f4f6f8",
  "--sa-code-fg": "#1f2937",
  /* 状态语义色（只表达成功 / 警示 / 错误，不做装饰） */
  "--sa-ok-bg": "#e8f7ee",
  "--sa-ok-fg": "#1a7f3c",
  "--sa-warn-bg": "#fff5e6",
  "--sa-warn-fg": "#a35a00",
  "--sa-err-bg": "#fdecec",
  "--sa-err-fg": "#b42318",
};

const DARK: Record<string, string> = {
  "--sa-surface": "#131417",
  "--sa-surface-raised": "#1b1d21",
  "--sa-surface-overlay": "#22252a",
  "--sa-elev-1": "0 1px 2px rgba(0, 0, 0, 0.5)",
  "--sa-elev-2": "0 6px 16px rgba(0, 0, 0, 0.55)",
  "--sa-elev-3": "0 12px 32px rgba(0, 0, 0, 0.65)",
  "--sa-border-subtle": "#2c3037",
  "--sa-border-strong": "#40454f",
  "--sa-ring": "0 0 0 3px rgba(120, 175, 255, 0.5)",
  "--sa-code-bg": "#14161a",
  "--sa-code-fg": "#d7dbe0",
  "--sa-ok-bg": "#143024",
  "--sa-ok-fg": "#4ac47a",
  "--sa-warn-bg": "#3a2a12",
  "--sa-warn-fg": "#e8b45c",
  "--sa-err-bg": "#3a1a17",
  "--sa-err-fg": "#ff8a7a",
};

export const SA_TOKENS_LIGHT: Record<string, string> = LIGHT;
export const SA_TOKENS_DARK: Record<string, string> = DARK;

/** 亮/暗两套变量的变量名（顺序与定义一致）——测试与审计读它，避免再把名字抄一遍。 */
export const SA_TOKEN_NAMES: string[] = Object.keys(LIGHT);

/**
 * 把一套语义变量写到根元素上。
 * `style` 可注入（单测用自己造的对象），缺省写 `document.documentElement.style`。
 */
export function applySaTokens(mode: SaThemeMode, style?: CSSStyleDeclaration): void {
  const target = style ?? document.documentElement.style;
  const source = mode === "dark" ? DARK : LIGHT;
  for (const [name, value] of Object.entries(source)) target.setProperty(name, value);
}
