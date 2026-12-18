<script setup lang="ts">
/**
 * 加边框 · 画布（FEAT-256）
 *
 * 只做两件事：**把 FrameDoc 画出来**、**把鼠标拖拽翻译成布局改动**。
 * 它不持有文档（doc 由父组件持有并经 patch 事件改动），也不做作业提交 ——
 * 这样「同一份布局既能在编辑器里拖、又能原样交给 Python 出图」不会出现两份状态。
 *
 * 渲染口径必须与 `python/ai_studio/frame_render.py` 对齐：
 *   - 位置/尺寸 → 百分比（同一套 0~1 比例）；
 *   - 字号/描边 → 画布高度 × 比例（用 ResizeObserver 量出实际高度换算成 px，
 *     而不是用 cq 单位：容器查询单位在老 WebView2 上不可靠，
 *     量出来算 px 在任何运行时都是同一个结果）；
 *   - 照片 fit = CSS object-fit（contain / cover），圆角按短边百分比；
 *   - 描边画在**内侧**（出图用内缘描边，两者才一致）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import {
  applyTokens,
  aspectOf,
  canvasPixels,
  holeRects,
  snapPosition,
  type FrameDoc,
  type FrameElement,
  type FrameTokenMap,
  type HoleRect,
} from "../../utils/frameLayout";
import { isDraggingPhoto, readDraggedPhoto } from "../../utils/photoDrag";

const props = withDefaults(
  defineProps<{
    doc: FrameDoc;
    /** 当前选中元素 id（null = 未选） */
    selectedId?: string | null;
    /** 素材托盘里每张照片的可显示 URL（按 srcIndex 取） */
    photoUrls?: string[];
    /** 占位符取值（EXIF / 地点），用于预览文字 */
    tokens?: FrameTokenMap;
    /** 「跟随原图」比例时用的宽高比 */
    photoAspect?: number;
    /** 只读（出图结果预览用） */
    readonly?: boolean;
  }>(),
  { selectedId: null, photoUrls: () => [], tokens: () => ({}), photoAspect: 3 / 2, readonly: false },
);

const emit = defineEmits<{
  (e: "select", id: string | null): void;
  (e: "patch", id: string, patch: Partial<FrameElement>): void;
  /** 把托盘第 photoIndex 张拖到了某个图片元素上（FEAT-275 · 拼图/边框拖选） */
  (e: "photo-drop", elementId: string, photoIndex: number): void;
}>();

const canvasBox = ref<HTMLElement | null>(null);
const canvasW = ref(0);
const canvasH = ref(0);

/* ---------------- 尺寸测量 ---------------- */

let ro: ResizeObserver | null = null;

onMounted(() => {
  if (!canvasBox.value) return;
  ro = new ResizeObserver((entries) => {
    for (const en of entries) {
      canvasW.value = en.contentRect.width;
      canvasH.value = en.contentRect.height;
    }
  });
  ro.observe(canvasBox.value);
});
onBeforeUnmount(() => {
  ro?.disconnect();
  ro = null;
});

/** 画布宽高比：固定比例直接用；「跟随原图」用素材的宽高比 */
const aspect = computed(() => aspectOf(props.doc.ratio, props.photoAspect));

/** 状态行显示的成品像素尺寸（与 Python 完全同一算法） */
const outSize = computed(() =>
  canvasPixels({ ratio: props.doc.ratio, longEdge: props.doc.longEdge }, props.photoAspect),
);

/* ---------------- 元素样式 ---------------- */

const FONT_STACK: Record<string, string> = {
  sans: '"Microsoft YaHei", "PingFang SC", system-ui, sans-serif',
  serif: "SimSun, Songti SC, Georgia, serif",
  mono: 'Consolas, "SF Mono", ui-monospace, monospace',
};

function boxStyle(el: FrameElement): Record<string, string> {
  const base: Record<string, string> = {
    left: `${el.x * 100}%`,
    top: `${el.y * 100}%`,
    width: `${el.w * 100}%`,
    height: `${el.h * 100}%`,
    opacity: String(el.opacity ?? 1),
  };
  // 切图：本格是「画布切片」的窗口，需要裁掉溢出、按圆角裁边（与出图同口径）
  if (el.slice) {
    base.overflow = "hidden";
    base.borderRadius = `${(el.radius ?? 0) * Math.min(canvasW.value, canvasH.value)}px`;
  }
  // 磨砂玻璃：模糊后的图会溢出盒子，必须裁在框内（圆角也才能看上去）
  if ((el.blur ?? 0) > 0) {
    base.overflow = "hidden";
    base.borderRadius = `${(el.radius ?? 0) * Math.min(canvasW.value, canvasH.value)}px`;
  }
  return base;
}

