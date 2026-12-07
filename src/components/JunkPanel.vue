<script setup lang="ts">
/**
 * 疑似废片识别（FEAT-237）面板
 *
 * 交互复用 DedupePanel 的成熟模式（判据条 → 状态 → 结果列表 → 底部删除条），
 * 但结构更简单：没有分组与「保留」概念，命中即列表行，勾选单位是单张。
 *
 * 页内结构（与 DedupePanel 同一套骨架与令牌）：
 *   ① 废片规则条（.slip 纸片：五个勾选 + 阈值语义提示 + 开始/清空；规则跨会话记住）
 *   ② 状态条（错误 / 缺指标提示；与 .dp-error / .dp-warn 同规格）
 *   ③ 结果卡（.slip：头 + 网格行列表（视口懒加载缩略图）+ 底部操作条）
 *   ④ 空态（EmptyState）
 *
 * 样式纪律（与 GlobalScanPanel 相同）：颜色只走令牌
 * （--fg* / --rule / --hover / --brand* / --c-danger / --red / --badge-ink），
 * 不写死十六进制，深浅主题与预设都能跟着变。
 *
 * 删除决策全在 store（`useJunkStore`）：本组件只负责呈现与二次确认。
 */
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, toRef, watch } from "vue";
import { useRouter } from "vue-router";
import { convertFileSrc } from "@tauri-apps/api/core";
import { useJunkStore } from "../stores/junk";
import { useNotify } from "../composables/useNotify";
import { useRememberedParams } from "../composables/useRememberedParams";
import { getThumbs } from "../utils/thumbQueue";
import { JUNK_RULE_HINTS, JUNK_RULE_LABELS, type JunkRules } from "../types/junk";
import ConfirmDialog from "./ConfirmDialog.vue";
import EmptyState from "./EmptyState.vue";
import PhotoLightbox from "./PhotoLightbox.vue";
import PhotoZoomBar from "./PhotoZoomBar.vue";
import ScanShell from "./scan/ScanShell.vue";
import ReadoutStrip, { type ReadoutItem } from "./ui/ReadoutStrip.vue";
import { scanModuleTabs } from "../utils/scanModuleTabs";

const store = useJunkStore();
const notify = useNotify();
const router = useRouter();

/* ---------------- 缩略图：行进视口才排队（与 DedupePanel 同一套限流） ---------------- */
const thumbs = shallowRef<Record<string, string>>({});
const requested = new Set<string>();

// 缩略图到达时合并成一次响应式更新：命中两三千张时，每张都 spread 一遍
// 整个 thumbs 对象就是 O(n²) 的拷贝，主线程直接被吞掉。
let pendingThumbs: Record<string, string> = {};
let flushQueued = false;

function onThumbPair(path: string, thumb: string) {
  pendingThumbs[path] = thumb;
  if (flushQueued) return;
  flushQueued = true;
  queueMicrotask(() => {
    flushQueued = false;
    thumbs.value = { ...thumbs.value, ...pendingThumbs };
    pendingThumbs = {};
  });
}

async function loadThumbsForVisible(paths: string[]) {
  const byAlbum = new Map<number, string[]>();
  for (const p of paths) {
    if (requested.has(p)) continue;
    requested.add(p);
    const hit = store.report?.hits.find((h) => h.path === p);
    const albumId = hit?.album_id ?? 0;
    const list = byAlbum.get(albumId) ?? [];
    list.push(p);
    byAlbum.set(albumId, list);
  }
  for (const [albumId, ps] of byAlbum) {
    try {
      const pairs = await getThumbs(albumId, ps, onThumbPair);
      if (pairs.length) {
        const next = { ...thumbs.value };
        for (const [path, thumb] of pairs) {
          if (thumb) next[path] = thumb;
        }
        thumbs.value = next;
      }
    } catch {
      /* 取不到不阻塞勾选 */
    }
  }
}

const listEl = ref<HTMLElement | null>(null);
let io: IntersectionObserver | null = null;
/** 已挂上观察器的**节点**：函数式 ref 每次重渲染都会重跑，不拦就是每帧几千次 observe。
 *  按节点（而非路径）去重：列表重建后新节点仍会被观察到，不会漏加载缩略图。 */
const observedNodes = new WeakSet<Element>();

function ensureObserver(): IntersectionObserver | null {
  if (typeof IntersectionObserver === "undefined") return null;
  if (io) return io;
  io = new IntersectionObserver(
    (entries) => {
      const need: string[] = [];
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        const p = (e.target as HTMLElement).dataset.path;
        io?.unobserve(e.target);
        if (p) need.push(p);
      }
      if (need.length) void loadThumbsForVisible(need);
    },
    { rootMargin: "400px 0px" },
  );
  return io;
}

function setRowEl(path: string, el: unknown) {
  const node = (el as { $el?: unknown } | null)?.$el ?? el;
  if (!(node instanceof Element)) return;
  if (observedNodes.has(node)) return;
  observedNodes.add(node);
  node.setAttribute("data-path", path);
  ensureObserver()?.observe(node);
}

onBeforeUnmount(() => {
  io?.disconnect();
  io = null;
});

function thumbSrc(path: string): string {
  const t = thumbs.value[path];
  return t ? convertFileSrc(t) : "";
}

