<script setup lang="ts">
/**
 * 重复照片清理（FEAT-143 / FEAT-SCAN-2026-12 双栏改版）
 *
 * 全库扫描 → 分组呈现 → 逐张勾选 → 两档删除。
 *
 * 页内结构（按效果图 design/redesign-2026-12/scan-tool-mockup 落地）：
 *   ① 查重判据条（开关 + 阈值 + 开始/停止/清空；效果图未画但属真实功能，压成一行）
 *   ② 进度 / 错误 / 能力提示（HEIC、未入库、入库冗余行）
 *   ③ dupe-grid 双栏：
 *      · 左卡「重复组」：紧凑行列表（勾选框 + 缩略图 + 名称 + 可回收 + 勾选态），
 *        点击行展开该组的**文件夹明细**（手风琴），底部 foot-bar 常驻两档删除；
 *      · 右卡「对比预览」：保留 vs 可删双图（绿/红徽章 + 可删侧压暗），
 *        分辨率/体积/路径元信息 + 差异说明，多候删项可 ‹ › 切换。
 *   ④ 分页（一页 12 组）+ 空态
 *
 * 功能适配的关键取舍：
 *   · 行 = 组，但**勾选单位仍是文件夹**（BUG-2026-1101-005 的结论不动）——
 *     行上勾选框 = 整组建议项全选，文件夹粒度在展开的明细里逐个勾；
 *   · 卡片单位是**文件夹**而不是文件的折叠规则在 utils/dedupeGroups 里，原样复用；
 *   · 对比预览默认展示组内**体积最大**的候删项（删它省得最多），候删集合沿用
 *     deletablePathsOf 的硬规则：保留那张与保留文件夹里的副本永远不出现在右边。
 *
 * 删除决策全在 store（`useDedupeStore`）：本组件只负责呈现与二次确认。
 */
import { computed, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import { useRouter } from "vue-router";
import { invoke, convertFileSrc } from "@tauri-apps/api/core";
import { useDedupeStore, thresholdHint } from "../stores/dedupe";
import { useNotify } from "../composables/useNotify";
import { useScanTotals } from "../composables/useScanTotals";
import { getThumbs } from "../utils/thumbQueue";
import { formatSize } from "../types/album";
import { cellBytes, folderCells, type FolderCell } from "../utils/dedupeGroups";
import type { DedupeDeleteMode, DupGroup, DupItem } from "../types/dedupe";
import PhotoLightbox from "./PhotoLightbox.vue";
import ConfirmDialog from "./ConfirmDialog.vue";
import EmptyState from "./EmptyState.vue";
import ScanShell from "./scan/ScanShell.vue";
import ReadoutStrip, { type ReadoutItem } from "./ui/ReadoutStrip.vue";
import { scanModuleTabs } from "../utils/scanModuleTabs";

const store = useDedupeStore();
const notify = useNotify();
const router = useRouter();
/** 全库入库读数：这里只用它的 `duplicate_rows`（历史冗余行）做可清理提示 */
const scanTotals = useScanTotals();

/* ---------------- 缩略图：卡片进视口才排队（全局限流在 thumbQueue 里） ---------------- */
const thumbs = shallowRef<Record<string, string>>({});
/** 已经入过队的 path（避免滚动来回时重复请求） */
const requested = new Set<string>();
let pendingPairs: [string, string][] = [];
let frame = 0;

/** 按帧合并成一次渲染：一张卡动辄几十张，逐张写会抖 */
function flushThumbs() {
  frame = 0;
  if (!pendingPairs.length) return;
  const next = { ...thumbs.value };
  for (const [path, thumb] of pendingPairs) next[path] = thumb;
  pendingPairs = [];
  thumbs.value = next;
}

function onThumbPair(path: string, thumb: string) {
  pendingPairs.push([path, thumb]);
  if (frame) return;
  frame = requestAnimationFrame(flushThumbs);
}

async function loadThumbsFor(groupKey: string) {
  const g = store.groups.find((x) => x.key === groupKey);
  if (!g) return;
  const byAlbum = new Map<number, string[]>();
  for (const it of g.items) {
    if (requested.has(it.path)) continue;
    requested.add(it.path);
    const list = byAlbum.get(it.album_id) ?? [];
    list.push(it.path);
    byAlbum.set(it.album_id, list);
  }
  for (const [albumId, paths] of byAlbum) {
    try {
      const pairs = await getThumbs(albumId, paths, onThumbPair);
      // 兜底：回调之外再合并一次返回值（BUG-2026-1203-002 的第二道防线）。
      // onPair 走 rAF 合帧，若组件恰在帧前被销毁，帧回调作废、pendingPairs 丢失；
      // 这里直接按到达结果落值，保证「await 返回 = thumbs 一定有值」。
      if (pairs.length) {
        const next = { ...thumbs.value };
        for (const [path, thumb] of pairs) {
          if (thumb) next[path] = thumb;
        }
        thumbs.value = next;
      }
    } catch {
      /* 取不到不阻塞勾选：卡片显示首字占位 */
    }
  }
}

const cardEls = new Map<string, Element>();
let io: IntersectionObserver | null = null;

function ensureObserver(): IntersectionObserver | null {
  if (typeof IntersectionObserver === "undefined") return null;
  if (io) return io;
  io = new IntersectionObserver(
    (entries) => {
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        const key = (e.target as HTMLElement).dataset.groupKey;
        io?.unobserve(e.target);
        if (key) void loadThumbsFor(key);
      }
    },
    // 提前 400px 开始取：卡片真正滚进视口时图基本已就位
    { rootMargin: "400px 0px" },
  );
  return io;
}

/** 行挂载/卸载时登记（组件实例取 $el，普通元素直接用） */
function setCardEl(key: string, el: unknown) {
  const prev = cardEls.get(key);
  if (prev) {
    io?.unobserve(prev);
    cardEls.delete(key);
  }
  const node = (el as { $el?: unknown } | null)?.$el ?? el;
  if (!(node instanceof Element)) return;
  node.setAttribute("data-group-key", key);
  cardEls.set(key, node);
  ensureObserver()?.observe(node);
}

onBeforeUnmount(() => {
  io?.disconnect();
  io = null;
  cardEls.clear();
  if (frame) cancelAnimationFrame(frame);
});

/** path → 缩略图资源（行缩略图 / 对比预览共用同一份缓存） */
function thumbSrc(path: string): string {
  const t = thumbs.value[path];
  return t ? convertFileSrc(t) : "";
}

/* ---------------- 大图预览（复用全站同一个灯箱） ---------------- */
const previewGroup = ref<DupGroup | null>(null);
const previewIndex = ref(0);

