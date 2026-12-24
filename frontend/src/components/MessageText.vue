<script setup lang="ts">
import { computed, ref } from "vue";

/**
 * 消息正文（M4）：``` 代码块单独成块（等宽 + --sa-code-bg + 右上角「复制」），
 * 行内 `code` 给可读底色；超过 12 行折叠，给「展开全部」。
 *
 * 纯展示：文本进来，折叠/复制是本地 UI 状态，不碰任何会话状态。
 * 折叠只压高度（内容仍全在 DOM 里）——复制与查找都不会因为折叠而拿不到文字。
 */
interface Props {
  text: string;
  /** 推理正文：同样的排版，弱化成次要色。 */
  reasoning?: boolean;
}

const props = withDefaults(defineProps<Props>(), { reasoning: false });

/** 折叠门槛：超过这么多行就折。 */
const FOLD_LINE_LIMIT = 12;

const expanded = ref(false);

interface Fence {
  type: "fence";
  lang: string;
  code: string;
}
interface Prose {
  type: "prose";
  text: string;
}
type Segment = Fence | Prose;

/** 未闭合的 ``` 也当代码块：流式过程中代码正在长，不该先当普通文本再跳成块。 */
const FENCE = /```([^\n`]*)\n?([\s\S]*?)(?:```|$)/g;

const segments = computed<Segment[]>(() => {
  const source = props.text ?? "";
  const out: Segment[] = [];
  let cursor = 0;
  FENCE.lastIndex = 0;
  for (;;) {
    const match = FENCE.exec(source);
    if (!match) break;
    if (match.index > cursor) out.push({ type: "prose", text: source.slice(cursor, match.index) });
    out.push({ type: "fence", lang: (match[1] ?? "").trim(), code: (match[2] ?? "").replace(/\n$/, "") });
    cursor = match.index + match[0].length;
  }
  if (cursor < source.length) out.push({ type: "prose", text: source.slice(cursor) });
  return out.length ? out : [{ type: "prose", text: source }];
});

/**
 * 行内 code (`...`) 与 ComfyUI 产物预览（`/media/{sid}/comfy_out/...`）。
 * 只认同源 `/media/...`：任何外链都不变成 <img>/<video>（安全）。
 * 切成片段渲染，不用 v-html。code 之外的裸路径（工具结果/回答里的常见形态）也认。
 */
const VIDEO_EXT = /\.(?:mp4|webm)$/i;
const IMAGE_EXT = /\.(?:png|jpe?g|webp|gif|avif)$/i;
/** 1=行内 code，2/3=![alt](/media/..)，4/5=[x](/media/..)，6=裸路径。 */
const TOKEN =
  /(`[^`\n]+`)|!\[([^\]]*)\]\((\/media\/[^)\s]+)\)|\[[^\]]*\]\((\/media\/[^)\s]+)\)|(\/media\/[A-Za-z0-9_\-./%]+)/g;

interface Part {
  kind: "text" | "code" | "image" | "video";
  text: string;
  url: string;
}

function mediaKind(url: string): "image" | "video" | null {
  if (VIDEO_EXT.test(url)) return "video";
  if (IMAGE_EXT.test(url)) return "image";
  return null;
}

function proseParts(text: string): Part[] {
  const out: Part[] = [];
  const push = (kind: Part["kind"], value: string, url = ""): void => {
    if (!value) return;
    const last = out[out.length - 1];
    // 相邻纯文本合并：不因为识别过媒体而多出空片段
    if (kind === "text" && last && last.kind === "text") last.text += value;
    else out.push({ kind, text: value, url });
  };
  const pushMedia = (url: string, label: string): boolean => {
    const kind = mediaKind(url);
    if (!kind) return false;
    out.push({ kind, text: label, url });
    return true;
  };

  let cursor = 0;
  TOKEN.lastIndex = 0;
  for (;;) {
    const match = TOKEN.exec(text);
    if (!match) break;
    push("text", text.slice(cursor, match.index));
    const [raw, code, imageAlt, imageUrl, linkUrl, bare] = match;
    if (code !== undefined) {
      push("code", code.slice(1, -1));
    } else if (imageUrl !== undefined) {
      if (!pushMedia(imageUrl, imageAlt ?? "")) push("text", raw);
    } else if (linkUrl !== undefined) {
      if (!pushMedia(linkUrl, "")) push("text", raw);
    } else if (bare !== undefined) {
      // 前面还粘着 URL 字符（https://host/media/.. 或 //host/media/..）：不是同源 /media 产物
      const prev = match.index > 0 ? text[match.index - 1] : "";
      // 裸路径可能紧跟句子标点（「见图 /media/..png。」）：剥掉尾部标点再判定
      const trimmed = bare.replace(/[.,;:]+$/, "");
      if (prev && /[A-Za-z0-9_.:/@%-]/.test(prev)) push("text", bare);
      else if (trimmed && pushMedia(trimmed, "")) push("text", bare.slice(trimmed.length));
      else push("text", bare);
    }
    cursor = match.index + raw.length;
  }
  push("text", text.slice(cursor));
  return out;
}

const lineCount = computed(() => (props.text ?? "").split("\n").length);
const folded = computed(() => lineCount.value > FOLD_LINE_LIMIT && !expanded.value);
/** 折叠时只露出前 12 行，按钮写清还有多少行没看。 */
const hiddenLines = computed(() => Math.max(lineCount.value - FOLD_LINE_LIMIT, 0));

