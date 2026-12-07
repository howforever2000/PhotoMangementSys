<script setup lang="ts">
/**
 * 语义分类画廊（v5）—— 智慧相册「内容分类」tab
 *
 * 数据源：`photo_categories` + `photo_category_hits`（分类命中已物化，浏览走 SQL 秒开）
 *   1. 分类 = 系统规则分类（人物/扫街/夜景/文档，由 YOLO 检测 / 影调 / OCR 产出）
 *            + 内置预设 + 用户自建（后两者由 Chinese-CLIP 关键词语义匹配产出）
 *   2. 卡片网格 → 点击进入照片网格；关键词 chips 按「命中的关键词」即时过滤（内存过滤零请求）
 *   3. 顶栏「⚙ 管理分类」→ CategoryManager（新建/改词/调阈值/实时预览/重建）
 *
 * 覆盖度提示：语义分类只能覆盖「已建向量索引」的照片，顶部常驻「已索引 N/M」，
 * 未建索引时给出去扫描中心建索引的入口，避免用户误以为功能坏了。
 *
 * 复用底层：list_categories / list_category_photos / rebuild_categories 命令、
 * PhotoLightbox 大图、ContextMenu、theme 暗色适配、骨架/空/错误三态。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { invoke, convertFileSrc } from "@tauri-apps/api/core";
import { useNotify } from "../composables/useNotify";
import { useContentStore } from "../stores/content";
import { useAlbumStore } from "../stores/album";
import { getThumbs } from "../utils/thumbQueue";
import PhotoLightbox from "./PhotoLightbox.vue";
import PhotoActionMenu from "./PhotoActionMenu.vue";
import PhotoDeleteDialog, { type DeleteMode } from "./PhotoDeleteDialog.vue";
import SelectAllCheckbox from "./SelectAllCheckbox.vue";
import { usePhotoActions } from "../composables/usePhotoActions";
import { usePhotoExport } from "../composables/usePhotoExport";
import CategoryManager from "./CategoryManager.vue";
import type { CategoryIndexStats, CategoryOverview, CategoryPhoto } from "../types/content";
import { categoryLabel, categoryTone } from "../utils/categoryLabel";
import { relToMatch } from "../utils/matchScore";

const notify = useNotify();
const contentStore = useContentStore();
const albumStore = useAlbumStore();

/* -------------------- 数据 -------------------- */
const loading = ref(true);
const error = ref("");
/** 分类总览（含计数与封面） */
const cats = ref<CategoryOverview[]>([]);
/** 索引覆盖统计 */
const stats = ref<CategoryIndexStats | null>(null);
/** path → 缩略图缓存路径（卡片封面与照片网格共用） */
const thumbMap = ref<Record<string, string>>({});
/** 分类管理对话框 */
const managerOpen = ref(false);
const rebuilding = ref(false);
/** 首次进入自动匹配过一次（避免反复触发） */
let autoBuilt = false;
/** 自动匹配进行中（工具栏提示） */
const building = ref(false);

/* -------------------- 视图 1：分类卡片 -------------------- */
interface CategoryCard {
  id: number;
  name: string;
  icon: string;
  source: string;
  slug: string;
  keywords: string[];
  threshold: number;
  count: number;
  cover: string | null;
  coverAlbumId: number | null;
}

/** 卡片排序：系统规则分类固定在前，其余按命中数降序 */
const cards = computed<CategoryCard[]>(() =>
  cats.value
    .map((c) => ({
      id: c.id,
      name: c.name,
      icon: c.icon,
      source: c.source,
      slug: c.slug,
      keywords: c.keywords,
      threshold: c.threshold,
      count: c.count,
      cover: c.cover_path,
      coverAlbumId: c.cover_album_id,
    }))
    .sort((a, b) => {
      const ab = a.source === "builtin" ? 0 : 1;
      const bb = b.source === "builtin" ? 0 : 1;
      if (ab !== bb) return ab - bb;
      return b.count - a.count;
    }),
);

const totalHits = computed(() => cards.value.reduce((n, c) => n + c.count, 0));

/** 卡片无封面时的类目色底（复用 categoryTone 色卡） */
function toneBg(c: CategoryCard): string {
  return categoryTone(c.slug || "other").bg;
}
/** 卡片无封面时色底上的落款字色（色卡自带对比色，浅底深字 / 夜景底浅字） */
function toneFg(c: CategoryCard): string {
  return categoryTone(c.slug || "other").fg;
}

/* 分类卡宽度错落（FEAT-113 修订）：每第 5 张占两列，成为一个“大图”。
   与相册墙 wideEvery:5 同一节奏 —— 用户要求“参考相册管理界面”，
   所以这里刻意不另调一个数字。
   为何按 index 而不是 id：宽度是**排布**属性，只与位置有关；
   用 id 会让同一张分类在增删时忽大忽小。 */
function isWideCat(i: number): boolean {
  return i % 5 === 4;
}

/* ---- 分类卡片缩放（Ctrl+滚轮）----
   缩放语义与 PersonGallery/PhotoZoomBar 一致：上滚放大 = 卡变大 = 列变少。
   用列数做档位（1~10 列，默认 4），行高按默认 4 列 186px 的比例反算，
   保持卡片宽高比不随缩放漂移；档位持久化到 localStorage。 */
