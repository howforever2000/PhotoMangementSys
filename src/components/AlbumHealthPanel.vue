<script setup lang="ts">
/**
 * 入库体检（FEAT-152 / FEAT-233）—— 替换掉未开发的「按年·地点浏览」
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么这块属于「扫描入库」，而不是智慧相册
 * ──────────────────────────────────────────────────────────────────────────
 * 扫描入库往库里写三类东西：扫描记录、缩略图缓存、图像向量。写完就完了吗？
 * 没有 —— 相册目录会在系统里被改名 / 搬走 / 删掉，缩略图要首次访问才生成，
 * 向量只在勾选语义时才写。于是"库里的数据"与"盘上的照片"必然出现偏差。
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 本版边界（用户确认）：**只读 + 交接**
 * ──────────────────────────────────────────────────────────────────────────
 * 不在体检页里做删除 / 重扫 / 重建这类写操作 —— 诊断与治疗分开，避免"点一下就
 * 动了用户的照片库"。这里只负责**勾选**要处理的相册，然后带着它们跳到扫描页；
 * 真正开始扫描仍由用户在「全局扫描」里确认扫描内容后自己点。
 *
 * 勾选默认 = 全部问题册（需处理 + 有缺口）：进页面就能一键带走，不用先点一圈。
 * 交接走 URL（?albums=1,2,3），刷新 / 返回不丢；扫描页应用后自己清掉参数。
 *
 * 判定口径在 `utils/albumHealth.ts`（纯函数 + 单测），本组件只管取数、筛选、呈现。
 */
