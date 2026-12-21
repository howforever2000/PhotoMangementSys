<script setup lang="ts">
/**
 * 人物画廊 —— 智慧相册「人物」分类的展示组件
 *
 * 数据源：persons.db 直读（list_persons，按照片数降序）；头像本地裁剪缓存。
 * 支持：行内重命名 / 合并到其他人物（二次确认）。
 * 人物注册表/人物浏览的唯一入口（相册页扫描面板已不再展示注册表）。
 */
import {
  computed,
  onBeforeUnmount,
  onMounted,
  ref,
  toRef,
  watch,
  type Directive,
} from "vue";
import { convertFileSrc, invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type { PersonInfo, PersonPhotoItem } from "../types/photo";
import ConfirmDialog from "./ConfirmDialog.vue";
import ContextMenu, { type ContextMenuEntry } from "./ContextMenu.vue";
import PhotoLightbox from "./PhotoLightbox.vue";
import PhotoDeleteDialog, { type DeleteMode } from "./PhotoDeleteDialog.vue";
import PersonDeleteDialog, {
  type PersonDeleteMode,
  type PersonDeleteTarget,
} from "./PersonDeleteDialog.vue";
import PhotoActionMenu from "./PhotoActionMenu.vue";
import PhotoZoomBar from "./PhotoZoomBar.vue";
import SelectAllCheckbox from "./SelectAllCheckbox.vue";
import { useAlbumStore } from "../stores/album";
import { useOverviewStore } from "../stores/overview";
import { useThemeStore } from "../stores/theme";
import { usePhotoActions } from "../composables/usePhotoActions";
import { usePhotoExport } from "../composables/usePhotoExport";
import { useRememberedParams } from "../composables/useRememberedParams";
import type { PhotoMarkState } from "../types/photo";

const theme = useThemeStore();
/** 用于调用 prewarmThumbs 等相册级缩略图命令 */
const albumStore = useAlbumStore();
/** 人物库改动（改名/合并/重建）也要让概览快照失效，否则概览卡片还挂着旧人名/旧人数 */
const overview = useOverviewStore();

/** FEAT-046：外部跳转定位的人物 id（回忆页近期人物 → /smart?tab=face&person={pid}）
 *  加载完成后自动打开该人物的照片弹窗；无跳转场景不传，行为不变 */
const props = defineProps<{ focusPid?: string | null }>();
/** 卡片/弹窗底色：跟随主题浅深模式，保证文字始终可读 */
const surfaceStyle = computed(() => theme.cardStyle);
const persons = ref<PersonInfo[]>([]);
const loading = ref(true);
const loadError = ref("");
const actionMsg = ref("");
/** pid → 头像 URL（获取失败无键，回退首字占位） */
const avatarMap = ref<Record<string, string>>({});
/** FEAT-047：头像资源 URL 时间戳（自选头像覆盖同路径文件后破 webview 图片缓存） */
const avatarTs = ref(Date.now());

/* ── FEAT-124：人物卡改成「照片裁切 + 文字嵌入」────────────────────────
   卡片封面用 4:5 的人脸裁切（后端 `get_person_covers_bulk`），不再是圆头像；
   姓名/张数用底部渐变压在照片上（与相册墙 `.tile-seal` 同一套语言）。
   头像（96×96）仍然保留，但只用于合并弹窗等小圆片场景。 */
const coverMap = ref<Record<string, string>>({});
const coverTs = ref(Date.now());
let unlistenCoverRefresh: UnlistenFn | null = null;

function coverUrl(_pid: string, path: string): string {
  return withCacheBust(path, coverTs.value);
}

/** 批量取封面：命中的直接渲染，未命中的后端排队后台裁切并 emit 事件 */
async function loadCovers() {
  const pids = persons.value.map((p) => p.id);
  if (!pids.length) return;
  try {
    const paths = await invoke<(string | null)[]>("get_person_covers_bulk", { pids });
    const next: Record<string, string> = { ...coverMap.value };
    persons.value.forEach((p, i) => {
      const path = paths[i];
      if (path) next[p.id] = coverUrl(p.id, path);
    });
    coverMap.value = next;
  } catch {
    /* 封面不可用 → 首字占位，不影响列表 */
  }
}

/** 后台裁切完成 → 渐进替换（933 人现场裁一轮要几十秒，不能阻塞首屏） */
async function bindCoverRefresh() {
  unlistenCoverRefresh = await listen<{ pid: string; path: string }>(
    "person-cover-refreshed",
    (ev) => {
      const { pid, path } = ev.payload;
      coverTs.value = Date.now();
      coverMap.value = { ...coverMap.value, [pid]: coverUrl(pid, path) };
    },
  );
}

/** 资源 URL + 时间戳（同名覆盖后仍能刷新）；mock 环境是 data URL，追加 ?t= 会让它失效 */
function withCacheBust(path: string, ts: number): string {
  const url = convertFileSrc(path);
  return url.startsWith("data:") ? url : `${url}?t=${ts}`;
}

/** 头像 asset URL：附时间戳参数，同名覆盖后仍能刷新显示 */
function avatarUrl(_pid: string, path: string): string {
  return withCacheBust(path, avatarTs.value);
}

/* ---- 行内重命名 ---- */
const editingId = ref<string | null>(null);
const editingName = ref("");

function startRename(p: PersonInfo) {
  editingId.value = p.id;
  editingName.value = p.name && p.name !== p.id ? p.name : "";
}

async function saveRename(p: PersonInfo) {
  const name = editingName.value.trim();
  if (!name) return stopRename();
  try {
    await invoke("rename_person", { pid: p.id, name });
    p.name = name;
    overview.invalidate();
    flash(`已重命名为「${name}」`);
  } catch (e) {
    flash(`重命名失败：${String(e)}`);
  } finally {
    stopRename();
  }
}

function stopRename() {
  editingId.value = null;
  editingName.value = "";
}

/* ---- 合并：选中的源人物（单个或批量）→ 弹窗挑目标 → 二次确认 ---- */
const mergingSources = ref<PersonInfo[]>([]);
/** 已选定待确认的目标 */
const pendingTarget = ref<PersonInfo | null>(null);
const mergingBusy = ref(false);

/** 可选目标：排除所有被合并的源人物（避免把源又当目标） */
const mergeCandidates = computed(() => {
  const excluded = new Set(mergingSources.value.map((p) => p.id));
  return persons.value.filter((p) => !excluded.has(p.id));
});

/** 待合并源人物的汇总文案（单人 / 多人共用） */
const mergeSourceSummary = computed(() => {
  const list = mergingSources.value;
  if (!list.length) return "";
  const faces = list.reduce((n, p) => n + p.face_count, 0);
  if (list.length === 1) return `${displayName(list[0])}（${faces} 张脸）`;
  return `${list.length} 位人物（共 ${faces} 张脸）`;
});
/** 多人合并时在弹窗里列出源人物名字，避免选错对象 */
const mergeSourceNames = computed(() =>
  mergingSources.value.map((p) => displayName(p)).join("、"),
);

function displayName(p: PersonInfo): string {
  return p.name && p.name !== p.id ? p.name : p.id;
}

function startMerge(list: PersonInfo[]) {
  if (!list.length || mergingBusy.value) return;
  mergingSources.value = [...list];
}

function cancelMerge() {
  if (mergingBusy.value) return;
  mergingSources.value = [];
  pendingTarget.value = null;
}

/** 逐位调用 merge_persons（后端每人一次事务：质心加权 + 人脸迁移 + 清缓存） */
async function doMerge() {
  const sources = mergingSources.value;
  const target = pendingTarget.value;
  if (!sources.length || !target || mergingBusy.value) return;
  mergingBusy.value = true;
  const failed: string[] = [];
  let merged = 0;
  try {
    for (const source of sources) {
      try {
        await invoke("merge_persons", { target: target.id, source: source.id });
        merged++;
      } catch (e) {
        failed.push(`${displayName(source)}（${String(e)}）`);
      }
    }
    if (merged > 0) {
      // 目标头像的人脸集合已变化 → 强制刷新缓存（失败不影响合并结果）
      try {
        const fresh = await invoke<string>("get_person_avatar", {
          pid: target.id,
          forceRefresh: true,
        });
        avatarMap.value = { ...avatarMap.value, [target.id]: avatarUrl(target.id, fresh) };
      } catch {
        /* 头像缓存刷新失败：下次进入自动重裁 */
      }
      overview.invalidate();
      exitPersonSelectMode();
      await load();
    }
    if (!failed.length) {
      const faces = sources.reduce((n, s) => n + s.face_count, 0);
      flash(
        sources.length === 1
          ? `已将 ${displayName(sources[0])}（${faces} 张脸）并入 ${displayName(target)}`
          : `已将 ${merged} 位人物（共 ${faces} 张脸）并入 ${displayName(target)}`,
      );
    } else if (merged > 0) {
      flash(`已并入 ${merged} 位，${failed.length} 位失败：${failed[0]}`);
    } else {
      flash(`合并失败：${failed[0] ?? "未知错误"}`);
    }
  } finally {
    mergingBusy.value = false;
    pendingTarget.value = null;
    mergingSources.value = [];
  }
}

/* ---- 加载 ---- */
async function load() {
  loading.value = true;
  loadError.value = "";
  try {
    persons.value = await invoke<PersonInfo[]>("list_persons");
    prunePersonSelection();
    // BUG-2026-0910-002 根治（原实现逐个 await → 900 次 IPC/每次画廊，峰值 3600 行日志/秒）：
    // ① 缓存命中（~98%）单次批量带回（1 次往返替代 N 次，后端只写 1 行日志）；
    // ② 未命中（需现场裁剪的少数）仅占位，点击该人物时再按需裁剪（ensureAvatar）。
    const paths = await invoke<(string | null)[]>("get_person_avatars_bulk", {
      pids: persons.value.map((p) => p.id),
    });
    const next: Record<string, string> = { ...avatarMap.value };
    persons.value.forEach((p, i) => {
      const path = paths[i];
      if (path) next[p.id] = avatarUrl(p.id, path);
    });
    avatarMap.value = next;
    // FEAT-124：人物卡封面（4:5 照片裁切）
    await loadCovers();
    // FEAT-046：携带 focusPid → 自动打开该人物的照片弹窗
    if (props.focusPid) {
      const target = persons.value.find((p) => p.id === props.focusPid);
      if (target) await openPhotos(target);
    }
  } catch (e) {
    loadError.value = String(e);
  } finally {
    loading.value = false;
  }
}

function flash(msg: string) {
  actionMsg.value = msg;
  setTimeout(() => (actionMsg.value = ""), 4000);
}

onMounted(() => {
  void load();
  void bindAvatarRefresh();
  void bindCoverRefresh();
});

onBeforeUnmount(() => {
  unlistenAvatarRefresh?.();
  unlistenCoverRefresh?.();
  personIo?.disconnect();
});

/* ---- 查看该人物的照片（复用预计算缩略图 + 大图看图器）---- */
const viewingPerson = ref<PersonInfo | null>(null);
const viewingPhotos = ref<PersonPhotoItem[]>([]);
const viewingLoading = ref(false);
const viewingError = ref("");
const lightboxOpen = ref(false);
const lightboxIndex = ref(0);

/* FEAT-200：照片列表分页（与分类页同款节奏）——
   千张级人物一次 get_person_photos 会把缩略图补齐重活全压在一页；
   首屏 300 张，滚动近底部 400px 每次追加 150 张。总张数由 list_person_photos
   （纯 DB 读，毫秒级）提供，不因分页丢失。 */
const PAGE_INITIAL = 300;
const PAGE_STEP = 150;
const personOffset = ref(0);
const personDone = ref(false);
const personLoadingMore = ref(false);
const personTotal = ref(0);
const sentinelEl = ref<HTMLElement | null>(null);

/** 缩略图优先用已算好的缓存；未缓存时展示占位（不退回原图，避免 4K 大图拉慢） */
function photoThumbSrc(p: PersonPhotoItem): string {
  return p.thumb ? convertFileSrc(p.thumb) : "";
}

/** 供看图器使用的人物照片列表（原图路径 + 所属相册 ID，便于大图查看器触发自动扫描） */
const lightboxPhotos = computed(() =>
  viewingPhotos.value.map((it) => ({ path: it.path, albumId: it.album_id })),
);

async function openPhotos(p: PersonInfo) {
  // PERF-2026-1221-001：加载中防重入 —— 双击 / focusPid 自动打开与点击叠加时，
  // 旧的重复触发曾让后端把同一批 300 张缩略图并行生成两遍（app.log 16:26 两
  // 条 SLOW 同秒返回）。加载完成后再次调用（如右键刷新）不受影响。
  if (viewingLoading.value) return;
  exitPersonSelectMode();
  viewingPerson.value = p;
  viewingPhotos.value = [];
  viewingError.value = "";
  viewingLoading.value = true;
  personOffset.value = 0;
  personDone.value = false;
  personTotal.value = 0;
  exitSelectMode();
  // BUG-2026-0910-002：未缓存头像按需裁剪——画廊加载不再为缺缓存的少数人物现场解码，
  // 用户点开该人物时才裁剪并补上（代价转移到真正看它的那一刻）
  if (!avatarMap.value[p.id]) {
    invoke<string>("get_person_avatar", { pid: p.id, forceRefresh: false })
      .then((cachePath) => {
        avatarMap.value = { ...avatarMap.value, [p.id]: avatarUrl(p.id, cachePath) };
      })
      .catch(() => {
        /* 原图缺失等：保持占位 */
      });
  }
  try {
    // 总数（纯 persons.db 读，不碰缩略图）→ 详情页标题与进度可见
    personTotal.value = (await invoke<string[]>("list_person_photos", { pid: p.id })).length;
    if (!personTotal.value) {
      viewingError.value = "该人物暂无登记照片。";
      return;
    }
    await fetchPersonPage();
  } catch (e) {
    viewingError.value = String(e);
  } finally {
    viewingLoading.value = false;
  }
}

/** 拉取下一页：缩略图补齐的重活只落在当前页（后端先切片再建图） */
async function fetchPersonPage(): Promise<void> {
  const p = viewingPerson.value;
  if (!p) return;
  const want = personOffset.value === 0 ? PAGE_INITIAL : PAGE_STEP;
  let items = await invoke<PersonPhotoItem[]>("get_person_photos", {
    pid: p.id,
    limit: want,
    offset: personOffset.value,
  });
  // 兜底：本页内仍有 thumb=null → 按相册分组显式预热一次后重拉本页
  const missing = items.filter((it) => !it.thumb && it.album_id != null);
  if (missing.length) {
    const byAlbum = new Map<number, string[]>();
    for (const it of missing) {
      const aid = it.album_id!;
      if (!byAlbum.has(aid)) byAlbum.set(aid, []);
      byAlbum.get(aid)!.push(it.path);
    }
    await Promise.all(
      [...byAlbum.entries()].map(([aid, paths]) =>
        albumStore.prewarmThumbs(aid, paths).catch(() => null),
      ),
    );
    items = await invoke<PersonPhotoItem[]>("get_person_photos", {
      pid: p.id,
      limit: want,
      offset: personOffset.value,
    });
  }
  const isFirst = personOffset.value === 0;
  personOffset.value += items.length;
  if (items.length < want) personDone.value = true;
  viewingPhotos.value = isFirst ? items : [...viewingPhotos.value, ...items];
  // FEAT-095：批量读评分 + 标记状态（右键打分菜单 / 归档按钮文案都依赖它），按页增量
  void loadRatings(items.map((i) => i.path));
  void photoActions.loadMarkStates(items.map((i) => i.path));
}

/** 追加页热加载（滚动近底部触发；不足一整页 = 没有更多） */
async function loadMorePerson() {
  if (!viewingPerson.value || personDone.value || personLoadingMore.value || viewingLoading.value) return;
  personLoadingMore.value = true;
  try {
    await fetchPersonPage();
  } catch (e) {
    flash(`加载更多失败：${String(e)}`);
    personDone.value = true;
  } finally {
    personLoadingMore.value = false;
    // 追加后哨兵可能仍在视口内（本页没撑出滚动条）→ 继续补页直到撑出为止
    requestAnimationFrame(() => {
      const el = sentinelEl.value;
      if (el && el.getBoundingClientRect().top < window.innerHeight + 400) void loadMorePerson();
    });
  }
}

/* 哨兵观察：滚近底部 400px 即触发追加（与分类页 / DedupePanel 同款） */
let personIo: IntersectionObserver | null = null;

function ensurePersonIo(): IntersectionObserver | null {
  if (typeof IntersectionObserver === "undefined") return null;
  if (!personIo) {
    personIo = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) void loadMorePerson();
      },
      { rootMargin: "400px 0px" },
    );
  }
  return personIo;
}

