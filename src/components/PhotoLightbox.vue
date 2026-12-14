<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { useRouter } from "vue-router";
import type { AlbumContentRow } from "../types/content";
import type { PhotoInfo } from "../types/photo";
import { useAlbumStore } from "../stores/album";
import { useContentStore } from "../stores/content";
import { useNotify } from "../composables/useNotify";
import { usePhotoActions } from "../composables/usePhotoActions";
import { useResizableDialog } from "../composables/useResizableDialog";
import { useImageZoom } from "../composables/useImageZoom";
import { categoryLabel } from "../utils/categoryLabel";
import { resolvePhotoSrc } from "../utils/photoSrc";

/**
 * 大图查看器（Lightbox）
 *
 * - 全屏遮罩展示当前照片原图
 * - 上一张/下一张（左右方向键）、关闭（ESC）
 * - 底部元数据面板：文件名、AI 分类/人物/置信度、EXIF、影调
 * - 工具栏：评分 / 标签 / 工具（送创意工坊）/ （可选）删除 / 在相册中查看（组件内直接路由跳转）
 *
 * FEAT-D：自动扫描复用
 *   若当前照片在 photo_content_scan 中尚无记录，watch photo 变化时静默调
 *   ensure_photo_scanned 命令触发单张扫描并落库；扫描完成后 meta 实时刷新。
 *   已有记录时直接使用（零 IO）。
 */

interface LightboxPhoto {
  path: string;
  meta?: AlbumContentRow;
  /** FEAT-D：原图所属相册 ID（用于 ensure_photo_scanned）；非相册上下文（如 Memories 跨相册）传 null */
  albumId?: number | null;
}

const props = defineProps<{
  photos: LightboxPhoto[];
  index: number;
  /** 人物编号 → 自定义命名（无扫描/未命名时回退编号） */
  persons?: Record<string, string>;
  /** FEAT-050：是否启用删除按钮（默认 false，不影响既有调用方；删除事件交由父视图处理） */
  deletable?: boolean;
  /** FEAT-095：是否启用归档 / 隐藏按钮（默认 false，父视图需处理对应事件） */
  markable?: boolean;
  /** FEAT-095：当前照片是否已归档（菜单文案在「归档 / 取消归档」间切换） */
  archived?: boolean;
  /** FEAT-095：当前照片是否已隐藏 */
  hidden?: boolean;
  /**
   * FEAT-250：极简看图模式（资源管理器右键拉起的原图小窗）
   *
   * 只留「看图」本身：缩放/平移、上一张/下一张、Esc 关闭。**刻意去掉**信息栏、
   * 评分/标签/工坊/归档/隐藏/删除、8 向拖边缩放与标题栏拖动。
   *
   * 不只是「隐藏按钮」—— 那些能力背后的调用链在小窗里根本没有立足点：
   * `usePhotoActions` 要 router（小窗没装 router）、`backfill_photo_exif` 与
   * `ensure_photo_scanned` 要登录会话与数据库（小窗刻意不打开库）。留着按钮就是
   * 留一堆点了报错的入口，所以从根上不接这些逻辑。
   */
  minimal?: boolean;
}>();

const emit = defineEmits<{
  (e: "close"): void;
  (e: "delete", path: string): void;
  /** FEAT-095：请求归档（marked=true）/ 取消归档（false） */
  (e: "archive", path: string, marked: boolean): void;
  /** FEAT-095：请求隐藏（marked=true）/ 取消隐藏（false） */
  (e: "hide", path: string, marked: boolean): void;
  // FEAT-260：「在相册中查看」不再 emit openAlbum 由父视图接路由 —— 12 处调用方里只有
  // 3 处绑过该事件，其余点击无反应（bug 本体）。改为组件内直接 router.push，一处修好处处生效。
}>();

const current = ref(props.index);
const imgLoading = ref(true);
/**
 * FEAT-095（R2）：信息栏是否折叠
 *
 * 改为右侧并列栏后信息不再遮挡照片，但小屏 / 看图为主时仍会挤占图片宽度，
 * 故保留折叠能力（点标题右侧箭头）。默认展开 —— 需求明确要求信息页要有拍摄时间与地点。
 */
const metaCollapsed = ref(false);
/** FEAT-250：极简模式（原图小窗）。见 props.minimal 的注释 */
const minimal = computed(() => props.minimal === true);
/**
 * FEAT-064 / FEAT-150 / FEAT-187：工具按钮送创意工坊（编排集中在 usePhotoActions）
 *
 * FEAT-250：小窗**不接**这套编排 —— `usePhotoActions` 内部要 router（小窗刻意没装
 * router，免得被登录守卫接管），留着就是一个点了必炸的入口。非小窗行为完全不变。
 */
const photoActions = minimal.value ? null : usePhotoActions();

/* ---- 缩放/平移（原图查看，FEAT-181 起与工作台共用 useImageZoom）---- */
const overlayEl = ref<HTMLElement | null>(null);
const {
  scale,
  dragging,
  transform,
  resetView,
  onWheel,
  onDragStart,
  onDragMove,
  onDragEnd,
  toggleZoom,
} = useImageZoom({ min: 0.2, max: 8, requireCtrl: true, toggleTarget: 2.5 });

const photo = computed<LightboxPhoto>(() => props.photos[current.value]);

/* ---------------- FEAT-142：HEIC 大图（WebView2 不支持 HEIC） ----------------
 * 非 HEIC 直接指向原文件（零开销）；HEIC 走 `ensure_photo_preview`
 * 后端渲染一张缓存 JPEG 再显示。失败时把原因说清楚 —— 用户看到的不该是白板。 */
const imgSrc = ref("");
const imgError = ref("");

async function loadDisplayable(p: string) {
  imgLoading.value = true;
  imgError.value = "";
  imgSrc.value = "";
  try {
    imgSrc.value = await resolvePhotoSrc(p);
  } catch (e) {
    imgError.value = String(e);
    imgLoading.value = false;
  }
}

watch(
  () => photo.value?.path,
  (p) => {
    if (!p) return;
    void loadDisplayable(p);
  },
  { immediate: true },
);

function prev() {
  if (props.photos.length <= 1) return;
  current.value = (current.value - 1 + props.photos.length) % props.photos.length;
  imgLoading.value = true;
  resetView();
}

function next() {
  if (props.photos.length <= 1) return;
  current.value = (current.value + 1) % props.photos.length;
  imgLoading.value = true;
  resetView();
}

function onKey(e: KeyboardEvent) {
  // 输入框获焦时（如标签输入）仅响应 Esc 退出编辑，避免数字/方向键误触
  const tag = (e.target as HTMLElement | null)?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA") {
    if (e.key === "Escape") {
      (e.target as HTMLElement).blur();
    }
    return;
  }
  if (e.key === "Escape") {
    e.preventDefault(); // 避免全局 ESC 处理同时触发 router.back
    emit("close");
  }
  else if (e.key === "F11") {
    // FEAT-096（R4a）：F11 全屏 / 还原（preventDefault 拦掉浏览器自身全屏，避免全屏后丢失窗口边框）
    e.preventDefault();
    // FEAT-250：小窗的尺寸由系统窗口决定（原生标题栏 + 拖边），没有内嵌"伪窗口"可全屏
    if (!minimal.value) rs.toggleFullscreen();
  }
  else if (e.key >= "1" && e.key <= "5") {
    // FEAT-050：数字键 1-5 快捷打星（小窗不写数据库，见 minimal 说明）
    if (!minimal.value) void setRating(Number(e.key));
  }
  else if (e.key === "ArrowLeft") prev();
  else if (e.key === "ArrowRight") next();
}

/* ---- 触屏：左右滑动切换上一张/下一张（缩放状态下滑动留给平移，不切图）---- */
let touchStartX = 0;
let touchStartY = 0;
let touchStartTime = 0;
function onTouchStart(e: TouchEvent) {
  const t = e.touches[0];
  touchStartX = t.clientX;
  touchStartY = t.clientY;
  touchStartTime = Date.now();
}
function onTouchEnd(e: TouchEvent) {
  const t = e.changedTouches[0];
  const dx = t.clientX - touchStartX;
  const dy = t.clientY - touchStartY;
  const dt = Date.now() - touchStartTime;
  if (scale.value !== 1 || Math.abs(dx) < 60 || Math.abs(dy) > 80 || dt > 500) return;
  if (dx > 0) prev();
  else next();
}

onMounted(() => {
  window.addEventListener("keydown", onKey);
  // wheel 必须用非 passive 监听才能 preventDefault 拦截页面缩放
  overlayEl.value?.addEventListener("wheel", onWheel, { passive: false });
});
onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKey);
  overlayEl.value?.removeEventListener("wheel", onWheel);
});

// meta 定义在 scanState 之后（FEAT-D）。

/* ---- 照片详细信息（分辨率/文件大小/像素分布图，按需实时读取）---- */
const albumStore = useAlbumStore();
const contentStore = useContentStore();
/** FEAT-260：「在相册中查看」由组件内直接路由跳转。
 *  小窗（minimal）没装 router —— 按钮本身也不显示，这里不取，避免无谓的 undefined。 */
