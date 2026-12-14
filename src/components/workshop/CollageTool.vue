<script setup lang="ts">
/**
 * 拼图工具（FEAT-264）
 *
 * ## 这一层只做三件事
 *
 *   1. 选模板 / 调间距圆角底色 / 换格顺序
 *   2. 由这些选项生成一份 `FrameDoc`（`buildCollageDoc`，纯函数、可单测）
 *   3. 交给**已有的**画布组件预览、**已有的** frame 工作流出图
 *
 * 渲染与会话（本地缓存、EXIF 占位符、拖拽、出图计划）都不在这里重写 ——
 * 拼图与加边框共用同一套画布与渲染器，才不会出现两套几何漂移。
 *
 * ## 为什么「张数」是驱动的起点
 *
 * 用户拖进 3 张照片时最想做的是立刻看到一张成品，而不是先去下拉里挑模板。
 * 所以模板会按张数自动选（`templateForCount`），用户改过之后才固定下来。
 */
import { computed, ref, watch } from "vue";

import FrameCanvas from "./FrameCanvas.vue";
import OutputDirField from "./ai/OutputDirField.vue";
import AiResultPanel from "./ai/AiResultPanel.vue";
import { useToolJob } from "../../composables/useToolJob";
import { useNotify } from "../../composables/useNotify";
import { useWorkshopUiStore } from "../../stores/workshopUi";
import { resolvePhotoSrc } from "../../utils/photoSrc";
import { RATIO_OPTIONS, LONG_EDGE_OPTIONS, canvasPixels } from "../../utils/frameLayout";
import {
  COLLAGE_DEFAULTS,
  COLLAGE_TEMPLATES,
  buildCollageDoc,
  slotCount,
  swapSlots,
  templateById,
  templateForCount,
  type CollageRatio,
} from "../../utils/collageLayout";

const props = defineProps<{
  paths: string[];
  /** 托盘里选中的素材下标（FEAT-275，默认第 1 张） */
  activePhoto?: number;
  /** 每次点选自增，保证「点的还是同一张」也能重新应用一次 */
  pickTick?: number;
}>();
const notify = useNotify();
const ui = useWorkshopUiStore();

const STORAGE_KEY = "pm-collage-v1";

interface Persisted {
  mode: "collage" | "split";
  templateId: string;
  ratio: CollageRatio;
  gap: number;
  radius: number;
  bg: string;
  longEdge: number;
  cover: boolean;
}

function loadSaved(): Partial<Persisted> {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) return JSON.parse(raw) as Partial<Persisted>;
  } catch {
    /* 读坏了就回到默认：缓存是增强，不该挡住使用 */
  }
  return {};
}

const saved = loadSaved();

/* ---------------- 选项 ---------------- */

/** 用户是否手动选过模板（选过就不再跟着张数自动换） */
const templatePicked = ref(!!saved.templateId);
const initialTemplate =
  (saved.templateId && templateById(saved.templateId)) || templateForCount(props.paths.length || 4);
const templateId = ref(initialTemplate.id);
const ratio = ref<CollageRatio>(saved.ratio ?? COLLAGE_DEFAULTS.ratio);
const gap = ref<number>(saved.gap ?? COLLAGE_DEFAULTS.gap);
const radius = ref<number>(saved.radius ?? COLLAGE_DEFAULTS.radius);
const bg = ref<string>(saved.bg ?? COLLAGE_DEFAULTS.bg);
const longEdge = ref<number>(saved.longEdge ?? COLLAGE_DEFAULTS.longEdge);
const cover = ref<boolean>(saved.cover ?? COLLAGE_DEFAULTS.cover);

/** 「拼图 / 切图」模式（FEAT-278：切图并入拼图，同一套面板与渲染器） */
const mode = ref<"collage" | "split">(saved.mode === "split" ? "split" : "collage");
/** 切图模式下要切的那一张（托盘下标，默认第 1 张） */
const splitSel = ref(0);

/** 格子顺序：第 i 格放托盘里的第 order[i] 张（初始就是自然顺序） */
const order = ref<number[]>([]);
/** 当前聚焦的格子（FEAT-275）：点素材托盘时把该照片落进这一格，之后自动移到下一格 */
const focusSlot = ref(0);

const template = computed(() => templateById(templateId.value) ?? templateForCount(4));
const slots = computed(() => slotCount(template.value));

const doc = computed(() =>
  buildCollageDoc(template.value, {
    ratio: ratio.value,
    gap: gap.value,
    radius: radius.value,
    bg: bg.value,
    longEdge: longEdge.value,
    cover: cover.value,
    order: order.value,
  }),
);

