<script setup lang="ts">
/**
 * 地点画廊（FEAT-049）—— 智慧相册「地点」tab
 *
 * 数据源：photo_content_scan 的 GPS 坐标经 geo_index **离线**反查省/市
 * （万张 <1s，零网络），并回写 location 列作持久缓存（下次 0 反查成本）。
 * 无 GPS / 境外照片归入「未记录地点」组，弱化展示、固定排最后。
 *
 * 两级视图（与 CategoryGallery 同构）：
 *  1. 地点卡片网格：地名 + 张数徽标 + 代表封面
 *  2. 点击地点 → 照片网格 + PhotoLightbox 大图
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import { invoke, convertFileSrc } from "@tauri-apps/api/core";
import { useThemeStore } from "../stores/theme";
import { useNotify } from "../composables/useNotify";
import { useAlbumStore } from "../stores/album";
import { getThumbs } from "../utils/thumbQueue";
import PhotoLightbox from "./PhotoLightbox.vue";
import PhotoActionMenu from "./PhotoActionMenu.vue";
import PhotoDeleteDialog, { type DeleteMode } from "./PhotoDeleteDialog.vue";
import SelectAllCheckbox from "./SelectAllCheckbox.vue";
import LocationMap from "./ui/LocationMap.vue";
import StatBand, { type StatItem } from "./ui/StatBand.vue";
import { usePhotoActions } from "../composables/usePhotoActions";
import { usePhotoExport } from "../composables/usePhotoExport";
import { trace } from "../utils/trace";
import type { ContentSearchHit, LocationGroupRow, PhotoLocationBatchOutcome } from "../types/content";

const theme = useThemeStore();
const notify = useNotify();
const albumStore = useAlbumStore();

const UNKNOWN_LABEL = "未记录地点";

/* -------------------- 数据 -------------------- */
const loading = ref(true);
const error = ref("");
const groups = ref<LocationGroupRow[]>([]);
const thumbMap = ref<Record<string, string>>({});

/** 有地名的组（未记录组由后端排最后，前端按 location === null 分流展示） */
const namedGroups = computed(() => groups.value.filter((g) => g.location !== null));
const unknownGroup = computed(() => groups.value.find((g) => g.location === null) ?? null);

/**
 * FEAT-103：地点页视图切换（地图 / 卡片）
 *
 * 为什么默认地图：地点数据的价值在于「空间分布」，而卡片网格只能回答
 * "有多少个城市"，回答不了"它们在哪、有多密集"。地图一眼能看出
 * "我的照片集中在一两个城市" 或 "遍布全国" —— 这是卡片做不到的。
 * 但卡片视图保留（切换）：找具体某个城市的照片时，列表比在地图上瞄准更快。
 */
type LocView = "map" | "list";
const view = ref<LocView>("map");
/** 地图上被点击的城市名（用于同步高亮卡片、以及打开详情） */
const mapActive = ref<string | null>(null);

/** 有 GPS 坐标的城市组（地图能用得上的那些） */
const mappedGroups = computed(() => namedGroups.value.filter((g) => g.lat != null && g.lon != null));

/** 无坐标的城市数（有地名但没存坐标 —— 老数据/手工填的地点） */
const noCoordCount = computed(() => namedGroups.value.length - mappedGroups.value.length);

/**
 * 顶部统计数据带（FEAT-103：统计不删，只去壳）
 * 这几项是"地点功能是否在工作"的唯一可读证据：
 *   有地点城市 / GPS 覆盖 / 未记录 / 最大聚集
 * 尤其是 **GPS 覆盖** —— UX 评审指出用户看到"0 个城市"时分不清
 * 是"照片没 GPS"还是"功能坏了"。给出百分比一眼可判。
 */
const statItems = computed<StatItem[]>(() => {
  const total = groups.value.reduce((n, g) => n + g.count, 0);
  const unknown = unknownGroup.value?.count ?? 0;
  const covered = total - unknown;
  const pct = total > 0 ? (covered / total) * 100 : 0;
  const max = mappedGroups.value.reduce<(typeof mappedGroups.value)[number] | null>(
    (best, g) => (best === null || g.count > best.count ? g : best),
    null,
  );
  return [
    { label: "有地点城市", value: mappedGroups.value.length, delta: mappedGroups.value.length ? "已点亮" : "无坐标" },
    {
      label: "GPS 覆盖",
      value: pct.toFixed(1),
      unit: "%",
      delta: `${covered} / ${total}`,
      tone: pct > 0 ? "up" : "mute",
    },
    { label: "未记录", value: unknown, delta: "无定位", tone: "mute" },
    ...(max
      ? [
          {
            label: "最大聚集",
            value: max.count,
            unit: "张",
            delta: (max.location ?? "").replace(/[省市]$/, ""),
          },
        ]
      : []),
  ];
});