const router = minimal.value ? null : useRouter();
const photoInfo = ref<PhotoInfo | null>(null);
const infoError = ref("");
const histCanvas = ref<HTMLCanvasElement | null>(null);

/** FEAT-D：扫描状态机（"未扫描" / "扫描中" / "已扫描" / "扫描失败"）
 *  - scanning: 静默后台扫描进行中
 *  - scanFailed: 后端服务未运行/其他原因扫描失败
 *  - 三者独立于 meta：meta 未填时驱动用户可见状态
 */
const scanState = ref<"idle" | "scanning" | "failed" | "done">("idle");

/** FEAT-D：实际用于面板展示的 meta —— 优先用本地缓存（扫描后），其次用 props 传入 */
const meta = computed<AlbumContentRow | undefined>(() => {
  const cur = photo.value;
  return metaOverrides.value[cur.path] ?? cur.meta;
});

async function loadPhotoInfo(path: string) {
  photoInfo.value = null;
  infoError.value = "";
  try {
    photoInfo.value = await albumStore.getPhotoInfo(path);
  } catch (e) {
    infoError.value = String(e);
  }
}

/** RGB 三通道直方图绘制（screen 叠加模式，重叠处趋白） */
function drawHistogram() {
  const cv = histCanvas.value;
  const info = photoInfo.value;
  if (!cv || !info || !info.hist_r.length) return;
  const ctx = cv.getContext("2d");
  if (!ctx) return;
  const w = cv.width;
  const h = cv.height;
  ctx.clearRect(0, 0, w, h);
  // 背景网格
  ctx.strokeStyle = "rgba(255,255,255,0.08)";
  ctx.beginPath();
  for (let i = 1; i < 4; i++) {
    ctx.moveTo((i * w) / 4, 0);
    ctx.lineTo((i * w) / 4, h);
  }
  ctx.stroke();
  const peak = Math.max(
    ...info.hist_r,
    ...info.hist_g,
    ...info.hist_b,
    1
  );
  ctx.globalCompositeOperation = "screen";
  const channels: Array<[number[], string]> = [
    [info.hist_r, "rgba(255,70,70,0.85)"],
    [info.hist_g, "rgba(70,220,120,0.85)"],
    [info.hist_b, "rgba(90,140,255,0.85)"],
  ];
  for (const [hist, color] of channels) {
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(0, h);
    for (let i = 0; i < 256; i++) {
      const x = (i / 255) * w;
      const y = h - (hist[i] / peak) * (h - 2);
      ctx.lineTo(x, y);
    }
    ctx.lineTo(w, h);
    ctx.closePath();
    ctx.fill();
  }
  ctx.globalCompositeOperation = "source-over";
}

watch([photoInfo, histCanvas], () => nextTick(drawHistogram), { deep: false });

/**
 * 切换照片时重新加载信息。
 *
 * ⚠ 这里**刻意不使用** `{ immediate: true }`：immediate 会在 setup 期间同步执行回调，
 * 而回调读取的 `metaOverrides`（L278）与 `rating`（L332）等 ref 在其下方才声明，
 * 触发 TDZ —— 首次打开灯箱即抛
 * `ReferenceError: Cannot access 'metaOverrides' before initialization`
 * （BUG-2026-0917-001，时间线 / 回忆页打开灯箱必现）。
 * 首次加载改由文件末尾 `initForCurrentPhoto()` 在全部状态声明完成后显式触发。
 */
watch(
  () => photo.value.path,
  (p) => {
    // FEAT-250：小窗只负责「显示这张图」。信息面板 / 评分标签 / EXIF 补全 / AI 扫描
    // 全都依赖数据库与登录会话，而小窗刻意不打开库、也没有会话 —— 跑了只会刷错误日志。
    if (minimal.value) return;
    void loadPhotoInfo(p);
    void loadUserMeta(p);
    // FEAT-096：先补 EXIF（纯本地、快、拿得到时间地点 + album_id），
    // 补全顺带回填的 album_id 再决定要不要跑 AI 分类 —— 顺序不能反，
    // 否则画廊场景（无 albumId）会先被判成「无相册上下文」而永远不扫描。
    void (async () => {
      await ensureExif(p);
      await tryEnsureScanned(p);
    })();
  },
);

/**
 * FEAT-D：保证当前照片已扫描并落库（AI 分类 / 人物）。
 *
 * FEAT-096 变更：`albumId == null` 不再**直接放弃**，而是先用 EXIF 补全顺带回填的
 * `album_id` 再决定 —— 人物 / 分类 / 地点画廊以前因为没有 albumId 而永远不扫描，
 * 导致这些页面打开大图连 AI 分类都没有。
 */
const scanningPhoto = ref(false);

async function tryEnsureScanned(path: string) {
  if (metaOverrides.value[path] || props.photos.find((p) => p.path === path)?.meta) {
    scanState.value = "done";
    return;
  }
  // albumId 优先取父视图传的，其次取 EXIF 补全解析出来的（后端按相册路径前缀解析）
  // 显式标注 `| undefined`：`Record` 索引在无 noUncheckedIndexedAccess 时被推成非空，
  // 若写成 `AlbumContentRow` 会被上面的 if 收窄成 never，`backfilled?.album_id` 直接报错。
  const backfilled = metaOverrides.value[path] as AlbumContentRow | undefined;
  const albumId = photo.value.albumId ?? backfilled?.album_id ?? null;
  if (albumId == null) {
    // 既无相册上下文，EXIF 补全也解析不出归属 → 只做 EXIF，不做 AI 分类
    scanState.value = backfilled ? "done" : "idle";
    return;
  }
  if (scanningPhoto.value) return;
  scanningPhoto.value = true;
  scanState.value = "scanning";
  try {
    const row = await contentStore.ensurePhotoScanned(albumId, path);
    if (row) {
      metaOverrides.value = { ...metaOverrides.value, [path]: row };
      scanState.value = "done";
    } else {
      // 后端返回 null（服务未运行 / 识别失败 / 照片丢失）—— 提示用户“未扫描”
      scanState.value = "failed";
    }
  } catch {
    scanState.value = "failed";
  } finally {
    scanningPhoto.value = false;
  }
}

/** FEAT-096：手动重试 —— 先补 EXIF 再跑 AI 分类（信息面板的「⟳ 重试」按钮） */
async function retryScan() {
  if (scanningPhoto.value) return;
  const p = photo.value.path;
  await ensureExif(p);
  await tryEnsureScanned(p);
}

/** 字节数人性化显示 */
function fmtSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return (bytes / 1024 / 1024).toFixed(2) + " MB";
  if (bytes >= 1024) return (bytes / 1024).toFixed(1) + " KB";
  return bytes + " B";
}

/** 人物显示名：自定义命名优先，否则回退编号 */
function personLabel(pid: string): string {
  const name = props.persons?.[pid];
  return name && name !== pid ? `${name}（${pid}）` : pid;
}

/* ---- FEAT-096（R3）：地点展示 + 窗口式可拖边缩放 / 全屏 ---- */

/**
 * 当前照片的拍摄地点
 *
 * 优先级：反查地名（`location`）→ 无地名但有 GPS 则降级显示坐标。
 * 「什么都不显示」是最差结果 —— 用户分不清是没记录还是功能坏了。
 */
const placeText = computed<string>(() => {
  const row = meta.value;
  const place = row?.location?.trim();
  if (place) return place;
  const { lat, lon } = row ?? {};
  if (typeof lat === "number" && typeof lon === "number") {
    return `${lat.toFixed(4)}, ${lon.toFixed(4)}`;
  }
  return "";
});

/** 有 GPS 坐标时给地图链接（坐标形式的地点文本也可点） */
const mapUrl = computed<string>(() => {
  const { lat, lon } = meta.value ?? {};
  if (typeof lat !== "number" || typeof lon !== "number") return "";
  return `https://uri.amap.com/marker?position=${lon},${lat}`;
});

/** 文件名（标题栏显示，兼作拖动把手的目标提示） */
const fileName = computed(() => {
  const p = photo.value?.path ?? "";
  const i = Math.max(p.lastIndexOf("\\"), p.lastIndexOf("/"));
  return i >= 0 ? p.slice(i + 1) : p;
});

/**
 * 窗口尺寸状态（Windows 窗口框：8 向拖边 + 拖标题栏移动 + 双击全屏）
 *
 * 尺寸写在 composable 里，切换照片时不重置 —— 用户放大到能看清细节后
 * 翻下一张不该又缩回默认大小。
 */
const rs = useResizableDialog({
  initialWidth: 1180,
  initialHeight: 820,
  minWidth: 560,
  minHeight: 380,
  minHeightVh: 34,
});

/** 8 向把手方向（与 ResizableDialog 共用同一套 class 约定） */
const RESIZE_HANDLES = ["n", "s", "e", "w", "ne", "nw", "se", "sw"] as const;