const size = computed(() => canvasPixels({ ratio: doc.value.ratio, longEdge: doc.value.longEdge }));

/**
 * 切图版式（FEAT-278）：同一张照片铺满画布，每格标记 `slice` —— 预览里每格露出
 * 本格对应的切片（拼起来就是原图）。出片不在这里，交给 `split` 工作流按同一套
 * 格子几何逐块裁剪，保证「预览 = 出片」。
 */
const splitDoc = computed(() => {
  const base = buildCollageDoc(template.value, {
    ratio: ratio.value,
    gap: gap.value,
    radius: radius.value,
    bg: bg.value,
    longEdge: longEdge.value,
    cover: true,
    order: new Array(slots.value).fill(0),
  });
  return { ...base, elements: base.elements.map((el) => ({ ...el, slice: true })) };
});

const ratioOptions = RATIO_OPTIONS.filter((o) => o.value !== "photo");

/** 托盘张数与格子数的落差提示（少了会空着、多了放不下） */
const fitNote = computed(() => {
  const n = props.paths.length;
  const need = slots.value;
  if (!n) return `这个模板要 ${need} 张照片`;
  if (n < need) return `模板有 ${need} 格，当前 ${n} 张：空着的格子留底色`;
  if (n > need) return `模板有 ${need} 格，当前 ${n} 张：多出的照片不进这张成品`;
  return `${need} 张正好铺满`;
});

/* ---------------- 顺序 / 素材 ---------------- */

function syncOrder() {
  // 保持已有对调结果，只补齐/裁掉长度（换模板时长度会变）
  const next: number[] = [];
  for (let i = 0; i < slots.value; i += 1) {
    const v = order.value[i];
    next.push(v != null && v < props.paths.length ? v : i);
  }
  order.value = next;
}

watch(slots, syncOrder, { immediate: true });
watch(
  () => props.paths.length,
  (n) => {
    // 切图是单图作业，张数变化不参与模板自动选择
    if (mode.value !== "collage") return;
    // 用户没手动选过模板时，张数一变就换到最合适的模板（丢进 3 张立刻看到 3 格的版式）
    if (!templatePicked.value) {
      const picked = templateForCount(n || 4);
      if (picked.id !== templateId.value) templateId.value = picked.id;
    }
    syncOrder();
  },
);

/** 格子缩略图（用工具栏里的缩略图地址，失败就空着） */
const thumbs = ref<string[]>([]);
watch(
  () => props.paths,
  async (paths) => {
    thumbs.value = await Promise.all(
      paths.map((p) => resolvePhotoSrc(p).catch(() => "")),
    );
  },
  { immediate: true },
);

/** 切图模式要切的那一张的缩略图（跟随用户选择，越界回落第一张） */
const splitThumb = computed(() => thumbs.value[splitSel.value] ?? thumbs.value[0] ?? "");
/** 切图画布只认这一张（元素 srcIndex=0 指到它） */
const splitUrls = computed(() => (splitThumb.value ? [splitThumb.value] : []));

/** 实际提交给作业的照片：拼图=整个托盘，切图=选中的那一张 */
const jobPaths = computed(() => {
  if (mode.value === "split") {
    const p = props.paths[splitSel.value] ?? props.paths[0];
    return p ? [p] : [];
  }
  return props.paths;
});

/** 画布直接按版式显示：元素的 srcIndex 就是「托盘里的第几张」，与出图完全同源 */

function move(slot: number, delta: number) {
  order.value = swapSlots(order.value, slot, slot + delta);
}

function slotPhoto(slot: number): string {
  const idx = order.value[slot] ?? slot;
  return thumbs.value[idx] ?? "";
}

function slotName(slot: number): string {
  const idx = order.value[slot] ?? slot;
  const p = props.paths[idx];
  if (!p) return "（空）";
  const i = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
  return i >= 0 ? p.slice(i + 1) : p;
}

/**
 * 把托盘照片拖到画布某一格（FEAT-275）：只替换这一格，其它格不动。
 * `doc.elements` 与格子一一对应（buildCollageDoc 按格子顺序生成），元素下标即格号。
 */
function onPhotoDrop(elementId: string, photoIndex: number): void {
  const slot = doc.value.elements.findIndex((el) => el.id === elementId);
  if (slot < 0) return;
  const max = Math.max(0, props.paths.length - 1);
  const next = order.value.slice();
  next[slot] = Math.min(photoIndex, max);
  order.value = next;
  focusSlot.value = slots.value ? Math.min(slot + 1, slots.value - 1) : 0;
}

