<script setup lang="ts">
/**
 * 工作台 · 景深虚化对焦框（模拟相机 AF 框）
 * ===================================================================
 * 景深虚化只保留「模拟光圈」一根滑条：对焦位置改用画面上的绿色对焦框表达 ——
 * 框在哪里，哪里就是焦平面（框里的内容最清晰），跟相机取景器里的对焦框一个意思。
 *
 * ## 数据流（单一真相源 = 步骤参数 `focus`）
 *   - 拖动/方向键移动框 → 取框中心处的相对深度（`ai_depth_map` 粗网格）→ 换算成
 *     `focus` 参数 emit 给父级（父级写回链条参数，与拖滑条同一条链路）；
 *   - 参数被外部改动（复位 / 记忆恢复 / 换图）→ 在深度网格里找深度最接近该对焦
 *     距离的位置，把框摆回去（`nearestPoint`，优先靠近当前位置，不会跳半屏）。
 *     自己 emit 引起的回声用 `lastEmit` 抑制，否则框会在拖完的一瞬间被「弹」走。
 *
 * ## 坐标
 *   - 这一层放在 `WorkbenchCompare` 的 `#overlay` 插槽（`.wbc-box` 内），天然继承
 *     缩放/平移变换；指针 → 布局像素用 `getBoundingClientRect()` 的宽高比换算，
 *     放大后框与指针仍对齐；
 *   - 图片是 `object-fit: contain`，四周可能有黑边：按 `containRect` 算出图片
 *     实际占据的矩形，框只在图片内移动。
 *
 * BUG-2026-1222-006：并排对比时宿主把本组件定位在右栏（效果图）上，原图栏
 * 不渲染任何框 —— 原图就是原图；框（含拖动）只属于效果图。曾经做过的「原图
 * 侧交互框 + 效果图侧只读镜像框」方案已删：镜像框没有事件处理却继承
 * pointer-events:auto，用户在效果图上拖到的是「死」框。
 *
 * 纯展示 + 事件：不改 props、不碰 store、不发预览请求（参数写回由页面负责）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { invoke } from "@tauri-apps/api/core";

import {
  containRect,
  focusFromNear,
  gridUsable,
  nearAt,
  nearestPoint,
  type DepthGrid,
  type Point,
} from "../../../utils/bokehFocus";

const props = withDefaults(
  defineProps<{
    /** 当前照片路径（取深度网格用；空 = 不加载，框仍可显示） */
    photoPath?: string;
    /** 当前照片宽高比 w/h（与对比框同一口径） */
    aspect?: number;
    /** 该步当前的对焦参数（0 = 最近，100 = 最远） */
    focus?: number;
    disabled?: boolean;
  }>(),
  { photoPath: "", aspect: 1.5, focus: 30, disabled: false },
);

const emit = defineEmits<{
  /** 对焦框位置换算出的 `focus` 参数（0..100 整数） */
  focus: [value: number];
}>();

function clamp01(v: number): number {
  return v < 0 ? 0 : v > 1 ? 1 : v;
}

/** 框中心的归一化坐标（相对图片本体，0..1）；初值取画面中心稍偏上（常见主体位置） */
const pos = ref<Point>({ x: 0.5, y: 0.45 });

/* ---------------- 深度网格（按路径缓存，最多 8 条；失败也记，避免反复请求） ---------------- */
const GRID_CACHE_MAX = 8;
const gridCache = new Map<string, DepthGrid | null>();
const grid = ref<DepthGrid | null>(null);
const gridState = ref<"idle" | "loading" | "ready" | "failed">("idle");

/** 自己 emit 出去的值：focus 回传到 props 时据此跳过「反推位置」，避免拖完弹走 */
let lastEmit = NaN;
/** 深度还没回来时用户已经拖过框：网格就绪后按框的位置定对焦，而不是把框摆回旧值 */
let pendingFromPos = false;

function applyGrid(g: DepthGrid | null): void {
  grid.value = g;
  gridState.value = g ? "ready" : "failed";
  if (!g) return;
  if (pendingFromPos) {
    pendingFromPos = false;
    emitFocusAt(pos.value);
    return;
  }
  pos.value = nearestPoint(g, props.focus, pos.value);
}

async function loadGrid(path: string): Promise<void> {
  if (!path) {
    grid.value = null;
    gridState.value = "idle";
    return;
  }
  if (gridCache.has(path)) {
    applyGrid(gridCache.get(path) ?? null);
    return;
  }
  gridState.value = "loading";
  try {
    const r = await invoke<DepthGrid>("ai_depth_map", { path, maxEdge: 1024 });
    if (!gridUsable(r)) throw new Error("深度网格数据不合法");
    gridCache.set(path, r);
    if (gridCache.size > GRID_CACHE_MAX) {
      const oldest = gridCache.keys().next().value;
      if (oldest !== undefined) gridCache.delete(oldest);
    }
    if (path === props.photoPath) applyGrid(r);
  } catch {
    // 模型未就绪 / 非 Tauri 环境：记住失败，框退化为纯位置指示（不写参数）
    gridCache.set(path, null);
    if (path === props.photoPath) applyGrid(null);
  }
}

