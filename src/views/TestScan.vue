<script setup lang="ts">
/**
 * 相册扫描分组工具页（原扫描测试工具；不落库）
 *
 * 流程：
 *   1. 选择文件夹（open dialog）→ 扫描：提取每张直接图片的时间（三级兜底）+ GPS 坐标
 *   2. 「解析地名」：GPS 聚类 → 本地省/市点面判断（离线秒回；未命中才联网）
 *   3. 视图切换：按时间（年→月）/ 按地点 查看识别结果，验证准确率
 *   4. 「按年·地点组织移动」：创建 {dir}/{年份}/{地点}/ 两级文件夹并移动照片（破坏性，需确认）
 *
 * FEAT-064 架构变更（两个用户反馈的问题）：
 *   ① **退出页面任务不消失**：任务状态由后端 `ScanJobState`（进程级）+ 前端
 *      `useScanTaskStore`（脱离组件）共同持有，页面卸载/路由切换都不中断；
 *      重新进入页面用 `get_scan_job` 快照即刻恢复进度与结果。
 *   ② **多线程 + 可调核数**：扫描走 rayon 线程池并行（`scan_test_photos_cancellable`），
 *      线程数在「⚙ 性能设置」里可调，并支持**按当前相册实测推荐最优值**。
 *
 * FEAT-239 改版（识别清单逐张化）：
 *   · 右侧「分组结果预览」汇总树换成**逐张识别清单表**：一行一张照片，
 *     列出照片地址 / 年份 / 经纬度 / 地点 / 待移动目录；地点可按 chip 筛选；
 *   · 口径纠正：没有拍摄时间的照片**照样会被移动**（进 `未知年份/`），
 *     旧界面写的「留在原目录 · 不移动」与后端实际行为不符（后端 test_scan.rs:492）；
 *   · 清单口径集中在 `utils/scanManifest.ts`（有单测钉住），与后端
 *     `organize_test_photos` 逐字一致（未知年份 / 无地点 / 非法字符替换）；
 *   · 「导出预览清单」改为导出逐张 TSV（Tab 分隔，可直接贴进 Excel）。
 *
 * FEAT-SCAN-2026-12 改版（按 redesign-2026-12/scan-tool-mockup 效果图）：
 *   · 引导压缩成一行步骤条；主操作与规则控件合并进「分组规则」卡的行式控件
 *     （rule-row：目录 / 递归 / 预览方式 / 目录名 / 冲突处理），脚条按当前步给出
 *     唯一主操作 —— 步骤语义不变，只是从“大卡+分步表单”折成“规则表+上下文脚条”；
 *   · 读数条按效果图五格重映射：待分组 / 已识别时间 / 已识别 GPS / 将建文件夹 /
 *     未知年份（alert）；
 *   · 保留：后台任务卡（FEAT-064）、组织移动报告、扫描结果明细表（收进可折叠卡）、
 *     性能设置弹窗、两种空态。
 */
import { computed, onBeforeUnmount, onMounted, onUnmounted, ref, shallowRef, toRef, watch } from "vue";
import { useRouter } from "vue-router";
import { convertFileSrc } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import AppHeader from "../components/ui/AppHeader.vue";
import type { TestPhoto } from "../types/photo";
import { useScanTaskStore } from "../stores/scanTask";
import { useNotify } from "../composables/useNotify";
import { useRememberedParams } from "../composables/useRememberedParams";
import { getThumbs } from "../utils/thumbQueue";
import ScanPerfSettings from "../components/ScanPerfSettings.vue";
import EmptyState from "../components/EmptyState.vue";
import PhotoLightbox from "../components/PhotoLightbox.vue";
import PhotoZoomBar from "../components/PhotoZoomBar.vue";
import ScanShell from "../components/scan/ScanShell.vue";
import ScanManifestTable from "../components/scan/ScanManifestTable.vue";
import ScanFolderTree from "../components/scan/ScanFolderTree.vue";
import ReadoutStrip, { type ReadoutItem } from "../components/ui/ReadoutStrip.vue";
import { scanModuleTabs } from "../utils/scanModuleTabs";
import { buildFolderTree, buildManifestRows, manifestStats, toManifestTsv } from "../utils/scanManifest";
import { copyTextToClipboard } from "../utils/clipboard";
const notify = useNotify();
const task = useScanTaskStore();
const router = useRouter();

/**
 * 本页点其他分区 tab：回到 Hub 并落到那块
 *
 * 本页是 `/scan` 的**路由型子页**，三个页内分区不在这页渲染，所以不能只切状态。
 * 用 `?tab=` 深链（与智慧相册同一套口径），Hub 会在挂载时读 query。
 */
function pickSection(key: string) {
  router.push({ path: "/scan", query: { tab: key } }).catch(() => {});
}

/** 目标文件夹路径 */
const dirPath = ref("");
/** 是否递归扫描子目录（小组件功能，用户可选；后续全局扫描沿用同一开关） */
const recursive = ref(false);
/** 视图模式：time=按时间（年→月） / place=按地点 */
const viewMode = ref<"time" | "place">("time");
/** 本地错误（启动校验/操作失败；任务自身的错误走 task.snapshot.error） */
const error = ref("");
/** 性能设置弹窗 */
const perfOpen = ref(false);
/** 「扫描结果明细」卡是否展开（默认展开，用户核识别率用的主入口） */
const detailOpen = ref(true);

/** 扫描结果（来自 store，脱离组件存活） */
const photos = computed(() => task.photos);
/** 运行中（后端权威状态） */
const running = computed(() => task.running);
/** 进度（优先实时事件，回落快照） */
const progress = computed(() => task.progress);
/** 状态条文案（含「后台执行中」提示） */
const statusText = computed(() => task.statusText);
/** 组织移动报告 */
const report = computed(() => task.organizeReport);
/** 任务错误 */
const jobError = computed(() => task.snapshot.error);

/** 页面挂载：恢复后端任务状态 + 注册事件/轮询（这是「退出后回来能续上」的入口） */
onMounted(async () => {
  await task.ensureListener();
  try {
    const snap = await task.refresh();
    // 恢复上次的目录与递归选项（任务挂在 store 上，切页面回来仍连续）
    if (snap.dir) {
      dirPath.value = snap.dir;
      recursive.value = snap.recursive;
    }
    if (snap.status === "running") {
      task.startPolling();
      notify.info(
        `${task.statusText}中…`,
        `任务在后台继续执行（${snap.threads} 线程），离开本页面不会中断`,
        4000,
      );
    }
  } catch (e) {
    console.warn("[test-scan] 恢复任务状态失败:", e);
  }
  // 有历史结果（已完成）→ 重新拉取照片列表以渲染分组
  await maybeLoadPhotos();
});

/** 卸载时只停轮询/事件，**不清任务状态** —— 这就是「退出后任务不消失」 */
onUnmounted(() => {
  task.dispose();
});

/**
 * 任务终态 → 自动拉取结果列表 / 提示 / 自动续跑解析地名
 *
 * 场景：用户在扫描跑着的时候切到别的页面，任务在后台完成了。此时页面重新挂载
 * 时 `refresh()` 已拿到终态，但照片列表还没拉（快照不含整表）；本 watch 负责补上。
 * 同时给一个 Toast 告知「后台那件事干完了」——否则用户可能不知道结果已就绪。
 *
 * 自动续跑（本次需求 R2）：扫描刚完成且有 GPS → 直接触发「解析地名」，
 * 不再要求用户回到页面手动点第 3 步。只认「running → done 且 phase=scan」
 * 这一种跃迁：用户点停止（cancelled）不续；resolve/organize 的完成不在此
 * 触发（避免自循环）；续跑被拒（如已有任务在跑）时静默放弃，按钮仍可手动点。
 */
watch(
  () => [task.snapshot.status, task.snapshot.finished_at, task.snapshot.phase] as const,
  async ([status, finishedAt, phase], prev) => {
    const [prevStatus, , prevPhase] = prev ?? [];
    if (status === "running") return;
    if (status === "idle") return;
    // 只在「刚进入终态」时触发（避免重复提示/重复拉取）
    if (prevStatus === status && prev?.[1] === finishedAt && prevPhase === phase) return;
    // 扫描刚完成且有 GPS → 自动接续解析地名
    if (status === "done" && phase === "scan" && prevStatus === "running") {
      await maybeLoadPhotos();
      const withGps = task.photos.filter((p) => p.lat !== null).length;
      if (withGps > 0 && !running.value) {
        notify.info(
          "扫描完成",
          `共 ${task.snapshot.photo_count} 张 · GPS ${withGps} 张，自动解析地名中…`,
          4000,
        );
        try {
          await resolvePlaces();
        } catch {
          /* 启动失败走 scanPhotos 同款错误态，不额外弹窗 */
        }
        return;
      }
    }
    await maybeLoadPhotos();
    const snap = task.snapshot;
    if (status === "done") {
      if (snap.phase === "organize") {
        const rep = snap.organize;
        notify.success(
          "组织移动完成",
          rep ? `已移动 ${rep.moved} 张${rep.conflict ? `，冲突跳过 ${rep.conflict}` : ""}` : "",
          5000,
        );
      } else if (snap.phase === "resolve") {
        notify.success("地名解析完成", `${snap.place_count} / ${snap.photo_count} 张有地点`, 5000);
      } else {
        notify.success("扫描完成", `共 ${snap.photo_count} 张`, 5000);
      }
    } else if (status === "failed") {
      notify.error("任务失败", snap.error);
    } else if (status === "cancelled") {
      notify.warning("任务已停止", "已处理部分结果保留", 4000);
    }
  },
);