/** 地图点位点击：直接打开该城市的照片网格（与卡片点击同一路径） */
function onMapPick(g: { location: string | null }) {
  mapActive.value = g.location;
  const hit = namedGroups.value.find((x) => x.location === g.location);
  if (hit) openGroup(hit);
}

async function load() {
  loading.value = true;
  error.value = "";
  // CS2：关键数据入口带出入口日志（含耗时与错误）
  const done = trace("LocationGallery.load", async () => {
    groups.value = await invoke<LocationGroupRow[]>("list_photo_locations");
    await loadCoverThumbs();
  });
  try {
    await done();
  } catch (e) {
    error.value = String(e);
  } finally {
    loading.value = false;
  }
}

async function loadCoverThumbs() {
  const byAlbum = new Map<number, string[]>();
  for (const g of groups.value) {
    if (!g.cover_path || thumbMap.value[g.cover_path]) continue;
    const aid = g.cover_album_id ?? 0;
    if (!byAlbum.has(aid)) byAlbum.set(aid, []);
    byAlbum.get(aid)!.push(g.cover_path);
  }
  await Promise.all(
    [...byAlbum.entries()].map(async ([aid, paths]) => {
      try {
        const pairs = await getThumbs(aid, paths);
        for (const [path, thumb] of pairs) if (!thumbMap.value[path]) thumbMap.value[path] = thumb;
      } catch {
        /* 封面缺图不阻塞 */
      }
    }),
  );
}

/* -------------------- 视图 2：地点照片网格 -------------------- */
/* 分页热加载（FEAT-204）：旧实现一次 invoke 拉全量 + 全量缩略图生成，
   大地点（数千张）点击后要等完全部解码才见首屏（「硬解」）。
   与 FEAT-200（分类/人物画廊）同口径：首屏 300 / 步进 150 /
   哨兵 IntersectionObserver rootMargin 400px（提前预加载），
   缩略图只给**新追加的一页**入队（thumbMap 全局缓存去重）。 */
const PAGE_FIRST = 300;
const PAGE_STEP = 150;

const activeGroup = ref<LocationGroupRow | null>(null);
const photos = ref<ContentSearchHit[]>([]);
const photosLoading = ref(false);
/** 翻页中（第 2 页起；首屏用 photosLoading） */
const loadingMore = ref(false);
/** 已到末页（返回条数 < 步长即认定，与后端 OFFSET 稳定排序配合） */
const photosDone = ref(false);
/** 哨兵元素与观察器（进入视口前 400px 就开始拉下一页 = 预加载） */
const sentinelEl = ref<HTMLElement | null>(null);
let moreIo: IntersectionObserver | null = null;

/** 地点卡片标题（None → 未记录地点） */
function groupLabel(g: LocationGroupRow): string {
  return g.location ?? UNKNOWN_LABEL;
}

async function openGroup(g: LocationGroupRow) {
  activeGroup.value = g;
  selectMode.value = false;
  selected.value = new Set();
  lastPickIndex.value = null;
  photosLoading.value = true;
  photos.value = [];
  photosDone.value = false;
  teardownMoreIo();
  try {
    const batch = await invoke<ContentSearchHit[]>("list_photos_by_location", {
      location: g.location,
      limit: PAGE_FIRST,
      offset: 0,
    });
    photos.value = batch;
    await loadGridThumbs(batch);
    if (batch.length < PAGE_FIRST) photosDone.value = true;
  } catch (e) {
    notify.error("加载地点照片失败", String(e));
    photos.value = [];
    photosDone.value = true;
  } finally {
    photosLoading.value = false;
  }
  // 首屏渲染出网格后再挂哨兵（v-if 依赖 photosLoading，需等 DOM 更新）
  await nextTick();
  observeMore();
}

/** 挂哨兵：距视口 400px 即触发（用户滚到底之前下一页已在路上） */
function observeMore() {
  teardownMoreIo();
  if (!sentinelEl.value || photosDone.value) return;
  moreIo = new IntersectionObserver(
    (entries) => {
      if (entries.some((en) => en.isIntersecting)) void loadMore();
    },
    { rootMargin: "400px" },
  );
  moreIo.observe(sentinelEl.value);
}

function teardownMoreIo() {
  moreIo?.disconnect();
  moreIo = null;
}

async function loadMore() {
  if (loadingMore.value || photosDone.value || photosLoading.value || !activeGroup.value) return;
  loadingMore.value = true;
  try {
    const batch = await invoke<ContentSearchHit[]>("list_photos_by_location", {
      location: activeGroup.value.location,
      limit: PAGE_STEP,
      offset: photos.value.length,
    });
    photos.value.push(...batch);
    await loadGridThumbs(batch);
    if (batch.length < PAGE_STEP) {
      photosDone.value = true;
      teardownMoreIo();
      return;
    }
    // 追加后哨兵可能仍在视口内（短页/快速滚动）：IO 只在越过阈值时触发，
    // 不会对"持续相交"重发回调 —— rAF 复查仍相交则手动续拉（FEAT-200 同款防卡死）
    await nextTick();
    requestAnimationFrame(() => {
      const el = sentinelEl.value;
      if (!el || photosDone.value || loadingMore.value) return;
      if (el.getBoundingClientRect().top < window.innerHeight + 400) void loadMore();
    });
  } catch (e) {
    notify.error("加载更多失败", String(e));
    // 失败不置 done：哨兵仍在观察，用户继续滚动会再次触发（可重试）
  } finally {
    loadingMore.value = false;
  }
}