/**
 * 托盘点选（FEAT-275）：点第 k 张素材 → 放进「当前聚焦格」，再把焦点移到下一格，
 * 连点几张就按顺序铺进去；画布立即更新。只是预览口径，不改出片规则。
 */
watch(
  [() => props.activePhoto, () => props.pickTick],
  () => {
    const idx = props.activePhoto;
    if (typeof idx !== "number" || idx < 0 || !props.paths[idx]) return;
    // 切图：托盘点哪张就切哪张（与「切哪一张」缩略图同口径）
    if (mode.value === "split") {
      splitSel.value = idx;
      return;
    }
    const n = slots.value;
    if (!n) return;
    const slot = Math.min(focusSlot.value, n - 1);
    const next = order.value.slice();
    next[slot] = idx;
    order.value = next;
    focusSlot.value = (slot + 1) % n;
  },
);
// 素材变了：切图选择夹回合法范围
watch(
  () => props.paths.length,
  (n) => {
    if (splitSel.value >= n) splitSel.value = 0;
  },
);
// 换模板（格数变化）后聚焦格可能越界，夹回合法范围
watch(slots, (n) => {
  if (focusSlot.value >= n) focusSlot.value = 0;
});

// 进入切图模式时，保证至少是能切的网格（单格模板退化成「原图复制」，没有意义）
watch(mode, (m) => {
  if (m !== "split") return;
  if (slots.value >= 2) return;
  const grid = COLLAGE_TEMPLATES.find((t) => t.rows * t.cols >= 2);
  if (grid) {
    templateId.value = grid.id;
    templatePicked.value = true;
  }
});

/* ---------------- 缓存与工作台联动 ---------------- */

watch(
  [mode, templateId, ratio, gap, radius, bg, longEdge, cover],
  () => {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          mode: mode.value,
          templateId: templateId.value,
          ratio: ratio.value,
          gap: gap.value,
          radius: radius.value,
          bg: bg.value,
          longEdge: longEdge.value,
          cover: cover.value,
        } satisfies Persisted),
      );
    } catch {
      /* 配额满 / 隐私模式：放弃缓存，不打断使用 */
    }
  },
  { deep: false },
);

// 版式副本同步到 store：页头「在创意组合中打开」拿不到子组件的局部 ref。
// 第二参标记来源工具（FEAT-274）：拼图版式回程写回链条里的 collage 步。
// 切图与拼图共用同一条「版式」通道（FEAT-278）：切图版式也写回链条 —— 工作台里
// 那一步才会跟着画布走；预览/出片都按元素上的 `slice` 逐格裁切，与单步工具同口径。
watch(
  [doc, splitDoc, mode],
  () => {
    const d = mode.value === "split" ? splitDoc.value : doc.value;
    ui.setFrameDraft(JSON.stringify(d), "collage");
  },
  { immediate: true },
);

/* ---------------- 作业 ---------------- */

const { outputDir, job, busy, canRun, run, cancel, onDir } = useToolJob({
  tool: () => (mode.value === "split" ? "split" : "collage"),
  paths: jobPaths,
  options: () => (mode.value === "split" ? { layout: splitDoc.value } : { layout: doc.value }),
});

function start() {
  if (mode.value === "split") {
    if (!jobPaths.value.length) {
      notify.warning("还没有素材", "先从素材托盘里选一张要切的照片");
      return;
    }
  } else if (!props.paths.length) {
    notify.warning("还没有素材", "先把要拼的照片放进左下角的素材托盘");
    return;
  }
  run();
}

async function onCancel() {
  await cancel();
}
</script>

