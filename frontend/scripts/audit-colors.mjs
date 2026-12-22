/**
 * 五连审计：hex / rgb(a) / hsl(a) / 渐变 / 毛玻璃。
 * saTokens.ts 是唯一允许写具体色值的文件（按亮/暗各一份），审计时排除它。
 *
 * 用法：node scripts/audit-colors.mjs
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative, resolve, sep } from "node:path";

const ROOT = resolve(process.cwd(), "src");
const ALLOWED = new Set([join("theme", "saTokens.ts")]);

const RULES = [
  ["hex", /#[0-9a-fA-F]{3,8}\b/],
  ["rgb/hsl", /\b(?:rgba?|hsla?)\s*\(/],
  ["gradient", /gradient\s*\(/i],
  ["backdrop-filter", /backdrop-filter/i],
];

const walk = (dir) =>
  readdirSync(dir).flatMap((name) => {
    const full = join(dir, name);
    return statSync(full).isDirectory() ? walk(full) : [full];
  });

const hits = [];
let scanned = 0;
for (const file of walk(ROOT)) {
  if (!/\.(vue|ts|css)$/.test(file)) continue;
  const rel = relative(ROOT, file);
  if (ALLOWED.has(rel)) {
    console.log(`skip (allowed): ${rel}`);
    continue;
  }
  scanned += 1;
  const text = readFileSync(file, "utf8");
  text.split("\n").forEach((line, index) => {
    for (const [rule, pattern] of RULES) {
      if (pattern.test(line)) hits.push(`${rel}:${index + 1} [${rule}] ${line.trim()}`);
    }
  });
}

console.log(`scanned ${scanned} files under src/ (saTokens.ts excluded)`);
if (hits.length) {
  console.error(`FAIL: ${hits.length} hit(s)`);
  for (const hit of hits) console.error("  " + hit);
  process.exit(1);
}
console.log("PASS: hex / rgb(a) / hsl(a) / gradient / backdrop-filter all 0");