/** 任务处于终态且有目录 → 拉取照片列表（快照不含整表） */
async function maybeLoadPhotos() {
  const snap = task.snapshot;
  if (!snap.dir) return;
  if (snap.status === "idle") return;
  // organize 阶段把照片**移走**了：此时再扫原目录只会得到 0 张（照片已在新文件夹），
  // 会把结果区清空、只留一份报告 —— 报告里已有完整统计，故不重扫。
  if (snap.phase === "organize") {
    task.photosLoaded = true;
    return;
  }
  // 扫描到 0 张时无需拉列表（空态文案由模板处理）
  if (snap.photo_count === 0) {
    task.photosLoaded = true;
    return;
  }
  try {
    await task.loadPhotos(snap.dir, snap.recursive);
  } catch (e) {
    console.warn("[test-scan] 加载结果列表失败:", e);
  }
}

/** 选择文件夹 */
async function browseDir() {
  const selected = await open({
    directory: true,
    multiple: false,
    title: recursive.value
      ? "选择要扫描的文件夹（递归子目录）"
      : "选择要扫描的文件夹（只扫直接图片，不递归子目录）",
  });
  if (typeof selected === "string") {
    dirPath.value = selected;
  }
}

/** 扫描：时间 + GPS 坐标（recursive 控制是否递归子目录；后台并行执行） */
async function scanPhotos() {
  if (running.value || !dirPath.value) return;
  error.value = "";
  try {
    await task.start("scan", dirPath.value, recursive.value);
    notify.info("扫描已开始", `后台并行执行（${task.threadsUsed} 线程），离开本页面不会中断`, 4000);
  } catch (e) {
    error.value = `扫描启动失败：${e}`;
  }
}

/** 解析地名：GPS 聚类 + 本地省/市优先（离线秒回，未命中联网兜底），逐张进度上报 */
async function resolvePlaces() {
  if (running.value || !dirPath.value) return;
  error.value = "";
  try {
    await task.start("resolve", dirPath.value, recursive.value);
    notify.info("地名解析已开始", "后台执行中，离开本页面不会中断", 4000);
  } catch (e) {
    error.value = `地名解析启动失败：${e}`;
  }
}

/** 按年·地点组织移动（破坏性操作，需确认） */
async function organizePhotos() {
  if (running.value || !dirPath.value || !photos.value.length) return;
  const hasPlace = photos.value.some((p) => p.place);
  const ok = await notify.confirm(
    "组织移动照片",
    (hasPlace ? "" : "将自动解析照片地点（本地省/市离线查询，秒回；未命中才联网）。\n\n") +
      "按「年份/地点」创建两级文件夹并移动照片到其中。\n" +
      "移动后原目录中照片将消失（可在新文件夹找到）。\n" +
      "确认执行移动？",
    { type: "danger", confirmText: "确认移动" },
  );
  if (!ok) return;
  error.value = "";
  try {
    await task.start("organize", dirPath.value, recursive.value);
    notify.info("组织移动已开始", "破坏性操作执行中，可在进度条查看", 4000);
  } catch (e) {
    error.value = `组织移动启动失败：${e}`;
  }
}

/** 停止当前任务（已处理部分保留） */
async function stopTask() {
  await task.cancel();
  notify.info("正在停止", "当前任务会尽快收敛，已处理部分结果保留", 3500);
}

/** 清除记录（回到空闲态） */
async function clearTask() {
  if (running.value) return;
  await task.clear();
}

/** 年份提取（兜底：无 shoot_time 用 GPS 日期不可得时按 undefined） */
function yearOf(p: TestPhoto): string {
  return p.year ?? "未知年份";
}

/** 按时间分组：年 → 月 → 照片 */
interface MonthGroup {
  month: string;
  photos: TestPhoto[];
}
interface YearGroup {
  year: string;
  months: MonthGroup[];
}
function groupByTime(): YearGroup[] {
  if (!photos.value.length) return [];
  const map = new Map<string, Map<string, TestPhoto[]>>();
  for (const p of photos.value) {
    const y = yearOf(p);
    const m = p.shoot_time ? p.shoot_time.slice(0, 7).replace("-", "年") + "月" : "未知月份";
    if (!map.has(y)) map.set(y, new Map());
    const mm = map.get(y)!;
    if (!mm.has(m)) mm.set(m, []);
    mm.get(m)!.push(p);
  }
  const out: YearGroup[] = [];
  for (const [y, months] of [...map.entries()].sort()) {
    const ms: MonthGroup[] = [];
    for (const [m, ps] of [...months.entries()].sort()) {
      ms.push({ month: m, photos: ps });
    }
    out.push({ year: y, months: ms });
  }
  return out;
}

/** 按地点分组：地点 → 照片（无地点排最后） */
function groupByPlace(): { place: string; photos: TestPhoto[] }[] {
  if (!photos.value.length) return [];
  const map = new Map<string, TestPhoto[]>();
  for (const p of photos.value) {
    const key = p.place ?? "无地点";
    if (!map.has(key)) map.set(key, []);
    map.get(key)!.push(p);
  }
  return [...map.entries()]
    .sort((a, b) => {
      if (a[0] === "无地点") return 1;
      if (b[0] === "无地点") return -1;
      return a[0].localeCompare(b[0], "zh");
    })
    .map(([place, ps]) => ({ place, photos: ps }));
}

/** 坐标格式化 */
function fmtCoord(p: TestPhoto): string {
  if (p.lat === null || p.lon === null) return "—";
  return `${Math.abs(p.lat).toFixed(4)}°${p.lat >= 0 ? "N" : "S"}, ${Math.abs(p.lon).toFixed(4)}°${p.lon >= 0 ? "E" : "W"}`;
}

/** 统计 */
const stats = computed(() => {
  const ps = photos.value;
  return {
    total: ps.length,
    withTime: ps.filter((p) => p.shoot_time).length,
    withGps: ps.filter((p) => p.lat !== null).length,
    withPlace: ps.filter((p) => p.place).length,
  };
});

/* ══════════════════════════════════════════════════════════════════════════
   扫描结果卡片墙（pageDesign 改版）：表格 → 缩略图卡 + 地点筛选 + 灯箱
   ──────────────────────────────────────────────────────────────────────────
   核对识别率本质是「看图认地方」：表格里一行文件名不如一张缩略图直观。
   结构复用 JunkPanel / DedupePanel 的成熟范式：
   · 视口内才排队取缩略图（thumbQueue 全局限流，rootMargin 400px 预取）
   · 地点 chip 筛选（仪器化读数：chip = 可点计数，全部/各地点/未识别）
   · PhotoZoomBar 缩格子（Ctrl+滚轮同步；档位记忆跨会话）
   · PhotoLightbox 大图核对（序列 = 当前筛选后的可见集）
   ══════════════════════════════════════════════════════════════════════════ */

/** 缩略图（path → 后端缩略图文件路径；渲染时统一 convertFileSrc） */
const thumbs = shallowRef<Record<string, string>>({});
/** 已入过队的 path（滚动来回不重复请求） */
const thumbsRequested = new Set<string>();

/** 按帧合并缩略图到达：几千张时逐张写 thumbs 会 O(n²) 拷贝 */
let pendingPairs: [string, string][] = [];
let thumbFrame = 0;
function flushThumbs() {
  thumbFrame = 0;
  if (!pendingPairs.length) return;
  const next = { ...thumbs.value };
  for (const [path, thumb] of pendingPairs) next[path] = thumb;
  pendingPairs = [];
  thumbs.value = next;
}
function onThumbPair(path: string, thumb: string) {
  pendingPairs.push([path, thumb]);
  if (thumbFrame) return;
  thumbFrame = requestAnimationFrame(flushThumbs);
}

/** 结果卡全部同属「无相册上下文」（albumId=0：后端按路径 hash 落缓存，不依赖相册） */
async function loadThumbsFor(paths: string[]) {
  const need = paths.filter((p) => p && !thumbsRequested.has(p));
  if (!need.length) return;
  for (const p of need) thumbsRequested.add(p);
  try {
    const pairs = await getThumbs(0, need, onThumbPair);
    // 兜底：回调之外再合并一次返回值（BUG-2026-1203-002 同款第二道防线）
    if (pairs.length) {
      const next = { ...thumbs.value };
      for (const [path, thumb] of pairs) {
        if (thumb) next[path] = thumb;
      }
      thumbs.value = next;
    }
  } catch {
    /* 取不到不阻塞：卡片回落首字占位 */
  }
}

let thumbIo: IntersectionObserver | null = null;
/** 已挂观察器的节点（函数式 ref 每次重渲染重跑，按节点去重） */
const observedNodes = new WeakSet<Element>();

function ensureThumbObserver(): IntersectionObserver | null {
  if (typeof IntersectionObserver === "undefined") return null;
  if (thumbIo) return thumbIo;
  thumbIo = new IntersectionObserver(
    (entries) => {
      const need: string[] = [];
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        const p = (e.target as HTMLElement).dataset.path;
        thumbIo?.unobserve(e.target);
        if (p) need.push(p);
      }
      if (need.length) void loadThumbsFor(need);
    },
    { rootMargin: "400px 0px" },
  );
  return thumbIo;
}

function setCardEl(path: string, el: unknown) {
  const node = (el as { $el?: unknown } | null)?.$el ?? el;
  if (!(node instanceof Element)) return;
  if (observedNodes.has(node)) return;
  observedNodes.add(node);
  node.setAttribute("data-path", path);
  ensureThumbObserver()?.observe(node);
}

onBeforeUnmount(() => {
  thumbIo?.disconnect();
  thumbIo = null;
  if (thumbFrame) cancelAnimationFrame(thumbFrame);
});

