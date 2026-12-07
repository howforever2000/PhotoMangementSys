<script setup lang="ts">
/**
 * 扫描入库模块 Hub（FEAT-038 / FEAT-105 / FEAT-151 / FEAT-SCAN-2026-12）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 本版形态（按已确认的效果图 design/redesign-2026-12/scan-tool-mockup）
 * ──────────────────────────────────────────────────────────────────────────
 * 整页**只有一块组件面板**，不再有「模块页头 + 数据带 + 分区组件各自工具栏」
 * 三层堆叠。分区组件自己就是面板（ScanPanel 外壳 + 自己的读数条 + 内容），
 * 所以 Hub 现在只做三件事：
 *
 *   1. 从 URL `?tab=` 读当前分区（深链 / 刷新 / 分享链接都不丢）；
 *   2. 决定渲染哪个分区组件；
 *   3. 把「切分区」这件事交给分区组件里那条 tab 条（它们直接 emit pick）。
 *
 * ── 这一版删掉了什么，为什么 ────────────────────────────────────────────────
 * · **AppHeader 里的分区 tab**：改版后分区 tab 已经长在面板内部（ScanShell），
 *   再让 AppHeader 画一遍就是同一排导航画两遍。
 *
 *   ⚠️ 2026-12 修订：**顶栏本身保留**。上一版把整条 AppHeader 删了，结果
 *   /scan 成了全站唯一没有「← 主页」出口的模块页 —— 用户报「没有顶部的主页
 *   导航栏」。现在 AppHeader 只留身份与出口（不带 tabs），面板内部仍由
 *   ScanShell 提供分区导航，两者各管一层、不重复。
 *
 * · **StatBand 数据带**：原来五格竖排大读数（相册 / 照片 / 已入库 / 已入库照片 /
 *   任务状态），最小高度 96px。改版后读数条进面板内部（ReadoutStrip，47px），
 *   而且**每个分区口径不同**（重复清理该看可释放空间，体检该看三档等级）——
 *   一个全局数据带没法同时说清这四件事。
 *
 * · **左侧「排序 / 入库 / 年份」筛选栏**：用户已确认去掉。扫描工具只干
 *   「扫描入库」一件事，那三组筛选既不改变扫描目标、也不改变扫描行为，
 *   它真正能收窄的只有相册列表本身 —— 而那个列表在扫描源卡里已经有
 *   「按名称/路径过滤」这个更贴切的入口。
 *
 * ── 分区与 URL 的对应 ─────────────────────────────────────────────────────
 *   ?tab=global（默认） → GlobalScanPanel（全局扫描）
 *   ?tab=dedupe         → DedupePanel（重复清理）
 *   ?tab=junk           → JunkPanel（废片清理，FEAT-237）
 *   ?tab=health         → AlbumHealthPanel（入库体检）
 *   ?tab=tool           → 跳转 /scan/test（扫描分组工具，路由型 tab）
 *
 * 前三项是**状态型**分区：切分区用 router.replace，不压历史（否则在几个分区
 * 之间来回切会把返回键塞满）。第四项是**路由型**：它是另一个页面。
 */
import { computed, onMounted, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import AppHeader from "../components/ui/AppHeader.vue";
import GlobalScanPanel from "../components/GlobalScanPanel.vue";
import DedupePanel from "../components/DedupePanel.vue";
import JunkPanel from "../components/JunkPanel.vue";
import AlbumHealthPanel from "../components/AlbumHealthPanel.vue";
import {
  DEFAULT_SCAN_SECTION,
  SCAN_TOOL_TAB,
  scanSection,
  type ScanSectionKey,
} from "../utils/scanModuleTabs";

const route = useRoute();
const router = useRouter();

/** 是否为合法的页内分区 key */
function isSectionKey(k: string): k is ScanSectionKey {
  return k === "global" || k === "dedupe" || k === "junk" || k === "health";
}

/**
 * 当前分区：**URL 是唯一真源**。
 *
 * 不再用 `ref` + watch 双向同步 —— 那一套在 FEAT-105/112 里踩过坑：
 * 组件不重新挂载时只靠 onMounted 读一次 query，会出现「点了 tab 没反应」。
 * 现在直接派生：URL 变 → computed 变 → 渲染变，单向且没有第二份状态。
 */
const activeTab = computed<ScanSectionKey>(() => {
  const q = String(route.query.tab ?? "");
  return isSectionKey(q) ? q : DEFAULT_SCAN_SECTION;
});

/**
 * 切分区：写 URL（replace，不压历史）
 *
 * 分区组件里的 tab 条会 emit 分区 key，包括路由型的 tool ——
 * 这里统一分流：tool 走 push 到 `/scan/test`，其余走 replace 改 query。
 */
function pickTab(key: string) {
  if (key === "tool" || key === SCAN_TOOL_TAB.to) {
    router.push(SCAN_TOOL_TAB.to ?? "/scan/test").catch(() => {});
    return;
  }
  if (!isSectionKey(key)) return;
  if (activeTab.value === key && String(route.query.tab ?? "") === key) return;
  router.replace({ path: route.path, query: { ...route.query, tab: key } }).catch(() => {});
}

/** 进页面时把 URL 补齐，保证刷新 / 分享链接能回到同一块 */
onMounted(() => {
  const q = String(route.query.tab ?? "");
  if (!isSectionKey(q) && q !== "tool") {
    router.replace({ path: route.path, query: { ...route.query, tab: activeTab.value } }).catch(() => {});
  }
});

/* 分区标题用于 document.title（可选，但便于区分标签页） */
watch(
  activeTab,
  (k) => {
    const s = scanSection(k);
    if (s) document.title = `栖影 · 图片扫描 · ${s.navLabel}`;
  },
  { immediate: true },
);
</script>

<template>
  <div class="scan-hub">
    <!-- 顶部主页导航：全站一致的一层（回主页 + 模块身份 + 搜索 + 账户）。
         分区 tab 不放在这里 —— 它们长在面板内部，两处都画会变成同一排导航出现两次。 -->
    <AppHeader title="扫描入库" icon="🗂️" />

    <div class="scan-canvas">
      <!-- 状态型分区：每个分区自己就是一块完整面板（页头 + tab 条 + 内容） -->
      <GlobalScanPanel v-if="activeTab === 'global'" @pick="pickTab" />
      <DedupePanel v-else-if="activeTab === 'dedupe'" @pick="pickTab" />
      <JunkPanel v-else-if="activeTab === 'junk'" @pick="pickTab" />
      <AlbumHealthPanel v-else-if="activeTab === 'health'" @pick="pickTab" />
    </div>
  </div>
</template>

<style scoped>
/* 宿主负责两件事：顶栏占一行、剩下的高度全部给面板。
   ⚠️ 上一版只写 min-height:100vh，面板按内容定高 —— 1440×900 下底部空出
   近 200px，整块组件看着像“没铺满的草稿”。现在用 flex 把剩余高度交给面板，
   面板再交给结果卡，页面才是一整块。 */
.scan-hub {
  display: flex;
  flex-direction: column;
  height: 100vh;
  box-sizing: border-box;
}

/* 画布：只给一圈留白，面板自己收边（圆角/边框/阴影）。
   这样把任何一个分区组件单独拿出去用，它依然是一块完整的东西。 */
.scan-canvas {
  flex: 1;
  min-height: 0;
  display: flex;
  padding: 12px 16px 16px;
  box-sizing: border-box;
}

.scan-canvas > * {
  flex: 1;
  min-height: 0;
}

@media (max-width: 900px) {
  .scan-canvas {
    padding: 10px 12px 12px;
  }
}
</style>