const CAT_COLS_MIN = 1;
const CAT_COLS_MAX = 10;
/** clampCols(0/NaN) 会回落 4，防止越界值进 grid 把布局挤崩 */
function clampCols(v: number): number {
  if (!Number.isFinite(v) || v <= 0) return 4;
  return Math.min(CAT_COLS_MAX, Math.max(CAT_COLS_MIN, Math.round(v)));
}
const cardCols = ref(clampCols(Number(localStorage.getItem("category-card-cols")) || 4));
/** 行高随列数反算：4 列时回到 186px（与 FEAT-113 原始设计一致） */
const catRowH = computed(() => Math.round((186 * 4) / cardCols.value));

function onCatWheel(e: WheelEvent) {
  if (!e.ctrlKey) return;
  e.preventDefault(); // 拦住 WebView2 的 Ctrl+滚轮页面缩放
  const next = clampCols(cardCols.value + (e.deltaY < 0 ? -1 : 1));
  if (next !== cardCols.value) {
    cardCols.value = next;
    localStorage.setItem("category-card-cols", String(next));
  }
}

/** 语义索引是否为空（分类极可能空 → 优先提示建索引） */
const indexEmpty = computed(() => (stats.value?.indexed ?? 0) === 0);
/** 换过语义档位（旧档向量还在 → 提示重建索引） */
const indexStale = computed(() => (stats.value?.stale ?? 0) > 0);
/** 覆盖度文案 */
const indexText = computed(() => {
  const s = stats.value;
  if (!s) return "";
  return `语义索引 ${s.indexed} / 已入库 ${s.known} 张`;
});

async function load() {
  loading.value = true;
  error.value = "";
  try {
    const [list, st] = await Promise.allSettled([
      contentStore.listCategories(),
      contentStore.categoryIndexStats(),
    ]);
    if (list.status === "fulfilled") cats.value = list.value;
    else error.value = String(list.reason);
    stats.value = st.status === "fulfilled" ? st.value : null;
    // 首次进入（有索引但尚未算过任何语义命中）→ 自动重建一次，开箱即用
    if (!autoBuilt && stats.value && stats.value.indexed > 0 && needFirstBuild()) {
      autoBuilt = true;
      building.value = true;
      try {
        await contentStore.rebuildCategories();
        const fresh = await contentStore.listCategories();
        cats.value = fresh;
      } catch (e) {
        notify.warning("分类自动匹配未完成", `${e}（可点「🔄 重建分类」重试）`);
      } finally {
        building.value = false;
      }
    }
    await loadCoverThumbs();
  } finally {
    loading.value = false;
  }
}

/** 语义分类全部为 0 命中 → 视为尚未算过（builtin 规则分类不计入） */
function needFirstBuild(): boolean {
  const sem = cats.value.filter((c) => c.source !== "builtin");
  return sem.length > 0 && sem.every((c) => c.count === 0);
}

/** 封面缩略图批量懒加载（按相册分组，复用真实相册缓存命名） */
async function loadCoverThumbs() {
  const byAlbum = new Map<number, string[]>();
  for (const t of cards.value) {
    if (!t.cover || thumbMap.value[t.cover]) continue;
    const aid = t.coverAlbumId ?? 0;
    if (!byAlbum.has(aid)) byAlbum.set(aid, []);
    byAlbum.get(aid)!.push(t.cover);
  }
  await Promise.all(
    [...byAlbum.entries()].map(async ([aid, paths]) => {
      try {
        const pairs = await getThumbs(aid, paths);
        for (const [path, thumb] of pairs) if (!thumbMap.value[path]) thumbMap.value[path] = thumb;
      } catch {
        /* 封面缺图不阻塞：回退类目色底 */
      }
    }),
  );
}

/* -------------------- 视图 2：分类照片网格 + 关键词 chips -------------------- */
const activeCard = ref<CategoryCard | null>(null);
const activeKw = ref<string | null>(null);
const photos = ref<CategoryPhoto[]>([]);
const photosLoading = ref(false);

/* FEAT-200 分页热加载：全量拉取 + 全量缩略图是大分类「点开要等很久」的根因。
   首屏 300 张（约 5 屏），滚动到距底部 400px（IntersectionObserver rootMargin，
   与 DedupePanel 同款预取距离）时每次追加 150 张，缩略图也按页取。 */
const PAGE_INITIAL = 300;
const PAGE_STEP = 150;
/** 已拉取的行数（对当前筛选口径而言，后端 OFFSET 即按此语义切片） */
const photosOffset = ref(0);
/** 不足一整页 = 没有更多了 */
const photosDone = ref(false);
const loadingMore = ref(false);
/** 追加页哨兵元素（网格末尾） */
const sentinelEl = ref<HTMLElement | null>(null);
/** 关键词计数（FEAT-200：后端聚合，全量口径；分页后前端无法内存统计） */
const kwCounts = ref<{ key: string; count: number }[]>([]);

/** 关键词 chips（全量口径聚合；仅当命中 >1 种关键词时展示，与旧版一致） */
const kwChips = computed(() => {
  if (!activeCard.value || kwCounts.value.length <= 1) return [];
  const chips = kwCounts.value.map((c) => ({
    key: c.key,
    label: kwLabel(activeCard.value!, c.key),
    count: c.count,
  }));
  chips.sort((a, b) => b.count - a.count);
  return [{ key: "", label: "全部", count: activeCard.value.count }, ...chips];
});

/** 关键词中文展示：规则分类的 matched_keyword 是类别 key，需要映射 */
function kwLabel(card: CategoryCard, key: string): string {
  if (card.source === "builtin") return categoryLabel(key);
  return key;
}