/**
 * 切图切片的图片位置（FEAT-278）：整张照片按「画布尺寸 × cover」铺满，
 * 再按本格在画布中的位置反向平移，于是本格窗口露出的正是它对应的那一块。
 * 与后端 `split.py`（cover 到画布后按格子矩形裁剪）同一套几何。
 */
function sliceImgStyle(el: FrameElement): Record<string, string> {
  return {
    position: "absolute",
    left: `${-el.x * canvasW.value}px`,
    top: `${-el.y * canvasH.value}px`,
    width: `${canvasW.value}px`,
    height: `${canvasH.value}px`,
    objectFit: "cover",
    display: "block",
    pointerEvents: "none",
  };
}

function textStyle(el: FrameElement): Record<string, string> {
  const fontPx = Math.max(1, (el.fontSize ?? 0.024) * canvasH.value);
  return {
    fontSize: `${fontPx}px`,
    color: el.color ?? "#111111",
    fontWeight: el.weight === "bold" ? "700" : "400",
    fontFamily: FONT_STACK[el.font ?? "sans"],
    textAlign: el.align ?? "left",
    letterSpacing: `${(el.letterSpacing ?? 0) * fontPx}px`,
    lineHeight: String(el.lineHeight ?? 1.32),
    textTransform: el.uppercase ? "uppercase" : "none",
  };
}

function photoStyle(el: FrameElement): Record<string, string> {
  const radius = (el.radius ?? 0) * Math.min(canvasW.value, canvasH.value);
  const stroke = Math.max(0, (el.strokeWidth ?? 0) * canvasH.value);
  const shortSide = Math.min(el.w * canvasW.value, el.h * canvasH.value);
  const blurPx = Math.max(0, (el.blur ?? 0) * shortSide);
  const style: Record<string, string> = {
    objectFit: el.fit === "cover" ? "cover" : "contain",
    borderRadius: `${radius}px`,
    // 内缘描边：与 Pillow 的「画在框内」一致，避免预览里照片被挤小一圈
    boxShadow: stroke > 0 ? `inset 0 0 0 ${stroke}px ${el.strokeColor ?? "#111"}` : "none",
  };
  if (blurPx > 0) {
    // 磨砂玻璃底：模糊会把边缘像素化开，放大一点再被盒子裁掉，免得四周露透明边
    // （与 Pillow 侧「多留 margin 再裁」同一手法）
    style.filter = `blur(${blurPx}px)`;
    style.transform = "scale(1.12)";
  }
  return style;
}

function rectStyle(el: FrameElement): Record<string, string> {
  return { background: el.fill ?? "#111111" };
}

function lineStyle(el: FrameElement): Record<string, string> {
  return { background: el.color ?? "#111111" };
}

/**
 * 齿孔带：用 SVG 画（`viewBox` 就是孔带的像素盒子，因此 1:1 映射、不拉伸）。
 * 几何来自 `holeRects()`，与 Pillow 出图同源 —— 预览里数出几个孔，出图就是几个。
 */
const holesById = computed(() => {
  const map: Record<string, { w: number; h: number; holes: HoleRect[] }> = {};
  for (const el of props.doc.elements) {
    if (el.type !== "holes") continue;
    const bw = Math.max(1, el.w * canvasW.value);
    const bh = Math.max(1, el.h * canvasH.value);
    map[el.id] = { w: bw, h: bh, holes: holeRects(bw, bh) };
  }
  return map;
});

/** 文字预览：占位符按当前素材的 EXIF 填上（缺值保留 {token} 原文，便于发现打错） */
function previewText(el: FrameElement): string {
  return applyTokens(el.text ?? "", props.tokens);
}

function srcOf(el: FrameElement): string {
  return props.photoUrls[el.srcIndex ?? 0] ?? "";
}

function labelOf(el: FrameElement): string {
  if (el.type === "photo") return "图片";
  if (el.type === "text") return "文字";
  if (el.type === "rect") return "色块";
  if (el.type === "holes") return "齿孔";
  return "线条";
}

/* ---------------- 拖拽 ---------------- */

interface DragState {
  id: string;
  mode: "move" | "resize";
  startX: number;
  startY: number;
  origin: { x: number; y: number; w: number; h: number };
  moved: boolean;
}

const drag = ref<DragState | null>(null);
/** 拖拽悬停高亮的图片元素（FEAT-275：把托盘照片拖到画布上） */
const dragOverId = ref<string | null>(null);

function onPointerDown(e: PointerEvent, el: FrameElement, mode: "move" | "resize") {
  if (props.readonly) return;
  e.preventDefault();
  e.stopPropagation();
  emit("select", el.id);
  drag.value = {
    id: el.id,
    mode,
    startX: e.clientX,
    startY: e.clientY,
    origin: { x: el.x, y: el.y, w: el.w, h: el.h },
    moved: false,
  };
  window.addEventListener("pointermove", onPointerMove);
  window.addEventListener("pointerup", onPointerUp, { once: true });
}