watch([sentinelEl, viewingPerson, personDone, viewingLoading], () => {
  const io = ensurePersonIo();
  if (!io) return;
  io.disconnect();
  if (sentinelEl.value && viewingPerson.value && !personDone.value && !viewingLoading.value) {
    io.observe(sentinelEl.value);
  }
});

function closePhotos() {
  personIo?.disconnect();
  viewingPerson.value = null;
  viewingPhotos.value = [];
  lightboxOpen.value = false;
  avatarPickMode.value = false;
  exitSelectMode();
}

/* ---- FEAT-095（R1）：矩阵预览框缩放 ----
 * 缩略图缓存固定 256px，放大只做 CSS 拉伸（不触发重新生成），
 * 故上限取 320px —— 再大只是糊图。上限集中在 PhotoZoomBar 内维护。
 * 档位跨会话记住，桶 grid_person 与主图库 / 收藏页分开：认人时习惯更小的格子。 */
const CELL_SIZE_DEFAULT = 140;
const { params: rememberedCell, resetToDefault } = useRememberedParams(
  "grid_person",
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

function openPhoto(i: number) {
  lightboxIndex.value = i;
  lightboxOpen.value = true;
}

/* ---- FEAT-050：多选删除（查看弹窗右上角「☑ 多选」→ 勾选 → 删除按钮 → 两种选择） ---- */
const selectMode = ref(false);
const selected = ref<Set<string>>(new Set());
/** FEAT-095：待删除路径（交由 PhotoDeleteDialog 二次确认 + 选模式） */
const modeDialogPaths = ref<string[] | null>(null);
/** FEAT-095：删除执行中（禁用弹窗按钮，防重复提交） */
const deleting = ref(false);
/** FEAT-095：归档 / 隐藏动作（与全站共用同一套语义） */
const photoActions = usePhotoActions();
/** FEAT-239：多选导出（复制地址 / 导出原图到指定文件夹） */
const photoExport = usePhotoExport();

/** 后端 `FaceMoveOutcome` 的前端投影（只取提示需要的字段） */
interface FaceMoveOutcome {
  requested: number;
  moved: number;
  from_pid: string;
  to_pid: string | null;
  created_pid: string | null;
  skipped_paths: string[];
}
/** `PhotoDeleteOutcome` 的最小投影（人物页只用计数） */
interface PhotoDeleteOutcomeLite {
  requested: number;
  deleted: number;
  failed: number;
  failed_paths: string[];
}

const personLabel = computed(() => {
  const p = viewingPerson.value;
  return p ? displayName(p) : "该人物";
});

/** 可改挂的候选人物（排除当前人物，按照片数降序由后端保证） */
const reassignCandidates = computed(() =>
  persons.value
    .filter((p) => p.id !== viewingPerson.value?.id)
    .map((p) => ({ id: p.id, name: displayName(p), photo_count: p.photo_count })),
);

function enterSelectMode() {
  selectMode.value = true;
  selected.value = new Set();
}
function exitSelectMode() {
  selectMode.value = false;
  selected.value = new Set();
}
function toggleSelect(path: string) {
  const next = new Set(selected.value);
  if (next.has(path)) next.delete(path);
  else next.add(path);
  selected.value = next;
}
/**
 * 全选 / 取消全选（FEAT-096：改三态复选框后，参数为「本次点击意图」而非内部自行判断）
 *
 * @param selectAll `true` = 全选；`false` = 取消全选
 */
function selectAllPhotos(selectAll = true) {
  selected.value = selectAll
    ? new Set(viewingPhotos.value.map((it) => it.path))
    : new Set();
}
function openDeleteDialog() {
  if (!selected.value.size) return;
  modeDialogPaths.value = [...selected.value];
}
/** 预览大图内的删除按钮：对当前照片弹删除方式 */
function askDeleteCurrent() {
  const it = viewingPhotos.value[lightboxIndex.value];
  if (it) modeDialogPaths.value = [it.path];
}

/**
 * 人物页的处理方式（四项：从此人移除 / 移到其他人物 / 清除数据库记录 / 回收站）
 *
 * 前两项走 `move_person_faces`（改 faces 归属 + 写覆盖表，重扫不覆盖）；
 * 后两项与相册页共用同一批后端命令，语义完全一致。
 */
async function pickMode(mode: DeleteMode) {
  const paths = modeDialogPaths.value ?? [];
  const pid = viewingPerson.value?.id;
  if (!paths.length) return;
  if ((mode === "remove" || mode === "reassign") && !pid) {
    // 没有当前人物时这两项无从执行 —— 关闭弹窗而不是留一个“点了没反应”的面板
    modeDialogPaths.value = null;
    return;
  }
  deleting.value = true;
  try {
    if (mode === "remove") {
      const out = await invoke<FaceMoveOutcome>("move_person_faces", {
        fromPid: pid,
        toPid: null,
        newName: null,
        paths,
      });
      modeDialogPaths.value = null;
      await refreshAfterFaceChange();
      flash(out.moved > 0 ? `已从「${personLabel.value}」移除 ${out.moved} 张` : "这些照片本来就不属于该人物");
      return;
    }
    if (mode === "purge") {
      const out = await albumStore.purgePhotoData(paths);
      modeDialogPaths.value = null;
      await refreshAfterFaceChange();
      flash(`已清除 ${out.deleted} 张照片的识别数据（重新导入相册才能找回）`);
      return;
    }
    // trash：文件移入回收站 + 级联清记录
    const out = await invoke<PhotoDeleteOutcomeLite>("delete_photos_to_trash", { paths });
    modeDialogPaths.value = null;
    await refreshAfterFaceChange();
    if (out.failed > 0) flash(`已删除 ${out.deleted} / ${out.requested} 张（失败 ${out.failed}）`);
    else flash(`已删除 ${out.deleted} 张（已移入回收站）`);
  } catch (e) {
    flash(`处理失败：${String(e)}`);
  } finally {
    deleting.value = false;
    selected.value = new Set();
  }
}

/** 弹窗第二屏选完目标人物后回调：改挂到已有 / 新建人物 */
async function pickReassign(target: { pid?: string; name?: string }) {
  const paths = modeDialogPaths.value ?? [];
  const pid = viewingPerson.value?.id;
  if (!paths.length || !pid) return;
  deleting.value = true;
  try {
    const out = await invoke<FaceMoveOutcome>("move_person_faces", {
      fromPid: pid,
      toPid: target.pid ?? null,
      newName: target.name ?? null,
      paths,
    });
    modeDialogPaths.value = null;
    await refreshAfterFaceChange();
    const who = target.name ?? displayName(persons.value.find((p) => p.id === target.pid) ?? ({ id: target.pid ?? "", name: target.pid ?? "" } as PersonInfo));
    flash(out.moved > 0 ? `已把 ${out.moved} 张移到「${who}」` : "没有可移动的人脸");
  } catch (e) {
    flash(`移动失败：${String(e)}`);
  } finally {
    deleting.value = false;
    selected.value = new Set();
  }
}

/** 人脸归属变更后：重拉人物列表 + 当前人物照片；人物已被搬空则退回列表 */
async function refreshAfterFaceChange() {
  const pid = viewingPerson.value?.id;
  await load();
  if (!pid) return;
  const still = persons.value.find((p) => p.id === pid);
  if (!still) {
    closePhotos();
    return;
  }
  await openPhotos(still);
  if (lightboxOpen.value) {
    if (!viewingPhotos.value.length) lightboxOpen.value = false;
    else lightboxIndex.value = Math.min(lightboxIndex.value, viewingPhotos.value.length - 1);
  }
}

/* ---- 人物列表多选：批量合并 / 删除（记录删除 或 照片移入回收站） ---- */
/** 人物列表选择模式（与照片查看内的 selectMode 相互独立） */
const personSelectMode = ref(false);
const selectedPersons = ref<Set<string>>(new Set());
/** 人物批量操作执行中（防重复提交） */
const personBusy = ref(false);
/** 待确认删除的人物快照；null = 弹窗关闭 */
const personDeleteTargets = ref<PersonDeleteTarget[] | null>(null);

const selectedPersonList = computed(() =>
  persons.value.filter((p) => selectedPersons.value.has(p.id)),
);

function enterPersonSelectMode() {
  personSelectMode.value = true;
  selectedPersons.value = new Set();
  stopRename();
}

function exitPersonSelectMode() {
  personSelectMode.value = false;
  selectedPersons.value = new Set();
}

function togglePersonSelect(pid: string) {
  const next = new Set(selectedPersons.value);
  if (next.has(pid)) next.delete(pid);
  else next.add(pid);
  selectedPersons.value = next;
}

function selectAllPersons(selectAll: boolean) {
  selectedPersons.value = selectAll ? new Set(persons.value.map((p) => p.id)) : new Set();
}

/** 重新加载后把已不存在的人物从选择集里剔除，避免“幽灵选中” */
function prunePersonSelection() {
  if (!selectedPersons.value.size) return;
  const alive = new Set(persons.value.map((p) => p.id));
  const next = new Set([...selectedPersons.value].filter((id) => alive.has(id)));
  if (next.size !== selectedPersons.value.size) selectedPersons.value = next;
}

function onPersonCardClick(p: PersonInfo) {
  if (personSelectMode.value) togglePersonSelect(p.id);
  else void openPhotos(p);
}

function onPersonCardKeydown(e: KeyboardEvent, p: PersonInfo) {
  if (editingId.value === p.id) return;
  if (e.key !== "Enter" && e.key !== " ") return;
  e.preventDefault();
  onPersonCardClick(p);
}

function openBatchMerge() {
  if (!selectedPersonList.value.length || personBusy.value) return;
  startMerge(selectedPersonList.value);
}

function openPersonDelete() {
  if (!selectedPersonList.value.length || personBusy.value) return;
  personDeleteTargets.value = selectedPersonList.value.map((p) => ({
    id: p.id,
    name: displayName(p),
    photo_count: p.photo_count,
  }));
}

/** 逐位删除人物记录（仅 persons.db 登记 + 关联清理，照片保留） */
async function deletePersonRecords(ids: string[]): Promise<{ ok: number; failed: string[] }> {
  let ok = 0;
  const failed: string[] = [];
  for (const pid of ids) {
    try {
      await invoke("delete_person", { pid });
      ok++;
    } catch (e) {
      failed.push(`${pid}（${String(e)}）`);
    }
  }
  return { ok, failed };
}

/**
 * 回收站模式：收集所选人物名下照片（去重）→ 移入回收站 → 删人物记录
 *
 * 部分照片入回收站失败时保留对应人物（避免「人物没了但照片还在」），
 * 便于用户重试；空人物可能已被回收站级联清理，此时按已删除处理。
 */
async function trashPersonPhotosAndRecords(targets: PersonDeleteTarget[]): Promise<string> {
  const lists = await Promise.all(
    targets.map(async (t) => {
      try {
        return await invoke<string[]>("list_person_photos", { pid: t.id });
      } catch (e) {
        throw new Error(`读取「${t.name}」的照片失败：${String(e)}`);
      }
    }),
  );
  const pathSet = new Set<string>();
  for (const paths of lists) for (const p of paths) pathSet.add(p);
  const paths = [...pathSet];

  let deleted = 0;
  let failedPaths: string[] = [];
  if (paths.length) {
    const out = await invoke<PhotoDeleteOutcomeLite>("delete_photos_to_trash", { paths });
    deleted = out.deleted;
    failedPaths = out.failed_paths ?? [];
  }

  // 2) 仅删除「名下照片全部成功 / 本来没有照片」的人物记录
  const failedSet = new Set(failedPaths);
  const safeIds: string[] = [];
  let kept = 0;
  targets.forEach((t, i) => {
    if (lists[i].some((p) => failedSet.has(p))) kept++;
    else safeIds.push(t.id);
  });
  let removed = 0;
  const recordFailed: string[] = [];
  for (const pid of safeIds) {
    try {
      await invoke("delete_person", { pid });
      removed++;
    } catch (e) {
      const msg = String(e);
      if (msg.includes("人物不存在")) removed++;
      else recordFailed.push(`${pid}（${msg}）`);
    }
  }

  const parts: string[] = [];
  if (paths.length) {
    parts.push(
      failedPaths.length
        ? `已将 ${deleted} / ${paths.length} 张照片移入回收站（${failedPaths.length} 张失败）`
        : `已将 ${paths.length} 张照片移入回收站`,
    );
  } else {
    parts.push("所选人物名下没有照片");
  }
  if (removed) parts.push(`删除 ${removed} 位人物记录`);
  if (kept) parts.push(`${kept} 位因照片未能移入回收站而保留`);
  if (recordFailed.length) parts.push(`${recordFailed.length} 位记录删除失败：${recordFailed[0]}`);
  return parts.join("，");
}

async function handlePersonDelete(mode: PersonDeleteMode) {
  const targets = personDeleteTargets.value;
  if (!targets?.length || personBusy.value) return;
  personBusy.value = true;
  try {
    if (mode === "records") {
      const r = await deletePersonRecords(targets.map((t) => t.id));
      flash(
        r.failed.length
          ? `已删除 ${r.ok} 位人物，${r.failed.length} 位失败：${r.failed[0]}`
          : `已删除 ${r.ok} 位人物的记录（照片文件与识别数据保留）`,
      );
    } else {
      flash(await trashPersonPhotosAndRecords(targets));
    }
    personDeleteTargets.value = null;
    overview.invalidate();
    await load();
    // 全部处理完 → 自动退出多选；有失败项则保留其选择状态便于重试
    if (!selectedPersons.value.size) exitPersonSelectMode();
  } catch (e) {
    flash(`删除失败：${String(e)}`);
  } finally {
    personBusy.value = false;
  }
}

/* ---- FEAT-095（R4 / R8）：归档 / 隐藏 ---- */

/** 从当前列表移除已处理照片（列表已在内存，直接过滤即可，无需重拉） */
function dropFromView(paths: string[]) {
  const removed = new Set(paths);
  viewingPhotos.value = viewingPhotos.value.filter((it) => !removed.has(it.path));
  const nextSelected = new Set(selected.value);
  for (const p of paths) nextSelected.delete(p);
  selected.value = nextSelected;
  if (lightboxOpen.value) {
    if (!viewingPhotos.value.length) lightboxOpen.value = false;
    else lightboxIndex.value = Math.min(lightboxIndex.value, viewingPhotos.value.length - 1);
  }
}

/** 归档选中 / 当前照片 */
async function doArchive(paths: string[], marked: boolean) {
  const ok = await photoActions.apply("archived", paths, marked);
  if (ok) dropFromView(paths);
}

/** 隐藏选中 / 当前照片 */
async function doHide(paths: string[], marked: boolean) {
  const ok = await photoActions.apply("hidden", paths, marked);
  if (ok) dropFromView(paths);
}

/** 当前大图照片的标记状态（用于按钮文案切换） */
function currentMarkState(path: string): PhotoMarkState | null {
  return photoActions.markStateOf(path);
}

/* ---- FEAT-095（R8）：缩略图右键菜单 ---- */

/**
 * 右键菜单状态（FEAT-095：条目与快速打分 / 标签 / 删除弹窗都复用 `PhotoActionMenu`）
 *
 * 人物画廊比通用菜单多一项「设为该人物的头像」（FEAT-047 的入口），
 * 通过 `extraItems` 传入，其余条目由共享组件统一维护。
 */
const cellCtx = ref<{ x: number; y: number; paths: string[] } | null>(null);

function onCellContextMenu(e: MouseEvent, path: string) {
  if (selectMode.value || avatarPickMode.value) return;
  e.preventDefault();
  e.stopPropagation();
  cellCtx.value = { x: e.clientX, y: e.clientY, paths: [path] };
}

/** 人物画廊专属条目：设为该人物的头像 */
const cellCtxExtra = computed<ContextMenuEntry[]>(() => [
  {
    label: "设为该人物的头像",
    icon: "⭐",
    onClick: () => {
      const path = cellCtx.value?.paths[0];
      if (path) onSetAvatar(path);
    },
  },
]);

/** 右键动作完成后的刷新：归档 / 隐藏 / 删除都会改变当前人物的照片列表 */
async function onCellCtxRefresh() {
  const person = viewingPerson.value;
  if (person) await openPhotos(person);
}

/** 人物画廊内的评分（后端 photo_ratings 与全站同一体系） */
const ratings = ref<Record<string, number>>({});

function ratingOf(path: string): number {
  return ratings.value[path] ?? 0;
}

/** 打开照片时把评分一并读出来（一次批量，右键打分才能显示当前分） */
async function loadRatings(paths: string[]) {
  if (!paths.length) return;
  try {
    const rows = await albumStore.getPhotoRatings(paths);
    const map: Record<string, number> = { ...ratings.value };
    for (const [p, r] of rows) map[p] = r;
    ratings.value = map;
  } catch {
    /* 评分读取失败按未评分处理 */
  }
}

/* ---- FEAT-047：自选头像（照片弹窗内指定一张照片作为头像封面） ---- */
/** 正在设置中的照片路径（防重复点击）；null = 空闲 */
const settingAvatar = ref<string | null>(null);
/** 头像挑选模式：由头像右键菜单「更换头像…」进入，弹窗顶部显示提示条 */
const avatarPickMode = ref(false);

/** 命令返回：头像与卡片封面两条缓存路径（后端一次写入） */
interface PersonPortrait {
  avatar: string;
  cover: string;
}

/** 头像 + 封面一起刷新（人物卡画的是 cover，只刷 avatar 等于没变，BUG-2026-1028-013） */
function applyPortrait(pid: string, p: PersonPortrait): void {
  avatarTs.value = Date.now();
  coverTs.value = Date.now();
  avatarMap.value = { ...avatarMap.value, [pid]: avatarUrl(pid, p.avatar) };
  coverMap.value = { ...coverMap.value, [pid]: coverUrl(pid, p.cover) };
}

async function setAvatar(p: PersonInfo, photoPath: string) {
  if (settingAvatar.value) return;
  settingAvatar.value = photoPath;
  try {
    const portrait = await invoke<PersonPortrait>("set_person_avatar_from_photo", {
      pid: p.id,
      photoPath,
    });
    applyPortrait(p.id, portrait);
    if (avatarPickMode.value) {
      // 从「更换头像」入口来的：选完即收工，回到画廊看效果
      closePhotos();
    }
    flash(`已将所选照片设为 ${displayName(p)} 的头像与卡片封面`);
  } catch (e) {
    flash(`设置头像失败：${String(e)}`);
  } finally {
    settingAvatar.value = null;
  }
}

/* ---- 头像右键菜单：更换头像 / 恢复自动头像 / 合并 ---- */
const ctxMenu = ref<{ x: number; y: number; person: PersonInfo } | null>(null);

function onAvatarContextMenu(e: MouseEvent, p: PersonInfo) {
  if (personSelectMode.value) return;
  ctxMenu.value = { x: e.clientX, y: e.clientY, person: p };
}

const ctxItems = computed<ContextMenuEntry[]>(() => {
  const p = ctxMenu.value?.person;
  if (!p) return [];
  return [
    {
      label: "更换头像 / 封面…",
      icon: "🖼",
      onClick: () => {
        avatarPickMode.value = true;
        void openPhotos(p);
      },
    },
    {
      label: "恢复自动头像",
      icon: "🔄",
      onClick: () => void restoreAvatar(p),
    },
    { divider: true },
    {
      label: "合并到其他人物…",
      icon: "🔗",
      onClick: () => startMerge([p]),
    },
  ];
});

/** 恢复自动头像：抹掉自选标记 + 按当前代表脸重裁（后端命令） */
async function restoreAvatar(p: PersonInfo) {
  if (restoringAvatar.value) return;
  restoringAvatar.value = p.id;
  try {
    const portrait = await invoke<PersonPortrait>("restore_person_avatar", { pid: p.id });
    applyPortrait(p.id, portrait);
    flash(`已恢复 ${displayName(p)} 的自动头像与封面`);
  } catch (e) {
    flash(`恢复自动头像失败：${String(e)}`);
  } finally {
    restoringAvatar.value = null;
  }
}

/* ---- 重建人物库（换识别模型后必须走一次） ---- */
const rebuilding = ref(false);
const rebuildConfirm = ref(false);

async function doRebuild() {
  rebuildConfirm.value = false;
  if (rebuilding.value) return;
  rebuilding.value = true;
  try {
    const r = await invoke<{
      backup: string;
      persons: number;
      faces: number;
      avatars_cleared: number;
    }>("rebuild_person_registry");
    avatarMap.value = {};
    persons.value = [];
    flash(
      `已重建人物库（清空 ${r.persons} 位人物 / ${r.faces} 张脸 / ${r.avatars_cleared} 个头像缓存，备份：${r.backup}）。请到扫描面板对相册执行「全量扫描」重新识别人脸。`,
    );
    overview.invalidate();
    await load();
  } catch (e) {
    flash(`重建人物库失败：${String(e)}`);
  } finally {
    rebuilding.value = false;
  }
}

/* ---- 后台重裁完成事件：头像校验失配时后端逐个重裁并上报 ---- */
const restoringAvatar = ref<string | null>(null);
let unlistenAvatarRefresh: UnlistenFn | null = null;

async function bindAvatarRefresh() {
  try {
    unlistenAvatarRefresh = await listen<{ pid: string; path: string }>(
      "person-avatar-refreshed",
      (e) => {
        const { pid, path } = e.payload;
        if (!pid || !path) return;
        avatarTs.value = Date.now();
        avatarMap.value = { ...avatarMap.value, [pid]: avatarUrl(pid, path) };
      },
    );
  } catch {
    /* 事件订阅失败不影响画廊主体 */
  }
}

/** 模板入口：从查看弹窗安全取当前人物（v-if 作用域内必然存在） */
function onSetAvatar(photoPath: string) {
  const p = viewingPerson.value;
  if (!p) return;
  void setAvatar(p, photoPath);
}

/** 本地指令：进入重命名时自动聚焦 */
const vFocus: Directive<HTMLElement> = {
  mounted: (el) => el.focus(),
};
</script>

<template>
  <div class="pg-wrap" :style="{ color: theme.textColor }">
    <!-- ============ 视图 1：人物列表（FEAT-200：点击人物 → 全页二级视图，不再是弹窗） ============ -->
    <template v-if="!viewingPerson">
    <div class="pg-toolbar">
      <span class="pg-summary" v-if="!loading && !loadError">共 {{ persons.length }} 位人物（按照片数排序）</span>
      <span class="pg-spacer"></span>
      <template v-if="personSelectMode">
        <SelectAllCheckbox
          :selected-count="selectedPersons.size"
          :total-count="persons.length"
          unit="位"
          @toggle="selectAllPersons"
        />
        <button
          class="mini-btn"
          :disabled="!selectedPersons.size || personBusy || mergingBusy"
          :title="selectedPersons.size ? `把选中的 ${selectedPersons.size} 位人物合并到另一个人物` : '请先勾选人物'"
          @click="openBatchMerge"
        >
          ⇄ 合并到其他人物（{{ selectedPersons.size }}）
        </button>
        <button
          class="mini-btn danger"
          :disabled="!selectedPersons.size || personBusy || mergingBusy"
          :title="selectedPersons.size ? `删除选中的 ${selectedPersons.size} 位人物` : '请先勾选人物'"
          @click="openPersonDelete"
        >
          🗑 删除人物（{{ selectedPersons.size }}）
        </button>
        <button class="mini-btn" :disabled="personBusy" @click="exitPersonSelectMode">退出</button>
      </template>
      <template v-else>
        <button
          class="mini-btn danger pg-rebuild-btn"
          :disabled="rebuilding || !persons.length || loading"
          @click="rebuildConfirm = true"
          title="更换人脸识别模型后使用：备份并清空人物库与头像缓存，再对相册重新扫描以重建人物"
        >
          {{ rebuilding ? "重建中…" : "重建人物库" }}
        </button>
        <button
          class="mini-btn"
          :disabled="!persons.length || loading"
          title="勾选多个人物后批量合并到其他人物或删除"
          @click="enterPersonSelectMode"
        >
          ☑ 多选
        </button>
        <button class="btn pg-refresh-btn" @click="load">刷新</button>
      </template>
    </div>
    <div v-if="personSelectMode" class="viewer-pick-hint">
      多选模式：点击人物卡片勾选（可全选），再选择「合并到其他人物」或「删除人物」。
    </div>
    <div v-if="actionMsg" class="pg-action-msg">{{ actionMsg }}</div>

    <!-- 加载中 -->
    <div v-if="loading" class="pg-state">正在读取人物注册表…</div>

    <!-- 加载失败 -->
    <div v-else-if="loadError" class="pg-state pg-error">
      读取失败：{{ loadError }}
      <p class="pg-hint">人物库是本地 SQLite（应用数据目录下的 vcr-data/persons.db），可尝试重启应用后再打开本页。</p>
    </div>

    <!-- 空状态 -->
    <div v-else-if="!persons.length" class="pg-state">
      <p>暂无已识别的人物。</p>
      <p class="pg-hint">进入任意相册 → 「综合扫描」（勾选人脸识别）后，识别到的人物会自动登记在此。</p>
      <p class="pg-hint">人物按账号隔离：这里只显示当前登录账号相册里识别出的人。</p>
    </div>

    <!-- 人物卡片网格（FEAT-124：照片裁切封面 + 文字嵌入） -->
    <div v-else class="person-grid">
      <article
        v-for="p in persons"
        :key="p.id"
        class="person-card"
        :class="{ 'is-selected': personSelectMode && selectedPersons.has(p.id) }"
        :title="`${displayName(p)}（${p.id}）· ${p.photo_count} 张照片`"
      >
        <div
          class="pc-cover"
          role="button"
          tabindex="0"
          :aria-pressed="personSelectMode ? selectedPersons.has(p.id) : undefined"
          @click.stop="onPersonCardClick(p)"
          @keydown="onPersonCardKeydown($event, p)"
          @contextmenu.prevent="onAvatarContextMenu($event, p)"
          :title="personSelectMode ? '点击勾选 / 取消勾选该人物' : '点击查看该人物的照片；右键可更换头像'"
        >
          <img v-if="coverMap[p.id]" :src="coverMap[p.id]" class="pc-img" loading="lazy" alt="" />
          <span v-else class="pc-ph">{{ displayName(p).slice(0, 1) }}</span>
          <!-- 人物多选：勾选角标（与照片多选同一套视觉） -->
          <span
            v-if="personSelectMode"
            class="cell-check pc-check"
            :class="{ on: selectedPersons.has(p.id) }"
          >
            {{ selectedPersons.has(p.id) ? "✓" : "" }}
          </span>

          <!-- 文字嵌入：底部渐变上压姓名 + 张数 -->
          <div class="pc-cap">
            <template v-if="editingId === p.id">
              <input
                v-model="editingName"
                class="person-rename-input pc-rename"
                maxlength="50"
                placeholder="输入新名称"
                @click.stop
                @keyup.enter="saveRename(p)"
                @keyup.esc="stopRename"
                v-focus
              />
              <div class="pc-edit-actions" @click.stop>
                <button class="mini-btn ok" @click="saveRename(p)">保存</button>
                <button class="mini-btn" @click="stopRename">取消</button>
              </div>
            </template>
            <template v-else>
              <div class="pc-name">{{ p.name && p.name !== p.id ? p.name : "未命名" }}</div>
              <div class="pc-meta">
                <span class="mono pc-id">{{ p.id }}</span>
                <span class="pc-dot">·</span>
                {{ p.photo_count }} 张照片
              </div>
            </template>
          </div>

          <!-- hover 才浮出的工具：不抢封面的视觉（多选模式下隐藏，避免误触） -->
          <div v-if="editingId !== p.id && !personSelectMode" class="pc-tools" @click.stop>
            <button class="mini-btn" title="重命名" @click="startRename(p)">✎</button>
            <button
              class="mini-btn"
              title="合并到其他人物"
              @click="startMerge([p])"
            >
              ⇄
            </button>
          </div>
        </div>
      </article>
    </div>
    </template>

    <!-- ============ 视图 2：人物照片全页（FEAT-200：与分类/地点画廊同构的二级视图） ============ -->
    <template v-else>
      <div class="pg-detail-head">
        <button class="btn" @click="closePhotos">← 返回人物</button>
        <h2 class="pg-detail-title">{{ displayName(viewingPerson) }} 的照片</h2>
        <span class="pg-detail-count">{{ viewingPhotos.length }} / {{ personTotal }} 张</span>
        <!-- FEAT-095（R1）：矩阵格子缩放 -->
        <PhotoZoomBar
          ref="zoomBarRef"
          v-model="cellSize"
          :disabled="!viewingPhotos.length"
          @reset="resetCell"
        />
        <span class="pg-spacer"></span>
        <template v-if="selectMode">
          <!-- FEAT-096：三态全选复选框（空圈 → 打勾；全选后再点即取消全选） -->
          <SelectAllCheckbox
            :selected-count="selected.size"
            :total-count="viewingPhotos.length"
            @toggle="selectAllPhotos"
          />
          <!-- FEAT-095：多选批量归档 / 隐藏（针对照片，非相册整体） -->
          <button class="mini-btn" :disabled="!selected.size || photoActions.busy.value" @click="doArchive([...selected], true)">
            📦 归档（{{ selected.size }}）
          </button>
          <button class="mini-btn" :disabled="!selected.size || photoActions.busy.value" @click="doHide([...selected], true)">
            🔒 隐藏（{{ selected.size }}）
          </button>
          <!-- FEAT-187：选中照片一起送进创意工坊 -->
          <button
            class="mini-btn"
            :disabled="!selected.size"
            :title="selected.size ? `把选中的 ${selected.size} 张送到创意工坊` : '请先勾选照片'"
            @click="photoActions.openInWorkshop([...selected])"
          >🧰 工坊（{{ selected.size }}）</button>
          <!-- FEAT-239：多选导出 —— 复制地址清单 / 复制原图到指定文件夹 -->
          <button
            class="mini-btn"
            :disabled="!selected.size"
            :title="selected.size ? `复制这 ${selected.size} 张的照片地址到剪贴板` : '请先勾选照片'"
            @click="photoExport.copyPaths([...selected])"
          >📋 复制地址</button>
          <button
            class="mini-btn"
            :disabled="!selected.size || photoExport.busy.value"
            :title="selected.size ? `把这 ${selected.size} 张的原图复制到指定文件夹` : '请先勾选照片'"
            @click="photoExport.exportToFolder([...selected])"
          >📁 导出到文件夹</button>
          <button class="mini-btn danger" :disabled="!selected.size || deleting" @click="openDeleteDialog">
            🗑 删除选中（{{ selected.size }}）
          </button>
          <button class="mini-btn" @click="exitSelectMode">退出</button>
        </template>
        <button v-else class="mini-btn" @click="enterSelectMode">☑ 多选</button>
      </div>

      <!-- 头像挑选模式提示（由头像右键菜单「更换头像…」进入） -->
      <div v-if="avatarPickMode && !selectMode" class="viewer-pick-hint">
        正在更换封面：鼠标移到照片上点「设为头像」即可（选完自动关闭）
      </div>

      <div v-if="viewingLoading" class="pg-state">正在读取缩略图…</div>
      <div v-else-if="viewingError" class="pg-state pg-error">{{ viewingError }}</div>
      <div
        v-else
        class="pg-detail-grid"
        :style="{ gridTemplateColumns: `repeat(auto-fill, minmax(${cellSize}px, 1fr))` }"
        @wheel="onGridWheel"
      >
        <div
          v-for="(it, i) in viewingPhotos"
          :key="it.path"
          class="viewer-cell"
          :class="{ checked: selectMode && selected.has(it.path) }"
          @click="selectMode ? toggleSelect(it.path) : openPhoto(i)"
          @contextmenu.prevent.stop="onCellContextMenu($event, it.path)"
        >
          <img
            v-if="it.thumb"
            :src="photoThumbSrc(it)"
            class="viewer-photo"
            :title="`${it.path}\n右键可打分 / 标签 / 编辑 / 归档 / 隐藏 / 删除`"
            loading="lazy"
            alt=""
            draggable="false"
            @click.stop="selectMode ? toggleSelect(it.path) : openPhoto(i)"
          />
          <div v-else class="viewer-photo viewer-photo-missing" :title="`缩略图生成中或原图不可用：${it.path}`">🖼</div>
          <!-- FEAT-095：评分星标角标（与 PhotoGrid 一致，右键打分后即时反映） -->
          <span v-if="ratingOf(it.path) > 0" class="cell-rating" :title="`打分 ${ratingOf(it.path)} 星`">
            {{ "★".repeat(ratingOf(it.path)) }}
          </span>
          <!-- FEAT-095：归档 / 隐藏状态角标 -->
          <span v-if="photoActions.markStateOf(it.path)" class="cell-mark" :title="photoActions.markStateOf(it.path) === 'archived' ? '已归档' : '已隐藏'">
            {{ photoActions.markStateOf(it.path) === "archived" ? "📦" : "🔒" }}
          </span>
          <!-- FEAT-047：自选头像入口（多选模式下隐藏） -->
          <button
            v-if="!selectMode"
            class="viewer-set-avatar"
            :class="{ 'always-on': avatarPickMode }"
            title="设为该人物的头像"
            :disabled="settingAvatar === it.path"
            @click.stop="onSetAvatar(it.path)"
          >
            {{ settingAvatar === it.path ? "设置中…" : "设为头像" }}
          </button>
          <span v-if="selectMode" class="cell-check" :class="{ on: selected.has(it.path) }">
            {{ selected.has(it.path) ? "✓" : "" }}
          </span>
        </div>
      </div>
      <!-- FEAT-200：追加页哨兵（滚近底部 400px 自动热加载下一页） -->
      <div
        v-if="!viewingLoading && !viewingError && !personDone && viewingPhotos.length"
        ref="sentinelEl"
        class="pg-more-sentinel"
      >
        <span v-if="personLoadingMore" class="pg-more-tip">加载中…</span>
      </div>

      <!-- 原图看图器（启用删除 / 归档 / 隐藏按钮） -->
      <PhotoLightbox
        v-if="lightboxOpen"
        :photos="lightboxPhotos"
        :index="lightboxIndex"
        deletable
        markable
        :archived="currentMarkState(lightboxPhotos[lightboxIndex]?.path ?? '') === 'archived'"
        :hidden="currentMarkState(lightboxPhotos[lightboxIndex]?.path ?? '') === 'hidden'"
        @close="lightboxOpen = false"
        @delete="askDeleteCurrent"
        @archive="(p, m) => doArchive([p], m)"
        @hide="(p, m) => doHide([p], m)"
      />
    </template>

    <!-- 合并：选择目标人物弹窗（单人 / 多选批量共用） -->
    <Teleport to="body">
      <div v-if="mergingSources.length && !pendingTarget" class="merge-mask" @click.self="cancelMerge">
        <div class="merge-dialog glass-card" :style="surfaceStyle">
          <h4>将 {{ mergeSourceSummary }} 合并到…</h4>
          <p class="merge-tip">选择保留的目标人物；被并者的人脸与计数将全部转移。</p>
          <p v-if="mergingSources.length > 1" class="merge-src-names" :title="mergeSourceNames">
            待合并：{{ mergeSourceNames }}
          </p>
          <div class="merge-list">
            <button
              v-for="c in mergeCandidates"
              :key="c.id"
              class="merge-item"
              @click="pendingTarget = c"
            >
              <img v-if="avatarMap[c.id]" :src="avatarMap[c.id]" class="merge-avatar" alt="" />
              <span v-else class="merge-avatar merge-avatar-fallback">{{ displayName(c).slice(0, 1) }}</span>
              <span class="merge-name">{{ displayName(c) }}</span>
              <span class="mono merge-id">{{ c.id }}</span>
              <span class="merge-count">{{ c.face_count }} 张脸</span>
            </button>
            <p v-if="!mergeCandidates.length" class="merge-empty">没有其他人物可作为合并目标。</p>
          </div>
          <div class="merge-actions">
            <button class="btn" :disabled="mergingBusy" @click="cancelMerge">取消</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 合并二次确认 -->
    <ConfirmDialog
      :visible="!!pendingTarget && mergingSources.length > 0"
      title="合并人物"
      :message="
        pendingTarget && mergingSources.length
          ? mergingSources.length === 1
            ? `确定将 ${displayName(mergingSources[0])}（${mergingSources[0].face_count} 张脸）并入 ${displayName(pendingTarget)}（${pendingTarget.face_count} 张脸）吗？合并后不可自动拆分。`
            : `确定将 ${mergingSources.length} 位人物（${mergeSourceNames}，共 ${mergingSources.reduce((n, s) => n + s.face_count, 0)} 张脸）并入 ${displayName(pendingTarget)}（${pendingTarget.face_count} 张脸）吗？合并后不可自动拆分。`
          : ''
      "
      confirm-text="确认合并"
      :danger="false"
      @confirm="doMerge"
      @cancel="pendingTarget = null"
    />



    <!-- 人物页处理方式：从此人移除 / 移到其他人物 / 清除数据库记录 / 回收站 -->
    <PhotoDeleteDialog
      :paths="modeDialogPaths"
      context="person"
      :person-name="personLabel"
      :persons="reassignCandidates"
      :busy="deleting"
      @pick="pickMode"
      @reassign="pickReassign"
      @cancel="modeDialogPaths = null"
    />

    <!-- 人物列表多选：删除人物（仅记录删除 / 照片移入回收站） -->
    <PersonDeleteDialog
      :persons="personDeleteTargets"
      :busy="personBusy"
      @pick="handlePersonDelete"
      @cancel="personDeleteTargets = null"
    />

    <!-- FEAT-095（R8）：缩略图右键菜单（复用 PhotoActionMenu，人物画廊追加「设为头像」） -->
    <PhotoActionMenu
      :target="cellCtx"
      :extra-items="cellCtxExtra"
      :on-refresh="onCellCtxRefresh"
      :on-close="() => (cellCtx = null)"
    />

    <!-- 头像右键菜单：更换头像 / 恢复自动头像 / 合并 -->
    <ContextMenu
      v-if="ctxMenu"
      :items="ctxItems"
      :x="ctxMenu.x"
      :y="ctxMenu.y"
      @close="ctxMenu = null"
    />

    <!-- 重建人物库二次确认（危险操作：清空现有 P 编号与合并结果） -->
    <ConfirmDialog
      :visible="rebuildConfirm"
      title="重建人物库"
      :message="`将备份并清空人物库（现有 ${persons.length} 位人物的编号、改名与合并结果都会重置），同时清除全部人物头像缓存。\n换人脸识别模型后必须执行；完成后请到扫描面板对相册执行「全量扫描」重新识别人脸。\n备份文件与 persons.db 同目录（persons.db.bak-...），确认继续吗？`"
      confirm-text="确认重建"
      :danger="true"
      @confirm="doRebuild"
      @cancel="rebuildConfirm = false"
    />
  </div>
</template>
<style scoped>
.pg-wrap { min-width: 0; }

.pg-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}
.pg-summary {
  opacity: 0.75;
  font-size: 13px;
}
.pg-refresh-btn { padding: 4px 12px; font-size: 13px; }
/* 重建人物库入口：次要危险操作 */
.pg-rebuild-btn { padding: 4px 10px; font-size: 12px; }