/* ---------------- 规则勾选 ---------------- */
const ruleKeys = Object.keys(JUNK_RULE_LABELS) as (keyof JunkRules)[];

/* ---------------- 状态与读数 ---------------- */
const report = computed(() => store.report);
const hasResult = computed(() => !!report.value);
const canScan = computed(() => !store.running && !store.deleting);

/**
 * 补测中只列前 N 张。
 *
 * 命中两千多张时，整表渲染（每行图像、复选框、函数式 ref）本身就要百毫秒级，
 * 且跑任务时用户本来也不在一个个勾选。補测期间只给 30 条预览，让主线程留给
 * 导航/滚动；判定结束后立即恢复全量（那才是要逐张确认的时刻）。
 * 全选/删除不受影响 —— 勾选状态在 store 里，不是靠列表撑起来的。
 */
const RUNNING_PREVIEW = 30;

/* 删除进度（移入回收站是批量磁盘操作，必须有可见反馈） */
const deletePercent = computed(() => {
  if (store.deleteTotal <= 0) return 0;
  return Math.min(100, Math.round((store.deleteDone / store.deleteTotal) * 100));
});

const panelStatus = computed(() => {
  if (store.deleting) return "删除中";
  if (store.running) return store.stopping ? "停止中" : "判定中";
  if (hasResult.value) return "已完成";
  return "";
});
const panelStatusTone = computed<"info" | "ok" | "danger" | "neutral">(() => {
  if (store.deleting) return "danger";
  if (store.running) return "info";
  if (hasResult.value) return "ok";
  return "neutral";
});
const panelMeta = computed(() => {
  const parts: string[] = [];
  if (store.running) {
    parts.push(store.total > 0 ? `补测 ${store.done}/${store.total}` : "准备中");
    if (store.filled > 0) parts.push(`已补 ${store.filled} 张`);
    // 补测中列表不换（换了就是把两千多行 DOM 重建一遍），所以数字读 hitTotal
    const hitsNow = store.hitTotal || 0;
    if (hitsNow > 0) parts.push(`当前命中 ${hitsNow} 张`);
    return parts.join(" · ");
  }
  if (hasResult.value && report.value) {
    parts.push(`命中 ${report.value.total} 张`);
    if (report.value.missing_metrics > 0) parts.push(`${report.value.missing_metrics} 张缺指标`);
    parts.push(`${(report.value.elapsed_ms / 1000).toFixed(1)}s`);
  } else {
    parts.push("尚未判定");
  }
  if (store.selectedCount) parts.push(`已选 ${store.selectedCount} 张`);
  return parts.join(" · ");
});
const panelTail = computed(() => {
  const on = ruleKeys.filter((k) => store.rules[k]);
  return on.length ? `规则 ${on.length}/4：${on.map((k) => JUNK_RULE_LABELS[k]).join(" / ")}` : "";
});

/* ---------------- 命中原因筛选（按规则只看哪一类） ----------------
 * 一张照片可同时命中多条规则：筛选语义 = 「命中含被选规则」，多选并集；
 * 「全部」= 不筛。勾选删除不受筛选影响（全选/删除操作始终作用于当前可见集）。
 */
const reasonFilter = ref<Set<string>>(new Set());

function toggleReasonFilter(key: string) {
  const next = new Set(reasonFilter.value);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  reasonFilter.value = next;
}

/** 每条规则的命中张数（徽章上的计数；判定/筛选状态变化即重算，两千张也是内存遍历） */
const reasonCounts = computed<Record<string, number>>(() => {
  const counts: Record<string, number> = {};
  for (const h of store.hits) {
    for (const r of h.reasons) counts[r] = (counts[r] ?? 0) + 1;
  }
  return counts;
});

/** 应用筛选后的命中列表（补测中的 30 条预览同样先过筛选） */
const filteredHits = computed(() => {
  if (!reasonFilter.value.size) return store.hits;
  return store.hits.filter((h) => h.reasons.some((r) => reasonFilter.value.has(r)));
});

const shownHits = computed(() =>
  store.running && filteredHits.value.length > RUNNING_PREVIEW
    ? filteredHits.value.slice(0, RUNNING_PREVIEW)
    : filteredHits.value,
);
const hiddenHits = computed(() => filteredHits.value.length - shownHits.value.length);

const readoutItems = computed<ReadoutItem[]>(() => {
  const r = report.value;
  return [
    {
      label: "疑似废片",
      value: r ? r.total : store.running ? "…" : "—",
      unit: "张",
      tone: r && r.total > 0 ? "alert" : undefined,
      foot: r
        ? `参评 ${r.scanned} 张 · 排除截图与文字类`
        : store.running
          ? "判定中，结果会边补边变准"
          : "勾选规则后运行判定",
    },
    {
      label: "已勾选",
      value: store.selectedCount,
      unit: "张",
      foot: store.selectedCount ? "二次确认后移入回收站" : "默认全勾，逐张可取消",
    },
    {
      label: "缺指标",
      value: r ? r.missing_metrics : store.missingCount,
      unit: "张",
      tone: (r ? r.missing_metrics : store.missingCount) > 0 ? "warn" : undefined,
      foot: store.running
        ? "正在自动补测，无需手动操作"
        : "开始判定会自动补测，不用另外跑一遍",
    },
    {
      label: "判定耗时",
      value: r && !store.running ? `${(r.elapsed_ms / 1000).toFixed(1)}s` : "—",
      foot: store.running
        ? "可停止，也可切到其他页面，任务在后台继续"
        : "只读入库指标 + 按需补测",
    },
  ];
});