/* ---- FEAT-050：评分 / 标签 / 删除工具栏 ---- */
const notify = useNotify();
/** 用户评分（0 = 未打分；复用既有 photo_ratings 体系） */
const rating = ref(0);
/** 用户标签（photo_content_scan.user_tags） */
const tags = ref<string[]>([]);
const tagInput = ref("");
/** 标签输入框（操作栏的「标签」按钮要把焦点送到这里） */
const tagInputEl = ref<HTMLInputElement | null>(null);
/**
 * FEAT-260：标签输入框默认隐藏，点「标签」按钮 / 区块内「添加」才出现。
 * 看图为主，侧栏不该常驻一个空输入框。
 */
const tagInputVisible = ref(false);

/**
 * 信息栏各区块的折叠状态（空数组 = 全部展开）。
 *
 * 信息栏从「一条长列表」变成「可收纳的区块」：一屏里六块内容（相机 / AI / 标签 /
 * 文件 / 影调）全部展开时，最后一块永远在滚动线以下。
 * 状态存在组件里而不是 localStorage：这是「看一眼这张图」的临时开合，
 * 不该跨照片、跨会话记住 —— 否则下次点开另一张图，区块莫名是关闭的。
 */
const closedSecs = ref<string[]>([]);
const SEC_KEYS = ["camera", "ai", "tags", "file", "tone"] as const;

function secOpen(key: string): boolean {
  return !closedSecs.value.includes(key);
}

function toggleSec(key: string): void {
  closedSecs.value = secOpen(key)
    ? [...closedSecs.value, key]
    : closedSecs.value.filter((k) => k !== key);
}

/** 当前是否「全部折叠」（按钮文案据此切换） */
const allSecsClosed = computed(() => closedSecs.value.length >= SEC_KEYS.length);

/** 全部折叠 / 全部展开：一次收起整栏，把窗口还给照片 */
function toggleAllSecs(): void {
  closedSecs.value = allSecsClosed.value ? [] : [...SEC_KEYS];
}

async function loadUserMeta(path: string) {
  rating.value = 0;
  tags.value = [];
  tagInput.value = "";
  tagInputVisible.value = false;
  resetPlaceEditor();
  try {
    const rows = await albumStore.getPhotoRatings([path]);
    rating.value = rows.find(([p]) => p === path)?.[1] ?? 0;
  } catch {
    /* 评分读取失败按未打分处理 */
  }
  try {
    tags.value = await invoke<string[]>("get_photo_tags", { path });
  } catch {
    /* 标签读取失败按空处理 */
  }
}

/** 打星：点击设分，同星再点清除（rating 0 = 清除，与既有 photo_ratings 语义一致） */
async function setRating(n: number) {
  const path = photo.value.path;
  const prev = rating.value;
  const next = n === prev ? 0 : n;
  rating.value = next;
  try {
    await albumStore.setPhotoRatings([path], next);
    notify.success(next ? `已评 ${next} 星` : "已清除评分");
  } catch (e) {
    rating.value = prev;
    notify.error("保存评分失败", String(e));
  }
}

/** 保存标签（覆盖式；后端返回规范化后的列表） */
async function saveTags(next: string[]) {
  const path = photo.value.path;
  try {
    tags.value = await invoke<string[]>("set_photo_tags", { path, tags: next });
  } catch (e) {
    notify.error("保存标签失败", String(e));
  }
}

/**
 * 首次打开灯箱时加载当前照片的信息 / 扫描状态 / 用户元数据 —— 取代原先的 immediate watch。
 *
 * 必须放在所有相关响应式状态（metaOverrides / rating / tags …）声明**之后**调用：
 * 在 setup 期间同步读取尚未初始化的 const ref 会触发 TDZ（BUG-2026-0917-001）。
 */
function initForCurrentPhoto() {
  const p = photo.value.path;
  // FEAT-250：小窗不查库、不补 EXIF、不跑 AI（见 props.minimal 说明）
  if (minimal.value) return;
  void loadPhotoInfo(p);
  void loadUserMeta(p);
  // FEAT-096：EXIF 补全 → AI 扫描（顺序同上）
  void (async () => {
    await ensureExif(p);
    await tryEnsureScanned(p);
  })();
}

function addTag() {
  const t = tagInput.value.trim();
  if (!t) return;
  if (tags.value.includes(t)) {
    tagInput.value = "";
    return;
  }
  if (tags.value.length >= 20) {
    notify.warning("标签数量已达上限", "每张照片最多 20 个标签");
    return;
  }
  void saveTags([...tags.value, t]);
  tagInput.value = "";
}

function removeTag(t: string) {
  void saveTags(tags.value.filter((x) => x !== t));
}

/**
 * 操作栏「标签」按钮：把用户送到信息栏的标签区块。
 *
 * 旧形态是在照片上方弹一个浮层输入框 —— 它恰好压在画面上，
 * 又和右侧信息栏里同一张照片的信息分居两处。标签是照片的属性，
 * 应该和 EXIF、地点待在同一个地方；按钮只负责「展开 + 滚到 + 聚焦」。
 */
async function openTags(): Promise<void> {
  metaCollapsed.value = false;
  closedSecs.value = closedSecs.value.filter((k) => k !== "tags");
  // FEAT-260：输入框默认隐藏，走到这里才展开
  tagInputVisible.value = true;
  await nextTick();
  tagInputEl.value?.focus();
}

/* ---- FEAT-260（R4）：地点点击修改，直接写入 photo_content_scan.location ---- */
const placeEditing = ref(false);
const placeInput = ref("");
const placeInputEl = ref<HTMLInputElement | null>(null);

/** 复位地点编辑态（切照片时调用，防止把上一张的草稿带过去） */
function resetPlaceEditor() {
  placeEditing.value = false;
  placeInput.value = "";
}

function beginEditPlace() {
  // 编辑态用「省\市」模板（四川省\成都市）；存库/展示统一为「省 · 市」中间点形式
  placeInput.value = (meta.value?.location ?? "").replace(/\s*·\s*/g, "\\");
  placeEditing.value = true;
  nextTick(() => placeInputEl.value?.focus());
}

function cancelEditPlace() {
  placeEditing.value = false;
}

/** 保存地点：留空 = 清除；后端归一化为「省 · 市」并回写区域坐标，成功后写 metaOverrides 让面板即时刷新 */
async function savePlace(): Promise<void> {
  if (!placeEditing.value) return;
  placeEditing.value = false;
  const prev = meta.value?.location ?? "";
  const val = placeInput.value.trim();
  // 未改就不动库（编辑态「省\市」模板与已存「省 · 市」同义，同样视为未改）
  const asDot = val.replace(/\s*[\\/／＼]\s*/g, " · ");
  if (val === prev.trim() || asDot === prev.trim()) return;
  const path = photo.value.path;
  try {
    const saved = await invoke<{ location: string | null; lat: number | null; lon: number | null }>(
      "set_photo_location",
      { path, location: val },
    );
    const cur = meta.value;
    if (cur) {
      metaOverrides.value = {
        ...metaOverrides.value,
        [path]: { ...cur, location: saved.location, lat: saved.lat, lon: saved.lon },
      };
    }
    const normalized = saved.location ?? "";
    if (!saved.location) {
      notify.success("地点已清除");
    } else if (normalized !== val) {
      // 输入「四川达州」这类口语写法 → 已统一成「四川省 · 达州市」
      notify.success("地点已保存", `已统一为：${normalized}`);
    } else {
      notify.success("地点已保存");
    }
  } catch (e) {
    notify.error("保存地点失败", String(e));
  }
}

/* ---- FEAT-260（R3）：右上角路径点击 → 文件管理器定位 ---- */
async function revealInExplorer(): Promise<void> {
  const p = photo.value.path;
  try {
    await invoke("reveal_photo_path", { path: p });
  } catch {
    // reveal 在部分环境不可用（路径被移动 / 平台差异）：降级为打开所在文件夹
    try {
      const dir = p.slice(0, Math.max(p.lastIndexOf("\\"), p.lastIndexOf("/")));
      if (dir) await invoke("open_folder", { path: dir });
    } catch (e2) {
      notify.error("无法打开文件管理器", String(e2));
    }
  }
}

/* ---- FEAT-260（R2）：相册按钮直接路由跳转，不再依赖父视图绑定 openAlbum ---- */
function goToAlbum(): void {
  const albumId = photo.value.albumId;
  if (albumId == null) return;
  if (minimal.value || !router) return; // 小窗没装 router，按钮也不显示
  // BUG-2026-1214-002：先关灯箱再跳转。同一相册详情页内点击时，
  // push 到「同路径 + 新 query」会复用组件实例 —— 灯箱不卸载，
  // 表现为「跳了但查看界面还开着」；且 query 相同时 vue-router 直接拒绝导航。
  emit("close");
  router
    .push({ path: `/album/${albumId}`, query: { focus: photo.value.path } })
    .catch(() => {
      /* 同路由重复跳转被 vue-router 拒绝属正常，忽略 */
    });
}

/** 删除按钮：仅向父视图发出请求，确认流程与列表更新由父视图负责 */
function askDelete() {
  emit("delete", photo.value.path);
}

/** FEAT-095：归档 / 取消归档（确认流程与列表刷新由父视图负责） */
function toggleArchive() {
  emit("archive", photo.value.path, !props.archived);
}

