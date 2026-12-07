<script setup lang="ts">
/**
 * 入库体检 · 单册卡片（展示组件，无 IO）
 *
 * 2026-12 改版（FEAT-233，参考 design/redesign-2026-12 的体检面板）：
 *   一册一行：勾选框 · 状态 · 名称 · 问题标签 · 路径 · 三条覆盖率 · 右侧动作。
 *   旧版的「磁盘/入库/缩略图/向量/缓存」五个事实数并排一行太吵，与三条覆盖率重复；
 *   缺口张数改由右侧一句提示承担（「缺 920 张缩略图」），事实数保留在 title 里。
 *
 * 本组件仍然只做呈现：等级 / 问题 / 覆盖率由父组件用 `utils/albumHealth.ts` 推导后传入，
 * 判阈值改了口径不用碰这里。
 */
import { computed } from "vue";
import type { AlbumHealthRow } from "../../types/health";
import {
  INCOMPLETE_RATIO,
  unscannedCount,
  type Coverage,
  type HealthIssue,
  type HealthLevel,
} from "../../utils/albumHealth";

const props = defineProps<{
  row: AlbumHealthRow;
  level: HealthLevel;
  issues: HealthIssue[];
  coverage: Coverage;
  /** 是否已勾选（父组件持有选择集，默认全选问题册） */
  checked?: boolean;
}>();

const emit = defineEmits<{ open: []; scan: []; toggle: [] }>();

const levelText = computed(
  () => ({ bad: "需处理", warn: "有缺口", ok: "正常" })[props.level],
);

/** 百分比读数：没有分母时显示 "—"（空册不该出现 0% 这种"全错"的错觉） */
function pct(v: number, hasDenominator: boolean): string {
  if (!hasDenominator) return "—";
  return `${Math.round(v * 100)}%`;
}

const hasDisk = computed(() => props.row.photo_count > 0);
const hasScanned = computed(() => props.row.scanned > 0);
const scanPct = computed(() => pct(props.coverage.scan, hasDisk.value));
const thumbPct = computed(() => pct(props.coverage.thumb, hasScanned.value));
const embedPct = computed(() => pct(props.coverage.embed, hasScanned.value));

/**
 * 三条进度条的色调：只表达「这一项现在能不能用」，不表达数值大小。
 *   绿 ≥ 阈值 / 琥珀 = 有缺口 / 红 = 这一项基本没有或整册没入库。
 * 与三档严重度同一套语义，颜色只做「状态指示」，不抢强调色的位置。
 */
type BarTone = "pass" | "warn" | "bad" | "none";
const scanTone = computed<BarTone>(() => {
  if (!hasDisk.value) return "none";
  if (!hasScanned.value) return "bad";
  return props.coverage.scan >= INCOMPLETE_RATIO ? "pass" : "warn";
});
const thumbTone = computed<BarTone>(() => {
  if (!hasScanned.value) return "none";
  if (props.row.thumbs === 0) return "bad";
  return props.row.thumbs >= props.row.scanned ? "pass" : "warn";
});
const embedTone = computed<BarTone>(() => {
  if (!hasScanned.value) return "none";
  if (props.row.embeddings === 0) return "bad";
  return props.row.embeddings >= props.row.scanned * INCOMPLETE_RATIO ? "pass" : "warn";
});

/** 千分位：12,84 → 1,284（缺口读数常用四位数） */
const nf = new Intl.NumberFormat("zh-CN");
function fmt(n: number): string {
  return nf.format(n);
}

/** 右侧那句「还差什么」：只讲一个最主要的事实，细节在 title 里 */
const gapText = computed(() => {
  const r = props.row;
  if (!r.root_exists) return "目录不可访问";
  if (!hasDisk.value) return "这册还没有照片";
  if (r.missing_files > 0) return `抽样 ${fmt(r.sampled)} 条中 ${fmt(r.missing_files)} 条失效`;
  const missing = unscannedCount(r);
  if (missing > 0) return `${fmt(missing)} 张待入库`;
  const missThumb = r.scanned - r.thumbs;
  if (missThumb > 0) return `缺 ${fmt(missThumb)} 张缩略图`;
  const missEmbed = r.scanned - r.embeddings;
  if (missEmbed > 0) return `缺 ${fmt(missEmbed)} 条向量`;
  return "三项均对得上";
});