<template>
  <section class="ai-tool cg-tool">
    <!-- 拼图 / 切图：同一套面板与渲染器，切图只是「一张照片按格子切开」 -->
    <div class="cg-mode" role="group" aria-label="拼图或切图">
      <button
        type="button"
        class="cg-mode-btn"
        :class="{ on: mode === 'collage' }"
        @click="mode = 'collage'"
      >拼图</button>
      <button
        type="button"
        class="cg-mode-btn"
        :class="{ on: mode === 'split' }"
        @click="mode = 'split'"
      >切图</button>
    </div>

    <div class="cg-layout">
      <div class="cg-main">
        <FrameCanvas
          v-if="mode === 'collage'"
          :doc="doc"
          :photo-urls="thumbs"
          :tokens="{}"
          @photo-drop="onPhotoDrop"
        />
        <FrameCanvas
          v-else
          :doc="splitDoc"
          :photo-urls="splitUrls"
          :tokens="{}"
          readonly
        />
        <p class="ai-note" style="margin: 6px 0 0">
          <template v-if="mode === 'collage'">
            {{ fitNote }} · 成品 {{ size.width }} × {{ size.height }} px
          </template>
          <template v-else>
            切成 {{ slots }} 张 · 每张 {{ size.width }} × {{ size.height }} px · 按上方的格子切开
          </template>
        </p>
      </div>

      <aside class="cg-side">
        <div class="ai-panel">
          <label class="ai-label">模板</label>
          <select v-model="templateId" class="ai-sel" @change="templatePicked = true">
            <option v-for="t in COLLAGE_TEMPLATES" :key="t.id" :value="t.id">
              {{ t.label }} · {{ t.cells.length }} 格
            </option>
          </select>
          <p class="ai-note">{{ template.hint }}</p>

          <label class="ai-label">画幅</label>
          <div class="cg-row">
            <select v-model="ratio" class="ai-sel cg-grow">
              <option v-for="o in ratioOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
            <select v-model.number="longEdge" class="ai-sel">
              <option v-for="v in LONG_EDGE_OPTIONS" :key="v" :value="v">{{ v }}px</option>
            </select>
          </div>

          <label class="ai-label">间距 {{ (gap * 100).toFixed(1) }}%</label>
          <input v-model.number="gap" type="range" min="0" max="0.12" step="0.002" />

          <label class="ai-label">圆角 {{ (radius * 100).toFixed(1) }}%</label>
          <input v-model.number="radius" type="range" min="0" max="0.12" step="0.002" />

          <div class="cg-row">
            <label class="cg-color">
              <input v-model="bg" type="color" />
              <span>底色</span>
            </label>
            <label v-if="mode === 'collage'" class="cg-check">
              <input v-model="cover" type="checkbox" />
              <span>满格裁切</span>
            </label>
          </div>
          <p v-if="mode === 'collage'" class="ai-note">
            {{ cover ? "每张铺满格子（会裁掉边角）" : "每张完整显示（空出的地方留底色）" }}
          </p>
          <p v-else class="ai-note">间距/圆角同时作用于切片：都归 0 时各片拼起来就是原图（无缝九宫格）</p>
        </div>

        <div v-if="mode === 'collage'" class="ai-panel">
          <label class="ai-label">格子顺序（{{ slots }} 格）</label>
          <ul class="cg-slots">
            <li
              v-for="(_, i) in slots"
              :key="i"
              class="cg-slot"
              :class="{ on: i === focusSlot }"
              :title="`点这里选中第 ${i + 1} 格，再点素材托盘里的照片就落进这一格`"
              @click="focusSlot = i"
            >
              <span class="cg-slot-no">{{ i + 1 }}</span>
              <img v-if="slotPhoto(i)" class="cg-slot-img" :src="slotPhoto(i)" alt="" />
              <span v-else class="cg-slot-empty">空</span>
              <span class="cg-slot-name" :title="slotName(i)">{{ slotName(i) }}</span>
              <span class="cg-slot-acts">
                <button type="button" :disabled="i === 0" title="上移/前移" @click.stop="move(i, -1)">↑</button>
                <button
                  type="button"
                  :disabled="i === slots - 1"
                  title="下移/后移"
                  @click.stop="move(i, 1)"
                >↓</button>
              </span>
            </li>
          </ul>
          <p class="ai-note">把素材托盘里的照片拖到画布格子上即可替换该格；也可点照片落进选中格并自动后移。↑↓ 只换格子里的素材，不动模板。</p>
        </div>

        <!-- 切图：选「切哪一张」，默认第 1 张 -->
        <div v-else class="ai-panel">
          <label class="ai-label">切哪一张（{{ slots }} 张切片）</label>
          <div class="cg-pick">
            <button
              v-for="(src, i) in thumbs"
              :key="i"
              type="button"
              class="cg-pick-cell"
              :class="{ on: i === splitSel }"
              :title="slotName(i)"
              @click="splitSel = i"
            >
              <img v-if="src" :src="src" alt="" />
              <span v-else class="cg-pick-empty">{{ i + 1 }}</span>
            </button>
          </div>
          <p class="ai-note">默认第 1 张；点其它缩略图就改切那一张。出片是一张原图切成 {{ slots }} 张独立 JPG。</p>
        </div>
      </aside>
    </div>

    <div class="ai-panel" style="margin-top: 12px">
      <OutputDirField :output-dir="outputDir" :disabled="busy" @update:output-dir="onDir" />
      <p class="ai-note" style="margin: 0">
        <template v-if="mode === 'collage'">一次出一张成品 · 本机 Pillow 渲染 · 原图不覆盖</template>
        <template v-else>切成 {{ slots }} 张独立 JPG · 本机 Pillow 渲染 · 原图不覆盖</template>
      </p>
    </div>

    <div class="ai-actions">
      <button class="ai-run" type="button" :disabled="!canRun" @click="start">
        {{ busy ? "渲染中…" : mode === "split" ? "生成切片" : "生成拼图" }}
      </button>
    </div>

    <AiResultPanel :job="job" @cancel="onCancel" />
  </section>
