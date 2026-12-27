<script setup lang="ts">
/**
 * 全局照片扫描入库（FEAT-038，FEAT-SCAN-2026-12 按效果图重排）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 本版结构（对应 design/redesign-2026-12/scan-tool-mockup 的 ?tab=global）
 * ──────────────────────────────────────────────────────────────────────────
 *   ScanShell（外壳：页头 + tab 条）
 *   ├─ 读数条（ReadoutStrip，5 格）
 *   └─ 左右分栏板（2026-12-02 按用户要求重排：左列表 / 右任务态）
 *      · 左：可勾选的扫描源（全选 / 反选 / 过滤 + 相册列表 + 扫描内容）
 *      · 右：当前任务（进度环 + 当前相册 + 五项读数含速度 + 全量队列）
 *        任务动作（暂停 / 停止 / 清除记录）坐在右栏页头，只作用于这条任务。
 *
 * 为什么暂停/停止放在任务卡头（用户明确要求）：
 *   挂在面板页头上时，它们在「重复清理」「入库体检」页里仍然可见，
 *   而那两个页根本没有“扫描任务”可暂停 —— 位置本身就是错的。
 *
 * 暂停的语义（见 stores/content.ts 的 `paused` 注释）：
 *   当前相册跑完 → 停在下一个相册之前 → 继续从断点接着跑。
 *   不改任何 item 状态；停止才会把剩余相册标成 stopped 并结束。
 *
 * 原有交互**一个不少**：
 *   勾选 / 全选 / 反选 / 按名称路径过滤 / 四种扫描类型 / 覆盖与增量二选一确认 /
 *   开始 / 停止 / 暂停 / 继续 / 清除记录 / 总进度 + 当前相册照片级进度 /
 *   逐相册状态表（含备注与失败原因）/ 完成汇总 / 性能设置弹窗 / 模型缺失弹窗。
 */