/** 每册的问题缩成短标签（完整说明放 title，不占一行） */
const chips = computed(() => {
  const r = props.row;
  const out: Array<{ key: string; text: string; hint: string }> = [];
  for (const i of props.issues) {
    let text = i.label;
    if (i.key === "root-missing") text = "目录不存在";
    else if (i.key === "not-scanned") text = "整册未入库";
    else if (i.key === "partial-scan") text = `入库差 ${fmt(unscannedCount(r))} 张`;
    else if (i.key === "files-missing") text = `记录失效 ${fmt(r.missing_files)}`;
    else if (i.key === "thumbs") text = `缺缩略图 ${fmt(r.scanned - r.thumbs)}`;
    else if (i.key === "no-embeddings") text = "无图像向量";
    else if (i.key === "partial-embeddings") text = `向量 ${fmt(r.embeddings)}/${fmt(r.scanned)}`;
    out.push({ key: i.key, text, hint: i.hint });
  }
  return out;
});

/** 目录失联时「去扫描」帮不上忙，主按钮改为打开相册 */
const rootMissing = computed(() => !props.row.root_exists);
const actionLabel = computed(() => {
  if (rootMissing.value) return "打开相册";
  return props.level === "bad" ? "补扫这一册" : "去扫描";
});

const scanTitle = computed(
  () =>
    `磁盘 ${fmt(props.row.photo_count)} 张 · 已入库 ${fmt(props.row.scanned)} 张 · 缩略图 ${fmt(props.row.thumbs)} 张 · 向量 ${fmt(props.row.embeddings)} 条`,
);

function onAction() {
  if (rootMissing.value) emit("open");
  else emit("scan");
}
</script>

<template>
  <article class="hc" :class="[`hc-${level}`, { 'is-checked': checked }]">
    <div class="hc-main">
      <header class="hc-head">
        <button
          type="button"
          class="hc-pick"
          role="checkbox"
          :aria-checked="!!checked"
          :aria-label="`选择 ${row.name}`"
          :title="checked ? '取消选择这一册' : '选择这一册'"
          @click.stop="emit('toggle')"
        >
          <svg v-if="checked" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M3.6 8.4 6.4 11.2 12.4 5.2" stroke="currentColor" stroke-width="2"
                  stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </button>

        <span class="hc-badge" :class="`hb-${level}`">
          <i class="hc-dot" aria-hidden="true" />{{ levelText }}
        </span>

        <b class="hc-name" :title="row.name">{{ row.name }}</b>

        <span v-for="c in chips" :key="c.key" class="hc-chip" :title="c.hint">{{ c.text }}</span>
      </header>

      <p class="hc-path" :title="row.path">{{ row.path }}</p>

      <div class="hc-cov" :title="scanTitle">
        <div class="cov" :class="`tone-${scanTone}`">
          <span class="cov-label">入库覆盖</span>
          <span class="cov-track"><i :style="{ width: props.coverage.scan * 100 + '%' }" /></span>
          <span class="cov-num">{{ scanPct }}</span>
        </div>
        <div class="cov" :class="`tone-${thumbTone}`">
          <span class="cov-label">缩略图</span>
          <span class="cov-track"><i :style="{ width: props.coverage.thumb * 100 + '%' }" /></span>
          <span class="cov-num">{{ thumbPct }}</span>
        </div>
        <div class="cov" :class="`tone-${embedTone}`">
          <span class="cov-label">向量</span>
          <span class="cov-track"><i :style="{ width: props.coverage.embed * 100 + '%' }" /></span>
          <span class="cov-num">{{ embedPct }}</span>
        </div>
      </div>
    </div>

    <!-- 右侧动作栏：一个主要动作 + 一句「还差什么」，与参考图的卡右栏同构 -->
    <aside class="hc-side">
      <button
        type="button"
        class="hc-action"
        :class="{ 'is-primary': level === 'bad' }"
        :title="rootMissing ? '目录不可访问，打开相册查看' : '把这册带到扫描入库'"
        @click="onAction"
      >
        {{ actionLabel }}
      </button>
      <span class="hc-gap">{{ gapText }}</span>
      <button v-if="!rootMissing" type="button" class="hc-open" @click="emit('open')">
        打开相册
      </button>
    </aside>
  </article>
</template>

<style scoped>
/* 一册一行：左事实（名称 / 路径 / 三条覆盖率）、右动作。
   行本身是列表项，不是卡片；描边用来分隔，不用阴影与左色带。 */
.hc {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 6px 18px;
  align-items: center;
  padding: 11px 14px;
  border: 1px solid var(--rule);
  border-radius: 10px;
  background: color-mix(in srgb, var(--c-fg) 2%, transparent);
  transition:
    border-color var(--dur-2) var(--ease-out),
    background var(--dur-2) var(--ease-out);
}
.hc:hover {
  border-color: color-mix(in srgb, var(--c-fg) 18%, transparent);
}
/* 已选：只给极淡的强调底，勾选框本身才是状态读数 ——
   默认全选时若整列都描金边，列表会像"全部被激活"，反而读不出哪一册被勾了。 */
.hc.is-checked {
  background: color-mix(in srgb, var(--brand) 5%, transparent);
}
.hc.is-checked:hover {
  border-color: var(--brand-line);
}

