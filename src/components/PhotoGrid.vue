<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, toRef, watch } from "vue";
import { convertFileSrc } from "@tauri-apps/api/core";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import { openPath } from "@tauri-apps/plugin-opener";
import { useAlbumStore } from "../stores/album";
import { useContentStore } from "../stores/content";
import { useToastStore } from "../stores/toast";
import { useNotify } from "../composables/useNotify";
import type { AlbumContentRow, PhotoLocationBatchOutcome } from "../types/content";
import type { PersonInfo, PhotoDeleteOutcome } from "../types/photo";
import { categoryLabel } from "../utils/categoryLabel";
import {
  MEDIA_FILTER_LABELS,
  filterByMedia,
  isAnimated,
  isVideo,
  mediaKindOf,
  type MediaFilter,
} from "../utils/mediaKind";
import PhotoLightbox from "./PhotoLightbox.vue";
import ContextMenu from "./ContextMenu.vue";
import type { ContextMenuEntry } from "./ContextMenu.vue";
import PhotoDeleteDialog, { type DeleteMode } from "./PhotoDeleteDialog.vue";
import SelectAllCheckbox from "./SelectAllCheckbox.vue";
import PhotoZoomBar from "./PhotoZoomBar.vue";
import { usePhotoActions } from "../composables/usePhotoActions";
import { usePhotoExport } from "../composables/usePhotoExport";
import { useRememberedParams } from "../composables/useRememberedParams";
import type { PhotoMarkState } from "../types/photo";

/**
 * 照片网格浏览组件
 *
 * 数据源：`list_album_photos`（walkdir 列出相册内全部图片路径，无需先扫描）
 * 展示：256px JPEG 网格缩略图（`get_photo_thumbs` 指纹缓存，分批懒加载），
 *       避免网格直接加载原图造成的内存/IO 压力；
 *       大图查看器（PhotoLightbox）按需加载单张原图。
 * 元数据叠加：`read_album_content`（AI 分类/人脸/EXIF），扫描后支持按分类/人物筛选。
 */

const props = defineProps<{ albumId: number; /** FEAT-034-B：需要滚动定位并高亮的照片路径（来自外部路由 query），加载完成后 1.8s 高亮 */
  focusPath?: string;
  /** FEAT-095：相册类型（归档 / 隐藏虚拟相册）；决定右键菜单显示「归档」还是「取消归档」 */
  albumKind?: string;
  /** FEAT-243：嵌入式模式 —— 容器与内距由父级工作窗负责，本组件不再自带外距 */
  flat?: boolean;
}>();
const emit = defineEmits<{
  (e: "count", n: number): void;
}>();

const albumStore = useAlbumStore();
const contentStore = useContentStore();
const toastStore = useToastStore();
const notify = useNotify();

/** 跨挂载的缩略图路径缓存（模块级，组件重建不丢失）。
 *  后端本身已持久化在 app_data/thumbs/grid/，这里避免前端每次进入都回到占位条重新查询/加载。 */
const thumbCache = new Map<string, string>();

/** 网格照片项：路径 + 可选的扫描元数据 */
interface GridPhoto {
  path: string;
  meta?: AlbumContentRow;
}

const photos = ref<GridPhoto[]>([]);
const loading = ref(true);
const loadError = ref("");

/** path → 缩略图缓存路径（生成后由 get_photo_thumbs 填充） */
const thumbMap = ref<Record<string, string>>({});

/** 当前筛选：null=全部，或指定大类（人物筛选已移至主页「智慧相册」板块） */
const activeCategory = ref<string | null>(null);

/** FEAT-194：媒体类型分栏（全部 / 图片 / 动图 / 视频）
 *
 *  为什么单独一维而不并进上面的「分类」：分类来自 AI 扫描（是「内容是什么」），
 *  媒体类型来自扩展名（是「这是什么文件」）。两者正交，合并成一排 chips 会让
 *  「视频」与「夜景」看起来是同一层级的东西。 */
const activeMedia = ref<MediaFilter>("all");

/** 各媒体类型的实际张数（用于分栏按钮上的计数，0 的分栏不显示） */
const mediaCounts = computed(() => {
  const c = { image: 0, animated: 0, video: 0 };
  for (const ph of photos.value) {
    const k = mediaKindOf(ph.path);
    if (k) c[k] += 1;
  }
  return c;
});

/** 媒体分栏按钮（只出有内容的档位；全为空时整条不显示） */
const mediaTabs = computed(() => {
  const out: { key: MediaFilter; label: string; count: number }[] = [
    { key: "all", label: MEDIA_FILTER_LABELS.all, count: photos.value.length },
  ];
  for (const k of ["image", "animated", "video"] as const) {
    if (mediaCounts.value[k] > 0) {
      out.push({ key: k, label: MEDIA_FILTER_LABELS[k], count: mediaCounts.value[k] });
    }
  }
  return out;
});

/** 大图查看器状态 */
const lightboxOpen = ref(false);
const lightboxIndex = ref(0);

/** FEAT-034-B：当前高亮（focus）的照片 path，加载完成后 scrollIntoView + 1.8s 边框高亮 */
const highlightedPath = ref<string | null>(null);

/* ---- 人物注册表：编号 → 自定义命名 + 头像（代表脸裁剪）---- */
const personsMap = ref<Record<string, string>>({});
/** pid → 头像缓存文件的 convertFileSrc URL；获取失败（服务未运行等）无键，回退首字占位 */
const avatarMap = ref<Record<string, string>>({});

async function loadPersons() {
  try {
    const list = await invoke<PersonInfo[]>("list_persons");
    const map: Record<string, string> = {};
    for (const p of list) map[p.id] = p.name || p.id;
    personsMap.value = map;
    // 并发拉取头像（后端有本地缓存，命中直接返回）
    for (const p of list) {
      if (avatarMap.value[p.id]) continue;
      try {
        const cachePath = await albumStore.getPersonAvatar(p.id);
        avatarMap.value = { ...avatarMap.value, [p.id]: fileUrl(cachePath) };
      } catch {
        /* 服务未运行/无登记脸：保持无键，渲染回退占位 */
      }
    }
  } catch {
    /* 人物服务不可用时网格仍可正常浏览 */
  }
}

function personName(pid: string): string {
  return personsMap.value[pid] || pid;
}

/** 缩略图角标最多展示的人物数，超出折叠为 +N */
const MAX_BADGE_PERSONS = 3;

/** 缩略图按需生成：逐格观察视口，进入视口（含提前量）即入队后台异步生成 */
const BATCH = 60;
const thumbsLoading = ref(false);
let cellObserver: IntersectionObserver | null = null;
const pendingThumbs = new Set<string>();
let flushing = false;

function fileUrl(p: string) {
  return p ? convertFileSrc(p) : "";
}

/** 过滤后用于网格展示的照片（媒体类型 + 大类两维叠加） */
const visiblePhotos = computed<GridPhoto[]>(() => {
  let list = filterByMedia(photos.value, activeMedia.value);
  if (activeCategory.value) {
    list = list.filter((ph) => ph.meta?.category === activeCategory.value);
  }
  return list;
});

/** 从已扫描元数据推导出的可选大类（用于筛选 chips） */
const categoryOptions = computed<string[]>(() => {
  const s = new Set<string>();
  for (const ph of photos.value) {
    if (ph.meta?.category) s.add(ph.meta.category);
  }
  return [...s].sort();
});

/** 分类筛选 chip 的显示标签（后端 key → 中文） */
const categoryOptionLabels = computed(() => {
  const out: Record<string, string> = {};
  for (const c of categoryOptions.value) out[c] = categoryLabel(c);
  return out;
});

/** FEAT-D：传给大图查看器的照片列表，每项带 albumId 以便 Lightbox 触发 ensure_photo_scanned */
const lightboxPhotos = computed(() =>
  visiblePhotos.value.map((p) => ({ path: p.path, meta: p.meta, albumId: props.albumId })),
);

/** 是否已有扫描元数据（大类）可用于筛选 */
function hasAnyMeta() {
  return categoryOptions.value.length > 0;
}

/** 内部滚动容器（照片多时只在子框内滚动，整页不跟着滚） */
const scrollEl = ref<HTMLElement | null>(null);
const showTopBtn = ref(false);

