<script setup lang="ts">
/**
 * 加边框 / 自由排版（FEAT-256）
 *
 * ## 定位
 * LR 导出之后的「出片收尾」：给照片加一圈留白、把 EXIF 印在留白处、
 * 或者把两张照片拼成一张对开。**不做精修**，也不走到云端。
 *
 * ## 为什么是「自由布局」而不是几个固定模板
 * 固定模板只能覆盖「用户想不到的情况」里的一小部分：有人要下边留 3 倍白边，
 * 有人要把机型印在右上，有人想让文字压在照片上。所以这里给的是一块画布 ＋
 * 四种元素（图片 / 文字 / 色块 / 线条）：预设只是**起点**，拖完之后版式完全归用户。
 *
 * ## 交互约定
 * - 元素拖拽/缩放改的是 `doc`（唯一状态），预览与出图读同一份；
 * - 文字里的 `{date}` 这类占位符在预览时用**当前素材的 EXIF** 填充，
 *   出图时由 Python 读同一批字段 —— 预览看到什么，出图就是什么；
 * - 布局存 localStorage（下一次打开还是自己那份版式），预设可随时一键套用。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { convertFileSrc, invoke } from "@tauri-apps/api/core";
import FrameCanvas from "./FrameCanvas.vue";
import OutputDirField from "./ai/OutputDirField.vue";
import AiResultPanel from "./ai/AiResultPanel.vue";
import { useWorkshopUiStore } from "../../stores/workshopUi";
import { useToolJob } from "../../composables/useToolJob";
import { resolvePhotoSrc } from "../../utils/photoSrc";
import type { PhotoExif } from "../../types/photo";
import {
  FRAME_PRESETS,
  FRAME_TOKENS,
  FONT_SIZE_STEPS,
  LONG_EDGE_OPTIONS,
  RATIO_OPTIONS,
  addElement,
  alignElement,
  canvasPixels,
  defaultFrameDoc,
  duplicateElement,
  frameJobPlan,
  holeRects,
  makeElement,
  normalizeFrameDoc,
  patchElement,
  presetById,
  removeElement,
  reorderElement,
  tokensFromMeta,
  type AlignAxis,
  type FrameDoc,
  type FrameElement,
  type FrameRatio,
  type FrameTokenMap,
} from "../../utils/frameLayout";

const props = defineProps<{
  paths: string[];
  /** 托盘里选中的素材下标（FEAT-275，默认第 1 张） */
  activePhoto?: number;
  /** 每次点选自增，保证「点的还是同一张」也能重新应用一次 */
  pickTick?: number;
}>();
const ui = useWorkshopUiStore();

const STORAGE_KEY = "pm-frame-doc-v1";

/* ---------------- 文档状态 ---------------- */

function loadSavedDoc(): FrameDoc {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) return normalizeFrameDoc(JSON.parse(raw));
  } catch {
    /* 读坏了一律回落默认版式：记忆是增强，不该挡住使用 */
  }
  return defaultFrameDoc();
}

const doc = ref<FrameDoc>(loadSavedDoc());
const selectedId = ref<string | null>(null);

/** 存盘：布局很小（几 KB），但拖拽时 pointermove 会高频改 doc ——
 * 直接每次写 localStorage 是**同步磁盘 IO**，拖动会发涩。这里 400ms 合并一次，
 * 卸载时立即刷一次（不然最后一段改动会丢）。 */
let saveTimer: ReturnType<typeof setTimeout> | null = null;

function flushSave() {
  if (saveTimer) {
    clearTimeout(saveTimer);
    saveTimer = null;
  }
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(doc.value));
  } catch {
    /* 隐私模式/配额满：记忆失败不影响当前编辑 */
  }
}