/* ---------------- 动作 ---------------- */

/** 开跑：判定 + 自动补测（后台执行，可停止） */
function start() {
  void store
    .run()
    .then((o) => {
      if (!o) {
        if (store.error) notify.error("判定失败", store.error);
        return;
      }
      if (o.cancelled) {
        notify.info(
          "已停止",
          `已补上 ${o.filled} 张，当前命中 ${o.report.total} 张；再次点「开始判定」会接着补剩下的`,
        );
        return;
      }
      if (!o.report.total) {
        notify.info("判定完成", "按当前规则没有发现疑似废片");
        return;
      }
      const extra = o.filled > 0 ? `，补测了 ${o.filled} 张的质量指标` : "";
      notify.success("判定完成", `命中 ${o.report.total} 张疑似废片，已默认全勾${extra}`);
    })
    .catch((e) => notify.error("判定失败", String(e)));
}

/** 停止本轮（已补上的指标保留，结果按已补上的口径给出） */
function stop() {
  void store.stop();
}

/* 「缺指标」提示里的跳转：仍在本模块（页内切到全局扫描分区），不跨模块导航 */
function goScan() {
  router.replace({ path: "/scan", query: { tab: "global" } }).catch(() => {});
}

/* 面板挂载时查一次缺指标数量 */
onMounted(() => {
  void store.refreshMissingCount();
});

/* ---------------- 删除（二次确认） ---------------- */
const askDelete = ref(false);

const dialogMessage = computed(() => {
  const n = store.selectedCount;
  return `将把已勾选的 ${n} 张照片移入系统回收站，同时清理缩略图缓存、扫描记录与人脸数据（本地记录一并清除）。\n回收站里的文件可再恢复；建议逐张确认后再操作。`;
});

async function confirmDelete() {
  askDelete.value = false;
  const outcome = await store.deleteSelectedToTrash();
  if (!outcome) {
    if (store.error) notify.error("删除失败", store.error);
    return;
  }
  if (outcome.failed > 0) {
    notify.warning(
      "部分未删除",
      `${outcome.failed} 张处理失败（可能文件已被移动或占用），已保留在列表里可重试`,
    );
  } else {
    notify.success("已移入回收站", `共处理 ${outcome.deleted} 张，本地记录已级联清除`);
  }
}

/* 命中原因 → 中文徽章文案 */
function reasonLabel(reason: string): string {
  return JUNK_RULE_LABELS[reason as keyof JunkRules] ?? reason;
}

function metricText(h: { sharpness: number | null; avg_luma: number | null; face_blur_avg: number | null; eyes_closed_ratio: number | null }): string {
  const parts: string[] = [];
  parts.push(`清晰度 ${h.sharpness != null ? h.sharpness.toFixed(0) : "未测"}`);
  parts.push(`亮度 ${h.avg_luma != null ? h.avg_luma.toFixed(0) : "未测"}`);
  if (h.face_blur_avg != null) parts.push(`人脸 ${h.face_blur_avg.toFixed(0)}`);
  if (h.eyes_closed_ratio != null) parts.push(`闭眼 ${(h.eyes_closed_ratio * 100).toFixed(0)}%`);
  return parts.join(" · ");
}

/* ---------------- 大图预览（复用全站同一个灯箱，与 DedupePanel 同范式） ---------------- */
const previewOpen = ref(false);
const previewIndex = ref(0);
/** 灯箱序列 = 当前命中列表（可左右翻页逐张确认）；albumId 供 ensure_photo_scanned 兜底 */
const previewPhotos = computed(() =>
  shownHits.value.map((h) => ({ path: h.path, albumId: h.album_id ?? null })),
);

function openPreview(path: string) {
  const idx = shownHits.value.findIndex((h) => h.path === path);
  previewIndex.value = idx < 0 ? 0 : idx;
  previewOpen.value = true;
}

/* 结果清空 / 重跑时关掉灯箱（否则会在旧列表上翻页） */
watch(
  () => store.hits.length,
  (n) => {
    if (n === 0) previewOpen.value = false;
  },
);

/* ---------------- 网格格子缩放（与 PhotoGrid / PersonGallery 同一套范式） ----------------
 * 桶 grid_junk 独立一份：废片是「看图选片」场景，默认给大格；主图库等处的档位不互串。
 * clamp [96, 320] 与 PhotoZoomBar 默认 min/max 一致 —— 320 以上是 256px 缓存的纯插值糊图。
 */
const JUNK_CELL_DEFAULT = 132;
const { params: rememberedCell, resetToDefault } = useRememberedParams(
  "grid_junk",
  { cellSize: JUNK_CELL_DEFAULT },
  { clamp: { cellSize: [96, 320] } },
);
const cellSize = toRef(rememberedCell, "cellSize");

