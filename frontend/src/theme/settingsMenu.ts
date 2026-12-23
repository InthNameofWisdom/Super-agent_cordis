/**
 * 设置菜单的唯一一份定义：外观 / 字号 / 密度。
 * 顶栏齿轮与左侧栏的「设置」都读它，避免两处菜单文案或勾选态各写一套。
 * 这三项都是 themeStore 里的**用户偏好**，不属于会话状态，所以读写在 store 里直接完成。
 */
import { h } from "vue";
import { CheckOutlined } from "@ant-design/icons-vue";
import type { MenuProps } from "ant-design-vue";
import {
  DENSITY_KEYS,
  DENSITY_LABELS,
  FONT_SIZE_KEYS,
  FONT_SIZE_LABELS,
  THEME_MODES,
  THEME_MODE_LABELS,
  prefs,
  setDensity,
  setFontSize,
  setThemeMode,
} from "./themeStore";
import type { DensityKey, FontSizeKey, ThemeMode } from "./themeStore";

/**
 * ant-design-vue 4.2.6 的 Dropdown `:menu` 不生效，必须走 `#overlay` + `<Menu :items>`，
 * 所以这里给的是 `<Menu :items>` 的 items。
 */
export function settingsMenuItems(): MenuProps["items"] {
  return [
    {
      type: "group" as const,
      label: "外观",
      children: THEME_MODES.map((mode) => ({
        key: `appearance:${mode}`,
        label: THEME_MODE_LABELS[mode],
        icon: prefs.mode === mode ? h(CheckOutlined) : undefined,
      })),
    },
    {
      type: "group" as const,
      label: "字号",
      children: FONT_SIZE_KEYS.map((size) => ({
        key: `font-size:${size}`,
        label: FONT_SIZE_LABELS[size],
        icon: prefs.fontSize === size ? h(CheckOutlined) : undefined,
      })),
    },
    {
      type: "group" as const,
      label: "密度",
      children: DENSITY_KEYS.map((density) => ({
        key: `density:${density}`,
        label: DENSITY_LABELS[density],
        icon: prefs.density === density ? h(CheckOutlined) : undefined,
      })),
    },
  ];
}

/** `<Menu @click>` 的 key 形如 `appearance:dark`，这里就地写回 store（入参就是 Menu 的 info）。 */
export function applySettingsChoice(info: { key: string | number }): void {
  const [group, value] = String(info.key).split(":");
  if (group === "appearance") setThemeMode(value as ThemeMode);
  else if (group === "font-size") setFontSize(value as FontSizeKey);
  else if (group === "density") setDensity(value as DensityKey);
}