async function load() {
  loading.value = true;
  loadError.value = "";
  const cached: Record<string, string> = {};
  try {
    // 1. 文件夹图片列表（始终可用，无需扫描）
    const paths = await albumStore.listAlbumPhotos(props.albumId);
    // 2. 已扫描元数据：一次性拉取全量（page_size 足够大）
    let rows: AlbumContentRow[] = [];
    try {
      const res = await contentStore.readAlbumContent(props.albumId, 1, 5000);
      rows = res.rows;
    } catch {
      rows = []; // 扫描数据不可用时仍可浏览照片，仅无标签
    }
    const metaMap = new Map<string, AlbumContentRow>();
    for (const r of rows) metaMap.set(r.path, r);
    photos.value = paths.map((p) => ({ path: p, meta: metaMap.get(p) }));
    emit("count", paths.length);
    // 打分：一次性拉取当前相册照片的打分（不依赖扫描记录）
    try {
      const ratingRows = await albumStore.getPhotoRatings(paths);
      const rm: Record<string, number> = {};
      for (const [p, r] of ratingRows) rm[p] = r;
      ratingMap.value = rm;
    } catch {
      /* 打分服务不可用不影响浏览 */
    }
    // 命中模块级缓存的缩略图直接回填，重进页面不再闪占位符
    for (const p of paths) {
      const t = thumbCache.get(p);
      if (t) cached[p] = t;
    }
    thumbMap.value = cached;
    // FEAT-095：同步标记状态（角标 + 右键菜单「归档 / 取消归档」文案）
    void loadMarkStates(paths);
    // 首屏缩略图由格子注册后的 IntersectionObserver 初始回调自动触发，无需额外预取
  } catch (e) {
    loadError.value = String(e);
  } finally {
    loading.value = false;
  }
}

/** 惰性创建格子观察器：以子框为滚动根，向上/向下都提前 600px 触发 */
function getCellObserver(): IntersectionObserver | null {
  if (cellObserver) return cellObserver;
  if (typeof IntersectionObserver === "undefined") return null;
  cellObserver = new IntersectionObserver(onCellsIntersect, {
    root: scrollEl.value,
    rootMargin: "600px 0px",
  });
  return cellObserver;
}

/** 模板函数 ref：注册每个照片格子，缺缩略图的才纳入观察 */
function registerCell(el: unknown, path: string) {
  const node = el as HTMLElement | null;
  if (!node) return; // 卸载
  node.dataset.path = path;
  if (!thumbMap.value[path] && !thumbCache.has(path)) {
    getCellObserver()?.observe(node);
  }
}

/** 格子进入视口：把缺失项加入待生成队列并启动后台冲刷 */
function onCellsIntersect(entries: IntersectionObserverEntry[]) {
  let added = false;
  for (const en of entries) {
    if (!en.isIntersecting) continue;
    const p = (en.target as HTMLElement).dataset.path;
    if (p && !thumbMap.value[p] && !pendingThumbs.has(p)) {
      pendingThumbs.add(p);
      added = true;
    }
  }
  if (added) void flushPending();
}

/** 后台队列冲刷：每批 BATCH 张依次请求，不阻塞滚动；进行中新增的入队下一轮继续 */
async function flushPending() {
  if (flushing) return;
  flushing = true;
  try {
    while (pendingThumbs.size > 0) {
      const batch = [...pendingThumbs].slice(0, BATCH);
      for (const p of batch) pendingThumbs.delete(p);
      thumbsLoading.value = true;
      try {
        const pairs = await albumStore.getPhotoThumbs(props.albumId, batch);
        for (const [path, thumb] of pairs) {
          thumbMap.value[path] = thumb;
          thumbCache.set(path, thumb);
        }
      } catch {
        // 单批失败不阻塞：滚回该区域时会因仍缺图而重新触发
      }
    }
  } finally {
    flushing = false;
    thumbsLoading.value = false;
  }
}

function onScroll() {
  showTopBtn.value = (scrollEl.value?.scrollTop ?? 0) > 300;
}

function backToTop() {
  scrollEl.value?.scrollTo({ top: 0, behavior: "smooth" });
}

async function openLightbox(index: number) {
  // 多选模式下点击格子是选中/取消选中，不打开大图
  if (selectMode.value) {
    toggleSelect(visiblePhotos.value[index].path);
    return;
  }
  // FEAT-194：视频不走大图查看器 —— 查看器的舞台是 <img>，视频进去只会是一块坏图。
  // 本轮明确「不做内嵌播放」，所以交给系统默认播放器（用户装什么解码器就播什么，
  // 避免 WebView2 对 HEVC/mov 的兼容坑）。
  const target = visiblePhotos.value[index]?.path;
  if (isVideo(target)) {
    try {
      await openPath(target);
    } catch (e) {
      notify.error("无法打开视频", String(e));
    }
    return;
  }
  lightboxIndex.value = index;
  lightboxOpen.value = true;
}

/* ---- P1 右键上下文菜单 ---- */
const ctxMenu = ref<{ x: number; y: number; entries: ContextMenuEntry[] } | null>(null);

/**
 * FEAT-095：归档 / 隐藏动作（与 PersonGallery / CategoryGallery 共用同一套语义）
 */
const photoActions = usePhotoActions();

/**
 * FEAT-239：多选导出（复制地址清单；「导出选中…」另走本组件自带的 doExport）
 */
const photoExport = usePhotoExport();

/** 格子尺寸默认值：既是复位目标，也是「本就不需要复位」的判据 */
const CELL_SIZE_DEFAULT = 180;

/**
 * FEAT-095（R1）：网格格子尺寸（缩略图缩放条驱动）
 *
 * 跨会话记住上次档位：桶 grid_photo 与人物矩阵 / 收藏页各自一份，
 * 三处调的是不同观看场景（全景浏览 vs 认人 vs 翻旧照片），共用一份会互相串。
 * clamp 与 PhotoZoomBar 的 min/max 一致，避免旧记录把格子推到糊图区。
 */
const { params: rememberedCell, resetToDefault } = useRememberedParams(
  "grid_photo",
  { cellSize: CELL_SIZE_DEFAULT },
  { clamp: { cellSize: [80, 320] } },
);
const cellSize = toRef(rememberedCell, "cellSize");

/**
 * 双击复位（落值 + 清记忆由本宿主的记忆层做，缩放条只管喊一声）
 *
 * 已经等于默认值时不必真跑复位：resetToDefault 会先打开「抑制下一次自动保存」的
 * 开关，指望随之而来的 watch 回调把它消耗掉；而值没有真的变化就不会有那次回调，
 * 开关会一直挂着，等用户下次拖动时把那次改动静默吞掉（看起来像「没记住」）。
 */
function resetCell() {
  if (cellSize.value !== CELL_SIZE_DEFAULT) resetToDefault();
}

/** PhotoZoomBar 模板引用（Ctrl+滚轮复用同一套档位步进） */
const zoomBarRef = ref<InstanceType<typeof PhotoZoomBar> | null>(null);

/** Ctrl+滚轮调整格子尺寸（与缩放条同档位；preventDefault 拦住 WebView2 页面缩放） */
function onGridWheel(e: WheelEvent) {
  if (!e.ctrlKey) return;
  e.preventDefault();
  zoomBarRef.value?.stepGear(e.deltaY < 0 ? 1 : -1);
}

/** 当前相册对应的标记状态（普通相册为 null） */
const albumMarkState = computed<PhotoMarkState | null>(() => {
  if (props.albumKind === "archived") return "archived";
  if (props.albumKind === "hidden") return "hidden";
  return null;
});

/**
 * 照片右键菜单（FEAT-095 / R8：与原图预览工具栏功能对齐）
 *
 * 菜单项：查看大图 / 选中 / 打分 / 标签 / 编辑 / 归档（虚拟相册内为「取消归档」）/
 * 隐藏（虚拟相册内为「取消隐藏」）/ 删除（二次确认双模式）。
 * 归档与隐藏均支持多选（决策 D2：针对照片的操作，非相册整体）。
 */
