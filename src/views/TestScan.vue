<script setup lang="ts">
/**
 * 相册扫描分组工具页（原扫描测试工具；不落库）
 *
 * 流程（页面上就是这三步，顺序不可跳）：
 *   ① 选文件夹 → 扫描：提取每张直接图片的时间（三级兜底）+ GPS 坐标
 *   ② 解析地名：GPS 聚类 → 本地省/市点面判断（离线秒回；未命中才联网）
 *   ③ 按年·地点组织移动：创建 {dir}/{年份}/{地点}/ 两级文件夹并移动照片（破坏性）
 *
 * 架构（FEAT-064，保持不变）：
 *   任务状态由后端 `ScanJobState`（进程级）+ 前端 `useScanTaskStore`（脱离组件）共同持有，
 *   页面卸载/路由切换都不中断；重新进入页面用 `get_scan_job` 快照即刻恢复进度与结果。
 *
 * BUG 修复（本次）：
 *   · 「解析地名」跑完后地点全部丢失 —— 后端把带 place 的结果表留在任务状态里，
 *     前端 `loadPhotos()` 优先取 `get_scan_job_photos` 缓存，不再重扫目录（重扫路径
 *     place 恒为 null）。详见 `stores/scanTask.ts` 与 `src-tauri/src/test_scan.rs`。
 *   · organize 之后旧结果列表还挂在界面上（照片其实已被移走）→ 完成即 `clearPhotos()`。
 *   · 年 / 月分组按字符串升序（最旧在最前）→ 改为新 → 旧。
 *   · 万张相册一次性渲染全部行 → 每组默认只渲染前 60 行，可单组「显示全部」。
 *
 * 界面：珍珠玻璃（Pearl Glass）页面级设计层 `assets/pearl-glass.css`，
 *   只在本页 `.pg` 作用域内生效，不动全站外壳与令牌。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { open } from "@tauri-apps/plugin-dialog";
import type { TestPhoto } from "../types/photo";
import { useScanTaskStore } from "../stores/scanTask";
import { useThemeStore } from "../stores/theme";
import { useNotify } from "../composables/useNotify";
import ScanPerfSettings from "../components/ScanPerfSettings.vue";
import AppHeader from "../components/ui/AppHeader.vue";
import { scanModuleTabs } from "../utils/scanModuleTabs";
import "../assets/pearl-glass.css";

const notify = useNotify();
const task = useScanTaskStore();
const theme = useThemeStore();
const router = useRouter();

/** 页头分区：与 /scan 同源（子页不带页内分区高亮，路由型 tab 由 AppHeader 自动高亮） */
const moduleTabs = scanModuleTabs();

/**
 * 本页点其他分区 tab：回到 Hub 并落到那块
 *
 * 本页是 `/scan` 的**路由型子页**，三个页内分区不在这页渲染，所以不能只切状态。
 * 用 `?tab=` 深链（与智慧相册同一套口径），Hub 会在挂载时读 query。
 */
function pickSection(key: string) {
  router.push({ path: "/scan", query: { tab: key } }).catch(() => {});
}

/**
 * 珍珠玻璃主题：跟随应用**实际页面背景**的明暗（而不是模式开关）。
 * 背景亮 → 用浅色令牌；背景暗 → 用深色令牌（两者是同一套语义换值）。
 */
const pgTheme = computed<"light" | "dark">(() => (theme.onBgDark ? "light" : "dark"));

/** 目标文件夹路径 */
const dirPath = ref("");
/** 是否递归扫描子目录 */
const recursive = ref(false);
/** 视图模式：time=按时间（年→月） / place=按地点 */
const viewMode = ref<"time" | "place">("time");
/** 结果筛选：只关心「缺什么」——这正是本工具的核对用途 */
const filterMode = ref<"all" | "noTime" | "noGps" | "noPlace">("all");
/** 文件名 / 地点关键字过滤 */
const keyword = ref("");
/** 本地错误（启动校验/操作失败；任务自身的错误走 task.snapshot.error） */
const error = ref("");
/** 性能设置弹窗 */
const perfOpen = ref(false);
/** 每组默认渲染行数（万张相册不一次性铺开） */
const ROW_CAP = 60;
/** 已折叠的分组 key */
const collapsed = ref<Set<string>>(new Set());
/** 已「显示全部」的分组 key */
const shownAll = ref<Record<string, boolean>>({});

/* ---------------------------------------------------------------- 状态 */
const photos = computed(() => task.photos);
const running = computed(() => task.running);
const scanning = computed(() => running.value && task.phase === "scan");
const resolving = computed(() => running.value && task.phase === "resolve");
const organizing = computed(() => running.value && task.phase === "organize");
const progress = computed(() => task.progress);
const statusText = computed(() => task.statusText);
const report = computed(() => task.organizeReport);
const jobError = computed(() => task.snapshot.error);
const snap = computed(() => task.snapshot);

/** 页面挂载：恢复后端任务状态 + 注册事件/轮询（「退出后回来能续上」的入口） */
onMounted(async () => {
  await task.ensureListener();
  try {
    const s = await task.refresh();
    if (s.dir) {
      dirPath.value = s.dir;
      recursive.value = s.recursive;
    }
    if (s.status === "running") {
      task.startPolling();
      notify.info(
        `${task.statusText}中…`,
        `任务在后台继续执行（${s.threads} 线程），离开本页面不会中断`,
        4000,
      );
    }
  } catch (e) {
    console.warn("[test-scan] 恢复任务状态失败:", e);
  }
  await maybeLoadPhotos();
});

/** 卸载时只停轮询/事件，**不清任务状态** —— 这就是「退出后任务不消失」 */
onUnmounted(() => {
  task.dispose();
});