const previewPhotos = computed(() =>
  (previewGroup.value?.items ?? []).map((it) => ({ path: it.path, albumId: it.album_id })),
);

function openPreview(group: DupGroup, path: string) {
  const idx = group.items.findIndex((it) => it.path === path);
  previewIndex.value = idx < 0 ? 0 : idx;
  previewGroup.value = group;
}

/* 结果被清空 / 重新扫描时关掉灯箱（否则会在旧组上翻页） */
watch(
  () => store.groups.length,
  (n) => {
    if (n === 0) previewGroup.value = null;
  },
);

void store.refreshHeicSupport();
/** 挂载即取一次入库总量：历史冗余行 > 0 时给出「可清理」提示 */
void scanTotals.refresh();

/* ---------------- 入库重复行（历史冗余） ---------------- */
/** 同一路径被记了多行的数量：> 0 会让「已入库」读数虚高 */
const dupRows = computed(() => scanTotals.totals.value?.duplicate_rows ?? 0);
const askPrune = ref(false);
const pruning = ref(false);

/**
 * 清理「同一路径多行」的入库冗余
 *
 * 只删数据库里的冗余扫描记录（及其向量/分类命中/缩略图缓存行），**不动照片文件**。
 * 这类行来自「行主键 = 路径+大小+mtime」：路径写法漂移或 mtime 变化就会为同一张照片
 * 再写一行，旧行不自动消失 —— 用户看到「扫两次入库数翻倍」就是它。
 */
async function pruneDuplicateRows() {
  askPrune.value = false;
  if (pruning.value) return;
  pruning.value = true;
  try {
    const removed = await invoke<number>("prune_duplicate_scan_rows");
    await scanTotals.refresh();
    if (removed > 0) {
      notify.success("已清理入库重复行", `删除 ${removed} 行历史冗余记录（照片文件未动）`);
    } else {
      notify.info("无需清理", "没有发现同一路径的重复入库记录");
    }
  } catch (e) {
    notify.error("清理失败", String(e));
  } finally {
    pruning.value = false;
  }
}

/* ---------------- 参数联动 ---------------- */
const hint = computed(() => thresholdHint(store.threshold));

const stageLabel = computed(() => {
  switch (store.stage) {
    case "collect":
      return "遍历相册目录";
    case "hash":
      // 口径：这一阶段只比对**同尺寸候选**（体积唯一的照片不可能有字节相同的副本）
      return "比对同尺寸候选";
    case "similar":
      return "向量相似聚类";
    case "done":
      return "完成";
    default:
      return "准备中";
  }
});

const progressPercent = computed(() => {
  if (store.progressTotal <= 0) return 0;
  return Math.min(100, Math.round((store.progressDone / store.progressTotal) * 100));
});

/** 回收站删除进度（按张数；旧实现整整 3 分半钟界面无反馈） */
const deletePercent = computed(() => {
  if (store.deleteTotal <= 0) return 0;
  return Math.min(100, Math.round((store.deleteDone / store.deleteTotal) * 100));
});

/* ---------------- 结果汇总 ---------------- */
const report = computed(() => store.report);
const groups = computed(() => store.groups);
const hasResult = computed(() => !!report.value);
const canScan = computed(() => !store.running && !store.deleting);

/** 已勾选涉及的文件夹数（卡片单位是文件夹，光看张数容易吓到自己） */
const selectedFolderCount = computed(() => {
  const dirs = new Set<string>();
  for (const g of store.groups) {
    for (const it of g.items) {
      if (store.selected.has(it.path)) dirs.add(it.dir.toLowerCase());
    }
  }
  return dirs.size;
});
const needVectorHint = computed(
  () => !!report.value && (report.value.skipped_unencoded > 0 || !!report.value.similar_skipped_reason),
);

function start() {
  store
    .scan()
    .then(() => {
      const r = store.report;
      if (!r) return;
      if (!r.groups.length) {
        notify.info("扫描完成", "没有发现重复照片，可以调低阈值再试");
      } else {
        notify.success(
          "扫描完成",
          `找到 ${r.groups.length} 组重复（完全重复 ${r.exact_groups} · 画面相似 ${r.similar_groups}）`,
        );
      }
    })
    .catch((e) => notify.error("扫描失败", String(e)));
}

/* ---------------- 焦点组与对比预览 ----------------
   左列表行 = 组；点行展开该组文件夹明细（手风琴），同时把它设为右卡对比预览的组。
   对比预览的「可删」那张默认取组内体积最大的候删项，多候删时 ‹ › 切换。 */
const focusKey = ref<string | null>(null);
const cmpDropIdx = ref(0);

const focusGroup = computed<DupGroup | null>(() => {
  const gs = groups.value;
  if (!gs.length) return null;
  return gs.find((g) => g.key === focusKey.value) ?? gs[0];
});

/* 结果清空 / 删除裁剪后焦点组可能消失：回落到第一组 */
watch(
  groups,
  (gs) => {
    if (!gs.length) {
      focusKey.value = null;
      return;
    }
    if (!focusKey.value || !gs.some((g) => g.key === focusKey.value)) {
      focusKey.value = gs[0].key;
    }
  },
  { immediate: true },
);

/** 焦点组的缩略图（行上只用到保留那张，对比预览要两张 —— 主动拉一次，requested 去重） */
watch(
  () => focusGroup.value?.key,
  (key) => {
    if (key) void loadThumbsFor(key);
  },
  { immediate: true },
);

function focusRow(g: DupGroup) {
  if (focusKey.value === g.key) return;
  focusKey.value = g.key;
  cmpDropIdx.value = 0;
}

const focusCells = computed<FolderCell[]>(() =>
  focusGroup.value ? folderCells(focusGroup.value, store.keepOf(focusGroup.value)) : [],
);

/** 对比预览的「保留」那张 */
const cmpKeep = computed<DupItem | null>(() => {
  const g = focusGroup.value;
  if (!g) return null;
  const keep = store.keepOf(g);
  return g.items.find((it) => it.path === keep) ?? g.items[0] ?? null;
});

/** 候删项（体积降序；沿用可删硬规则：保留那张与保留文件夹里的副本不在其中） */
const cmpCandidates = computed<DupItem[]>(() => {
  const g = focusGroup.value;
  if (!g) return [];
  const keep = store.keepOf(g);
  const keepDir = (g.items.find((it) => it.path === keep)?.dir ?? "").toLowerCase();
  return g.items
    .filter((it) => it.path !== keep && it.dir.toLowerCase() !== keepDir)
    .sort((a, b) => b.size_bytes - a.size_bytes);
});