/**
 * 指针位移 → 比例位移。
 *
 * 用**起点 + 累计位移**而不是「每次增量累加」：后者会因为浮点误差与
 * 每次 patch 往返（父组件 → 子组件 props）产生可见的漂移与抖动。
 */
function onPointerMove(e: PointerEvent) {
  const d = drag.value;
  if (!d || !canvasW.value || !canvasH.value) return;
  const dx = (e.clientX - d.startX) / canvasW.value;
  const dy = (e.clientY - d.startY) / canvasH.value;
  if (!d.moved && Math.abs(dx) + Math.abs(dy) < 0.002) return; // 抖动阈值：避免选中即产生微移
  d.moved = true;
  if (d.mode === "move") {
    emit("patch", d.id, {
      x: round(d.origin.x + dx),
      y: round(d.origin.y + dy),
    });
  } else {
    emit("patch", d.id, {
      w: round(Math.max(0.005, d.origin.w + dx)),
      h: round(Math.max(0.002, d.origin.h + dy)),
    });
  }
}

/** 松手时做一次吸附（拖拽过程中吸附会「粘住」手感发飘） */
function onPointerUp() {
  const d = drag.value;
  drag.value = null;
  window.removeEventListener("pointermove", onPointerMove);
  if (!d || !d.moved) return;
  const el = props.doc.elements.find((x) => x.id === d.id);
  if (!el) return;
  const snapped = snapPosition(el.x, el.y, el.w, el.h);
  if (snapped.x !== el.x || snapped.y !== el.y) {
    emit("patch", d.id, snapped);
  }
}

function round(v: number): number {
  return Math.round(v * 1000) / 1000;
}

/** 点空白处取消选中（点在画布上 = 没有元素被点中） */
function onCanvasClick() {
  if (!props.readonly) emit("select", null);
}

/* 素材拖选（FEAT-275 · 把托盘里的照片拖到画布上）：
   只有「图片」元素接收；落点由父组件按 elementId 决定放到哪一格 / 哪个框。 */
function onElDragOver(e: DragEvent, el: FrameElement) {
  if (props.readonly || el.type !== "photo" || !isDraggingPhoto(e)) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
  dragOverId.value = el.id;
}

function onElDragLeave(el: FrameElement) {
  if (dragOverId.value === el.id) dragOverId.value = null;
}

function onElDrop(e: DragEvent, el: FrameElement) {
  dragOverId.value = null;
  if (props.readonly || el.type !== "photo") return;
  const idx = readDraggedPhoto(e);
  if (idx == null) return;
  e.preventDefault();
  e.stopPropagation();
  emit("photo-drop", el.id, idx);
}

/* 组件卸载时若还在拖（例如切工具），必须摘掉全局监听 */
watch(
  () => props.readonly,
  () => {
    if (props.readonly) onPointerUp();
  },
);
onBeforeUnmount(() => {
  window.removeEventListener("pointermove", onPointerMove);
});

defineExpose({ outSize });
</script>