function thumbSrc(path: string): string {
  const t = thumbs.value[path];
  return t ? convertFileSrc(t) : "";
}

/* ---------------- 地点筛选（chip 条） ----------------
 * 解析完成后用户最常问的是「XX 地方拍的都有哪些」：chip = 可点读数。
 * 「全部」= 不筛；「未识别」聚合 place 为空的照片（含无 GPS）。
 */
const placeFilter = ref<string>("");

const PLACE_UNKNOWN = "__unknown__";

/** 地点 chip：按张数降序，「未识别」固定排最后 */
const placeChips = computed(() => {
  const counts = new Map<string, number>();
  for (const p of photos.value) {
    const key = p.place ?? PLACE_UNKNOWN;
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  const named = [...counts.entries()]
    .filter(([k]) => k !== PLACE_UNKNOWN)
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "zh"));
  const unknown = counts.get(PLACE_UNKNOWN) ?? 0;
  const chips = named.map(([place, count]) => ({ key: place, label: place, count }));
  if (unknown > 0) chips.push({ key: PLACE_UNKNOWN, label: "未识别", count: unknown });
  return chips;
});

/** 筛选后的可见集（明细表与卡片墙、灯箱序列共用） */
const visiblePhotos = computed(() => {
  if (!placeFilter.value) return photos.value;
  if (placeFilter.value === PLACE_UNKNOWN) return photos.value.filter((p) => !p.place);
  return photos.value.filter((p) => p.place === placeFilter.value);
});

function togglePlaceFilter(key: string) {
  placeFilter.value = placeFilter.value === key ? "" : key;
}

/* ---------------- 格子缩放（与 JunkPanel 同款：档位记忆 + Ctrl+滚轮） ---------------- */
const GRID_CELL_DEFAULT = 148;
const rememberedCell = useRememberedParams(
  "grid_scan_tool",
  { cellSize: GRID_CELL_DEFAULT },
  { clamp: { cellSize: [96, 320] } },
);
const cellSize = toRef(rememberedCell.params, "cellSize");
/** 双击复位（PhotoZoomBar 的 @reset；当前档位等于默认时无事发生） */
function resetCell() {
  if (cellSize.value !== GRID_CELL_DEFAULT) rememberedCell.resetToDefault();
}
const zoomBarRef = ref<InstanceType<typeof PhotoZoomBar> | null>(null);
/** Ctrl+滚轮调整格子尺寸（preventDefault 拦住 WebView2 页面缩放） */
function onGridWheel(e: WheelEvent) {
  if (!e.ctrlKey) return;
  e.preventDefault();
  zoomBarRef.value?.stepGear(e.deltaY < 0 ? 1 : -1);
}

/* ---------------- 大图预览（复用全站灯箱；序列 = 当前筛选可见集） ---------------- */
const previewOpen = ref(false);
const previewIndex = ref(0);
const previewPhotos = computed(() => visiblePhotos.value.map((p) => ({ path: p.path })));

function openPreview(path: string) {
  const idx = visiblePhotos.value.findIndex((p) => p.path === path);
  previewIndex.value = idx < 0 ? 0 : idx;
  previewOpen.value = true;
}

/* 结果清空 / 重扫时关灯箱（否则在旧列表上翻页） */
watch(
  () => photos.value.length,
  (n) => {
    if (n === 0) previewOpen.value = false;
  },
);

/** 拍摄时间短格式（卡片信息行；mono + tabular-nums 口径） */
function fmtTime(p: TestPhoto): string {
  return p.shoot_time ? p.shoot_time.slice(0, 16).replace("T", " ") : "无时间";
}

/* ══════════════════════════════════════════════════════════════════════════
   逐张识别清单（FEAT-239）：把「组织移动」将要发生的事**逐张**画出来
   ──────────────────────────────────────────────────────────────────────────
   旧版是「年份 → 地点」的汇总树（每行一个文件夹 + 张数）。用户要的是
   另一件事：「这张照片会被移到哪去？」—— 所以清单改成**逐张一行**：
   照片地址 / 年份 / 经纬度 / 地点 / 待移动目录。

   口径不在这里算，全在 `utils/scanManifest.ts`（那里有单测钉住）——
   关键是「待移动目录」必须与后端 `organize_test_photos` 逐字一致：
   无拍摄时间 → `未知年份/`，无地点 → `无地点/`，地点里的 Windows 非法
   字符 → `_`。

   ⚠️ 口径纠正（旧版界面说错了）：**没有拍摄时间的照片照样会被移动**，
   进 `{根}/未知年份/{地点}/`（后端 `test_scan.rs:492`）。旧界面写的是
   「留在原目录 · 不移动」，那是在对用户许一个后端并不兑现的承诺。
   ══════════════════════════════════════════════════════════════════════════ */

/** 清单行（已算好去向；口径见 utils/scanManifest.ts） */
const manifestRows = computed(() => buildManifestRows(dirPath.value, photos.value));

/** 清单统计（读数条用；folderCount 含「未知年份」那批，因为后端真的会建那个目录） */
const manifestStat = computed(() => manifestStats(manifestRows.value, stats.value.total));

/**
 * 文件夹树（年 → 地点）：将要创建的两级文件夹
 *
 * 从**清单行**推导而不是另算一遍 —— 这样树里画的文件夹与清单里写的
 * 「待移动目录」必然一致，两处口径不会打架（见 utils/scanManifest.ts）。
 */
const folderTree = computed(() => buildFolderTree(manifestRows.value));

/**
 * 导出识别清单 → 复制到剪贴板（FEAT-239：逐张明细，替掉旧的年份·地点汇总）
 *
 * 为什么是剪贴板而不是「另存 .txt」：项目只装了 dialog 插件（写文件需要
 * tauri-plugin-fs，属新增依赖，确认不引入）。复制后粘贴到任意文本文件即为清单。
 *
 * 格式用 TSV（Tab 分隔）：地点里本身带逗号与反斜杠，逗号分隔会被引号规则搞乱；
 * Tab 在路径与地点里都不会出现，粘进 Excel 直接分列。
 */
async function exportPreviewList() {
  if (!manifestRows.value.length) return;
  const s = stats.value;
  const lines: string[] = [
    "栖影 · 扫描识别清单（只读扫描，未移动任何文件）",
    `导出时间：${new Date().toLocaleString("zh-CN", { hour12: false })}`,
    `扫描目录：${dirPath.value || "（未选择）"}`,
    "分层方式：{年份}/{地点} · 冲突处理：同名跳过，不覆盖",
    `合计 ${s.total} 张 · 将建 ${manifestStat.value.folderCount} 个文件夹 · 全部 ${s.total} 张都会被移动`,
    "",
    toManifestTsv(manifestRows.value),
  ];
  const ok = await copyTextToClipboard(lines.join("\r\n"));
  if (ok) {
    notify.success("识别清单已复制", "已复制到剪贴板，可粘贴到文本文件或 Excel 保存", 4000);
  } else {
    notify.error("复制失败", "剪贴板不可用，请确认窗口处于前台后重试");
  }
}

/** 读数条（stacked 五格）：待分组 / 时间 / GPS / 将建文件夹 / 未知年份 */
const statItems = computed<ReadoutItem[]>(() => {
  const s = stats.value;
  const m = manifestStat.value;
  return [
    { label: "待分组照片", value: s.total, unit: "张", foot: "所选目录内的图片" },
    {
      label: "已识别时间",
      value: s.withTime,
      unit: "张",
      foot: m.unknownYear > 0 ? `三级兜底提取 · 缺失 ${m.unknownYear} 张` : "三级兜底提取拍摄时间",
    },
    {
      label: "已识别 GPS",
      value: s.withGps,
      unit: "张",
      foot: s.withGps > 0 ? `地名解析 ${s.withPlace} 张` : "可用于按地点分组",
    },
    {
      label: "将建文件夹",
      value: m.folderCount,
      unit: "个",
      foot: "两级 · 年份 / 地点",
    },
    {
      label: "未知年份",
      value: m.unknownYear,
      unit: "张",
      foot: "无时间信息 · 进「未知年份」文件夹",
      tone: m.unknownYear > 0 ? "alert" : "mute",
    },
  ];
});

/* ---------------- 外壳（ScanShell）用的页头 ---------------- */
const panelTabs = computed(() => scanModuleTabs());
const panelStatus = computed(() => {
  const st = task.snapshot.status;
  if (st === "running") return statusText.value;
  if (st === "done") return "已完成";
  if (st === "failed") return "任务失败";
  /* 类型真实值是 `cancelled`（src/types/photo.ts 的 ScanJobStatus），
     不是 “stopped” —— 之前这里写错，整个分支永远不成立（vue-tsc 报 TS2367）。 */
  if (st === "cancelled") return "已停止";
  return "";
});
const panelStatusTone = computed<"info" | "ok" | "danger" | "neutral">(() => {
  const st = task.snapshot.status;
  if (st === "running") return "info";
  if (st === "done") return "ok";
  if (st === "failed") return "danger";
  return "neutral";
});
const panelMeta = computed(() => {
  const parts: string[] = [];
  if (dirPath.value) parts.push(dirPath.value.split(/[\\/]/).pop() || dirPath.value);
  parts.push(recursive.value ? "递归子目录" : "仅当前目录");
  if (task.threadsUsed) parts.push(`${task.threadsUsed} 线程`);
  return parts.join(" · ");
});