.hc-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.hc-head {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
}

/* 勾选框：18px 视觉 + 28px 热区（伪元素扩边，不动布局） */
.hc-pick {
  position: relative;
  flex: none;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  border: 1.5px solid var(--ctrl-line);
  background: transparent;
  color: var(--on-brand);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  padding: 0;
  transition:
    background var(--dur-1) var(--ease-out),
    border-color var(--dur-1) var(--ease-out);
}
.hc-pick::after {
  content: "";
  position: absolute;
  inset: -6px;
  border-radius: 50%;
}
.hc-pick:hover {
  border-color: var(--brand);
}
.hc-pick[aria-checked="true"] {
  background: var(--brand);
  border-color: var(--brand);
}
.hc-pick svg {
  width: 12px;
  height: 12px;
}

/* 状态徽标：点 + 词，不用整块彩色底压住名称 */
.hc-badge {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 620;
  letter-spacing: 0.01em;
  white-space: nowrap;
}
.hc-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}
.hb-bad {
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 12%, transparent);
}
.hb-warn {
  color: var(--color-warn-text);
  background: color-mix(in srgb, var(--color-warn-text) 12%, transparent);
}
.hb-ok {
  color: var(--c-fg-2);
  background: var(--hover);
}

.hc-name {
  font-size: 13px;
  font-weight: 650;
  letter-spacing: -0.012em;
  color: var(--c-fg);
  max-width: 44%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 问题短标签：读的是"问题是什么"，不是"为什么"（为什么在 title 里） */
.hc-chip {
  flex: none;
  font-size: 10.5px;
  line-height: 1.4;
  color: var(--c-fg-2);
  background: var(--hover);
  border-radius: 5px;
  padding: 2px 6px;
  white-space: nowrap;
}

.hc-path {
  margin: 0;
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10.5px;
  line-height: 1.4;
  color: var(--c-fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 三条覆盖率竖排：与参考图同构 —— 横排三根短条会让"哪根对应哪个读数"要靠猜 */
.hc-cov {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  margin-top: 2px;
}
.cov {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  font-size: 10.5px;
  color: var(--c-fg-2);
}
.cov-label {
  flex: none;
  width: 52px;
  white-space: nowrap;
}
.cov-track {
  flex: 1 1 auto;
  min-width: 40px;
  height: 5px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--c-fg) 10%, transparent);
  overflow: hidden;
}
.cov-track i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--c-fg-3);
}
.cov-num {
  flex: none;
  width: 36px;
  text-align: right;
  font-variant-numeric: tabular-nums;
  color: var(--c-fg);
}
/* 三条覆盖率按「能不能用」着色：绿 = 齐、琥珀 = 有缺口、红 = 基本没有。
   只染 5px 的条，不染数字 —— 小字号绿/琥珀在浅底上达不到 4.5:1。 */
.tone-pass .cov-track i {
  background: var(--color-ok-text);
}
.tone-warn .cov-track i {
  background: var(--color-warn-text);
}
.tone-bad .cov-track i {
  background: var(--c-danger);
}

/* 右侧动作栏：主按钮与名称同基线（参考图如此），缺口提示在下 */
.hc-side {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  align-self: start;
  gap: 4px;
  min-width: 122px;
  max-width: 190px;
  padding-top: 1px;
}
.hc-action {
  min-height: 28px;
  padding: 0 12px;
  border-radius: 8px;
  border: 1px solid var(--ctrl-line);
  background: transparent;
  color: var(--c-fg);
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition:
    background var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out),
    color var(--dur-2) var(--ease-out);
}
.hc-action:hover {
  background: var(--hover);
  border-color: var(--c-fg-3);
}
.hc-action.is-primary {
  background: var(--brand);
  border-color: transparent;
  color: var(--on-brand);
  font-weight: 650;
}
.hc-action.is-primary:hover {
  background: color-mix(in srgb, var(--brand) 86%, var(--c-fg));
}
.hc-action:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.hc-gap {
  font-size: 10.5px;
  line-height: 1.3;
  color: var(--c-fg-2);
  white-space: nowrap;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
}
.hc-open {
  border: 0;
  background: none;
  padding: 0;
  font-size: 10.5px;
  color: var(--c-fg-2);
  text-decoration: underline;
  text-underline-offset: 2px;
  cursor: pointer;
}
.hc-open:hover {
  color: var(--c-fg);
}

@media (max-width: 760px) {
  .hc {
    grid-template-columns: minmax(0, 1fr);
  }
  .hc-side {
    flex-direction: row;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .hc-gap {
    order: 3;
  }
  .hc-cov {
    flex-direction: column;
    align-items: stretch;
    gap: 4px;
  }
  .hc-name {
    max-width: 100%;
  }
}
</style>