/**
 * 任务终态 → 自动拉取结果列表 / 提示
 *
 * 场景：用户在扫描跑着的时候切到别的页面，任务在后台完成了。此时页面重新挂载
 * 时 `refresh()` 已拿到终态，但照片列表还没拉（快照不含整表）；本 watch 负责补上。
 */
watch(
  () => [task.snapshot.status, task.snapshot.finished_at] as const,
  async ([status, finishedAt], prev) => {
    const prevStatus = prev?.[0];
    if (status === "running") return;
    if (status === "idle") return;
    if (prevStatus === status && prev?.[1] === finishedAt) return;
    await maybeLoadPhotos();
    const s = task.snapshot;
    if (status === "done") {
      if (s.phase === "organize") {
        const rep = s.organize;
        notify.success(
          "组织移动完成",
          rep ? `已移动 ${rep.moved} 张${rep.conflict ? `，冲突跳过 ${rep.conflict}` : ""}` : "",
          5000,
        );
      } else if (s.phase === "resolve") {
        notify.success("地名解析完成", `${s.place_count} / ${s.photo_count} 张有地点`, 5000);
      } else {
        notify.success("扫描完成", `共 ${s.photo_count} 张`, 5000);
      }
    } else if (status === "failed") {
      notify.error("任务失败", s.error);
    } else if (status === "cancelled") {
      notify.warning("任务已停止", "已处理部分结果保留", 4000);
    }
  },
);

/** 任务处于终态且有目录 → 拉取照片列表（快照不含整表） */
async function maybeLoadPhotos() {
  const s = task.snapshot;
  if (!s.dir) return;
  if (s.status === "idle") return;
  // organize 阶段把照片**移走**了：原目录的结果表已作废，界面不能再展示旧列表
  // （否则用户会对着已经不存在的文件做核对），只留报告。
  if (s.phase === "organize") {
    task.clearPhotos();
    return;
  }
  if (s.photo_count === 0) {
    task.clearPhotos();
    return;
  }
  try {
    await task.loadPhotos(s.dir, s.recursive);
  } catch (e) {
    console.warn("[test-scan] 加载结果列表失败:", e);
  }
}

/* ---------------------------------------------------------------- 操作 */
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
    error.value = "";
  }
}

async function scanPhotos() {
  if (running.value || !dirPath.value) return;
  error.value = "";
  collapsed.value = new Set();
  shownAll.value = {};
  try {
    await task.start("scan", dirPath.value, recursive.value);
    notify.info("扫描已开始", `后台并行执行（${task.threadsUsed} 线程），离开本页面不会中断`, 4000);
  } catch (e) {
    error.value = `扫描启动失败：${e}`;
  }
}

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

async function stopTask() {
  await task.cancel();
  notify.info("正在停止", "当前任务会尽快收敛，已处理部分结果保留", 3500);
}

async function clearTask() {
  if (running.value) return;
  await task.clear();
  collapsed.value = new Set();
  shownAll.value = {};
  keyword.value = "";
  filterMode.value = "all";
}

/** 报告之后想再核对一次：照片已被移到子目录，必须递归才扫得到 */
function rescanAfterOrganize() {
  recursive.value = true;
  void scanPhotos();
}

/* ---------------------------------------------------------------- 分组 */
function yearOf(p: TestPhoto): string {
  return p.year ?? "未知年份";
}

function monthOf(p: TestPhoto): string {
  return p.shoot_time ? p.shoot_time.slice(0, 7) : "未知月份";
}

/** 分组标题展示：2024-04 → 2024 年 4 月（排序仍用原值） */
function monthLabel(m: string): string {
  const hit = /^(\d{4})-(\d{2})$/.exec(m);
  return hit ? `${hit[1]} 年 ${Number(hit[2])} 月` : m;
}

function yearLabel(y: string): string {
  return /^\d{4}$/.test(y) ? `${y} 年` : y;
}

/** 年 / 月排序键（未知排最后） */
function timeKey(v: string): number {
  const n = Number.parseInt(v.slice(0, 4), 10);
  return Number.isFinite(n) ? n : -1;
}

interface RowGroup {
  key: string;
  title: string;
  photos: TestPhoto[];
}
interface YearGroup {
  year: string;
  total: number;
  months: RowGroup[];
}