/** 速率/剩余时间展示（运行中才有意义） */
const rateText = computed(() => {
  const p = progress.value;
  if (!running.value || !p || !p.rate) return "";
  const eta = p.eta_sec;
  const etaStr =
    eta == null
      ? ""
      : eta < 60
        ? ` · 剩余约 ${Math.ceil(eta)} 秒`
        : ` · 剩余约 ${Math.ceil(eta / 60)} 分钟`;
  return `${p.rate.toFixed(0)} 张/秒${etaStr}`;
});

/** 进度条标题 */
const phaseLabel = computed(() => {
  const ph = progress.value?.phase ?? task.phase;
  if (ph === "scan") return "🔍 扫描中";
  if (ph === "resolve") return "📍 解析地名";
  if (ph === "organize") return "📁 组织移动";
  return "";
});

/* 页头只读尾巴：运行中显示速率与剩余时间，否则留白。
   定义在 rateText 之后 —— computed 的 getter 是惰性求值，但模块级 `const`
   仍然是 TDZ：定义在 rateText 之前会在首次求值时直接抛 ReferenceError。 */
const panelTail = computed(() => rateText.value);

/* ══════════════════════════════════════════════════════════════════════════
   四步引导（FEAT-SCAN-2026-12）：步骤语义保留，形态压缩
   ──────────────────────────────────────────────────────────────────────────
   ① 选目录 → ② 扫描提取 → ③ 解析地名 → ④ 组织移动 的串联关系不变；
   步骤条压成一行，只标注「当前在哪、哪些已完成」；每步的唯一主操作挪进
   左卡脚条（foot-bar），跟当前步的上下文走。第 4 步的危险预览由右卡
   「分组结果预览」树承担 —— 比原来的四个数字更接近真实结果。
   ══════════════════════════════════════════════════════════════════════════ */

/** 步骤定义：done 由真实状态推导，不是手点的假进度 */
interface GuideStep {
  key: 1 | 2 | 3 | 4;
  title: string;
  /** 这一步在做什么 */
  what: string;
  /** 做完会发生什么 / 下一步是什么 */
  then: string;
}

const STEPS: GuideStep[] = [
  {
    key: 1,
    title: "选目录",
    what: "选一个装有照片的文件夹（可递归子目录）。",
    then: "扫描后会把每张图的时间与 GPS 坐标提出来，不写库、不动文件。",
  },
  {
    key: 2,
    title: "扫描提取",
    what: "读取文件时间与 GPS（三级兜底），得到可核对的识别结果。",
    then: "扫完可在下方按年·月或按地点预览，先确认识别准不准。",
  },
  {
    key: 3,
    title: "解析地名",
    what: "把 GPS 坐标离线反查成省 / 市，未命中才联网。",
    then: "拿到地名后才能按「年份 / 地点」建文件夹。",
  },
  {
    key: 4,
    title: "组织移动",
    what: "按「{年份}/{地点}」建两级文件夹，并把照片移进去。",
    then: "破坏性操作：移动后原目录里就没有了，执行前会二次确认。",
  },
];

/** 当前处在第几步 —— 全部由真实业务状态推导 */
const currentStep = computed<1 | 2 | 3 | 4>(() => {
  if (!dirPath.value) return 1;
  if (!photos.value.length) return 2;
  if (!stats.value.withPlace) return 3;
  return 4;
});

/** 每一步是否已完成（步骤条画勾用） */
const stepDone = computed<Record<1 | 2 | 3 | 4, boolean>>(() => ({
  1: !!dirPath.value,
  2: photos.value.length > 0,
  3: stats.value.withPlace > 0,
  /* 第 4 步不存在“已完成”的稳定信号（移动完可以再移一次），
     所以只有拿到组织报告才算走完了一轮。 */
  4: !!report.value,
}));

/** 为什么第 3 步可能是灰的（要把原因写出来，不能只灰着） */
const resolveBlockedReason = computed(() => {
  if (!photos.value.length) return "先完成第 2 步扫描";
  if (!stats.value.withGps) return "这次扫描没有读到任何 GPS，无法解析地名";
  return "";
});

/**
 * 第 4 步的结果预览：真实分组数 + 会被移动的张数
 *
 * ⚠️ `movable` 是**全部张数**，不是「有拍摄时间的张数」——
 * 后端 `organize_test_photos` 会把没有拍摄时间的照片也移进 `未知年份/`
 * （`test_scan.rs:492`）。旧版这里写的是 `withTime`，等于告诉用户
 * 「有时间的才动」，与后端行为不符；现在统一成「全部都会动」。
 */
const organizePreview = computed(() => {
  const groups = groupByTime();
  const withTime = stats.value.withTime;
  const noTime = stats.value.total - withTime;
  const places = new Set(
    photos.value.map((p) => p.place).filter((x): x is string => !!x),
  );
  return {
    years: groups.length,
    months: groups.reduce((n, g) => n + g.months.length, 0),
    places: places.size,
    movable: stats.value.total,
    noTime,
  };
});
</script>