watch(
  () => props.photoPath,
  (path) => {
    pendingFromPos = false;
    void loadGrid(path);
  },
  { immediate: true },
);

watch(
  () => props.focus,
  (f) => {
    if (f === lastEmit) return; // 自己刚 emit 的回声
    lastEmit = NaN;
    if (gridUsable(grid.value)) pos.value = nearestPoint(grid.value, f, pos.value);
  },
);

/* ---------------- 容器尺寸 / 图片矩形 ---------------- */
const root = ref<HTMLElement | null>(null);
const size = ref({ w: 0, h: 0 });
const rect = computed(() => containRect(size.value.w, size.value.h, props.aspect));

/** 框边长：随画面大小缩放，限制在 40~96px */
const frameSide = computed(() => {
  const m = Math.min(rect.value.width, rect.value.height);
  return Math.max(40, Math.min(96, Math.round(m * 0.2)));
});

const frameStyle = computed<Record<string, string>>(() => ({
  left: `${rect.value.left + pos.value.x * rect.value.width}px`,
  top: `${rect.value.top + pos.value.y * rect.value.height}px`,
  width: `${frameSide.value}px`,
  height: `${frameSide.value}px`,
  // 分割线与把手是 z-index:2 的兄弟层：对焦框压在其上，否则框穿过白线时被线盖住半边
  "z-index": "4",
}));

let ro: ResizeObserver | null = null;
function measure(): void {
  const el = root.value;
  if (!el) return;
  size.value = { w: el.clientWidth, h: el.clientHeight };
}
onMounted(() => {
  measure();
  if (root.value) {
    ro = new ResizeObserver(measure);
    ro.observe(root.value);
  }
});
onBeforeUnmount(() => ro?.disconnect());

/* ---------------- 框的位置 ---------------- */
function emitFocusAt(p: Point): void {
  if (!gridUsable(grid.value)) {
    pendingFromPos = true;
    return;
  }
  const f = focusFromNear(nearAt(grid.value, p));
  lastEmit = f;
  emit("focus", f);
}

function moveTo(p: Point): void {
  pos.value = { x: clamp01(p.x), y: clamp01(p.y) };
  emitFocusAt(pos.value);
}

/** 指针 → 框中心的归一化坐标（按变换后的 bounding rect 换算，缩放后仍对齐） */
function pointFromEvent(e: PointerEvent): Point | null {
  const el = root.value;
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const c = rect.value;
  if (!r.width || !r.height || !size.value.w || !size.value.h || !c.width || !c.height) return null;
  const px = ((e.clientX - r.left) / r.width) * size.value.w;
  const py = ((e.clientY - r.top) / r.height) * size.value.h;
  return { x: (px - c.left) / c.width, y: (py - c.top) / c.height };
}

/* ---------------- 拖动（保持抓取点相对框心的偏移，不跳位） ---------------- */
let dragId: number | null = null;
let grab = { dx: 0, dy: 0 };

function onDown(e: PointerEvent): void {
  if (props.disabled || e.button !== 0) return;
  // 不让对比框把这次拖拽当成「拉分割线」
  e.stopPropagation();
  e.preventDefault();
  const p = pointFromEvent(e);
  if (!p) return;
  grab = { dx: pos.value.x - p.x, dy: pos.value.y - p.y };
  dragId = e.pointerId;
  (e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId);
  (e.currentTarget as HTMLElement).focus?.({ preventScroll: true });
}

function onMove(e: PointerEvent): void {
  if (dragId !== e.pointerId) return;
  e.stopPropagation();
  const p = pointFromEvent(e);
  if (!p) return;
  moveTo({ x: p.x + grab.dx, y: p.y + grab.dy });
}

function onUp(e: PointerEvent): void {
  if (dragId !== e.pointerId) return;
  e.stopPropagation();
  dragId = null;
  (e.currentTarget as HTMLElement).releasePointerCapture?.(e.pointerId);
}

/** 键盘替代路径：方向键移动对焦框（Shift 加速） */
function onKey(e: KeyboardEvent): void {
  if (props.disabled) return;
  const step = e.shiftKey ? 0.1 : 0.02;
  let dx = 0;
  let dy = 0;
  if (e.key === "ArrowLeft") dx = -step;
  else if (e.key === "ArrowRight") dx = step;
  else if (e.key === "ArrowUp") dy = -step;
  else if (e.key === "ArrowDown") dy = step;
  else return;
  e.preventDefault();
  e.stopPropagation();
  moveTo({ x: pos.value.x + dx, y: pos.value.y + dy });
}
</script>

