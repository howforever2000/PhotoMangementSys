<script setup lang="ts">
/**
 * 扫描分组工具 · 最终文件夹树（FEAT-239）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 这个组件回答的问题
 * ──────────────────────────────────────────────────────────────────────────
 * 「点那个破坏性按钮之后，我的照片会被放进哪些文件夹？」——
 * 树按「年 → 地点」两级展开，每行带张数与完整路径。
 *
 * 树是从**清单行**推出来的（`utils/scanManifest.ts` 的 `buildFolderTree`），
 * 不是另算一遍 —— 这样「清单里写的待移动目录」与「树里画的文件夹」
 * 必然是同一套口径，不会出现两处打架。
 *
 * 兜底档（未知年份 / 无地点）用虚线框 + 弱化色标出：
 * 它们是「没识别出来」，不是「正常归档结果」，用户一眼能看出该补什么。
 */
import type { FolderTreeYear } from "../../utils/scanManifest";

defineProps<{
  /** 文件夹树（年 → 地点） */
  tree: FolderTreeYear[];
}>();
</script>

<template>
  <div v-if="tree.length" class="ft-tree">
    <div v-for="yr in tree" :key="yr.year" class="ft-yr" :class="{ 'is-fallback': yr.isUnknown }">
      <div class="ft-yr-head">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
             stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M3.5 7A2.5 2.5 0 0 1 6 4.5h3.1a2 2 0 0 1 1.6.8l1 1.4H18A2.5 2.5 0 0 1 20.5 9.2V17A2.5 2.5 0 0 1 18 19.5H6A2.5 2.5 0 0 1 3.5 17z" />
        </svg>
        <span class="ft-yr-name">{{ yr.year }}</span>
        <span class="ft-yr-path" :title="yr.path">{{ yr.path }}</span>
        <span class="ft-tag" :class="{ 'is-fallback': yr.isUnknown }">{{ yr.count }} 张</span>
      </div>
      <div v-for="pl in yr.places" :key="pl.place" class="ft-mo" :class="{ 'is-fallback': pl.isUnknown }">
        <span class="ft-mo-name" :title="pl.path">{{ pl.place }}</span>
        <span class="ft-mo-path" :title="pl.path">{{ pl.path }}</span>
        <span class="ft-mo-n">{{ pl.count }}</span>
      </div>
    </div>
  </div>
  <p v-else class="ft-empty">
    扫描完成后，这里会按「年份 / 地点」列出将要创建的两级文件夹与各文件夹张数。
  </p>
</template>

<style scoped>
/* ---- 年份档 ---- */
.ft-tree {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.ft-yr {
  border-radius: 10px;
  border: 1px solid var(--rule);
  background: var(--hover);
}
.ft-yr.is-fallback {
  border-style: dashed;
}
.ft-yr-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border-bottom: 1px solid var(--rule);
}
.ft-yr-head svg {
  width: 12px;
  height: 12px;
  flex: none;
  color: var(--fg-2);
}
.ft-yr.is-fallback .ft-yr-head svg {
  color: var(--c-danger);
}
.ft-yr-name {
  font-size: 12.5px;
  font-weight: 660;
  white-space: nowrap;
  color: var(--fg);
}
/* 年份文件夹的路径：等宽字体，因为它就是用户要照着建的路径 */
.ft-yr-path {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 9.5px;
  color: var(--fg-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  min-width: 0;
  flex: 1;
}
.ft-tag {
  flex: none;
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  color: var(--fg-2);
  white-space: nowrap;
}
.ft-tag.is-fallback {
  color: var(--c-danger);
}

/* ---- 地点行 ---- */
.ft-mo {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.3fr) 40px;
  align-items: center;
  gap: 8px;
  padding: 5px 10px;
  font-size: 11.5px;
  color: var(--fg-2);
}
.ft-mo + .ft-mo {
  border-top: 1px solid var(--rule);
}
.ft-mo.is-fallback .ft-mo-name {
  opacity: 0.65;
  font-style: italic;
}
.ft-mo-name {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
/* 地点文件夹的完整路径：等宽字体，用户要照着它建目录 */
.ft-mo-path {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 9.5px;
  color: var(--fg-2);
  opacity: 0.75;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.ft-mo-n {
  font-variant-numeric: tabular-nums;
  font-weight: 620;
  color: var(--fg);
  text-align: right;
}

.ft-empty {
  margin: 0;
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 24px 10px;
  font-size: 12px;
  line-height: 1.8;
  color: var(--fg-2);
}
</style>
