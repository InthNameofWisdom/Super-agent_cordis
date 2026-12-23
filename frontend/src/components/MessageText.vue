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

/** 行内 code：`...`（不跨行）。切成片段渲染，不用 v-html。 */
const INLINE = /(`[^`\n]+`)/g;

function inlineParts(text: string): { code: boolean; text: string }[] {
  const out: { code: boolean; text: string }[] = [];
  for (const piece of text.split(INLINE)) {
    if (!piece) continue;
    const isCode = piece.length > 1 && piece.startsWith("`") && piece.endsWith("`");
    out.push({ code: isCode, text: isCode ? piece.slice(1, -1) : piece });
  }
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
        <!-- 正文沿用 <pre>：换行/BLANK 原样保真，行内 code 仍被切成可上色的片段。 -->
        <pre v-else class="text"><template v-for="(part, partIndex) in inlineParts(segment.text)" :key="partIndex"><code v-if="part.code" class="inlinecode">{{ part.text }}</code><span v-else>{{ part.text }}</span></template></pre>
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