/** FEAT-095：隐藏 / 取消隐藏 */
function toggleHide() {
  emit("hide", photo.value.path, !props.hidden);
}

/**
 * FEAT-096（R4e）：照片元数据补全 —— 查表 → 缺失则后台 EXIF 补全 → 回填面板
 *
 * 修复 BUG-2026-1007-004「EXIF 查表有数据但信息页显示无时间/地点」的根因：
 * 1. 原 `tryEnsureScanned()` 在 `albumId == null` 时**直接 return** ——
 *    智慧相册的人物 / 分类 / 地点画廊全部命中，所以这些页面**从来没扫描过**，
 *    表里其实也没有 EXIF；
 * 2. 原 `ensure_photo_scanned` 依赖 `vision::classify_single`（AI 服务），
 *    服务没启动整条命令失败 —— 而 EXIF 读取与地名反查都是纯本地 IO / 离线索引，
 *    **根本不需要 AI**。
 *
 * 现在改为：先查表 → `shoot_time` / `location` 缺失时调 `backfill_photo_exif`
 * （纯本地、不依赖 AI 服务、`owns.exif=true` 不覆盖已有 AI/影调）→ 回填面板。
 * 失败静默（C2：补全是锦上添花，绝不能让预览卡住）。
 */
const metaOverrides = ref<Record<string, AlbumContentRow>>({});
/** 补全进行中（面板显示「计算中」，避免用户以为永远缺字段） */
const backfilling = ref(false);
const scannedPhoto = ref(false);

/** 判空：字段缺失 或 全是空白 */
function isBlank(v: string | null | undefined): boolean {
  return !v || v.trim().length === 0;
}

/** 当前照片是否还缺 EXIF 关键字段（拍摄时间 / 地点） */
function needsExifBackfill(p: string): boolean {
  const row = metaOverrides.value[p] ?? props.photos.find((x) => x.path === p)?.meta;
  if (!row) return true;
  return isBlank(row.shoot_time) || isBlank(row.location);
}

/**
 * 补全单张照片的 EXIF（拍摄时间 / 地点 / ISO / 光圈 / 快门 / 焦距）
 *
 * 已经在库且字段齐全时后端会直接 SKIP（不重复读盘），前端这边只在真缺时才发请求。
 */
async function ensureExif(p: string): Promise<void> {
  if (!needsExifBackfill(p) || backfilling.value) return;
  backfilling.value = true;
  try {
    const row = await invoke<AlbumContentRow | null>("backfill_photo_exif", { path: p });
    if (row) {
      metaOverrides.value = { ...metaOverrides.value, [p]: row };
      scannedPhoto.value = true;
    }
  } catch {
    /* 静默失败：补不上就维持「未记录」，不打扰用户 */
  } finally {
    backfilling.value = false;
  }
}

/**
 * 把当前照片送去创意工坊（FEAT-064 / FEAT-150 → FEAT-187）
 *
 * 旧行为：跳工坊，在调色台里载入原图。调色台已下线，工坊现在只做
 * 「对照片加工」（压缩 / 文字提取 / 画质增强），所以这里带 `tool=compress`
 * 直接落到压缩工位，并把原图预填进素材托盘。FEAT-187 起多选入口共用
 * `usePhotoActions.openInWorkshop`，单张仍走同一函数（内部按张数选工位）。
 *
 * 导航放在组件内部而非 emit 给父视图：PhotoLightbox 被相册详情 / 时间线 /
 * 智慧相册 / 回忆 / 搜索等多处复用，逐个改父视图既啰嗦又容易漏；
 * 而「把这张送去工坊」与父视图上下文无关，自带路由最原子。
 */
function openInWorkshop() {
  const path = photo.value?.path;
  if (!path) return;
  emit("close"); // 先收起灯箱，避免返回时残留遮罩状态
  photoActions?.openInWorkshop([path], "compress");
}

/*
 * 首次加载必须放在**整个 script setup 的最后**：
 * initForCurrentPhoto 会同步走到 ensureExif → needsExifBackfill → metaOverrides.value，
 * 而 metaOverrides 在文件中部才声明。在声明之前调用会触发 TDZ
 * （`Cannot access 'metaOverrides' before initialization`），后果是首次打开灯箱时
 * EXIF 补全与 AI 单张扫描被静默放弃 —— 信息面板显示「未记录拍摄时间/地点」，
 * 翻到下一张再翻回来才正常。原先的调用点被后续插入的扫描逻辑挤到了前面，
 * 现挪回末尾（与上方 watch 注释的约定一致）。
 */
void initForCurrentPhoto();
</script>