/** 过滤后的照片（筛选 + 关键字） */
const filtered = computed<TestPhoto[]>(() => {
  const kw = keyword.value.trim().toLowerCase();
  return photos.value.filter((p) => {
    if (filterMode.value === "noTime" && p.shoot_time) return false;
    if (filterMode.value === "noGps" && p.lat !== null) return false;
    if (filterMode.value === "noPlace" && p.place) return false;
    if (kw) {
      const hay = `${p.file_name} ${p.place ?? ""} ${p.path}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
});

/** 按时间分组：年（新→旧）→ 月（新→旧）→ 照片 */
const timeGroups = computed<YearGroup[]>(() => {
  const list = filtered.value;
  if (!list.length) return [];
  const map = new Map<string, Map<string, TestPhoto[]>>();
  for (const p of list) {
    const y = yearOf(p);
    const m = monthOf(p);
    if (!map.has(y)) map.set(y, new Map());
    const mm = map.get(y)!;
    if (!mm.has(m)) mm.set(m, []);
    mm.get(m)!.push(p);
  }
  return [...map.entries()]
    .sort((a, b) => timeKey(b[0]) - timeKey(a[0]) || a[0].localeCompare(b[0], "zh"))
    .map(([year, months]) => ({
      year,
      total: [...months.values()].reduce((n, ps) => n + ps.length, 0),
      months: [...months.entries()]
        .sort((a, b) => timeKey(b[0]) - timeKey(a[0]) || a[0].localeCompare(b[0], "zh"))
        .map(([month, ps]) => ({ key: `t:${year}:${month}`, title: month, photos: ps })),
    }));
});

/** 按地点分组：张数多→少，「无地点」永远排最后 */
const placeGroups = computed<RowGroup[]>(() => {
  const list = filtered.value;
  if (!list.length) return [];
  const map = new Map<string, TestPhoto[]>();
  for (const p of list) {
    const key = p.place ?? "无地点";
    if (!map.has(key)) map.set(key, []);
    map.get(key)!.push(p);
  }
  return [...map.entries()]
    .sort((a, b) => {
      if (a[0] === "无地点") return 1;
      if (b[0] === "无地点") return -1;
      return b[1].length - a[1].length || a[0].localeCompare(b[0], "zh");
    })
    .map(([place, ps]) => ({ key: `p:${place}`, title: place, photos: ps }));
});

/** 是否有可展示的结果 */
const hasResult = computed(() => photos.value.length > 0);

function isCollapsed(key: string): boolean {
  return collapsed.value.has(key);
}
function toggleGroup(key: string) {
  const next = new Set(collapsed.value);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  collapsed.value = next;
}
function expandAll() {
  collapsed.value = new Set();
}
function collapseAll() {
  const next = new Set<string>();
  for (const y of timeGroups.value) {
    next.add(`y:${y.year}`);
    for (const m of y.months) next.add(m.key);
  }
  for (const g of placeGroups.value) next.add(g.key);
  collapsed.value = next;
}
const allCollapsed = computed(() => {
  const keys: string[] = [];
  for (const y of timeGroups.value) keys.push(`y:${y.year}`);
  for (const g of placeGroups.value) keys.push(g.key);
  return keys.length > 0 && keys.every((k) => collapsed.value.has(k));
});

/** 行数上限：默认 60 行，「显示全部」后放开 */
function visibleRows(key: string, ps: TestPhoto[]): TestPhoto[] {
  return shownAll.value[key] ? ps : ps.slice(0, ROW_CAP);
}
function showAll(key: string) {
  shownAll.value = { ...shownAll.value, [key]: true };
}
function isShownAll(key: string): boolean {
  return !!shownAll.value[key];
}

/** 坐标格式化 */
function fmtCoord(p: TestPhoto): string {
  if (p.lat === null || p.lon === null) return "—";
  return `${Math.abs(p.lat).toFixed(4)}°${p.lat >= 0 ? "N" : "S"}, ${Math.abs(p.lon).toFixed(4)}°${p.lon >= 0 ? "E" : "W"}`;
}

/* ---------------------------------------------------------------- 读数 */
const stats = computed(() => {
  const ps = photos.value;
  const total = ps.length;
  const withTime = ps.filter((p) => p.shoot_time).length;
  const withGps = ps.filter((p) => p.lat !== null).length;
  const withPlace = ps.filter((p) => p.place).length;
  const ratio = (n: number) => (total ? Math.round((n / total) * 100) : 0);
  return { total, withTime, withGps, withPlace, timePct: ratio(withTime), gpsPct: ratio(withGps), placePct: ratio(withPlace) };
});

/** 右上角规格牌：任务 / 线程 / 目录深度（一屏只给这一块仪表） */
const specRows = computed(() => {
  const s = snap.value;
  const st = s.status;
  const statusLabel = st === "running" ? statusText.value : st === "done" ? "已完成" : st === "failed" ? "失败" : st === "cancelled" ? "已停止" : "空闲";
  return [
    { k: "任务", v: statusLabel, tone: st === "running" ? "is-lime" : st === "failed" ? "is-red" : "" },
    { k: "线程", v: s.threads ? `${s.threads}` : "—" },
    { k: "递归", v: recursive.value ? "开" : "关" },
    { k: "缓存", v: s.photos_ready ? "已就绪" : "—" },
  ];
});

/** 步骤条：三步的状态（done / active / current / pending） */
type StepState = "done" | "active" | "current" | "pending";
const steps = computed<{ title: string; hint: string; state: StepState }[]>(() => {
  const s = snap.value;
  const total = stats.value.total;
  const placed = stats.value.withPlace;
  const step1: StepState = scanning.value
    ? "active"
    : total > 0 || s.photo_count > 0
      ? "done"
      : "current";
  const step2: StepState = resolving.value
    ? "active"
    : placed > 0
      ? "done"
      : step1 === "done"
        ? "current"
        : "pending";
  const step3: StepState = organizing.value ? "active" : report.value ? "done" : step2 === "done" ? "current" : "pending";
  return [
    { title: "扫描目录", hint: "提取拍摄时间与 GPS（只读）", state: step1 },
    { title: "解析地名", hint: "本地省/市离线判断，未命中才联网", state: step2 },
    { title: "组织移动", hint: "按「年份/地点」建两级文件夹并移动", state: step3 },
  ];
});

function stepTag(state: StepState): { text: string; tone: string } {
  if (state === "done") return { text: "已完成", tone: "tone-ok" };
  if (state === "active") return { text: "进行中", tone: "tone-info" };
  if (state === "current") return { text: "待执行", tone: "" };
  return { text: "未开始", tone: "" };
}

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

const phaseLabel = computed(() => {
  const ph = progress.value?.phase ?? task.phase;
  if (ph === "scan") return "扫描";
  if (ph === "resolve") return "解析地名";
  if (ph === "organize") return "组织移动";
  return "";
});

const statusTone = computed(() => {
  const st = snap.value.status;
  if (st === "running") return "tone-info";
  if (st === "done") return "tone-ok";
  if (st === "failed") return "tone-danger";
  if (st === "cancelled") return "tone-warn";
  return "";
});

/** 结果区标题旁的计数文案 */
const resultMeta = computed(() => {
  const s = stats.value;
  if (!s.total) return "";
  if (filtered.value.length === s.total) return `共 ${s.total} 张`;
  return `筛选出 ${filtered.value.length} / ${s.total} 张`;
});

/* ---------------------------------------------------------------- 导出 */
function exportCsv() {
  const rows = filtered.value;
  if (!rows.length) return;
  const head = ["文件名", "拍摄时间", "纬度", "经度", "地点", "路径"];
  const esc = (v: string) => `"${v.replace(/"/g, '""')}"`;
  const body = rows.map((p) =>
    [p.file_name, p.shoot_time ?? "", p.lat ?? "", p.lon ?? "", p.place ?? "", p.path].map((v) => esc(String(v))).join(","),
  );
  const csv = "\uFEFF" + [head.join(","), ...body].join("\r\n");
  const url = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `扫描分组结果_${new Date().toISOString().slice(0, 10)}.csv`;
  a.click();
  URL.revokeObjectURL(url);
  notify.success("已导出", `${rows.length} 行已写入 CSV`, 3000);
}
</script>

<template>
  <div class="scan-tool-page">
    <!-- 模块页头：与 /scan 同一份分区表（子页不高亮任何页内分区） -->
    <AppHeader
      title="扫描入库"
      icon="📥"
      meta="相册扫描分组工具"
      :tabs="moduleTabs"
      @pick="pickSection"
    />

    <!-- 珍珠玻璃作用域：只在这一页里引入设计层令牌/材质/控件 -->
    <div class="pg" :data-theme="pgTheme">
      <div class="pg-canvas">
        <div class="page">
          <!-- ① 页头：一句话说明 + 右侧规格牌（仪器读数只给一块） -->
          <header class="page-head">
            <div class="page-head-main">
              <h1 class="page-title">相册扫描分组工具</h1>
              <p class="page-desc">
                只读、不落库：把文件夹里的图片时间与 GPS 提出来，按年 / 地点分组核对识别结果；
                确认无误后再移动到「年份/地点」两级文件夹。任务在后台执行，离开本页面不会中断。
              </p>
            </div>
            <dl class="spec-plate" aria-label="任务规格">
              <div class="spec-title">SCAN JOB</div>
              <div v-for="r in specRows" :key="r.k" class="spec-row">
                <dt>{{ r.k }}</dt>
                <dd :class="r.tone">{{ r.v }}</dd>
              </div>
            </dl>
          </header>

          <!-- ② 步骤条：把「三步流程」显式化，按钮的可用性跟步骤走 -->
          <ol class="stepper m-surface" aria-label="流程步骤">
            <li v-for="(s, i) in steps" :key="s.title" class="step" :class="`is-${s.state}`">
              <span class="step-no tnum">{{ i + 1 }}</span>
              <span class="step-text">
                <span class="step-title">{{ s.title }}</span>
                <span class="step-hint">{{ s.hint }}</span>
              </span>
              <span class="tag" :class="stepTag(s.state).tone">
                <span class="tag-dot" aria-hidden="true" />{{ stepTag(s.state).text }}
              </span>
            </li>
          </ol>

          <!-- ③ 操作面板：目录 + 开关 + 主动作 + 任务状态 -->
          <section class="pgpanel m-surface">
            <header class="pgpanel-head">
              <h2 class="section-label">扫描与解析</h2>
              <span class="pgpanel-meta">{{ dirPath || "尚未选择文件夹" }}</span>
              <div class="pgpanel-tools">
                <button
                  class="icon-btn is-bordered"
                  type="button"
                  aria-label="扫描性能设置"
                  title="扫描线程数 / 按当前相册实测推荐"
                  :disabled="running"
                  @click="perfOpen = true"
                >
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <circle cx="12" cy="12" r="3" />
                    <path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1-1.5 1.7 1.7 0 0 0-1.9.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1 1.7 1.7 0 0 0-.3-1.9l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.9.3h.1a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.9v.1a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1Z" />
                  </svg>
                </button>
              </div>
            </header>

            <div class="pgpanel-body form">
              <div class="form-row">
                <label class="field field-grow">
                  <span class="field-label">目标文件夹</span>
                  <span class="input-shell">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                      <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z" />
                    </svg>
                    <input
                      v-model="dirPath"
                      type="text"
                      placeholder="输入文件夹路径，或点右侧「浏览」选择"
                      aria-label="要扫描的文件夹路径"
                      :disabled="running"
                      @keyup.enter="scanPhotos"
                    />
                  </span>
                </label>
                <button class="pbtn pbtn-secondary is-bordered" type="button" :disabled="running" @click="browseDir">
                  浏览…
                </button>
              </div>

              <div class="form-row form-row-actions">
                <label class="switch" :class="{ 'is-on': recursive, 'is-disabled': running }">
                  <input v-model="recursive" type="checkbox" :disabled="running" />
                  <span class="switch-track"><span class="switch-knob" /></span>
                  <span class="switch-text">
                    <span class="switch-title">递归子目录</span>
                    <span class="switch-desc">{{
                      recursive ? "扫描所选文件夹及其所有子目录" : "只扫所选文件夹的直接图片"
                    }}</span>
                  </span>
                </label>

                <span class="spacer" />

                <button class="pbtn pbtn-primary" type="button" :disabled="running || !dirPath" @click="scanPhotos">
                  {{ scanning ? "扫描中…" : "开始扫描" }}
                </button>
                <button
                  class="pbtn pbtn-secondary is-bordered"
                  type="button"
                  :disabled="running || !hasResult || !dirPath"
                  title="GPS 聚类 → 本地省/市离线判断，未命中才联网"
                  @click="resolvePlaces"
                >
                  {{ resolving ? "解析中…" : "解析地名" }}
                </button>
                <button v-if="running" class="pbtn pbtn-danger" type="button" @click="stopTask">停止</button>
                <button
                  v-else-if="snap.status !== 'idle'"
                  class="pbtn pbtn-ghost"
                  type="button"
                  @click="clearTask"
                >
                  清除记录
                </button>
              </div>

              <!-- 任务状态：状态标签 + 进度槽 + 当前文件 + 速率 -->
              <div v-if="snap.status !== 'idle'" class="job" :class="{ 'is-running': running }">
                <div class="job-head">
                  <span class="tag" :class="statusTone">
                    <span class="tag-dot" aria-hidden="true" />{{ statusText }}
                  </span>
                  <span v-if="task.threadsUsed" class="job-threads tnum">{{ task.threadsUsed }} 线程</span>
                  <span v-if="running" class="job-tip">后台执行中 · 可安全离开本页面</span>
                  <span class="spacer" />
                  <span v-if="progress && progress.total > 0" class="job-count tnum">
                    {{ progress.current }} / {{ progress.total }}（{{ task.percent }}%）
                  </span>
                </div>
                <div v-if="progress && progress.total > 0" class="meter" :class="{ 'is-done': progress.current >= progress.total }">
                  <i :style="{ width: task.percent + '%' }" />
                </div>
                <div v-if="progress && progress.total > 0" class="job-foot">
                  <span class="job-file mono" :title="progress.file_name">
                    <b class="job-phase">{{ phaseLabel }}</b>
                    {{ progress.file_name || "—" }}
                  </span>
                  <span class="job-rate tnum">{{ rateText || progress.message }}</span>
                </div>
              </div>

              <p v-if="error" class="banner is-danger">{{ error }}</p>
              <p v-if="jobError && snap.status === 'failed'" class="banner is-danger">任务失败：{{ jobError }}</p>
            </div>
          </section>

          <!-- ④ 读数带：一屏一个 xl（扫描照片），其余三项是占比细条 -->
          <section class="band m-surface metrics" aria-label="识别结果统计">
            <div class="metric metric-m">
              <span class="metric-label">扫描照片</span>
              <span class="metric-figure tnum">{{ stats.total }}<span class="metric-unit">张</span></span>
            </div>
            <div class="metric metric-s">
              <span class="metric-label">有时间 · {{ stats.timePct }}%</span>
              <span class="metric-figure tnum">{{ stats.withTime }}<span class="metric-unit">张</span></span>
              <span class="ratio"><i :style="{ width: stats.timePct + '%' }" /></span>
            </div>
            <div class="metric metric-s">
              <span class="metric-label">有 GPS · {{ stats.gpsPct }}%</span>
              <span class="metric-figure tnum">{{ stats.withGps }}<span class="metric-unit">张</span></span>
              <span class="ratio"><i :style="{ width: stats.gpsPct + '%' }" /></span>
            </div>
            <div class="metric metric-s">
              <span class="metric-label">有地点 · {{ stats.placePct }}%</span>
              <span class="metric-figure tnum">{{ stats.withPlace }}<span class="metric-unit">张</span></span>
              <span class="ratio"><i :style="{ width: stats.placePct + '%' }" /></span>
            </div>
          </section>

          <!-- ⑤ 结果面板：分组方式 + 只看缺口 + 关键字 + 折叠/导出 -->
          <section v-if="hasResult" class="pgpanel m-surface">
            <header class="pgpanel-head">
              <h2 class="section-label">识别结果</h2>
              <span class="pgpanel-meta">{{ resultMeta }}</span>
              <div class="pgpanel-tools result-tools">
                <div class="segmented m-groove" role="group" aria-label="分组方式">
                  <button
                    type="button"
                    :class="{ 'is-active': viewMode === 'time' }"
                    :aria-pressed="viewMode === 'time'"
                    @click="viewMode = 'time'"
                  >
                    按时间
                  </button>
                  <button
                    type="button"
                    :class="{ 'is-active': viewMode === 'place' }"
                    :aria-pressed="viewMode === 'place'"
                    @click="viewMode = 'place'"
                  >
                    按地点
                  </button>
                </div>
                <div class="segmented m-groove" role="group" aria-label="只看缺口">
                  <button type="button" :class="{ 'is-active': filterMode === 'all' }" @click="filterMode = 'all'">
                    全部
                  </button>
                  <button type="button" :class="{ 'is-active': filterMode === 'noTime' }" @click="filterMode = 'noTime'">
                    缺时间
                  </button>
                  <button type="button" :class="{ 'is-active': filterMode === 'noGps' }" @click="filterMode = 'noGps'">
                    缺 GPS
                  </button>
                  <button type="button" :class="{ 'is-active': filterMode === 'noPlace' }" @click="filterMode = 'noPlace'">
                    缺地点
                  </button>
                </div>
                <span class="input-shell search">
                  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true">
                    <circle cx="11" cy="11" r="7" />
                    <path d="m20 20-3.5-3.5" />
                  </svg>
                  <input v-model="keyword" type="search" placeholder="文件名 / 地点" aria-label="按文件名或地点过滤" />
                </span>
                <button class="pbtn pbtn-ghost pbtn-sm" type="button" @click="allCollapsed ? expandAll() : collapseAll()">
                  {{ allCollapsed ? "全部展开" : "全部收起" }}
                </button>
                <button class="pbtn pbtn-ghost pbtn-sm" type="button" :disabled="!filtered.length" @click="exportCsv">
                  导出 CSV
                </button>
              </div>
            </header>

            <div class="pgpanel-body">
              <p v-if="!filtered.length" class="empty">
                <span class="empty-ico" aria-hidden="true">⌕</span>
                <span class="empty-title">没有符合当前筛选的照片</span>
                <span class="empty-desc">当前筛选只显示「缺时间 / 缺 GPS / 缺地点」的照片，或关键字没有命中。切回「全部」查看完整结果。</span>
                <button class="pbtn pbtn-secondary is-bordered pbtn-sm" type="button" @click="filterMode = 'all'; keyword = ''">
                  重置筛选
                </button>
              </p>

              <!-- 按时间：年 → 月 → 表 -->
              <div v-else-if="viewMode === 'time'" class="groups">
                <section v-for="y in timeGroups" :key="y.year" class="group">
                  <button
                    class="group-head"
                    type="button"
                    :aria-expanded="!isCollapsed(`y:${y.year}`)"
                    @click="toggleGroup(`y:${y.year}`)"
                  >
                    <span class="group-caret" :class="{ 'is-open': !isCollapsed(`y:${y.year}`) }" aria-hidden="true">›</span>
                    <span class="group-title tnum">{{ yearLabel(y.year) }}</span>
                    <span class="group-n tnum">{{ y.total }} 张</span>
                  </button>
                  <div v-if="!isCollapsed(`y:${y.year}`)" class="group-body">
                    <div v-for="m in y.months" :key="m.key" class="psub">
                      <button
                        class="psub-head"
                        type="button"
                        :aria-expanded="!isCollapsed(m.key)"
                        @click="toggleGroup(m.key)"
                      >
                        <span class="group-caret" :class="{ 'is-open': !isCollapsed(m.key) }" aria-hidden="true">›</span>
                        <span class="psub-title tnum">{{ monthLabel(m.title) }}</span>
                        <span class="group-n tnum">{{ m.photos.length }} 张</span>
                      </button>
                      <div v-if="!isCollapsed(m.key)" class="table-wrap">
                        <table class="table">
                          <thead>
                            <tr>
                              <th scope="col">文件名</th>
                              <th scope="col">拍摄时间</th>
                              <th scope="col">GPS 坐标</th>
                              <th scope="col">地点</th>
                            </tr>
                          </thead>
                          <tbody>
                            <tr v-for="p in visibleRows(m.key, m.photos)" :key="p.path">
                              <td class="cell-text cell-main mono" :title="p.path">{{ p.file_name }}</td>
                              <td class="tnum">{{ p.shoot_time ?? "—" }}</td>
                              <td class="mono">{{ fmtCoord(p) }}</td>
                              <td class="cell-text" :class="{ 'is-missing': !p.place }">{{ p.place ?? "—" }}</td>
                            </tr>
                          </tbody>
                        </table>
                        <button
                          v-if="!isShownAll(m.key) && m.photos.length > ROW_CAP"
                          class="pbtn pbtn-text"
                          type="button"
                          @click="showAll(m.key)"
                        >
                          显示全部 {{ m.photos.length }} 张
                        </button>
                      </div>
                    </div>
                  </div>
                </section>
              </div>

              <!-- 按地点 -->
              <div v-else class="groups">
                <section v-for="g in placeGroups" :key="g.key" class="group">
                  <button
                    class="group-head"
                    type="button"
                    :aria-expanded="!isCollapsed(g.key)"
                    @click="toggleGroup(g.key)"
                  >
                    <span class="group-caret" :class="{ 'is-open': !isCollapsed(g.key) }" aria-hidden="true">›</span>
                    <span class="group-title" :class="{ 'is-missing': g.title === '无地点' }">{{ g.title }}</span>
                    <span class="group-n tnum">{{ g.photos.length }} 张</span>
                  </button>
                  <div v-if="!isCollapsed(g.key)" class="table-wrap">
                    <table class="table">
                      <thead>
                        <tr>
                          <th scope="col">文件名</th>
                          <th scope="col">拍摄时间</th>
                          <th scope="col">GPS 坐标</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr v-for="p in visibleRows(g.key, g.photos)" :key="p.path">
                          <td class="cell-text cell-main mono" :title="p.path">{{ p.file_name }}</td>
                          <td class="tnum">{{ p.shoot_time ?? "—" }}</td>
                          <td class="mono">{{ fmtCoord(p) }}</td>
                        </tr>
                      </tbody>
                    </table>
                    <button
                      v-if="!isShownAll(g.key) && g.photos.length > ROW_CAP"
                      class="pbtn pbtn-text"
                      type="button"
                      @click="showAll(g.key)"
                    >
                      显示全部 {{ g.photos.length }} 张
                    </button>
                  </div>
                </section>
              </div>
            </div>
          </section>

          <!-- ⑥ 移动报告：organize 之后唯一的真源 -->
          <section v-if="report" class="pgpanel m-surface">
            <header class="pgpanel-head">
              <h2 class="section-label">组织移动报告</h2>
              <span class="pgpanel-meta">{{ report.target_root }}</span>
              <div class="pgpanel-tools">
                <span v-if="report.cancelled" class="tag tone-warn">中途停止 · 仅为已处理部分</span>
                <button class="pbtn pbtn-secondary is-bordered pbtn-sm" type="button" :disabled="running" @click="rescanAfterOrganize">
                  重新扫描（递归）
                </button>
              </div>
            </header>
            <div class="pgpanel-body">
              <div class="kv-grid">
                <div class="kv"><div class="kv-label">总数</div><div class="kv-value tnum">{{ report.total }}</div></div>
                <div class="kv"><div class="kv-label">已移动</div><div class="kv-value tnum">{{ report.moved }}</div></div>
                <div class="kv"><div class="kv-label">冲突跳过</div><div class="kv-value tnum">{{ report.conflict }}</div></div>
                <div class="kv"><div class="kv-label">无时间</div><div class="kv-value tnum">{{ report.no_time }}</div></div>
                <div class="kv"><div class="kv-label">无地点</div><div class="kv-value tnum">{{ report.no_place }}</div></div>
                <div class="kv"><div class="kv-label">失败</div><div class="kv-value tnum">{{ report.failed }}</div></div>
              </div>
              <details class="folders">
                <summary>创建的文件夹（{{ report.folders.length }}）</summary>
                <ul class="folder-list mono">
                  <li v-for="f in report.folders" :key="f">{{ f }}</li>
                </ul>
              </details>
            </div>
          </section>

          <!-- ⑦ 危险区：破坏性操作单独成区，不和主动作挤在一排 -->
          <section class="pgpanel m-surface danger-zone">
            <header class="pgpanel-head">
              <h2 class="section-label">组织移动</h2>
              <span class="tag tone-danger">破坏性操作</span>
              <span class="spacer" />
              <div class="pgpanel-tools">
                <button
                  class="pbtn pbtn-danger"
                  type="button"
                  :disabled="running || !hasResult || !dirPath"
                  title="按「年份/地点」建两级文件夹并移动照片（执行前会二次确认）"
                  @click="organizePhotos"
                >
                  {{ organizing ? "移动中…" : "按年·地点组织移动" }}
                </button>
              </div>
            </header>
            <div class="pgpanel-body">
              <p class="zone-desc">
                按「年份 / 地点」创建两级文件夹并把照片移动进去；移动后原目录里的照片会消失（在新文件夹能找到）。
                尚未解析地点时会先自动解析（本地省/市离线查询，秒回；未命中才联网）。执行前会二次确认。
              </p>
            </div>
          </section>

          <!-- ⑧ 空态：未开始 / 扫到 0 张，两种原因文案不同 -->
          <section v-if="!hasResult && !report && !running" class="pgpanel m-surface">
            <div v-if="snap.status === 'idle'" class="empty">
              <span class="empty-ico" aria-hidden="true">📁</span>
              <span class="empty-title">选一个文件夹开始</span>
              <span class="empty-desc">
                扫描只读不落库：把所选文件夹里的图片时间与 GPS 提出来，按年·地点分组给你核对识别结果；
                确认无误再用「组织移动」整理到 {年份}/{地点} 两级文件夹。
              </span>
            </div>
            <div v-else-if="snap.status === 'done' && snap.photo_count === 0" class="empty">
              <span class="empty-ico" aria-hidden="true">🔍</span>
              <span class="empty-title">扫描完成，但没发现图片</span>
              <span class="empty-desc">{{
                recursive
                  ? "请确认所选文件夹及其子目录下含有图片。"
                  : "本功能只扫描所选文件夹下的直接图片（不递归子目录）：请确认照片直接放在该文件夹中，或打开「递归子目录」。"
              }}</span>
            </div>
          </section>
        </div>
      </div>
    </div>

    <!-- 性能设置弹窗（Teleport 到 body，避免被页面容器裁剪；令牌仍在 .pg 作用域内） -->
    <Teleport to="body">
      <div v-if="perfOpen" class="pg" :data-theme="pgTheme">
        <div class="overlay" @click.self="perfOpen = false">
          <div class="modal m-float" role="dialog" aria-modal="true" aria-label="扫描性能设置">
            <div class="modal-head">
              <h3 class="section-label">扫描性能设置</h3>
              <button class="icon-btn" type="button" aria-label="关闭" @click="perfOpen = false">✕</button>
            </div>
            <div class="modal-body">
              <ScanPerfSettings :dir="dirPath" :recursive="recursive" />
            </div>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
/* ---------- 页面壳：页头归应用，其余归珍珠玻璃 ---------- */
.scan-tool-page {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

.pg-canvas {
  flex: 1;
  min-height: 0;
  padding: 26px clamp(16px, 3vw, 40px) 56px;
  background:
    radial-gradient(60% 46% at 12% -8%, var(--ambient-a), transparent 62%),
    radial-gradient(52% 40% at 94% 2%, var(--ambient-b), transparent 66%),
    var(--canvas);
  color: var(--ink);
}

.page {
  width: 100%;
  max-width: 1240px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* ---------- 页头 ---------- */
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
  padding: 4px 2px 0;
}

.page-head-main {
  flex: 1 1 460px;
  min-width: 0;
}

.page-title {
  margin: 0;
  font-size: 26px;
  font-weight: 720;
  letter-spacing: -0.022em;
  line-height: 1.18;
  color: var(--ink);
}

.page-desc {
  margin: 8px 0 0;
  max-width: 720px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--ink-muted);
}

/* ---------- 步骤条 ---------- */
.stepper {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 1px;
  margin: 0;
  padding: 0;
  list-style: none;
  border-radius: var(--r-lg);
  overflow: hidden;
  background: var(--line);
}

.step {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  padding: 14px 18px;
  background: var(--surface-solid);
}

.step-no {
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  border-radius: 999px;
  flex: none;
  font-size: 12px;
  font-weight: 700;
  color: var(--ink-soft);
  background: rgba(var(--shade), 0.07);
}

.step.is-done .step-no {
  color: var(--leaf-text);
  background: var(--lime-soft);
}

.step.is-active .step-no,
.step.is-current .step-no {
  color: #fff;
  background: var(--blue);
}

.step-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1;
}

.step-title {
  font-size: 13px;
  font-weight: 650;
  color: var(--ink);
}

.step-hint {
  font-size: 11.5px;
  color: var(--ink-soft);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.step .tag {
  flex: none;
}

.step.is-pending {
  opacity: 0.62;
}

/* ---------- 表单行 ---------- */
.form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.form-row {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  flex-wrap: wrap;
}

.form-row-actions {
  align-items: center;
}

.field-grow {
  flex: 1 1 360px;
}

.spacer {
  flex: 1;
}

/* 次要按钮带描边（珍珠玻璃的 pbtn-secondary 是纯文字态，这里给表单里的一档边界） */
.pbtn-secondary.is-bordered {
  border: 1px solid var(--line-strong);
  background: var(--input-bg);
  box-shadow: var(--edge);
}

.pbtn-secondary.is-bordered:hover:not(:disabled) {
  border-color: var(--blue);
  color: var(--blue);
}

.switch-text {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.switch-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink);
}

.switch-desc {
  font-size: 11.5px;
  color: var(--ink-soft);
}

/* ---------- 任务条 ---------- */
.job {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 14px;
  border: 1px solid var(--line);
  border-radius: var(--r-md);
  background: rgba(var(--shade), 0.03);
}

.job.is-running {
  border-color: color-mix(in srgb, var(--blue) 38%, transparent);
  background: var(--blue-soft);
}

.job-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.job-threads {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-muted);
  padding: 1px 7px;
  border: 1px solid var(--line-strong);
  border-radius: 999px;
}