const cmpDrop = computed<DupItem | null>(
  () => cmpCandidates.value[Math.min(cmpDropIdx.value, Math.max(0, cmpCandidates.value.length - 1))] ?? null,
);

function cmpShift(d: number) {
  const n = cmpCandidates.value.length;
  if (!n) return;
  cmpDropIdx.value = (cmpDropIdx.value + d + n) % n;
}

/* ---------------- 行 / 明细的勾选与文案 ---------------- */
function rowName(g: DupGroup): string {
  const keep = store.keepOf(g);
  return g.items.find((it) => it.path === keep)?.file_name ?? "未知文件";
}

function rowSub(g: DupGroup): string {
  const cells = folderCells(g, store.keepOf(g));
  const tag = g.kind === "exact" ? "内容哈希一致" : `画面相似 ≥ ${g.similarity.toFixed(3)}`;
  return `${cells.length} 个文件夹 · ${g.items.length} 张副本 · ${tag}`;
}

function groupHitCount(g: DupGroup): number {
  return store.deletableOf(g).filter((p) => store.selected.has(p)).length;
}

function groupAllSelected(g: DupGroup): boolean {
  const del = store.deletableOf(g);
  return del.length > 0 && del.every((p) => store.selected.has(p));
}

function groupPartial(g: DupGroup): boolean {
  const del = store.deletableOf(g);
  const hit = groupHitCount(g);
  return hit > 0 && hit < del.length;
}

/** 行尾的勾选态读数（tabular-nums；与勾选框同源，不另设状态） */
function groupStateText(g: DupGroup): string {
  const del = store.deletableOf(g);
  const hit = groupHitCount(g);
  if (!hit) return "未选";
  return hit === del.length ? "已全选" : `${hit}/${del.length}`;
}

function cellSelected(g: DupGroup, cell: FolderCell): boolean {
  if (cell.isKeepFolder) return false;
  const keep = store.keepOf(g);
  const del = cell.items.filter((it) => it.path !== keep);
  return del.length > 0 && del.every((it) => store.selected.has(it.path));
}

function cellPartial(g: DupGroup, cell: FolderCell): boolean {
  if (cell.isKeepFolder) return false;
  const keep = store.keepOf(g);
  const del = cell.items.filter((it) => it.path !== keep);
  const hit = del.filter((it) => store.selected.has(it.path)).length;
  return hit > 0 && hit < del.length;
}

function cellDims(cell: FolderCell): string {
  const it = cell.items[0];
  return it.width && it.height ? `${it.width}×${it.height}` : "尺寸未知";
}

function cellTitleOf(cell: FolderCell): string {
  return cell.items.length > 1 ? `${cell.items.length} 份相同照片` : "1 份";
}

function cellFileList(cell: FolderCell): string {
  return cell.items.map((it) => it.file_name).join("、");
}

function itemDims(it: DupItem | null): string {
  return it?.width && it?.height ? `${it.width}×${it.height}` : "尺寸未知";
}

/** 差异说明（右卡底部）：按组的判定方式给一句解释 */
const diffTag = computed(() => {
  const g = focusGroup.value;
  if (!g) return "";
  return g.kind === "exact" ? "逐字节一致" : `相似度 ${g.similarity.toFixed(3)}`;
});
const diffNote = computed(() => {
  const g = focusGroup.value;
  if (!g) return "";
  if (g.kind === "exact") {
    return "这些文件内容逐字节相同（哈希一致），只是文件名或所在文件夹不同。保留左边这张，右边那张移入回收站后仍可恢复。";
  }
  return "画面相似度达到阈值：通常是同一张照片的不同尺寸 / 格式副本。默认保留分辨率与画质更好的一张，另一张可清理；想留哪张可在左侧明细里改选。";
});

/* ---------------- 删除（两档） ---------------- */
const pendingMode = ref<DedupeDeleteMode | null>(null);

const dialogTitle = computed(() =>
  pendingMode.value === "trash" ? "移入回收站" : pendingMode.value === "records" ? "仅删除记录" : "",
);

const dialogMessage = computed(() => {
  const n = store.selectedCount;
  const size = formatSize(store.selectedBytes);
  const folders = selectedFolderCount.value;
  if (pendingMode.value === "trash") {
    return `将把已勾选的 ${folders} 个文件夹里的 ${n} 张照片（共 ${size}）移入系统回收站，同时清理缩略图缓存与扫描记录。\n每组『保留』的那张、以及它所在文件夹里的其它副本都不会被删除；回收站里的文件可再恢复。`;
  }
  return `将把已勾选的 ${folders} 个文件夹里的 ${n} 张照片（共 ${size}）从照片库中移除，磁盘文件保留不动。\n移除后可在「最近删除」恢复；每组『保留』的那张、以及它所在文件夹里的其它副本都不会被处理。`;
});

function askDelete(mode: DedupeDeleteMode) {
  if (!store.canDelete) return;
  pendingMode.value = mode;
}

async function confirmDelete() {
  const mode = pendingMode.value;
  pendingMode.value = null;
  if (!mode) return;
  const outcome = await store.deleteSelected(mode);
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
    notify.success(
      mode === "trash" ? "已移入回收站" : "已删除记录",
      `共处理 ${outcome.deleted} 张`,
    );
  }
  // 删完照片行也少了：刷新入库读数（顺带更新「可清理重复行」提示）
  void scanTotals.refresh();
}

function goScan() {
  router.push("/scan");
}

/* ---------------- 外壳（ScanShell）用的读数与页头 ---------------- */
const panelTabs = computed(() => scanModuleTabs());
const panelStatus = computed(() => {
  if (store.deleting) return "删除中";
  if (store.running) return store.stopping ? "停止中" : "查重中";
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
  if (hasResult.value) {
    parts.push(`${groups.value.length} 个重复组`);
    parts.push(`可释放 ${formatSize(store.reclaimableBytes)}`);
  } else {
    parts.push("尚未查重");
  }
  if (store.selectedCount) parts.push(`已勾选 ${store.selectedCount} 张`);
  return parts.join(" · ");
});
const panelTail = computed(() => {
  if (store.running && store.progressTotal) {
    return `${store.progressDone}/${store.progressTotal} · ${stageLabel.value}`;
  }
  if (store.deleting && store.deleteTotal) {
    return `删除 ${store.deleteDone}/${store.deleteTotal}`;
  }
  if (hasResult.value && report.value) {
    return `阈值 ${report.value.threshold.toFixed(2)} · ${((report.value.elapsed_ms ?? 0) / 1000).toFixed(1)}s`;
  }
  return "";
});

