<script setup lang="ts">
/**
 * 扫描分组工具 · 逐张识别清单表（FEAT-239）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 这个组件回答的问题
 * ──────────────────────────────────────────────────────────────────────────
 * 「每张照片会被移到哪去？」—— 用户在按下那个**破坏性**按钮前，
 * 需要看到的是逐张的真相，而不是「2024 年 40 张」这种汇总。
 * 每一行给出：照片地址 / 年份 / 经纬度 / 地点 / 待移动目录。
 *
 * 「待移动目录」是后端**真会创建**的那个目录（口径见 `utils/scanManifest.ts`
 * 头注释，与 `organize_test_photos` 逐字对齐）。前端自己编路径的话，
 * 用户照着清单核对会发现「说好的目录跟真建的目录不一样」——
 * 尤其在「没有拍摄时间的照片」上：后端照样把它移进 `未知年份/`，
 * 而旧版界面写的是「留在原目录 · 不移动」。
 *
 * 组件只负责**呈现**（含虚拟滚动与筛选），不算任何业务口径 ——
 * 口径都在 `utils/scanManifest.ts` 里，那里才有单测。
 */
import { computed, ref, watch } from "vue";
import type { ManifestRow } from "../../utils/scanManifest";

const props = withDefaults(
  defineProps<{
    /** 清单行（已算好去向） */
    rows: ManifestRow[];
    /** 扫描根目录（显示用：待移动目录列展示相对路径时作前缀说明） */
    root?: string;
    /** 每页渲染的行数；超出则滚动 */
    maxHeight?: number;
    /**
     * 撑满父容器高度（父级是定高 flex 列时用）
     *
     * 扫描分组工具的结果面板就是这种父级：面板自身定高、内部自己滚。
     * 这一档下表格拿 `flex:1 + min-height:0`，滚动条只有一条（在表格里），
     * 表头 sticky 才继续有效 —— 若让外层滚，sticky 的参照物就变了，
     * 表头会跟着内容一起滚走。
     */
    fill?: boolean;
  }>(),
  { root: "", maxHeight: 420, fill: false },
);

/** 地点筛选（与页面上的地点 chip 联动；空 = 全部） */
const placeFilter = ref("");

/** 有地点的清单（去重、按张数降序） */
const placeOptions = computed(() => {
  const counts = new Map<string, number>();
  for (const r of props.rows) {
    const key = r.placeUnknown ? "__unknown__" : r.place;
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([key, count]) => ({
      key,
      label: key === "__unknown__" ? "未识别" : key,
      count,
    }))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label, "zh"));
});

/** 筛选后的可见行 */
const visibleRows = computed(() => {
  if (!placeFilter.value) return props.rows;
  if (placeFilter.value === "__unknown__") return props.rows.filter((r) => r.placeUnknown);
  return props.rows.filter((r) => r.place === placeFilter.value);
});

/** 行数变化时重置筛选（避免筛出空表却还挂着筛选态） */
watch(
  () => props.rows.length,
  () => {
    placeFilter.value = "";
  },
);

function togglePlace(key: string) {
  placeFilter.value = placeFilter.value === key ? "" : key;
}
</script>