.pg-action-msg {
  background: var(--color-primary-soft, #eef5ff);
  border: 1px solid color-mix(in srgb, var(--color-primary) 30%, transparent);
  color: var(--color-primary-text);
  border-radius: 8px;
  padding: 8px 12px;
  font-size: 13px;
  margin-bottom: 12px;
}
body.theme-dark .pg-action-msg {
  color: var(--color-link);
}

.pg-state {
  text-align: center;
  padding: 48px 20px;
  opacity: 0.8;
  color: inherit;
}
.pg-error { color: var(--color-danger); }
.pg-hint {
  opacity: 0.65;
  font-size: 13px;
  margin-top: 8px;
}

/* ── 人物卡：竖排大卡（FEAT-113 ⑦）─────────────────────────────────
   【为什么改】旧版是 176px 宽的**横排**卡：头像 64 + 间距 14 + 内边距 32
   = 110px 被占掉，名字只剩 66px 宽。而名字后面还挤着一个「✎」按钮，
   于是「妈妈」「爸爸」勉强能显示，一碰到「外婆（成都老宅）」这种就只剩
   “外婆（成…” —— 这就是“名字显示不全”的真正原因，**不是省略号写错了**。
   横排卡里再加宽也没用：名字区域是剩余空间，永远会被头像吃掉大半。

   改竖排后名字拿到整张卡的宽度，并允许折两行：名字是这张卡的主信息，
   宁可两行也不截断。列宽 176 → 196：一行少排一两张，换来名字可读。 */
.person-grid {
  display: grid;
  /* FEAT-124：卡片变成 4:5 照片封面，列宽抬到 176px（再小就看不出是谁） */
  grid-template-columns: repeat(auto-fill, minmax(176px, 1fr));
  grid-auto-flow: dense;
  gap: 18px 14px;
}

/* FEAT-124：人物卡 = 一张 4:5 的人脸裁切照片 + 文字嵌在照片底部。
   旧版是「圆头像 + 下方三行元信息」，头像只有 86px 且圆形裁掉了合影上下文；
   用户要的是「显示照片或照片的裁切」，所以封面改回照片，文字压上去。 */
.person-card {
  background: transparent;
  padding: 0;
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 0;
  text-align: left;
}

/* 封面：4:5 竖版，圆角由卡片自己给（与相册墙瓦片同一套观感） */
.pc-cover {
  position: relative;
  aspect-ratio: 4 / 5;
  border-radius: 10px;
  overflow: hidden;
  cursor: pointer;
  background: color-mix(in srgb, var(--c-fg) 10%, transparent);
  transition: transform var(--dur-1) ease, box-shadow var(--dur-2) ease;
}
.pc-cover:hover {
  transform: translateY(-2px);
  box-shadow: 0 8px 22px rgba(0, 0, 0, 0.28);
}
.pc-cover:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
}
/* 人物多选：选中描边 + 勾选角标（与照片多选同一视觉） */
.person-card.is-selected .pc-cover {
  outline: 3px solid rgba(76, 141, 255, 0.85);
  outline-offset: -3px;
}
.pc-check {
  left: 6px;
  top: 6px;
  z-index: 2;
}
.pc-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
/* 无封面（还没裁出来 / 人物无脸）→ 首字大号占位，不用灰块 */
.pc-ph {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 44px;
  font-weight: 650;
  color: color-mix(in srgb, var(--c-fg) 45%, transparent);
  background: color-mix(in srgb, var(--color-primary) 14%, transparent);
}