/** 读数条（5 格，口径：查重的结论） */
const readoutItems = computed<ReadoutItem[]>(() => {
  const r = report.value;
  return [
    {
      label: "重复组",
      value: groups.value.length,
      unit: "组",
      foot: r ? `完全 ${r.exact_groups} · 相似 ${r.similar_groups}` : "尚未查重",
    },
    {
      label: "可释放",
      value: r ? formatSize(store.reclaimableBytes) : "—",
      foot: r ? `全库 ${r.total_photos} 张照片` : "运行一次全库查重",
    },
    {
      label: "已勾选",
      value: store.selectedCount,
      unit: "张",
      foot: store.selectedCount ? `可释放 ${formatSize(store.selectedBytes)}` : "在分组里逐张勾选",
    },
    {
      label: "相似阈值",
      value: store.threshold.toFixed(2),
      foot: store.includeSimilar ? "向量余弦 ≥ 此值视为相似" : "相似检测已关闭",
    },
    {
      label: "入库冗余行",
      value: dupRows.value,
      unit: "行",
      tone: dupRows.value ? "alert" : undefined,
      foot: dupRows.value ? "可一键清理（不动磁盘）" : "读数与真实张数一致",
    },
  ];
});
</script>

<template>
  <ScanShell
    title="图片扫描"
    :status="panelStatus"
    :status-tone="panelStatusTone"
    :meta="panelMeta"
    desc="全库找重复：内容哈希一致的字节副本 + 画面相似的尺寸/格式副本；每组默认保留分辨率最高的一张。"
    :tail="panelTail"
    :tabs="panelTabs"
    active="dedupe"
    @pick="(k) => router.push({ path: '/scan', query: { tab: k } })"
  >
    <template #readout>
      <ReadoutStrip :items="readoutItems" layout="stacked" />
    </template>

  <section class="dp">
    <!-- ① 查重判据条：效果图未画出这组控件，但它们是真实功能 ——
         压成一行挂在双栏上方，不塞进左卡（那会打破「重复组」卡的头身比）。 -->
    <div class="dp-criteria slip">
      <span class="dpc-title">查重判据</span>
      <label class="dp-switch">
        <input
          type="checkbox"
          :checked="store.includeExact"
          :disabled="store.running"
          @change="store.setIncludeExact(($event.target as HTMLInputElement).checked)"
        />
        完全重复（内容哈希）
      </label>
      <label class="dp-switch">
        <input
          type="checkbox"
          :checked="store.includeSimilar"
          :disabled="store.running"
          @change="store.setIncludeSimilar(($event.target as HTMLInputElement).checked)"
        />
        画面相似（向量阈值）
      </label>
      <div class="dpc-thr" :class="{ 'is-off': !store.includeSimilar }">
        <span class="dpc-thr-label">相似度阈值</span>
        <input
          class="dp-range"
          type="range"
          min="0.8"
          max="1"
          step="0.01"
          :value="store.threshold"
          :disabled="store.running || !store.includeSimilar"
          aria-label="相似度阈值"
          @input="store.setThreshold(Number(($event.target as HTMLInputElement).value))"
        />
        <span class="dpc-thr-value">{{ store.threshold.toFixed(2) }}</span>
      </div>
      <span class="dpc-sp" />
      <button v-if="hasResult && !store.running" class="dp-mini" @click="store.reset()">清空结果</button>
      <button
        v-if="!store.running"
        class="btn btn-primary"
        :disabled="!canScan"
        :title="store.deleting ? '正在删除已勾选的照片，完成或失败后即可重新扫描' : '全库查重'"
        @click="start"
      >
        {{ store.deleting ? "删除处理中…" : "开始扫描全库" }}
      </button>
      <button v-else class="btn dp-danger-soft" :disabled="store.stopping" @click="store.stop()">
        {{ store.stopping ? "正在停止…" : "停止" }}
      </button>
      <p class="dpc-hint">{{ hint }}</p>
    </div>

    <!-- ② 进度 -->
    <div v-if="store.running" class="dp-progress">
      <div class="dp-progress-head">
        <span class="dp-stage">{{ stageLabel }}</span>
        <span class="dp-progress-text">{{ store.progressText }}</span>
        <span v-if="store.progressTotal" class="dp-progress-num">
          {{ store.progressDone }} / {{ store.progressTotal }}
        </span>
      </div>
      <div class="dp-bar"><i :style="{ width: `${progressPercent}%` }" /></div>
    </div>

    <!-- ②b 删除进度：移入回收站是批量磁盘操作，必须让用户看见"还在动" -->
    <div v-if="store.deleting && store.deleteTotal > 0" class="dp-progress dp-progress-del">
      <div class="dp-progress-head">
        <span class="dp-stage">移入回收站</span>
        <span class="dp-progress-text">
          正在处理 {{ store.deleteDone }} / {{ store.deleteTotal }} 张（成功
          {{ store.deleteOk }} · 失败 {{ store.deleteFailed }}）
        </span>
        <span v-if="store.deleteTotal" class="dp-progress-num">{{ deletePercent }}%</span>
      </div>
      <div class="dp-bar"><i :style="{ width: `${deletePercent}%` }" /></div>
    </div>

    <!-- 入库历史冗余行：同一张照片被记了多行 → 「已入库」读数虚高，可一键清理 -->
    <div v-if="dupRows > 0 && !store.running" class="dp-warn dp-warn-soft">
      <div>
        库里有 <b>{{ dupRows }}</b> 行重复的入库记录（同一张照片被记了多次，「已入库」读数会因此虚高）。
        清理只删数据库里的冗余行，<b>不动磁盘照片</b>。
      </div>
      <button class="dp-mini" :disabled="pruning" @click="askPrune = true">
        {{ pruning ? "清理中…" : "清理重复行" }}
      </button>
    </div>

    <!-- 错误态 -->
    <div v-if="store.error" class="dp-error">
      <span>{{ store.error }}</span>
      <button class="dp-mini" @click="store.error = ''">知道了</button>
    </div>

    <!-- HEIC 能力提示（缺 HEIF 扩展时，HEIC 照片解不出缩略图/向量） -->
    <div v-if="store.heic && !store.heic.available" class="dp-warn">
      HEIC（iPhone 照片）解码不可用：{{ store.heic.reason }}
    </div>

    <!-- 无向量提示：相似检测被跳过时的唯一解释来源 -->
    <div v-if="needVectorHint" class="dp-warn dp-warn-soft">
      <div>
        <template v-if="report?.similar_skipped_reason">{{ report.similar_skipped_reason }}</template>
        <template v-else>
          有 {{ report?.skipped_unencoded }} 张照片没有图像向量，已跳过相似检测（不影响完全重复判定）。
        </template>
      </div>
      <button class="dp-mini" @click="goScan">去扫描入库</button>
    </div>

    <!-- ③ 双栏：左「重复组」列表 + 右「对比预览」 -->
    <div v-if="groups.length" class="dupe-grid">
      <!-- 左：重复组列表 -->
      <section class="dp-card slip" aria-label="重复组">
        <div class="dp-card-head">
          <div class="ch-main">
            <span class="card-title">重复组</span>
            <span class="card-meta">{{ groups.length }} 组 · 按可回收空间排序</span>
          </div>
          <div class="ch-side">
            <span class="dp-tag" :class="{ 'is-on': store.selectedCount > 0 }">
              已选 {{ store.selectedCount }} 张
            </span>
          </div>
        </div>

        <div class="group-list">
          <template v-for="g in store.pageGroups" :key="g.key">
            <div
              :ref="(el) => setCardEl(g.key, el)"
              class="group-row"
              :class="{ 'is-preview': focusKey === g.key }"
              role="button"
              tabindex="0"
              :aria-expanded="focusKey === g.key"
              :aria-label="`查看 ${rowName(g)} 的重复组`"
              @click="focusRow(g)"
              @keydown.enter.prevent="focusRow(g)"
              @keydown.space.prevent="focusRow(g)"
            >
              <input
                type="checkbox"
                class="row-check"
                :checked="groupAllSelected(g)"
                :indeterminate.prop="groupPartial(g)"
                :disabled="store.deleting"
                :aria-label="`全选该组的可删副本（${rowName(g)}）`"
                @click.stop
                @change.stop="store.selectGroup(g, !groupAllSelected(g))"
              />
              <button class="grp-thumb" type="button" :title="`${rowName(g)}\n点击看大图`"
                      :aria-label="`预览 ${rowName(g)}`"
                      @click.stop="openPreview(g, store.keepOf(g))">
                <img v-if="thumbSrc(store.keepOf(g))" :src="thumbSrc(store.keepOf(g))" alt="" loading="lazy" />
                <span v-else class="grp-noimg">{{ (rowName(g).slice(0, 1) || "?").toUpperCase() }}</span>
              </button>
              <span class="grp-main">
                <span class="grp-name" :title="rowName(g)">{{ rowName(g) }}</span>
                <span class="grp-sub" :title="rowSub(g)">{{ rowSub(g) }}</span>
              </span>
              <span class="grp-num is-big" :title="`删掉其余可省 ${formatSize(g.reclaimable_bytes)}`">
                {{ formatSize(g.reclaimable_bytes) }}
              </span>
              <span class="grp-num">{{ groupStateText(g) }}</span>
            </div>

            <!-- 展开的文件夹明细：勾选单位仍是文件夹（保留文件夹整行不可勾） -->
            <div v-if="focusKey === g.key" class="group-detail">
              <div
                v-for="cell in focusCells"
                :key="cell.dir"
                class="cell-row"
                :class="{ 'is-keep': cell.isKeepFolder }"
              >
                <input
                  v-if="!cell.isKeepFolder"
                  type="checkbox"
                  class="row-check"
                  :checked="cellSelected(g, cell)"
                  :indeterminate.prop="cellPartial(g, cell)"
                  :disabled="store.deleting"
                  :aria-label="`删除该文件夹的 ${cell.items.length} 份相同照片`"
                  @change="store.selectCell(g, cell.dir, !cellSelected(g, cell))"
                />
                <span v-else class="cell-lock" :title="`保留：${cell.keepPath ?? store.keepOf(g)}`">保留</span>

                <button class="grp-thumb" type="button" :title="`${cell.items[0].path}\n点击看大图`"
                        :aria-label="`预览 ${cellTitleOf(cell)}`"
                        @click="openPreview(g, cell.items[0].path)">
                  <img v-if="thumbSrc(cell.items[0].path)" :src="thumbSrc(cell.items[0].path)" alt="" loading="lazy" />
                  <span v-else class="grp-noimg">{{ (cell.items[0].file_name.slice(0, 1) || "?").toUpperCase() }}</span>
                </button>

                <div class="cell-main">
                  <span class="cell-name">
                    {{ cell.isKeepFolder ? cellTitleOf(cell) + " · 保留" : cellTitleOf(cell) }}
                    <span class="cell-dims">{{ cellDims(cell) }} · {{ formatSize(cellBytes(cell)) }}</span>
                  </span>
                  <span class="cell-sub" :title="cell.dir">{{ cell.dir || "地址未知" }}</span>
                  <span class="cell-files" :title="cellFileList(cell)">{{ cellFileList(cell) }}</span>
                </div>

                <button
                  v-if="!cell.isKeepFolder"
                  class="dp-mini cell-setkeep"
                  type="button"
                  :disabled="store.deleting"
                  :title="`改选保留：${cell.items[0].path}`"
                  @click="store.setKeep(g, cell.items[0].path)"
                >
                  设为保留
                </button>
              </div>
              <p v-if="focusCells.some((c) => c.isKeepFolder && c.items.length > 1)" class="cell-note">
                保留文件夹里还有
                {{ focusCells.find((c) => c.isKeepFolder)!.items.length - 1 }} 份相同照片，本工具不动它们
              </p>
            </div>
          </template>
        </div>

        <div v-if="store.pageCount > 1" class="dp-pager">
          <button class="dp-mini" :disabled="store.page <= 0" @click="store.setPage(store.page - 1)">
            上一页
          </button>
          <span>第 {{ store.page + 1 }} / {{ store.pageCount }} 页 · 共 {{ groups.length }} 组</span>
          <button
            class="dp-mini"
            :disabled="store.page >= store.pageCount - 1"
            @click="store.setPage(store.page + 1)"
          >
            下一页
          </button>
        </div>

        <!-- 底部常驻操作条：先告诉“已选多少、能腾多少”，再给两档删除 -->
        <div class="foot-bar">
          <span class="foot-read">
            已选 <b>{{ store.selectedCount }}</b> 张 · 可腾 <b>{{ formatSize(store.selectedBytes) }}</b>
          </span>
          <span class="foot-sp" />
          <button class="dp-mini" :disabled="store.deleting" @click="store.selectAll()">全选可删</button>
          <button class="dp-mini" :disabled="store.deleting" @click="store.clearSelection()">全不选</button>
          <button class="btn dp-secondary" :disabled="!store.canDelete" @click="askDelete('records')">
            仅删除记录
          </button>
          <button class="btn dp-danger-soft" :disabled="!store.canDelete" @click="askDelete('trash')">
            移入回收站
          </button>
        </div>
      </section>

      <!-- 右：对比预览 -->
      <aside class="dp-card slip cmp-card" aria-label="对比预览">
        <div class="dp-card-head">
          <div class="ch-main">
            <span class="card-title">对比预览</span>
            <span v-if="focusGroup" class="card-meta">{{ rowName(focusGroup) }} · {{ focusGroup.items.length }} 张副本</span>
          </div>
          <div class="ch-side">
            <span v-if="cmpCandidates.length > 1" class="cmp-idx">
              {{ Math.min(cmpDropIdx, cmpCandidates.length - 1) + 1 }} / {{ cmpCandidates.length }}
            </span>
            <button
              v-if="cmpCandidates.length > 1"
              class="dp-mini cmp-nav"
              type="button"
              aria-label="上一张候删项"
              @click="cmpShift(-1)"
            >‹</button>
            <button
              v-if="cmpCandidates.length > 1"
              class="dp-mini cmp-nav"
              type="button"
              aria-label="下一张候删项"
              @click="cmpShift(1)"
            >›</button>
            <button
              v-if="previewGroup && previewGroup.key === focusGroup?.key"
              class="dp-mini cmp-nav"
              type="button"
              aria-label="灯箱全屏对比"
              title="灯箱全屏对比"
              @click="openPreview(focusGroup!, store.keepOf(focusGroup!))"
            >⤢</button>
          </div>
        </div>

        <div v-if="cmpKeep && cmpDrop" class="cmp-scroll">
          <div class="cmp-pair">
            <figure class="cmp-cell">
              <span class="cmp-badge is-keep">保留</span>
              <button class="cmp-img" type="button" :title="`${cmpKeep.path}\n点击看大图`"
                      @click="openPreview(focusGroup!, cmpKeep.path)">
                <img v-if="thumbSrc(cmpKeep.path)" :src="thumbSrc(cmpKeep.path)" alt="保留的那张" loading="lazy" />
                <span v-else class="grp-noimg">{{ (cmpKeep.file_name.slice(0, 1) || "?").toUpperCase() }}</span>
              </button>
            </figure>
            <figure class="cmp-cell is-drop">
              <span class="cmp-badge is-drop">可删</span>
              <button class="cmp-img" type="button" :title="`${cmpDrop.path}\n点击看大图`"
                      @click="openPreview(focusGroup!, cmpDrop.path)">
                <img v-if="thumbSrc(cmpDrop.path)" :src="thumbSrc(cmpDrop.path)" alt="候删的那张" loading="lazy" />
                <span v-else class="grp-noimg">{{ (cmpDrop.file_name.slice(0, 1) || "?").toUpperCase() }}</span>
              </button>
            </figure>
          </div>

          <div class="cmp-meta">
            <div>左 · <b>{{ itemDims(cmpKeep) }}</b> · {{ formatSize(cmpKeep.size_bytes) }} · {{ cmpKeep.dir }}</div>
            <div>右 · <b>{{ itemDims(cmpDrop) }}</b> · {{ formatSize(cmpDrop.size_bytes) }} · {{ cmpDrop.dir }}</div>
          </div>

          <div class="cmp-split">
            <div class="sec-title">
              差异
              <span class="sec-line" />
              <span class="sec-mono">{{ diffTag }}</span>
            </div>
            <div class="cmp-meta is-note">{{ diffNote }}</div>
          </div>
        </div>
        <p v-else class="cmp-empty">选择左侧任意一组查看保留 / 可删对比。</p>
      </aside>
    </div>

    <!-- 报告脚注：读数条之外的口径细节（耗时/模型/同址合并） -->
    <p v-if="hasResult && report && !store.running" class="dp-sum-note">
      阈值 {{ report.threshold.toFixed(2) }} · 耗时 {{ ((report.elapsed_ms ?? 0) / 1000).toFixed(1) }}s
      <template v-if="report.stage_ms">
        （遍历 {{ (report.stage_ms.collect / 1000).toFixed(1) }} / 哈希
        {{ (report.stage_ms.hash / 1000).toFixed(1) }} / 相似
        {{ (report.stage_ms.similar / 1000).toFixed(1) }}）
      </template>
      <template v-if="report.embedding_model"> · 向量 {{ report.embedding_model }}</template>
      <template v-if="(report.collapsed_same_file ?? 0) > 0">
        · 同址合并 {{ report.collapsed_same_file }} 条
      </template>
    </p>

    <!-- 空态 -->
    <EmptyState
      v-if="hasResult && !store.running && !groups.length"
      icon="🧹"
      title="没有发现重复照片"
      :description="
        store.includeSimilar
          ? '可以调低相似度阈值再扫一次；若刚导入大量照片，建议先做一次扫描入库（相似判定依赖图像向量）。'
          : '当前只比较文件内容是否完全相同。勾选『画面相似』可以再找同一张图的不同尺寸/格式副本。'
      "
      action-label="调低阈值？点这里重扫"
      @action="start"
    />

    <!-- 未扫描的空态：只在「没在跑、也没有任何结果」时出现。
         ⚠️ 条件曾是 `!store.running` —— 有结果时它也成立，导致底部空态与
         结果区同屏渲染（用户截图：结果塌陷时与放大镜空态叠在一起）。 -->
    <EmptyState
      v-else-if="!store.running && !hasResult"
      icon="🔍"
      title="全库重复照片检测"
      description="点『开始扫描全库』：先按文件内容找出完全一样的副本，再按图像向量找出画面相同但尺寸/格式不同的照片。"
    />

    <!-- 大图预览（与时间线 / 相册详情同一个灯箱） -->
    <PhotoLightbox
      v-if="previewGroup"
      :key="`${previewGroup.key}:${previewIndex}`"
      :photos="previewPhotos"
      :index="previewIndex"
      @close="previewGroup = null"
    />

    <!-- 删除确认（两档各自一个文案） -->
    <ConfirmDialog
      :visible="pendingMode !== null"
      :title="dialogTitle"
      :message="dialogMessage"
      :confirm-text="pendingMode === 'trash' ? '移入回收站' : '仅删除记录'"
      cancel-text="取消"
      :danger="true"
      @confirm="confirmDelete"
      @cancel="pendingMode = null"
    />

    <!-- 清理入库重复行（只删数据库冗余，不动文件） -->
    <ConfirmDialog
      :visible="askPrune"
      title="清理重复入库行"
      :message="`将删除 ${dupRows} 行历史冗余的入库记录（同一张照片被记了多次），并级联清掉它们对应的向量、分类命中与缩略图缓存行。\n磁盘上的照片文件不会被删除，清理后「已入库」读数会回到真实张数。`"
      confirm-text="清理"
      cancel-text="取消"
      :danger="true"
      @confirm="pruneDuplicateRows"
      @cancel="askPrune = false"
    />
  </section>
  </ScanShell>
