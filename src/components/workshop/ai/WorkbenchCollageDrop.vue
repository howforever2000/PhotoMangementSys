<script setup lang="ts">
/**
 * 工作台 · 拼图格子投放层（FEAT-276）
 * ===================================================================
 * 工作台中间显示「拼图成品」时，盖一层与成品图**完全对齐**的透明格子投放区，
 * 让用户把底部胶片条里的照片直接拖到某一格，替换那一格的子图（其它格不动）。
 *
 * ## 对齐是怎么做到的
 * 中间那幅成品图（`WorkbenchCompare` 呈效模式）是 `object-fit:contain` 画在一整块
 * `.wbc-box` 里的 —— 也就是说图片本体是「按比例缩放后居中、四周留黑边」。所以投放层
 * 不能直接铺满 box，必须复刻同一套 contain 计算：按拼图版式的宽高比算出图片实际占据
 * 的矩形（`rect`），再把格子按**该矩形**的百分比摆进去。
 *
 * 这一层放在 `.wbc-box` 内部（父层通过具名插槽 `#overlay` 塞进去），于是它天然继承
 * box 的缩放/平移变换 —— 放大后格子照样贴住图片，不用另外同步。
 *
 * 纯展示 + 事件：几何由父层算好传进来，落格只把「第几格 + 照片」抛回去。
 */
import { onBeforeUnmount, onMounted, ref, watch } from "vue";

import {
  isDraggingPhoto,
  isDraggingPhotoPath,
  readDraggedPhoto,
  readDraggedPhotoPath,
} from "../../../utils/photoDrag";

const props = defineProps<{
  /** 每个拼图格子的归一化矩形（相对整张画布）与它在 doc.elements 里的下标 */
  cells: Array<{ index: number; x: number; y: number; w: number; h: number }>;
  /** 整张画布的宽高比（width / height），用来复刻 contain 留白 */
  aspect: number;
}>();

const emit = defineEmits<{
  drop: [payload: { cellIndex: number; path: string; trayIndex: number | null }];
}>();

const root = ref<HTMLElement | null>(null);
/** 图片本体在 box 内实际占据的矩形（px，相对 box 左上角） */
const rect = ref({ left: 0, top: 0, width: 0, height: 0 });

function layout(): void {
  const el = root.value;
  if (!el) return;
  const W = el.clientWidth;
  const H = el.clientHeight;
  if (!W || !H) return;
  const ar = props.aspect > 0 ? props.aspect : 1;
  let w = W;
  let h = H;
  if (W / H > ar) {
    // 容器比图片更宽：高度顶满，左右留黑
    h = H;
    w = H * ar;
  } else {
    w = W;
    h = W / ar;
  }
  rect.value = { left: (W - w) / 2, top: (H - h) / 2, width: w, height: h };
}

let ro: ResizeObserver | null = null;
onMounted(() => {
  layout();
  if (root.value) {
    ro = new ResizeObserver(layout);
    ro.observe(root.value);
  }
});
onBeforeUnmount(() => ro?.disconnect());
watch(() => props.aspect, layout);

const overIndex = ref(-1);

function accepts(e: DragEvent): boolean {
  return isDraggingPhotoPath(e) || isDraggingPhoto(e);
}

function onDragOver(e: DragEvent, index: number): void {
  if (!accepts(e)) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
  overIndex.value = index;
}

function onDragLeave(index: number): void {
  if (overIndex.value === index) overIndex.value = -1;
}

function onDrop(e: DragEvent, index: number): void {
  if (!accepts(e)) return;
  e.preventDefault();
  overIndex.value = -1;
  const path = readDraggedPhotoPath(e);
  if (path) {
    emit("drop", { cellIndex: index, path, trayIndex: null });
    return;
  }
  // 兜底：从工坊托盘拖过来的「下标口径」
  const trayIndex = readDraggedPhoto(e);
  emit("drop", { cellIndex: index, path: "", trayIndex });
}
</script>

<template>
  <div ref="root" class="wcd">
    <div
      class="wcd-canvas"
      :style="{
        left: `${rect.left}px`,
        top: `${rect.top}px`,
        width: `${rect.width}px`,
        height: `${rect.height}px`,
      }"
    >
      <div
        v-for="c in cells"
        :key="c.index"
        class="wcd-cell"
        :class="{ over: overIndex === c.index }"
        :style="{
          left: `${c.x * 100}%`,
          top: `${c.y * 100}%`,
          width: `${c.w * 100}%`,
          height: `${c.h * 100}%`,
        }"
        @dragover="onDragOver($event, c.index)"
        @dragleave="onDragLeave(c.index)"
        @drop="onDrop($event, c.index)"
      />

      <div v-if="overIndex >= 0" class="wcd-tip">松开替换这一格</div>
    </div>
  </div>
</template>

<style scoped>
.wcd {
  position: absolute;
  inset: 0;
  pointer-events: none;
}
.wcd-canvas {
  position: absolute;
}
.wcd-cell {
  position: absolute;
  pointer-events: auto;
  border-radius: 4px;
  transition:
    box-shadow 0.12s ease,
    background 0.12s ease;
}
.wcd-cell.over {
  box-shadow: inset 0 0 0 2px var(--c-accent);
  background: color-mix(in srgb, var(--c-accent) 16%, transparent);
}
.wcd-tip {
  position: absolute;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  padding: 4px 12px;
  border-radius: var(--r-pill, 999px);
  font-size: 11px;
  color: #fff;
  background: rgba(10, 9, 13, 0.72);
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.18);
  pointer-events: none;
  white-space: nowrap;
}
</style>