<template>
  <div class="fr-stage">
    <div
      ref="canvasBox"
      class="fr-canvas"
      :class="{ readonly }"
      :style="{
        aspectRatio: String(aspect),
        background: doc.bg,
        // 宽度同时受容器宽与「高度 ≤ 62vh」约束：用 min() 把高度上限换算回宽度，
        // 这样 aspect-ratio 不会因为 max-height 截断而失真（超出容器时不靠裁切）。
        width: `min(100%, calc(62vh * ${aspect}))`,
      }"
      @click.self="onCanvasClick"
    >
      <div
        v-for="el in doc.elements"
        :key="el.id"
        class="fr-el"
        :class="{ on: el.id === selectedId, [el.type]: true, drop: dragOverId === el.id }"
        :style="boxStyle(el)"
        @pointerdown="onPointerDown($event, el, 'move')"
        @dragover="onElDragOver($event, el)"
        @dragleave="onElDragLeave(el)"
        @drop="onElDrop($event, el)"
      >
        <img
          v-if="el.type === 'photo' && el.slice && srcOf(el)"
          class="fr-el-slice-img"
          :src="srcOf(el)"
          :style="sliceImgStyle(el)"
          alt=""
          draggable="false"
        />
        <img
          v-else-if="el.type === 'photo' && srcOf(el)"
          class="fr-el-img"
          :src="srcOf(el)"
          :style="photoStyle(el)"
          alt=""
          draggable="false"
        />
        <div
          v-if="el.type === 'photo' && srcOf(el) && (el.veil ?? 0) > 0"
          class="fr-el-veil"
          :style="{ background: `rgba(255,255,255,${el.veil})` }"
        ></div>
        <div v-else-if="el.type === 'photo'" class="fr-el-missing">图片 #{{ (el.srcIndex ?? 0) + 1 }}</div>

        <div v-else-if="el.type === 'text'" class="fr-el-text" :style="textStyle(el)">
          {{ previewText(el) }}
        </div>

        <div v-else-if="el.type === 'rect'" class="fr-el-fill" :style="rectStyle(el)"></div>
        <svg
          v-else-if="el.type === 'holes' && holesById[el.id]"
          class="fr-el-fill fr-el-holes"
          :viewBox="`0 0 ${holesById[el.id].w} ${holesById[el.id].h}`"
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          <rect
            v-for="(h, i) in holesById[el.id].holes"
            :key="i"
            :x="h.x"
            :y="h.y"
            :width="h.w"
            :height="h.h"
            :rx="h.r"
            :fill="el.fill ?? '#e8e8e8'"
          />
        </svg>
        <div v-else class="fr-el-fill" :style="lineStyle(el)"></div>

        <!-- 选中标记 + 右下角缩放手柄（只给出可操作提示，真正的位移由全局指针事件算） -->
        <template v-if="!readonly && el.id === selectedId">
          <span class="fr-tag">{{ labelOf(el) }}</span>
          <span class="fr-handle" @pointerdown.stop="onPointerDown($event, el, 'resize')"></span>
        </template>
      </div>
    </div>

    <p class="fr-stage-meta">
      成品 {{ outSize.width }} × {{ outSize.height }} px · 画布
      {{ Math.round(canvasW) }} × {{ Math.round(canvasH) }} px
      <span v-if="!readonly">· 拖动移动，右下角小方块缩放，方向键微调</span>
    </p>
  </div>
</template>

<style scoped>
.fr-stage {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

/* 舞台：深色衬底，让白边画布有边界感（浅色主题下也有边界） */
.fr-stage {
  padding: 14px;
  border-radius: var(--r-ui);
  border: 1px solid var(--c-rule);
  background: color-mix(in srgb, var(--fg) 6%, transparent);
}

.fr-canvas {
  position: relative;
  margin-inline: auto;
  overflow: hidden;
  box-shadow: 0 8px 26px rgba(0, 0, 0, 0.18);
  outline: 1px solid rgba(0, 0, 0, 0.12);
  user-select: none;
  touch-action: none;
}
.fr-canvas.readonly {
  cursor: default;
}

.fr-el {
  position: absolute;
  cursor: move;
}
.fr-canvas.readonly .fr-el {
  cursor: default;
}
.fr-el.on {
  outline: 1.5px solid #4c8dff;
  outline-offset: 1px;
}
/* 拖着托盘照片悬停在某个图片元素上：虚线框提示「松手就换成这一张」 */
.fr-el.drop {
  outline: 2px dashed var(--c-accent, #4c8dff);
  outline-offset: -2px;
}

.fr-el-img,
.fr-el-missing {
  width: 100%;
  height: 100%;
  display: block;
  pointer-events: none;
}
.fr-el-missing {
  display: grid;
  place-items: center;
  font-size: 11px;
  color: #8a94a6;
  background: repeating-linear-gradient(
    45deg,
    rgba(127, 127, 127, 0.12) 0 6px,
    rgba(127, 127, 127, 0.05) 6px 12px
  );
}

.fr-el-text {
  width: 100%;
  min-height: 100%;
  white-space: pre-wrap;
  word-break: break-word;
  pointer-events: none;
}

.fr-el-fill {
  width: 100%;
  height: 100%;
  pointer-events: none;
}
/* 磨砂玻璃的白色蒙层：盖在图片上、不挡拖拽 */
.fr-el-veil {
  position: absolute;
  inset: 0;
  pointer-events: none;
}
/* 齿孔带：SVG 自己管填充，不设 background（否则孔与底色糊成一片） */
.fr-el-holes {
  display: block;
  overflow: visible;
}

/* 选中标签：贴在元素左上，不遮住内容本身的可视判断 */
.fr-tag {
  position: absolute;
  left: 0;
  top: 0;
  transform: translateY(-100%);
  padding: 1px 5px;
  font-size: 10px;
  line-height: 1.5;
  color: #fff;
  background: #4c8dff;
  border-radius: 4px 4px 4px 0;
  pointer-events: none;
}
.fr-handle {
  position: absolute;
  right: -5px;
  bottom: -5px;
  width: 10px;
  height: 10px;
  border: 1.5px solid #fff;
  border-radius: 2px;
  background: #4c8dff;
  cursor: nwse-resize;
}
.fr-stage-meta {
  margin: 0;
  font-size: 10.5px;
  color: var(--fg-3, var(--fg-2));
  text-align: center;
  font-variant-numeric: tabular-nums;
}
</style>