/** 只给传入的这批照片生成缩略图（按相册分组并发；thumbMap 已有的跳过） */
async function loadGridThumbs(rows: ContentSearchHit[]) {
  const byAlbum = new Map<number, string[]>();
  for (const r of rows) {
    if (thumbMap.value[r.path]) continue;
    const aid = r.album_id ?? 0;
    if (!byAlbum.has(aid)) byAlbum.set(aid, []);
    byAlbum.get(aid)!.push(r.path);
  }
  await Promise.all(
    [...byAlbum.entries()].map(async ([aid, paths]) => {
      try {
        const pairs = await getThumbs(aid, paths);
        for (const [path, thumb] of pairs) if (!thumbMap.value[path]) thumbMap.value[path] = thumb;
      } catch {
        /* 单相册失败不阻塞 */
      }
    }),
  );
}

function backToCards() {
  teardownMoreIo();
  activeGroup.value = null;
  photos.value = [];
  selectMode.value = false;
  selected.value = new Set();
  lastPickIndex.value = null;
}

/* -------------------- FEAT-050：删除（记录删除 / 回收站磁盘删除） -------------------- */
// FEAT-095：DeleteMode 由 PhotoDeleteDialog 统一导出，本组件复用不再重复定义

const selectMode = ref(false);
const selected = ref<Set<string>>(new Set());
/** FEAT-281：Shift 连选的锚点下标（上一次普通点击的格子） */
const lastPickIndex = ref<number | null>(null);
/** 删除方式选择弹窗（两种选择即最终确认，点击方式立即执行） */
const modeDialogPaths = ref<string[] | null>(null);
/** FEAT-095：归档 / 隐藏（与全站共用同一套语义） */
const photoActions = usePhotoActions();
/** FEAT-239：多选导出（复制地址 / 导出原图到指定文件夹） */
const photoExport = usePhotoExport();

const ctxTarget = ref<{ x: number; y: number; paths: string[] } | null>(null);

function onCellContextMenu(e: MouseEvent, path: string) {
  if (selectMode.value) return;
  ctxTarget.value = { x: e.clientX, y: e.clientY, paths: [path] };
}

/** 右键动作完成后的刷新：归档 / 隐藏会改变聚合计数，需重拉分组 */
async function onCtxRefresh() {
  await refreshGroups();
  if (activeGroup.value && !groups.value.some((g) => g.location === activeGroup.value!.location)) {
    backToCards();
  }
}

function toggleSelectMode() {
  selectMode.value = !selectMode.value;
  if (!selectMode.value) {
    selected.value = new Set();
    lastPickIndex.value = null;
  }
}
function toggleSelect(path: string) {
  const next = new Set(selected.value);
  if (next.has(path)) next.delete(path);
  else next.add(path);
  selected.value = next;
}

/** FEAT-281：Shift 连选 —— 把 [from, to] 之间的照片全部加入选中区（含首尾） */
function selectRange(from: number, to: number) {
  if (from < 0 || to < 0 || !photos.value.length) return;
  const lo = Math.min(from, to);
  const hi = Math.min(Math.max(from, to), photos.value.length - 1);
  const next = new Set(selected.value);
  for (let i = lo; i <= hi; i++) next.add(photos.value[i].path);
  selected.value = next;
}

/** 格点击：普通态开大图；批量态 = 勾选 / Shift 连选 */
function onCellClick(p: ContentSearchHit, index: number, e: MouseEvent) {
  if (!selectMode.value) {
    openLightbox(p);
    return;
  }
  if (e.shiftKey && lastPickIndex.value !== null) {
    selectRange(lastPickIndex.value, index);
    return;
  }
  toggleSelect(p.path);
  lastPickIndex.value = index;
}

/**
 * 全选 / 取消全选（FEAT-096：参数为「本次点击意图」，由三态复选框算好传进来）
 *
 * @param selectAll `true` = 全选；`false` = 取消全选
 */
function selectAll(selectAll = true) {
  selected.value = selectAll ? new Set(photos.value.map((p) => p.path)) : new Set();
  lastPickIndex.value = null;
}

/* ---- FEAT-281：多选设置地点（只对无地点的照片生效） ---- */
const locationOpen = ref(false);
const locationInput = ref("");
const savingLocation = ref(false);

function openLocationDialog() {
  if (!selected.value.size) return;
  locationInput.value = "";
  locationOpen.value = true;
}