.job-tip {
  font-size: 11.5px;
  color: var(--leaf-text);
}

.job-count {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--ink-muted);
}

.job-foot {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  font-size: 12px;
}

.job-file {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ink-muted);
}

.job-phase {
  margin-right: 6px;
  color: var(--blue);
}

.job-rate {
  flex: none;
  color: var(--ink-soft);
}

/* ---------- 错误条 ---------- */
.banner {
  margin: 0;
  padding: 10px 14px;
  border-radius: var(--r-sm);
  font-size: 12.5px;
  white-space: pre-wrap;
}

.banner.is-danger {
  color: var(--red-text);
  background: var(--red-soft);
  border: 1px solid color-mix(in srgb, var(--red) 32%, transparent);
}

/* ---------- 读数带 ---------- */
.band {
  border-radius: var(--r-lg);
}

.metrics {
  display: grid;
  grid-template-columns: 1.3fr repeat(3, minmax(0, 1fr));
  gap: 0;
  padding: 6px 4px;
}

.metrics > .metric {
  padding: 14px 18px;
  border-left: 1px solid var(--line);
}

.metrics > .metric:first-child {
  border-left: 0;
}

/* ---------- 结果区 ---------- */
.result-tools {
  flex-wrap: wrap;
  justify-content: flex-end;
}