function resetCell() {
  if (cellSize.value !== JUNK_CELL_DEFAULT) resetToDefault();
}

/** PhotoZoomBar 模板引用（Ctrl+滚轮复用同一套档位步进） */
const zoomBarRef = ref<InstanceType<typeof PhotoZoomBar> | null>(null);

/** Ctrl+滚轮调整格子尺寸（与缩放条同档位；preventDefault 拦住 WebView2 页面缩放） */
function onGridWheel(e: WheelEvent) {
  if (!e.ctrlKey) return;
  e.preventDefault();
  zoomBarRef.value?.stepGear(e.deltaY < 0 ? 1 : -1);
}

/* 结果清空时收起确认框 */
watch(
  () => store.hits.length,
  (n) => {
    if (n === 0) askDelete.value = false;
  },
);
</script>

<template>
  <ScanShell
    title="图片扫描"
    :status="panelStatus"
    :status-tone="panelStatusTone"
    :meta="panelMeta"
    desc="按规则找疑似废片：失焦 / 过暗 / 人物闭眼；截图与文字类自动排除。判定只读入库指标，改规则秒级重跑；点卡片可看大图。"
    :tail="panelTail"
    :tabs="scanModuleTabs()"
    active="junk"
    @pick="(k) => router.push({ path: '/scan', query: { tab: k } })"
  >
    <template #readout>
      <ReadoutStrip :items="readoutItems" layout="stacked" />
    </template>

    <section class="jp">
      <!-- ① 废片规则条（.slip 纸片，与 DedupePanel 判据条同规格） -->
      <div class="jp-criteria slip">
        <span class="jpc-title">废片规则</span>
        <label
          v-for="k in ruleKeys"
          :key="k"
          class="jp-switch"
          :title="JUNK_RULE_HINTS[k]"
        >
          <input
            type="checkbox"
            :checked="store.rules[k]"
            :disabled="store.running"
            @change="store.setRule(k, ($event.target as HTMLInputElement).checked)"
          />
          {{ JUNK_RULE_LABELS[k] }}
        </label>
        <span class="jpc-sp" />
        <button v-if="hasResult && !store.running" class="jp-mini" @click="store.reset()">清空结果</button>
        <button
          v-if="!store.running"
          class="jp-btn-primary"
          :disabled="!canScan || !store.anyRule"
          :title="store.deleting ? '正在删除已勾选的照片，完成后即可重新判定' : '按勾选规则判定全库；缺指标的会当场自动补测'"
          @click="start"
        >
          {{ store.deleting ? "删除处理中…" : "开始判定" }}
        </button>
        <button v-else class="jp-btn-primary" disabled>
          {{ store.stopping ? "停止中…" : "判定中…" }}
        </button>
        <p class="jpc-hint">
          点一次就出结果：先按已入库的质量指标判一遍（秒级），缺指标的会当场自动补测，命中数边补边长；
          全程可停止，也可切到其他页面，任务在后台继续。
        </p>
      </div>

      <!-- ② 判定 + 补测进度（一个进度条管到底：影调 / 人脸 两条腿各自并行） -->
      <div v-if="store.running" class="jp-progress jp-progress-run">
        <div class="jp-progress-head">
          <span class="jp-stage">{{ store.stage === "judge" ? "先行判定" : "补测指标" }}</span>
          <span class="jp-progress-text">{{ store.message }}</span>
          <span class="jp-progress-num">
            {{ store.total > 0 ? `${store.done} / ${store.total} · ${store.percent}%` : "" }}
          </span>
          <button class="jp-mini" :disabled="store.stopping" @click="stop">
            {{ store.stopping ? "停止中…" : "停止" }}
          </button>
        </div>
        <div class="jp-bar">
          <i
            :class="{ 'is-indeterminate': store.total <= 0 }"
            :style="store.total > 0 ? { transform: `scaleX(${store.percent / 100})` } : undefined"
          />
        </div>
        <p class="jp-progress-hint">
          <template v-if="store.toneTotal > 0">影调 {{ store.toneDone }}/{{ store.toneTotal }}（本地解码）</template>
          <template v-if="store.toneTotal > 0 && store.faceTotal > 0"> · </template>
          <template v-if="store.faceTotal > 0">人物指标 {{ store.faceDone }}/{{ store.faceTotal }}（AI 通道）</template>
          <template v-if="store.toneTotal === 0 && store.faceTotal === 0">正在准备补测队列…</template>
          <template v-if="store.filled > 0"> · 已补 {{ store.filled }} 张</template>
          <template v-if="store.faceTotal === 0 && store.toneTotal > 0"> · 本轮不需要 AI，只跑本地影调腿</template>
        </p>
      </div>

      <!-- ② 删除进度（移入回收站是批量磁盘操作，必须让用户看见"还在动"） -->
      <div v-if="store.deleting && store.deleteTotal > 0" class="jp-progress jp-progress-del">
        <div class="jp-progress-head">
          <span class="jp-stage">移入回收站</span>
          <span class="jp-progress-text">
            正在处理 {{ store.deleteDone }} / {{ store.deleteTotal }} 张（成功
            {{ store.deleteOk }} · 失败 {{ store.deleteFailed }}）
          </span>
          <span class="jp-progress-num">{{ deletePercent }}%</span>
        </div>
        <div class="jp-bar"><i :style="{ transform: `scaleX(${deletePercent / 100})` }" /></div>
      </div>

      <!-- ②b 状态条 -->
      <div v-if="store.error" class="jp-error">
        <span>{{ store.error }}</span>
        <button class="jp-mini" @click="store.error = ''">知道了</button>
      </div>

      <div
        v-if="hasResult && report && report.missing_metrics > 0 && !store.running"
        class="jp-warn"
      >
        <span>
          有 <b>{{ report.missing_metrics }}</b> 张照片仍缺质量指标（文件不可读，或上一轮被停止），这几张本次未参与判定。
        </span>
        <button class="jp-mini" @click="start">继续补测</button>
        <button class="jp-mini" @click="goScan">去全局扫描</button>
      </div>

      <!-- ③ 结果卡（.slip 纸片） -->
      <div v-if="store.hits.length" class="jp-board slip">
        <header class="jp-head">
          <div class="jp-head-main">
            <h2 class="jp-title">疑似废片</h2>
            <span class="jp-meta">
              {{ reasonFilter.size ? `${filteredHits.length} / ${store.hits.length} 张` : `${store.hits.length} 张` }}
              · 勾选后批量处理
            </span>
          </div>
          <!-- 格子缩放（Ctrl+滚轮同步步进档位，与 PhotoGrid 同款） -->
          <PhotoZoomBar
            ref="zoomBarRef"
            v-model="cellSize"
            :min="96"
            :max="320"
            :disabled="!store.hits.length"
            @reset="resetCell"
          />
          <span class="jp-tag" :class="{ 'is-on': store.selectedCount > 0 }">
            已选 {{ store.selectedCount }} 张
          </span>
        </header>

        <!-- 按命中原因筛选（珍珠玻璃·仪器化语汇：chip = 可点读数，计数 tabular-nums）。
             一条 = 一类废片；多选并集；点同一个再点一次取消。
             计数随判定边补边长；补测结束后才可能出现（有 hits 就有 reasons）。 -->
        <div class="jp-reasons" role="group" aria-label="按命中原因筛选">
          <button
            class="jr-chip"
            :class="{ 'is-on': reasonFilter.size === 0 }"
            :disabled="store.running"
            @click="reasonFilter = new Set()"
          >
            <span class="jr-label">全部</span>
            <span class="jr-n">{{ store.hits.length }}</span>
          </button>
          <span class="jr-sp" />
          <button
            v-for="k in ruleKeys"
            :key="k"
            class="jr-chip"
            :class="{ 'is-on': reasonFilter.has(k), 'is-zero': !(reasonCounts[k] ?? 0) }"
            :disabled="store.running"
            :title="JUNK_RULE_HINTS[k]"
            @click="toggleReasonFilter(k)"
          >
            <span class="jr-label">{{ JUNK_RULE_LABELS[k] }}</span>
            <span class="jr-n">{{ reasonCounts[k] ?? 0 }}</span>
            <!-- 状态双通道（不可只靠颜色）：命中数 > 0 时给一个实心圆点 -->
            <i v-if="reasonCounts[k]" class="jr-dot" aria-hidden="true" />
          </button>
        </div>

        <div ref="listEl" class="hit-grid" :style="{ gridTemplateColumns: `repeat(auto-fill, minmax(${cellSize}px, 1fr))` }" @wheel="onGridWheel">
          <div
            v-for="h in shownHits"
            :key="h.path"
            :ref="(el) => setRowEl(h.path, el)"
            class="hit-card"
            :class="{ 'is-selected': store.isSelected(h.path) }"
            :title="`${h.file_name}\n${h.parent_dir || '位置未知'}\n指标：${metricText(h)}\n点击看大图，勾选框决定是否删除`"
            @click="openPreview(h.path)"
          >
            <span class="hit-thumb">
              <img v-if="thumbSrc(h.path)" :src="thumbSrc(h.path)" alt="" loading="lazy" />
              <span v-else class="hit-noimg">{{ (!h.file_name ? "?" : h.file_name.slice(0, 1)).toUpperCase() }}</span>
              <!-- 勾选框 stop 冒泡：点它只改勾选，不开灯箱 -->
              <input
                type="checkbox"
                class="row-check"
                :checked="store.isSelected(h.path)"
                :disabled="store.deleting"
                :aria-label="`选择 ${h.file_name}`"
                @click.stop
                @change="store.toggle(h.path)"
              />
              <span v-if="store.isSelected(h.path)" class="hit-pick">已选</span>
            </span>
            <span class="hit-card-main">
              <span class="hit-name" :title="h.path">{{ h.file_name }}</span>
              <span class="hit-metrics">{{ metricText(h) }}</span>
            </span>
            <span class="hit-reasons">
              <span v-for="r in h.reasons" :key="r" class="jp-badge">{{ reasonLabel(r) }}</span>
            </span>
          </div>
        </div>

        <p v-if="hiddenHits > 0" class="jp-more">
          判定中先列前 {{ shownHits.length }} 张{{ reasonFilter.size ? `（筛选后共 ${filteredHits.length} 张）` : "" }} —— 结束后显示全部；
          勾选/删除不受影响。
        </p>

        <!-- 底部常驻操作条：先读数后动作（全选口径 = 当前筛选可见集） -->
        <div class="foot-bar">
          <span class="foot-read">
            已选 <b>{{ store.selectedCount }}</b> 张
            <template v-if="reasonFilter.size"> · 可见 {{ filteredHits.length }} 张</template>
          </span>
          <span class="foot-sp" />
          <button
            class="jp-mini"
            :disabled="store.deleting"
            @click="reasonFilter.size ? store.selectVisible(filteredHits.map((h) => h.path)) : store.selectAll()"
          >
            {{ reasonFilter.size ? "全选可见" : "全选" }}
          </button>
          <button class="jp-mini" :disabled="store.deleting" @click="store.clearSelection()">全不选</button>
          <button class="jp-btn-danger-soft" :disabled="!store.canDelete" @click="askDelete = true">
            移入回收站
          </button>
        </div>
      </div>

      <!-- ④ 空态 -->
      <EmptyState
        v-else-if="hasResult"
        icon="🌤️"
        title="没有发现疑似废片"
        description="按当前勾选的规则全库筛查未命中；想放宽口径可以多勾几条规则再跑一次。"
      />
      <EmptyState
        v-else-if="!store.running"
        icon="🎞️"
        title="先勾规则，再判定"
        description="点一次就出结果：先按已入库的质量指标判一遍（秒级），缺指标的当场自动补测，命中数边补边长。"
      />
    </section>
  </ScanShell>

  <ConfirmDialog
    :visible="askDelete"
    title="移入回收站"
    :message="dialogMessage"
    confirm-text="移入回收站"
    @confirm="confirmDelete"
    @cancel="askDelete = false"
  />

  <!-- 大图预览（与时间线 / 相册详情 / 去重面板同一个灯箱） -->
  <PhotoLightbox
    v-if="previewOpen"
    :photos="previewPhotos"
    :index="previewIndex"
    @close="previewOpen = false"
  />