<template>
  <div
    ref="overlayEl"
    class="lb-overlay"
    :class="{ 'lb-overlay--minimal': minimal }"
    @click.self="!minimal && emit('close')"
    @touchstart="onTouchStart"
    @touchend="onTouchEnd"
  >
    <!--
      FEAT-096（R4a）：原图预览器仍是「Windows 窗口框」（8 向拖边缩放 / 拖标题栏移动 /
      双击标题栏或 F11 全屏），本方案只重排内部版式，窗口范式与全部交互保持不变。

      版式（方案 A）：三行两列硬布局，任何人都不再绝对定位压照片
        ├── 标题栏 46   文件名 · 地点 · 序号 · 倍率 · 快捷键 · 信息 · 全屏 · 关闭
        ├── 主体  1fr   照片区（22/26 内边距 + 外阴影） │ 信息栏 344（分 4 段）
        └── 操作栏 60   评分 │ 标签 / 编辑 / 相册 ……… 归档 / 隐藏 / 删除
      旧的「顶部快捷键胶囊 + 底部浮动工具栏 + padding-bottom:54px 补丁」已删除。
    -->
    <div
      class="lb-layout"
      :class="{ 'meta-collapsed': metaCollapsed, 'lb-fullscreen': rs.fullscreen.value, 'lb-dragging': rs.dragging.value, 'lb-minimal': minimal }"
      :style="minimal ? undefined : rs.sizeStyle.value"
    >
      <!-- 8 向把手（全屏时无可拖的边；FEAT-250 小窗由系统窗口负责缩放） -->
      <template v-if="!rs.fullscreen.value && !minimal">
        <span
          v-for="h in RESIZE_HANDLES"
          :key="h"
          class="rzd-grip"
          :class="`rzd-grip-${h}`"
          @pointerdown="rs.handleDown($event, h)"
          @pointermove="rs.onPointerMove"
          @pointerup="rs.onPointerUp"
          @pointercancel="rs.onPointerUp"
        />
      </template>

      <!-- ── 标题栏 ─────────────────────────────────────── -->
      <div
        v-if="!minimal"
        class="lb-titlebar"
        @pointerdown="rs.titleDown"
        @pointermove="rs.onPointerMove"
        @pointerup="rs.onPointerUp"
        @pointercancel="rs.onPointerUp"
        @dblclick="rs.onTitleDoubleClick"
      >
        <span class="lb-dot"></span>
        <span class="lb-title" :title="photo.path">{{ fileName }}</span>
        <span v-if="placeText" class="lb-title-sub" :title="placeText">{{ placeText }}</span>
        <span class="lb-grow"></span>

        <button
          v-if="scale !== 1"
          class="lb-scalechip"
          title="点击复原为 100%"
          @pointerdown.stop
          @click="resetView"
        >{{ Math.round(scale * 100) }}%</button>
        <span class="lb-counter">{{ current + 1 }} / {{ photos.length }}</span>

        <!-- 快捷键：hover 才出现，不再常驻压图 -->
        <span class="lb-help" @pointerdown.stop>
          <button class="lb-ibtn" title="快捷键">?</button>
          <div class="lb-help-pop">
            <div><kbd>←</kbd><kbd>→</kbd> 上一张 / 下一张</div>
            <div><kbd>Esc</kbd> 关闭　<kbd>F11</kbd> 全屏 / 还原</div>
            <div><kbd>1</kbd>–<kbd>5</kbd> 打星（同星再点清除）</div>
            <div><kbd>Ctrl</kbd> + 滚轮 缩放　双击 放大 / 复原</div>
            <div>拖标题栏移动窗口 · 双击标题栏全屏</div>
          </div>
        </span>

        <button
          class="lb-ibtn"
          :class="{ active: !metaCollapsed }"
          :title="metaCollapsed ? '展开照片信息' : '收起信息（只看图）'"
          @pointerdown.stop
          @click="metaCollapsed = !metaCollapsed"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><circle cx="12" cy="12" r="9" /><path d="M12 11v6M12 7.5v.01" /></svg>
        </button>
        <button
          class="lb-ibtn"
          :title="rs.fullscreen.value ? '还原窗口 (F11)' : '全屏查看 (F11)'"
          @pointerdown.stop
          @click="rs.toggleFullscreen"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M9 4H4v5M15 4h5v5M15 20h5v-5M9 20H4v-5" /></svg>
        </button>
        <button class="lb-ibtn lb-close" title="关闭 (Esc)" @pointerdown.stop @click="emit('close')">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18" /></svg>
        </button>
      </div>

      <!-- ── 主体：照片区 + 信息栏 ───────────────────────── -->
      <div class="lb-body">
        <div class="lb-stage">
          <button v-if="photos.length > 1" class="lb-nav lb-prev" title="上一张 (←)" @click="prev">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7" /></svg>
          </button>
          <button v-if="photos.length > 1" class="lb-nav lb-next" title="下一张 (→)" @click="next">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 5l7 7-7 7" /></svg>
          </button>

          <div
            class="lb-main"
            :class="{ pannable: scale > 1, dragging }"
            @pointerdown="onDragStart"
            @pointermove="onDragMove"
            @pointerup="onDragEnd"
            @pointercancel="onDragEnd"
            @dblclick.prevent="toggleZoom"
          >
            <div v-show="imgLoading" class="lb-loading">加载中…</div>
            <!-- 直指原文件（convertFileSrc）；HEIC 由 resolvePhotoSrc 换成后端渲染的预览 JPEG -->
            <img
              v-if="imgSrc"
              :src="imgSrc"
              @load="imgLoading = false"
              class="lb-img"
              :class="{ hidden: imgLoading }"
              :style="{ transform }"
              alt=""
              draggable="false"
            />
            <!-- FEAT-142：HEIC 预览失败（多为系统缺 HEIF 扩展）要说清原因，不能只留白板 -->
            <div v-if="imgError" class="lb-img-error" role="alert">
              <strong>这张照片无法显示</strong>
              <span>{{ imgError }}</span>
            </div>
          </div>
        </div>

        <!-- 信息栏：按「何时 → 何地 → 怎么拍的 → AI 认出了什么 → 文件本身」排序 -->
        <!-- FEAT-250：小窗不显示信息栏（内容全部来自数据库，小窗没有库） -->
        <aside v-if="!minimal && !metaCollapsed" class="lb-meta">
          <!-- 信息栏顶栏：全部折叠 / 全部展开。
               收起后只剩日期/地点/路径这三行最核心的信息，窗口还给照片。 -->
          <div class="lb-meta-bar">
            <span class="lb-meta-bar-h">照片信息</span>
            <button class="lb-meta-bar-btn" type="button" @click="toggleAllSecs">
              {{ allSecsClosed ? "全部展开" : "全部折叠" }}
            </button>
          </div>

          <!-- 何时 -->
          <div class="lb-date">
            <template v-if="meta?.shoot_time">
              <span class="lb-date-main">{{ meta.shoot_time.slice(0, 10).replace(/-/g, " · ") }}</span>
              <em v-if="meta.shoot_time.length > 10">{{ meta.shoot_time.slice(11, 16) }}</em>
            </template>
            <span v-else-if="backfilling" class="lb-unknown">正在读取 EXIF…</span>
            <span v-else class="lb-unknown">未记录拍摄时间</span>
          </div>

          <!-- 何地：FEAT-260 点击进入行内编辑（不再用链接打开浏览器），GPS 地图入口收成小图标 -->
          <div class="lb-place">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s7-6.3 7-11a7 7 0 10-14 0c0 4.7 7 11 7 11z" /><circle cx="12" cy="10" r="2.4" /></svg>
            <template v-if="placeEditing">
              <input
                ref="placeInputEl"
                v-model="placeInput"
                class="lb-place-input"
                placeholder="模板：四川省\成都市（留空清除）"
                maxlength="60"
                aria-label="编辑地点（省\市模板：四川省\成都市）"
                @keydown.enter.prevent="savePlace"
                @keydown.esc.prevent="cancelEditPlace(); placeInputEl?.blur()"
                @blur="savePlace"
              />
              <button class="lb-tag-add-btn" type="button" title="保存地点（回车）" @click="placeInputEl?.blur()">保存</button>
            </template>
            <template v-else>
              <button
                v-if="placeText"
                class="lb-place-link lb-place-editable"
                type="button"
                :title="`${placeText}（点击修改）`"
                @click="beginEditPlace"
              >{{ placeText }}</button>
              <button
                v-else-if="!backfilling"
                class="lb-place-link lb-place-editable lb-place-empty"
                type="button"
                title="点击填写地点"
                @click="beginEditPlace"
              >未记录地点</button>
              <span v-else class="lb-unknown">正在读取 GPS…</span>
              <a v-if="mapUrl" :href="mapUrl" target="_blank" rel="noreferrer" class="lb-map-link" title="在地图中查看坐标">🗺</a>
            </template>
          </div>

          <!-- 文件路径：FEAT-260 点击 → 文件管理器定位（不再需要手动复制路径） -->
          <div class="lb-path lb-path-clickable" title="点击在文件管理器中定位" @click="revealInExplorer">{{ photo.path }}</div>

          <!-- 怎么拍的：2×2 参数瓷砖 -->
          <div
            v-if="meta?.shutter_speed || meta?.shutter_num || meta?.aperture || meta?.aperture_num || meta?.iso || meta?.iso_num || meta?.focal_length || meta?.focal_num"
            class="lb-sec"
          >
            <button class="lb-sec-h" type="button" :aria-expanded="secOpen('camera')" @click="toggleSec('camera')">
              相机<span class="lb-sec-chev" :class="{ open: secOpen('camera') }">›</span>
            </button>
            <div v-show="secOpen('camera')" class="lb-params">
              <div v-if="meta?.shutter_speed || meta?.shutter_num" class="lb-p">
                <b>{{ meta.shutter_speed ?? meta.shutter_num }}</b><span>快门</span>
              </div>
              <div v-if="meta?.aperture || meta?.aperture_num" class="lb-p">
                <b>f / {{ meta.aperture ?? meta.aperture_num }}</b><span>光圈</span>
              </div>
              <div v-if="meta?.iso || meta?.iso_num" class="lb-p">
                <b>ISO {{ meta.iso ?? meta.iso_num }}</b><span>感光度</span>
              </div>
              <div v-if="meta?.focal_length || meta?.focal_num" class="lb-p">
                <b>{{ meta.focal_length ?? meta.focal_num }} mm</b><span>焦距</span>
              </div>
            </div>
          </div>

          <!-- AI 认出了什么 -->
          <div v-if="meta?.category" class="lb-sec">
            <button class="lb-sec-h" type="button" :aria-expanded="secOpen('ai')" @click="toggleSec('ai')">
              AI 识别<span class="lb-sec-chev" :class="{ open: secOpen('ai') }">›</span>
            </button>
            <div v-show="secOpen('ai')">
              <div class="lb-chips">
                <span class="lb-chip">
                  {{ categoryLabel(meta.category) }}<template v-if="meta.sub_category"> · {{ meta.sub_category }}</template>
                </span>
                <span v-if="meta.label" class="lb-chip lb-chip--ghost">{{ meta.label }}</span>
                <span v-for="pid in (meta.person_ids ?? [])" :key="pid" class="lb-chip lb-chip--ghost">
                  {{ personLabel(pid) }}
                </span>
              </div>
              <div v-if="meta.confidence" class="lb-conf">
                <span>置信度</span>
                <span class="lb-conf-bar"><i :style="{ width: `${(meta.confidence * 100).toFixed(1)}%` }"></i></span>
                <b>{{ (meta.confidence * 100).toFixed(1) }}%</b>
              </div>
            </div>
          </div>

          <!-- 标签：照片的属性，和 EXIF / 地点待在同一个侧栏。
               旧版是浮在照片上方的面板 —— 盖住画面，也和其它信息分居两处。 -->
          <div class="lb-sec">
            <button class="lb-sec-h" type="button" :aria-expanded="secOpen('tags')" @click="toggleSec('tags')">
              标签<span v-if="tags.length" class="lb-sec-n">{{ tags.length }}</span>
              <span class="lb-sec-chev" :class="{ open: secOpen('tags') }">›</span>
            </button>
            <div v-show="secOpen('tags')">
              <div v-if="tags.length" class="lb-tag-list">
                <span v-for="t in tags" :key="t" class="lb-tag">
                  {{ t }}
                  <button class="lb-tag-x" title="移除标签" @click="removeTag(t)">✕</button>
                </span>
              </div>
              <p v-else class="lb-tag-empty">还没有标签。标签会进到「智能搜索 → 标签搜索」里，可用来精确找图。</p>
              <!-- FEAT-260：输入框默认隐藏，点「添加标签」才出现 -->
              <button v-if="!tagInputVisible" class="lb-tag-add-btn lb-tag-add-trigger" type="button" @click="openTags">
                ＋ 添加标签
              </button>
              <div v-show="tagInputVisible" class="lb-tag-add">
                <input
                  ref="tagInputEl"
                  v-model="tagInput"
                  class="lb-tag-input"
                  placeholder="输入标签后回车（最多 20 个）"
                  maxlength="30"
                  aria-label="添加标签"
                  @keydown.enter.prevent="addTag"
                />
                <button class="lb-tag-add-btn" type="button" :disabled="!tagInput.trim()" @click="addTag">
                  添加
                </button>
              </div>
            </div>
          </div>

          <!-- 文件本身 -->
          <div class="lb-sec">
            <button class="lb-sec-h" type="button" :aria-expanded="secOpen('file')" @click="toggleSec('file')">
              文件<span class="lb-sec-chev" :class="{ open: secOpen('file') }">›</span>
            </button>
            <dl v-show="secOpen('file')" class="lb-kv">
              <template v-if="photoInfo">
                <dt>分辨率</dt>
                <dd>
                  {{ photoInfo.width }} × {{ photoInfo.height }} ·
                  {{ (photoInfo.width * photoInfo.height / 1e6).toFixed(1) }} MP
                </dd>
                <dt>大小</dt><dd>{{ fmtSize(photoInfo.file_size) }}</dd>
                <dt>格式</dt><dd>{{ photoInfo.format.toUpperCase() }}</dd>
              </template>
              <template v-else-if="infoError">
                <dt>提示</dt><dd>无法读取图片信息</dd>
              </template>
            </dl>
          </div>

          <!-- 影调 + 像素分布 -->
          <div v-if="photoInfo?.hist_r?.length" class="lb-sec">
            <button class="lb-sec-h" type="button" :aria-expanded="secOpen('tone')" @click="toggleSec('tone')">
              影调<span class="lb-sec-chev" :class="{ open: secOpen('tone') }">›</span>
            </button>
            <div v-show="secOpen('tone')">
              <div class="lb-hist">
                <canvas ref="histCanvas" width="300" height="90" class="lb-hist-canvas"></canvas>
              </div>
              <div class="lb-tone">
                <span>{{ meta?.tone_type ?? "—" }}</span>
                <span v-if="meta?.avg_luma != null">平均亮度 <b>{{ meta.avg_luma.toFixed(1) }}</b></span>
              </div>
            </div>
          </div>

          <!-- 状态与出口：扫描中 / 失败 / 已扫但无分类 -->
          <template v-if="!meta && scanState === 'scanning'">
            <div class="lb-note lb-note--busy">⏳ 正在后台识别该照片的 AI 信息，完成后面板自动刷新。</div>
          </template>
          <template v-else-if="!meta && scanState === 'failed'">
            <div class="lb-note">
              AI 识别服务未运行，分类 / 人物暂不可用（拍摄时间与地点不受影响）。
              <br /><button class="lb-retry-btn" :disabled="scanningPhoto || backfilling" @click="retryScan">⟳ 重试识别</button>
            </div>
          </template>
          <template v-else-if="scannedPhoto && !meta?.category">
            <div class="lb-note">
              EXIF 已读取并入库，但本张照片没有 AI 分类信息。<br />
              可在所属相册执行「<b>组合扫描</b>」补齐分类与人物。
            </div>
          </template>
        </aside>
      </div>

      <!-- ── 操作栏（流内独立一行，不压照片）─────────────── -->
      <!-- FEAT-250：小窗没有评分 / 标签 / 工坊 / 归档 / 删除的立足点（要库、要会话、要路由） -->
      <div v-if="!minimal" class="lb-dock" @click.stop>
        <div class="lb-stars" title="点击打星，同星再点清除（快捷键 1-5）">
          <button
            v-for="n in 5"
            :key="n"
            class="lb-star"
            :class="{ on: n <= rating }"
            @click="setRating(n)"
          >★</button>
          <span class="lb-star-val">{{ rating ? `${rating} 星` : "未评分" }}</span>
        </div>
        <span class="lb-dock-sep"></span>

        <button class="lb-btn" title="在右侧信息栏里添加 / 编辑标签" @click="openTags">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M20.6 13.4L13.4 20.6a2 2 0 01-2.8 0l-7.2-7.2V4h9.4l7.8 7.8a2 2 0 010 1.6z" /><circle cx="7.5" cy="7.5" r="1.4" /></svg>
          标签<span v-if="tags.length" class="lb-badge">{{ tags.length }}</span>
        </button>
        <button
          class="lb-btn lb-btn--pri"
          title="在创意工坊处理这张照片（压缩 / 文字提取 / 画质增强）"
          @click="openInWorkshop"
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4z" /></svg>
          创意工坊
        </button>
        <button
          v-if="photo?.albumId != null && !minimal"
          class="lb-btn"
          title="在所属相册中查看（保留当前浏览位置）"
          @click="goToAlbum"
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2z" /></svg>
          在相册中查看
        </button>

        <span class="lb-grow"></span>

        <template v-if="markable">
          <button
            class="lb-btn"
            :title="archived ? '取消归档，照片回到原相册' : '归档：照片移入相册管理的「归档」相册（不移动文件）'"
            @click="toggleArchive"
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 13h4l2 3h6l2-3h4" /><path d="M5 5h14l2 8v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4z" /></svg>
            {{ archived ? "取消归档" : "归档" }}
          </button>
          <button
            class="lb-btn"
            :title="hidden ? '取消隐藏，照片回到原相册' : '隐藏：照片移入「隐藏」相册（需密码解锁才可见）'"
            @click="toggleHide"
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="10" width="16" height="10" rx="2" /><path d="M8 10V7a4 4 0 018 0v3" /></svg>
            {{ hidden ? "取消隐藏" : "隐藏" }}
          </button>
        </template>
        <button
          v-if="deletable"
          class="lb-btn lb-btn--danger"
          title="删除此照片（二次确认：相册记录删除 / 本地删除）"
          @click="askDelete"
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13" /></svg>
          删除
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
/*
 * 大图预览器 · 版式（方案 A：右侧档案栏 + 全宽操作栏）
 *
 * 三条硬约束：
 *  1. 照片区四周**零覆盖**：没有任何常驻元素绝对定位压在照片上；
 *  2. **一种材质**：全窗口只用 rgba(255,255,255,.07) 发丝线 + .022 玻璃底，
 *     不再混 .06 / .12 / .74 / .88 四档；
 *  3. **三档文字色**：#eef1f7 主 / #9aa3b5 次 / #767f92 弱，层级靠字号与字重。
 *
 * 颜色刻意写死而不接主题变量：本组件恒为深色遮罩（rgba(0,0,0,.9)），
 * 浅色主题下的 --c-fg / --c-accent 压在深底上会不可读；蓝色强调沿用
 * 本组件既有的 lb-place-link（#8ab4ff）体系，金色只留给评分。
 */
