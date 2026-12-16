/**
 * ant-design-vue 4.2.6 没有 antd v5 的 cssVar 模式（es/theme/cssVariables.js 是空壳），
 * 所以这里把 ConfigProvider 的 token 展开成同名风格的 --ant-* 自定义属性挂在 :root 上，
 * 组件样式只消费变量，不出现自创色值与魔法数。
 */

/** camelCase token → CSS 变量名：paddingSM → --ant-padding-sm。 */
export function tokenVarName(key: string): string {
  return `--ant-${key.replace(/([a-z0-9])([A-Z])/g, "$1-$2").toLowerCase()}`;
}

/** 比例/层级/开关类 token 不是长度，不能补 px。 */
const UNITLESS = new Set<string>([
  "lineHeight",
  "lineHeightSM",
  "lineHeightLG",
  // 标题行高同样是纯倍数：补成 px 会让 30px 的标题塌成 1.27px 的行盒。
  "lineHeightHeading1",
  "lineHeightHeading2",
  "lineHeightHeading3",
  "lineHeightHeading4",
  "lineHeightHeading5",
  "fontWeightStrong",
  "fontWeightNormal",
  "fontWeightLight",
  "opacityImage",
  "opacityLoading",
  "motionUnit",
  "zIndexBase",
  "zIndexPopupBase",
  "sizeStep",
  "sizeUnit",
  "max",
  "min",
  "wireframe",
]);

/** 词法 token → --ant-* 变量；数字默认按长度（px）处理。 */
export function tokenToVarEntries(token: object): [string, string][] {
  const entries = Object.entries(token) as [string, unknown][];
  const vars: [string, string][] = [];
  for (const [key, value] of entries) {
    if (typeof value === "number") {
      vars.push([tokenVarName(key), UNITLESS.has(key) ? String(value) : `${value}px`]);
      continue;
    }
    if (typeof value === "string" && value.length > 0) vars.push([tokenVarName(key), value]);
  }
  return vars;
}

export function applyTokenVars(token: object, style: CSSStyleDeclaration): void {
  for (const [name, value] of tokenToVarEntries(token)) style.setProperty(name, value);
}