function openPhotoContextMenu(e: MouseEvent, path: string, index: number) {
  e.preventDefault();
  e.stopPropagation();
  // 同步标记状态，让「归档 / 取消归档」文案准确
  void photoActions.loadMarkStates([path]);

  // 归档 / 隐藏：普通相册里打标记，虚拟相册里取消标记回到原相册
  const markState = photoActions.markStateOf(path) ?? albumMarkState.value;
  const inVirtual = albumMarkState.value !== null;

  ctxMenu.value = {
    x: e.clientX,
    y: e.clientY,
    entries: [
      {
        label: "查看大图",
        icon: "🖼️",
        onClick: () => {
          lightboxIndex.value = index;
          lightboxOpen.value = true;
        },
      },
      {
        label: "选中此照片",
        icon: "✓",
        onClick: () => {
          if (!selectMode.value) toggleSelectMode();
          toggleSelect(path);
        },
      },
      { divider: true },
      {
        label: "打分…",
        icon: "★",
        onClick: () => {
          if (!selectMode.value) toggleSelectMode();
          toggleSelect(path);
          openRating();
        },
      },
      {
        label: "添加 / 编辑标签…",
        icon: "🏷",
        onClick: () => {
          lightboxIndex.value = index;
          lightboxOpen.value = true;
        },
      },
      {
        label: "在创意工坊处理",
        icon: "🧰",
        // FEAT-187：多选态右键已勾选的照片 → 带走全部选中；否则只送这一张
        onClick: () => photoActions.openInWorkshop(contextMenuPaths(path)),
      },
      { divider: true },
      {
        label: inVirtual ? "取消归档" : "归档",
        icon: "📦",
        onClick: () => {
          const ok = inVirtual
            ? markState === "hidden"
              ? photoActions.unhide([path])
              : photoActions.unarchive([path])
            : photoActions.archive([path]);
          void ok.then((done) => done && void load());
        },
      },
      {
        label: inVirtual ? "取消隐藏" : "隐藏",
        icon: "🔒",
        onClick: () => {
          const ok = inVirtual
            ? markState === "archived"
              ? photoActions.unarchive([path])
              : photoActions.unhide([path])
            : photoActions.hide([path]);
          void ok.then((done) => done && void load());
        },
      },
      {
        label: "删除…",
        icon: "🗑",
        danger: true,
        onClick: () => {
          if (!selectMode.value) toggleSelectMode();
          toggleSelect(path);
          requestDelete();
        },
      },
    ],
  };
}

function closeCtxMenu() {
  ctxMenu.value = null;
}

/**
 * FEAT-187：右键菜单「送到创意工坊」要带哪些照片
 *
 * 多选态且这张确实被勾选 → 带走全部选中（用户勾了 20 张再右键，意思就是要这 20 张）；
 * 否则只送右键的这一张（单选态、或勾选后右键了未勾选的照片）。
 */
function contextMenuPaths(fallbackPath: string): string[] {
  const picked = [...selectedPaths.value];
  return selectMode.value && picked.includes(fallbackPath) ? picked : [fallbackPath];
}

function closeLightbox() {
  lightboxOpen.value = false;
}

/**
 * FEAT-095：大图内的删除按钮 → 复用多选删除的二次确认链路
 *
 * 大图打开时若不在选择模式，先把当前照片设为选中（沿用右键菜单的老做法），
 * 这样删除确认与撤销 Toast 的行为和网格右键完全一致。
 */
function onLightboxDelete(path: string) {
  if (!selectedPaths.value.has(path)) {
    if (!selectMode.value) toggleSelectMode();
    toggleSelect(path);
  }
  requestDelete();
}

/** FEAT-095：大图内的归档 / 隐藏按钮 */
async function onLightboxMark(kind: PhotoMarkState, path: string, marked: boolean) {
  const ok = kind === "archived"
    ? await photoActions.apply("archived", [path], marked)
    : await photoActions.apply("hidden", [path], marked);
  if (!ok) return;
  // 当前照片已不在本视图 → 关闭大图并刷新列表
  if (marked && albumMarkState.value === null) {
    lightboxOpen.value = false;
  }
  await load();
}

/* ---- 多选删除：选择模式 + 二次确认（记录删除 / 文件删除两种）---- */
const selectMode = ref(false);
const selectedPaths = ref<Set<string>>(new Set());

/**
 * 「处理方式」弹窗状态：null=关闭；否则记录待处理路径与用户选定的方式
 *
 * FEAT-095：删除方式选择统一交给 `PhotoDeleteDialog`（相册页 3 项：
 * 从相册移除 / 清除数据库记录 / 删除文件），各调用方只负责执行。
 */
const confirmState = ref<null | { mode?: DeleteMode; paths: string[] }>(null);
const deleting = ref(false);
const deleteMsg = ref("");

/* ---- 打分（星标） ---- */
/** path → 打分（0/缺失视为未打分） */
const ratingMap = ref<Record<string, number>>({});
const ratingOpen = ref(false);
const ratingPick = ref(5);
const busyRating = ref(false);

/** 打分弹窗状态统计：选中照片中已有分数的分布 */
const ratingStats = computed(() => {
  const paths = [...selectedPaths.value];
  const scores: number[] = [];
  for (const p of paths) {
    const r = ratingMap.value[p];
    if (r && r > 0) scores.push(r);
  }
  if (!scores.length) return { count: 0, max: 0, min: 0, avg: 0, hasRated: false };
  return {
    count: scores.length,
    max: Math.max(...scores),
    min: Math.min(...scores),
    avg: scores.reduce((a, b) => a + b, 0) / scores.length,
    hasRated: true,
  };
});

/** 打开打分：默认使用现有平均分（取整）以免突变 */
function openRating() {
  const avg = ratingStats.value.avg;
  ratingPick.value = avg >= 1 ? Math.round(avg) : 5;
  ratingOpen.value = true;
}

/** FEAT-095：加载完成后同步标记状态（归档 / 隐藏角标与右键菜单文案都依赖它） */
async function loadMarkStates(paths: string[]) {
  if (!paths.length) return;
  await photoActions.loadMarkStates(paths);
}

/* ---- 合并到其他相册 ---- */
const mergeOpen = ref(false);
const mergeTargetId = ref<number | null>(null);
const merging = ref(false);

function toggleSelectMode() {
  selectMode.value = !selectMode.value;
  selectedPaths.value = new Set();
}

function exitSelectMode() {
  selectMode.value = false;
  selectedPaths.value = new Set();
}

function toggleSelect(path: string) {
  const next = new Set(selectedPaths.value);
  if (next.has(path)) next.delete(path);
  else next.add(path);
  selectedPaths.value = next;
}

function isSelected(path: string): boolean {
  return selectedPaths.value.has(path);
}

const allSelected = computed(
  () => visiblePhotos.value.length > 0 && visiblePhotos.value.every((p) => selectedPaths.value.has(p.path))
);

/**
 * 全选 / 取消全选
 *
 * @param selectAll `true` = 全选；`false` = 取消全选
 *   （SelectAllCheckbox 已算好「本次点击意图」，这里不再自己判断 allSelected ——
 *    之前两处各判一次导致复选框点了没反应）
 */
function toggleSelectAll(selectAll = !allSelected.value) {
  selectedPaths.value = selectAll
    ? new Set(visiblePhotos.value.map((p) => p.path))
    : new Set();
}

/** 打开「处理方式」弹窗（当前勾选的照片） */
function requestDelete() {
  const paths = [...selectedPaths.value];
  if (!paths.length) return;
  confirmState.value = { paths };
}

/** 用户在弹窗里选定方式即最终确认，立刻执行 */
async function pickDeleteMode(mode: DeleteMode) {
  if (!confirmState.value) return;
  confirmState.value = { ...confirmState.value, mode };
  await doConfirmedDelete();
}

/**
 * FEAT-095：批量归档 / 隐藏（决策 D2：针对照片的多选操作，非相册整体）
 *
 * 在归档 / 隐藏相册内点同一按钮 = 取消标记，让照片回到原相册；
 * 在普通相册内 = 打标记，照片移入对应虚拟相册。两条路径共用 `photoActions`。
 */
async function onBatchMark(kind: PhotoMarkState) {
  const paths = [...selectedPaths.value];
  if (!paths.length || photoActions.busy.value) return;
  // 当前就在这个状态的虚拟相册里 → 反向操作（取消）
  const unmark = albumMarkState.value === kind;
  const ok = kind === "archived"
    ? unmark ? await photoActions.unarchive(paths) : await photoActions.archive(paths)
    : unmark ? await photoActions.unhide(paths) : await photoActions.hide(paths);
  if (!ok) return;
  exitSelectMode();
  await load();
}

/** 按用户选定的方式执行 → 刷新网格 → 报告结果
 *  - 移除：显示「撤销」Toast（参考 Gmail），识别数据与文件都不动
 *  - 清除：无撤销（数据已删），提示需重新导入相册
 *  - 回收站：仅提示结果（文件可在系统回收站找回）
 */