/* 文字嵌入：底部渐变让白字在任何照片上都读得出来 */
.pc-cap {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 26px 10px 9px;
  background: linear-gradient(transparent, rgba(0, 0, 0, 0.72));
  color: #fff;
  pointer-events: none;
}
.pc-cap > * {
  pointer-events: auto;
}
.pc-name {
  font-size: 13.5px;
  font-weight: 650;
  letter-spacing: -0.01em;
  line-height: 1.25;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  text-shadow: 0 1px 3px rgba(0, 0, 0, 0.5);
}
.pc-meta {
  margin-top: 2px;
  font-size: 11px;
  opacity: 0.82;
  display: flex;
  align-items: center;
  gap: 5px;
  font-variant-numeric: tabular-nums;
}
.pc-id {
  font-size: 10.5px;
  opacity: 0.9;
}
.pc-dot {
  opacity: 0.5;
}

/* hover 才浮出的工具条（不抢封面视觉） */
.pc-tools {
  position: absolute;
  top: 6px;
  right: 6px;
  display: flex;
  gap: 4px;
  opacity: 0;
  transition: opacity var(--dur-1) ease;
}
.pc-cover:hover .pc-tools,
.pc-cover:focus-within .pc-tools {
  opacity: 1;
}
.pc-tools .mini-btn {
  background: rgba(0, 0, 0, 0.45);
  color: #fff;
  border: 1px solid rgba(255, 255, 255, 0.25);
  border-radius: 999px;
  width: 24px;
  height: 24px;
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
}
.pc-tools .mini-btn:hover {
  background: rgba(0, 0, 0, 0.68);
}