import { computed, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { useAlbumStore } from "../stores/album";
import { useContentStore } from "../stores/content";
import type { GlobalScanItem, GlobalScanItemStatus } from "../stores/content";
import { useNotify } from "../composables/useNotify";
import PerfSettingsDialog from "./settings/PerfSettingsDialog.vue";
import ModelMissingDialog from "./settings/ModelMissingDialog.vue";
import ConfirmDialog from "./ConfirmDialog.vue";
import ScanShell from "./scan/ScanShell.vue";
import ReadoutStrip, { type ReadoutItem } from "./ui/ReadoutStrip.vue";
import { SCAN_MODE_TITLE, SCAN_MODE_TIP } from "../utils/scanModeTip";
import { scanItemNote, type ScanItemNote } from "../utils/scanItemNote";
import { nextScanSpeed, type SpeedState } from "../utils/scanSpeed";
import { scanModuleTabs, type ScanSectionKey } from "../utils/scanModuleTabs";

const emit = defineEmits<{ pick: [key: ScanSectionKey | string] }>();

const albumStore = useAlbumStore();
const contentStore = useContentStore();
const notify = useNotify();
const router = useRouter();
const route = useRoute();

/** 性能设置弹窗 */
const perfOpen = ref(false);

/* ---------------- 任务状态（来自 store，脱离组件存活） ---------------- */
const job = computed(() => contentStore.globalScanJob);
const running = computed(() => job.value.running);
const stopping = computed(() => job.value.stopping);
const paused = computed(() => job.value.paused);
const items = computed(() => job.value.items);

/* 扫描报「缺少模型文件」时自动弹下载窗（同一段报错只弹一次） */
const modelDialogOpen = ref(false);
const modelDialogReason = ref<"face" | "ocr" | "det">("face");
const modelMissingFiles = ref<string[]>([]);
let lastPromptKey = "";
const MODEL_MISSING_RE = /缺少模型文件|模型未下载|模型缺失|模型文件不完整|未找到模型/;

watch(
  () => [job.value.error, ...items.value.map((i) => i.error)].join("\n"),
  (text) => {
    if (!text || !MODEL_MISSING_RE.test(text) || text === lastPromptKey) return;
    lastPromptKey = text;
    modelDialogReason.value = /yolov8n|人物检测/i.test(text)
      ? "det"
      : /paddleocr|ocr/i.test(text)
        ? "ocr"
        : "face";
    modelMissingFiles.value = [...new Set(text.match(/[\w.-]+\.onnx/gi) ?? [])];
    modelDialogOpen.value = true;
  },
);

/* ---------------- 相册勾选 ---------------- */
const albums = computed(() => albumStore.albums);
const albumsLoading = computed(() => albumStore.isLoading);
const selectedIds = ref<Set<number>>(new Set());

const selectedCount = computed(
  () => albums.value.filter((a) => selectedIds.value.has(a.id)).length,
);
const allSelected = computed(
  () => albums.value.length > 0 && selectedCount.value === albums.value.length,
);
const someSelected = computed(() => selectedCount.value > 0 && !allSelected.value);

function toggleSelectAll() {
  if (running.value) return;
  if (allSelected.value) selectedIds.value = new Set();
  else selectedIds.value = new Set(albums.value.map((a) => a.id));
}
function invertSelection() {
  if (running.value) return;
  const next = new Set<number>();
  for (const a of albums.value) if (!selectedIds.value.has(a.id)) next.add(a.id);
  selectedIds.value = next;
}
function toggleOne(id: number) {
  if (running.value) return;
  const next = new Set(selectedIds.value);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  selectedIds.value = next;
}

/* ---------------- 从入库体检交接过来的相册（?albums=1,2,3） ----------------
   FEAT-233：体检页勾选问题册后跳到这里，落地即勾上，用户只需确认扫描内容。
   参数只作用于「带到本页」这一次：应用后立刻从 URL 移除 —— 否则之后手动取消
   勾选、切分区再回来，会被同一条参数重新覆盖。 */
const pendingSelect = ref<number[] | null>(null);

function readAlbumQuery(): number[] {
  const raw = String(route.query.albums ?? "").trim();
  if (!raw) return [];
  return raw
    .split(/[,，\s]+/)
    .map((s) => Number(s))
    .filter((n) => Number.isInteger(n) && n > 0);
}

function clearAlbumQuery() {
  if (!("albums" in route.query)) return;
  const query = { ...route.query };
  delete query.albums;
  router.replace({ path: route.path, query }).catch(() => {});
}

function applyPendingSelect() {
  const ids = pendingSelect.value;
  if (!ids || !albums.value.length) return;
  pendingSelect.value = null;
  clearAlbumQuery();
  if (running.value) {
    notify.warning("扫描进行中", "这次交接不会改动正在执行的勾选；结束后可重新选择", 4000);
    return;
  }
  const wanted = new Set(ids);
  const hit = albums.value.filter((a) => wanted.has(a.id));
  selectedIds.value = new Set(hit.map((a) => a.id));
  if (hit.length) {
    notify.info(
      "已带上体检选中的相册",
      `扫描源已勾选 ${hit.length} 个相册，确认扫描内容后点「开始扫描」`,
      4000,
    );
  } else {
    notify.warning("选中的相册已不在列表中", "可能已被移除或改名；请重新选择扫描源");
  }
}

watch(
  () => route.query.albums,
  (raw) => {
    if (!raw) return;
    pendingSelect.value = readAlbumQuery();
    applyPendingSelect();
  },
  { immediate: true },
);

/* 相册列表是异步拉的：参数先到、列表后到时，列表到位后再套勾选 */
watch(albums, () => applyPendingSelect());

/** 相册搜索过滤 */
const filterKeyword = ref("");
const filteredAlbums = computed(() => {
  const kw = filterKeyword.value.trim().toLowerCase();
  if (!kw) return albums.value;
  return albums.value.filter(
    (a) => a.name.toLowerCase().includes(kw) || a.path.toLowerCase().includes(kw),
  );
});

/** 已勾选相册的待入库张数（源卡一脚的读数） */
const selectedPhotos = computed(() =>
  albums.value
    .filter((a) => selectedIds.value.has(a.id))
    .reduce((n, a) => n + Math.max(0, (a.photo_count || 0) - (a.scanned_photo_count || 0)), 0),
);

/* ---------------- 扫描设置 ---------------- */
const scanTypes = ref<string[]>(["basic", "tone", "person", "semantic"]);
const scanBatch = computed(() => contentStore.scanBatch);

/**
 * 扫描通道（呈现用，与 scanTypes 的 key 一一对应）
 *
 * 为什么叫「通道」而不是「阶段」：这四项在后端是**并行**跑的（EXIF、影调、
 * 语义向量、人物识别同时开），叫阶段会让人以为要一个个等。效果图上那条
 * 五段步进尺在语义上是错的，这里保留它的版式、换成真实的并行语义。
 */
const SCAN_CHANNELS = [
  { key: "basic", label: "EXIF" },
  { key: "tone", label: "影调" },
  { key: "person", label: "人物·文档" },
  { key: "semantic", label: "语义向量" },
] as const;

/* ---------------- 进度计算 ---------------- */
const finishedCount = computed(
  () => items.value.filter((i) => i.status !== "pending" && i.status !== "running").length,
);
const overallPercent = computed(() =>
  items.value.length === 0
    ? 0
    : Math.round((finishedCount.value / items.value.length) * 100),
);
const currentAlbum = computed(() =>
  job.value.currentIndex >= 0 ? items.value[job.value.currentIndex] : null,
);
const currentProgress = computed(() => job.value.currentProgress);
const currentPercent = computed(() => {
  const p = currentProgress.value;
  if (!p || p.total <= 0) return null;
  return Math.round((p.current / p.total) * 100);
});

/* ---------------- 速度（张/秒） ----------------
   进度事件按批到达（默认 8 张一批），直接算本批间隔会跳成 0 或几十；
   用 utils/scanSpeed 的指数平滑，既有单测也避免每批抖一次。 */
const speed = ref(0);
let speedState: SpeedState = { speed: 0, sample: null };

/** 累计已处理张数 = 已完成相册的 processed + 当前相册已处理张数 */
const processedTotal = computed(
  () =>
    items.value.reduce((n, it) => n + (it.processed || 0), 0) +
    (currentProgress.value?.current ?? 0),
);

watch(
  () => (running.value ? processedTotal.value : -1),
  (n) => {
    if (n < 0) {
      speed.value = 0;
      speedState = { speed: 0, sample: null };
      return;
    }
    speedState = nextScanSpeed(speedState, performance.now(), n);
    speed.value = speedState.speed;
  },
);

/* 暂停时进度不再变化，保留上一个速度读数会让人以为还在跑；直接归零，继续后重新采样 */
watch(paused, (p) => {
  if (!p) return;
  speed.value = 0;
  speedState = { speed: 0, sample: null };
});

/** 「…」= 已开始但还没攒够一个采样窗口；「—」= 没在跑 */
const speedText = computed(() => {
  if (!running.value) return "—";
  return speed.value > 0 ? speed.value.toFixed(1) : "…";
});
const doneCount = computed(() => items.value.filter((i) => i.status === "done").length);
const failedCount = computed(() => items.value.filter((i) => i.status === "failed").length);
const stoppedCount = computed(() => items.value.filter((i) => i.status === "stopped").length);
const pendingCount = computed(() => items.value.filter((i) => i.status === "pending").length);
const totalWritten = computed(() => items.value.reduce((n, i) => n + i.written, 0));
const totalSkipped = computed(() => items.value.reduce((n, i) => n + i.skipped, 0));
const totalFailed = computed(() => items.value.reduce((n, i) => n + i.failed, 0));
const hasSummary = computed(
  () => !running.value && items.value.length > 0 && job.value.finishedAt != null,
);

const STATUS_META: Record<GlobalScanItemStatus, { label: string; cls: string }> = {
  pending: { label: "等待", cls: "st-pending" },
  running: { label: "扫描中", cls: "st-running" },
  done: { label: "完成", cls: "st-done" },
  failed: { label: "失败", cls: "st-failed" },
  stopped: { label: "已停止", cls: "st-stopped" },
};

function itemNote(it: GlobalScanItem): ScanItemNote {
  return scanItemNote(it);
}

/* ---------------- 外壳（ScanShell）用的页头读数 ---------------- */
const panelTabs = computed(() => scanModuleTabs());
const panelStatus = computed(() => {
  if (stopping.value) return "停止中";
  if (paused.value) return "已暂停";
  if (running.value) return "扫描中";
  if (items.value.length) return "已完成";
  return "";
});
const panelStatusTone = computed<"info" | "ok" | "danger" | "neutral">(() => {
  if (stopping.value) return "danger";
  if (paused.value) return "neutral";
  if (running.value) return "info";
  if (items.value.length) return "ok";
  return "neutral";
});
const panelMeta = computed(() => {
  const parts = [`${albums.value.length} 个扫描源`];
  if (running.value) {
    parts.push(`进行中 ${items.value.filter((i) => i.status === "running").length}`);
    parts.push(`排队 ${pendingCount.value}`);
  } else if (items.value.length) {
    parts.push(`上次 ${doneCount.value} 成功`);
    if (failedCount.value) parts.push(`${failedCount.value} 失败`);
  }
  return parts.join(" · ");
});
const panelTail = computed(() =>
  items.value.length
    ? `本轮 ${overallPercent.value}% · ${totalWritten.value}/${items.value.reduce((n, i) => n + i.total, 0)}`
    : "",
);

/** 读数条（5 格，口径：本次任务本身） */
const readoutItems = computed<ReadoutItem[]>(() => {
  const totalTarget = items.value.reduce((n, i) => n + i.total, 0);
  return [
    {
      label: "本次任务",
      value: items.value.length,
      unit: "册",
      foot: items.value.length
        ? `成功 ${doneCount.value} · 失败 ${failedCount.value}`
        : "尚未开始",
    },
    {
      label: "已入库",
      value: totalWritten.value,
      unit: "张",
      foot: totalSkipped.value ? `跳过 ${totalSkipped.value} 张（已最新）` : "本轮写入",
    },
    {
      label: "进度",
      value: overallPercent.value,
      unit: "%",
      foot: `${finishedCount.value} / ${items.value.length} 册已完成`,
    },
    {
      label: "目标照片",
      value: totalTarget,
      unit: "张",
      foot: "各册待扫描张数合计",
    },
    {
      label: "失败文件",
      value: totalFailed.value,
      unit: "个",
      tone: totalFailed.value ? "alert" : undefined,
      foot: totalFailed.value ? "可在下方表格看原因" : "无",
    },
  ];
});

/* ---------------- 启停（+ 暂停/继续） ---------------- */
const modeDialogVisible = ref(false);
function startScan() {
  if (running.value) return;
  const entries = albums.value
    .filter((a) => selectedIds.value.has(a.id))
    .map((a) => ({ id: a.id, name: a.name }));
  if (!entries.length) {
    notify.warning("请先勾选要扫描入库的相册");
    return;
  }
  if (scanTypes.value.length === 0) {
    notify.warning("请至少勾选一项扫描类型");
    return;
  }
  modeDialogVisible.value = true;
}
function launchScan(overwrite: boolean) {
  modeDialogVisible.value = false;
  const entries = albums.value
    .filter((a) => selectedIds.value.has(a.id))
    .map((a) => ({ id: a.id, name: a.name }));
  const ok = contentStore.beginGlobalScan(entries, [...scanTypes.value], scanBatch.value, overwrite);
  if (ok) {
    notify.info(
      "全局扫描已开始",
      `共 ${entries.length} 个相册，后台执行中；离开本页面扫描不中断`,
      4000,
    );
  } else {
    notify.error("无法开始扫描", job.value.error);
  }
}
function pauseScan() {
  if (!running.value) return;
  contentStore.pauseGlobalScan();
  notify.info("已暂停", "当前相册跑完即停在下一个之前，点「继续」从断点接着扫", 3500);
}
function resumeScan() {
  contentStore.resumeGlobalScan();
  notify.info("已继续", "从断点继续扫描剩余相册", 2500);
}
function stopScan() {
  if (!running.value) return;
  contentStore.stopGlobalScan();
  notify.info("正在停止", "当前相册完成后停止，已扫描部分仍会入库", 3500);
}
function clearRecords() {
  if (running.value) return;
  contentStore.clearGlobalScan();
}

onMounted(() => {
  if (!albumStore.albums.length) albumStore.fetchAlbums().catch(() => {});
});

/* ---------------- 添加扫描源 = 去相册管理新建相册 ----------------
 * BUG-FIX：上一版点「添加扫描源」只是 `emit('pick', 'global')` ——
 * 它把「添加」做成了「切到当前分区」，点了完全没反应（用户报的 bug）。
 *
 * 扫描源就是相册（每个扫描源 = 一个本地文件夹相册），所以正确的去处是
 * **相册管理的「新建相册」**。那个入口是 `AlbumList.vue` 里的一个**模态弹窗**
 * （`showCreateDialog`），不在路由上 —— 所以单纯 `push('/albums')` 只能到列表，
 * 用户还得自己再找一次按钮。
 *
 * 这里用 query 深链：`/albums?new=1`，AlbumList 挂载时读这个参数直接打开弹窗。
 * 这与仓库里已有的 `?sort=manual&folder=` 深链是同一套口径。
 */
function addScanSource() {
  router.push({ path: "/albums", query: { new: "1" } }).catch(() => {});
}
</script>
<template>
  <ScanShell
    title="图片扫描"
    :status="panelStatus"
    :status-tone="panelStatusTone"
    :meta="panelMeta"
    desc="勾选扫描源、选择扫描内容后写入内容库；后台执行，离开本页不中断。"
    :tail="panelTail"
    :tabs="panelTabs"
    active="global"
    @pick="(k) => emit('pick', k)"
  >
    <template #readout>
      <ReadoutStrip :items="readoutItems" layout="stacked" />
    </template>

    <!-- ═══ 左右分栏：左边可勾选的扫描源，右边当前任务（进度 + 速度 + 队列） ═══
         2026-12-02 按用户要求重排：去掉最底部的「本次扫描结果」表，
         回到「左列表 / 右任务态」的版式；右栏同时显示扫描速度。 -->
    <div class="gs-board slip">
      <header class="gs-board-head">
        <p class="gs-board-desc">
          勾选要扫描入库的相册（支持全选 / 反选），一次批量执行
          <b>EXIF / 影调 / 人物·文档 / 语义向量</b>；扫描在后台执行，离开本页面不中断。
        </p>
        <div class="gs-board-acts">
          <button
            class="gs-btn gs-btn-secondary"
            type="button"
            title="去相册管理新建一个相册（相册就是扫描源）"
            @click="addScanSource"
          >
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
                 stroke-linecap="round" aria-hidden="true" class="gs-ico-12">
              <path d="M12 5v14M5 12h14" />
            </svg>
            添加扫描源
          </button>
          <button
            class="gs-btn gs-btn-ghost-accent"
            type="button"
            title="GPU 加速 / CPU 线程数 / 语义模型 / 模型下载"
            @click="perfOpen = true"
          >
            <span aria-hidden="true">⚙</span> 性能设置
          </button>
          <button
            class="gs-btn gs-btn-primary gs-btn-lg gs-start-btn"
            type="button"
            :disabled="running || albumsLoading || !selectedCount"
            :title="selectedCount ? '选择覆盖 / 增量后开始' : '请先勾选至少一个扫描源'"
            @click="startScan"
          >
            <svg class="gs-ico-12" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
              <path d="M8 5.2v13.6L19 12z" />
            </svg>
            开始扫描
          </button>
        </div>
      </header>

      <div class="gs-board-body">
        <!-- 左：可勾选的扫描源 -->
        <section class="gs-pane gs-left" aria-label="扫描源">
          <div class="gs-src-tools">
            <label class="gs-check-all" :class="{ 'is-locked': running }">
              <input
                type="checkbox"
                :checked="allSelected"
                :indeterminate.prop="someSelected"
                :disabled="running"
                @change="toggleSelectAll"
              />
              <span>{{ allSelected ? "取消全选" : "全选" }}</span>
            </label>
            <button class="gs-btn-mini" :disabled="running || !albums.length" @click="invertSelection">
              反选
            </button>
            <span class="gs-foot-read">
              已选 <b>{{ selectedCount }}</b> / {{ albums.length }} · 待扫 <b>{{ selectedPhotos }}</b> 张
            </span>
            <span class="gs-spacer"></span>
            <input
              v-model="filterKeyword"
              class="gs-filter"
              placeholder="按名称 / 路径过滤相册…"
              :disabled="running"
              aria-label="按名称或路径过滤相册"
            />
          </div>

          <div class="gs-album-list">
            <p v-if="!filteredAlbums.length" class="gs-empty-tip">
              {{ albums.length ? "没有匹配的相册" : "暂无相册 —— 点上方「添加扫描源」新建一个" }}
            </p>
            <label
              v-for="a in filteredAlbums"
              :key="a.id"
              class="gs-album-row"
              :class="{ 'is-on': selectedIds.has(a.id), 'is-locked': running }"
            >
              <input
                type="checkbox"
                :checked="selectedIds.has(a.id)"
                :disabled="running"
                @change="toggleOne(a.id)"
              />
              <span class="gs-album-ico" aria-hidden="true">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"
                     stroke-linecap="round" stroke-linejoin="round">
                  <path d="M3.5 7.2A2.2 2.2 0 0 1 5.7 5h3.2l1.7 2h7.7a2.2 2.2 0 0 1 2.2 2.2v7.6a2.2 2.2 0 0 1-2.2 2.2H5.7a2.2 2.2 0 0 1-2.2-2.2z" />
                </svg>
              </span>
              <span class="gs-album-main">
                <span class="gs-album-name" :title="a.path">{{ a.name }}</span>
                <span class="gs-album-path" :title="a.path">{{ a.path }}</span>
              </span>
              <span class="gs-album-count">{{ a.photo_count }}</span>
              <span
                class="gs-tag"
                :class="a.scanned_photo_count > 0 ? 'tone-ok' : 'tone-info'"
                :title="a.scanned_photo_count > 0 ? `已入库 ${a.scanned_photo_count}/${a.photo_count} 张` : '尚未入库'"
              >
                <span class="gs-dot"></span>{{ a.scanned_photo_count > 0 ? "已入库" : "未入库" }}
              </span>
            </label>
          </div>

          <div class="gs-kinds">
            <span class="gs-kinds-title">扫描内容</span>
            <div class="gs-kinds-row">
              <label class="gs-kind" :class="{ 'is-on': scanTypes.includes('basic') }">
                <input type="checkbox" value="basic" v-model="scanTypes" :disabled="running" />
                <span>EXIF</span>
              </label>
              <label class="gs-kind" :class="{ 'is-on': scanTypes.includes('tone') }">
                <input type="checkbox" value="tone" v-model="scanTypes" :disabled="running" />
                <span>影调</span>
              </label>
              <label class="gs-kind" :class="{ 'is-on': scanTypes.includes('person') }">
                <input type="checkbox" value="person" v-model="scanTypes" :disabled="running" />
                <span>人物·文档</span>
              </label>
              <label class="gs-kind" :class="{ 'is-on': scanTypes.includes('semantic') }">
                <input type="checkbox" value="semantic" v-model="scanTypes" :disabled="running" />
                <span>语义向量</span>
              </label>
            </div>
          </div>
        </section>

        <!-- 右：当前任务（进度 / 速度 / 队列） -->
        <aside class="gs-pane gs-right" aria-label="当前任务">
          <header class="gs-task-head">
            <div class="gs-task-title">
              <span class="gs-task-label">当前任务</span>
              <span class="gs-task-meta">
                {{
                  running
                    ? `进行中 ${items.filter((i) => i.status === "running").length} · 排队 ${pendingCount}`
                    : items.length
                      ? `上次任务 · 成功 ${doneCount}${failedCount ? ` · 失败 ${failedCount}` : ""}`
                      : "尚未开始"
                }}
              </span>
            </div>
            <div class="gs-task-acts">
              <span v-if="running" class="gs-tag" :class="paused ? 'tone-neutral' : 'tone-info'">
                <span class="gs-dot"></span>{{ paused ? "已暂停" : stopping ? "停止中" : "扫描中" }}
              </span>
              <button
                v-if="running"
                class="gs-btn gs-btn-ghost gs-btn-sm"
                type="button"
                :disabled="stopping"
                :title="paused ? '从断点继续扫描' : '当前相册跑完后停在下一个之前'"
                @click="paused ? resumeScan() : pauseScan()"
              >
                {{ paused ? "继续" : "暂停" }}
              </button>
              <button
                v-if="running"
                class="gs-btn gs-btn-danger-soft gs-btn-sm"
                type="button"
                :disabled="stopping"
                title="当前相册完成后停止；已扫描部分仍会入库"
                @click="stopScan"
              >
                {{ stopping ? "停止中…" : "停止" }}
              </button>
              <button
                v-else-if="items.length"
                class="gs-btn gs-btn-ghost gs-btn-sm"
                type="button"
                title="清空扫描记录（不影响已入库数据）"
                @click="clearRecords"
              >
                清除记录
              </button>
            </div>
          </header>

          <div v-if="!items.length" class="gs-task-empty">
            <span class="gs-empty-title">当前没有进行中的任务</span>
            <p class="gs-empty-line">勾选左侧相册 → 选择扫描内容 → 点「开始扫描」</p>
            <p class="gs-empty-sub">扫描在后台执行，离开本页面不中断</p>
          </div>

          <template v-else>
            <div class="gs-hero-body">
              <div class="gs-ring-col">
                <div class="gs-ring-wrap">
                  <svg class="gs-ring" viewBox="0 0 120 120" aria-hidden="true">
                    <circle class="gs-ring-ticks" cx="60" cy="60" r="56" />
                    <circle class="gs-ring-track" cx="60" cy="60" r="47" />
                    <circle
                      class="gs-ring-fill" cx="60" cy="60" r="47"
                      :stroke-dasharray="`${(overallPercent / 100) * 295.31} 295.31`"
                      transform="rotate(-90 60 60)"
                    />
                  </svg>
                  <div class="gs-ring-center">
                    <span class="gs-ring-value">{{ overallPercent }}<sup>%</sup></span>
                    <span class="gs-ring-label">本轮进度</span>
                  </div>
                </div>
                <span class="gs-ring-foot">{{ finishedCount }} / {{ items.length }} 册</span>
              </div>

              <div class="gs-hero-detail">
                <div class="gs-task-line">
                  <span class="gs-task-name">
                    {{
                      currentAlbum
                        ? currentAlbum.albumName
                        : paused ? "已暂停（断点等待）" : hasSummary ? "本次扫描结束" : "等待开始"
                    }}
                  </span>
                  <span v-if="currentAlbum" class="gs-tag tone-info">
                    <span class="gs-dot"></span>{{ paused ? "暂停中" : "进行中" }}
                  </span>
                </div>
                <div class="gs-task-path">
                  <template v-if="currentProgress && currentProgress.total > 0">
                    {{ currentProgress.current }} / {{ currentProgress.total }} 张
                    （成功 {{ currentProgress.done }} · 失败 {{ currentProgress.failed }}）
                  </template>
                  <template v-else-if="running && currentAlbum">正在扫描…</template>
                  <template v-else-if="hasSummary">
                    成功 {{ doneCount }} 册<template v-if="failedCount"> · 失败 {{ failedCount }} 册</template>
                    <template v-if="stoppedCount"> · 停止 {{ stoppedCount }} 册</template>
                  </template>
                  <template v-else>先勾选左侧扫描源与扫描内容，再点「开始扫描」</template>
                </div>

                <div v-if="running && currentAlbum" class="gs-track">
                  <div
                    class="gs-fill"
                    :style="{ width: (currentPercent ?? 100) + '%' }"
                    :class="{ 'is-indeterminate': currentPercent == null }"
                  ></div>
                </div>

                <div class="gs-chan-head">
                  <span class="gs-chan-title">扫描通道</span>
                  <span class="gs-chan-meta">{{ scanTypes.length }} / 4 类 · 并行写入</span>
                </div>
                <div class="gs-channels">
                  <div
                    v-for="c in SCAN_CHANNELS"
                    :key="c.key"
                    class="gs-chan"
                    :class="{ on: scanTypes.includes(c.key) }"
                  >
                    <span class="gs-chan-dot"></span>
                    <span class="gs-chan-label">{{ c.label }}</span>
                  </div>
                </div>

                <dl class="gs-kv">
                  <div>
                    <dt>已完成</dt>
                    <dd>{{ finishedCount }}<small>/{{ items.length }} 册</small></dd>
                  </div>
                  <div>
                    <dt>本轮入库</dt>
                    <dd>{{ totalWritten }}<small>张</small></dd>
                  </div>
                  <div>
                    <dt>失败文件</dt>
                    <dd :class="{ 'is-warn': totalFailed > 0 }">{{ totalFailed }}<small>个</small></dd>
                  </div>
                  <div>
                    <dt>队列</dt>
                    <dd>{{ pendingCount }}<small>册待跑</small></dd>
                  </div>
                  <div>
                    <dt>速度</dt>
                    <dd>
                      {{ speedText }}<small v-if="running && speed > 0">张/秒</small>
                    </dd>
                  </div>
                </dl>
              </div>
            </div>

            <div class="gs-queue">
              <div class="gs-queue-head">
                <span class="gs-queue-title">队列</span>
                <span class="gs-queue-line"></span>
                <span class="gs-queue-meta">
                  已完成 {{ doneCount }} · 失败 {{ failedCount }} · 待跑 {{ pendingCount }}
                </span>
              </div>
              <div class="gs-queue-rows">
                <div
                  v-for="(it, i) in items"
                  :key="it.albumId"
                  class="gs-qrow"
                  :class="{ 'is-current': i === job.currentIndex }"
                  :title="it.error || itemNote(it).title"
                >
                  <span class="gs-qidx">{{ i + 1 }}</span>
                  <span class="gs-qname" :title="it.albumName">{{ it.albumName }}</span>
                  <span class="gs-qpath">入库 {{ it.written }} · 失败 {{ it.failed }}</span>
                  <span class="gs-st" :class="STATUS_META[it.status].cls">{{ STATUS_META[it.status].label }}</span>
                </div>
              </div>
            </div>
          </template>
        </aside>
      </div>
    </div>

  </ScanShell>

  <!-- 性能设置弹窗（与相册扫描共用） -->
  <PerfSettingsDialog v-model="perfOpen" />

  <!-- 人脸/OCR 模型缺失时当场下载 -->
  <ModelMissingDialog
    :visible="modelDialogOpen"
    :reason="modelDialogReason"
    :missing-files="modelMissingFiles"
    @close="modelDialogOpen = false"
  />

  <!-- 扫描方式确认（覆盖 / 增量 / 取消） -->
  <ConfirmDialog
    :visible="modeDialogVisible"
    :title="SCAN_MODE_TITLE"
    :message="SCAN_MODE_TIP"
    confirm-text="覆盖扫描"
    neutral-text="增量扫描"
    cancel-text="取消"
    :danger="false"
    @confirm="launchScan(true)"
    @neutral="launchScan(false)"
    @cancel="modeDialogVisible = false"
  />
</template>

<style scoped>
/* 所有颜色只走令牌（--brand / --brand-ink / --brand-soft / --fg* / --rule / --c-danger），
   不写死十六进制，这样深浅主题与「8 套预设」都能跟着变。 */

/* ── 按钮（只在本组件内定义，不改全站 .btn） ─────────────────────────── */
.gs-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 30px;
  padding: 0 12px;
  border-radius: 8px;
  border: 1px solid var(--rule);
  background: color-mix(in srgb, var(--fg) 5%, transparent);
  color: var(--fg);
  font-size: var(--fs-body);
  font-weight: 620;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.gs-btn:hover:not(:disabled) {
  background: color-mix(in srgb, var(--fg) 9%, transparent);
}
.gs-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.gs-btn-sm {
  height: 26px;
  padding: 0 10px;
  font-size: 11.5px;
}
.gs-btn-ghost {
  background: none;
  border-color: transparent;
  color: var(--fg-2);
}
.gs-btn-ghost:hover:not(:disabled) {
  color: var(--fg);
  background: var(--hover);
}
/* 性能设置：**恢复改造前的形态** —— 琥珀淡底 + 琥珀亮字 + 琥珀描边。
   原实现（git HEAD 的 GlobalScanPanel.vue）：
     .btn-ghost { background: color-mix(in srgb,var(--color-primary) 16%,transparent);
                  color: var(--c-accent-bright, var(--c-accent));
                  border-color: color-mix(in srgb,var(--color-primary) 45%,transparent); }
   改造时我把它换成了 26px 图标按钮，用户反馈不如原版。这里用现有令牌 
   （--brand / --brand-ink）还原同一视觉，不写死十六进制。 */
.gs-btn-ghost-accent {
  background: var(--brand-soft);
  border-color: var(--brand-line);
  color: var(--brand-ink);
  font-weight: 640;
}
.gs-btn-ghost-accent:hover:not(:disabled) {
  background: color-mix(in srgb, var(--brand) 26%, transparent);
  border-color: var(--brand);
  color: var(--brand-ink);
}
.gs-btn-ghost-accent:disabled {
  background: color-mix(in srgb, var(--fg) 6%, transparent);
  border-color: var(--rule);
  color: var(--fg-2);
}
.gs-btn-secondary {
  background: color-mix(in srgb, var(--fg) 5%, transparent);
  border-color: var(--rule);
  color: var(--fg);
}
.gs-btn-secondary:hover:not(:disabled) {
  background: color-mix(in srgb, var(--fg) 9%, transparent);
  border-color: color-mix(in srgb, var(--fg) 22%, transparent);
}
.gs-ico-12 {
  width: 12px;
  height: 12px;
  flex: none;
}
/* 停止：软红。它是破坏性操作，但不该用满红抢走主操作的位置 */
.gs-btn-danger-soft {
  color: var(--c-danger);
  border-color: color-mix(in srgb, var(--c-danger) 28%, transparent);
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
}
.gs-btn-danger-soft:hover:not(:disabled) {
  background: color-mix(in srgb, var(--c-danger) 18%, transparent);
}
/* 主操作：整块面板唯一一个实心琥珀按钮，尺寸比次按钮大一档 */
.gs-btn-lg {
  height: 34px;
  padding: 0 16px 0 13px;
  font-size: 12.5px;
  font-weight: 680;
  letter-spacing: 0.01em;
  box-shadow: 0 6px 16px -10px color-mix(in srgb, var(--brand) 80%, transparent);
}
.gs-btn-primary {
  color: var(--on-brand);
  background: var(--brand);
  border-color: var(--brand);
  font-weight: 660;
}
.gs-btn-primary:hover:not(:disabled) {
  background: color-mix(in srgb, var(--brand) 86%, var(--fg));
}
.gs-btn-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 8px;
  border: 1px solid var(--rule);
  background: none;
  color: var(--fg-2);
  cursor: pointer;
}
.gs-btn-icon svg {
  width: 14px;
  height: 14px;
}
.gs-btn-icon:hover {
  color: var(--fg);
  background: var(--hover);
}
.gs-btn-text {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  background: none;
  padding: 4px 6px;
  border-radius: 8px;
  color: var(--brand-ink);
  font-size: 11.5px;
  font-weight: 640;
  cursor: pointer;
  white-space: nowrap;
}
.gs-btn-text svg {
  width: 12px;
  height: 12px;
}
.gs-btn-text:hover {
  background: var(--brand-soft);
}
.gs-btn-mini {
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid var(--rule);
  background: none;
  color: var(--fg-2);
  font-size: 11px;
  cursor: pointer;
}
.gs-btn-mini:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.gs-btn-mini:hover:not(:disabled) {
  color: var(--fg);
  background: var(--hover);
}