async function doConfirmedDelete() {
  if (!confirmState.value || deleting.value) return;
  const { mode, paths } = confirmState.value;
  if (!mode) return;
  deleting.value = true;
  deleteMsg.value = "";
  // FEAT-095：虚拟相册（归档 / 隐藏）没有「原相册」语义，移除 = 取消标记
  const inVirtual = albumMarkState.value !== null;
  try {
    if (mode === "remove") {
      if (inVirtual) {
        const ok = albumMarkState.value === "hidden"
          ? await photoActions.unhide(paths)
          : await photoActions.unarchive(paths);
        if (!ok) throw new Error("取消归档 / 隐藏失败");
        exitSelectMode();
        await load();
        return;
      }
      const outcome = await albumStore.deletePhotoRecords(props.albumId, paths);
      exitSelectMode();
      await load(); // 后端已过滤被移除项
      const undoPaths = paths.slice(0, outcome.deleted);
      const undoFn = async () => {
        try {
          const restored = await albumStore.restorePhotoRecords(props.albumId, undoPaths);
          toastStore.success("已恢复", `成功恢复 ${restored} 张照片`);
          await load();
        } catch (e) {
          toastStore.error("恢复失败", String(e));
        }
      };
      toastStore.action(
        "success",
        `已从相册移除 ${outcome.deleted} 张照片`,
        [{ label: "撤销", onClick: undoFn, style: "primary" }],
        "识别数据与文件都还在，可在「最近删除」中恢复",
        5000,
      );
      return;
    }

    if (mode === "purge") {
      const outcome = await albumStore.purgePhotoData(paths);
      exitSelectMode();
      await load();
      deleteMsg.value =
        `已清除 ${outcome.deleted} / ${outcome.requested} 张照片的识别数据` +
        "（重新导入该相册才能找回）";
      setTimeout(() => (deleteMsg.value = ""), 6000);
      return;
    }

    // trash：文件移入**系统回收站**，识别数据同步清除
    //
    // BUG-2026-1028-015：以前相册页走 `delete_photo_files`（std::fs::remove_file，
    // **永久删除，不进回收站**），而弹窗文案承诺「移入回收站可找回」——两者相差是
    // 「可恢复 / 不可恢复」。现在统一走回收站命令（它不需要相册 id，虚拟相册也一样），
    // 「永久删除」不再从 UI 下发。
    const outcome = await invoke<PhotoDeleteOutcome>("delete_photos_to_trash", { paths });
    exitSelectMode();
    await load();
    deleteMsg.value =
      `已处理 ${outcome.deleted} / ${outcome.requested} 张（文件已移入回收站）` +
      (outcome.failed ? `，${outcome.failed} 张失败：${outcome.failed_paths.slice(0, 3).join("、")}` : "");
    if (deleteMsg.value) setTimeout(() => (deleteMsg.value = ""), 5000);
  } catch (e) {
    deleteMsg.value = `处理失败：${String(e)}`;
  } finally {
    confirmState.value = null;
    deleting.value = false;
  }
}

/* ---- 批量导出：选文件夹 → 复制原图（可选生成信息清单）---- */
const exporting = ref(false);
async function doExport() {
  const paths = [...selectedPaths.value];
  if (!paths.length || exporting.value) return;
  try {
    const dir = await open({ directory: true, title: "选择导出目录" });
    if (!dir || typeof dir !== "string") return; // 用户取消
    exporting.value = true;
    const outcome = await albumStore.exportPhotos(paths, dir, true);
    notify.success(
      "导出完成",
      `已导出 ${outcome.copied} 张到 ${dir}` +
        (outcome.skipped ? `（跳过已存在 ${outcome.skipped} 张）` : "") +
        (outcome.failed ? `（${outcome.failed} 张失败：${outcome.failed_paths.slice(0, 3).join("、")}）` : ""),
    );
    exitSelectMode();
  } catch (e) {
    notify.error("导出失败", String(e));
  } finally {
    exporting.value = false;
  }
}

/* ---- 合并到其他相册 ---- */
/** 可作目标的相册（排除当前相册） */
const mergeCandidates = computed(() => albumStore.albums.filter((a) => a.id !== props.albumId));

function openMerge() {
  mergeTargetId.value = null;
  mergeOpen.value = true;
}

async function doMerge() {
  const target = mergeTargetId.value;
  const paths = [...selectedPaths.value];
  if (!target || !paths.length || merging.value) return;
  merging.value = true;
  try {
    const out = await albumStore.movePhotosToAlbum(props.albumId, paths, target);
    notify.success(
      "合并完成",
      `已移动 ${out.moved} / ${out.requested} 张到目标相册` +
        (out.failed ? `（${out.failed} 张失败）` : ""),
    );
    mergeOpen.value = false;
    exitSelectMode();
    await load();
    await albumStore.fetchAlbums();
  } catch (e) {
    notify.error("合并失败", String(e));
  } finally {
    merging.value = false;
  }
}

/* ---- 打分（星标）----
 * openRating / applyRating 已在上面以「打分统计」感知版定义。
 * 此处仅保留 applyRating。 */
async function applyRating() {
  const paths = [...selectedPaths.value];
  if (!paths.length || busyRating.value) return;
  busyRating.value = true;
  try {
    await albumStore.setPhotoRatings(paths, ratingPick.value);
    const next = { ...ratingMap.value };
    for (const p of paths) next[p] = ratingPick.value;
    ratingMap.value = next;
    notify.success("打分完成", `已为 ${paths.length} 张照片设置 ${ratingPick.value} 星`);
    ratingOpen.value = false;
    exitSelectMode();
  } catch (e) {
    notify.error("打分失败", String(e));
  } finally {
    busyRating.value = false;
  }
}

function resetFilter() {
  activeCategory.value = null;
}

/* ---- FEAT-280：多选设置地点（只对无地点的照片生效） ---- */
const locationOpen = ref(false);
const locationInput = ref("");
const savingLocation = ref(false);

function openLocation() {
  locationInput.value = "";
  locationOpen.value = true;
}

async function applyLocation() {
  const paths = [...selectedPaths.value];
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
    exitSelectMode();
    await load();
  } catch (e) {
    notify.error("设置地点失败", String(e));
  } finally {
    savingLocation.value = false;
  }
}
function refresh() {
  resetFilter();
  load();
}

defineExpose({ refresh });

/** FEAT-034-B：根据 focusPath 滚动定位并高亮 1.8s
 *  - wait 一下以确保格子已渲染（visiblePhotos 更新后）
 *  - 多次调用安全：后续以最后一次 focusPath 为准；高亮计时器会重置
 */
function applyFocus(focusPath: string | undefined) {
  if (!focusPath) return;
  const doScroll = () => {
    const root = scrollEl.value ?? document;
    const cell = root.querySelector<HTMLElement>(`[data-path="${CSS.escape(focusPath)}"]`);
    if (!cell) return false;
    cell.scrollIntoView({ behavior: "smooth", block: "center" });
    highlightedPath.value = focusPath;
    window.setTimeout(() => {
      // 避免覆盖后一次高亮
      if (highlightedPath.value === focusPath) highlightedPath.value = null;
    }, 1800);
    return true;
  };
  // 首轮重试：缩略图懒加载，DOM 可能刚挂载；最多重试 10 次 × 200ms（共 2s）。
  let tries = 0;
  const tryApply = () => {
    if (doScroll()) return;
    if (++tries > 10) return;
    window.setTimeout(tryApply, 200);
  };
  nextTick(tryApply);
}

/** FEAT-034-B：监听 focusPath 变化（路由 query 在同一相册内点击不同照片时） */
watch(
  () => props.focusPath,
  (p) => {
    if (p) applyFocus(p);
  },
);

// 筛选变化导致网格重建时，重置观察器与队列（重新渲染后由 registerCell 重新挂观察）；切筛选后回到顶部
watch(visiblePhotos, () => {
  nextTick(() => {
    cellObserver?.disconnect();
    cellObserver = null;
    pendingThumbs.clear();
    scrollEl.value?.scrollTo({ top: 0 });
  });
});

onMounted(() => {
  load().then(() => {
    // FEAT-034-B：首次加载完成后如有 focusPath（路由 query 携带）则滚动定位
    if (props.focusPath) applyFocus(props.focusPath);
  });
  loadPersons();
  // 预取相册列表（供「合并到相册」选择目标）
  albumStore.fetchAlbums().catch(() => {});
  window.addEventListener("keydown", onKey);
});