</template>

<style scoped>
/* 版面：填满 ScanShell 正文，让双栏自己吃剩余高度（列表内滚，页面不滚） */
.dp {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

/* 空态在 flex 列里允许收缩（EmptyState 自带 72px 大 padding，不收会被
   挤压变形；收缩后由 .scan-body 统一滚动） */
.dp > :deep(.empty-state) {
  flex: none;
  min-height: 0;
  padding-top: 40px;
  padding-bottom: 40px;
}

/* ── ① 查重判据条 ───────────────────────────────────────────────────────
   纸片面（.slip），材质只由最外层 ScanShell 承担。一行放下判据 + 阈值 + 动作，
   第二行是阈值的语义提示（调高调低会怎样，不能让用户猜）。 */
.dp-criteria {
  flex: none;
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-radius: 12px;
}
.dpc-title {
  font-size: 13px;
  font-weight: 690;
  letter-spacing: -0.012em;
  color: var(--fg);
  white-space: nowrap;
}
.dp-switch {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--fg);
  cursor: pointer;
  min-height: 24px;
  white-space: nowrap;
}
.dp-switch input {
  width: 15px;
  height: 15px;
  accent-color: var(--color-primary);
  cursor: pointer;
}
.dpc-thr {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}
.dpc-thr.is-off {
  opacity: 0.55;
}
.dpc-thr-label {
  font-size: 12px;
  color: var(--fg-2);
  white-space: nowrap;
}
.dp-range {
  width: 130px;
  accent-color: var(--color-primary);
  cursor: pointer;
}
.dp-range:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}
.dpc-thr-value {
  font-size: 14px;
  font-weight: var(--fw-em);
  color: var(--fg);
  font-variant-numeric: tabular-nums;
  min-width: 34px;
}
.dpc-sp {
  flex: 1;
}
.dpc-hint {
  flex-basis: 100%;
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--fg-2);
}