async function applyLocation() {
  const paths = [...selected.value];
  const loc = locationInput.value.trim();
  if (!paths.length || savingLocation.value) return;
  if (!loc) {
    notify.warning("请填写地点", "模板：四川省\\成都市");
    return;
  }
  savingLocation.value = true;
  try {
    const out = await invoke<PhotoLocationBatchOutcome>("batch_set_photo_location", {
      paths,
      location: loc,
      onlyEmpty: true,
    });
    const parts = [`已为 ${out.updated} 张设置地点「${out.location ?? loc}」`];
    if (out.skipped) parts.push(`${out.skipped} 张已有地点已跳过`);
    if (out.missing) parts.push(`${out.missing} 张尚未入库已跳过`);
    notify.success("批量设置地点完成", parts.join("，"));
    locationOpen.value = false;
    selectMode.value = false;
    selected.value = new Set();
    lastPickIndex.value = null;
    // 设置地点后照片会离开「未记录地点」组（或数量变化）→ 重拉分组与当前网格
    const prevLoc = activeGroup.value?.location ?? null;
    await refreshGroups();
    const fresh = groups.value.find((g) => g.location === prevLoc) ?? null;
    if (fresh) {
      await openGroup(fresh);
    } else {
      backToCards();
    }
  } catch (e) {
    notify.error("设置地点失败", String(e));
  } finally {
    savingLocation.value = false;
  }
}

function openModeDialog(paths: string[]) {
  if (!paths.length) return;
  modeDialogPaths.value = paths;
}
function pickMode(mode: DeleteMode) {
  const paths = modeDialogPaths.value ?? [];
  void executeDelete(paths, mode);
}

/** 执行中（禁用共享弹窗按钮，防重复提交） */
const deleting = ref(false);

/**
 * 按选定方式执行（BUG-2026-1028-015）
 *
 * 地点视图没有「只是不想在这里看到」的数据模型（分类有命中表、相册有排除表，
 * 地点没有），所以弹窗只给「清除数据 / 回收站」两项；这里也绝不能再把未知方式
 * 当成回收站删除 —— 旧实现 `mode === "records" ? A : B` 在 DeleteMode 换成
 * remove|reassign|purge|trash 后永远选中 B，选任何项都会真删文件。
 */
async function executeDelete(paths: string[], mode: DeleteMode) {
  if (!paths.length || deleting.value) return;
  if (mode === "remove" || mode === "reassign") return; // 本视图不提供，防御式忽略
  deleting.value = true;
  try {
    let deleted = paths.length;
    let failed = 0;
    let failedPaths: string[] = [];
    if (mode === "purge") {
      const out = await albumStore.purgePhotoData(paths);
      deleted = out.deleted;
      failed = out.failed;
      failedPaths = out.failed_paths ?? [];
    } else {
      const out = await invoke<{
        requested: number;
        deleted: number;
        failed: number;
        failed_paths: string[];
      }>("delete_photos_to_trash", { paths });
      deleted = out.deleted;
      failed = out.failed;
      failedPaths = out.failed_paths;
    }
    const removed = new Set(paths.filter((p) => !failedPaths.includes(p)));
    photos.value = photos.value.filter((p) => !removed.has(p.path));
    const tm = { ...thumbMap.value };
    for (const p of removed) delete tm[p];
    thumbMap.value = tm;
    if (lightboxOpen.value) {
      if (!photos.value.length) lightboxOpen.value = false;
      else if (lightboxIndex.value >= photos.value.length)
        lightboxIndex.value = photos.value.length - 1;
    }
    await refreshGroups();
    if (activeGroup.value && !groups.value.some((g) => g.location === activeGroup.value!.location)) {
      backToCards();
    }
    if (failed > 0) {
      notify.warning(
        `已处理 ${deleted} / ${paths.length} 张`,
        `失败：${failedPaths.slice(0, 3).join("、")}${failedPaths.length > 3 ? "…" : ""}`,
      );
    } else {
      notify.success(
        `已处理 ${deleted} 张`,
        mode === "trash" ? "文件已移入系统回收站" : "识别数据已清除，重新导入相册才能找回",
      );
    }
  } catch (e) {
    notify.error("处理失败", String(e));
  } finally {
    modeDialogPaths.value = null;
    deleting.value = false;
    selected.value = new Set();
  }
}

async function refreshGroups() {
  try {
    groups.value = await invoke<LocationGroupRow[]>("list_photo_locations");
    await loadCoverThumbs();
  } catch {
    /* 计数刷新失败不阻塞 */
  }
}

/* -------------------- 大图看图器 -------------------- */
const lightboxOpen = ref(false);
const lightboxIndex = ref(0);
const lightboxPhotos = computed(() =>
  photos.value.map((p) => ({ path: p.path, albumId: p.album_id })),
);
function openLightbox(p: ContentSearchHit) {
  const idx = photos.value.findIndex((x) => x.path === p.path);
  if (idx < 0) return;
  lightboxIndex.value = idx;
  lightboxOpen.value = true;
}