<template>
  <div class="scan-tool-page">
    <!-- 顶部主页导航：与 /scan 同一层，给本页一个「← 主页」出口。
         分区 tab 仍在面板内部（ScanShell），这里不重复画。 -->
    <AppHeader title="扫描入库" icon="🗂️" />

    <div class="scan-tool-canvas">
      <!-- 组件面板外壳：页头（身份+状态+只读尾巴）→ tab 条 → 读数条 → 内容。
           与 /scan 三个分区共用同一个 ScanShell，所以四块长得一样。 -->
      <ScanShell
    title="图片扫描"
    :status="panelStatus"
    :status-tone="panelStatusTone"
    :meta="panelMeta"
    desc="只读扫描：把所选文件夹里的图片时间与 GPS 提出来，按年·地点分组给你核对；确认后再用「组织移动」整理到两级文件夹。"
    :tail="panelTail"
    :tabs="panelTabs"
    active="tool"
    @pick="pickSection"
  >
    <template #readout>
      <ReadoutStrip :items="statItems" layout="stacked" />
    </template>

    <section class="tool-body">
      <!-- ═══ ① 步骤条：一行四步 + 当前步说明 ════════════════════════════
           主操作不再各自占一行：四个步骤的入口都收进左卡脚条，
           这里只负责「现在在哪一步、为什么」。 -->
      <div class="step-strip slip">
        <ol class="stepper" aria-label="扫描分组流程">
          <li
            v-for="s in STEPS"
            :key="s.key"
            class="step"
            :class="{
              'is-done': stepDone[s.key] && currentStep !== s.key,
              'is-current': currentStep === s.key,
              'is-todo': currentStep < s.key,
            }"
            :aria-current="currentStep === s.key ? 'step' : undefined"
          >
            <span class="step-dot">
              <svg v-if="stepDone[s.key] && currentStep !== s.key" viewBox="0 0 24 24"
                   fill="none" stroke="currentColor" stroke-width="2.6"
                   stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M5 12.6 9.6 17.2 19 7.4" />
              </svg>
              <template v-else>{{ s.key }}</template>
            </span>
            <span class="step-title">{{ s.title }}</span>
            <span v-if="currentStep === s.key" class="step-now">当前</span>
          </li>
        </ol>
        <div class="step-brief">
          <p class="step-what">
            <b>第 {{ currentStep }} 步 · {{ STEPS[currentStep - 1].title }}</b>
            —— {{ STEPS[currentStep - 1].what }}
          </p>
          <p class="step-then">{{ STEPS[currentStep - 1].then }}</p>
        </div>
      </div>

      <!-- ② 任务状态（FEAT-064：状态/进度/线程数/停止；退出页面回来仍可见） -->
      <div v-if="task.snapshot.status !== 'idle'" class="dp-card job-card" :class="{ 'job-running': running }">
        <div class="job-head">
          <span class="job-status" :class="`st-${task.snapshot.status}`">
            <span v-if="running" class="job-dot" />
            {{ statusText }}
          </span>
          <span v-if="task.threadsUsed" class="job-threads">{{ task.threadsUsed }} 线程</span>
          <span v-if="running" class="job-bg-tip">后台执行中 · 可安全离开本页面</span>
          <span class="foot-sp" />
          <button v-if="running" class="btn btn-stop btn-sm" @click="stopTask">■ 停止</button>
        </div>

        <template v-if="progress && progress.total > 0">
          <div class="progress-track">
            <div
              class="progress-fill"
              :class="{ 'fill-done': progress.current >= progress.total }"
              :style="{ width: task.percent + '%' }"
            />
          </div>
          <div class="progress-msg">
            <span class="progress-file" :title="progress.file_name">
              <b class="progress-phase">{{ phaseLabel }}</b>
              {{ progress.file_name || "—" }}
            </span>
            <span class="progress-count">
              {{ progress.current }} / {{ progress.total }}（{{ task.percent }}%）
            </span>
          </div>
          <div class="progress-sub">
            <span class="progress-result">{{ progress.message }}</span>
            <span v-if="rateText" class="progress-rate">{{ rateText }}</span>
          </div>
        </template>
      </div>

      <p v-if="error" class="scan-error">{{ error }}</p>
      <p v-if="jobError && task.snapshot.status === 'failed'" class="scan-error">
        任务失败：{{ jobError }}
      </p>

      <!-- ═══ ③ 分组规则（置顶横条）+ 分组结果预览（置下全宽） ═══════════════
           用户反馈：左右双栏在宽屏下右侧被拉得太散、左侧大片留白，
           而「设置」只有三行控件却占了半屏。改成**上下排布**：
           设置收成一条横杠置顶（目录 / 递归 / 预览方式并排），
           下面的文件夹树占满整宽 —— 树的每行本来就是「地名 + 完整路径 + 张数」，
           宽一点才读得舒服。 -->
      <div class="rule-grid">
        <!-- 上：分组规则（横条：一行一件事） -->
        <section class="dp-card rule-card" aria-label="分组规则">
          <div class="dp-card-head">
            <div class="ch-main">
              <span class="card-title">分组规则</span>
              <span class="card-meta">只读扫描 · 不写库 · 不动文件</span>
            </div>
            <div class="ch-side">
              <button
                v-if="task.snapshot.status !== 'idle' && !running"
                class="iconbtn"
                type="button"
                aria-label="清除记录"
                title="清除本次记录，回到空闲态"
                @click="clearTask"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
                     stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M4.5 6.5h15" />
                  <path d="M9.5 6.5V5a1.2 1.2 0 0 1 1.2-1.2h2.6A1.2 1.2 0 0 1 14.5 5v1.5" />
                  <path d="M6.5 6.5 7.3 19a1.5 1.5 0 0 0 1.5 1.4h6.4a1.5 1.5 0 0 0 1.5-1.4l.8-12.5" />
                </svg>
              </button>
              <button
                class="iconbtn is-bordered"
                type="button"
                aria-label="性能设置"
                title="扫描线程数 / 按当前相册实测推荐"
                @click="perfOpen = true"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
                     stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <circle cx="12" cy="12" r="3.2" />
                  <path d="M12 2.8v2.6M12 18.6v2.6M2.8 12h2.6M18.6 12h2.6M5.5 5.5l1.8 1.8M16.7 16.7l1.8 1.8M18.5 5.5l-1.8 1.8M7.3 16.7l-1.8 1.8" />
                </svg>
              </button>
            </div>
          </div>

          <!-- 设置项并排一行（窄窗折行） -->
          <div class="rule-rows">
            <div class="rule-row">
              <span class="rule-label">扫描目录</span>
              <input
                v-model="dirPath"
                class="rule-input"
                placeholder="输入文件夹路径，或点右侧选择"
                :disabled="running"
                aria-label="要扫描的文件夹路径"
                @keyup.enter="scanPhotos"
              />
              <button
                class="iconbtn is-bordered"
                type="button"
                aria-label="选择文件夹"
                title="选择文件夹…"
                :disabled="running"
                @click="browseDir"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
                     stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M3.5 7A2.5 2.5 0 0 1 6 4.5h3.1a2 2 0 0 1 1.6.8l1 1.4H18A2.5 2.5 0 0 1 20.5 9.2V17A2.5 2.5 0 0 1 18 19.5H6A2.5 2.5 0 0 1 3.5 17z" />
                </svg>
              </button>
            </div>

            <div class="rule-row is-compact">
              <span class="rule-label">递归子目录</span>
              <span class="seg-mini" role="group" aria-label="是否递归子目录">
                <button type="button" :class="{ 'is-on': recursive }" :disabled="running" @click="recursive = true">开</button>
                <button type="button" :class="{ 'is-on': !recursive }" :disabled="running" @click="recursive = false">关</button>
              </span>
            </div>

            <div class="rule-row is-compact">
              <span class="rule-label">预览方式</span>
              <span class="seg-mini" role="group" aria-label="预览分组方式">
                <button
                  type="button"
                  :class="{ 'is-on': viewMode === 'time' }"
                  title="同时控制下方「扫描结果明细」的分组方式"
                  @click="viewMode = 'time'"
                >
                  按时间
                </button>
                <button
                  type="button"
                  :class="{ 'is-on': viewMode === 'place' }"
                  title="同时控制下方「扫描结果明细」的分组方式"
                  @click="viewMode = 'place'"
                >
                  按地点
                </button>
              </span>
            </div>
          </div>

          <!-- 目录名 / 冲突处理两行静态只读控件已删（用户反馈：没法输入、没啥用）——
               分层 {年份}/{地点} 与「同名跳过」语义由步骤条第 4 步、预览树路径、
               导出清单共同覆盖，不再占规则卡两行。 -->

          <!-- 脚条：左边是当前上下文的读数，右边是当前步的唯一主操作 -->
          <div class="foot-bar">
            <span class="foot-read">
              <template v-if="running">{{ statusText }} · 已处理部分保留</template>
              <template v-else-if="!dirPath">先选择一个装有照片的文件夹</template>
              <template v-else-if="!photos.length && task.snapshot.status === 'done'">
                没扫到图片：确认目录含图片，或打开递归子目录
              </template>
              <template v-else-if="!photos.length">选好目录后点「开始扫描」（只读，不写库）</template>
              <template v-else-if="currentStep === 3 && resolveBlockedReason">{{ resolveBlockedReason }}</template>
              <template v-else-if="currentStep === 3">
                已扫 <b>{{ stats.total }}</b> 张 · GPS <b>{{ stats.withGps }}</b> 张
              </template>
              <template v-else>
                <b>{{ manifestStat.yearCount }}</b> 个年份 ·
                <b>{{ manifestStat.folderCount }}</b> 个文件夹 ·
                <b>{{ organizePreview.movable }}</b> 张将被移动
              </template>
            </span>
            <span class="foot-sp" />
            <template v-if="running">
              <button class="btn btn-stop btn-sm" @click="stopTask">■ 停止</button>
            </template>
            <template v-else>
              <!-- 第 1/2 步：扫描（第 2 步含「扫了但 0 张」的重扫） -->
              <button
                v-if="!photos.length"
                class="btn btn-primary btn-sm"
                :disabled="!dirPath"
                :title="dirPath ? '扫描所选文件夹，提取时间与 GPS' : '请先选一个文件夹'"
                @click="scanPhotos"
              >
                {{ task.snapshot.status === 'done' ? "重新扫描" : "开始扫描这一批 →" }}
              </button>
              <!-- 第 3 步：解析地名（可选步：已有地点时允许跳过直接分组） -->
              <template v-else-if="currentStep === 3">
                <button
                  v-if="stats.withPlace"
                  class="btn btn-sm"
                  :disabled="running"
                  title="直接按年份分组（地点归入未知）"
                  @click="organizePhotos"
                >
                  跳过分组预览
                </button>
                <button
                  class="btn btn-primary btn-sm"
                  :disabled="!stats.withGps"
                  :title="stats.withGps ? 'GPS 聚类 → 本地省/市离线判断，未命中才联网' : '这次扫描没有 GPS 坐标'"
                  @click="resolvePlaces"
                >
                  解析地名 →
                </button>
              </template>
              <!-- 第 4 步：危险操作（右卡已给完整预览，执行前仍二次确认） -->
              <button
                v-else-if="currentStep === 4"
                class="btn btn-danger-soft btn-sm"
                :disabled="!photos.length || !dirPath"
                title="按「年份/地点」建两级文件夹并移动照片（破坏性，执行前会二次确认）"
                @click="organizePhotos"
              >
                按年·地点组织移动
              </button>
            </template>
          </div>
        </section>

        <!-- 下：最终文件夹树（将要创建的两级文件夹）—— 全宽 -->
        <section class="dp-card" aria-label="分组结果预览">
          <div class="dp-card-head">
            <div class="ch-main">
              <span class="card-title">分组结果预览</span>
              <span class="card-meta">
                {{ folderTree.length }} 年 · {{ manifestStat.folderCount }} 个目标文件夹
              </span>
            </div>
            <div class="ch-side">
              <span v-if="photos.length" class="dp-tag is-on">待确认</span>
              <span v-else class="dp-tag">未扫描</span>
            </div>
          </div>

          <!-- 文件夹树：年 → 地点两级（从清单行推导，与清单同源） -->
          <ScanFolderTree :tree="folderTree" class="folder-tree" />

          <div class="foot-bar">
            <span class="foot-read">
              {{
                photos.length
                  ? "预览与实际移动一致 · 全部照片都会被移动"
                  : "扫描后这里会显示将要创建的文件夹"
              }}
            </span>
            <span class="foot-sp" />
            <button
              class="dp-mini"
              :disabled="!photos.length"
              title="复制识别清单到剪贴板（可粘贴到文本文件或 Excel 保存）"
              @click="exportPreviewList"
            >
              导出预览清单
            </button>
          </div>
        </section>
      </div>

      <!-- ④ 移动报告 -->
      <div v-if="report" class="dp-card">
        <div class="dp-card-head">
          <div class="ch-main">
            <span class="card-title">组织移动报告</span>
            <span v-if="report.cancelled" class="card-meta">用户中途停止 · 以下为已处理部分统计</span>
          </div>
          <div class="ch-side">
            <span class="dp-tag" :class="{ 'is-on': !report.cancelled }">已移动 {{ report.moved }} 张</span>
          </div>
        </div>
        <div class="report-stats">
          <span class="kpi">总数 <b>{{ report.total }}</b></span>
          <span class="kpi ok">已移动 <b>{{ report.moved }}</b></span>
          <span class="kpi warn">冲突跳过 <b>{{ report.conflict }}</b></span>
          <span class="kpi warn">无时间 <b>{{ report.no_time }}</b></span>
          <span class="kpi warn">无地点 <b>{{ report.no_place }}</b></span>
          <span class="kpi err">失败 <b>{{ report.failed }}</b></span>
        </div>
        <p class="report-root">目标：{{ report.target_root }}</p>
        <details class="folder-detail">
          <summary>创建的文件夹（{{ report.folders.length }}）</summary>
          <ul class="folder-list">
            <li v-for="f in report.folders" :key="f">{{ f }}</li>
          </ul>
        </details>
      </div>

      <!-- ⑤ 结果区：卡片墙（pageDesign 改版）—— 看图核对识别率，
           地点 chip 筛选 + 格子缩放 + 灯箱大图；按月分组视图保留为次选 -->
      <div v-if="photos.length" class="dp-card results-card">
        <div class="dp-card-head">
          <div class="ch-main">
            <span class="card-title">扫描结果明细</span>
            <span class="card-meta">
              共 {{ stats.total }} 张 · 有时间 {{ stats.withTime }} · GPS {{ stats.withGps }} · 有地点 {{ stats.withPlace }}
            </span>
          </div>
          <div class="ch-side">
            <!-- 格子缩放（Ctrl+滚轮同步；双击滑条恢复默认，与 PhotoGrid 同款） -->
            <PhotoZoomBar
              v-if="viewMode === 'time'"
              ref="zoomBarRef"
              v-model="cellSize"
              :min="96"
              :max="320"
              :disabled="!photos.length"
              @reset="resetCell"
            />
            <span class="seg-mini" role="group" aria-label="明细分组方式">
              <button type="button" :class="{ 'is-on': viewMode === 'time' }" @click="viewMode = 'time'">卡片</button>
              <button type="button" :class="{ 'is-on': viewMode === 'place' }" @click="viewMode = 'place'">分组</button>
            </span>
            <button class="dp-mini" type="button" @click="detailOpen = !detailOpen">
              {{ detailOpen ? "收起" : "展开" }}
            </button>
          </div>
        </div>

        <!-- 地点筛选 chip（解析后才有地点可筛；chip = 可点读数，计数 tabular-nums） -->
        <div v-if="stats.withPlace > 0 && placeChips.length > 1" class="place-chips" role="group" aria-label="按地点筛选">
          <button
            class="pc-chip"
            :class="{ 'is-on': placeFilter === '' }"
            @click="placeFilter = ''"
          >
            <span class="pc-label">全部</span>
            <span class="pc-n">{{ stats.total }}</span>
          </button>
          <span class="pc-sp" />
          <button
            v-for="c in placeChips"
            :key="c.key"
            class="pc-chip"
            :class="{ 'is-on': placeFilter === c.key, 'is-unknown': c.key === PLACE_UNKNOWN }"
            :title="c.key === PLACE_UNKNOWN ? '无 GPS 或反查未命中的照片' : `只看「${c.label}」的照片`"
            @click="togglePlaceFilter(c.key)"
          >
            <span class="pc-label">{{ c.label }}</span>
            <span class="pc-n">{{ c.count }}</span>
          </button>
        </div>

        <div v-if="detailOpen" class="results-scroll">
          <!-- 卡片墙（默认）：缩略图 + 时间 + 地点，整卡点开灯箱 -->
          <template v-if="viewMode === 'time'">
            <div
              class="photo-grid"
              :style="{ gridTemplateColumns: `repeat(auto-fill, minmax(${cellSize}px, 1fr))` }"
              @wheel="onGridWheel"
            >
              <div
                v-for="p in visiblePhotos"
                :key="p.path"
                :ref="(el) => setCardEl(p.path, el)"
                class="ph-card"
                :title="`${p.file_name}\n${fmtTime(p)}\n${fmtCoord(p)}\n点击看大图`"
                @click="openPreview(p.path)"
              >
                <span class="ph-thumb">
                  <img v-if="thumbSrc(p.path)" :src="thumbSrc(p.path)" alt="" loading="lazy" />
                  <span v-else class="ph-noimg">{{ p.file_name.slice(0, 1).toUpperCase() }}</span>
                  <span v-if="p.place" class="ph-place">{{ p.place }}</span>
                </span>
                <span class="ph-main">
                  <span class="ph-name" :title="p.path">{{ p.file_name }}</span>
                  <span class="ph-time">{{ fmtTime(p) }}</span>
                </span>
              </div>
            </div>
            <p v-if="!visiblePhotos.length" class="group-empty">没有符合当前地点筛选的照片</p>
          </template>

          <!-- 分组视图（次选）：按年·月表格 / 按地点表格（原表格保留，核对数字用） -->
          <div v-else class="group-list">
            <template v-if="viewMode === 'place' && placeFilter">
              <p class="group-empty">
                当前筛选：<b>{{ placeFilter === PLACE_UNKNOWN ? "未识别" : placeFilter }}</b> ·
                {{ visiblePhotos.length }} 张（切回「卡片」看图）
              </p>
            </template>
            <template v-for="g in groupByTime()" :key="g.year">
              <section v-for="m in g.months" :key="g.year + m.month" class="group">
                <h3 class="group-title">
                  {{ g.year }} · {{ m.month }}
                  <span class="group-n">{{ m.photos.length }} 张</span>
                </h3>
                <table class="photo-table">
                  <thead>
                    <tr>
                      <th scope="col">文件名</th>
                      <th scope="col">拍摄时间</th>
                      <th scope="col">GPS 坐标</th>
                      <th scope="col">地点</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="p in m.photos" :key="p.path">
                      <td class="p-name" :title="p.path">{{ p.file_name }}</td>
                      <td class="p-time">{{ p.shoot_time ?? "—" }}</td>
                      <td class="p-coord">{{ fmtCoord(p) }}</td>
                      <td class="p-place">{{ p.place ?? "—" }}</td>
                    </tr>
                  </tbody>
                </table>
              </section>
            </template>
            <section v-if="viewMode === 'place'" class="group">
              <h3 class="group-title">📍 按地点 <span class="group-n">{{ groupByPlace().length }} 个地点</span></h3>
              <table class="photo-table">
                <thead>
                  <tr>
                    <th scope="col">地点</th>
                    <th scope="col">张数</th>
                    <th scope="col">代表文件</th>
                    <th scope="col">GPS 坐标示例</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="g in groupByPlace()" :key="g.place">
                    <td class="p-name">{{ g.place }}</td>
                    <td class="p-time">{{ g.photos.length }}</td>
                    <td class="p-coord" :title="g.photos[0].path">{{ g.photos[0].file_name }}</td>
                    <td class="p-place">{{ fmtCoord(g.photos[0]) }}</td>
                  </tr>
                </tbody>
              </table>
            </section>
            <p v-if="!groupByTime().length" class="group-empty">没有符合当前地点筛选的照片</p>
          </div>
        </div>
      </div>

      <!-- ⑦ 识别清单（全宽，最末）：逐张一行 —— 地址 / 年份 / 经纬度 / 地点 / 待移动目录。
           放在最下面是因为它是**核对用**的明细（几千行），不该跟上面的
           规则卡/文件夹预览/卡片墙抢同一屏空间；用户想核对时往下滚即可。 -->
      <div v-if="photos.length" class="dp-card manifest-card">
        <div class="dp-card-head">
          <div class="ch-main">
            <span class="card-title">识别清单</span>
            <span class="card-meta">
              {{ manifestRows.length }} 张 · 每行一张照片的识别结果与待移动目录
            </span>
          </div>
          <div class="ch-side">
            <span class="dp-tag is-on">与实际移动一致</span>
          </div>
        </div>

        <ScanManifestTable
          :rows="manifestRows"
          :root="dirPath"
          class="manifest-table"
        />
      </div>

      <!-- ⑥ 空态：未开始 / 扫到 0 张，两种原因文案不同 -->
      <EmptyState
        v-else-if="!running && !error && task.snapshot.status === 'idle'"
        icon="📁"
        title="选一个文件夹开始"
        description="扫描只读不落库：把所选文件夹里的图片时间与 GPS 提出来，按年·地点分组给你核对识别结果；确认无误再用「组织移动」整理到 {年份}/{地点} 两级文件夹。"
      />
      <EmptyState
        v-else-if="!running && task.snapshot.status === 'done' && task.snapshot.photo_count === 0"
        icon="🔍"
        title="扫描完成，但没发现图片"
        :description="
          recursive
            ? '请确认所选文件夹及其子目录下含有图片。'
            : '本功能只扫描所选文件夹下的直接图片（不递归子目录）：请确认照片直接放在该文件夹中，或把「递归子目录」切到开。'
        "
      />
    </section>

    <!-- 性能设置弹窗（Teleport 到 body，避免被页面容器裁剪） -->
    <Teleport to="body">
      <div v-if="perfOpen" class="perf-mask" @click.self="perfOpen = false">
        <div class="perf-dialog" role="dialog" aria-label="扫描性能设置">
          <div class="perf-head">
            <h3>⚙ 扫描性能设置</h3>
            <button class="btn btn-sm" aria-label="关闭" @click="perfOpen = false">✕</button>
          </div>
          <ScanPerfSettings :dir="dirPath" :recursive="recursive" />
        </div>
      </div>
    </Teleport>

    <!-- 大图核对（与时间线 / 废片清理 / 去重面板同一个灯箱；序列 = 当前筛选可见集） -->
    <PhotoLightbox
      v-if="previewOpen"
      :photos="previewPhotos"
      :index="previewIndex"
      @close="previewOpen = false"
    />
  </ScanShell>
    </div>
  </div>