</template>

<style scoped>
/* 颜色只走令牌（--fg* / --rule / --hover / --brand* / --c-danger / --red / --badge-ink），
   不写死十六进制 —— 与 GlobalScanPanel 同一条纪律，深浅主题与预设都能跟着变。 */
.jp {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-height: 0;
  flex: 1;
}

/* ── ① 废片规则条（与 .dp-criteria 同规格）──────────────────────────── */
.jp-criteria {
  flex: none;
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-radius: 12px;
}
.jpc-title {
  font-size: 13px;
  font-weight: 690;
  letter-spacing: -0.012em;
  color: var(--fg);
  white-space: nowrap;
}
.jp-switch {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--fg);
  cursor: pointer;
  min-height: 24px;
  white-space: nowrap;
}
.jp-switch input {
  width: 15px;
  height: 15px;
  accent-color: var(--brand);
  cursor: pointer;
}
.jpc-sp {
  flex: 1;
}
.jpc-hint {
  flex-basis: 100%;
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--fg-2);
}

/* 按钮：只在本组件内定义，不改全站 .btn */
.jp-mini {
  border: 1px solid var(--rule);
  background: transparent;
  color: var(--fg-2);
  border-radius: 7px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  min-height: 28px;
  white-space: nowrap;
}
.jp-mini:hover:not(:disabled) {
  color: var(--fg);
  background: var(--hover);
}
.jp-mini:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
/* 主操作：实心琥珀（与 .gs-btn-primary 同款，整块面板唯一一个） */
.jp-btn-primary {
  display: inline-flex;
  align-items: center;
  height: 34px;
  padding: 0 16px;
  border-radius: 8px;
  border: 1px solid var(--brand);
  background: var(--brand);
  color: var(--on-brand);
  font-size: 12.5px;
  font-weight: 680;
  letter-spacing: 0.01em;
  cursor: pointer;
  white-space: nowrap;
  box-shadow: 0 6px 16px -10px color-mix(in srgb, var(--brand) 80%, transparent);
}
.jp-btn-primary:hover:not(:disabled) {
  background: color-mix(in srgb, var(--brand) 86%, var(--fg));
}
.jp-btn-primary:disabled {
  opacity: 0.45;
  cursor: not-allowed;
  box-shadow: none;
}
/* 回收站：软红。破坏性动作但不抢主操作的位置（与 .dp-danger-soft 同款） */
.jp-btn-danger-soft {
  height: 30px;
  padding: 0 12px;
  border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--c-danger) 28%, transparent);
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
  color: var(--c-danger);
  font-size: var(--fs-body, 12.5px);
  font-weight: 620;
  cursor: pointer;
  white-space: nowrap;
}
.jp-btn-danger-soft:hover:not(:disabled) {
  background: color-mix(in srgb, var(--c-danger) 18%, transparent);
}
.jp-btn-danger-soft:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

