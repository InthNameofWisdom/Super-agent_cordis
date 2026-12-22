import { beforeEach, describe, expect, it } from "vitest";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative, resolve, sep } from "node:path";
import { theme } from "ant-design-vue";
import {
  SA_TOKENS_DARK,
  SA_TOKENS_LIGHT,
  SA_TOKEN_NAMES,
  applySaTokens,
} from "../src/theme/saTokens";
import { DENSITY_PRESETS, FONT_SIZE_PRESETS, buildAppTheme } from "../src/theme/appTheme";
import {
  DEFAULT_PREFS,
  PREFS_STORAGE_KEY,
  normalizePrefs,
  prefs,
  readPrefs,
  resolveThemeMode,
  resolvedMode,
  setDensity,
  setFontSize,
  setPrefs,
  setThemeMode,
} from "../src/theme/themeStore";

/**
 * M1：设计变量 + 主题 / 字号 / 密度。
 * 这一组只断言「偏好 → 主题」的换算与落地，不碰任何会话行为。
 */

const root = resolve(process.cwd(), "src");

const walk = (dir: string): string[] =>
  readdirSync(dir).flatMap((name) => {
    const full = join(dir, name);
    return statSync(full).isDirectory() ? walk(full) : [full];
  });

const html = (): HTMLElement => document.documentElement;

beforeEach(() => {
  localStorage.clear();
  setPrefs({ ...DEFAULT_PREFS });
});

describe("偏好：外观 / 字号 / 密度", () => {
  it("缺省跟随系统：localStorage 空 → mode=system，亮暗交给系统当前值", () => {
    expect(DEFAULT_PREFS.mode).toBe("system");
    expect(readPrefs()).toEqual(DEFAULT_PREFS);
    // system 不是一个最终外观：它按系统当前亮暗解析成 light / dark
    expect(resolveThemeMode("system", false)).toBe("light");
    expect(resolveThemeMode("system", true)).toBe("dark");
    // 手选的值不被系统覆盖
    expect(resolveThemeMode("light", true)).toBe("light");
    expect(resolveThemeMode("dark", false)).toBe("dark");
  });

  it("切到暗色：<html data-theme=\"dark\"> 且根上的 --sa-* 换成暗色那一套", () => {
    setThemeMode("light");
    expect(html().getAttribute("data-theme")).toBe("light");
    expect(html().style.getPropertyValue("--sa-surface")).toBe(SA_TOKENS_LIGHT["--sa-surface"]);

    setThemeMode("dark");
    expect(resolvedMode.value).toBe("dark");
    expect(html().getAttribute("data-theme")).toBe("dark");
    for (const name of SA_TOKEN_NAMES) {
      expect(html().style.getPropertyValue(name)).toBe(SA_TOKENS_DARK[name]);
    }
    // 亮/暗两套必须给出不同值的面层，否则「暗色不翻车」是假的
    expect(SA_TOKENS_DARK["--sa-surface"]).not.toBe(SA_TOKENS_LIGHT["--sa-surface"]);
    expect(SA_TOKENS_DARK["--sa-code-bg"]).not.toBe(SA_TOKENS_LIGHT["--sa-code-bg"]);
  });

  it("applySaTokens 可以写到任意 style 上（不必依赖根元素）", () => {
    const target = document.createElement("div").style;
    applySaTokens("dark", target);
    expect(target.getPropertyValue("--sa-surface")).toBe(SA_TOKENS_DARK["--sa-surface"]);
    expect(target.getPropertyValue("--sa-ok-fg")).toBe(SA_TOKENS_DARK["--sa-ok-fg"]);

    applySaTokens("light", target);
    expect(target.getPropertyValue("--sa-surface")).toBe(SA_TOKENS_LIGHT["--sa-surface"]);
    expect(target.getPropertyValue("--sa-ok-fg")).toBe(SA_TOKENS_LIGHT["--sa-ok-fg"]);
  });

  it("字号三档写进 ConfigProvider token：fontSize 与 controlHeight 一起变", () => {
    const [sm, md, lg] = (["sm", "md", "lg"] as const).map((size) => buildAppTheme("light", size, "comfy"));
    expect([sm, md, lg].map((item) => item.token.fontSize)).toEqual([
      FONT_SIZE_PRESETS.sm.fontSize,
      FONT_SIZE_PRESETS.md.fontSize,
      FONT_SIZE_PRESETS.lg.fontSize,
    ]);
    expect([sm, md, lg].map((item) => item.token.controlHeight)).toEqual([
      FONT_SIZE_PRESETS.sm.controlHeight,
      FONT_SIZE_PRESETS.md.controlHeight,
      FONT_SIZE_PRESETS.lg.controlHeight,
    ]);
    // 三档之间必须真的不同
    expect(new Set([sm.token.fontSize, md.token.fontSize, lg.token.fontSize]).size).toBe(3);
    expect(new Set([sm.token.controlHeight, md.token.controlHeight, lg.token.controlHeight]).size).toBe(3);
    // 走的是 token，不是 zoom / transform 这类整体缩放
    expect(Object.keys(md.token)).not.toContain("zoom");
    expect(Object.keys(md.token)).not.toContain("transform");
  });

  it("密度两档生效：紧凑只收紧留白，字号不跟着变", () => {
    const comfy = buildAppTheme("light", "md", "comfy");
    const compact = buildAppTheme("light", "md", "compact");

    expect(comfy.token.padding).toBe(DENSITY_PRESETS.comfy.padding);
    expect(compact.token.padding).toBe(DENSITY_PRESETS.compact.padding);
    expect(compact.token.padding).toBeLessThan(comfy.token.padding);
    expect(compact.token.margin).toBeLessThan(comfy.token.margin);
    expect(compact.token.paddingLG).toBeLessThan(comfy.token.paddingLG);
    expect(compact.token.fontSize).toBe(comfy.token.fontSize);

    setDensity("compact");
    expect(prefs.density).toBe("compact");
    setFontSize("lg");
    expect(prefs.fontSize).toBe("lg");
  });

  it("外观决定算法：暗色走 darkAlgorithm，亮色走 defaultAlgorithm", () => {
    expect(buildAppTheme("dark", "md", "comfy").algorithm).toBe(theme.darkAlgorithm);
    expect(buildAppTheme("light", "md", "comfy").algorithm).toBe(theme.defaultAlgorithm);
  });

  it("localStorage 读写：写入即落盘，读回来一致，脏值一律回落默认", () => {
    setPrefs({ mode: "dark", fontSize: "lg", density: "compact" });
    const stored = JSON.parse(localStorage.getItem(PREFS_STORAGE_KEY) ?? "null") as unknown;
    expect(stored).toEqual({ mode: "dark", fontSize: "lg", density: "compact" });
    expect(readPrefs()).toEqual({ mode: "dark", fontSize: "lg", density: "compact" });

    expect(normalizePrefs({ mode: "purple", fontSize: 99, density: null })).toEqual(DEFAULT_PREFS);
    localStorage.setItem(PREFS_STORAGE_KEY, "{not json");
    expect(readPrefs()).toEqual(DEFAULT_PREFS);
    localStorage.removeItem(PREFS_STORAGE_KEY);
    expect(readPrefs()).toEqual(DEFAULT_PREFS);
  });

  it("防闪脚本读同一个 key，并且在首屏挂载之前就写下 data-theme", () => {
    const source = readFileSync(resolve(process.cwd(), "index.html"), "utf8");
    expect(source).toContain(PREFS_STORAGE_KEY);
    expect(source).toContain("data-theme");
    expect(source.indexOf("data-theme")).toBeLessThan(source.indexOf('<div id="app">'));
  });
});

