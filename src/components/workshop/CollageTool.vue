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

const props = defineProps<{ paths: string[] }>();
const notify = useNotify();
const ui = useWorkshopUiStore();

const STORAGE_KEY = "pm-collage-v1";

interface Persisted {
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

/** 格子顺序：第 i 格放托盘里的第 order[i] 张（初始就是自然顺序） */
const order = ref<number[]>([]);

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

/* ---------------- 缓存与工作台联动 ---------------- */

watch(
  [templateId, ratio, gap, radius, bg, longEdge, cover],
  () => {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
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

// 版式副本同步到 store：页头「在创意组合中打开」拿不到子组件的局部 ref
watch(
  doc,
  (d) => ui.setFrameDraft(JSON.stringify(d)),
  { immediate: true },
);

/* ---------------- 作业 ---------------- */

const { outputDir, job, busy, canRun, run, cancel, onDir } = useToolJob({
  tool: "collage",
  paths: computed(() => props.paths),
  options: () => ({ layout: doc.value }),
});

function start() {
  if (!props.paths.length) {
    notify.warning("还没有素材", "先把要拼的照片放进左下角的素材托盘");
    return;
  }
  run();
}

async function onCancel() {
  await cancel();
}

/** 把照片补进素材托盘（拼图最常改的是顺序，这里只是省得再去别处挑一次） */
function bringAll() {
  ui.tray = [...new Set([...ui.tray, ...props.paths])];
}
</script>

<template>
  <section class="ai-tool cg-tool">
    <div class="cg-layout">
      <div class="cg-main">
        <FrameCanvas :doc="doc" :photo-urls="thumbs" :tokens="{}" />
        <p class="ai-note" style="margin: 6px 0 0">
          {{ fitNote }} · 成品 {{ size.width }} × {{ size.height }} px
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
            <label class="cg-check">
              <input v-model="cover" type="checkbox" />
              <span>满格裁切</span>
            </label>
          </div>
          <p class="ai-note">
            {{ cover ? "每张铺满格子（会裁掉边角）" : "每张完整显示（空出的地方留底色）" }}
          </p>
        </div>

        <div class="ai-panel">
          <label class="ai-label">格子顺序（{{ slots }} 格）</label>
          <ul class="cg-slots">
            <li v-for="(_, i) in slots" :key="i" class="cg-slot">
              <span class="cg-slot-no">{{ i + 1 }}</span>
              <img v-if="slotPhoto(i)" class="cg-slot-img" :src="slotPhoto(i)" alt="" />
              <span v-else class="cg-slot-empty">空</span>
              <span class="cg-slot-name" :title="slotName(i)">{{ slotName(i) }}</span>
              <span class="cg-slot-acts">
                <button type="button" :disabled="i === 0" title="上移/前移" @click="move(i, -1)">↑</button>
                <button
                  type="button"
                  :disabled="i === slots - 1"
                  title="下移/后移"
                  @click="move(i, 1)"
                >↓</button>
              </span>
            </li>
          </ul>
          <p class="ai-note">↑↓ 只换格子里的素材，不动模板。托盘顺序也会跟着走到成品里。</p>
        </div>
      </aside>
    </div>

    <div class="ai-panel" style="margin-top: 12px">
      <OutputDirField :output-dir="outputDir" :disabled="busy" @update:output-dir="onDir" />
      <p class="ai-note" style="margin: 0">
        一次出一张成品 · 本机 Pillow 渲染 · 原图不覆盖
      </p>
    </div>

    <div class="ai-actions">
      <button class="ai-run" type="button" :disabled="!canRun" @click="start">
        {{ busy ? "渲染中…" : "生成拼图" }}
      </button>
      <button class="ai-ghost" type="button" :disabled="busy" @click="bringAll">把照片放进托盘</button>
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