.lb-overlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  background: rgba(0, 0, 0, 0.9);
  /* 居中承载"窗口"（.lb-layout）；窗口自身尺寸由 useResizableDialog 决定 */
  display: flex;
  align-items: center;
  justify-content: center;
}

.lb-layout {
  position: relative;
  display: flex;
  flex-direction: column;
  border-radius: 14px;
  background: #0d1016;
  box-shadow: 0 40px 110px rgba(0, 0, 0, 0.7), 0 0 0 1px rgba(255, 255, 255, 0.03);
  overflow: hidden;
}
.lb-layout.lb-fullscreen { border-radius: 0; }
.lb-layout.lb-dragging { transition: none; }

/* ── 标题栏 46 ─────────────────────────────────────────── */
.lb-titlebar {
  flex: 0 0 46px;
  height: 46px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 10px 0 18px;
  background: rgba(255, 255, 255, 0.025);
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
  cursor: grab;
  user-select: none;
}
.lb-layout.lb-dragging .lb-titlebar { cursor: grabbing; }

.lb-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
  background: #6a8df0;
  box-shadow: 0 0 10px rgba(106, 141, 240, 0.9);
}
.lb-title {
  font-size: 13px;
  font-weight: 500;
  color: #eef1f7;
  letter-spacing: 0.1px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 44%;
}
.lb-title-sub {
  font-size: 11.5px;
  color: #7d8598;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 260px;
}
.lb-title-sub::before {
  content: "·";
  margin-right: 6px;
  color: #4f5666;
}
.lb-grow { flex: 1; }

.lb-counter {
  flex-shrink: 0;
  font-size: 11.5px;
  color: #8b93a5;
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.04em;
  padding: 3px 9px;
  border-radius: 7px;
  background: rgba(255, 255, 255, 0.05);
}
.lb-scalechip {
  flex-shrink: 0;
  font-size: 11px;
  color: #c3d0ff;
  font-variant-numeric: tabular-nums;
  padding: 4px 8px;
  border: 1px solid rgba(106, 141, 240, 0.3);
  border-radius: 7px;
  background: rgba(106, 141, 240, 0.12);
  cursor: pointer;
  transition: background var(--dur-2, 180ms);
}
.lb-scalechip:hover { background: rgba(106, 141, 240, 0.22); }