import { computed, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import type { AlbumHealthRow } from "../types/health";
import {
  albumCoverage,
  albumIssues,
  albumLevel,
  healthSummary,
  sortBySeverity,
  type HealthLevel,
} from "../utils/albumHealth";
import { formatSize } from "../types/album";
import { useAlbumHealthStore } from "../stores/albumHealth";
import { useNotify } from "../composables/useNotify";
import EmptyState from "./EmptyState.vue";
import HealthAlbumCard from "./health/HealthAlbumCard.vue";
import ScanShell from "./scan/ScanShell.vue";
import SelectAllCheckbox from "./SelectAllCheckbox.vue";
import ReadoutStrip, { type ReadoutItem } from "./ui/ReadoutStrip.vue";
import { scanModuleTabs } from "../utils/scanModuleTabs";

const router = useRouter();
const notify = useNotify();
const store = useAlbumHealthStore();

/** 千分位（缺口张数常见四位数，读数条与底栏都要读得清） */
const nf = new Intl.NumberFormat("zh-CN");

/** 体检报告（存 store：切分区回来不重跑；要新数据点「重新体检」） */
const report = computed(() => store.report);
const loading = computed(() => store.loading);
const error = computed(() => store.error);
/** 只看有问题的（默认开：体检页的价值就是先看红的地方） */
const onlyIssues = ref(true);
/** 严重度筛选：null = 跟随 onlyIssues */
const levelFilter = ref<HealthLevel | null>(null);
/** 列表一次渲染多少册（相册可能上百，先给一屏，其余点开） */
const PAGE = 40;
const limit = ref(PAGE);

/** 重新体检（只读命令；失败也要如实报给用户） */
async function refresh() {
  await store.load(true);
  if (store.error) notify.error("体检失败", store.error);
  limit.value = PAGE;
}

onMounted(() => {
  void store.load();
  if (store.error) notify.error("体检失败", store.error);
});

/* ---------------- 汇总与分组 ---------------- */
const summary = computed(() => healthSummary(report.value?.albums ?? []));
const problemCount = computed(() => summary.value.bad + summary.value.warn);

/** 排序后的全量行（严重在前） */
const sortedRows = computed(() => sortBySeverity(report.value?.albums ?? []));

/** 当前筛选取数：具体档位优先，其次「只看问题」，最后全量 */
const filteredRows = computed<AlbumHealthRow[]>(() => {
  if (levelFilter.value) {
    return sortedRows.value.filter((row) => albumLevel(row) === levelFilter.value);
  }
  if (onlyIssues.value) {
    return sortedRows.value.filter((row) => albumLevel(row) !== "ok");
  }
  return sortedRows.value;
});

const visibleRows = computed(() => filteredRows.value.slice(0, limit.value));
const hiddenCount = computed(() => Math.max(0, filteredRows.value.length - visibleRows.value.length));

/** 「只看问题」chip 的高亮：具体档位筛选时不叠加 */
const onlyIssuesActive = computed(() => !levelFilter.value && onlyIssues.value);

/** 三档筛选按钮（数字就是数量，点它就是筛选） */
const levelPills = computed(() => [
  { key: "bad" as HealthLevel, label: "需处理", n: summary.value.bad },
  { key: "warn" as HealthLevel, label: "有缺口", n: summary.value.warn },
  { key: "ok" as HealthLevel, label: "正常", n: summary.value.ok },
]);

function pickLevel(v: HealthLevel) {
  levelFilter.value = levelFilter.value === v ? null : v;
  limit.value = PAGE;
}

function toggleOnlyIssues() {
  /* 已按某一档筛选时，点「只看问题」= 回到问题清单（而不是把它关掉） */
  if (levelFilter.value) {
    levelFilter.value = null;
    onlyIssues.value = true;
  } else {
    onlyIssues.value = !onlyIssues.value;
  }
  limit.value = PAGE;
}

function showAll() {
  onlyIssues.value = false;
  levelFilter.value = null;
  limit.value = PAGE;
}

/** 覆盖率读数（空库时显示 — 而不是 0%，0% 会被读成"全错"） */
const coverageText = computed(() => {
  if (!summary.value.totalPhotos) return "—";
  return `${Math.round(summary.value.scanCoverage * 100)}%`;
});

/** 体检口径的一句话说明（悬停看细节；不再占一行版面） */
const scopeNote = computed(() => {
  const s = report.value;
  if (!s) return "";
  return `磁盘读数取自相册统计缓存（可能滞后于刚拖入的照片）· 每册抽样上限 ${s.sampled_per_album} 条验证文件是否存在 · 耗时 ${(s.elapsed_ms / 1000).toFixed(1)}s`;
});

const ranAtText = computed(() => {
  const ts = store.ranAt;
  if (!ts) return "";
  const d = new Date(ts);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm} 体检`;
});

function openAlbum(row: AlbumHealthRow) {
  router.push(`/album/${row.album_id}`);
}

/** 空态「去扫描入库」：不带选择，进全局扫描自己挑 */
function goScan() {
  router.push({ path: "/scan", query: { tab: "global" } }).catch(() => {});
}

/** 带选中相册跳到全局扫描：扫描页读 ?albums= 并勾上（FEAT-233） */
function goScanWith(ids: number[]) {
  const unique = [...new Set(ids.filter((id) => Number.isInteger(id)))];
  if (!unique.length) return;
  router
    .push({ path: "/scan", query: { tab: "global", albums: unique.join(",") } })
    .catch(() => {});
}

/* ---------------- 勾选（默认全选问题册） ---------------- */
const checkedIds = ref<Set<number>>(new Set());

function defaultChecked(rows: AlbumHealthRow[]): Set<number> {
  return new Set(rows.filter((row) => albumLevel(row) !== "ok").map((row) => row.album_id));
}

/* 报告换了（首次载入 / 重新体检）就回到默认勾选：用户要的是"问题册默认全选" */
watch(
  () => report.value,
  (r) => {
    if (r) checkedIds.value = defaultChecked(r.albums);
  },
  { immediate: true },
);

const checkedCount = computed(
  () => sortedRows.value.filter((row) => checkedIds.value.has(row.album_id)).length,
);
/** 当前筛选内的已选数（全选框三态用） */
const checkedFilteredCount = computed(
  () => filteredRows.value.filter((row) => checkedIds.value.has(row.album_id)).length,
);

function toggleRow(id: number) {
  const next = new Set(checkedIds.value);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  checkedIds.value = next;
}

function toggleAllRows(selectAll: boolean) {
  const next = new Set(checkedIds.value);
  for (const row of filteredRows.value) {
    if (selectAll) next.add(row.album_id);
    else next.delete(row.album_id);
  }
  checkedIds.value = next;
}

/** 按列表顺序交接，扫描页的勾选顺序与这里看到的一致 */
function goScanSelected() {
  const ids = sortedRows.value
    .filter((row) => checkedIds.value.has(row.album_id))
    .map((row) => row.album_id);
  goScanWith(ids);
}

/* ---------------- 外壳（ScanShell）用的读数与页头 ---------------- */
const panelTabs = computed(() => scanModuleTabs());
const panelStatus = computed(() => {
  if (store.loading) return "体检中";
  if (store.error) return "体检失败";
  if (report.value) return "已完成";
  return "";
});
const panelStatusTone = computed<"info" | "ok" | "danger" | "neutral">(() => {
  if (store.loading) return "info";
  if (store.error) return "danger";
  if (report.value) return "ok";
  return "neutral";
});
const panelMeta = computed(() => {
  const s = summary.value;
  if (!report.value) return "尚未体检";
  const totalAlbums = report.value.album_count;
  const parts = [`${totalAlbums} 册`];
  if (s.bad) parts.push(`需处理 ${s.bad}`);
  if (s.warn) parts.push(`有缺口 ${s.warn}`);
  return parts.join(" · ");
});
const panelTail = computed(() => {
  if (store.loading) return "正在统计…";
  if (!report.value) return "";
  return `入库覆盖 ${coverageText.value} · 缓存 ${formatSize(report.value.thumb_bytes)}`;
});

/** 读数条（5 格：三档等级 + 缺口 + 缓存；stacked 版式与参考图一致） */
const readoutItems = computed<ReadoutItem[]>(() => {
  const s = summary.value;
  const r = report.value;
  const bad = s.bad;
  /* 缺缩略图 = 已入库 - 有缩略图，两边都是后端给的绝对数 */
  const missThumb = r ? Math.max(0, r.total_scanned - r.total_thumbs) : 0;
  return [
    { label: "需处理", value: bad, unit: "册", tone: bad ? "alert" : undefined,
      foot: bad ? "入库覆盖或记录已失效" : "没有需处理的相册" },
    { label: "有缺口", value: s.warn, unit: "册", tone: s.warn ? "warn" : undefined,
      foot: "缺缩略图 / 缺向量" },
    { label: "正常", value: s.ok, unit: "册", foot: "三项均对得上",
      tone: "mute" },
    { label: "缺缩略图", value: nf.format(missThumb), unit: "张", tone: "mute",
      foot: "首次浏览时才生成" },
    { label: "缩略图缓存", value: r ? formatSize(r.thumb_bytes) : "—",
      foot: "可清理后重建",
      tone: "mute" },
  ];
});
</script>

<template>
  <ScanShell
    title="图片扫描"
    :status="panelStatus"
    :status-tone="panelStatusTone"
    :meta="panelMeta"
    desc="体检「扫描入库」写下的数据是否还和磁盘对得上：入库覆盖 / 缩略图与向量 / 记录是否仍指向存在的文件。全程只读。"
    :tail="panelTail"
    :tabs="panelTabs"
    active="health"
    @pick="(k) => router.push({ path: '/scan', query: { tab: k } })"
  >
    <template #readout>
      <ReadoutStrip :items="readoutItems" layout="stacked" />
    </template>

    <section class="ah">
      <!-- ① 加载态：骨架条，别用空屏（相册多时这一步要几百毫秒） -->
      <div v-if="loading" class="ah-skeleton" aria-hidden="true">
        <div v-for="i in 4" :key="i" class="sk-row" />
        <p class="sk-tip">正在统计入库 / 缩略图 / 向量覆盖，并抽样核对文件是否还在…</p>
      </div>

      <!-- ② 错误态 -->
      <EmptyState
        v-else-if="error"
        tone="error"
        icon="🩺"
        title="体检没跑起来"
        :description="error"
        action-label="重试"
        @action="refresh"
      />

      <template v-else-if="report">
        <!-- ③ 空库：还没有可体检的相册 -->
        <EmptyState
          v-if="report.album_count === 0"
          icon="🩺"
          title="还没有可体检的相册"
          description="导入相册并做一次扫描入库后，这里会显示每个相册的入库覆盖、缩略图与向量缺口、以及记录是否还指向存在的文件。"
          action-label="去扫描入库"
          @action="goScan"
        />

        <!-- ④ 问题清单板：表头（筛选）+ 列表（可滚动）+ 底栏（选择与动作） -->
        <div v-else class="ah-board">
          <header class="ah-head">
            <div class="ah-head-main">
              <h2 class="ah-title">问题清单</h2>
              <span class="ah-meta" :title="scopeNote">
                {{ filteredRows.length }} 册 · 每册抽样 {{ report.sampled_per_album }} 条
              </span>
              <span v-if="ranAtText" class="ah-stamp">{{ ranAtText }}</span>
            </div>

            <div class="ah-filters" role="group" aria-label="按问题严重度筛选">
              <button
                type="button"
                class="ah-chip"
                :class="{ on: onlyIssuesActive }"
                :aria-pressed="onlyIssuesActive"
                title="只列需处理与有缺口的相册"
                @click="toggleOnlyIssues"
              >
                只看问题 <b>{{ problemCount }}</b>
              </button>
              <button
                v-for="p in levelPills"
                :key="p.key"
                type="button"
                class="ah-chip"
                :class="[`is-${p.key}`, { on: levelFilter === p.key }]"
                :aria-pressed="levelFilter === p.key"
                @click="pickLevel(p.key)"
              >
                <span class="ah-pdot" aria-hidden="true" />{{ p.label }} <b>{{ p.n }}</b>
              </button>
            </div>
          </header>

          <div class="ah-list">
            <template v-if="visibleRows.length">
              <HealthAlbumCard
                v-for="row in visibleRows"
                :key="row.album_id"
                :row="row"
                :level="albumLevel(row)"
                :issues="albumIssues(row)"
                :coverage="albumCoverage(row)"
                :checked="checkedIds.has(row.album_id)"
                @toggle="toggleRow(row.album_id)"
                @open="openAlbum(row)"
                @scan="goScanWith([row.album_id])"
              />
              <button v-if="hiddenCount" class="ah-more" type="button" @click="limit += PAGE">
                还有 {{ hiddenCount }} 册，继续显示
              </button>
            </template>

            <EmptyState
              v-else
              icon="✅"
              title="这一屏没有需要处理的相册"
              description="当前筛选下没有命中：可以点「显示全部」看完整清单。"
              action-label="显示全部"
              @action="showAll"
            />
          </div>

          <footer class="ah-foot">
            <SelectAllCheckbox
              :selected-count="checkedFilteredCount"
              :total-count="filteredRows.length"
              label="全选"
              unit="册"
              @toggle="toggleAllRows"
            />
            <span class="ah-count">
              共 {{ filteredRows.length }} 册 · 已选 <b>{{ checkedCount }}</b> 册
            </span>
            <span class="ah-foot-spacer" />
            <button class="ah-link" type="button" :disabled="loading" @click="refresh">
              {{ loading ? "体检中…" : "重新体检" }}
            </button>
            <button
              class="ah-cta"
              type="button"
              :disabled="!checkedCount"
              :title="checkedCount ? '带着选中的相册去全局扫描（不会自动开始）' : '先勾选至少一个相册'"
              @click="goScanSelected"
            >
              去扫描入库（{{ checkedCount }} 册）
            </button>
          </footer>
        </div>
      </template>

      <!-- ⑤ 初次进入（理论上有 onMounted，这里兜住极短的空白帧） -->
      <EmptyState
        v-else
        icon="🩺"
        title="入库体检"
        description="检查「扫描入库」写下的数据是否还和磁盘对得上：哪些相册没入库、哪些照片缺缩略图 / 缺向量、哪些记录已指向不存在的文件。"
        action-label="开始体检"
        @action="refresh"
      />
    </section>
  </ScanShell>
</template>

<style scoped>
/* 体检页整块填满面板：读数条固定在上方，问题清单板自己滚（表头与底栏不动）。
   这样勾到列表末尾时「去扫描」按钮仍在眼前，不用滚回顶部。 */
.ah {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  gap: 10px;
}

/* ---- 加载 / 空态 ---- */
.ah-skeleton {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.sk-row {
  height: 74px;
  border-radius: 12px;
  border: 1px solid var(--c-rule);
  background: linear-gradient(
    90deg,
    color-mix(in srgb, var(--c-fg) 4%, transparent),
    color-mix(in srgb, var(--c-fg) 8%, transparent),
    color-mix(in srgb, var(--c-fg) 4%, transparent)
  );
  background-size: 200% 100%;
  animation: sk 1.4s ease-in-out infinite;
}
.sk-tip {
  margin: 2px 0 0;
  font-size: 12px;
  color: var(--c-fg-2);
}
@keyframes sk {
  0% {
    background-position: 100% 0;
  }
  100% {
    background-position: -100% 0;
  }
}
@media (prefers-reduced-motion: reduce) {
  .sk-row {
    animation: none;
  }
}

/* ---- 问题清单板 ---- */
.ah-board {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  border: 1px solid var(--rule);
  border-radius: 12px;
  overflow: hidden;
  background: color-mix(in srgb, var(--c-fg) 1.4%, transparent);
}

.ah-head {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 14px;
  border-bottom: 1px solid var(--rule);
  flex-wrap: wrap;
}
.ah-head-main {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
  flex-wrap: wrap;
}
.ah-title {
  margin: 0;
  font-size: 13.5px;
  font-weight: 660;
  letter-spacing: -0.012em;
  color: var(--c-fg);
}
.ah-meta,
.ah-stamp {
  font-size: 11px;
  color: var(--c-fg-2);
  white-space: nowrap;
}
.ah-meta {
  cursor: help;
}

/* 筛选 chip：数字就是数量，点它就是筛选；选中用极淡琥珀底 + 琥珀描边 */
.ah-filters {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.ah-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--rule);
  background: transparent;
  color: var(--c-fg-2);
  font-size: 11.5px;
  cursor: pointer;
  transition:
    background var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out),
    color var(--dur-2) var(--ease-out);
}
.ah-chip:hover {
  color: var(--c-fg);
  background: var(--hover);
}
.ah-chip b {
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  color: var(--c-fg);
}
.ah-chip.on {
  color: var(--brand-ink);
  background: var(--brand-soft);
  border-color: var(--brand-line);
}
.ah-chip.on b {
  color: var(--brand-ink);
}
.ah-pdot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--c-fg-3);
  flex: none;
}
.ah-chip.is-bad .ah-pdot {
  background: var(--c-danger);
}
.ah-chip.is-warn .ah-pdot {
  background: var(--color-warn-text);
}

/* ---- 列表：唯一滚动区 ---- */
.ah-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ah-more {
  align-self: center;
  border: 1px solid var(--c-rule);
  background: transparent;
  color: var(--c-fg-2);
  border-radius: 8px;
  padding: 6px 16px;
  font-size: 12px;
  cursor: pointer;
  min-height: 30px;
  flex: none;
}
.ah-more:hover {
  color: var(--c-fg);
  background: var(--hover);
}

/* ---- 底栏：选择 + 动作（固定，不随列表滚走） ---- */
.ah-foot {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 14px;
  border-top: 1px solid var(--rule);
  background: color-mix(in srgb, var(--c-fg) 2.6%, transparent);
  flex-wrap: wrap;
}
.ah-count {
  font-size: 11.5px;
  color: var(--c-fg-2);
  white-space: nowrap;
}
.ah-count b {
  color: var(--c-fg);
  font-variant-numeric: tabular-nums;
}
.ah-foot-spacer {
  flex: 1 1 auto;
}
.ah-link {
  border: 0;
  background: none;
  color: var(--c-fg-2);
  font-size: 12px;
  padding: 4px 7px;
  border-radius: 6px;
  cursor: pointer;
}
.ah-link:hover:not(:disabled) {
  color: var(--c-fg);
  background: var(--hover);
}
.ah-link:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.ah-cta {
  height: 32px;
  padding: 0 14px;
  border: 0;
  border-radius: 8px;
  background: var(--brand);
  color: var(--on-brand);
  font-size: 12.5px;
  font-weight: 650;
  cursor: pointer;
  white-space: nowrap;
  transition: background var(--dur-2) var(--ease-out);
}
.ah-cta:not(:disabled):hover {
  background: color-mix(in srgb, var(--brand) 86%, var(--c-fg));
}
.ah-cta:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}

@media (max-width: 720px) {
  .ah-head {
    padding: 8px 12px;
  }
  .ah-list {
    padding: 8px;
  }
  .ah-foot {
    padding: 8px 12px;
  }
  .ah-count {
    order: 3;
    width: 100%;
  }
}
</style>