<template>
  <div class="mt-wrap" :class="{ 'is-fill': fill }">
    <!-- 地点筛选 chip（可点读数；与页面其它 chip 同款语义） -->
    <div v-if="placeOptions.length > 1" class="mt-chips" role="group" aria-label="按地点筛选清单">
      <button
        class="mt-chip"
        :class="{ 'is-on': placeFilter === '' }"
        @click="placeFilter = ''"
      >
        <span class="mt-chip-label">全部</span>
        <span class="mt-chip-n">{{ rows.length }}</span>
      </button>
      <button
        v-for="o in placeOptions"
        :key="o.key"
        class="mt-chip"
        :class="{ 'is-on': placeFilter === o.key, 'is-unknown': o.key === '__unknown__' }"
        :title="o.key === '__unknown__' ? '没解析出地名的照片' : `只看「${o.label}」`"
        @click="togglePlace(o.key)"
      >
        <span class="mt-chip-label">{{ o.label }}</span>
        <span class="mt-chip-n">{{ o.count }}</span>
      </button>
    </div>

    <div class="mt-scroll" :style="fill ? undefined : { maxHeight: `${maxHeight}px` }">
      <table class="mt-table">
        <thead>
          <tr>
            <th scope="col" class="col-path">照片地址</th>
            <th scope="col" class="col-year">年份</th>
            <th scope="col" class="col-coord">经纬度</th>
            <th scope="col" class="col-place">地点</th>
            <th scope="col" class="col-target">待移动目录</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in visibleRows" :key="r.path">
            <td class="col-path" :title="r.path">{{ r.path }}</td>
            <td class="col-year" :class="{ 'is-fallback': r.yearUnknown }">
              {{ r.year }}
            </td>
            <td class="col-coord" :class="{ 'is-fallback': r.coord === '—' }">{{ r.coord }}</td>
            <td class="col-place" :class="{ 'is-fallback': r.placeUnknown }" :title="r.place">
              {{ r.place }}
            </td>
            <td class="col-target" :title="r.targetAbs">{{ r.targetRel }}</td>
          </tr>
        </tbody>
      </table>
      <p v-if="!visibleRows.length" class="mt-empty">
        {{ rows.length ? "当前筛选下没有照片" : "扫描完成后，这里会逐张列出识别结果与待移动目录" }}
      </p>
    </div>
  </div>
</template>

<style scoped>
.mt-wrap {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
/* 撑满档：表格自己吃剩余高度并成为唯一滚动区（表头 sticky 才有参照物） */
.mt-wrap.is-fill {
  flex: 1;
  min-height: 0;
}
.mt-wrap.is-fill .mt-scroll {
  flex: 1;
  min-height: 0;
}

/* ---- 地点筛选 chip ---- */
.mt-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.mt-chip {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--fg) 14%, transparent);
  background: transparent;
  color: var(--fg-2);
  font-size: 11.5px;
  cursor: pointer;
  transition: background var(--dur-2), border-color var(--dur-2), color var(--dur-2);
}
.mt-chip:hover {
  border-color: color-mix(in srgb, var(--fg) 30%, transparent);
  color: var(--fg);
}
.mt-chip.is-on {
  border-color: var(--color-primary);
  color: var(--color-primary-text);
  background: color-mix(in srgb, var(--color-primary) 14%, transparent);
}
.mt-chip.is-unknown {
  border-style: dashed;
}
.mt-chip-label {
  white-space: nowrap;
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mt-chip-n {
  font-variant-numeric: tabular-nums;
  opacity: 0.75;
  font-size: 11px;
}

/* ---- 表格 ---- */
.mt-scroll {
  overflow: auto;
  border: 1px solid var(--rule);
  border-radius: 10px;
}
.mt-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  table-layout: fixed;
}
.mt-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  text-align: left;
  font-weight: 400;
  font-size: 11px;
  color: var(--fg-2);
  padding: 7px 10px 5px;
  background: var(--surface, var(--hover));
  border-bottom: 1px solid var(--rule);
  white-space: nowrap;
}
.mt-table td {
  padding: 5px 10px;
  border-bottom: 1px solid color-mix(in srgb, var(--fg) 7%, transparent);
  color: var(--fg-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mt-table tbody tr:hover td {
  background: color-mix(in srgb, var(--fg) 5%, transparent);
  color: var(--fg);
}
/* 上千行（真实相册 4672 张）：视口外的行跳过布局与绘制。
   与本页照片卡片墙（JunkPanel / .ph-card）同款参数 —— 表格行高固定 32px。 */
.mt-table tbody tr {
  content-visibility: auto;
  contain-intrinsic-size: auto 32px;
}
/* 兜底值（未知年份 / 无地点 / 无 GPS）：虚线框 + 弱化，一眼看出是「没识别出来」 */
.mt-table td.is-fallback {
  color: var(--fg-2);
  opacity: 0.65;
  font-style: italic;
}

/* 列宽：地址最宽（长路径），其余窄 */
.col-path {
  width: 34%;
}
.col-year {
  width: 9%;
}
.col-coord {
  width: 20%;
}
.col-place {
  width: 17%;
}
.col-target {
  width: 20%;
}

.mt-empty {
  margin: 0;
  padding: 20px 12px;
  text-align: center;
  font-size: 12px;
  color: var(--fg-2);
  opacity: 0.7;
}
</style>