<template>
  <div ref="root" class="bfr">
    <div
      class="bfr-box"
      :class="{ disabled, offline: gridState === 'failed' }"
      :style="frameStyle"
      role="slider"
      tabindex="0"
      aria-label="对焦点：拖动或在画面上移动，框里的内容最清晰"
      :aria-valuemin="0"
      :aria-valuemax="100"
      :aria-valuenow="focus"
      :aria-valuetext="`对焦 ${focus}%（0 最近，100 最远）`"
      :title="
        gridState === 'failed'
          ? '深度模型未就绪：暂时只能移动对焦框，无法按画面计算对焦深度'
          : '拖动绿色对焦框选择对焦位置（框里最清晰）；方向键可微调'
      "
      @pointerdown="onDown"
      @pointermove="onMove"
      @pointerup="onUp"
      @pointercancel="onUp"
      @keydown="onKey"
    >
      <span class="bfr-corner tl" aria-hidden="true"></span>
      <span class="bfr-corner tr" aria-hidden="true"></span>
      <span class="bfr-corner bl" aria-hidden="true"></span>
      <span class="bfr-corner br" aria-hidden="true"></span>
      <span class="bfr-dot" aria-hidden="true"></span>
      <span class="bfr-tag" aria-hidden="true">AF</span>
    </div>

    <span v-if="gridState === 'failed'" class="bfr-offline">深度模型未就绪，暂无法按画面定位对焦点</span>
  </div>
</template>

<style scoped>
.bfr {
  position: absolute;
  inset: 0;
  /* 只有对焦框本身接收指针：点画面其它位置仍然是拖对比线 / 平移 */
  pointer-events: none;
  z-index: 3;
}

/* 模拟相机对焦框：细边 + 四角加粗 L 形 + 中心点，绿色 */
.bfr-box {
  position: absolute;
  transform: translate(-50%, -50%);
  box-sizing: border-box;
  border: 1px solid rgba(70, 226, 140, 0.85);
  border-radius: 3px;
  background: rgba(70, 226, 140, 0.06);
  box-shadow:
    0 0 0 1px rgba(0, 0, 0, 0.35),
    0 0 14px rgba(60, 220, 130, 0.4);
  cursor: grab;
  pointer-events: auto;
  touch-action: none;
  outline: none;
}
.bfr-box:active {
  cursor: grabbing;
}
.bfr-box:focus-visible {
  box-shadow:
    0 0 0 1px rgba(0, 0, 0, 0.35),
    0 0 0 3px rgba(70, 226, 140, 0.55),
    0 0 14px rgba(60, 220, 130, 0.4);
}
.bfr-box.disabled {
  opacity: 0.55;
  cursor: default;
}
.bfr-box.offline {
  border-style: dashed;
  box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.35);
}

.bfr-corner {
  position: absolute;
  width: 12px;
  height: 12px;
  border: 0 solid #46e28c;
  filter: drop-shadow(0 0 1px rgba(0, 0, 0, 0.6));
}
.bfr-corner.tl {
  left: -1px;
  top: -1px;
  border-left-width: 3px;
  border-top-width: 3px;
  border-top-left-radius: 3px;
}
.bfr-corner.tr {
  right: -1px;
  top: -1px;
  border-right-width: 3px;
  border-top-width: 3px;
  border-top-right-radius: 3px;
}
.bfr-corner.bl {
  left: -1px;
  bottom: -1px;
  border-left-width: 3px;
  border-bottom-width: 3px;
  border-bottom-left-radius: 3px;
}
.bfr-corner.br {
  right: -1px;
  bottom: -1px;
  border-right-width: 3px;
  border-bottom-width: 3px;
  border-bottom-right-radius: 3px;
}

.bfr-dot {
  position: absolute;
  left: 50%;
  top: 50%;
  width: 6px;
  height: 6px;
  margin: -3px 0 0 -3px;
  border-radius: 50%;
  background: #46e28c;
  box-shadow: 0 0 0 1.5px rgba(0, 0, 0, 0.5);
}

.bfr-tag {
  position: absolute;
  left: 4px;
  top: 3px;
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.04em;
  line-height: 1;
  color: #46e28c;
  text-shadow: 0 1px 2px rgba(0, 0, 0, 0.7);
  user-select: none;
}

.bfr-offline {
  position: absolute;
  left: 50%;
  bottom: 10px;
  transform: translateX(-50%);
  padding: 3px 9px;
  border-radius: 999px;
  background: rgba(8, 7, 13, 0.78);
  color: #f0c674;
  font-size: 11px;
  white-space: nowrap;
}
</style>