/* ── ② 删除进度（与 .dp-progress-del 同规格）────────────────────────── */
.jp-progress {
  flex: none;
  border: 1px solid var(--rule);
  border-radius: 12px;
  padding: 10px 14px;
  background: color-mix(in srgb, var(--fg) 3%, transparent);
}
.jp-progress-head {
  display: flex;
  gap: 10px;
  align-items: baseline;
  font-size: 12.5px;
  color: var(--fg-2);
  margin-bottom: 8px;
}
.jp-stage {
  color: var(--fg);
  font-weight: var(--fw-em);
}
.jp-progress-text {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.jp-progress-num {
  font-variant-numeric: tabular-nums;
}
.jp-bar {
  height: 6px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--fg) 12%, transparent);
  overflow: hidden;
}
.jp-bar i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--brand);
  /* 进度填充用 transform scaleX 而非 width：不触发布局（设计系统「只动 transform/opacity」）。
     transform-origin 锁左缘，宽度变化由外层 inline style 的 scaleX 值表达。 */
  transform-origin: 0 50%;
  transition: transform var(--dur-2);
}
.jp-progress-del {
  border-color: color-mix(in srgb, var(--c-danger) 45%, transparent);
  background: color-mix(in srgb, var(--c-danger) 6%, transparent);
}
.jp-progress-del .jp-bar i {
  background: var(--c-danger);
}
/* 补测进度：琥珀（正常推进，不是危险操作） */
.jp-progress-run {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.jp-progress-run .jp-progress-head {
  flex-wrap: wrap;
}
.jp-progress-run .jp-progress-num {
  font-family: var(--font-mono, ui-monospace, monospace);
  color: var(--brand-ink);
  font-weight: 640;
}
.jp-progress-hint {
  margin: 7px 0 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--fg-2);
}
/* 不确定态（还在收集候选、总数未知）：滑动的琥珀条，不给假进度。
   用 translateX 而不是 margin-left —— margin 每帧都触发重排，一条进度条就能把
   主线程咬住十几个百分点（BUG-2026-1205-006 的实测现场）；translateX 只走合成器。
   位移百分比是**自身宽度**的百分比：条宽 35%，扫过整条需 100/0.35 ≈ 286%。 */