onBeforeUnmount(() => {
  cellObserver?.disconnect();
  window.removeEventListener("keydown", onKey);
});

/* ---------------- 选模式快捷键 ---------------- */
/**
 * 选模式下提供键盘交互，减少鼠标点按：
 *  - Esc 退出选模式
 *  - Ctrl/Cmd + A 全选/取消全选（仅当前可见区）
 *  - Delete 删除记录（默认「安全」语义，本地文件保留）
 *  输入框/弹窗/按 Enter 键时不拦截（避免误退/误删）。
 */
/* ---------------- 键盘交互 ---------------- */
/**
 * 选模式下提供快捷键：
 *  - Esc：优先关闭打开的弹窗；无弹窗则退出选模式
 *  - Ctrl/Cmd + A：全选/取消全选（仅当前可见区）
 *  - Delete：删除记录（默认「安全」语义，本地文件保留）
 * 输入框中不响应。
 */
function onKey(e: KeyboardEvent) {
  const target = e.target as HTMLElement | null;
  const tag = target?.tagName;
  const editable = tag === "INPUT" || tag === "TEXTAREA" || target?.isContentEditable;
  if (editable) return;

  // 打开的对话框优先处理 Esc：依次关闭评分 → 合并 → 删除确认
  if (e.key === "Escape") {
    if (ratingOpen.value) { e.preventDefault(); ratingOpen.value = false; return; }
    if (mergeOpen.value) { e.preventDefault(); mergeOpen.value = false; return; }
    if (confirmState.value) { e.preventDefault(); confirmState.value = null; return; }
  }

  if (!selectMode.value) return;
  if (mergeOpen.value || ratingOpen.value || confirmState.value) return;

  if (e.key === "Escape") {
    e.preventDefault();
    exitSelectMode();
  } else if ((e.ctrlKey || e.metaKey) && (e.key === "a" || e.key === "A")) {
    e.preventDefault();
    toggleSelectAll();
  } else if (e.key === "Delete" && selectedPaths.value.size > 0) {
    e.preventDefault();
    requestDelete();
  }
}
</script>