</template>

<style scoped>
/* ---- 页面壳：顶栏一行 + 一整块面板占满剩余高度 ---- */
.scan-tool-page {
  display: flex;
  flex-direction: column;
  height: 100vh;
  box-sizing: border-box;
  color: var(--fg);
}
.scan-tool-canvas {
  flex: 1;
  min-height: 0;
  display: flex;
  padding: 12px 16px 16px;
  box-sizing: border-box;
}
.scan-tool-canvas > * {
  flex: 1;
  min-height: 0;
}
@media (max-width: 900px) {
  .scan-tool-canvas {
    padding: 10px 12px 12px;
  }
}

/* ---- 正文容器 ----
   ⚠️ **不要写 `flex: 1` + `min-height: 0`**（FEAT-239 修掉的踩坑）：
   本层是 .scan-body（flex 列 + overflow-y:auto）里的**内容块**。写 flex:1 会让
   它被压成 .scan-body 的高度，于是里面的卡片（.dp-card 默认 overflow:visible）
   各自被压扁、内容溢出画到下一张卡上 —— 表现为「分组规则」标题与上方任务卡的
   「解析地名 完成」叠字、结果卡只有 28px 高却盖住下面的清单卡。

   正确做法：正文块按**自然高度**排版（flex: none），滚动交给 .scan-body。
   这样每张卡都拿到自己的真实高度，页面自然往下延伸。 */