watch(
  doc,
  () => {
    // 页头「在创意组合中打开」要用当前版式：同步一份副本给 store。
    // 与存盘分开：这份每次改动都要新（否则带走的是 400ms 之前的旧版式）。
    // 第二参标记来源工具：拼图也走同一格副本，回程要写回各自的算子步。
    try {
      ui.setFrameDraft(JSON.stringify(doc.value), "frame");
    } catch {
      /* 序列化失败（不应发生）：保留上一次的副本 */
    }
    if (saveTimer) return;
    saveTimer = setTimeout(() => {
      saveTimer = null;
      flushSave();
    }, 400);
  },
  { deep: true, immediate: true },
);

onBeforeUnmount(flushSave);

const selected = computed<FrameElement | null>(
  () => doc.value.elements.find((e) => e.id === selectedId.value) ?? null,
);

function patch(id: string, p: Partial<FrameElement>) {
  doc.value = patchElement(doc.value, id, p);
}

function patchSelected(p: Partial<FrameElement>) {
  if (selected.value) patch(selected.value.id, p);
}

/**
 * 托盘点选（FEAT-275）：点第 k 张素材 → 把「当前选中的图片元素」改用第 k 张，
 * 没选中图片元素时落到第一个图片元素，画布立即显示该张。
 * 只是「预览主语」，不改变出片张数（单图版式仍逐张出片）。
 */
watch(
  [() => props.activePhoto, () => props.pickTick],
  () => {
    const idx = props.activePhoto;
    if (typeof idx !== "number" || idx < 0) return;
    const target =
      selected.value?.type === "photo"
        ? selected.value
        : doc.value.elements.find((e) => e.type === "photo");
    if (!target) return;
    if ((target.srcIndex ?? 0) === idx) return;
    patch(target.id, { srcIndex: idx });
  },
);

function onPatch(id: string, p: Partial<FrameElement>) {
  patch(id, p);
}

/**
 * 把托盘照片拖到画布某个图片元素上（FEAT-275）：该元素改用这一张，并选中它。
 * 只是预览取哪张，不改出片张数。
 */
function onPhotoDrop(elementId: string, photoIndex: number) {
  const max = Math.max(0, photoUrls.value.length - 1);
  patch(elementId, { srcIndex: Math.min(photoIndex, max) });
  selectedId.value = elementId;
}

/* ---------------- 素材：URL / EXIF ---------------- */

const photoUrls = ref<string[]>([]);
const photoAspect = ref(3 / 2);
const tokens = ref<FrameTokenMap>({});

watch(
  () => props.paths,
  async (paths) => {
    photoUrls.value = await Promise.all(
      paths.map((p) => resolvePhotoSrc(p).catch(() => "")),
    );
    const first = paths[0];
    if (!first) {
      tokens.value = {};
      return;
    }
    try {
      const exif = await invoke<PhotoExif>("read_photo_exif_one", { path: first });
      tokens.value = tokensFromMeta(first, {
        shoot_time: exif.shoot_time,
        shutter_speed: exif.shutter_speed,
        aperture: exif.aperture,
        iso: exif.iso,
        focal_length: exif.focal_length,
        place: exif.place,
        camera: exif.camera,
        lens: exif.lens,
      });
      // 「跟随原图」比例要靠素材自身宽高比；EXIF 不带尺寸，直接读图片
      const url = photoUrls.value[0] || convertFileSrc(first);
      const im = new Image();
      im.onload = () => {
        if (im.naturalHeight > 0) photoAspect.value = im.naturalWidth / im.naturalHeight;
      };
      im.src = url;
    } catch {
      /* EXIF 读失败：占位符保留原文，不影响拖版式 */
    }
  },
  { immediate: true },
);

/* ---------------- 预设 ---------------- */

const presetId = ref<string>(FRAME_PRESETS[0].id);

/**
 * 切预设就**立即**套用（2026-12-13 用户口径：不用再点一下「套用」）。
 *
 * 为什么干脆不再保留按钮：下拉里已经写明版式名，选中后画布没变会造成
 * 「我以为已经换了」的误判 —— 而它又会连带让工作台里那一步的版式與面板不一致。
 * 套用语义不变：仍然整体替换当前版式（自己拖过的改动会被覆盖，可以再拖回去）。
 */