async function copy(code: string, event: Event): Promise<void> {
  const button = event.currentTarget as HTMLButtonElement | null;
  try {
    await navigator.clipboard.writeText(code);
    if (button) button.dataset.copied = "true";
  } catch {
    /* 剪贴板不可用：静默失败，不弹提示、不假装成功 */
  }
}
</script>

<template>
  <div class="msg" :data-reasoning="reasoning ? 'true' : undefined">
    <div class="msg__body" :data-folded="folded ? 'true' : undefined">
      <template v-for="(segment, index) in segments" :key="index">
        <div v-if="segment.type === 'fence'" class="codeblock">
          <div class="codeblock__head">
            <span class="codeblock__lang">{{ segment.lang || "code" }}</span>
            <button
              type="button"
              class="codeblock__copy"
              aria-label="复制代码"
              @click="copy(segment.code, $event)"
            >
              复制
            </button>
          </div>
          <pre class="codeblock__code">{{ segment.code }}</pre>
        </div>
        <!-- 正文沿用 <pre>：换行/BLANK 原样保真，行内 code 仍被切成可上色的片段，
             /media/... 产物就地内嵌成图片/视频（点击图片在新标签打开）。 -->
        <pre v-else class="text"><template v-for="(part, partIndex) in proseParts(segment.text)" :key="partIndex"><code v-if="part.kind === 'code'" class="inlinecode">{{ part.text }}</code><a v-else-if="part.kind === 'image'" class="media" :href="part.url" :title="part.text || part.url" target="_blank" rel="noopener noreferrer"><img class="media__img" :src="part.url" :alt="part.text" /></a><video v-else-if="part.kind === 'video'" class="media__video" :src="part.url" controls playsinline preload="metadata"></video><span v-else>{{ part.text }}</span></template></pre>
      </template>
    </div>
    <button
      v-if="lineCount > FOLD_LINE_LIMIT"
      type="button"
      class="msg__fold"
      :aria-expanded="expanded"
      @click="expanded = !expanded"
    >
      {{ expanded ? "收起" : `展开全部（还有 ${hiddenLines} 行）` }}
    </button>
  </div>
</template>

<style scoped>
.msg {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  min-width: 0;
  max-width: 100%;
}

/* 折叠：只压高度。12 行 ≈ 12 × 1.6em，超出部分隐藏，按钮在下面。 */
.msg__body {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  min-width: 0;
}

.msg__body[data-folded="true"] {
  overflow: hidden;
  max-height: calc(12 * 1.6em);
}

.text {
  margin: 0;
  font-family: inherit;
  font-size: var(--ant-font-size);
  line-height: 1.6;
  color: var(--ant-color-text);
  white-space: pre-wrap;
  word-break: break-word;
}

.msg[data-reasoning="true"] .text {
  color: var(--ant-color-text-secondary);
  font-size: var(--ant-font-size-sm);
  font-style: italic;
}

/* 行内 code：只给一层可读底色 + 等宽，不做彩色语法高亮。 */
.inlinecode {
  padding: 0 var(--ant-padding-xxs);
  border-radius: var(--ant-border-radius-sm, var(--ant-border-radius));
  background: var(--sa-code-bg, var(--ant-color-fill-secondary));
  color: var(--sa-code-fg, var(--ant-color-text));
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
}

/* /media/... 产物内嵌：图片自适应宽度，视频同宽，描边/圆角全走 token。 */
.media {
  display: inline-block;
  max-width: 100%;
  vertical-align: top;
}

.media__img,
.media__video {
  display: block;
  max-width: 100%;
  height: auto;
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius-lg, var(--ant-border-radius));
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
}

.media__video {
  max-height: 20rem;
}

/* 代码块：等宽 + 代码底色 + 右上角复制按钮。 */
.codeblock {
  position: relative;
  overflow: hidden;
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius);
  background: var(--sa-code-bg, var(--ant-color-fill-secondary));
}

.codeblock__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding: var(--ant-padding-xxs) var(--ant-padding-xs);
  border-bottom: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
}

.codeblock__lang {
  color: var(--ant-color-text-tertiary);
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
}

.codeblock__copy {
  margin-left: auto;
  height: var(--ant-control-height-sm, var(--ant-control-height));
  padding: 0 var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius-sm, var(--ant-border-radius));
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
  color: var(--ant-color-text-secondary);
  font-family: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

.codeblock__copy:hover {
  border-color: var(--ant-color-primary-border);
  color: var(--ant-color-primary);
}

.codeblock__copy[data-copied="true"] {
  color: var(--sa-ok-fg, var(--ant-color-success));
}

.codeblock__code {
  overflow: auto;
  max-height: 20rem;
  margin: 0;
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  color: var(--sa-code-fg, var(--ant-color-text));
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  line-height: 1.6;
  white-space: pre;
}

/* 「展开全部」：一枚安静的次按钮，落在正文左下角。 */
.msg__fold {
  align-self: flex-start;
  height: var(--ant-control-height-sm, var(--ant-control-height));
  padding: 0 var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius);
  background: transparent;
  color: var(--ant-color-text-secondary);
  font-family: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

.msg__fold:hover {
  border-color: var(--ant-color-primary-border);
  color: var(--ant-color-primary);
}
</style>