describe("设计变量审计", () => {
  it("saTokens.ts 之外，src/ 里 hex / rgb(a) / hsl(a) / 渐变 / 毛玻璃 一律 0 命中", () => {
    const allowed = join("theme", "saTokens.ts");
    const rules: [string, RegExp][] = [
      ["hex", /#[0-9a-fA-F]{3,8}\b/],
      ["rgb/hsl", /\b(?:rgba?|hsla?)\s*\(/],
      ["gradient", /gradient\s*\(/i],
      ["backdrop-filter", /backdrop-filter/i],
    ];

    const hits: string[] = [];
    let scanned = 0;
    for (const file of walk(root)) {
      if (!/\.(vue|ts|css)$/.test(file)) continue;
      const rel = relative(root, file);
      if (rel === allowed || rel === allowed.split(sep).join("/")) continue;
      scanned += 1;
      readFileSync(file, "utf8")
        .split("\n")
        .forEach((line, index) => {
          for (const [rule, pattern] of rules) {
            if (pattern.test(line)) hits.push(`${rel}:${index + 1} [${rule}] ${line.trim()}`);
          }
        });
    }

    expect(scanned).toBeGreaterThan(20);
    expect(hits).toEqual([]);
  });

  it("两套变量名完全对齐，且覆盖计划里那一组语义", () => {
    expect(Object.keys(SA_TOKENS_DARK).sort()).toEqual(Object.keys(SA_TOKENS_LIGHT).sort());
    for (const name of [
      "--sa-surface",
      "--sa-surface-raised",
      "--sa-surface-overlay",
      "--sa-elev-1",
      "--sa-elev-2",
      "--sa-elev-3",
      "--sa-border-subtle",
      "--sa-border-strong",
      "--sa-ring",
      "--sa-code-bg",
      "--sa-code-fg",
      "--sa-ok-bg",
      "--sa-ok-fg",
      "--sa-warn-bg",
      "--sa-warn-fg",
      "--sa-err-bg",
      "--sa-err-fg",
    ]) {
      expect(SA_TOKEN_NAMES).toContain(name);
      expect(SA_TOKENS_LIGHT[name]).toBeTruthy();
      expect(SA_TOKENS_DARK[name]).toBeTruthy();
    }
  });
});
