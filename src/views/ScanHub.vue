<script setup lang="ts">
/**
 * 图片扫描模块 Hub：左侧模块内部分区导航 + 当前分区完整面板。
 *
 * 分区状态仍以 URL `?tab=` 为唯一真源；左栏点击与面板内部 emit 共用 pickTab 分流，
 * 既有深链、后台扫描任务与各面板内部状态逻辑均保持不变。
 */
import { computed, onMounted, provide, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import AppHeader from "../components/ui/AppHeader.vue";
import ModuleSidebarLayout from "../components/ui/ModuleSidebarLayout.vue";
import GlobalScanPanel from "../components/GlobalScanPanel.vue";
import DedupePanel from "../components/DedupePanel.vue";
import JunkPanel from "../components/JunkPanel.vue";
import AlbumHealthPanel from "../components/AlbumHealthPanel.vue";
import PerfSettingsDialog from "../components/settings/PerfSettingsDialog.vue";
import {
  DEFAULT_SCAN_SECTION,
  SCAN_TOOL_TAB,
  scanSection,
  type ScanSectionKey,
} from "../utils/scanModuleTabs";
import { scanSidebarGroups } from "../utils/moduleNav";
import { loadRailLayout, saveRailLayout } from "../utils/railLayout";
import { SCAN_EXTERNAL_SIDEBAR } from "../utils/scanNavContext";

const route = useRoute();
const router = useRouter();

/** 外层侧栏接管分区导航，ScanShell 只保留标题/状态/读数/内容 */
provide(SCAN_EXTERNAL_SIDEBAR, true);

const sidebarCollapsed = ref(loadRailLayout().scanNav);
watch(sidebarCollapsed, (v) => saveRailLayout({ scanNav: v }));

const navGroups = scanSidebarGroups();
const settingsOpen = ref(false);

function isSectionKey(k: string): k is ScanSectionKey {
  return k === "global" || k === "dedupe" || k === "junk" || k === "health";
}

const activeTab = computed<ScanSectionKey>(() => {
  const q = String(route.query.tab ?? "");
  return isSectionKey(q) ? q : DEFAULT_SCAN_SECTION;
});

function pickTab(key: string) {
  if (key === "tool" || key === SCAN_TOOL_TAB.to) {
    router.push(SCAN_TOOL_TAB.to ?? "/scan/test").catch(() => {});
    return;
  }
  if (!isSectionKey(key)) return;
  if (activeTab.value === key && String(route.query.tab ?? "") === key) return;
  router.replace({ path: route.path, query: { ...route.query, tab: key } }).catch(() => {});
}

onMounted(() => {
  const q = String(route.query.tab ?? "");
  if (!isSectionKey(q) && q !== "tool") {
    router.replace({ path: route.path, query: { ...route.query, tab: activeTab.value } }).catch(() => {});
  }
});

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
    <AppHeader title="图片扫描" icon="🗂️" />

    <ModuleSidebarLayout
      v-model:collapsed="sidebarCollapsed"
      class="scan-sidebar-layout"
      title="图片扫描"
      description="扫描入库、质量检查与文件整理"
      icon="scan"
      :groups="navGroups"
      settings-label="性能与模型"
      fill-height
      @settings="settingsOpen = true"
    >
      <div class="scan-canvas">
        <GlobalScanPanel v-if="activeTab === 'global'" @pick="pickTab" />
        <DedupePanel v-else-if="activeTab === 'dedupe'" @pick="pickTab" />
        <JunkPanel v-else-if="activeTab === 'junk'" @pick="pickTab" />
        <AlbumHealthPanel v-else-if="activeTab === 'health'" @pick="pickTab" />
      </div>
    </ModuleSidebarLayout>

    <PerfSettingsDialog v-model="settingsOpen" />
  </div>
</template>

<style scoped>
.scan-hub {
  display: flex;
  flex-direction: column;
  height: 100vh;
  box-sizing: border-box;
}

.scan-sidebar-layout {
  flex: 1;
  min-height: 0;
}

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
    padding: 10px 10px 12px;
  }
}
</style>