/** 筛选已下沉到后端（list_category_photos 的 keyword 参数），前端不再内存过滤 */
const filteredPhotos = computed(() => photos.value);

/** 命中强度展示：与分类设置里的「AI 匹配度」同一刻度（换算见 utils/matchScore） */
function strengthLabel(score: number): string {
  return String(relToMatch(score));
}

/** 本页期望行数（首屏 vs 追加页），用于「不足一页 = 没有更多」判定 */
function expectedPage(): number {
  return photosOffset.value === 0 ? PAGE_INITIAL : PAGE_STEP;
}

/** 拉取下一页并追加；缩略图按页入队，不再全量 */
async function fetchPhotosPage(): Promise<CategoryPhoto[]> {
  const card = activeCard.value;
  if (!card) return [];
  const want = expectedPage();
  const page = await invoke<CategoryPhoto[]>("list_category_photos", {
    id: card.id,
    limit: want,
    offset: photosOffset.value,
    keyword: activeKw.value,
  });
  const isFirst = photosOffset.value === 0;
  photosOffset.value += page.length;
  if (page.length < want) photosDone.value = true;
  photos.value = isFirst ? page : [...photos.value, ...page];
  void loadThumbsFor(page);
  return page;
}

/** 关键词计数聚合（全量口径，一次轻量 SQL；失败不阻塞浏览） */
async function fetchKwCounts() {
  const card = activeCard.value;
  if (!card) return;
  try {
    const rows = await invoke<[string, number][]>("list_category_keyword_counts", { id: card.id });
    // 空串 = 未记关键词：chips 只列有词的（与旧版内存统计口径一致），它们归在「全部」里
    kwCounts.value = rows.filter(([k]) => k).map(([key, count]) => ({ key, count }));
  } catch {
    kwCounts.value = [];
  }
}

async function openCategory(t: CategoryCard) {
  activeCard.value = t;
  activeKw.value = null;
  photos.value = [];
  photosOffset.value = 0;
  photosDone.value = false;
  kwCounts.value = [];
  photosLoading.value = true;
  try {
    await Promise.all([fetchPhotosPage(), fetchKwCounts()]);
  } catch (e) {
    notify.error("加载分类照片失败", String(e));
    photos.value = [];
    photosDone.value = true;
  } finally {
    photosLoading.value = false;
  }
}

/** 关键词切换：换口径重置分页，从第 0 页重新拉 */
async function selectKw(key: string) {
  if (!activeCard.value) return;
  activeKw.value = key || null;
  photos.value = [];
  photosOffset.value = 0;
  photosDone.value = false;
  photosLoading.value = true;
  try {
    await fetchPhotosPage();
  } catch (e) {
    notify.error("加载分类照片失败", String(e));
    photos.value = [];
    photosDone.value = true;
  } finally {
    photosLoading.value = false;
  }
}

async function loadMorePhotos() {
  if (!activeCard.value || photosDone.value || loadingMore.value || photosLoading.value) return;
  loadingMore.value = true;
  try {
    await fetchPhotosPage();
  } catch (e) {
    notify.error("加载更多失败", String(e));
    photosDone.value = true;
  } finally {
    loadingMore.value = false;
    // 追加后哨兵可能仍在视口内（本页没撑出滚动条）→ 继续补页直到撑出为止
    requestAnimationFrame(() => {
      const el = sentinelEl.value;
      if (el && el.getBoundingClientRect().top < window.innerHeight + 400) void loadMorePhotos();
    });
  }
}

/* 哨兵观察：滚近底部 400px 即触发追加（rootMargin 与 DedupePanel 同款） */
let moreIo: IntersectionObserver | null = null;

function ensureMoreIo(): IntersectionObserver | null {
  if (typeof IntersectionObserver === "undefined") return null;
  if (!moreIo) {
    moreIo = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) void loadMorePhotos();
      },
      { rootMargin: "400px 0px" },
    );
  }
  return moreIo;
}

watch([sentinelEl, activeCard, photosDone, photosLoading], () => {
  const io = ensureMoreIo();
  if (!io) return;
  io.disconnect();
  if (sentinelEl.value && activeCard.value && !photosDone.value && !photosLoading.value) {
    io.observe(sentinelEl.value);
  }
});

onBeforeUnmount(() => moreIo?.disconnect());

/** 按页取缩略图（按相册分组，复用真实相册缓存命名；失败回退占位） */
async function loadThumbsFor(rows: CategoryPhoto[]) {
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
        /* 单相册失败不阻塞：缺图卡片回退占位 */
      }
    }),
  );
}

function backToCards() {
  moreIo?.disconnect();
  activeCard.value = null;
  activeKw.value = null;
  photos.value = [];
  photosOffset.value = 0;
  photosDone.value = false;
  kwCounts.value = [];
}

/* -------------------- 重建 / 管理 -------------------- */
async function rebuildAll() {
  rebuilding.value = true;
  try {
    const rep = await contentStore.rebuildCategories();
    if (rep.empty_index) {
      notify.warning(
        "还没有语义索引",
        "请先到「扫描中心」对相册执行一次含「语义向量」的扫描，分类才能匹配出照片",
      );
    } else {
      notify.success(
        "分类已重建",
        `${rep.categories} 个分类 · 命中 ${rep.hits} 张 · 耗时 ${rep.ms} ms`,
      );
    }
    await load();
  } catch (e) {
    notify.error("重建失败", String(e));
  } finally {
    rebuilding.value = false;
  }
}