.tool-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: none;
  min-height: 0;
}

/* 直接子卡片一律不参与压缩（内容多高卡就多高） */
.tool-body > .dp-card {
  flex: none;
}

/* 空态允许收缩（EmptyState 自带 72px 大 padding，矮窗下不收会把
   规则卡/预览卡挤到互相叠压；收缩后由 .scan-body 统一滚动） */
.tool-body > :deep(.empty-state) {
  flex: none;
  min-height: 0;
  padding-top: 40px;
  padding-bottom: 40px;
}

/* ---- 卡片：纸片面 + 细边（材质只由最外层 ScanShell 承担） ---- */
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
.dp-tag.is-danger {
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
}

/* ---- ① 步骤条（一行） ---- */
.step-strip {
  flex: none;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 14px;
  border-radius: 12px;
}
.stepper {
  display: flex;
  align-items: center;
  gap: 0;
  margin: 0;
  padding: 0;
  list-style: none;
}
.step {
  position: relative;
  flex: 1;
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
/* 连线：每段的后半截（最后一个不画） */
.step:not(:last-child)::after {
  content: "";
  flex: 1;
  height: 1.5px;
  margin: 0 8px;
  background: var(--rule);
  min-width: 12px;
}
.step.is-done::after {
  background: var(--brand-line);
}
.step-dot {
  width: 22px;
  height: 22px;
  border-radius: 999px;
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: var(--fg-2);
  background: transparent;
  box-shadow: inset 0 0 0 1.5px var(--rule);
  transition: background 0.2s ease, color 0.2s ease, box-shadow 0.2s ease;
}
.step-dot svg {
  width: 12px;
  height: 12px;
}
/* 已完成：琥珀实底 + 勾（勾用 on-brand 深墨保证对比） */
.step.is-done .step-dot {
  color: var(--on-brand);
  background: var(--brand);
  box-shadow: none;
}
/* 当前步：琥珀实底 + 外圈光晕，一眼看出在哪 */
.step.is-current .step-dot {
  color: var(--on-brand);
  background: var(--brand);
  box-shadow: 0 0 0 4px var(--brand-soft);
}
.step-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.step.is-current .step-title {
  color: var(--fg);
  font-weight: 680;
}
.step.is-done .step-title {
  color: var(--fg-2);
}
/* “当前”小标签：与 tab 的选中角标同一口径 */
.step-now {
  flex: none;
  height: 15px;
  padding: 0 5px;
  border-radius: 4px;
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.02em;
  display: inline-flex;
  align-items: center;
  color: var(--brand-ink);
  background: var(--brand-soft);
}
.step-brief {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 8px 11px;
  border-radius: 8px;
  background: var(--hover);
  border-left: 2px solid var(--brand-line);
}
.step-what {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--fg-2);
}
.step-what b {
  color: var(--fg);
  font-weight: 680;
}
.step-then {
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--fg-2);
}

/* ---- ③ 规则（置顶横条）+ 预览（置下全宽） ----
   ⚠️ 上下排布，不左右（用户反馈：宽屏下右栏被拉得太散、左侧大片留白，
   而设置只有三行控件却占了半屏）。
   规则条本身也别再撑高度：设置项并排一行，窄窗才折行。 */
.rule-grid {
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: none;
}

/* 设置项并排：目录占剩余宽度，两个分段控件按内容宽 */
.rule-rows {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 20px;
}
.rule-row {
  display: grid;
  grid-template-columns: 74px minmax(0, 1fr) 28px;
  align-items: center;
  gap: 9px;
  flex: 1 1 340px;
  min-width: 0;
}
/* 紧凑项（分段控件）：标签 + 控件，按内容宽，不占剩余空间 */
.rule-row.is-compact {
  grid-template-columns: auto auto;
  flex: 0 0 auto;
}
.rule-row + .rule-row {
  border-top: 1px solid var(--rule);
}
.rule-rows .rule-row + .rule-row {
  border-top: none;
}
.rule-label {
  font-size: 11.5px;
  color: var(--fg-2);
  white-space: nowrap;
}
.rule-input {
  height: 29px;
  min-width: 0;
  padding: 0 9px;
  border: 1px solid var(--rule);
  border-radius: 8px;
  background: var(--hover);
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11.5px;
  color: var(--fg);
  outline: none;
}
.rule-input::placeholder {
  color: var(--fg-2);
  font-family: inherit;
}
.rule-input:focus-visible {
  border-color: var(--brand);
  box-shadow: 0 0 0 2px var(--brand-soft);
}
.rule-input:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.field {
  display: flex;
  align-items: center;
  gap: 7px;
  height: 29px;
  padding: 0 9px;
  border-radius: 8px;
  border: 1px solid var(--rule);
  background: var(--hover);
  font-size: 12px;
  color: var(--fg);
  min-width: 0;
}
.field .mono {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11.5px;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.field.is-static {
  color: var(--fg-2);
}
.seg-mini {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  border: 1px solid var(--rule);
  background: var(--hover);
  flex: none;
}
.seg-mini button {
  display: inline-flex;
  align-items: center;
  height: 23px;
  padding: 0 9px;
  border: none;
  border-radius: 6px;
  background: transparent;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--fg-2);
  white-space: nowrap;
  cursor: pointer;
}
.seg-mini button:hover:not(.is-on):not(:disabled) {
  color: var(--fg);
}
.seg-mini button.is-on {
  color: var(--brand-ink);
  background: var(--brand-soft);
  font-weight: 660;
}
.seg-mini button:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

/* 图标按钮（规则卡页角：性能设置 / 清除记录 / 选择目录） */
.iconbtn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--fg-2);
  cursor: pointer;
  flex: none;
}
.iconbtn:hover:not(:disabled) {
  color: var(--fg);
  background: var(--hover);
}
.iconbtn.is-bordered {
  border: 1px solid var(--rule);
}
.iconbtn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.iconbtn svg {
  width: 14px;
  height: 14px;
}

/* ---- 文件夹树（置下全宽卡） ----
   树自带内部滚动（.ft-tree overflow-y:auto），外层只给 flex:1 + min-height。
   全宽后每行能同时放下「地名 + 完整路径 + 张数」，路径不再被截断。 */
.folder-tree {
  flex: 1;
  min-height: 320px;
  min-width: 0;
}

/* ---- 底部：识别清单（全宽卡） ----
   清单是**核对用**的明细（几千行），放在最下面独占一整行；
   它自带内部滚动（ScanManifestTable 的 .mt-scroll 有 max-height）。 */
.manifest-card {
  flex: none;
  min-height: 0;
}
.manifest-table {
  min-width: 0;
}

/* ---- 脚条（两卡共用）：读数 + 主操作 ---- */
.foot-bar {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  padding-top: 10px;
  margin-top: auto;
  border-top: 1px solid var(--rule);
  flex-wrap: wrap;
}
.foot-read {
  font-size: 11.5px;
  color: var(--fg-2);
  white-space: nowrap;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.foot-read b {
  color: var(--fg);
  font-weight: 660;
  font-variant-numeric: tabular-nums;
}
.foot-sp {
  flex: 1;
}
.dp-mini {
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 10px;
  border: 1px solid var(--rule);
  border-radius: 7px;
  background: transparent;
  color: var(--fg-2);
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
  flex: none;
}
.dp-mini:hover:not(:disabled) {
  color: var(--fg);
  background: var(--hover);
}
.dp-mini:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* ---- 任务卡 ---- */
.job-card {
  padding: 12px 16px;
}
.job-running {
  border-color: color-mix(in srgb, var(--brand) 45%, transparent);
}
.job-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.job-status {
  font-size: 12.5px;
  font-weight: var(--fw-em);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--fg);
}
.job-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--brand);
  animation: job-pulse 1.2s ease-in-out infinite;
}
@keyframes job-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.3;
  }
}
@media (prefers-reduced-motion: reduce) {
  .job-dot {
    animation: none;
  }
}
.st-running {
  color: var(--brand-ink);
}
.st-done {
  color: var(--color-ok-vivid);
}
.st-failed {
  color: var(--c-danger);
}
.st-cancelled {
  color: var(--color-warn-text);
}
.job-threads {
  font-size: 11.5px;
  color: var(--fg-2);
  border: 1px solid var(--rule);
  border-radius: 6px;
  padding: 1px 7px;
}
.job-bg-tip {
  font-size: 11.5px;
  color: var(--color-ok-vivid);
}