</template>

<style scoped>
.cg-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 286px;
  gap: 14px;
  align-items: start;
}
/* 拼图 / 切图 切换（FEAT-278：切图并入拼图工具） */
.cg-mode {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  margin-bottom: 10px;
  border: 1px solid var(--c-rule);
  border-radius: 8px;
  background: color-mix(in srgb, var(--fg) 5%, transparent);
}
.cg-mode-btn {
  border: 0;
  background: none;
  padding: 4px 16px;
  border-radius: 6px;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  cursor: pointer;
}
.cg-mode-btn.on {
  background: var(--c-accent);
  color: #fff;
}
/* 切图选图 */
.cg-pick {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(52px, 1fr));
  gap: 6px;
  margin-top: 6px;
}
.cg-pick-cell {
  padding: 0;
  aspect-ratio: 4 / 3;
  border: 1px solid var(--c-rule);
  border-radius: 5px;
  background: none;
  overflow: hidden;
  cursor: pointer;
}
.cg-pick-cell img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.cg-pick-cell.on {
  border-color: var(--c-accent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--c-accent) 35%, transparent);
}
.cg-pick-empty {
  display: grid;
  place-items: center;
  width: 100%;
  height: 100%;
  font-size: var(--fs-meta);
  color: var(--fg-3);
}
.cg-side {
  display: grid;
  gap: 10px;
  max-height: 74vh;
  overflow: auto;
}
.cg-row {
  display: flex;
  gap: 8px;
  align-items: center;
}
.cg-grow {
  flex: 1;
  min-width: 0;
}
.cg-color,
.cg-check {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  cursor: pointer;
}
.cg-color input[type="color"] {
  width: 26px;
  height: 22px;
  padding: 0;
  border: 1px solid var(--c-rule);
  border-radius: 4px;
  background: none;
  cursor: pointer;
}
.cg-slots {
  list-style: none;
  margin: 6px 0 0;
  padding: 0;
  display: grid;
  gap: 4px;
}
.cg-slot {
  display: grid;
  grid-template-columns: 14px 30px minmax(0, 1fr) auto;
  gap: 6px;
  align-items: center;
  padding: 3px 4px;
  border: 1px solid var(--c-rule);
  border-radius: 5px;
  cursor: pointer;
  transition: border-color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
/* 聚焦格（FEAT-275）：点素材托盘会落进这一格 */
.cg-slot.on {
  border-color: var(--c-accent);
  background: color-mix(in srgb, var(--c-accent) 10%, transparent);
}
.cg-slot-no {
  font-size: var(--fs-meta);
  color: var(--fg-3);
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.cg-slot-img {
  width: 30px;
  height: 24px;
  object-fit: cover;
  border-radius: 3px;
  display: block;
}
.cg-slot-empty {
  width: 30px;
  height: 24px;
  display: grid;
  place-items: center;
  font-size: var(--fs-meta);
  color: var(--fg-3);
  border: 1px dashed var(--c-rule);
  border-radius: 3px;
}
.cg-slot-name {
  font-size: var(--fs-meta);
  color: var(--fg-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cg-slot-acts {
  display: inline-flex;
  gap: 2px;
}
.cg-slot-acts button {
  width: 20px;
  height: 20px;
  padding: 0;
  border: 1px solid var(--c-rule);
  border-radius: 4px;
  background: none;
  color: var(--fg-2);
  font-size: 11px;
  line-height: 1;
  cursor: pointer;
}
.cg-slot-acts button:hover:not(:disabled) {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.cg-slot-acts button:disabled {
  opacity: 0.4;
  cursor: default;
}
@media (max-width: 1180px) {
  .cg-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .cg-side {
    max-height: none;
  }
}
</style>