/* 封面上的行内重命名 */
.pc-rename {
  width: 100%;
  box-sizing: border-box;
  font-size: 13px;
  padding: 3px 6px;
  border-radius: 6px;
}
.pc-edit-actions {
  display: flex;
  gap: 4px;
  margin-top: 5px;
}

.person-info { min-width: 0; width: 100%; }

.person-name-row {
  display: flex;
  align-items: flex-start;
  justify-content: center;
  gap: 4px;
  min-width: 0;
}
.person-name {
  font-size: 14px;
  font-weight: 600;
  /* 名字最多两行，**不用省略号**：宁可折行也不截断。
     overflow-wrap 处理超长无空格串（纯英文/ID），避免直接溢出卡片。 */
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
  line-height: 1.32;
  max-width: 100%;
}
/* 重命名按钮：命名是低频动作，不该和名字争视线。
   默认隐藏（占位保留，避免悬停时名字跳行），悬停/聚焦才出现。 */
.person-name-row .mini-btn {
  margin-top: 1px;
  flex-shrink: 0;
  opacity: 0;
  transition: opacity var(--dur-1) ease;
  pointer-events: none;
}
.person-card:hover .person-name-row .mini-btn,
.person-card:focus-within .person-name-row .mini-btn {
  opacity: 1;
  pointer-events: auto;
}
.mono { font-family: Consolas, Monaco, monospace; }
.person-id { font-size: 11px; color: var(--color-link); margin-top: 3px; opacity: 0.85; }
.person-date { font-size: 10.5px; opacity: 0.55; margin-top: 3px; font-variant-numeric: tabular-nums; }