/* ---- 进度条 ---- */
.progress-track {
  height: 8px;
  margin-top: 10px;
  background: color-mix(in srgb, var(--fg) 12%, transparent);
  border-radius: 4px;
  overflow: hidden;
}
.progress-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--brand), var(--brand-line));
  border-radius: 4px;
  transition: width var(--dur-3) ease;
}
.progress-fill.fill-done {
  background: var(--color-ok-vivid);
}
.progress-msg {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-top: 6px;
  font-size: 12px;
}
.progress-phase {
  color: var(--brand-ink);
  margin-right: 6px;
}
.progress-file {
  color: var(--fg);
  font-family: var(--font-mono, ui-monospace, monospace);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.progress-count {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 12px;
  color: var(--fg-2);
  white-space: nowrap;
}
.progress-sub {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-top: 4px;
  font-size: 11.5px;
}
.progress-result {
  color: var(--fg-2);
}
.progress-rate {
  color: var(--color-ok-vivid);
  font-family: var(--font-mono, ui-monospace, monospace);
  white-space: nowrap;
}

/* ---- 按钮：全站 .btn 基础上做本页的尺寸收敛 ---- */
.btn {
  padding: 7px 15px;
  min-height: 34px;
  border-radius: 8px;
  border: 1px solid var(--rule);
  background: transparent;
  color: var(--fg);
  cursor: pointer;
  font-size: 12.5px;
  transition:
    background var(--dur-2),
    color var(--dur-2),
    border-color var(--dur-2);
}
.btn:hover:not(:disabled):not(.btn-primary):not(.btn-danger-soft):not(.btn-stop) {
  border-color: color-mix(in srgb, var(--brand) 55%, transparent);
  background: var(--hover);
}
.btn-primary {
  background: var(--brand);
  color: var(--on-brand);
  border-color: var(--brand);
  font-weight: var(--fw-em);
}
.btn-primary:hover:not(:disabled) {
  background: var(--brand-line);
}
/* 两段式危险动作：软红面（移入的是照片，可后悔的程度低于删除，
   但仍是破坏性移动 —— 用危险色提醒，不用实红吓人） */
.btn-danger-soft {
  background: color-mix(in srgb, var(--c-danger) 10%, transparent);
  color: var(--c-danger);
  border-color: color-mix(in srgb, var(--c-danger) 32%, transparent);
  font-weight: 660;
}
.btn-danger-soft:hover:not(:disabled) {
  background: color-mix(in srgb, var(--c-danger) 16%, transparent);
  border-color: color-mix(in srgb, var(--c-danger) 42%, transparent);
}
.btn-stop {
  background: color-mix(in srgb, var(--color-warn-text) 15%, transparent);
  color: var(--color-warn-text);
  border-color: color-mix(in srgb, var(--color-warn-text) 45%, transparent);
}
.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.btn-sm {
  padding: 4px 10px;
  min-height: 28px;
  font-size: 11.5px;
}

/* ---- 错误条 ---- */
.scan-error {
  color: var(--c-danger);
  background: color-mix(in srgb, var(--c-danger) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--c-danger) 35%, transparent);
  border-radius: 8px;
  padding: 10px 14px;
  margin: 0;
  font-size: 12.5px;
  white-space: pre-wrap;
}

/* ---- 移动报告 ---- */
.report-stats {
  display: flex;
  gap: 18px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.report-stats .kpi {
  font-size: 12px;
  color: var(--fg-2);
}
.report-stats .kpi b {
  font-size: 15px;
  color: var(--fg);
  font-variant-numeric: tabular-nums;
}
.report-stats .ok b {
  color: var(--color-ok-vivid);
}
.report-stats .warn b {
  color: var(--color-warn-text);
}
.report-stats .err b {
  color: var(--c-danger);
}
.report-root {
  color: var(--fg-2);
  font-size: 11.5px;
  margin: 6px 0;
  font-family: var(--font-mono, ui-monospace, monospace);
}
.folder-detail {
  margin: 8px 0 0;
}
.folder-detail summary {
  cursor: pointer;
  color: var(--brand-ink);
  font-size: 12.5px;
}
.folder-list {
  max-height: 180px;
  overflow-y: auto;
  margin: 8px 0 0;
  padding-left: 20px;
  font-size: 11.5px;
  color: var(--fg-2);
  font-family: var(--font-mono, ui-monospace, monospace);
}

/* ---- 明细表卡 ---- */
.results-scroll {
  display: flex;
  flex-direction: column;
  gap: 12px;
  max-height: 520px;
  overflow-y: auto;
  overscroll-behavior: contain;
}

/* ---- 分组与表格 ---- */
.group-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.group {
  border: 1px solid var(--rule);
  border-radius: 12px;
  background: var(--hover);
  padding: 12px 14px;
}
.group-title {
  margin: 0 0 8px;
  font-size: 13.5px;
  color: var(--fg);
  display: flex;
  align-items: baseline;
  gap: 8px;
}
.group-n {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
}
.month-block {
  margin-bottom: 10px;
}
.month-title {
  margin: 0 0 6px;
  font-size: 12px;
  font-weight: 400;
  color: var(--fg-2);
}

/* ---- 地点筛选 chip（仪器化读数语汇，与 JunkPanel 的规则 chip 同骨架）----
   chip = 可点读数：计数 tabular-nums；选中琥珀面墨；「未识别」chip 虚线退档。 */
.place-chips {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.pc-sp {
  flex: 1;
}
.pc-chip {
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
  max-width: 220px;
  transition: background 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}
.pc-chip:hover:not(.is-on) {
  color: var(--fg);
  background: var(--hover);
}
.pc-chip.is-on {
  color: var(--brand-ink);
  background: var(--brand-soft);
  border-color: color-mix(in srgb, var(--brand) 45%, transparent);
}
.pc-chip.is-on .pc-label {
  font-weight: 660;
}
.pc-chip.is-unknown {
  border-style: dashed;
}
.pc-label {
  font-weight: 570;
  overflow: hidden;
  text-overflow: ellipsis;
}
.pc-n {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  font-weight: 640;
  opacity: 0.78;
}

/* ---- 卡片墙（pageDesign：缩略图为主体，信息压在下方，整卡可点）---- */
.photo-grid {
  display: grid;
  gap: 10px;
  align-content: start;
  padding: 2px;
}
.ph-card {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 6px;
  border-radius: 10px;
  border: 1px solid var(--rule);
  background: color-mix(in srgb, var(--fg) 2%, transparent);
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
  /* 上千张结果：视屏外卡跳过布局与绘制（JunkPanel 同款参数） */
  content-visibility: auto;
  contain-intrinsic-size: auto calc((v-bind(cellSize) * 0.75px) + 46px);
}
.ph-card:hover {
  background: var(--hover);
  border-color: color-mix(in srgb, var(--brand) 40%, var(--rule));
}
.ph-thumb {
  position: relative;
  display: block;
  width: 100%;
  aspect-ratio: 4 / 3;
  border-radius: 7px;
  overflow: hidden;
  background: var(--hover);
  box-shadow: inset 0 0 0 1px var(--rule);
}
.ph-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.ph-noimg {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  font-size: 18px;
  font-weight: 600;
  color: color-mix(in srgb, var(--fg) 40%, transparent);
}
/* 地点角标：有地点才出现 —— 识别率一眼可核对（文字通道，不只靠颜色） */
.ph-place {
  position: absolute;
  left: 6px;
  right: 6px;
  bottom: 6px;
  font-size: 10px;
  font-weight: 650;
  color: var(--fg);
  background: color-mix(in srgb, var(--fg) 62%, transparent);
  border-radius: 5px;
  padding: 2px 6px;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  pointer-events: none;
  backdrop-filter: blur(3px);
}
.ph-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.ph-name {
  font-size: 12px;
  font-weight: 630;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  color: var(--fg);
}
.ph-time {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10px;
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.group-empty {
  margin: 4px 2px;
  font-size: 12px;
  color: var(--fg-2);
}
.group-empty b {
  color: var(--fg);
  font-weight: 660;
}
.photo-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  table-layout: fixed;
}
.photo-table th {
  text-align: left;
  font-weight: 400;
  font-size: 11px;
  color: var(--fg-2);
  padding: 0 10px 5px;
  border-bottom: 1px solid var(--rule);
}
.photo-table td {
  padding: 6px 10px;
  border-bottom: 1px solid color-mix(in srgb, var(--fg) 7%, transparent);
  color: var(--fg-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.photo-table tbody tr:hover td {
  background: color-mix(in srgb, var(--fg) 5%, transparent);
  color: var(--fg);
}
.photo-table tr:last-child td {
  border-bottom: none;
}
.p-name {
  font-family: var(--font-mono, ui-monospace, monospace);
  color: var(--fg);
  width: 40%;
}
.p-time {
  width: 22%;
  font-variant-numeric: tabular-nums;
}
.p-coord {
  width: 26%;
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11.5px;
}
.p-place {
  color: var(--color-warn-text, var(--fg-2));
}

/* ---- 性能设置弹窗 ---- */
.perf-mask {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 3000;
  padding: 24px;
}
.perf-dialog {
  background: var(--panel-glass-fill, var(--bg));
  border: 1px solid var(--panel-glass-edge, var(--rule));
  border-radius: 12px;
  padding: 16px 18px;
  max-height: 86vh;
  overflow-y: auto;
  box-shadow: 0 12px 40px rgba(0, 0, 0, 0.35);
  color: var(--fg);
  -webkit-backdrop-filter: blur(var(--panel-glass-blur, 0));
  backdrop-filter: blur(var(--panel-glass-blur, 0));
}
.perf-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}
.perf-head h3 {
  margin: 0;
  font-size: 13.5px;
}

/* ---- 窄屏 ---- */
@media (max-width: 900px) {
  .step-title {
    display: none;
  }
  /* 设置项在窄窗改为整行堆叠（标签在上、控件在下） */
  .rule-rows {
    gap: 10px;
  }
  .rule-row,
  .rule-row.is-compact {
    grid-template-columns: 64px minmax(0, 1fr) 28px;
    flex: 1 1 100%;
  }
  .rule-row.is-compact {
    grid-template-columns: 64px auto;
  }
  .dp-card {
    padding: 12px;
  }
}
</style>