function applyPreset(id?: string) {
  if (typeof id === "string" && id) presetId.value = id;
  const p = presetById(presetId.value);
  if (!p) return;
  doc.value = normalizeFrameDoc(p.build());
  selectedId.value = null;
}

/* ---------------- 元素增删 ---------------- */

const ADD_ITEMS: Array<{ type: FrameElement["type"]; label: string }> = [
  { type: "text", label: "+ 文字" },
  { type: "photo", label: "+ 图片" },
  { type: "rect", label: "+ 色块" },
  { type: "holes", label: "+ 齿孔" },
];

function add(type: FrameElement["type"]) {
  // 新图片元素默认引用「当前还没被用过的第一张」，避免连点两下出来两张一样的
  const used = new Set(
    doc.value.elements.filter((e) => e.type === "photo").map((e) => e.srcIndex ?? 0),
  );
  let idx = 0;
  while (used.has(idx) && idx < Math.max(1, props.paths.length) - 1) idx += 1;
  const el = makeElement(type, idx);
  doc.value = addElement(doc.value, el);
  selectedId.value = el.id;
}

function remove() {
  if (!selected.value) return;
  const id = selected.value.id;
  doc.value = removeElement(doc.value, id);
  selectedId.value = null;
}

function duplicate() {
  if (!selected.value) return;
  const id = selected.value.id;
  doc.value = duplicateElement(doc.value, id);
  const last = doc.value.elements[doc.value.elements.length - 1];
  selectedId.value = last?.id ?? null;
}

function reorder(delta: number) {
  if (!selected.value) return;
  doc.value = reorderElement(doc.value, selected.value.id, delta);
}

function align(axis: AlignAxis) {
  if (!selected.value) return;
  doc.value = alignElement(doc.value, selected.value.id, axis);
}

/** 数字输入：百分比 ↔ 0~1 */
function asPercent(v: number | undefined): number {
  return Math.round((v ?? 0) * 1000) / 10;
}

function setPercent(key: "x" | "y" | "w" | "h", percent: number | string) {
  const n = Number(percent);
  if (!Number.isFinite(n)) return;
  patchSelected({ [key]: Math.round((n / 100) * 1000) / 1000 } as Partial<FrameElement>);
}

/* ---------------- 键盘微调 ---------------- */

function onKey(e: KeyboardEvent) {
  const tag = (e.target as HTMLElement | null)?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (!selected.value) return;
  const step = e.shiftKey ? 0.02 : 0.002;
  const el = selected.value;
  if (e.key === "ArrowLeft") patch(el.id, { x: Math.max(-0.4, el.x - step) });
  else if (e.key === "ArrowRight") patch(el.id, { x: Math.min(1.4, el.x + step) });
  else if (e.key === "ArrowUp") patch(el.id, { y: Math.max(-0.4, el.y - step) });
  else if (e.key === "ArrowDown") patch(el.id, { y: Math.min(1.4, el.y + step) });
  else if (e.key === "Delete" || e.key === "Backspace") remove();
  else return;
  e.preventDefault();
}

onMounted(() => window.addEventListener("keydown", onKey));
// 卸载时必须摘掉全局监听，否则切到别的工具后方向键仍在改这份布局
onBeforeUnmount(() => window.removeEventListener("keydown", onKey));

/* ---------------- 出图计划 ---------------- */

const plan = computed(() => frameJobPlan(doc.value, props.paths.length));
const planText = computed(() =>
  plan.value.mode === "batch"
    ? `逐张出片：托盘里 ${props.paths.length} 张照片各出一张成品`
    : "拼贴出片：版式引用了多张照片，合成一张成品",
);
const size = computed(() =>
  canvasPixels({ ratio: doc.value.ratio, longEdge: doc.value.longEdge }, photoAspect.value),
);