.input-shell.search {
  width: 190px;
  height: 34px;
}

.groups {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.group {
  border: 1px solid var(--line);
  border-radius: var(--r-md);
  background: var(--surface-solid);
  overflow: hidden;
}

.group-head,
.psub-head {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 10px 14px;
  border: 0;
  background: transparent;
  color: var(--ink);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    background 0.2s ease,
    color 0.2s ease;
}

.group-head:hover,
.psub-head:hover {
  background: var(--hover-bg);
}

.group-head {
  font-size: 14px;
  font-weight: 660;
}

.psub-head {
  padding: 8px 14px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink-muted);
  border-top: 1px solid var(--line);
}

.group-caret {
  display: inline-block;
  width: 14px;
  color: var(--ink-faint);
  transition: rotate 0.2s ease;
}

.group-caret.is-open {
  rotate: 90deg;
}

.group-title.is-missing,
.is-missing {
  color: var(--ink-faint);
}

.group-n {
  margin-left: auto;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ink-soft);
}

.group-body {
  padding-bottom: 6px;
}

.psub .table-wrap {
  padding: 0 6px 4px;
}

.table-wrap .pbtn-text {
  margin: 6px 0 2px;
}

/* ---------- 危险区 ---------- */
.danger-zone {
  border-color: color-mix(in srgb, var(--red) 26%, var(--line-strong));
}

.zone-desc {
  margin: 0;
  max-width: 780px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted);
}

/* ---------- 报告 ---------- */
.folders {
  margin-top: 14px;
}

.folders summary {
  cursor: pointer;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--blue);
}

.folder-list {
  max-height: 200px;
  overflow-y: auto;
  margin: 8px 0 0;
  padding-left: 20px;
  font-size: 11.5px;
  line-height: 1.7;
  color: var(--ink-soft);
}

/* ---------- 断点 ---------- */
@media (max-width: 1080px) {
  .metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .metrics > .metric:nth-child(3) {
    border-left: 0;
  }
  .metrics > .metric:nth-child(n + 3) {
    border-top: 1px solid var(--line);
  }
}

@media (max-width: 900px) {
  .stepper {
    grid-template-columns: minmax(0, 1fr);
  }
  .result-tools {
    justify-content: flex-start;
  }
}

@media (max-width: 820px) {
  .metrics {
    grid-template-columns: minmax(0, 1fr);
  }
  .metrics > .metric {
    border-left: 0 !important;
    border-top: 1px solid var(--line);
  }
  .metrics > .metric:first-child {
    border-top: 0;
  }
  .form-row-actions .pbtn {
    flex: 1 1 auto;
  }
}
</style>