/** 分类管理对话框保存/删除后回调：刷新卡片与统计 */
async function onManagerChanged() {
  await load();
}

/* -------------------- 大图看图器 -------------------- */
const lightboxOpen = ref(false);
const lightboxIndex = ref(0);
const lightboxPhotos = computed(() =>
  filteredPhotos.value.map((p) => ({ path: p.path, albumId: p.album_id })),
);
function openLightbox(p: CategoryPhoto) {
  const idx = filteredPhotos.value.findIndex((x) => x.photo_hash === p.photo_hash);
  if (idx < 0) return;
  lightboxIndex.value = idx;
  lightboxOpen.value = true;
}

/** FEAT-095：大图内归档 / 隐藏后刷新聚合计数 */
async function onLightboxMark(kind: "archived" | "hidden", path: string, marked: boolean) {
  const ok = await photoActions.apply(kind, [path], marked);
  if (!ok) return;
  if (marked) {
    photos.value = photos.value.filter((x) => x.path !== path);
    if (!filteredPhotos.value.length) lightboxOpen.value = false;
    else lightboxIndex.value = Math.min(lightboxIndex.value, filteredPhotos.value.length - 1);
  }
  await onCtxRefresh();
}

/* -------------------- FEAT-050：删除（记录删除 / 回收站磁盘删除） -------------------- */
// FEAT-095：DeleteMode 由 PhotoDeleteDialog 统一导出，本组件复用不再重复定义

/** 批量管理模式 */
const selectMode = ref(false);
const selected = ref<Set<string>>(new Set());
/** 删除方式选择弹窗（两种选择即最终确认，点击方式立即执行） */
const modeDialogPaths = ref<string[] | null>(null);
/** FEAT-095：归档 / 隐藏（与全站共用同一套语义） */
const photoActions = usePhotoActions();
/** FEAT-239：多选导出（复制地址 / 导出原图到指定文件夹） */
const photoExport = usePhotoExport();

/** 右键菜单（FEAT-095：统一走 PhotoActionMenu，含打分/标签/编辑/归档/隐藏/删除） */
const ctxTarget = ref<{ x: number; y: number; paths: string[] } | null>(null);

function onCellContextMenu(e: MouseEvent, path: string) {
  if (selectMode.value) return;
  ctxTarget.value = { x: e.clientX, y: e.clientY, paths: [path] };
}

/** 右键动作完成后的刷新：归档 / 隐藏会改变聚合计数，需重拉卡片 */
async function onCtxRefresh() {
  await refreshCards();
  if (activeCard.value && !cards.value.some((t) => t.id === activeCard.value!.id)) {
    backToCards();
  }
}

function toggleSelectMode() {
  selectMode.value = !selectMode.value;
  if (!selectMode.value) selected.value = new Set();
}
function toggleSelect(path: string) {
  const next = new Set(selected.value);
  if (next.has(path)) next.delete(path);
  else next.add(path);
  selected.value = next;
}
/**
 * 全选 / 取消全选（FEAT-096：参数为「本次点击意图」，由三态复选框算好传进来）
 *
 * 全选范围是 `filteredPhotos`（当前关键词筛选后的可见集合），不是整个分类 ——
 * 否则筛选状态下会「看不见却全选上」，用户以为有漏选。
 *
 * @param selectAll `true` = 全选；`false` = 取消全选
 */
function selectAll(selectAll = true) {
  selected.value = selectAll ? new Set(filteredPhotos.value.map((p) => p.path)) : new Set();
}

/** 预览删除 / 批量删除：先选方式 */
function openModeDialog(paths: string[]) {
  if (!paths.length) return;
  modeDialogPaths.value = paths;
}
function pickMode(mode: DeleteMode) {
  const paths = modeDialogPaths.value ?? [];
  void executeDelete(paths, mode);
}

/** 删除执行中（禁用共享弹窗按钮，防重复提交） */
const deleting = ref(false);