/* ── 标签 ─────────────────────────────────────────────────────────────── */
.gs-tag {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 21px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  flex: none;
  color: var(--fg-2);
  background: var(--hover);
}
.gs-dot {
  width: 5.5px;
  height: 5.5px;
  border-radius: 999px;
  background: currentColor;
  flex: none;
}
.gs-tag.tone-info {
  color: var(--brand-ink);
  background: var(--brand-soft);
}
.gs-tag.tone-ok {
  color: var(--c-accent);
  background: var(--brand-soft);
}
.gs-tag.tone-neutral {
  color: var(--fg-2);
  background: var(--hover);
}

/* ── 任务卡主体 ───────────────────────────────────────────────────────── */
.gs-hero-body {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: 122px minmax(0, 1fr);
  gap: 16px;
  align-items: start;
  align-content: start;
}
.gs-ring-col {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 5px;
  min-width: 0;
}
.gs-ring-wrap {
  position: relative;
  width: 108px;
  height: 108px;
  flex: none;
}
.gs-ring {
  width: 108px;
  height: 108px;
  display: block;
  overflow: visible;
}
/* 外圈刻度：把环从“进度条”拉回“仪表”——效果图上的关键识别点 */
.gs-ring-ticks {
  fill: none;
  stroke: var(--c-rule);
  stroke-width: 4;
  stroke-dasharray: 1.6 5.4;
  opacity: 0.85;
}
.gs-ring-track {
  fill: none;
  stroke: var(--rule);
  stroke-width: 8;
}
.gs-ring-fill {
  fill: none;
  stroke: var(--brand);
  stroke-width: 8;
  stroke-linecap: round;
  transition: stroke-dasharray 0.4s ease;
}
.gs-ring-center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 1px;
  pointer-events: none;
}
.gs-ring-value {
  display: inline-flex;
  align-items: flex-start;
  font-size: 28px;
  font-weight: 740;
  letter-spacing: -0.045em;
  line-height: 1.1;
  color: var(--fg);
  font-variant-numeric: tabular-nums;
}
.gs-ring-value sup {
  font-size: 11px;
  margin-left: 1px;
  margin-top: 4px;
  color: var(--fg-2);
}
.gs-ring-label {
  font-size: 9px;
  letter-spacing: 0.1em;
  color: var(--fg-2);
}
.gs-ring-foot {
  font-size: 10px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.gs-hero-detail {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.gs-task-line {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.gs-task-name {
  font-size: 13.5px;
  font-weight: 680;
  color: var(--fg);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.gs-task-path {
  font-size: 10.5px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

/* 进度轨道 */
.gs-track {
  position: relative;
  height: 5px;
  border-radius: 999px;
  background: var(--rule);
  overflow: hidden;
  margin-top: 2px;
}
.gs-fill {
  position: absolute;
  inset: 0 auto 0 0;
  border-radius: inherit;
  background: var(--brand);
  transition: width 0.3s ease;
}
.gs-fill.is-indeterminate {
  width: 40% !important;
  animation: gs-indet 1.2s ease-in-out infinite;
}
@keyframes gs-indet {
  0% { left: -40%; }
  100% { left: 100%; }
}

/* 扫描通道：一条横线串起四颗节点，对应 EXIF / 影调 / 人物 / 语义。
   与效果图阶段尺同版式，但节点是**并行通道**，不是先后阶段。 */
.gs-chan-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-top: 7px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
}
.gs-chan-title {
  font-size: 10px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: var(--fg-2);
  white-space: nowrap;
}
.gs-chan-meta {
  font-size: 10px;
  color: var(--fg-2);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.gs-channels {
  display: flex;
  align-items: flex-start;
  margin-top: 7px;
}
.gs-chan {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  position: relative;
}
/* 连线画在相邻两颗节点之间：从上一颗中心到本颗中心 */
.gs-chan::before {
  content: "";
  position: absolute;
  top: 4px;
  left: -50%;
  width: 100%;
  height: 1px;
  background: var(--rule);
}
.gs-chan:first-child::before {
  display: none;
}
.gs-chan-dot {
  position: relative;
  z-index: 1;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--rule);
  flex: none;
}
.gs-chan.on .gs-chan-dot {
  background: var(--brand);
  box-shadow: 0 0 0 3px var(--brand-soft);
}
.gs-chan-label {
  max-width: 100%;
  font-size: 10px;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.gs-chan.on .gs-chan-label {
  color: var(--fg);
  font-weight: 600;
}

/* 四项读数 */
.gs-kv {
  display: flex;
  align-items: stretch;
  margin: 4px 0 0;
  padding-top: 7px;
  border-top: 1px solid var(--rule);
}
.gs-kv > div {
  flex: 1;
  min-width: 0;
  padding-right: 10px;
}
.gs-kv > div + div {
  padding-left: 12px;
  border-left: 1px solid var(--rule);
}
.gs-kv dt {
  font-size: 10px;
  color: var(--fg-2);
}
.gs-kv dd {
  margin: 2px 0 0;
  font-size: 13px;
  font-weight: 660;
  color: var(--fg);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.gs-kv dd small {
  font-size: 10px;
  font-weight: 600;
  color: var(--fg-2);
  margin-left: 2px;
}
.gs-kv dd.is-warn {
  color: var(--c-danger);
}
.gs-kv dd.is-text {
  font-size: 12.5px;
}

/* 等待队列 */
.gs-queue {
  margin-top: var(--sp-2);
  padding-top: 8px;
  border-top: 1px solid var(--rule);
}
.gs-queue-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 2px;
}
.gs-queue-title {
  font-size: 10.5px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: var(--fg-2);
  white-space: nowrap;
}
.gs-queue-line {
  flex: 1;
  height: 1px;
  background: var(--rule);
}
.gs-queue-meta {
  font-size: 10px;
  color: var(--fg-2);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.gs-qrow {
  display: grid;
  grid-template-columns: 18px minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  border-top: 1px solid var(--rule);
}
.gs-qrow.is-current {
  background: var(--brand-soft);
  border-radius: 6px;
  padding-left: 4px;
}
/* 队列里的当前行同理：淡底行 + 淡底徽标会糊在一起 */
.gs-qrow.is-current .gs-st.st-running {
  background: var(--brand);
  color: var(--on-brand);
}
.gs-qidx {
  font-size: 9.5px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  text-align: center;
}
.gs-qname {
  font-size: 12px;
  font-weight: 620;
  color: var(--fg);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.gs-qpath {
  font-size: 10px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.gs-empty-tip {
  margin: 0;
  padding: var(--sp-3);
  text-align: center;
  font-size: 11.5px;
  color: var(--fg-2);
}

/* ── 扫描源卡 ─────────────────────────────────────────────────────────── */
.gs-src-tools {
  display: flex;
  align-items: center;
  gap: 6px;
  padding-bottom: 7px;
  border-bottom: 1px solid var(--rule);
  flex: none;
  flex-wrap: nowrap;
}
.gs-check-all {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--fg);
  cursor: pointer;
  user-select: none;
  flex: none;
}
.gs-check-all.is-locked {
  opacity: 0.55;
  cursor: not-allowed;
}
.gs-filter {
  flex: 1;
  min-width: 60px;
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid var(--rule);
  background: none;
  color: var(--fg);
  font-size: 11px;
  outline: none;
}
.gs-filter::placeholder {
  color: var(--fg-2);
}
.gs-filter:focus {
  border-color: var(--brand-line);
}

.gs-album-list {
  /* 列表吃卡内剩余高度：相册多时**卡内滚动**，一脚与主操作永远看得见。
     不写死 height —— 上一版写死 168px，5 个相册就会被切掉半行。
     ⚠️ 默认窗口 1280×800 下只放得下 3 行，所以滚动条必须**常显**：
     没有可见滚动条时，用户会以为“我的相册只剩 3 个”。 */
  flex: 1 1 auto;
  /* 下限 ~4 行：窗口矮时宁可让正文滚动，也别把扫描源压成 2 行 */
  min-height: 200px;
  overflow-y: auto;
  overscroll-behavior: contain;
  margin: 0 -4px;
  padding: 0 4px;
  scrollbar-width: thin;
  scrollbar-color: var(--ctrl-line) transparent;
}
.gs-album-list::-webkit-scrollbar {
  width: 6px;
}
.gs-album-list::-webkit-scrollbar-thumb {
  border-radius: 3px;
  background: var(--ctrl-line);
}
.gs-album-list::-webkit-scrollbar-track {
  background: transparent;
}
.gs-album-row {
  display: grid;
  grid-template-columns: 15px 24px minmax(0, 1fr) 42px auto;
  align-items: center;
  gap: 8px;
  padding: 4px 4px;
  border-radius: 7px;
  border-bottom: 1px solid var(--rule);
  cursor: pointer;
}
.gs-album-ico {
  width: 24px;
  height: 24px;
  border-radius: 7px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--fg-2);
  background: var(--hover);
  flex: none;
}
.gs-album-ico svg {
  width: 14px;
  height: 14px;
}
.gs-album-row.is-on .gs-album-ico {
  color: var(--brand-ink);
  background: var(--brand-soft);
}
.gs-album-row:hover {
  background: var(--hover);
}
.gs-album-row.is-on {
  background: var(--brand-soft);
}
.gs-album-row.is-locked {
  cursor: not-allowed;
}
.gs-album-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.gs-album-name {
  font-size: 12px;
  font-weight: 620;
  line-height: 1.3;
  color: var(--fg);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.gs-album-path {
  font-size: 9.5px;
  line-height: 1.3;
  color: var(--fg-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.gs-album-row.is-on .gs-album-path {
  /* 选中行底是 brand-soft：--fg-2 在这层底上仍是 ≥4.5:1 的一档，不必再提 */
  color: var(--fg-2);
}
.gs-album-count {
  font-size: 11px;
  font-weight: 640;
  color: var(--fg);
  font-variant-numeric: tabular-nums;
  text-align: right;
}

/* 扫描内容 */
.gs-kinds {
  flex: none;
  padding-top: 5px;
  margin-top: 5px;
  border-top: 1px solid var(--rule);
}
.gs-kinds-title {
  display: block;
  font-size: 10px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: var(--fg-2);
  margin-bottom: 5px;
}
.gs-kinds-row {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}
.gs-kind {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--rule);
  font-size: 11px;
  font-weight: 600;
  color: var(--fg-2);
  cursor: pointer;
  user-select: none;
}
.gs-kind input {
  display: none;
}
.gs-kind.is-on {
  color: var(--brand-ink);
  border-color: var(--brand-line);
  background: var(--brand-soft);
}

.gs-error {
  margin: 6px 0 0;
  padding: 6px 8px;
  border-radius: 6px;
  font-size: 11px;
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
}

.gs-foot-read {
  font-size: 11px;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.gs-foot-read b {
  color: var(--fg);
  font-weight: 660;
  font-variant-numeric: tabular-nums;
}
.gs-spacer {
  flex: 1;
}

/* 逐行状态：用文字 + 颜色双通道，不只靠颜色 */
.gs-st {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 640;
  white-space: nowrap;
  background: var(--hover);
  color: var(--fg-2);
}
.gs-st.st-running {
  color: var(--brand-ink);
  background: var(--brand-soft);
}
.gs-st.st-done {
  color: var(--c-accent);
  background: var(--brand-soft);
}
.gs-st.st-failed {
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
}
.gs-st.st-stopped {
  color: var(--fg-2);
}

@media (max-width: 760px) {
  .gs-kv {
    flex-wrap: wrap;
  }
  .gs-kv > div {
    flex: 1 1 45%;
  }
  .gs-qrow {
    grid-template-columns: 16px minmax(0, 1fr) auto;
  }
  .gs-qpath {
    display: none;
  }
}

/* ══════════════════════════════════════════════════════════════════════
   2026-12-02 重排：左右分栏（左扫描源 / 右当前任务），去掉底部结果表
   ──────────────────────────────────────────────────────────────────
   左栏是可勾选对象：列表吃满栏高、内部滚动；
   右栏是当前任务：进度环 + 当前相册 + 速度 + 全量队列，队列自己滚动。
   两栏都各自滚动，互不挤压 —— 不再需要「把整个任务卡塞进一屏」。 */
.gs-board {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  padding: 0;
  border-radius: 14px;
  overflow: hidden;
}
.gs-board-head {
  flex: none;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--rule);
  flex-wrap: wrap;
}
.gs-board-desc {
  margin: 0;
  max-width: 780px;
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--fg-2);
}
.gs-board-desc b {
  color: var(--fg);
  font-weight: 640;
}
.gs-board-acts {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
.gs-board-body {
  flex: 1;
  min-height: 0;
  display: grid;
  /* 左列表窄一档、右侧任务区宽一档（用户反馈：左边收、右边放） */
  grid-template-columns: minmax(0, 0.9fr) minmax(0, 1.1fr);
}
.gs-pane {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.gs-left {
  padding: 8px 12px 10px;
  border-right: 1px solid var(--rule);
}
.gs-right {
  padding: 10px 14px 12px;
  overflow: hidden;
}
.gs-left .gs-src-tools {
  flex-wrap: wrap;
}
.gs-left .gs-filter {
  min-width: 140px;
}
.gs-left .gs-album-list {
  flex: 1 1 auto;
  min-height: 0;
  max-height: none;
}
.gs-left .gs-kinds {
  flex: none;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
}
.gs-right .gs-hero-body {
  flex: none;
  padding-top: 10px;
}
.gs-right .gs-queue {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  margin-top: 10px;
}
.gs-queue-rows {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-color: var(--ctrl-line) transparent;
}
.gs-queue-rows::-webkit-scrollbar {
  width: 6px;
}
.gs-queue-rows::-webkit-scrollbar-thumb {
  border-radius: 3px;
  background: var(--ctrl-line);
}
.gs-task-head {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--rule);
}
.gs-task-title {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}
.gs-task-label {
  font-size: var(--fs-title);
  font-weight: 690;
  letter-spacing: -0.012em;
  color: var(--fg);
  white-space: nowrap;
}
.gs-task-meta {
  font-size: 10.5px;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}
.gs-task-acts {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
}
.gs-task-empty {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 24px 12px;
  text-align: center;
}
.gs-empty-title {
  font-size: 14px;
  font-weight: 660;
  letter-spacing: -0.01em;
  color: var(--fg);
}
.gs-empty-line {
  margin: 4px 0 0;
  font-size: 11.5px;
  color: var(--fg-2);
}
.gs-empty-sub {
  margin: 0;
  font-size: 11px;
  color: var(--fg-3);
}

/* 窄屏：左右改上下，整块板自己滚。用 flex 列 + 显式列表高度，
   避免 grid auto row 把带 min-height:0 的 .gs-left 压成 21px、列表溢出盖住右栏。 */
@media (max-width: 1080px) {
  .gs-board-head {
    flex-wrap: wrap;
  }
  .gs-board-acts {
    flex-wrap: wrap;
  }
  .gs-board-body {
    display: flex;
    flex-direction: column;
    overflow-y: auto;
  }
  .gs-left {
    flex: none;
    width: 100%;
    box-sizing: border-box;
    border-right: 0;
    border-bottom: 1px solid var(--rule);
    padding-bottom: 12px;
  }
  .gs-left .gs-album-list {
    flex: none;
    min-height: 0;
    height: clamp(150px, 24vh, 230px);
    max-height: none;
    overflow-y: auto;
  }
  .gs-right {
    flex: none;
    width: 100%;
    box-sizing: border-box;
    min-height: 320px;
  }
}

@media (max-width: 700px) {
  .gs-board-head {
    flex-direction: column;
    align-items: stretch;
  }
  .gs-board-acts {
    width: 100%;
  }
  .gs-board-acts .gs-btn {
    flex: 1 1 108px;
    justify-content: center;
  }
  .gs-left .gs-filter {
    min-width: 120px;
    flex: 1 1 100%;
  }
}
</style>