/* ── ③ 双栏 ─────────────────────────────────────────────────────────────
   ⚠️ min-height 下限（BUG-2026-1202-003 的结论迁移）：这里处在
   ScanShell 100vh flex 链上，只写 min-height:0 时窗口矮于内容（结果一出，
   判据条/进度/双栏/脚注堆起来）本栏会被压到接近 0 高，卡片内部行以
   overflow:visible 画出卡框、与分页条/脚注/空态叠成一片。
   给实测内容高度下限（头 + ≥5 行 + 分页 + 脚条 ≈ 430px），空间不足时
   由 .scan-body 出滚动条，列表卡内仍内滚 —— 溢出交给滚动容器，不交给邻居。 */
.dupe-grid {
  flex: 1;
  min-height: 430px;
  display: grid;
  grid-template-columns: minmax(0, 1.45fr) minmax(0, 1fr);
  gap: 12px;
}

/* 卡片：纸片面 + 细边（材质只由最外层 ScanShell 承担） */
.dp-card {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  padding: 13px 16px;
  border: 1px solid var(--rule);
  border-radius: 14px;
}
.dp-card-head {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}
.ch-main {
  display: flex;
  align-items: baseline;
  gap: 9px;
  min-width: 0;
}
.card-title {
  font-size: 14px;
  font-weight: 690;
  letter-spacing: -0.012em;
  white-space: nowrap;
  color: var(--fg);
}
.card-meta {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.ch-side {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
  white-space: nowrap;
}
/* 「已选 N 张」小胶囊：有勾选时琥珀面墨，平时中性 */
.dp-tag {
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
.dp-tag.is-on {
  color: var(--brand-ink);
  background: var(--brand-soft);
}

/* ── 左卡：组行列表 ─────────────────────────────────────────────────────
   min-height:120px（≈3 行）防矮窗压缩到不可读；行溢出交给列表自身滚动，
   分页与脚条始终在自己的高度带内，不再与行叠。 */
.group-list {
  flex: 1;
  min-height: 120px;
  display: flex;
  flex-direction: column;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.group-row {
  display: grid;
  grid-template-columns: 17px 40px minmax(0, 1fr) 78px 64px;
  align-items: center;
  gap: 10px;
  padding: 7px 6px;
  border-radius: 10px;
  border-bottom: 1px solid var(--rule);
  transition: background 0.15s ease;
  cursor: pointer;
}
.group-row:hover {
  background: var(--hover);
}
/* 焦点行（展开明细 + 右卡正在对比它）：琥珀浅底 + 左缘实条 */
.group-row.is-preview {
  background: var(--brand-soft);
  box-shadow: inset 2px 0 0 var(--brand);
}
.group-row.is-preview .grp-sub {
  color: var(--fg-2);
}
.group-row.is-preview .grp-num {
  color: var(--fg);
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
/* 保留文件夹的锁徽：占掉勾选框的位置，说明“这一行不可勾” */
.cell-lock {
  width: 17px;
  height: 21px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 5px;
  font-size: 9px;
  font-weight: 700;
  color: var(--brand-ink);
  background: var(--brand-soft);
  flex: none;
}
.grp-thumb {
  width: 40px;
  height: 32px;
  border-radius: 7px;
  overflow: hidden;
  padding: 0;
  border: 0;
  background: var(--hover);
  box-shadow: inset 0 0 0 1px var(--rule);
  cursor: zoom-in;
  flex: none;
  position: relative;
}
.grp-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.grp-noimg {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  font-size: 15px;
  font-weight: 600;
  color: color-mix(in srgb, var(--fg) 40%, transparent);
}
.grp-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.grp-name {
  font-size: 12.5px;
  font-weight: 630;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  color: var(--fg);
}
.grp-sub {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.grp-num {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11.5px;
  font-weight: 640;
  font-variant-numeric: tabular-nums;
  color: var(--fg-2);
  text-align: right;
  white-space: nowrap;
}
.grp-num.is-big {
  color: var(--fg);
}

/* 展开的文件夹明细 */
.group-detail {
  display: flex;
  flex-direction: column;
  padding: 2px 0 6px 33px;
  border-bottom: 1px solid var(--rule);
}
.cell-row {
  display: grid;
  grid-template-columns: 17px 40px minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 6px 6px;
  border-radius: 10px;
}
.cell-row:hover {
  background: var(--hover);
}
.cell-row.is-keep {
  cursor: default;
}
.cell-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.cell-name {
  font-size: 12px;
  font-weight: 630;
  color: var(--fg);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.cell-dims {
  margin-left: 6px;
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10.5px;
  font-weight: 500;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
}
.cell-sub {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10px;
  color: var(--fg-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.cell-files {
  font-size: 10.5px;
  line-height: 1.5;
  color: var(--fg-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.cell-setkeep {
  min-height: 24px;
  padding: 2px 8px;
  font-size: 11.5px;
}
.cell-note {
  margin: 4px 6px 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--fg-2);
}

.dp-pager {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  font-size: 12.5px;
  color: var(--fg-2);
  padding: 8px 0 2px;
}

/* 底部常驻操作条（foot-bar）：先读数后动作 */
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
.dp-secondary {
  border: 1px solid var(--rule);
  background: transparent;
  color: var(--fg);
}

/* ── 右卡：对比预览 ───────────────────────────────────────────────────── */
.cmp-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.cmp-pair {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 9px;
}
.cmp-cell {
  position: relative;
  min-width: 0;
  margin: 0;
}
.cmp-img {
  display: block;
  width: 100%;
  aspect-ratio: 4 / 3;
  padding: 0;
  border: 0;
  border-radius: 10px;
  overflow: hidden;
  background: var(--hover);
  box-shadow: inset 0 0 0 1px var(--rule);
  cursor: zoom-in;
  position: relative;
}
.cmp-img img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
/* 可删那张压一层暗角 + 斜纹：两张并排时不靠猜 */
.cmp-cell.is-drop .cmp-img img {
  filter: saturate(0.55) brightness(0.86);
}
.cmp-cell.is-drop .cmp-img::after {
  content: "";
  position: absolute;
  inset: 0;
  background: repeating-linear-gradient(135deg, color-mix(in srgb, var(--red) 16%, transparent) 0 2px, transparent 2px 7px);
  pointer-events: none;
}
/* 徽标：深墨字压亮面（标识牌口径；白字压红底实测只有 3.07:1，不许用） */
.cmp-badge {
  position: absolute;
  top: 6px;
  left: 6px;
  z-index: 1;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 650;
  white-space: nowrap;
}
.cmp-badge.is-keep {
  color: var(--badge-ink);
  background: var(--lime);
}
.cmp-badge.is-drop {
  color: var(--badge-ink);
  background: var(--red);
}
.cmp-meta {
  margin-top: 5px;
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 9.5px;
  line-height: 1.5;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.cmp-meta b {
  color: var(--fg);
  font-weight: 640;
}
.cmp-meta.is-note {
  margin-top: 6px;
  white-space: normal;
  line-height: 1.6;
  font-size: 10.5px;
}
.cmp-split {
  margin-top: 9px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
}
.sec-title {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: var(--fg-2);
  white-space: nowrap;
}
.sec-line {
  flex: 1;
  height: 1px;
  background: var(--rule);
}
.sec-mono {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 9.5px;
  color: var(--fg-2);
}
.cmp-empty {
  margin: 8px 2px;
  font-size: 12px;
  color: var(--fg-2);
}
.cmp-idx {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10.5px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
}
.cmp-nav {
  min-width: 26px;
  min-height: 26px;
  padding: 0;
  font-size: 13px;
  line-height: 1;
}

/* ── 报告脚注 ─────────────────────────────────────────────────────────── */
.dp-sum-note {
  flex: none;
  margin: 0;
  font-size: 11px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
}

.dp-mini {
  border: 1px solid var(--rule);
  background: transparent;
  color: var(--fg-2);
  border-radius: 7px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  min-height: 28px;
}
.dp-mini:hover:not(:disabled) {
  color: var(--fg);
  background: var(--hover);
}
.dp-mini:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

/* ── 进度 / 提示（沿用原版式） ─────────────────────────────────────────── */
.dp-progress {
  flex: none;
  border: 1px solid var(--rule);
  border-radius: 12px;
  padding: 10px 14px;
  background: color-mix(in srgb, var(--fg) 3%, transparent);
}
.dp-progress-head {
  display: flex;
  gap: 10px;
  align-items: baseline;
  font-size: 12.5px;
  color: var(--fg-2);
  margin-bottom: 8px;
}
.dp-stage {
  color: var(--fg);
  font-weight: var(--fw-em);
}
.dp-progress-text {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.dp-progress-num {
  font-variant-numeric: tabular-nums;
}
.dp-bar {
  height: 6px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--fg) 12%, transparent);
  overflow: hidden;
}
.dp-bar i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--color-primary);
  transition: width var(--dur-2);
}
/* 删除进度：用危险色与「扫描进度」区分开（一个在算、一个在删文件） */
.dp-progress-del {
  border-color: color-mix(in srgb, var(--color-danger) 45%, transparent);
  background: color-mix(in srgb, var(--color-danger) 6%, transparent);
}
.dp-progress-del .dp-bar i {
  background: var(--color-danger);
}

.dp-error {
  flex: none;
  display: flex;
  align-items: center;
  gap: 12px;
  border: 1px solid color-mix(in srgb, var(--color-danger) 45%, transparent);
  background: color-mix(in srgb, var(--color-danger) 10%, transparent);
  color: var(--color-danger-text, var(--fg));
  border-radius: 10px;
  padding: 9px 12px;
  font-size: 12.5px;
}
.dp-warn {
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
.dp-warn > div {
  flex: 1;
}
.dp-warn-soft {
  border-style: dashed;
  background: color-mix(in srgb, var(--fg) 4%, transparent);
  border-color: var(--rule);
  color: var(--fg-2);
}

/* 停止 / 回收站：软红。破坏性动作但不必用到满红 */
.dp-danger-soft {
  color: var(--c-danger);
  border: 1px solid color-mix(in srgb, var(--c-danger) 28%, transparent);
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
}
.dp-danger-soft:hover:not(:disabled) {
  background: color-mix(in srgb, var(--c-danger) 18%, transparent);
}

/* ── 窄屏：双栏折单栏 ─────────────────────────────────────────────────── */
@media (max-width: 1180px) {
  .dupe-grid {
    grid-template-columns: minmax(0, 1fr);
    /* 单栏纵向堆叠后内容更高，下限交给自然高度 + 滚动，不再强制撑到 430px */
    min-height: 0;
    flex: none;
  }
  .cmp-scroll {
    flex: none;
    max-height: 480px;
  }
}
@media (max-width: 900px) {
  .dp-criteria {
    padding: 10px 12px;
    gap: 10px;
  }
  .dpc-hint {
    display: none;
  }
  .group-row {
    grid-template-columns: 17px 40px minmax(0, 1fr) 64px;
  }
  .grp-num:not(.is-big) {
    display: none;
  }
  .group-detail {
    padding-left: 8px;
  }
}
</style>