/** 选中齿孔带时告诉用户「现在是几个孔」—— 孔数由带宽自动算，不是手填的 */
const holeCount = computed(() => {
  const el = selected.value;
  if (!el || el.type !== "holes") return 0;
  const { width, height } = size.value;
  return holeRects(el.w * width, el.h * height).length;
});

/* ---------------- 作业 ---------------- */

const extraTokens = computed<Record<string, FrameTokenMap>>(() => {
  const first = props.paths[0];
  const loc = tokens.value.location;
  return first && loc ? { [first]: { location: loc } } : {};
});

const { outputDir, job, busy, canRun, run, cancel, onDir } = useToolJob({
  tool: "frame",
  paths: computed(() => props.paths),
  options: () => ({ layout: doc.value, tokens: extraTokens.value }),
});

async function onCancel() {
  await cancel();
}
</script>

<template>
  <section class="ai-tool fr-tool">
    <div class="fr-layout">
      <!-- 画布 -->
      <div class="fr-main">
        <FrameCanvas
          :doc="doc"
          :selected-id="selectedId"
          :photo-urls="photoUrls"
          :tokens="tokens"
          :photo-aspect="photoAspect"
          @select="selectedId = $event"
          @patch="onPatch"
          @photo-drop="onPhotoDrop"
        />
      </div>

      <!-- 属性栏 -->
      <aside class="fr-side">
        <div class="fr-block">
          <label class="ai-label">预设起点</label>
          <div class="fr-row">
            <select
              :value="presetId"
              class="ai-sel fr-grow"
              title="切换即套用：会替换当前版式（之后仍可继续拖）"
              @change="applyPreset(($event.target as HTMLSelectElement).value)"
            >
              <option v-for="p in FRAME_PRESETS" :key="p.id" :value="p.id">{{ p.label }}</option>
            </select>
          </div>
          <p class="ai-note">{{ FRAME_PRESETS.find((p) => p.id === presetId)?.hint }}</p>
        </div>

        <div class="fr-block">
          <label class="ai-label">画布</label>
          <div class="fr-row">
            <select v-model="doc.ratio" class="ai-sel fr-grow">
              <option v-for="r in RATIO_OPTIONS" :key="r.value" :value="r.value as FrameRatio">
                {{ r.label }}
              </option>
            </select>
            <select v-model.number="doc.longEdge" class="ai-sel" title="成品长边像素">
              <option v-for="n in LONG_EDGE_OPTIONS" :key="n" :value="n">{{ n }}px</option>
            </select>
          </div>
          <div class="fr-row">
            <label class="fr-color">
              <input v-model="doc.bg" type="color" />
              <span>底色</span>
            </label>
            <span class="fr-size">{{ size.width }} × {{ size.height }}</span>
          </div>
        </div>

        <div class="fr-block">
          <div class="fr-row fr-row--between">
            <label class="ai-label">元素 {{ doc.elements.length }}</label>
            <div class="fr-chips">
              <button v-for="a in ADD_ITEMS" :key="a.type" class="fr-chip" type="button" @click="add(a.type)">
                {{ a.label }}
              </button>
            </div>
          </div>
          <p v-if="!doc.elements.length" class="ai-note">画布是空的，先加一个元素。</p>
          <ul class="fr-list">
            <li
              v-for="el in [...doc.elements].reverse()"
              :key="el.id"
              class="fr-item"
              :class="{ on: el.id === selectedId }"
              @click="selectedId = el.id"
            >
              <span class="fr-item-kind">{{ { photo: "图", text: "字", rect: "块", line: "线", holes: "孔" }[el.type] }}</span>
              <span class="fr-item-name">
                {{ el.type === "photo" ? `图片 #${(el.srcIndex ?? 0) + 1}` : el.type === "text" ? el.text || "(空文字)" : el.type === "rect" ? "色块" : el.type === "holes" ? "齿孔带" : "线条" }}
              </span>
            </li>
          </ul>
        </div>

        <!-- 选中元素的属性 -->
        <div v-if="selected" class="fr-block fr-block--sel">
          <div class="fr-row fr-row--between">
            <label class="ai-label">位置 / 尺寸（%）</label>
            <div class="fr-chips">
              <button class="fr-chip" title="上移一层" @click="reorder(1)">↑</button>
              <button class="fr-chip" title="下移一层" @click="reorder(-1)">↓</button>
              <button class="fr-chip" title="复制一份" @click="duplicate">复制</button>
              <button class="fr-chip fr-chip--danger" title="删除（Delete）" @click="remove">删除</button>
            </div>
          </div>
          <div class="fr-grid4">
            <label class="fr-num"><span>X</span><input :value="asPercent(selected.x)" type="number" step="0.5" @change="setPercent('x', ($event.target as HTMLInputElement).value)" /></label>
            <label class="fr-num"><span>Y</span><input :value="asPercent(selected.y)" type="number" step="0.5" @change="setPercent('y', ($event.target as HTMLInputElement).value)" /></label>
            <label class="fr-num"><span>W</span><input :value="asPercent(selected.w)" type="number" step="0.5" @change="setPercent('w', ($event.target as HTMLInputElement).value)" /></label>
            <label class="fr-num"><span>H</span><input :value="asPercent(selected.h)" type="number" step="0.5" @change="setPercent('h', ($event.target as HTMLInputElement).value)" /></label>
          </div>
          <div class="fr-chips" style="margin-top: 6px">
            <button class="fr-chip" @click="align('left')">左</button>
            <button class="fr-chip" @click="align('center')">水平居中</button>
            <button class="fr-chip" @click="align('right')">右</button>
            <button class="fr-chip" @click="align('top')">上</button>
            <button class="fr-chip" @click="align('middle')">垂直居中</button>
            <button class="fr-chip" @click="align('bottom')">下</button>
          </div>

          <!-- 图片 -->
          <template v-if="selected.type === 'photo'">
            <div class="fr-row" style="margin-top: 8px">
              <label class="fr-lbl">取第</label>
              <select
                :value="selected.srcIndex ?? 0"
                class="ai-sel fr-grow"
                @change="patchSelected({ srcIndex: Number(($event.target as HTMLSelectElement).value) })"
              >
                <option v-for="(p, i) in paths" :key="p" :value="i">{{ i + 1 }} · {{ p.split(/[\\/]/).pop() }}</option>
                <option v-if="!paths.length" :value="0">（托盘里还没有照片）</option>
              </select>
            </div>
            <div class="fr-row" style="margin-top: 6px">
              <select
                :value="selected.fit"
                class="ai-sel fr-grow"
                @change="patchSelected({ fit: ($event.target as HTMLSelectElement).value as 'contain' | 'cover' })"
              >
                <option value="contain">完整显示（留白）</option>
                <option value="cover">铺满裁切</option>
              </select>
              <label class="fr-color">
                <input
                  :value="selected.strokeColor ?? '#111111'"
                  type="color"
                  @input="patchSelected({ strokeColor: ($event.target as HTMLInputElement).value })"
                />
                <span>描边</span>
              </label>
            </div>
            <label class="fr-lbl" style="margin-top: 8px">圆角 {{ Math.round((selected.radius ?? 0) * 100) }}%</label>
            <input
              :value="selected.radius ?? 0"
              type="range"
              min="0"
              max="0.5"
              step="0.01"
              @input="patchSelected({ radius: Number(($event.target as HTMLInputElement).value) })"
            />
            <label class="fr-lbl">描边宽度 {{ ((selected.strokeWidth ?? 0) * 100).toFixed(1) }}%</label>
            <input
              :value="selected.strokeWidth ?? 0"
              type="range"
              min="0"
              max="0.03"
              step="0.001"
              @input="patchSelected({ strokeWidth: Number(($event.target as HTMLInputElement).value) })"
            />
            <label class="fr-lbl" title="相对元素短边的模糊半径；配合「铺满裁切」就是磨砂玻璃底">
              磨砂模糊 {{ Math.round((selected.blur ?? 0) * 100) }}%
            </label>
            <input
              :value="selected.blur ?? 0"
              type="range"
              min="0"
              max="0.3"
              step="0.01"
              @input="patchSelected({ blur: Number(($event.target as HTMLInputElement).value) })"
            />
            <label class="fr-lbl">磨砂泛白 {{ Math.round((selected.veil ?? 0) * 100) }}%</label>
            <input
              :value="selected.veil ?? 0"
              type="range"
              min="0"
              max="0.6"
              step="0.02"
              @input="patchSelected({ veil: Number(($event.target as HTMLInputElement).value) })"
            />
          </template>

          <!-- 文字 -->
          <template v-else-if="selected.type === 'text'">
            <label class="fr-lbl" style="margin-top: 8px">内容（支持占位符）</label>
            <textarea
              :value="selected.text ?? ''"
              class="ai-ta"
              rows="2"
              style="min-height: 54px"
              @input="patchSelected({ text: ($event.target as HTMLTextAreaElement).value })"
            ></textarea>
            <div class="fr-tokens">
              <button
                v-for="t in FRAME_TOKENS"
                :key="t.token"
                class="fr-token"
                type="button"
                :title="`${t.label}（缺 EXIF 时原样保留）`"
                @click="patchSelected({ text: `${selected.text ?? ''}${t.token}` })"
              >
                {{ t.token }}
              </button>
            </div>
            <p class="ai-note" style="margin: 2px 0 0">
              预览与出图用同一批 EXIF 字段：填不出来的占位符会<strong>原样留在图上</strong>
              （方便发现打错或补字）。
            </p>
            <div class="fr-row" style="margin-top: 6px">
              <select
                :value="selected.fontSize"
                class="ai-sel fr-grow"
                @change="patchSelected({ fontSize: Number(($event.target as HTMLSelectElement).value) })"
              >
                <option v-for="s in FONT_SIZE_STEPS" :key="s" :value="s">字号 {{ Math.round(s * 1000) }}‰</option>
              </select>
              <label class="fr-color">
                <input
                  :value="selected.color ?? '#111111'"
                  type="color"
                  @input="patchSelected({ color: ($event.target as HTMLInputElement).value })"
                />
                <span>颜色</span>
              </label>
            </div>
            <div class="fr-row" style="margin-top: 6px">
              <select
                :value="selected.font"
                class="ai-sel fr-grow"
                @change="patchSelected({ font: ($event.target as HTMLSelectElement).value as 'sans' })"
              >
                <option value="sans">黑体</option>
                <option value="serif">宋体</option>
                <option value="mono">等宽</option>
              </select>
              <select
                :value="selected.align"
                class="ai-sel"
                @change="patchSelected({ align: ($event.target as HTMLSelectElement).value as 'left' })"
              >
                <option value="left">左对齐</option>
                <option value="center">居中</option>
                <option value="right">右对齐</option>
              </select>
              <button
                class="fr-chip"
                :class="{ on: selected.weight === 'bold' }"
                type="button"
                @click="patchSelected({ weight: selected.weight === 'bold' ? 'normal' : 'bold' })"
              >
                B
              </button>
            </div>
            <label class="fr-lbl">字距 {{ ((selected.letterSpacing ?? 0) * 100).toFixed(0) }}%</label>
            <input
              :value="selected.letterSpacing ?? 0"
              type="range"
              min="0"
              max="0.6"
              step="0.01"
              @input="patchSelected({ letterSpacing: Number(($event.target as HTMLInputElement).value) })"
            />
            <label class="fr-check">
              <input
                type="checkbox"
                :checked="selected.uppercase"
                @change="patchSelected({ uppercase: ($event.target as HTMLInputElement).checked })"
              />
              <span>全部大写（英文）</span>
            </label>
          </template>

          <!-- 色块 / 线条 / 齿孔 -->
          <template v-else>
            <div class="fr-row" style="margin-top: 8px">
              <label class="fr-color">
                <input
                  :value="
                    selected.type === 'line'
                      ? selected.color ?? '#111111'
                      : selected.fill ?? (selected.type === 'holes' ? '#e8e8e8' : '#111111')
                  "
                  type="color"
                  @input="
                    patchSelected(
                      selected.type === 'line'
                        ? { color: ($event.target as HTMLInputElement).value }
                        : { fill: ($event.target as HTMLInputElement).value },
                    )
                  "
                />
                <span>
                  {{
                    selected.type === "line" ? "线条色" : selected.type === "holes" ? "齿孔色" : "填充色"
                  }}
                </span>
              </label>
            </div>
            <!-- 齿孔：高 = 孔径，宽 = 孔带长度，孔数自动算（与出图同一个公式） -->
            <template v-if="selected.type === 'holes'">
              <p class="ai-note" style="margin: 6px 0 0">
                现在 {{ holeCount }} 个孔：拖高调孔径、拉宽自动加孔（两端对齐，换成品尺寸不漂）。
              </p>
              <label class="fr-lbl">孔径（画布高的 %）</label>
              <input
                :value="selected.h"
                type="range"
                min="0.008"
                max="0.08"
                step="0.001"
                @input="patchSelected({ h: Number(($event.target as HTMLInputElement).value) })"
              />
            </template>
            <label class="fr-lbl">{{ selected.type === "line" ? "线粗" : "透明度" }}</label>
            <input
              v-if="selected.type === 'line'"
              :value="selected.h"
              type="range"
              min="0.001"
              max="0.05"
              step="0.001"
              @input="patchSelected({ h: Number(($event.target as HTMLInputElement).value) })"
            />
            <input
              v-else
              :value="selected.opacity ?? 1"
              type="range"
              min="0.05"
              max="1"
              step="0.05"
              @input="patchSelected({ opacity: Number(($event.target as HTMLInputElement).value) })"
            />
          </template>
        </div>

        <p v-else class="ai-note">点画布上的元素（或上面的列表）来调它的位置、大小与样式。</p>
      </aside>
    </div>

    <div class="ai-panel" style="margin-top: 12px">
      <OutputDirField :output-dir="outputDir" :disabled="busy" @update:output-dir="onDir" />
      <p class="ai-note" style="margin: 0">{{ planText }}</p>
    </div>

    <p class="ai-note ai-note-block">
      全程本机 Pillow 渲染，不上传照片：布局里的位置/字号都是比例值，因此换成品尺寸（{{ size.width }}px 长边）
      版式不变。文字里的 <code>{date}</code> / <code>{shutter}</code> 等占位符会从照片 EXIF 读真值；
      托盘里只有一张照片时按单张出片，多张则逐张出片（或按版式拼成一张）。
    </p>

    <div class="ai-actions">
      <button class="ai-run" type="button" :disabled="!canRun || !doc.elements.length" @click="run">
        {{ busy ? "渲染中…" : plan.mode === "batch" ? `生成成品（${paths.length} 张）` : "生成拼贴成品" }}
      </button>
      <button class="ai-ghost" type="button" :disabled="busy" @click="doc = defaultFrameDoc(); selectedId = null">
        重置为默认版式
      </button>
    </div>

    <AiResultPanel :job="job" @cancel="onCancel" />
  </section>