.lb-ibtn {
  flex-shrink: 0;
  width: 32px;
  height: 32px;
  display: grid;
  place-items: center;
  border: none;
  border-radius: 9px;
  background: none;
  color: #c9cfdb;
  cursor: pointer;
  transition: background var(--dur-2, 180ms), color var(--dur-2, 180ms);
}
.lb-ibtn:hover { background: rgba(255, 255, 255, 0.09); color: #fff; }
.lb-ibtn.active { color: #a9c0ff; }
.lb-close { color: #ffb4b4; }
.lb-close:hover { background: rgba(255, 90, 90, 0.16); color: #ffd0d0; }

/* 快捷键气泡：hover / 键盘聚焦才出现 */
.lb-help { position: relative; display: flex; flex-shrink: 0; }
.lb-help-pop {
  position: absolute;
  top: 38px;
  right: 0;
  z-index: 9;
  width: 246px;
  padding: 11px 14px;
  border-radius: 11px;
  background: #14161e;
  border: 1px solid rgba(255, 255, 255, 0.12);
  box-shadow: 0 18px 40px rgba(0, 0, 0, 0.55);
  font-size: 11.5px;
  line-height: 1.9;
  color: #b6bdcc;
  opacity: 0;
  visibility: hidden;
  transform: translateY(-4px);
  transition: opacity var(--dur-2, 180ms), transform var(--dur-2, 180ms), visibility var(--dur-2, 180ms);
}
.lb-help:hover .lb-help-pop,
.lb-help:focus-within .lb-help-pop {
  opacity: 1;
  visibility: visible;
  transform: none;
}
.lb-help-pop kbd {
  display: inline-block;
  min-width: 18px;
  padding: 0 5px;
  margin-right: 2px;
  font-size: 10.5px;
  font-family: inherit;
  line-height: 1.6;
  text-align: center;
  color: #e7e9ee;
  background: rgba(255, 255, 255, 0.1);
  border: 1px solid rgba(255, 255, 255, 0.2);
  border-radius: 4px;
}

/* ── 主体：grid 1fr | 344 ─────────────────────────────── */
.lb-body {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: 1fr 344px;
}
.lb-layout.meta-collapsed .lb-body { grid-template-columns: 1fr; }

.lb-stage {
  position: relative;
  display: grid;
  grid-template: 1fr / 1fr;
  padding: 22px 26px;
  background: #080a0e;
  min-width: 0;
  min-height: 0;
}

.lb-main {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  min-width: 0;
  min-height: 0;
}
.lb-main.pannable { cursor: grab; overflow: visible; }
.lb-main.pannable.dragging { cursor: grabbing; }

.lb-img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
  display: block;
  box-shadow: 0 26px 70px rgba(0, 0, 0, 0.72);
  transition: transform var(--dur-1, 90ms) ease-out;
  will-change: transform;
  transform-origin: center center;
  user-select: none;
}
.lb-img.hidden { visibility: hidden; }

.lb-loading {
  position: absolute;
  color: #c8cdd9;
  font-size: 13px;
}

/* FEAT-142：HEIC 无法预览时的说明（深色舞台上的提示块） */
.lb-img-error {
  max-width: 460px;
  padding: 16px 18px;
  border-radius: 12px;
  background: rgba(20, 22, 28, 0.86);
  border: 1px solid rgba(255, 255, 255, 0.16);
  color: #e6e9f0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12.5px;
  line-height: 1.65;
  text-align: left;
}
.lb-img-error strong {
  font-size: 13.5px;
}

.lb-nav {
  position: absolute;
  top: 50%;
  transform: translateY(-50%);
  z-index: 3;
  width: 44px;
  height: 44px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  border: 1px solid rgba(255, 255, 255, 0.13);
  background: rgba(10, 12, 18, 0.5);
  color: #e9edf5;
  cursor: pointer;
  opacity: 0.9;
  backdrop-filter: blur(10px);
  transition: background var(--dur-2, 180ms), border-color var(--dur-2, 180ms), opacity var(--dur-2, 180ms);
}
.lb-nav:hover {
  background: rgba(255, 255, 255, 0.16);
  border-color: rgba(255, 255, 255, 0.3);
  opacity: 1;
}
.lb-prev { left: 20px; }
.lb-next { right: 20px; }

/* ── 信息栏 ───────────────────────────────────────────── */
.lb-meta {
  min-width: 0;
  overflow-y: auto;
  padding: 20px 22px 22px;
  color: #e8ebf2;
  border-left: 1px solid rgba(255, 255, 255, 0.06);
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.022), rgba(255, 255, 255, 0) 46%);
}
.lb-meta::-webkit-scrollbar { width: 8px; }
.lb-meta::-webkit-scrollbar-thumb {
  background: rgba(255, 255, 255, 0.12);
  border-radius: 4px;
}

/* 信息栏顶栏：全部折叠 / 全部展开。
   吸顶（sticky）—— 滚到直方图时它仍在，否则想收起整栏得先滚回顶部。
   底色用与侧栏同系的实色：吸顶元素下面是随滚动变化的文字，半透明会糊。 */
.lb-meta-bar {
  position: sticky;
  top: -20px;
  z-index: 2;
  display: flex;
  align-items: center;
  gap: 10px;
  margin: -20px -22px 14px;
  padding: 20px 22px 8px;
  background: #0d1016;
}
.lb-meta-bar-h {
  font-size: 9.5px;
  letter-spacing: 0.17em;
  color: #767f92;
}
.lb-meta-bar-btn {
  margin-left: auto;
  padding: 2px 8px;
  border: 1px solid rgba(255, 255, 255, 0.12);
  border-radius: 999px;
  background: none;
  font-size: 10.5px;
  color: #9aa3b5;
  cursor: pointer;
  transition: color var(--dur-2), border-color var(--dur-2);
}
.lb-meta-bar-btn:hover {
  color: #dfe4ee;
  border-color: rgba(255, 255, 255, 0.24);
}

.lb-date {
  display: flex;
  align-items: baseline;
  gap: 8px;
  line-height: 1.2;
}
.lb-date-main {
  font-size: 21px;
  font-weight: 600;
  letter-spacing: -0.4px;
  color: #f4f6fa;
}
.lb-date em {
  font-style: normal;
  font-size: 13px;
  font-weight: 500;
  color: #98a1b3;
  letter-spacing: 0.02em;
}
.lb-place {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
  font-size: 12.5px;
  color: #dfe4ee;
}
.lb-place svg { flex: 0 0 auto; color: #8fb0ff; }
.lb-place-link {
  color: #8fb0ff;
  text-decoration: none;
  border-bottom: 1px solid rgba(143, 176, 255, 0.35);
}
.lb-place-link:hover { color: #b9cdff; border-bottom-color: #b9cdff; }
.lb-unknown { color: #767f92; font-size: 12px; }
.lb-path {
  margin-top: 10px;
  font-size: 10.5px;
  line-height: 1.5;
  color: #5f6879;
  word-break: break-all;
}
/* FEAT-260：路径点击 → 文件管理器定位 */
.lb-path-clickable { cursor: pointer; }
.lb-path-clickable:hover { color: #9fb6e8; text-decoration: underline; }
/* FEAT-260：地点行内编辑 —— 按钮复用 .lb-place-link 配色，补按钮默认样式重置 */
.lb-place-editable {
  background: none;
  padding: 0;
  font: inherit;
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
}
.lb-place-empty { color: #767f92; border-bottom-color: rgba(118, 127, 146, 0.4); }
.lb-place-empty:hover { color: #a8b3c7; }
.lb-place-input {
  flex: 1;
  min-width: 0;
  padding: 4px 10px;
  border-radius: 8px;
  border: 1px solid rgba(106, 141, 240, 0.8);
  background: rgba(255, 255, 255, 0.08);
  color: #fff;
  font-size: 12.5px;
  outline: none;
}
.lb-map-link { flex: none; font-size: 12px; text-decoration: none; opacity: 0.75; }
.lb-map-link:hover { opacity: 1; }

.lb-sec { margin-top: 22px; }
/* 区块头是按钮（可折叠），不是标题文字：
   原样式按 div 写，这里补上按钮的默认样式重置（background/border/字体/对齐）。 */
.lb-sec-h {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  margin: 0 0 10px;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  text-align: left;
  font-size: 9.5px;
  letter-spacing: 0.17em;
  color: #767f92;
  cursor: pointer;
  transition: color var(--dur-2);
}
.lb-sec-h:hover { color: #a8b1c2; }
.lb-sec-h:focus-visible {
  outline: none;
  color: #cfd6e4;
}
.lb-sec-h::after {
  content: "";
  flex: 1;
  height: 1px;
  background: rgba(255, 255, 255, 0.07);
}
/* 右侧小箭头：开着指向下（已展开），收起时指向右 */
.lb-sec-chev {
  order: 1;
  flex: none;
  width: 12px;
  text-align: center;
  font-size: 12px;
  line-height: 1;
  color: #767f92;
  transition: transform var(--dur-2) var(--ease-out);
  transform: rotate(90deg);
}
.lb-sec-chev.open { transform: rotate(90deg); }
.lb-sec-chev:not(.open) { transform: rotate(0deg); }
/* 数量角标（标签数）：跟在区块名后面，不抢“区块头”的字重 */
.lb-sec-n {
  margin-left: -2px;
  padding: 0 5px;
  border-radius: 5px;
  background: rgba(255, 255, 255, 0.08);
  font-size: 10px;
  letter-spacing: 0;
  color: #9aa3b5;
}

.lb-params {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
}
.lb-p {
  padding: 9px 11px 8px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.045);
  border: 1px solid rgba(255, 255, 255, 0.045);
}
.lb-p b {
  display: block;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.2px;
  line-height: 1.25;
  color: #eef1f7;
}
.lb-p span {
  display: block;
  margin-top: 1px;
  font-size: 9.5px;
  letter-spacing: 0.14em;
  color: #788193;
}

.lb-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.lb-chip {
  font-size: 11.5px;
  line-height: 1;
  padding: 6px 10px;
  border-radius: 999px;
  background: rgba(106, 141, 240, 0.13);
  color: #bdcbff;
  border: 1px solid rgba(106, 141, 240, 0.24);
}
.lb-chip--ghost {
  background: rgba(255, 255, 255, 0.055);
  color: #c6ccd9;
  border-color: rgba(255, 255, 255, 0.075);
}

.lb-conf {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
  font-size: 11px;
  color: #8b93a5;
}
.lb-conf-bar {
  flex: 1;
  height: 4px;
  border-radius: 3px;
  overflow: hidden;
  background: rgba(255, 255, 255, 0.08);
}
.lb-conf-bar i {
  display: block;
  height: 100%;
  background: linear-gradient(90deg, #5b7ce0, #93b2ff);
}
.lb-conf b { color: #dfe5f1; font-weight: 600; font-variant-numeric: tabular-nums; }

.lb-kv {
  margin: 0;
  display: grid;
  grid-template-columns: 64px 1fr;
  gap: 7px 10px;
  font-size: 12px;
}
.lb-kv dt { color: #7d8598; font-size: 11.5px; }
.lb-kv dd { margin: 0; color: #dde2ec; font-variant-numeric: tabular-nums; }

.lb-hist {
  height: 74px;
  padding: 6px;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.035);
  border: 1px solid rgba(255, 255, 255, 0.045);
}
.lb-hist-canvas { display: block; width: 100%; height: 100%; }
.lb-tone {
  display: flex;
  justify-content: space-between;
  margin-top: 8px;
  font-size: 11px;
  color: #8b93a5;
}
.lb-tone b { color: #dfe5f1; font-weight: 600; }

.lb-note {
  margin-top: 18px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  background: rgba(255, 255, 255, 0.035);
  font-size: 11.5px;
  line-height: 1.7;
  color: #a8b0c0;
}
.lb-note--busy {
  color: #ffd43b;
  animation: lb-scan-pulse 1.2s ease-in-out infinite;
}
@keyframes lb-scan-pulse {
  0%, 100% { opacity: 0.7; }
  50% { opacity: 1; }
}
.lb-retry-btn {
  margin-top: 6px;
  padding: 3px 10px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, 0.24);
  background: rgba(255, 255, 255, 0.1);
  color: #e7e9ee;
  font-size: 12px;
  cursor: pointer;
  transition: background var(--dur-2, 180ms);
}
.lb-retry-btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.2); }
.lb-retry-btn:disabled { opacity: 0.5; cursor: not-allowed; }

/* ── 操作栏 60（流内一行，不压照片）────────────────────── */
.lb-dock {
  flex: 0 0 60px;
  height: 60px;
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 0 12px;
  border-top: 1px solid rgba(255, 255, 255, 0.07);
  background: rgba(255, 255, 255, 0.022);
  overflow: hidden;
}
.lb-stars { display: flex; align-items: center; gap: 1px; padding: 0 4px; flex-shrink: 0; }
.lb-star {
  padding: 0 1px;
  border: none;
  background: none;
  font-size: 17px;
  line-height: 1;
  color: rgba(255, 255, 255, 0.2);
  cursor: pointer;
  transition: color var(--dur-1, 90ms), transform var(--dur-1, 90ms);
}
.lb-star:hover { transform: scale(1.15); }
.lb-star.on { color: #ffce3a; }
.lb-star-val {
  margin-left: 6px;
  min-width: 42px;
  font-size: 11px;
  color: #7d8598;
}
.lb-dock-sep {
  width: 1px;
  height: 20px;
  margin: 0 8px;
  background: rgba(255, 255, 255, 0.09);
  flex-shrink: 0;
}
.lb-btn {
  flex-shrink: 0;
  height: 34px;
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 0 11px;
  border: none;
  border-radius: 9px;
  background: none;
  color: #d3d9e5;
  font-size: 12.5px;
  cursor: pointer;
  transition: background var(--dur-2, 180ms), color var(--dur-2, 180ms);
}
.lb-btn:hover { background: rgba(255, 255, 255, 0.07); color: #fff; }
.lb-btn--pri {
  color: #c3d0ff;
  background: rgba(106, 141, 240, 0.14);
  border: 1px solid rgba(106, 141, 240, 0.26);
}
.lb-btn--pri:hover { background: rgba(106, 141, 240, 0.24); color: #dbe4ff; }
.lb-btn--danger { color: #ff9d9d; }
.lb-btn--danger:hover { background: rgba(255, 90, 90, 0.14); color: #ffc4c4; }
.lb-badge {
  font-size: 10.5px;
  color: #8b93a5;
  padding: 1px 5px;
  border-radius: 5px;
  background: rgba(255, 255, 255, 0.08);
}

/* ── 标签（信息栏区块）──────────────────────────────── */
.lb-tag-list { display: flex; flex-wrap: wrap; gap: 6px; }
.lb-tag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 4px 2px 10px;
  font-size: 12px;
  line-height: 1.7;
  color: #e7e9ee;
  background: rgba(255, 255, 255, 0.1);
  border-radius: 999px;
}
.lb-tag-x {
  border: none;
  background: none;
  color: rgba(255, 255, 255, 0.6);
  font-size: 11px;
  cursor: pointer;
  padding: 0 4px;
}
.lb-tag-x:hover { color: #ff8787; }
.lb-tag-empty {
  margin: 0 0 8px;
  font-size: 11.5px;
  line-height: 1.6;
  color: #767f92;
}
.lb-tag-add {
  display: flex;
  gap: 6px;
  margin-top: 8px;
}
.lb-tag-input {
  flex: 1;
  min-width: 0;
  padding: 5px 10px;
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, 0.24);
  background: rgba(255, 255, 255, 0.08);
  color: #fff;
  font-size: 12.5px;
  outline: none;
}
.lb-tag-input:focus { border-color: rgba(106, 141, 240, 0.8); }
.lb-tag-add-btn {
  flex: none;
  padding: 0 12px;
  border-radius: 8px;
  border: 1px solid rgba(106, 141, 240, 0.36);
  background: rgba(106, 141, 240, 0.16);
  color: #bdcbff;
  font-size: 12px;
  cursor: pointer;
}
.lb-tag-add-btn:hover:not(:disabled) { background: rgba(106, 141, 240, 0.26); }
.lb-tag-add-btn:disabled { opacity: 0.4; cursor: default; }
/* FEAT-260：「＋添加标签」入口按钮（输入框默认隐藏，点它才展开） */
.lb-tag-add-trigger { margin-top: 8px; padding: 4px 12px; }

/* ── 8 向把手（与 ResizableDialog 同一套 class 约定）────── */
.lb-layout .rzd-grip { position: absolute; z-index: 6; }
.lb-layout .rzd-grip:hover {
  background: color-mix(in srgb, var(--color-primary) 55%, transparent);
}
.lb-layout .rzd-grip-n,
.lb-layout .rzd-grip-s { left: 10px; right: 10px; height: 6px; cursor: ns-resize; }
.lb-layout .rzd-grip-n { top: 0; }
.lb-layout .rzd-grip-s { bottom: 0; }
.lb-layout .rzd-grip-e,
.lb-layout .rzd-grip-w { top: 10px; bottom: 10px; width: 6px; cursor: ew-resize; }
.lb-layout .rzd-grip-e { right: 0; }
.lb-layout .rzd-grip-w { left: 0; }
.lb-layout .rzd-grip-ne,
.lb-layout .rzd-grip-nw,
.lb-layout .rzd-grip-se,
.lb-layout .rzd-grip-sw { width: 14px; height: 14px; }
.lb-layout .rzd-grip-ne { top: 0; right: 0; cursor: nesw-resize; }
.lb-layout .rzd-grip-sw { bottom: 0; left: 0; cursor: nesw-resize; }
.lb-layout .rzd-grip-nw { top: 0; left: 0; cursor: nwse-resize; }
.lb-layout .rzd-grip-se { bottom: 0; right: 0; cursor: nwse-resize; }

/* ── FEAT-250：极简看图模式（资源管理器右键拉起的小窗）────────────
 * 系统窗口本身就是「框」（原生标题栏 + 拖边缩放），所以这里不再画内嵌伪窗口：
 * 遮罩不再需要压暗（小窗没有别的界面要挡），版式直接铺满客户区。
 * 背景用 #080a0e（与主窗口的 .lb-stage 同一色调），避免大窗里套小窗的观感。
 */
.lb-overlay.lb-overlay--minimal {
  background: #080a0e;
}
.lb-layout.lb-minimal {
  position: absolute;
  inset: 0;
  border-radius: 0;
  box-shadow: none;
  background: #080a0e;
}
.lb-layout.lb-minimal .lb-body {
  /* 没有信息栏，照片区独占整行 */
  grid-template-columns: 1fr;
}
.lb-layout.lb-minimal .lb-stage {
  padding: 0;
}
</style>