.jp-bar i.is-indeterminate {
  width: 35%;
  transform: none;
  animation: jp-indeterminate 1.1s ease-in-out infinite;
}
@keyframes jp-indeterminate {
  0% { transform: translateX(-100%); }
  100% { transform: translateX(286%); }
}

/* 错误 / 警示（与 .dp-error / .dp-warn 同规格） */
.jp-error {
  flex: none;
  display: flex;
  align-items: center;
  gap: 12px;
  border: 1px solid color-mix(in srgb, var(--c-danger) 45%, transparent);
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
  color: var(--color-danger-text, var(--c-danger));
  border-radius: 10px;
  padding: 9px 12px;
  font-size: 12.5px;
}
.jp-error span {
  flex: 1;
}
.jp-warn {
  flex: none;
  display: flex;
  align-items: center;
  gap: 12px;
  border: 1px solid color-mix(in srgb, var(--color-warning, #c07a00) 40%, transparent);
  background: color-mix(in srgb, var(--color-warning, #c07a00) 10%, transparent);
  border-radius: 10px;
  padding: 9px 12px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--fg);
}
.jp-warn > span {
  flex: 1;
}
.jp-warn b {
  color: var(--fg);
  font-weight: 660;
  font-variant-numeric: tabular-nums;
}

/* ── ③ 结果卡（与 .dp-card 同骨架）────────────────────────────────────── */
.jp-board {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 13px 16px;
  border-radius: 14px;
}
.jp-head {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}
.jp-head-main {
  display: flex;
  align-items: baseline;
  gap: 9px;
  min-width: 0;
}
.jp-title {
  margin: 0;
  font-size: 14px;
  font-weight: 690;
  letter-spacing: -0.012em;
  white-space: nowrap;
  color: var(--fg);
}
.jp-meta {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
/* 「已选 N 张」小胶囊：有勾选时琥珀面墨，平时中性（与 .dp-tag 同款） */
.jp-tag {
  display: inline-flex;
  align-items: center;
  height: 21px;
  padding: 0 9px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  color: var(--fg-2);
  background: var(--hover);
  font-variant-numeric: tabular-nums;
}
.jp-tag.is-on {
  color: var(--brand-ink);
  background: var(--brand-soft);
}

/* ── 按命中原因筛选（chip 条 = 珍珠玻璃「仪器化读数」语汇）────────────────
   每个 chip 回答「这类命中了多少张」，计数是读数不是装饰：
   · 计数 tabular-nums + mono（数值口径），0 计数整 chip 退一档（is-zero）
   · 状态双通道：命中 > 0 有实心圆点，不只靠颜色
   · 语义色：命中徽章是软红面（危险/淘汰），规则 chip 选中沿用同一语义——
     「全部」选中用中性面（它是视图开关，不是危险操作） */
.jp-reasons {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.jr-sp {
  flex: 1;
}
.jr-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 28px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid var(--rule);
  background: transparent;
  color: var(--fg-2);
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
}
.jr-label {
  font-weight: 570;
}
.jr-chip:hover:not(:disabled) {
  color: var(--fg);
  background: var(--hover);
}
.jr-chip:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
/* 0 命中的规则：整 chip 退一档（读数是 0 就不抢注意） */
.jr-chip.is-zero {
  color: var(--fg-3, var(--fg-2));
  border-style: dashed;
}
/* 「全部」选中：中性面墨（视图开关，不是危险操作） */
.jr-chip.is-on {
  color: var(--fg);
  background: var(--hover);
  border-color: color-mix(in srgb, var(--fg) 30%, var(--rule));
  box-shadow: inset 0 1px 0 color-mix(in srgb, var(--fg) 6%, transparent);
}
.jr-chip.is-on .jr-label {
  font-weight: 660;
}
/* 具体规则选中：软红面（与命中徽章同语义，选它 = 只看这类要删的） */
.jr-chip.is-on:not(:first-child) {
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 12%, transparent);
  border-color: color-mix(in srgb, var(--c-danger) 40%, transparent);
}
/* 读数：mono + tabular-nums（仪器化纪律），比标签略小一档 */
.jr-n {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  font-weight: 640;
  color: inherit;
  opacity: 0.78;
}
/* 状态第二通道：命中 > 0 的实心圆点（颜色之外的表达，验收清单硬指标） */
.jr-dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: currentColor;
  flex: none;
}

/* 列表：唯一滚动区（min-height 下限防矮窗压扁，结论迁移自 BUG-2026-1202-003）。
   列宽由内联 style 的 cellSize 驱动（PhotoZoomBar / Ctrl+滚轮），这里不再写死。 */
.hit-grid {
  flex: 1;
  min-height: 120px;
  overflow-y: auto;
  overscroll-behavior: contain;
  display: grid;
  gap: 10px;
  align-content: start;
  padding: 2px;
}
.jp-more {
  margin: 8px 2px 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-text-3);
}
/* 卡片：缩略图为主体（看图选片），信息与徽章压在下方；整卡可点开灯箱。
   contain-intrinsic-size 跟 cellSize 走（宽 + 卡片余量），小格大格占位都准。 */
.hit-card {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 6px;
  border-radius: 10px;
  border: 1px solid var(--rule);
  background: color-mix(in srgb, var(--fg) 2%, transparent);
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
  /* FEAT-237b：结果会边补边长（可能上千行）。content-visibility 让浏览器跳过
     视屏外卡的布局与绘制；卡高由缩略图撑起，占位估值 = 宽 × 3/4 + 信息两行。 */
  content-visibility: auto;
  contain-intrinsic-size: auto calc((v-bind(cellSize) * 0.75px) + 42px);
}
.hit-card:hover {
  background: var(--hover);
  border-color: color-mix(in srgb, var(--brand) 40%, var(--rule));
}
.hit-card.is-selected {
  background: var(--brand-soft);
  border-color: var(--brand);
  box-shadow: 0 0 0 1px var(--brand) inset;
}
.row-check {
  width: 15px;
  height: 15px;
  accent-color: var(--brand);
  cursor: pointer;
  flex: none;
  margin: 0;
}
.row-check:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}
/* 缩略图容器：3:2 近似比例 + 勾选角标浮层 */
.hit-thumb {
  position: relative;
  display: block;
  width: 100%;
  aspect-ratio: 4 / 3;
  border-radius: 7px;
  overflow: hidden;
  background: var(--hover);
  box-shadow: inset 0 0 0 1px var(--rule);
}
.hit-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.hit-thumb .row-check {
  position: absolute;
  top: 6px;
  left: 6px;
  z-index: 2;
  /* 勾选框加个底衬，浅色图上不至于看不见 */
  background: color-mix(in srgb, var(--fg) 55%, transparent);
  border-radius: 4px;
  padding: 1px;
}
.hit-pick {
  position: absolute;
  right: 6px;
  top: 6px;
  z-index: 2;
  font-size: 10px;
  font-weight: 650;
  color: var(--brand-ink);
  background: var(--brand-soft);
  border-radius: 999px;
  padding: 1px 6px;
  pointer-events: none;
}
.hit-noimg {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  font-size: 18px;
  font-weight: 600;
  color: color-mix(in srgb, var(--fg) 40%, transparent);
}
.hit-card-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.hit-name {
  font-size: 12px;
  font-weight: 630;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  color: var(--fg);
}
/* 指标读数：mono + tabular-nums（数据口径，不是装饰） */
.hit-metrics {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.hit-reasons {
  display: flex;
  gap: 5px;
  flex-wrap: wrap;
  flex: none;
}
/* 命中徽章：软红面（语义 = 危险/淘汰），文字用 --c-danger 保证对比 */
.jp-badge {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 650;
  white-space: nowrap;
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 12%, transparent);
}

/* 底部常驻操作条（与 .foot-bar 同规格） */
.foot-bar {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding-top: 10px;
  margin-top: auto;
  border-top: 1px solid var(--rule);
}
.foot-read {
  font-size: 12px;
  color: var(--fg-2);
  white-space: nowrap;
}
.foot-read b {
  color: var(--fg);
  font-weight: 660;
  font-variant-numeric: tabular-nums;
}
.foot-sp {
  flex: 1;
}

/* ── 窄屏 ─────────────────────────────────────────────────────────────── */
@media (max-width: 900px) {
  .jp-criteria {
    padding: 10px 12px;
    gap: 10px;
  }
  .jpc-hint {
    display: none;
  }
  .hit-grid {
    gap: 8px;
  }
}
</style>