</template>

<style scoped>
.fr-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 286px;
  gap: 14px;
  align-items: start;
}

.fr-side {
  display: grid;
  gap: 10px;
  max-height: 74vh;
  overflow-y: auto;
  padding-right: 2px;
}

.fr-block {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border-radius: var(--r-ui);
  border: 1px solid var(--c-rule);
  background: color-mix(in srgb, var(--fg) 3%, transparent);
}
.fr-block--sel {
  border-color: color-mix(in srgb, var(--c-accent) 32%, transparent);
}

.fr-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  min-width: 0;
}
.fr-row--between {
  justify-content: space-between;
}
.fr-grow {
  flex: 1;
  min-width: 0;
}
.fr-chips {
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}
.fr-chip {
  height: 22px;
  padding: 0 7px;
  border: 1px solid var(--c-rule);
  border-radius: 5px;
  background: none;
  font-size: 10.5px;
  color: var(--fg-2);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out);
}
.fr-chip:hover {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.fr-chip.on {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 55%, transparent);
}
.fr-chip--danger:hover {
  color: var(--c-danger, #d9534f);
  border-color: color-mix(in srgb, var(--c-danger, #d9534f) 45%, transparent);
}

.fr-list {
  list-style: none;
  margin: 2px 0 0;
  padding: 0;
  display: grid;
  gap: 2px;
  max-height: 148px;
  overflow-y: auto;
}
.fr-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 3px 6px;
  border-radius: 5px;
  font-size: 11.5px;
  color: var(--fg-2);
  cursor: pointer;
}
.fr-item:hover {
  background: var(--hover, rgba(127, 127, 127, 0.08));
}
.fr-item.on {
  color: var(--fg);
  background: color-mix(in srgb, var(--c-accent) 14%, transparent);
}
.fr-item-kind {
  flex: none;
  width: 14px;
  height: 14px;
  display: grid;
  place-items: center;
  border-radius: 3px;
  font-size: 9px;
  color: var(--fg-3, var(--fg-2));
  box-shadow: inset 0 0 0 1px var(--c-rule);
}
.fr-item-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fr-grid4 {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 4px;
}
.fr-num {
  display: flex;
  align-items: center;
  gap: 3px;
  padding: 0 5px;
  height: 26px;
  border-radius: 5px;
  border: 1px solid var(--c-rule);
}
.fr-num span {
  font-size: 9.5px;
  color: var(--fg-3, var(--fg-2));
}
.fr-num input {
  width: 100%;
  min-width: 0;
  border: none;
  background: none;
  color: var(--fg);
  font: inherit;
  font-size: 11px;
  outline: none;
  font-variant-numeric: tabular-nums;
}

.fr-lbl {
  font-size: 10px;
  letter-spacing: 0.06em;
  color: var(--fg-2);
}
.fr-color {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 10.5px;
  color: var(--fg-2);
}
.fr-color input[type="color"] {
  width: 22px;
  height: 22px;
  padding: 0;
  border: 1px solid var(--c-rule);
  border-radius: 5px;
  background: none;
  cursor: pointer;
}
.fr-size {
  margin-left: auto;
  font-size: 10.5px;
  color: var(--fg-3, var(--fg-2));
  font-variant-numeric: tabular-nums;
}
.fr-check {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--fg-2);
}

/* 占位符按钮：小、可扫读，点一下追加到光标（简化：追加到末尾） */
.fr-tokens {
  display: flex;
  flex-wrap: wrap;
  gap: 3px;
  max-height: 78px;
  overflow-y: auto;
}
.fr-token {
  padding: 1px 5px;
  border: 1px dashed var(--c-rule);
  border-radius: 4px;
  background: none;
  font-size: 9.5px;
  font-family: ui-monospace, Consolas, monospace;
  color: var(--fg-2);
  cursor: pointer;
}
.fr-token:hover {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}

input[type="range"] {
  width: 100%;
  accent-color: var(--color-primary, #e8a33d);
}

@media (max-width: 1180px) {
  .fr-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .fr-side {
    max-height: none;
  }
}
</style>