/** FEAT-095：大图内归档 / 隐藏后刷新聚合计数 */
async function onLightboxMark(kind: "archived" | "hidden", path: string, marked: boolean) {
  const ok = await photoActions.apply(kind, [path], marked);
  if (!ok) return;
  if (marked) {
    // 照片已移出当前地点视图 → 关闭大图并刷新
    photos.value = photos.value.filter((x) => x.path !== path);
    if (!photos.value.length) lightboxOpen.value = false;
    else lightboxIndex.value = Math.min(lightboxIndex.value, photos.value.length - 1);
  }
  await onCtxRefresh();
}

function fileUrl(p: string): string {
  return p ? convertFileSrc(p) : "";
}

onMounted(load);

onBeforeUnmount(() => {
  teardownMoreIo();
});
</script>

<template>
  <div class="lg-wrap" :style="{ color: 'var(--fg)' }">
    <!-- ============ 视图 1：地点卡片 ============ -->
    <template v-if="!activeGroup">
      <div v-if="loading" class="lg-state">
        <div class="sk-grid">
          <div v-for="i in 6" :key="i" class="sk-card"></div>
        </div>
      </div>

      <div v-else-if="error" class="lg-state">
        <div class="lg-state-icon">⚠️</div>
        <p>加载失败：{{ error }}</p>
        <button class="btn" @click="load">重试</button>
      </div>

      <div v-else-if="!groups.length" class="lg-state">
        <div class="lg-state-icon">📍</div>
        <p class="lg-state-title">还没有可聚合的照片</p>
        <p class="lg-state-text">请先在相册详情页执行「综合扫描」，照片的 GPS 定位会离线解析为省 / 市并聚合展示。</p>
      </div>

      <template v-else>
        <!-- FEAT-103：统计带（统计不删，只去壳）—— 含 GPS 覆盖率，
             让"0 个城市"能区分开"照片没定位"与"功能坏了" -->
        <StatBand :items="statItems" class="lg-stats" />

        <!-- 视图切换：地图 / 卡片。
             地图回答"在哪、多密"，卡片回答"有哪些" —— 两种问题都要能回答 -->
        <div class="lg-viewbar">
          <div class="lg-seg" role="group" aria-label="地点视图">
            <button
              class="lg-seg-btn"
              :class="{ on: view === 'map' }"
              type="button"
              :aria-pressed="view === 'map'"
              @click="view = 'map'"
            >
              地图
            </button>
            <button
              class="lg-seg-btn"
              :class="{ on: view === 'list' }"
              type="button"
              :aria-pressed="view === 'list'"
              @click="view = 'list'"
            >
              卡片
            </button>
          </div>
          <p class="lg-hint lg-hint-inline">
            依据照片 EXIF GPS 离线解析（省 / 市级）
            <template v-if="noCoordCount > 0">；{{ noCoordCount }} 个地点无坐标，无法上图</template>
          </p>
        </div>

        <!-- —— 地图视图 ——
             空即信息：没有点的地方就留空，不画占位、不画假点。
             这正是让"未覆盖"可见的方式（UX 评审：空转必须有解释）。 -->
        <div v-if="view === 'map'" class="lg-map-wrap">
          <LocationMap
            :groups="groups"
            :active-name="mapActive"
            @pick="onMapPick"
          />
        </div>

        <!-- —— 卡片视图 —— -->
        <div v-else class="loc-grid">
          <article
            v-for="g in namedGroups"
            :key="g.location ?? 'unknown'"
            class="loc-card glass-card"
            :style="theme.cardStyle"
            :title="`${groupLabel(g)} · ${g.count} 张`"
            @click="openGroup(g)"
          >
            <div class="loc-cover">
              <img v-if="g.cover_path && thumbMap[g.cover_path]" :src="fileUrl(thumbMap[g.cover_path])" loading="lazy" alt="" />
              <span v-else class="loc-cover-ph">📍</span>
              <span class="loc-count">{{ g.count }} 张</span>
            </div>
            <div class="loc-body">
              <h3 class="loc-name">{{ groupLabel(g) }}</h3>
            </div>
          </article>
        </div>

        <!-- 未记录地点：两种视图都展示（它是真实存在的照片，不是错误） -->
        <div v-if="unknownGroup" class="loc-unknown-row">
          <button class="loc-unknown glass-card" :style="theme.cardStyle" @click="openGroup(unknownGroup)">
            <span class="loc-unknown-icon">🗺️</span>
            <span class="loc-unknown-name">{{ UNKNOWN_LABEL }}</span>
            <span class="loc-unknown-count">{{ unknownGroup.count }} 张 · 无定位 / 境外</span>
          </button>
        </div>
      </template>
    </template>

    <!-- ============ 视图 2：地点照片网格 ============ -->
    <template v-else>
      <div class="lg-detail-head">
        <button class="btn" @click="backToCards">← 返回地点</button>
        <h2 class="lg-detail-title">📍 {{ groupLabel(activeGroup) }}</h2>
        <span class="lg-detail-count">
          {{ photos.length === activeGroup.count ? `${activeGroup.count} 张` : `已加载 ${photos.length} / ${activeGroup.count} 张` }}
        </span>
        <span class="lg-spacer"></span>
        <button class="btn" :class="{ active: selectMode }" @click="toggleSelectMode">
          {{ selectMode ? "退出批量" : "☑ 批量管理" }}
        </button>
        <template v-if="selectMode">
          <!-- FEAT-096：三态全选复选框（空圈 → 打勾；全选后再点即取消全选，取代原「全选 / 取消全选」两按钮） -->
          <SelectAllCheckbox
            :selected-count="selected.size"
            :total-count="photos.length"
            @toggle="selectAll"
          />
          <span class="lg-select-tip" title="先点首张，再按住 Shift 点末张，中间全选">Shift+点击可连选首尾之间全部</span>
          <!-- FEAT-281：多选设置地点（只对无地点的照片生效） -->
          <button
            class="btn"
            :disabled="!selected.size || savingLocation"
            :title="selected.size ? `为选中的 ${selected.size} 张照片设置地点（只对无地点的生效）` : '请先勾选照片'"
            @click="openLocationDialog"
          >📍 设置地点…</button>
          <!-- FEAT-187：选中照片一起送进创意工坊（与单张入口同一份编排） -->
          <button
            class="btn"
            :disabled="!selected.size"
            :title="selected.size ? `把选中的 ${selected.size} 张送到创意工坊` : '请先勾选照片'"
            @click="photoActions.openInWorkshop([...selected])"
          >🧰 创意工坊（{{ selected.size }}）</button>
          <!-- FEAT-239：多选导出 —— 复制地址清单 / 复制原图到指定文件夹 -->
          <button
            class="btn"
            :disabled="!selected.size"
            :title="selected.size ? `复制这 ${selected.size} 张的照片地址到剪贴板` : '请先勾选照片'"
            @click="photoExport.copyPaths([...selected])"
          >📋 复制地址</button>
          <button
            class="btn"
            :disabled="!selected.size || photoExport.busy.value"
            :title="selected.size ? `把这 ${selected.size} 张的原图复制到指定文件夹` : '请先勾选照片'"
            @click="photoExport.exportToFolder([...selected])"
          >📁 导出到文件夹</button>
          <button class="btn btn-danger" :disabled="!selected.size" @click="openModeDialog([...selected])">
            🗑 删除选中（{{ selected.size }}）
          </button>
        </template>
      </div>

      <div v-if="photosLoading" class="lg-state">
        <div class="sk-grid">
          <div v-for="i in 8" :key="i" class="sk-card sk-photo"></div>
        </div>
      </div>
      <div v-else-if="!photos.length" class="lg-state">
        <div class="lg-state-icon">🗂</div>
        <p>该地点下暂无照片</p>
      </div>
      <div v-else class="photo-grid">
        <figure
          v-for="(p, i) in photos"
          :key="p.id"
          class="photo-cell"
          :class="{ selectable: selectMode, checked: selectMode && selected.has(p.path) }"
          :title="[p.label, p.shoot_time].filter(Boolean).join(' · ')"
          @click="onCellClick(p, i, $event)"
          @contextmenu.prevent="onCellContextMenu($event, p.path)"
        >
          <img v-if="thumbMap[p.path]" :src="fileUrl(thumbMap[p.path])" loading="lazy" alt="" />
          <div v-else class="photo-ph">🖼</div>
          <span v-if="selectMode" class="cell-check" :class="{ on: selected.has(p.path) }">
            {{ selected.has(p.path) ? "✓" : "" }}
          </span>
        </figure>
      </div>

      <!-- 分页热加载（FEAT-204）：哨兵压在网格之后，距视口 400px 即预拉下一页 -->
      <div
        v-if="!photosLoading && !photosDone && photos.length"
        ref="sentinelEl"
        class="lg-sentinel"
        aria-hidden="true"
      ></div>
      <p v-if="loadingMore" class="lg-more">正在加载更多…</p>
      <p v-else-if="photosDone && photos.length" class="lg-more">已全部加载（{{ photos.length }} 张）</p>
    </template>

    <!-- FEAT-095：原图预览同样启用归档 / 隐藏（与缩略图右键菜单功能对齐） -->
    <PhotoLightbox
      v-if="lightboxOpen"
      :photos="lightboxPhotos"
      :index="lightboxIndex"
      deletable
      markable
      @close="lightboxOpen = false"
      @delete="openModeDialog([$event])"
      @archive="(p, m) => onLightboxMark('archived', p, m)"
      @hide="(p, m) => onLightboxMark('hidden', p, m)"
    />

    <!-- FEAT-095（R8）：右键菜单统一走 PhotoActionMenu（打分/标签/编辑/归档/隐藏/删除） -->
    <PhotoActionMenu
      :target="ctxTarget"
      :on-refresh="onCtxRefresh"
      :on-close="() => (ctxTarget = null)"
    />

    <!-- FEAT-095（R7 / D1）：批量删除方式选择，复用共享弹窗 -->
    <PhotoDeleteDialog
      :paths="modeDialogPaths"
      context="location"
      :busy="deleting"
      @pick="pickMode"
      @cancel="modeDialogPaths = null"
    />

    <!-- FEAT-281：多选设置地点（只对无地点的照片生效） -->
    <Teleport to="body">
      <div v-if="locationOpen" class="lg-mask" @click.self="locationOpen = false">
        <div class="lg-dialog">
          <h4>为选中的 {{ selected.size }} 张照片设置地点</h4>
          <p class="lg-dialog-tip">
            模板：<b>四川省\成都市</b>（保存后统一为「四川省 · 成都市」）；
            <strong>只对当前无地点的照片生效</strong>，已有地点的照片会跳过。
          </p>
          <input
            v-model="locationInput"
            class="lg-loc-input"
            placeholder="模板：四川省\成都市"
            maxlength="60"
            aria-label="批量设置地点"
            @keydown.enter.prevent="applyLocation"
          />
          <div class="lg-dialog-actions">
            <button class="btn" @click="locationOpen = false">取消</button>
            <button class="btn btn-primary" :disabled="savingLocation" @click="applyLocation">
              {{ savingLocation ? "保存中…" : "确定设置" }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.lg-wrap {
  min-width: 0;
}

/* FEAT-281：多选连选提示 + 批量设置地点弹窗 */
.lg-select-tip {
  font-size: var(--fs-meta, 12px);
  color: var(--c-fg-2);
  white-space: nowrap;
}
.lg-mask {
  position: fixed;
  inset: 0;
  z-index: 3000;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.55);
}
.lg-dialog {
  width: min(440px, calc(100vw - 32px));
  padding: 20px;
  border-radius: 14px;
  background: var(--surface-solid, #1b1a1f);
  color: var(--fg, var(--c-fg));
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
}
.lg-dialog h4 {
  margin: 0 0 10px;
  font-size: 15px;
}
.lg-dialog-tip {
  margin: 0;
  font-size: 12px;
  color: var(--c-fg-2);
  line-height: 1.6;
}
.lg-loc-input {
  width: 100%;
  box-sizing: border-box;
  margin-top: 12px;
  padding: 8px 10px;
  border: 1px solid var(--c-rule);
  border-radius: 8px;
  font-size: 13px;
  background: transparent;
  color: inherit;
}
.lg-loc-input:focus {
  outline: none;
  border-color: var(--c-accent);
}
.lg-dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
}