async function executeDelete(paths: string[], mode: DeleteMode) {
  if (!paths.length || deleting.value) return;
  const categoryId = activeCard.value?.id;
  if (mode === "remove" && categoryId == null) return;
  deleting.value = true;
  try {
    // 三种方式彻底分开执行（BUG-2026-1028-015：旧实现只判断 mode === "records"，
    // 而 DeleteMode 已改成 remove|reassign|purge|trash —— 于是**任何选择**都落到
    // delete_photos_to_trash，「只想把这个分类里隐藏」会把文件真删进回收站）
    let deleted = paths.length;
    let failed = 0;
    let failedPaths: string[] = [];
    if (mode === "remove") {
      // 只删本分类的命中行：照片、其他分类、人物、向量全留
      deleted = await invoke<number>("remove_photos_from_category", {
        categoryId,
        paths,
      });
    } else if (mode === "purge") {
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
    // 同步本地列表与缩略图缓存
    photos.value = photos.value.filter((p) => !removed.has(p.path));
    const tm = { ...thumbMap.value };
    for (const p of removed) delete tm[p];
    thumbMap.value = tm;
    // 预览器内删除：切到下一张（空则关闭）
    if (lightboxOpen.value) {
      if (!filteredPhotos.value.length) lightboxOpen.value = false;
      else if (lightboxIndex.value >= filteredPhotos.value.length)
        lightboxIndex.value = filteredPhotos.value.length - 1;
    }
    // 刷新聚合计数（卡片视图张数同步）
    await refreshCards();
    if (activeCard.value && !cards.value.some((t) => t.id === activeCard.value!.id)) {
      backToCards();
    }
    if (failed > 0) {
      notify.warning(
        `已处理 ${deleted} / ${paths.length} 张`,
        `失败：${failedPaths.slice(0, 3).join("、")}${failedPaths.length > 3 ? "…" : ""}`,
      );
    } else {
      notify.success(
        mode === "remove" ? `已从这个分类移除 ${deleted} 条命中` : `已处理 ${deleted} 张`,
        mode === "trash"
          ? "文件已移入系统回收站"
          : mode === "purge"
            ? "识别数据已清除，重新导入相册才能找回"
            : "照片与其他识别数据都保留",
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

/** 聚合计数刷新（删除后调用；失败不阻塞） */
async function refreshCards() {
  try {
    cats.value = await contentStore.listCategories();
    await loadCoverThumbs();
    // FEAT-200：chips 计数是全量聚合口径，删除后需同步重取
    void fetchKwCounts();
  } catch {
    /* 计数刷新失败不阻塞 */
  }
}

function fileUrl(p: string): string {
  return p ? convertFileSrc(p) : "";
}

onMounted(load);
</script>

<template>
  <div class="cg-wrap" :style="{ color: 'var(--fg)' }">
    <!-- ============ 视图 1：分类卡片 ============ -->
    <template v-if="!activeCard">
      <!-- 工具条：索引覆盖 + 重建 + 管理 -->
      <div class="cg-toolbar">
        <span class="cg-index" :class="{ warn: indexEmpty }">
          {{ indexEmpty ? "尚未建立语义索引（语义分类暂无法匹配）" : indexText }}
        </span>
        <span v-if="indexStale" class="cg-index warn">
          · 有 {{ stats?.stale }} 张向量属于其他模型档位，需重建索引
        </span>
        <span class="cg-spacer"></span>
        <span v-if="building" class="cg-index">首次匹配中…（正在用关键词检索全库）</span>
        <span class="cg-total">共 {{ totalHits }} 张次</span>
        <span class="cg-zoom-hint" title="在卡片上按住 Ctrl 滚动滚轮即可放大/缩小">🔍 Ctrl+滚轮缩放</span>
        <button class="btn" :disabled="rebuilding" @click="rebuildAll">
          {{ rebuilding ? "重建中…" : "🔄 重建分类" }}
        </button>
        <button class="btn" @click="managerOpen = true">⚙ 管理分类</button>
      </div>

      <!-- 换档 / 建索引的入口指引（语义分类的两个前置：模型档位 + 向量索引） -->
      <p v-if="indexEmpty" class="cg-tip">
        语义分类需要先建立「语义向量索引」：进入 <b>扫描中心 → 相册扫描</b>，勾选「语义向量」执行一次；
        模型档位（B/16 ↔ L/14-336）在 <b>扫描中心 → ⚙ 性能设置 → 语义模型</b> 里切换，换档后需重建索引。
      </p>

      <!-- 加载骨架 -->
      <div v-if="loading" class="cg-state">
        <div class="sk-grid">
          <div v-for="i in 6" :key="i" class="sk-card"></div>
        </div>
      </div>

      <!-- 错误态 -->
      <div v-else-if="error" class="cg-state">
        <div class="cg-state-icon">⚠️</div>
        <p>加载失败：{{ error }}</p>
        <button class="btn" @click="load">重试</button>
      </div>

      <!-- 分类卡片网格（Ctrl+滚轮缩放：列数 1~10，档位持久化） -->
      <div
        v-else
        class="cat-grid"
        :style="{ '--cat-cols': cardCols, '--cat-rows': `${catRowH}px` }"
        @wheel="onCatWheel"
      >
        <article
          v-for="(t, ti) in cards"
          :key="t.id"
          class="cat-card"
          :class="{ 'is-wide': isWideCat(ti) }"
          :title="`${t.name} · ${t.count} 张`"
          @click="openCategory(t)"
        >
          <div class="cat-cover" :style="{ background: toneBg(t), '--tone-fg': toneFg(t) }">
            <img v-if="t.cover && thumbMap[t.cover]" :src="fileUrl(thumbMap[t.cover])" loading="lazy" alt="" />
            <span v-else class="cat-cover-ph">{{ t.icon || t.name.slice(0, 1) }}</span>
            <span class="cat-count">{{ t.count }} 张</span>
            <span v-if="t.source === 'builtin'" class="cat-tag">规则</span>
            <!-- 名称嵌入封面左下角（落款）：有照片白字+渐变，无色底用主题字色 -->
            <div class="cat-seal">
              <h3 class="cat-name">{{ t.icon }} {{ t.name }}</h3>
              <span v-if="t.keywords.length" class="cat-sub">
                {{ t.keywords.length }} 词 · 匹配度 {{ relToMatch(t.threshold) }}
              </span>
            </div>
          </div>
        </article>
      </div>

      <!-- 空态：仍展示管理入口（用户可先建分类） -->
      <div v-if="!loading && !error && !cards.length" class="cg-state">
        <div class="cg-state-icon">🏷️</div>
        <p class="cg-state-title">还没有分类</p>
        <p class="cg-state-text">点击「⚙ 管理分类」新建分类并写好关键词，匹配到的照片会自动归入。</p>
      </div>
    </template>

    <!-- ============ 视图 2：分类照片网格 ============ -->
    <template v-else>
      <div class="cg-detail-head">
        <button class="btn" @click="backToCards">← 返回分类</button>
        <h2 class="cg-detail-title">{{ activeCard.icon }} {{ activeCard.name }}</h2>
        <span class="cg-detail-count">{{ activeCard.count }} 张</span>
        <span v-if="activeCard.source === 'builtin'" class="cg-detail-count">· 规则分类（无需语义索引）</span>
        <span class="cg-spacer"></span>
        <button class="btn" :class="{ active: selectMode }" @click="toggleSelectMode">
          {{ selectMode ? "退出批量" : "☑ 批量管理" }}
        </button>
        <template v-if="selectMode">
          <!-- FEAT-096：三态全选复选框（空圈 → 打勾；全选后再点即取消全选，取代原「全选 / 取消全选」两按钮） -->
          <SelectAllCheckbox
            :selected-count="selected.size"
            :total-count="filteredPhotos.length"
            @toggle="selectAll"
          />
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

      <!-- 关键词 chips 即时过滤 -->
      <div v-if="kwChips.length" class="chip-row">
        <button
          v-for="c in kwChips"
          :key="c.key"
          class="chip"
          :class="{ on: (activeKw ?? '') === c.key }"
          @click="selectKw(c.key)"
        >
          {{ c.label }} <span class="chip-n">{{ c.count }}</span>
        </button>
      </div>

      <div v-if="photosLoading" class="cg-state">
        <div class="sk-grid">
          <div v-for="i in 8" :key="i" class="sk-card sk-photo"></div>
        </div>
      </div>
      <div v-else-if="!filteredPhotos.length" class="cg-state">
        <div class="cg-state-icon">🗂</div>
        <p>该分类下暂无照片</p>
        <p class="cg-state-text">
          语义分类只覆盖已建向量索引的照片；可在「扫描中心」执行含「语义向量」的扫描后点「🔄 重建分类」。
        </p>
      </div>
      <div v-else class="photo-grid">
        <figure
          v-for="p in filteredPhotos"
          :key="p.photo_hash"
          class="photo-cell"
          :class="{ selectable: selectMode, checked: selectMode && selected.has(p.path) }"
          :title="[p.matched_keyword, p.shoot_time, p.location].filter(Boolean).join(' · ')"
          @click="selectMode ? toggleSelect(p.path) : openLightbox(p)"
          @contextmenu.prevent="onCellContextMenu($event, p.path)"
        >
          <img v-if="thumbMap[p.path]" :src="fileUrl(thumbMap[p.path])" loading="lazy" alt="" />
          <div v-else class="photo-ph">🖼</div>
          <span v-if="p.score > 0" class="photo-score" :title="`AI 匹配度 ${strengthLabel(p.score)}（越高越像；阈值可在 ⚙ 管理分类 里调）`">
            ✨ {{ strengthLabel(p.score) }}
          </span>
          <figcaption v-if="p.matched_keyword" class="photo-cap">
            {{ kwLabel(activeCard, p.matched_keyword) }}
          </figcaption>
          <span v-if="selectMode" class="cell-check" :class="{ on: selected.has(p.path) }">
            {{ selected.has(p.path) ? "✓" : "" }}
          </span>
        </figure>
      </div>
      <!-- FEAT-200：追加页哨兵（滚近底部 400px 自动热加载下一页） -->
      <div
        v-if="!photosLoading && filteredPhotos.length && !photosDone"
        ref="sentinelEl"
        class="cg-more-sentinel"
      >
        <span v-if="loadingMore" class="cg-more-tip">加载中…</span>
      </div>
    </template>

    <!-- 大图看图器（复用；FEAT-095 启用删除 + 归档 / 隐藏） -->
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

    <!-- 分类管理（原子组件：列表 + 编辑 + 实时预览 + 重建） -->
    <CategoryManager
      v-if="managerOpen"
      :categories="cats"
      @close="managerOpen = false"
      @changed="onManagerChanged"
    />

    <!-- FEAT-095（R7 / D1）：批量处理方式选择，复用共享弹窗 -->
    <PhotoDeleteDialog
      :paths="modeDialogPaths"
      context="category"
      :busy="deleting"
      @pick="pickMode"
      @cancel="modeDialogPaths = null"
    />
  </div>
</template>

<style scoped>
.cg-wrap {
  min-width: 0;
}

/* ---- 工具条 ---- */
.cg-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.cg-index {
  font-size: 12.5px;
  /* 用 fg-2 而不是 opacity .7：opacity 会把已经弱化的文字再乘一次，
     在磨砂玻璃底上很容易掉到 3.3:1 以下（审计实测）。 */
  color: var(--c-fg-2);
}
.cg-index.warn {
  color: var(--color-warn-text, var(--color-warn));
  font-weight: var(--fw-em);
}
.cg-total {
  font-size: 12.5px;
  opacity: 0.65;
}
/* Ctrl+滚轮缩放的可见性提示（低调灰字，鼠标悬停有 title 说明） */
.cg-zoom-hint {
  font-size: 12px;
  opacity: 0.55;
  white-space: nowrap;
}
.cg-tip {
  margin: 0 0 12px;
  padding: 8px 12px;
  border-radius: 10px;
  font-size: 12px;
  line-height: 1.7;
  background: color-mix(in srgb, var(--color-warn-solid) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--color-warn-solid) 28%, transparent);
}
.cat-tag {
  position: absolute;
  left: 10px;
  top: 7px;
  font-size: 9px;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  font-weight: 650;
  color: rgba(255, 255, 255, 0.85);
  text-shadow: 0 1px 2px rgba(0, 0, 0, 0.62);
}
.photo-score {
  position: absolute;
  right: 6px;
  top: 6px;
  padding: 1px 7px;
  font-size: 10.5px;
  color: #fff;
  background: rgba(0, 0, 0, 0.55);
  border-radius: 999px;
  backdrop-filter: blur(3px);
}

/* ---- 三态 ---- */
.cg-state {
  padding: 30px 10px;
  text-align: center;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}
.cg-state-icon {
  font-size: 44px;
}
.cg-state-title {
  font-size: 16px;
  font-weight: 600;
  margin: 0;
}
.cg-state-text {
  opacity: 0.7;
  font-size: 13px;
  max-width: 420px;
  line-height: 1.6;
  margin: 0;
}

/* 骨架 */
.sk-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 14px;
  width: 100%;
}
.sk-card {
  height: 190px;
  border-radius: 14px;
  background: rgba(127, 127, 127, 0.16);
  animation: cgpulse 1.2s infinite;
}
.sk-photo {
  height: 130px;
}
@keyframes cgpulse {
  50% { opacity: 0.4; }
}

/* ── 分类卡网格（FEAT-113 修订）：对齐优先，宽度错落 ────────────────
   用户明确：“错落不是瀑布这种，还是要对齐，但可以是一个大图和两个小图
   的宽度和长度对齐，参考相册管理界面。”

   所以这里不用 multicol 瀑布流（高度各自不同、底边不齐），改**行对齐网格**：
   · 每一行内卡片高度严格相等（上下齐）
   · 错落来自**宽度**：周期地让某一张占 2 列（大图），其余 1 列（小图）
   · 行宽铺满，左右也齐，依赖 CSS grid 自带的列对齐

   为何不用 justifyRows：分类卡数量少、内容就是“封面 + 角落名字”，
   不需要按真实宽高比反算；grid 的直接列号定位就够，且增删分类不会引起
   大规模重排（justifyRows 会影响后续所有行）。 */
.cat-grid {
  display: grid;
  /* 列数/行高由 Ctrl+滚轮缩放驱动（默认 4 列 / 186px，与 FEAT-113 原始设计一致）。
     ⚠️ 不加窄屏媒体查询覆盖列数：max-width 断点会盖掉 var() 列数，
     用户缩放时就会「只有高度变、宽度不变」（BUG-2026-1121-003 实测根因）。
     缩放是显式用户意图，列数全程由变量决定。 */
  grid-template-columns: repeat(var(--cat-cols, 4), 1fr);
  grid-auto-rows: var(--cat-rows, 186px);
  /* grid-auto-flow: dense 是“大图占两列后留下的空位用小卡回填”的关键。
     不用它时，大图后面的那个空位会空着，出现洞。 */
  grid-auto-flow: dense;
  gap: 14px;
}

.cat-card {
  display: block;
  margin: 0;
  border-radius: 14px;
  overflow: hidden;
  cursor: pointer;
  /* FEAT-115：卡片不再是玻璃板。
     一屏十几块时，每块都带填充+边框+投影 = 十几个"框"互相争夺层级；
     而封面本身就是足够大的对比面，照片自己的边缘就是边界。
     只留 1px 内描边做必要边界（防止封面亮部与壁纸糊在一起）。 */
  transition: filter var(--dur-2) var(--ease-out), box-shadow var(--dur-2) var(--ease-out);
  box-shadow: inset 0 0 0 1px var(--cover-line);
}
/* 每第 5 张占两列（与相册墙 wideEvery:5 同一个节奏），
   且占两行 —— 于是它是一块“大图”，周围是小图，四边都对齐。 */
.cat-card.is-wide {
  grid-column: span 2;
}
/* 悬停只提亮、不位移 —— 一屏十几块同时位移会产生"整片都在动"的噪感。
   位移留给"确实要表达层级变化"的地方（抽屉、弹窗）。 */
.cat-card:hover {
  filter: brightness(1.06);
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.16);
}

/* ⚠️ 无封面的分类卡：必须自带可见底。
   去玻璃卡之后，"没有匹配到照片"的分类（新建分类的常态）会变成一块透明区域 ——
   实测整屏只剩几个空的描边框，认不出那是分类卡。
   这里给色卡底再压一层：色底 + 内描边 + 居中图标，保证空分类也读得出是"一张卡"。 */
.cat-cover:not(:has(img)) {
  /* inline style 给了色卡底（categoryTone(t).bg）—— 其中"文档"那档是浅色，
     没有照片垫底时它就成了一块**白板**（实测），与整页深色完全断裂。
     这里用 !important 盖掉 inline 的浅色底，改中性半透明（!important 优先级高于
     inline 声明，普通 CSS 不行）。 */
  background: color-mix(in srgb, var(--c-fg) 7%, transparent) !important;
  box-shadow: inset 0 0 0 1px var(--cover-line);
}
/* 底色已改成深色中性底 → 落款字色也要跟着从"色卡对比色"切回常规字色，
   否则"文档"卡的名称是深字压深底（实测看不见）。 */
.cat-cover:not(:has(img)) .cat-name,
.cat-cover:not(:has(img)) .cat-sub {
  color: var(--fg);
  text-shadow: none;
}
.cat-cover:not(:has(img)) .cat-sub { color: var(--fg-3); }
/* ⚠️ 无封面的分类卡必须自带可见底（FEAT-115）：
   去玻璃卡之后，"还没匹配到照片"的分类（新建分类的常态）会变成一块透明区域，
   整屏只剩几个空描边框，认不出那是分类卡。 */
.cat-cover:not(:has(img)) {
  /* inline style 给了色卡底（categoryTone(t).bg）—— 其中"文档"那档是浅色，
     没有照片垫底时它就成了一块**白板**（实测），与整页深色完全断裂。
     这里用 !important 盖掉 inline 的浅色底，改中性半透明（!important 优先级高于
     inline 声明，普通 CSS 不行）。 */
  background: color-mix(in srgb, var(--c-fg) 7%, transparent) !important;
  box-shadow: inset 0 0 0 1px var(--cover-line);
}
/* 底色已改成深色中性底 → 落款字色也要跟着从"色卡对比色"切回常规字色，
   否则"文档"卡的名称是深字压深底（实测看不见）。 */
.cat-cover:not(:has(img)) .cat-name,
.cat-cover:not(:has(img)) .cat-sub {
  color: var(--fg);
  text-shadow: none;
}
.cat-cover:not(:has(img)) .cat-sub { color: var(--fg-3); }

/* 封面填满整张卡片（不再有下方文字条）。
   高度 100% 跟随网格行高 —— 行内/列内均严格对齐，不再按 id 哈希取不同高度。 */
.cat-cover {
  position: relative;
  width: 100%;
  height: 100%;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}

.cat-cover img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.cat-cover-ph {
  font-size: 40px;
  font-weight: 700;
  opacity: 0.75;
}
/* FEAT-115：角标与相册墙统一成"裸文字 + 文字投影"，不再压深色胶囊。
   胶囊是给"必须压住复杂背景"的场景用的；封面底部已有渐变兜底，
   再叠一层胶囊就是同一个问题解决两次。 */
.cat-count {
  position: absolute;
  right: 10px;
  top: 7px;
  z-index: 2;
  font-size: 11px;
  font-weight: 600;
  color: rgba(255, 255, 255, 0.92);
  text-shadow: 0 1px 2px rgba(0, 0, 0, 0.62);
  font-variant-numeric: tabular-nums;
}
/* 无封面时封面是中性深底，白字仍然可读；不需要额外处理 */

/* 名称落款：嵌入封面左下角。
   判据与 AlbumCard 一致 —— 看封面自己有没有照片：
   · 无照片（类目纯色底，绝大多数是浅色）：用字卡自带的对比字色 --tone-fg，
     不压黑渐变（黑渐变在浅底上会变成一块灰板）；
   · 有照片：底部黑渐变 + 白字（见下方 :has(img) 分支）。 */
.cat-seal {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 2;
  padding: 26px 12px 10px;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 1px;
  background: transparent;
  pointer-events: none;
}
.cat-name {
  margin: 0;
  max-width: 100%;
  font-size: 15px;
  font-weight: 700;
  color: var(--tone-fg, #475569);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.cat-sub {
  max-width: 100%;
  font-size: 11px;
  color: var(--tone-fg, #475569);
  opacity: 0.72;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 有真封面：底部黑渐变 + 白字（照片总有暗部） */
.cat-cover:has(img) .cat-seal {
  padding-top: 30px;
  background: linear-gradient(to top, rgba(0, 0, 0, 0.62), rgba(0, 0, 0, 0));
}
.cat-cover:has(img) .cat-name,
.cat-cover:has(img) .cat-sub {
  color: #fff;
  opacity: 1;
  text-shadow: 0 1px 3px rgba(0, 0, 0, 0.72);
}

/* ---- 二级头部 + chips ---- */
.cg-detail-head {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.cg-detail-title {
  margin: 0;
  font-size: 19px;
  font-weight: 700;
}
.cg-detail-count {
  font-size: 12.5px;
  opacity: 0.65;
}
.chip-row {
  display: flex;
  gap: 8px;
  overflow-x: auto;
  padding: 2px 2px 10px;
}
.chip {
  flex: 0 0 auto;
  padding: 5px 12px;
  font-size: 12.5px;
  border-radius: 999px;
  border: 1px solid rgba(127, 127, 127, 0.35);
  background: transparent;
  color: inherit;
  cursor: pointer;
  transition: background var(--dur-2), border-color var(--dur-2);
}
.chip:hover {
  border-color: rgba(106, 141, 240, 0.7);
}
.chip.on {
  background: rgba(106, 141, 240, 0.16);
  border-color: rgba(106, 141, 240, 0.8);
  font-weight: 600;
}
.chip-n {
  opacity: 0.65;
  font-size: 11px;
  margin-left: 2px;
}

/* ---- 照片网格 ---- */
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
.photo-cap {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 14px 8px 6px;
  font-size: 11px;
  color: #fff;
  background: linear-gradient(transparent, rgba(0, 0, 0, 0.6));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

@media (max-width: 640px) {
  .photo-grid { grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); }
}

/* ---- FEAT-050：批量选择 / 删除 ---- */
.cg-spacer {
  flex: 1;
}
/* FEAT-200：追加页哨兵（给一点高度，保证 IntersectionObserver 可靠触发） */
.cg-more-sentinel {
  display: flex;
  justify-content: center;
  align-items: center;
  min-height: 28px;
  padding: 6px 0 2px;
}
.cg-more-tip {
  font-size: 12px;
  opacity: 0.6;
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