<template>
  <section class="photo-grid-panel" :class="{ 'is-flat': flat }">
    <header class="pg-header">
      <h3 class="pg-title">照片浏览</h3>
      <span v-if="!loading" class="pg-count">{{ visiblePhotos.length }} / {{ photos.length }} 张</span>
      <!-- FEAT-095（R1）：缩略图缩放条 -->
      <PhotoZoomBar
        ref="zoomBarRef"
        v-model="cellSize"
        :disabled="!photos.length"
        @reset="resetCell"
      />
      <button
        v-if="photos.length"
        class="btn pg-action pg-action-select"
        :class="{ 'pg-selecting': selectMode }"
        @click="toggleSelectMode"
      >
        {{ selectMode ? "退出选择" : "选择" }}
      </button>
      <button
        v-if="photos.length && !selectMode"
        class="btn pg-action pg-action-refresh"
        title="重新加载"
        @click="refresh"
      >刷新</button>
    </header>

    <!-- 多选模式操作条 -->
    <div v-if="selectMode" class="pg-select-bar">
      <!-- FEAT-096：全选复选框（三态：空圈 / 横杠 / 打勾；全选后再点即取消） -->
      <SelectAllCheckbox
        :selected-count="selectedPaths.size"
        :total-count="visiblePhotos.length"
        @toggle="toggleSelectAll"
      />
      <span class="pg-selected-count">已选 {{ selectedPaths.size }} 张</span>
      <span class="pg-select-tip">
        点击照片勾选 · <kbd>Esc</kbd> 退出 · <kbd>Ctrl+A</kbd> 全选 · <kbd>Delete</kbd> 删记录
      </span>
      <div class="pg-select-actions">
        <button class="btn" :disabled="!selectedPaths.size || merging" @click="openMerge">合并到相册…</button>
        <button class="btn" :disabled="!selectedPaths.size || busyRating" @click="openRating">打分…</button>
        <button
          class="btn"
          :disabled="!selectedPaths.size || savingLocation"
          :title="selectedPaths.size ? `为选中的 ${selectedPaths.size} 张照片设置地点（只对无地点的生效）` : '请先勾选照片'"
          @click="openLocation"
        >📍 设置地点…</button>
        <button class="btn" :disabled="!selectedPaths.size || exporting" @click="doExport">导出选中…</button>
        <!-- FEAT-239：复制地址清单（与三个画廊的「📋 复制地址」同一套措辞与实现） -->
        <button
          class="btn"
          :disabled="!selectedPaths.size"
          :title="selectedPaths.size ? `复制这 ${selectedPaths.size} 张的照片地址到剪贴板` : '请先勾选照片'"
          @click="photoExport.copyPaths([...selectedPaths])"
        >📋 复制地址</button>
        <!-- FEAT-187：选中照片一起送进创意工坊（与单张入口同一份编排） -->
        <button
          class="btn"
          :disabled="!selectedPaths.size"
          :title="selectedPaths.size ? `把选中的 ${selectedPaths.size} 张送到创意工坊` : '请先勾选照片'"
          @click="photoActions.openInWorkshop([...selectedPaths])"
        >🧰 创意工坊（{{ selectedPaths.size }}）</button>
        <!-- FEAT-095：归档 / 隐藏（批量，针对照片） -->
        <button
          class="btn"
          :disabled="!selectedPaths.size || photoActions.busy.value"
          @click="onBatchMark('archived')"
        >📦 {{ albumMarkState === 'archived' ? '取消归档' : '归档' }}</button>
        <button
          class="btn"
          :disabled="!selectedPaths.size || photoActions.busy.value"
          @click="onBatchMark('hidden')"
        >🔒 {{ albumMarkState === 'hidden' ? '取消隐藏' : '隐藏' }}</button>
        <button class="btn btn-danger-pg" :disabled="!selectedPaths.size || deleting" @click="requestDelete()">删除…</button>
      </div>
    </div>
    <div v-if="deleteMsg" class="pg-delete-msg">{{ deleteMsg }}</div>

    <!-- 扫描提示（未扫描时提示可叠加标签） -->
    <div v-if="!loading && photos.length && !hasAnyMeta()" class="pg-hint">
      <p>💡 照片已可浏览。运行「综合扫描」（EXIF/影调/AI）后，网格将叠加分类与人物标签，并支持智能筛选。</p>
    </div>

    <!-- FEAT-194：媒体类型分栏（全部 / 图片 / 动图 / 视频）。
         与下面的「分类」是两个正交维度：媒体类型看扩展名，分类看 AI 扫描结果。
         只有一种媒体时整条不显示（没有可切换的东西）。 -->
    <div v-if="!loading && mediaTabs.length > 1" class="pg-filters pg-media-filters">
      <div class="pg-filter-row">
        <span class="pg-filter-label">类型</span>
        <button
          v-for="t in mediaTabs"
          :key="t.key"
          class="chip"
          :class="{ active: activeMedia === t.key }"
          @click="activeMedia = t.key"
        >{{ t.label }} <span class="pg-chip-n">{{ t.count }}</span></button>
      </div>
    </div>

    <!-- 筛选条：仅大类 chips -->
    <div v-if="hasAnyMeta()" class="pg-filters">
      <div class="pg-filter-row">
        <span class="pg-filter-label">分类</span>
        <button
          class="chip"
          :class="{ active: activeCategory === null }"
          @click="activeCategory = null"
        >全部</button>
        <button
          v-for="c in categoryOptions"
          :key="c"
          class="chip"
          :class="{ active: activeCategory === c }"
          @click="activeCategory = activeCategory === c ? null : c"
        >{{ categoryOptionLabels[c] }}</button>
      </div>
    </div>

    <!-- P0 骨架屏：加载中显示占位格子，避免 CLS 布局抖动 -->
    <div v-if="loading" class="pg-skeleton">
      <div v-for="i in 12" :key="i" class="pg-skeleton-cell">
        <div class="pg-skeleton-shimmer"></div>
      </div>
    </div>

    <!-- 加载失败 -->
    <div v-else-if="loadError" class="pg-error">加载失败：{{ loadError }}</div>

    <!-- 空相册 -->
    <div v-else-if="!photos.length" class="pg-empty">
      <p>该相册内暂无图片。</p>
    </div>

    <!-- 筛选后无结果 -->
    <div v-else-if="!visiblePhotos.length" class="pg-empty">
      <p>当前筛选条件下没有匹配的照片。</p>
      <button class="btn btn-primary" @click="resetFilter">清除筛选</button>
    </div>

    <!-- 照片子框：照片多时只在框内滚动，整页不动；右下角提供回到顶部 -->
    <div v-else class="pg-scroll" ref="scrollEl" @scroll.passive="onScroll">
      <!-- FEAT-095：格子尺寸由缩放条驱动；兜底值写在 .pg-grid 的 CSS 里 -->
      <div
        class="pg-grid"
        :style="{ gridTemplateColumns: `repeat(auto-fill, minmax(${cellSize}px, 1fr))` }"
        @wheel="onGridWheel"
      >
      <figure
        v-for="(ph, i) in visiblePhotos"
        :key="ph.path"
        class="pg-cell"
        :class="{ 'pg-cell-selected': selectMode && isSelected(ph.path), 'pg-cell-focus': highlightedPath === ph.path }"
        :title="ph.path"
        :data-path="ph.path"
        :ref="(el) => registerCell(el, ph.path)"
        @click="openLightbox(i)"
        @contextmenu.prevent="openPhotoContextMenu($event, ph.path, i)"
      >
        <!-- 多选勾选框（仅选择模式显示） -->
        <span v-if="selectMode" class="pg-check" :class="{ on: isSelected(ph.path) }">
          {{ isSelected(ph.path) ? "✓" : "" }}
        </span>
        <div class="pg-thumb-wrap">
          <img
            v-if="thumbMap[ph.path]"
            :src="fileUrl(thumbMap[ph.path])"
            loading="lazy"
            decoding="async"
            alt=""
            class="pg-thumb-img"
          />
          <!-- P0 固定宽高比：骨架屏保证格子尺寸稳定，图片加载后无缝过渡 -->
          <div v-else class="pg-thumb-placeholder">
            <div class="pg-thumb-shimmer"></div>
          </div>
          <!-- FEAT-194：视频 / 动图角标。视频封面是后端抽的首帧，
               点击不在此处播放（走系统播放器），所以角标只表达「这不是一张静态图」。 -->
          <span
            v-if="isVideo(ph.path)"
            class="pg-media-badge pg-media-video"
            title="视频（点击用系统播放器打开）"
          >▶ 视频</span>
          <span
            v-else-if="isAnimated(ph.path)"
            class="pg-media-badge pg-media-anim"
            title="动图"
          >GIF</span>
        </div>
        <!-- 打分星标（>0 才显示，左上角） -->
        <span v-if="ratingMap[ph.path] > 0" class="pg-rating" :title="`打分 ${ratingMap[ph.path]} 星`">{{ "★".repeat(ratingMap[ph.path]) }}</span>
        <!-- FEAT-095：归档 / 隐藏角标（右上角） -->
        <span
          v-if="photoActions.markStateOf(ph.path)"
          class="pg-mark"
          :title="photoActions.markStateOf(ph.path) === 'archived' ? '已归档' : '已隐藏'"
        >{{ photoActions.markStateOf(ph.path) === 'archived' ? '📦' : '🔒' }}</span>
        <figcaption v-if="ph.meta?.category" class="pg-badge" :title="ph.meta.category">{{ categoryLabel(ph.meta.category) }}</figcaption>
        <!-- 人物角标：头像小框 + 自定义命名（最多 3 人，超出 +N） -->
        <div v-if="(ph.meta?.person_ids ?? []).length" class="pg-person">
          <span v-for="pid in ph.meta!.person_ids.slice(0, MAX_BADGE_PERSONS)" :key="pid" class="pg-person-chip" :title="`${personName(pid)}（${pid}）`">
            <img v-if="avatarMap[pid]" :src="avatarMap[pid]" class="pg-person-avatar" alt="" />
            <span v-else class="pg-person-avatar pg-person-fallback">{{ personName(pid).slice(0, 1) }}</span>
            <span class="pg-person-name">{{ personName(pid) }}</span>
          </span>
          <span v-if="ph.meta!.person_ids.length > MAX_BADGE_PERSONS" class="pg-person-more">+{{ ph.meta!.person_ids.length - MAX_BADGE_PERSONS }}</span>
        </div>
      </figure>
    </div>

    <!-- 缩略图生成进度（后台异步，不阻塞滚动） -->
      <div v-if="thumbsLoading" class="pg-thumbs-loading">正在生成可视区域缩略图…</div>

      <!-- 回到顶部箭头 -->
      <transition name="pg-top">
        <button v-if="showTopBtn" class="pg-top-btn" title="回到顶部" @click="backToTop">↑</button>
      </transition>
    </div>

    <!-- 大图查看器：点击照片打开（FEAT-095：启用删除 / 归档 / 隐藏按钮） -->
    <PhotoLightbox
      v-if="lightboxOpen"
      :photos="lightboxPhotos"
      :index="lightboxIndex"
      :persons="personsMap"
      deletable
      markable
      :archived="albumMarkState === 'archived'"
      :hidden="albumMarkState === 'hidden'"
      @close="closeLightbox"
      @delete="onLightboxDelete"
      @archive="(p, m) => onLightboxMark('archived', p, m)"
      @hide="(p, m) => onLightboxMark('hidden', p, m)"
    />

    <!-- P1 右键上下文菜单 -->
    <ContextMenu
      v-if="ctxMenu"
      :items="ctxMenu.entries"
      :x="ctxMenu.x"
      :y="ctxMenu.y"
      @close="closeCtxMenu"
    />

    <!-- FEAT-095：删除二次确认（相册记录删除 / 本地删除移入回收站） -->
    <PhotoDeleteDialog
      :paths="confirmState?.paths ?? null"
      :in-virtual-album="albumMarkState !== null"
      :busy="deleting"
      @pick="pickDeleteMode"
      @cancel="confirmState = null"
    />

    <!-- 合并到其他相册：选择目标 -->
    <Teleport to="body">
      <div v-if="mergeOpen" class="pg-mask" @click.self="mergeOpen = false">
        <div class="pg-dialog">
          <h4>合并 {{ selectedPaths.size }} 张照片到…</h4>
          <p class="pg-dialog-tip">选择目标相册后，照片将物理移入该相册文件夹，并同步内容/打分记录。</p>
          <div class="pg-target-list">
            <button
              v-for="a in mergeCandidates"
              :key="a.id"
              class="pg-target-item"
              :class="{ active: mergeTargetId === a.id }"
              @click="mergeTargetId = a.id"
            >
              <span class="pg-target-name">{{ a.name }}</span>
              <span class="pg-target-meta">{{ a.photo_count }} 张·{{ a.path }}</span>
            </button>
            <p v-if="!mergeCandidates.length" class="pg-dialog-empty">暂无其他相册可合并。</p>
          </div>
          <div class="pg-dialog-actions">
            <button class="btn" @click="mergeOpen = false">取消</button>
            <button class="btn btn-primary" :disabled="!mergeTargetId || merging" @click="doMerge">
              {{ merging ? "合并中…" : "确认合并" }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 打分：星标选择 -->
    <Teleport to="body">
      <div v-if="ratingOpen" class="pg-mask" @click.self="ratingOpen = false">
        <div class="pg-dialog">
          <h4>为 {{ selectedPaths.size }} 张照片打分</h4>
          <!-- 已打分数提示：避免用户不知会覆盖原分 -->
          <p v-if="ratingStats.hasRated" class="pg-rating-warn">
            其中 {{ ratingStats.count }} 张已打过 <b>{{ ratingStats.min }}–{{ ratingStats.max }} 星</b>
            （平均 {{ ratingStats.avg.toFixed(1) }}），本次评分将<strong>覆盖</strong>原有分数。
          </p>
          <p v-else class="pg-rating-hint">
            选中照片均未打分（平均取整默认 {{ ratingPick }} 星）。
          </p>
          <div class="pg-rating-picker">
            <button
              v-for="s in 5"
              :key="s"
              class="pg-star"
              :class="{ on: s <= ratingPick }"
              @click="ratingPick = s"
            >★</button>
            <span class="pg-rating-value">{{ ratingPick }} 星</span>
          </div>
          <div class="pg-dialog-actions">
            <button class="btn" @click="ratingOpen = false">取消</button>
            <button class="btn btn-primary" :disabled="busyRating" @click="applyRating">
              {{ busyRating ? "保存中…" : "确定打分" }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
    <!-- FEAT-280：多选设置地点（只对无地点的照片生效） -->
    <Teleport to="body">
      <div v-if="locationOpen" class="pg-mask" @click.self="locationOpen = false">
        <div class="pg-dialog">
          <h4>为选中的 {{ selectedPaths.size }} 张照片设置地点</h4>
          <p class="pg-dialog-tip">
            模板：<b>四川省\成都市</b>（保存后统一为「四川省 · 成都市」）；
            <strong>只对当前无地点的照片生效</strong>，已有地点的照片会跳过。
          </p>
          <input
            v-model="locationInput"
            class="pg-loc-input"
            placeholder="模板：四川省\成都市"
            maxlength="60"
            aria-label="批量设置地点"
            @keydown.enter.prevent="applyLocation"
          />
          <div class="pg-dialog-actions">
            <button class="btn" @click="locationOpen = false">取消</button>
            <button class="btn btn-primary" :disabled="savingLocation" @click="applyLocation">
              {{ savingLocation ? "保存中…" : "确定设置" }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </section>
</template>

<style scoped>
.photo-grid-panel {
  margin-top: 24px;
  position: relative;
}

/* FEAT-280：多选批量设置地点的输入框（与评分 / 合并弹窗同一套弹窗语言） */
.pg-loc-input {
  width: 100%;
  box-sizing: border-box;
  margin-top: 12px;
  padding: 8px 10px;
  border: 1px solid var(--line-strong, #eceef2);
  border-radius: 8px;
  font-size: 13px;
  background: var(--surface-solid, #fff);
  color: inherit;
}
.pg-loc-input:focus {
  outline: none;
  border-color: var(--color-primary);
}

/* FEAT-243：作为左栏工作窗的内容时，外距由父级负责 */
.photo-grid-panel.is-flat {
  margin-top: 0;
}

/* 子框内滚动：高度自适应视口，照片多时整页不再被拖长 */
.pg-scroll {
  position: relative;
  max-height: calc(100vh - 300px);
  min-height: 240px;
  overflow-y: auto;
  border: 1px solid var(--line-strong, #eceef2);
  border-radius: 10px;
  padding: 12px;
  background: var(--surface-solid, #fafbfc);
  scrollbar-width: thin;
}

.pg-top-btn {
  position: sticky;
  bottom: 16px;
  left: calc(100% - 48px);
  display: block;
  width: 38px;
  height: 38px;
  margin-left: auto;
  border: none;
  border-radius: 50%;
  background: var(--color-primary);
  color: var(--color-on-primary);
  font-size: 17px;
  cursor: pointer;
  box-shadow: 0 4px 14px color-mix(in srgb, var(--color-primary) 45%, transparent);
  transition: transform var(--dur-2), background var(--dur-2);
}
.pg-top-btn:hover {
  background: var(--color-primary-hover);
  transform: translateY(-2px);
}

.pg-top-enter-active,
.pg-top-leave-active {
  transition: opacity var(--dur-2) ease;
}
.pg-top-enter-from,
.pg-top-leave-to {
  opacity: 0;
}

.pg-header {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}

.pg-title {
  font-size: 16px;
  margin: 0;
  font-weight: 600;
}

.pg-count {
  color: #667085;
  font-size: 13px;
}

/* FEAT-C：选择/刷新按钮加重边框 + 高亮背景，让两个动作按钮一眼可见 */
.pg-action {
  margin-left: auto;
  padding: 6px 16px;
  font-size: 13px;
  font-weight: 600;
  border-radius: 8px;
  border: 1.5px solid var(--color-primary);
  background: #f0f5ff;
  color: var(--color-primary-hover);
  box-shadow: 0 1px 3px color-mix(in srgb, var(--color-primary) 18%, transparent);
  transition: background var(--dur-2), transform var(--dur-1), box-shadow var(--dur-2), border-color var(--dur-2);
}
.pg-action:hover:not(:disabled) {
  background: #e0ebff;
  border-color: var(--color-primary-hover);
  color: #1f4caa;
  transform: translateY(-1px);
  box-shadow: 0 2px 6px color-mix(in srgb, var(--color-primary) 28%, transparent);
}
.pg-action:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
/* 同一个类多实例时仅靠 margin-left:auto 可能会重叠，用 :not(:first-of-type) 给后续按钮加点左间距 */
.pg-action + .pg-action {
  margin-left: 8px;
}
/* 选择按钮与刷新按钮轻微区分：选择多一个微微高亮的虚线轮廓 */
.pg-action-select {
  border-style: solid;
}
.pg-action-refresh {
  border-style: dashed;
  background: #fafbff;
  color: var(--color-primary-ink);
}

.pg-hint {
  background: #f5f7ff;
  border: 1px solid #dbe3ff;
  color: var(--color-primary-ink);
  border-radius: 8px;
  padding: 10px 14px;
  font-size: 13px;
  margin-bottom: 12px;
}
.pg-hint p { margin: 0; }

.pg-filters {
  margin-bottom: 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.pg-filter-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.pg-filter-label {
  font-size: 13px;
  color: #667085;
  margin-right: 2px;
}

.chip {
  border: 1px solid var(--color-border, #e6e8ee);
  /* 同 BUG-2026-1119-001：写死 #fff 时，深色预设下 chip 上的继承文字变白 → 白字白底 */
  background: var(--popup-bg, #ffffff);
  color: var(--popup-fg, #1f2733);
  border-radius: 999px;
  padding: 3px 12px;
  font-size: 12px;
  cursor: pointer;
  transition: all var(--dur-2);
}
.chip:hover { border-color: var(--color-primary); color: var(--color-primary-text); }
.chip.active { background: var(--color-primary); border-color: var(--color-primary); color: var(--color-on-primary); }

.pg-loading, .pg-error, .pg-empty {
  text-align: center;
  padding: 40px 20px;
  color: #667085;
}
.pg-error { color: var(--color-danger); }

.pg-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 12px;
}

.pg-cell {
  position: relative;
  margin: 0;
  border-radius: 8px;
  overflow: hidden;
  cursor: pointer;
  background: #f2f4f7;
  border: 1px solid #eceef2;
  transition: transform var(--dur-1), box-shadow var(--dur-1);
}
.pg-cell:hover {
  transform: translateY(-2px);
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.12);
}

.pg-thumb-wrap {
  aspect-ratio: 1 / 1;
  overflow: hidden;
  background: #f2f4f7;
  /* FEAT-194：媒体角标用绝对定位贴在角上，wrap 必须是定位上下文 */
  position: relative;
}

/* FEAT-194：视频 / 动图角标（左下角，避开右上的归档角标与左上的打分星标） */
.pg-media-badge {
  position: absolute;
  left: 6px;
  bottom: 6px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  line-height: 18px;
  font-weight: 600;
  color: #fff;
  /* 封面是任意画面：恒定深色底 + 轻微阴影，保证在任何底图上都读得清 */
  background: rgba(0, 0, 0, 0.62);
  backdrop-filter: blur(2px);
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.3);
  pointer-events: none;
}
.pg-media-video {
  /* 视频用强调色区分「点了会调起播放器」 */
  background: rgba(28, 96, 190, 0.82);
}
.pg-chip-n {
  margin-left: 4px;
  opacity: 0.66;
  font-variant-numeric: tabular-nums;
}
.pg-thumb-wrap img,
.pg-thumb-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
/* P0 固定宽高比骨架屏：保证格子尺寸在图片加载前已确定，消除 CLS */
.pg-thumb-placeholder {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
}
.pg-thumb-shimmer {
  width: 100%;
  height: 100%;
  background: linear-gradient(
    90deg,
    #eef1f5 0%,
    #f5f7fb 50%,
    #eef1f5 100%
  );
  background-size: 200% 100%;
  animation: shimmer 1.4s ease-in-out infinite;
}
@keyframes shimmer {
  0% { background-position: 200% 0; }
  100% { background-position: -200% 0; }
}

/* P0 骨架屏格子（加载中占位） */
.pg-skeleton {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 12px;
}
.pg-skeleton-cell {
  aspect-ratio: 1 / 1;
  border-radius: 8px;
  overflow: hidden;
  background: #f2f4f7;
}
.pg-skeleton-shimmer {
  width: 100%;
  height: 100%;
  background: linear-gradient(
    90deg,
    #e8ecf0 0%,
    #f4f6f9 50%,
    #e8ecf0 100%
  );
  background-size: 200% 100%;
  animation: shimmer 1.6s ease-in-out infinite;
}

/* 加载中旧占位文字（已由骨架屏替代） */
.pg-loading {
  display: none;
}

.pg-badge {
  position: absolute;
  left: 6px;
  bottom: 6px;
  background: rgba(0, 0, 0, 0.6);
  color: #fff;
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  backdrop-filter: blur(2px);
}

.pg-person {
  position: absolute;
  right: 6px;
  bottom: 6px;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 3px;
  max-width: calc(100% - 12px);
}

.pg-person-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 100%;
  background: rgba(0, 0, 0, 0.6);
  border-radius: 999px;
  padding: 2px 8px 2px 3px;
  backdrop-filter: blur(2px);
}

.pg-person-avatar {
  width: 18px;
  height: 18px;
  border-radius: 50%;
  object-fit: cover;
  flex-shrink: 0;
  display: block;
}

.pg-person-fallback {
  background: var(--color-primary);
  color: var(--color-on-primary);
  font-size: 11px;
  line-height: 18px;
  text-align: center;
}

.pg-person-name {
  color: #fff;
  font-size: 11px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 90px;
}

.pg-person-more {
  background: rgba(0, 0, 0, 0.6);
  color: #fff;
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  backdrop-filter: blur(2px);
}

.pg-thumbs-loading {
  text-align: center;
  color: #667085;
  font-size: 12px;
  padding: 10px 0 4px;
}

/* ---- 多选删除 ---- */
.pg-action.pg-selecting {
  background: var(--color-primary);
  border-color: var(--color-primary);
  color: var(--color-on-primary);
  border-style: solid;
  box-shadow: 0 2px 8px color-mix(in srgb, var(--color-primary) 35%, transparent);
}

.pg-select-bar {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  /* 深色世界里的浅底会与继承来的浅色文字撞车（既有可读性问题，FEAT-094 顺手修） */
  background: color-mix(in srgb, var(--color-primary) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--color-primary) 32%, transparent);
  border-radius: 8px;
  padding: 8px 12px;
  margin-bottom: 10px;
  font-size: 13px;
  position: sticky;
  top: 0;
  z-index: 5;
  backdrop-filter: blur(8px);
  box-shadow: 0 2px 10px color-mix(in srgb, var(--color-primary) 8%, transparent);
}
.pg-select-all {
  display: flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  user-select: none;
}
.pg-selected-count {
  font-weight: 600;
  color: var(--color-primary-text);
}
.pg-select-tip {
  color: #5f6b7a;
  font-size: 12px;
}
.pg-select-tip kbd {
  display: inline-block;
  min-width: 22px;
  padding: 1px 6px;
  margin: 0 1px;
  font-size: 11px;
  font-family: inherit;
  line-height: 1.4;
  color: #4a5568;
  background: rgba(127, 127, 127, 0.12);
  border: 1px solid rgba(127, 127, 127, 0.3);
  border-radius: 4px;
  vertical-align: 1px;
}
.pg-select-actions {
  margin-left: auto;
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}
.btn-danger-pg {
  background: var(--color-danger);
  border-color: var(--color-danger);
  color: #fff;
}
.btn-danger-pg:hover { background: #d03a3f; }
.btn-danger-pg:disabled,
.btn:disabled { opacity: 0.5; cursor: not-allowed; }

.pg-delete-msg {
  background: #fff8e6;
  border: 1px solid #ffe1a8;
  color: #8a6100;
  border-radius: 8px;
  padding: 8px 12px;
  font-size: 13px;
  margin-bottom: 10px;
}

.pg-cell-selected {
  outline: 3px solid var(--color-primary);
  outline-offset: -3px;
}

/* FEAT-034-B：来自外部跳转的高亮（外部路由 query.focus） */
.pg-cell-focus {
  outline: 3px solid #ff9f1a;
  outline-offset: -3px;
  box-shadow: 0 0 0 6px rgba(255, 159, 26, 0.18);
  transition: box-shadow var(--dur-3) ease-out;
}
.pg-check {
  position: absolute;
  left: 6px;
  top: 6px;
  z-index: 2;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  border: 2px solid #fff;
  background: rgba(0, 0, 0, 0.35);
  color: #fff;
  font-size: 13px;
  line-height: 18px;
  text-align: center;
  pointer-events: none;
}
.pg-check.on {
  background: var(--color-primary);
  border-color: #fff;
}

/* 打分星标（左上方覆盖） */
.pg-rating {
  position: absolute;
  left: 6px;
  top: 6px;
  z-index: 2;
  background: rgba(0, 0, 0, 0.55);
  color: #ffd43b;
  font-size: 12px;
  line-height: 1;
  padding: 3px 7px;
  border-radius: 999px;
  backdrop-filter: blur(2px);
  letter-spacing: 1px;
  pointer-events: none;
}

/* 弹窗遮罩与对话框（合并/打分） */
.pg-mask {
  position: fixed;
  inset: 0;
  z-index: 1200;
  background: rgba(0, 0, 0, 0.45);
  display: flex;
  align-items: center;
  justify-content: center;
}
.pg-dialog {
  /* BUG-2026-1119-001：原为写死 `#fff`，而标题/正文继承 body 的 --color-text
     （深色档 #f5f7ff）—— 深色预设下就是「白字白底」。改用 --popup-* 这对
     **不透明**的底/字令牌（由 theme store 按玻璃等效底色双档下发）。 */
  background: var(--popup-bg, #ffffff);
  color: var(--popup-fg, #1f2733);
  border-radius: 14px;
  padding: 18px 20px;
  width: min(460px, 92vw);
  max-height: 78vh;
  display: flex;
  flex-direction: column;
}
.pg-dialog h4 { margin: 0 0 6px; }
.pg-dialog-tip { font-size: 12px; color: var(--color-text-2, #475569); margin: 0 0 12px; }
.pg-dialog-empty { text-align: center; opacity: 0.6; font-size: 13px; padding: 20px 0; }
.pg-target-list { overflow-y: auto; display: flex; flex-direction: column; gap: 8px; }
.pg-target-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  background: transparent;
  box-shadow: inset 0 0 0 1px rgba(128, 138, 158, 0.4);
  border-radius: 10px;
  padding: 8px 12px;
  cursor: pointer;
  text-align: left;
  transition: all var(--dur-2);
}
.pg-target-item:hover { border-color: var(--color-primary); }
.pg-target-item.active { border-color: var(--color-primary); background: color-mix(in srgb, var(--color-primary) 8%, transparent); }
.pg-target-name { font-weight: 600; font-size: 14px; }
.pg-target-meta { font-size: 12px; opacity: 0.6; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pg-dialog-actions { margin-top: 14px; display: flex; justify-content: flex-end; gap: 8px; }

/* 打分星标选择 */
.pg-rating-picker { display: flex; align-items: center; gap: 4px; padding: 6px 0 2px; }
.pg-star {
  background: transparent;
  border: none;
  font-size: 30px;
  color: #d3d7df;
  cursor: pointer;
  transition: color var(--dur-1), transform var(--dur-1);
}
.pg-star.on { color: #ffd43b; }
.pg-star:hover { transform: scale(1.12); }

/* FEAT-095：归档 / 隐藏角标（与左上的评分星标对称，避免互相遮挡） */
.pg-mark {
  position: absolute;
  right: 6px;
  top: 6px;
  z-index: 2;
  background: rgba(0, 0, 0, 0.55);
  font-size: 12px;
  line-height: 1;
  padding: 3px 6px;
  border-radius: 999px;
}
.pg-rating-value { margin-left: 10px; font-size: 14px; color: var(--color-primary-text); font-weight: 600; }
.pg-rating-warn,
.pg-rating-hint {
  margin: 0 0 10px;
  font-size: 12.5px;
  line-height: 1.5;
  padding: 6px 10px;
  border-radius: 8px;
}
.pg-rating-warn {
  background: #fff8e6;
  border: 1px solid #ffe2a0;
  color: #6a4f00;
}
.pg-rating-warn strong { color: #d95a00; }
.pg-rating-hint {
  background: #eef3ff;
  border: 1px solid #dbe3ff;
  color: #3a4a6a;
}

</style>