.mini-btn {
  border: 1px solid currentColor;
  background: transparent;
  border-radius: 6px;
  font-size: 11px;
  padding: 2px 7px;
  cursor: pointer;
  color: inherit;
  transition: all var(--dur-2);
  flex-shrink: 0;
}
.mini-btn:hover { border-color: var(--color-link); color: var(--color-link); }
.mini-btn.ok { background: var(--color-primary); border-color: var(--color-primary); color: var(--color-on-primary); }
/* 合并按钮：竖排后占整行宽，也更好点 */
.merge-btn { margin-top: 4px; border: none; padding: 2px 4px; font-size: 10.5px; color: var(--fg-3); }

.person-rename-input {
  width: 100%;
  font-size: 13px;
  padding: 3px 8px;
  border: 1px solid var(--color-primary);
  border-radius: 6px;
  outline: none;
}
.person-edit-actions { display: flex; gap: 6px; margin-top: 6px; }

/* 合并选择弹窗 */
.merge-mask {
  position: fixed;
  inset: 0;
  z-index: 1100;
  background: rgba(0, 0, 0, 0.45);
  display: flex;
  align-items: center;
  justify-content: center;
}
.merge-dialog {
  background: transparent; /* 底色由 surfaceStyle(主题) 提供 */
  border-radius: 14px;
  padding: 20px 22px;
  width: min(420px, 92vw);
  max-height: 76vh;
  display: flex;
  flex-direction: column;
}
.merge-dialog h4 { margin: 0 0 6px; }
.merge-tip { font-size: 12px; opacity: 0.7; margin: 0 0 12px; }
.merge-list { overflow-y: auto; display: flex; flex-direction: column; gap: 8px; }
.merge-item {
  display: flex;
  align-items: center;
  gap: 10px;
  box-shadow: inset 0 0 0 1px rgba(128,138,158,.4);
  background: transparent;
  border-radius: 10px;
  padding: 8px 12px;
  cursor: pointer;
  text-align: left;
  transition: all var(--dur-2);
}
.merge-item:hover { border-color: var(--color-primary); background: color-mix(in srgb, var(--color-primary) 6%, transparent); }
.merge-avatar {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  object-fit: cover;
}
.merge-avatar-fallback {
  background: var(--color-primary);
  color: var(--color-on-primary);
  line-height: 34px;
  text-align: center;
  font-size: 15px;
}
.merge-name { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.merge-id { font-size: 11px; color: var(--color-link); }
.merge-count { margin-left: auto; font-size: 12px; opacity: 0.7; }
.merge-actions { margin-top: 14px; display: flex; justify-content: flex-end; }
.merge-src-names {
  font-size: 12px;
  opacity: 0.72;
  margin: -6px 0 10px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.merge-empty {
  margin: 0;
  padding: 14px 0;
  text-align: center;
  font-size: 12px;
  opacity: 0.65;
}

/* 人物头像：可点击进入照片查看 */
.person-avatar-wrap { cursor: pointer; }

/* ── FEAT-200：人物照片全页二级视图（原 760×580 弹窗已废弃） ───────────
   与分类/地点画廊同构：页面内 v-if 切换 + 「← 返回人物」。
   格子样式（viewer-photo / viewer-cell 等）沿用弹窗时代的选择器，
   这里只补页面级容器：不再内部滚动（交给页面滚动容器），所以
   不写 overflow-y / flex 撑满。 */
.pg-detail-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
  padding: 0 2px;
}
.pg-detail-title {
  margin: 0;
  font-size: 19px;
  font-weight: 700;
}
.pg-detail-count {
  font-size: 12.5px;
  opacity: 0.65;
  font-variant-numeric: tabular-nums;
}
.pg-spacer { flex: 1; }
.pg-detail-grid {
  /* 格子尺寸由 PhotoZoomBar 的 v-model 驱动（style 绑定在模板上），此处只给兜底值 */
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: 8px;
  align-content: start;
}
.viewer-cell { position: relative; }

/* FEAT-200：追加页哨兵（给一点高度，保证 IntersectionObserver 可靠触发） */
.pg-more-sentinel {
  display: flex;
  justify-content: center;
  align-items: center;
  min-height: 28px;
  padding: 6px 0 2px;
}
.pg-more-tip {
  font-size: 12px;
  opacity: 0.6;
}

/* FEAT-095：评分星标 / 归档隐藏角标 */
.cell-rating {
  position: absolute;
  left: 4px;
  top: 4px;
  font-size: 11px;
  color: #ffce3a;
  text-shadow: 0 1px 3px rgba(0, 0, 0, 0.8);
  pointer-events: none;
  z-index: 1;
}
.cell-mark {
  position: absolute;
  right: 4px;
  top: 4px;
  font-size: 12px;
  background: rgba(0, 0, 0, 0.45);
  border-radius: 5px;
  padding: 0 4px;
  pointer-events: none;
  z-index: 1;
}

/* 头像挑选模式提示条（由头像右键菜单「更换头像…」进入） */
.viewer-pick-hint {
  margin: -4px 0 10px;
  padding: 6px 10px;
  border-radius: 8px;
  font-size: 12px;
  background: color-mix(in srgb, var(--color-primary) 12%, transparent);
  border: 1px solid color-mix(in srgb, var(--color-primary) 35%, transparent);
  color: var(--color-primary-text);
}
body.theme-dark .viewer-pick-hint { color: var(--color-link); }
.mini-btn.danger {
  color: var(--color-danger-text);
  border-color: color-mix(in srgb, var(--color-danger-text) 50%, transparent);
}
.mini-btn.danger:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.viewer-cell.checked .viewer-photo {
  opacity: 0.55;
}
.viewer-cell.checked {
  outline: 3px solid rgba(76, 141, 255, 0.85);
  outline-offset: -3px;
  border-radius: 8px;
}
.cell-check {
  position: absolute;
  left: 6px;
  top: 6px;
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
  z-index: 1;
}
.cell-check.on {
  background: #4c8dff;
  border-color: #4c8dff;
}
/* FEAT-047：自选头像悬浮按钮 */
.viewer-set-avatar {
  position: absolute;
  left: 6px;
  right: 6px;
  bottom: 6px;
  padding: 4px 0;
  font-size: 11px;
  color: #fff;
  background: rgba(0, 0, 0, 0.55);
  border: 1px solid rgba(255, 255, 255, 0.35);
  border-radius: 6px;
  cursor: pointer;
  opacity: 0;
  transition: opacity var(--dur-2);
}
.viewer-cell:hover .viewer-set-avatar,
.viewer-set-avatar:focus-visible,
.viewer-set-avatar.always-on {
  opacity: 1;
}
.viewer-set-avatar:disabled {
  cursor: wait;
  opacity: 1;
}
.viewer-photo {
  width: 100%;
  aspect-ratio: 1;
  object-fit: cover;
  border-radius: 8px;
  cursor: zoom-in;
  transition: transform var(--dur-2);
  display: block;
  /* FEAT-095：格子可放大到 320px（> 缓存 256px）时不再放大，避免二次糊化 */
  image-rendering: auto;
}
.viewer-photo:hover { transform: scale(1.04); }
.viewer-photo-missing {
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 30px;
  opacity: 0.45;
  background: rgba(127, 127, 127, 0.1);
  cursor: default;
}
.viewer-photo-missing:hover { transform: none; }

</style>