.lg-state {
  padding: 30px 10px;
  text-align: center;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}
.lg-state-icon {
  font-size: 44px;
}
.lg-state-title {
  font-size: 16px;
  font-weight: 600;
  margin: 0;
}
.lg-state-text {
  opacity: 0.7;
  font-size: 13px;
  max-width: 420px;
  line-height: 1.6;
  margin: 0;
}
.lg-hint {
  font-size: var(--fs-meta);
  color: var(--c-fg-2);
  margin: 0 0 12px;
  letter-spacing: var(--ls-meta);
}

/* ===== FEAT-103：地点页新骨架（数据带 + 视图切换 + 地图） ===== */

/* 数据带（FEAT-107）：与主数据带（SmartAlbum 顶部那条）左右对齐 ——
   它作为 .lg-wrap 的直接子元素，已由 SmartAlbum 的 :deep(.lg-wrap > *) 给了
   52px 沟槽 padding。
   ⚠️ 旧写法用 margin:0 calc(var(--gutter)*-1) 想“抵消外层 padding 全出血”，
   实测会把整盒拉到视口外（left:-52 / right:1492），首列标签与末列 delta
   直接贴边被裁切。这里不再出血，两条带同一条左轴。 */
.lg-stats {
  margin: 0 0 6px;
}

