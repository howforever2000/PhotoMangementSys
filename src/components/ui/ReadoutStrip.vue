<script setup lang="ts">
import { computed } from "vue";

/**
 * ReadoutStrip —— 单行读数条（相册管理页页头下方的四组读数）
 *
 * 为什么不是 StatBand：
 *   StatBand 是「一列一列往下堆（标签 / 30px 读数 / 注释 + 进度线 / 柱阵）」，
 *   最小高度 96px。相册管理页的主角是下方封面墙，一屏要看见 12 个相册；
 *   读数条多占 50px，就等于少看一整行封面。
 *
 * 这里把三样东西压到**同一基线**上：标签 → 读数 → 脚注，
 * 整条只占 47px。四个读数之间用发丝线分隔，不做卡片、不做进度线 ——
 * 「这页有多少、还差多少」说完就收，把版面让给照片。
 *
 * 也不做「大数字 + 小标签 + 辅助数据 + 强调色」那套英雄读数版式：
 * 四个大数字会把封面墙压掉一整行。
 */
export interface ReadoutItem {
  /** 标签（11.5px，弱色） */
  label: string;
  /** 主读数（19px，等宽数字） */
  value: string | number;
  /** 读数后的单位（小一号，弱色） */
  unit?: string;
  /** 脚注：一句话解释这个数（可含上下行标记） */
  foot?: string;
  /** 语气：`alert` = 危险色读数（「还差多少」，指向下一步动作）· `warn` = 警示档 */
  tone?: "alert" | "warn" | "mute";
}

const props = withDefaults(
  defineProps<{
    items: ReadoutItem[];
    /**
     * 版式：
     *  · `inline`（默认）：标签与读数同一基线，一条 46px 的窄带 —— 给「下面还有
     *    一整屏封面」的页面（相册管理）用，读数不许抢版面。
     *  · `stacked`：标签在上、大读数在下、脚注再下一行，约 78px —— 给「读数就是
     *    这一屏的主角之一」的页面（扫描入库）用。效果图里那五格读数就是这个版式，
     *    数字能长到 24px，一眼扫得到，而不是和标签挤在一行里互相压字号。
     */
    layout?: "inline" | "stacked";
  }>(),
  { layout: "inline" },
);

/** 列数跟着条目数走：调用方给 4 格还是 5 格都不用改样式。
 *  下限 1，避免空数组时算出 `repeat(0, …)` 这种非法值。 */
const columns = computed(() => Math.max(1, props.items.length));
</script>

<template>
  <div class="readout-strip" :class="`is-${layout}`" :style="{ '--cols': columns }">
    <div v-for="(it, i) in items" :key="it.label + i" class="readout-item" :class="{ alert: it.tone === 'alert' }">
      <span class="readout-label">{{ it.label }}</span>
      <span class="readout-value">
        {{ it.value }}<small v-if="it.unit">{{ it.unit }}</small>
      </span>
      <span v-if="it.foot" class="readout-foot">{{ it.foot }}</span>
    </div>
  </div>
</template>

<style scoped>
/* 一条横带，四组读数用发丝线隔开。
   容器本身不画底板：它紧贴在页头下方，与内容同属一页；
   给它一块玻璃面会把页头与封面墙切成三段。 */
.readout-strip {
  display: grid;
  grid-template-columns: repeat(var(--cols, 4), minmax(0, 1fr));
  border-top: 1px solid var(--rule);
  border-bottom: 1px solid var(--rule);
}

.readout-item {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
  padding: 11px 18px;
  overflow: hidden;
}
.readout-item + .readout-item {
  border-left: 1px solid var(--rule);
}

/* 标签是「这个数字是什么」的唯一标识，属于要读的文字 → --fg-2（≥5:1） */
.readout-label {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--fg-2);
  white-space: nowrap;
  flex: none;
}

.readout-value {
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.028em;
  line-height: 1.1;
  color: var(--fg);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  flex: none;
}
.readout-value small {
  font-size: 11px;
  font-weight: 620;
  letter-spacing: 0;
  margin-left: 2px;
  color: var(--fg-2);
}

/* 脚注同理属于要读的说明（「未入库 3」「需要扫描」），用 --fg-2 而不是 --fg-3：
   --fg-3 在浅底实测 2.83:1，达不到 4.5:1。 */
.readout-foot {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 11.5px;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.readout-item.alert .readout-value {
  color: var(--c-danger);
}
.readout-item.warn .readout-value {
  color: var(--color-warn-text);
}

/* ── stacked：标签在上 / 大读数在中 / 脚注在下 ─────────────────────────
   效果图的五格读数条就是这一版：数字是这一屏的“仪表”，必须比标签大两档，
   才能一眼扫到；脚注再小一档，只解释口径。
   仍然是同一条带、同一组发丝线 —— 只是纵向重排，不动结构。 */
.readout-strip.is-stacked .readout-item {
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
  padding: 9px 18px 8px;
}
.readout-strip.is-stacked .readout-label {
  font-size: 11px;
  font-weight: 560;
  line-height: 1.2;
  letter-spacing: 0.01em;
}
.readout-strip.is-stacked .readout-value {
  font-size: 24px;
  font-weight: 720;
  letter-spacing: -0.03em;
  line-height: 1.15;
}
.readout-strip.is-stacked .readout-value small {
  font-size: 11.5px;
  font-weight: 560;
  margin-left: 3px;
}
.readout-strip.is-stacked .readout-foot {
  font-size: 10.5px;
  line-height: 1.2;
  margin-top: 1px;
}

/* 窄窗：两列 × 两行，分隔线跟着换向（否则会出现「竖线落在行首」的错读） */
@media (max-width: 1100px) {
  .readout-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .readout-item:nth-child(3) {
    border-left: 0;
  }
  .readout-item:nth-child(n + 3) {
    border-top: 1px solid var(--rule);
  }
}
</style>