.lg-viewbar {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  margin: var(--sp-3) 0 var(--sp-4);
  flex-wrap: wrap;
}

/* 分段控件：两选项。用 1px 内描边 + 选中金底，
   不做"滑块跟随"动画 —— 两段的位移暗示在这里没必要，反而显得吵。 */
.lg-seg {
  display: inline-flex;
  padding: 2px;
  border-radius: var(--r-pill);
  background: rgba(255, 255, 255, 0.05);
  box-shadow: inset 0 0 0 1px var(--c-rule);
}
.lg-seg-btn {
  min-height: 26px;
  padding: 0 14px;
  border-radius: var(--r-pill);
  font-size: var(--fs-body);
  color: var(--c-fg-2);
  background: transparent;
  cursor: pointer;
  transition:
    background var(--dur-2) var(--ease-out),
    color var(--dur-2) var(--ease-out);
}
.lg-seg-btn.on {
  background: var(--c-accent);
  color: #1a1206;
  font-weight: var(--fw-em);
}

.lg-hint-inline {
  margin: 0;
}

.lg-map-wrap {
  display: flex;
  justify-content: center;
  padding: var(--sp-2) 0 var(--sp-5);
}

body:not(.theme-dark) .lg-seg {
  background: rgba(23, 22, 26, 0.04);
}
body:not(.theme-dark) .lg-seg-btn.on {
  color: #fff;
}

.sk-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(170px, 1fr));
  gap: 14px;
  width: 100%;
}
.sk-card {
  height: 170px;
  border-radius: 14px;
  background: rgba(127, 127, 127, 0.16);
  animation: lgpulse 1.2s infinite;
}
.sk-photo {
  height: 130px;
}
@keyframes lgpulse {
  50% { opacity: 0.4; }
}

.loc-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: 16px;
}
.loc-card {
  border-radius: 14px;
  overflow: hidden;
  cursor: pointer;
  transition: transform var(--dur-2) ease, box-shadow var(--dur-2) ease;
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.1);
}
.loc-card:hover {
  transform: translateY(-3px);
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.18);
}
.loc-cover {
  position: relative;
  aspect-ratio: 4 / 3;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(135deg, #12332a 0%, #050f0c 100%);
}
.loc-cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.loc-cover-ph {
  font-size: 36px;
  opacity: 0.85;
}
.loc-count {
  position: absolute;
  right: 8px;
  top: 8px;
  padding: 2px 9px;
  font-size: 11.5px;
  color: #fff;
  background: rgba(0, 0, 0, 0.55);
  border-radius: 999px;
  backdrop-filter: blur(3px);
}
.loc-body {
  padding: 10px 12px 12px;
}
.loc-name {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
}

/* 未记录地点：弱化横条 */
.loc-unknown-row {
  margin-top: 16px;
}
.loc-unknown {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 16px;
  border-radius: 12px;
  border: 1px dashed rgba(127, 127, 127, 0.45);
  background: transparent;
  color: inherit;
  cursor: pointer;
  text-align: left;
  transition: border-color var(--dur-2);
}
.loc-unknown:hover {
  border-color: rgba(106, 141, 240, 0.7);
}
.loc-unknown-icon {
  font-size: 20px;
  opacity: 0.7;
}
.loc-unknown-name {
  font-size: 14px;
  font-weight: 600;
}
.loc-unknown-count {
  font-size: 12px;
  opacity: 0.6;
  margin-left: auto;
}

.lg-detail-head {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.lg-detail-title {
  margin: 0;
  font-size: 19px;
  font-weight: 700;
}
.lg-detail-count {
  font-size: 12.5px;
  opacity: 0.65;
}

.photo-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 10px;
}
.photo-cell {
  margin: 0;
  position: relative;
  aspect-ratio: 1;
  border-radius: 10px;
  overflow: hidden;
  cursor: zoom-in;
  background: rgba(127, 127, 127, 0.12);
  transition: transform var(--dur-1) ease;
}
.photo-cell:hover {
  transform: translateY(-2px);
}
.photo-cell img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.photo-ph {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 28px;
  opacity: 0.6;
}

/* 分页热加载（FEAT-204）：哨兵（无尺寸语义，只做 IntersectionObserver 靶点）与进度行 */
.lg-sentinel {
  height: 2px;
  width: 100%;
}
.lg-more {
  margin: 10px 0 0;
  text-align: center;
  font-size: var(--fs-meta);
  color: var(--c-fg-2);
  letter-spacing: var(--ls-meta);
}

@media (max-width: 640px) {
  .loc-grid { grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: 10px; }
  .photo-grid { grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); }
}

/* ---- FEAT-050：批量选择 / 删除 ---- */
.lg-spacer {
  flex: 1;
}
.btn.active {
  border-color: var(--color-link);
  color: var(--color-link);
}
.btn-danger {
  color: var(--color-danger-text);
  border-color: color-mix(in srgb, var(--color-danger-text) 50%, transparent);
}
.btn-danger:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.photo-cell.selectable {
  cursor: pointer;
  /* FEAT-281：Shift 连选时不要选中文本 / 拖出图片幽灵 */
  user-select: none;
}
.photo-cell.selectable img {
  -webkit-user-drag: none;
}
.photo-cell.checked img {
  opacity: 0.55;
}
.photo-cell.checked {
  outline: 3px solid rgba(106, 141, 240, 0.85);
  outline-offset: -3px;
}
.cell-check {
  position: absolute;
  left: 7px;
  top: 7px;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  border: 2px solid rgba(255, 255, 255, 0.9);
  background: rgba(0, 0, 0, 0.35);
  color: #fff;
  font-size: 13px;
  display: flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
}
.cell-check.on {
  background: #4c8dff;
  border-color: #4c8dff;
}
</style>
