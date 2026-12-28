<script setup lang="ts">
/**
 * 创意工坊（FEAT-150 → FEAT-168 三层 IA → FEAT-169 按类型分组 → FEAT-197 工作台模式）
 * ===================================================================
 * ## 定位
 *
 * **LR 导出 JPEG 之后的快速出图站**：懒人快速出图，不做精修。
 * 判断标准：从导入到出图 ≤3 次点击、全程不出现调参面板。
 * 硬约束见 `.dsh/knowledge/workshop-positioning.md`。
 *
 * ## 三层 IA（按「要不要自己选步骤」分，不按本机/云端分）
 *
 *   ① 一键出片（默认落地页）：选图 → 选配方 → 出片，不暴露任何单算子
 *   ② 工作台：独立路由 /workshop/workbench，进入时**默认载入本页素材托盘**；
 *      三条路线（配方 / 模型理解 / 创意组合）+ 前后对比 + 批量出片
 *   ③ 单步工具：默认折叠，按**类型**分组（影调与滤镜 / 光影与景深 / 人像 / 画质 /
 *      创作 / 处理），规划中项沉底；光影与景深（场景重建光 / 景深虚化）不是工具
 *      而是带素材跳工作台的算子入口，在栏里与工具同构展示（↗ 区分）
 *
 * FEAT-197 把 ② 从「批量套用」改名为「工作台」：它已经不是「把某个配方套到一批图」
 * 的单向动作，而是一个能看前后对比、能选三条路线、能自己拼组件的工作空间。
 * 入口文案改「空间名」，页面内的「批量套用」按钮保留「动作名」——两者语义不同。
 *
 * 分组只是展示口径，不改变任何工具归属或后端能力。
 *
 * 工具定义全部来自 `op_catalog.json`（经 `utils/toolCatalog.ts`），新增工具只改那一份 JSON。
 *
 * 布局沿用相册页/时间线页的「左栏导航 + 右栏内容」，视觉沿用既有设计系统
 * （design/design-system.md），只做 refinement 不 redesign。
 */
import { computed, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import AppHeader from "../components/ui/AppHeader.vue";
import WorkspaceIcon from "../components/ui/WorkspaceIcon.vue";
import PhotoTray from "../components/workshop/PhotoTray.vue";
import ToolIcon from "../components/workshop/ToolIcon.vue";
import AiSettingsDialog from "../components/workshop/ai/AiSettingsDialog.vue";
import RecipeTool from "../components/workshop/ai/RecipeTool.vue";
import JournalTool from "../components/workshop/ai/JournalTool.vue";
import BeautyTool from "../components/workshop/ai/BeautyTool.vue";
import StyleTransferTool from "../components/workshop/ai/StyleTransferTool.vue";
import UpscaleTool from "../components/workshop/ai/UpscaleTool.vue";
import SmartEditTool from "../components/workshop/ai/SmartEditTool.vue";
import FilmSimTool from "../components/workshop/ai/FilmSimTool.vue";
import ColorTransferTool from "../components/workshop/ai/ColorTransferTool.vue";
import AutoGradeTool from "../components/workshop/ai/AutoGradeTool.vue";
import LocalBeautyTool from "../components/workshop/ai/LocalBeautyTool.vue";
import LocalReshapeTool from "../components/workshop/ai/LocalReshapeTool.vue";
import FrameTool from "../components/workshop/FrameTool.vue";
import CollageTool from "../components/workshop/CollageTool.vue";
import OriginTag from "../components/workshop/ai/OriginTag.vue";
import { pickPhotos } from "../composables/useOpenDialog";
import {
  GROUPS,
  primaryTool,
  singleToolsByGroup,
  toolById,
  TOOLS,
  type GroupDef,
  type ToolDef as CatalogToolDef,
} from "../utils/toolCatalog";
import { isWorkshopTool, type WorkshopToolId } from "../stores/workshopUi";
import { useWorkshopUiStore } from "../stores/workshopUi";
import { WORKSHOP_NAV_WIDTHS } from "../utils/railLayout";
import RailChevron from "../components/ui/RailChevron.vue";
import { useAiStudioStore } from "../stores/aiStudio";
import { dedupePhotoPaths, splitPhotoPaths, workbenchRouteTarget } from "../utils/workshopHandoff";
import { originOfRecipeSet, originOfTool, type OriginInfo } from "../utils/modelOrigin";
import { RECIPES, chainableOps, opLabel } from "../utils/workbenchPlan";
import { DEPTH_OPS } from "../utils/previewSchedule";
import "../assets/ai-tool.css";

const route = useRoute();
const router = useRouter();

/** 进入 ② 工作台（独立视图：三条路线 + 前后对比 + 批量出片） */
function goWorkbench() {
  router.push("/workshop/workbench");
}

function openDepthEffect(op: (typeof DEPTH_OPS)[number]) {
  const target = workbenchRouteTarget(tray.value, { engine: "chain", op });
  if (!target) return;
  // 跨页首帧计时也包含路由与工作台加载时间。
  performance.clearMarks("workshop-depth-open");
  performance.mark("workshop-depth-open");
  router.push(target);
}

/**
 * 当前工具是否有对应的链上算子（决定「在创意组合中打开」是否显示）。
 * 判据与工作台候选表同源（`chainableOps`）：产物不是图像链一环的工具
 * 不显示入口，而不是显示后让用户扑空。
 */
const chainOpId = computed(() => {
  const op = activeDef.value.op;
  return op && chainableOps().some((o) => o.id === op) ? op : "";
});

/** 带素材跳工作台：落地创意组合，链里只预置当前工具对应的算子 */
function openInChain() {
  const target = workbenchRouteTarget(tray.value, { engine: "chain", op: chainOpId.value });
  if (!target) return;
  // 加边框：把当前版式一并交出去。版式不在 URL 里（2KB JSON），也不属于工作台 store 的域，
  // 所以在工坊 store 里寄存一次，工作台落地时取走。
  // 版式副本由 FrameTool 每次改动同步到 store（页头拿不到子组件的局部 ref）。
  //
  // merge 只在「从链条里那一步进加边框改版式」的回程为真：那时不能重置链条；
  // 其余情况（从头把工具导入工作台）一律重置成只含这一步 —— 用户明确要求「导入无记忆」。
  // 取一次就清：无论本次是不是加边框，陈旧标记都不能留下来
  // （否则下一次从别的工具导入会被误判成「改链条那一步」）。
  const frameEdit = ui.takeFrameEdit();
  // 带版式的工具（加边框 / 拼图）：把当前版式一并交出去（merge 回程判定同理）
  const layoutTool = active.value === "frame" || active.value === "collage" ? active.value : "";
  const merge = !!layoutTool && frameEdit;
  if (layoutTool && ui.frameDraft && ui.frameDraftTool === layoutTool) {
    ui.setChainHandoff(layoutTool, { layout: ui.frameDraft }, merge);
  } else {
    ui.setChainHandoff(chainOpId.value, {}, merge);
  }
  router.push(target);
}

type ToolId = WorkshopToolId;

/** 工具 id → 面板组件（唯一分发表，取代 12 分支 v-else-if 链） */
const TOOL_COMPONENTS: Record<string, unknown> = {
  recipe: RecipeTool,
  journal: JournalTool,
  beauty: BeautyTool,
  style_transfer: StyleTransferTool,
  upscale: UpscaleTool,
  smart_edit: SmartEditTool,
  film_sim: FilmSimTool,
  frame: FrameTool,
  collage: CollageTool,
  color_transfer: ColorTransferTool,
  auto_grade: AutoGradeTool,
  local_beauty: LocalBeautyTool,
  face_reshape: LocalReshapeTool,
};

const primary = primaryTool();
const grouped = singleToolsByGroup();
const singleOpen = ref(false);

/* ---------------- 左栏条目模型：单步工具 + 光影与景深（同一形状） ----------------

「光影与景深」不再是顶层独立分区：场景重建光 / 景深虚化作为 light 组的两个条目
渲染进单步工具手风琴。它们不是工具（没有面板组件，点击后带素材跳工作台），
所以左栏条目用一个小 union 统一形状 —— 同栏同构，不搞两套交互语法。
注入是纯展示口径：不改工具归属、不改后端能力（FEAT-169 的同一纪律）。 */

type NavItem =
  | { kind: "tool"; tool: CatalogToolDef; icon: string }
  | { kind: "depth"; op: (typeof DEPTH_OPS)[number]; label: string; icon: string; desc: string };

const depthItems: NavItem[] = DEPTH_OPS.map((op) => ({
  kind: "depth",
  op,
  label: opLabel(op),
  icon: op,
  desc: `带入当前素材，在工作台单独调整${opLabel(op)}`,
}));

const toolItem = (t: CatalogToolDef): NavItem => ({ kind: "tool", tool: t, icon: t.icon });

/**
 * 左栏分组（展开态与收起轨共用一份顺序）：catalog groups 顺序 + light 组注入深度算子。
 * light 组在 catalog 里没有工具（scene_relight / depth_bokeh 是算子不是工具），
 * singleToolsByGroup 会滤掉空组 —— 所以这里按 GROUPS 重建，把 depth 伪条目补回去。
 */
const navGroups = computed<Array<GroupDef & { items: NavItem[] }>>(() => {
  const byId = new Map(grouped.map((g) => [g.id, g.items]));
  const out: Array<GroupDef & { items: NavItem[] }> = [];
  for (const g of GROUPS) {
    const items: NavItem[] = g.id === "light" ? [...depthItems] : [];
    items.push(...(byId.get(g.id) ?? []).map(toolItem));
    if (items.length) out.push({ ...g, items });
  }
  return out;
});

/**
 * 收起态图标轨的条目顺序：把所有分组摊平。
 *
 * 摊平而不是保留分组 —— 40px 宽的轨里放不下分组头，而收起态的目的是
 * 「快速换工具」，需要的是**一列可直接点的图标**，不是再来一层折叠。
 * 顺序沿用分组顺序（navGroups 已按 catalog 的 groups 顺序排好），
 * 所以展开 / 收起两次看到的相对次序一致，不会让人觉得「换了地方」。
 */
const railTools = computed<NavItem[]>(() => navGroups.value.flatMap((g) => g.items));

function itemKey(it: NavItem): string {
  return it.kind === "tool" ? it.tool.id : `op:${it.op}`;
}
function itemLabel(it: NavItem): string {
  return it.kind === "tool" ? it.tool.label : it.label;
}
function itemDesc(it: NavItem): string {
  return it.kind === "tool" ? it.tool.desc : it.desc;
}
function itemReady(it: NavItem): boolean {
  return it.kind !== "tool" || it.tool.ready;
}
function itemBusy(it: NavItem): boolean {
  return it.kind === "tool" && toolBusy(it.tool.id);
}
function itemActive(it: NavItem): boolean {
  return it.kind === "tool" && active.value === it.tool.id;
}
/** 条目点击：工具走 selectTool，光影与景深走工作台跳转（同栏两种落点） */
function activateItem(it: NavItem): void {
  if (it.kind === "depth") openDepthEffect(it.op);
  else selectTool(it.tool);
}

/* ---------------- 单步工具：分组手风琴（BUG-2026-1122-009） ---------------- */

/**
 * 已展开的分组 id 列表。
 *
 * 为什么默认一次只开一组：15 个条目平铺在一栏里是 **21 个可读项**（含 6 个分组头），
 * 远超人一次能扫读的量（工作记忆 4±1）。点分组头仍按手风琴语义走 ——
 * 开一组就关掉别的，任一决策点上的可见选项回到「1 个分组 + ≤6 个条目」。
 *
 * 但「全都摊开看一眼」是另一件真实需求（找某个记得名字但记不清归组的工具），
 * 所以状态用数组而不是单个 id：分组头仍旧互斥，另外给一对
 * 「全部展开 / 全部折叠」——**那是用户主动要求的全量视图，不是默认态**。
 */
const openGroups = ref<string[]>([]);

/** 分组是否展开 */
function groupOpen(id: string): boolean {
  return openGroups.value.includes(id);
}

/** 点分组头：手风琴语义（开了就关、关了则独占展开） */
function toggleGroup(id: string): void {
  openGroups.value = groupOpen(id) ? [] : [id];
}

/** 当前激活工具所属的分组：切工具时自动确保它可见，用户不用先找 */
function ensureGroupVisible(groupId: string) {
  if (!groupId) return;
  if (!groupOpen(groupId)) openGroups.value = [...openGroups.value, groupId];
}

/** 可见分组是否已经全开（决定按钮显示「全部折叠」还是「全部展开」） */
const allGroupsOpen = computed(
  () => navGroups.value.length > 0 && navGroups.value.every((g) => groupOpen(g.id)),
);

/** 全部展开 / 全部折叠 */
function toggleAllGroups(): void {
  openGroups.value = allGroupsOpen.value ? [] : navGroups.value.map((g) => g.id);
}

/* ---------------- 工具状态 / 素材托盘 ---------------- */

/** 工具选择与素材托盘提在 store：离开页面再回来不重置，任务状态也不丢 */
const ui = useWorkshopUiStore();
const active = computed<ToolId>({
  get: () => ui.active,
  set: (v) => {
    ui.active = v;
  },
});
const tray = computed<string[]>({
  get: () => ui.tray,
  set: (v) => {
    ui.tray = v;
  },
});

/**
 * 当前选中的素材下标（FEAT-275）：单步工具「点第几张图，就是第几张图出效果」。
 * 只是「预览主语」，不影响批量出片张数；切工具 / 素材变动时回到第一张。
 * pickTick 每次点选自增：让工具即便「点的还是当前这张」也能重新应用一次。
 */
const activePhoto = ref(0);
const pickTick = ref(0);
function pickPhoto(i: number): void {
  activePhoto.value = i;
  pickTick.value += 1;
}
watch(active, () => {
  activePhoto.value = 0;
});
watch(
  () => tray.value.length,
  (n) => {
    if (activePhoto.value >= n) activePhoto.value = 0;
  },
);

/**
 * 只有「加边框 / 拼图」这两个带画布预览的工具吃「托盘选中的素材」。
 * 其余工具不下发这两个 prop —— 否则会作为多余属性落到它们的根节点上。
 */
const pickProps = computed<{ activePhoto?: number; pickTick?: number }>(() =>
  active.value === "frame" || active.value === "collage"
    ? { activePhoto: activePhoto.value, pickTick: pickTick.value }
    : {},
);
/** AI 模型设置弹窗 */
const settingsOpen = ref(false);

/**
 * 左栏栅格宽度：收起时只剩图标轨。
 *
 * **用 CSS 变量下发，不直接写 inline `grid-template-columns`**：inline 样式会
 * 压过样式表里的一切，包括 900px 窄窗那条「折成单栏」的媒体查询 ——
 * 结果是窄窗下仍然被强行分成两栏。只下发一个宽度变量，让媒体查询照常
 * 整条替换 `grid-template-columns`。
 * 数值取自 `WORKSHOP_NAV_WIDTHS`（唯一真相点）。
 */
const navCols = computed(() => ({
  "--ws-nav-w": `${
    ui.navCollapsed ? WORKSHOP_NAV_WIDTHS.collapsed : WORKSHOP_NAV_WIDTHS.expanded
  }px`,
}));

/* 左侧运行中圆点：catalog id 与 Python 作业名同域，不再需要映射表 */
const aiStore = useAiStudioStore();
function toolBusy(id: ToolId): boolean {
  const jobId = aiStore.activeJobId(id);
  if (!jobId) return false;
  const j = aiStore.jobs[jobId];
  return !!j && (j.status === "queued" || j.status === "running");
}

const activeDef = computed<CatalogToolDef>(
  () => toolById(active.value) ?? primary,
);
const activeComponent = computed(() => TOOL_COMPONENTS[active.value] ?? null);

/**
 * 工具来源（FEAT-199）：本机算法 / 本机模型 / API 模型·本地 / API 模型·云端 / 未配置。
 *
 * 判据全在 `utils/modelOrigin.ts`：执行方式取 catalog，走供应商的按 baseUrl 主机名分流
 * （回环 → 本地，免费；其它 → 云端，计费）。**不能**直接用 `activeDef.backend` ——
 * 那个字段只说明「跑本机算子还是调模型」，分不出「零模型算法」与「本地 ONNX 模型」。
 */
const activeOrigin = computed<OriginInfo>(() => originOfTool(active.value, aiStore.settings));

/** 主入口「一键出片」背后是四条配方，来源要按配方集合判（人像配方要本地模型） */
const primaryOrigin = computed<OriginInfo>(() =>
  originOfRecipeSet(
    RECIPES.map((r) => r.id),
    aiStore.settings,
  ),
);

/** 左栏每一项的来源角标；主入口也走同一函数，不另写一份判定 */
function originTag(toolId: string): OriginInfo {
  return originOfTool(toolId, aiStore.settings);
}

const headerMeta = computed(
  () =>
    `${activeDef.value.label} · 素材 ${tray.value.length} 张 · ${activeOrigin.value.label}`,
);

/* ---------------- 入口：从相册/灯箱带照片进来 ---------------- */

/**
 * 兼容两种带入方式（拼/拆统一走 `utils/workshopHandoff`，入口侧不再各写一份）：
 * - `?photos=a|b|c`：单张与多选统一用这个键（FEAT-187）
 * - `?photo=<绝对路径>`：旧链接兜底（FEAT-150 曾用），保留以免历史书签失效
 * 带照片直接落在 ①一键出片 —— 「打开即用」，不让用户再看一遍侧栏。
 */
onMounted(() => {
  const q = route.query;
  const legacyOne = typeof q.photo === "string" ? q.photo : "";
  const incoming = dedupePhotoPaths([legacyOne, ...splitPhotoPaths(q.photos)]);
  if (incoming.length) {
    tray.value = [...new Set([...tray.value, ...incoming])];
    active.value = primary.id;
  }
  // `?tool=` 优先于默认工位（校验合法性，避免深链把界面切到不存在的工具）
  if (typeof q.tool === "string" && isWorkshopTool(q.tool)) active.value = q.tool;
  // 来源标注要读已绑定的供应商地址（FEAT-199）：不主动拉一次，用户没进过
  // 「模型设置」时所有云端工具会一直停在「配置未载入」的兜底文案。
  // 失败静默：标注只是提示，不该因读设置失败而挡住工坊。
  void aiStore.loadSettings().catch(() => undefined);
  // 提前拉起本机工坊服务并校验已安装的模型，避免打包版首次解压占用预览时间。
  // 只查询本机状态，不下载模型，也不发送照片。
  void aiStore.localModels().catch(() => undefined);
});

async function addPhotos() {
  const list = await pickPhotos();
  if (list.length) tray.value = [...new Set([...tray.value, ...list])];
}

function removePhoto(path: string) {
  tray.value = tray.value.filter((p) => p !== path);
}

function clearTray() {
  tray.value = [];
}

function selectTool(t: CatalogToolDef) {
  active.value = t.id;
  // 切到某个工具时，把它所在的分组展开 —— 否则用户点了深链进来
  // 看到的是"选中了某个工具，但它在收起的组里"，等于没选。
  ensureGroupVisible(t.group);
}
</script>

<template>
  <div class="ws-page">
    <AppHeader title="创意工坊" icon="🎨" :meta="headerMeta" />

    <div class="ws-layout" :style="navCols">
      <!--
        左栏：三层 IA。分区是展示口径，工具集合仍是一张 catalog 表。
        收起 = 只剩图标轨（图标仍可点，换工具不必先展开）；栅格宽度由 navCols 下发。
      -->
      <aside v-glass class="ws-side" :class="{ 'nav-collapsed': ui.navCollapsed }" aria-label="创意工坊侧边栏">
        <div class="module-sidebar-veil" aria-hidden="true"></div>
        <div class="ws-side-head-wrap">
          <div class="ws-side-head-top">
            <span class="ws-module-mark" aria-hidden="true">
              <WorkspaceIcon name="workshop" :size="21" />
            </span>
            <div class="ws-module-copy">
              <strong>创意工坊</strong>
              <small>快速出片、批量修图与单步创作</small>
            </div>
            <button
              class="side-collapse"
              type="button"
              :aria-label="ui.navCollapsed ? '展开创意工坊侧边栏' : '收起创意工坊侧边栏'"
              :title="ui.navCollapsed ? '展开侧边栏' : '收起侧边栏，把宽度还给工作区'"
              :aria-expanded="!ui.navCollapsed"
              @click="ui.toggleNav()"
            >
              <RailChevron :dir="ui.navCollapsed ? 'right' : 'left'" />
            </button>
          </div>
          <button
            type="button"
            class="ws-side-home"
            title="返回主页（切换其他大组件）"
            @click="router.push('/home')"
          >
            <WorkspaceIcon name="arrow-left" :size="15" />
            <span class="ws-home-label">返回主页</span>
          </button>
        </div>

        <!--
          收起态：只留图标轨。**图标仍可点** —— 收起是为了把宽度还给工作区，
          不是禁用导航；要先展开才能换工具的话，收起就变成了惩罚。
          名称与说明收进 title（悬停可达），选中态仍用下划线，和展开态同一套语言。
        -->
        <div v-if="ui.navCollapsed" class="side-rail">
          <button
            class="rail-item"
            :class="{ on: active === primary.id }"
            type="button"
            :title="`${primary.label} · ${primary.desc}`"
            :aria-label="primary.label"
            @click="selectTool(primary)"
          >
            <ToolIcon :name="primary.icon" :size="17" />
            <span v-if="toolBusy(primary.id)" class="side-dot" aria-hidden="true" />
          </button>
          <button
            class="rail-item"
            type="button"
            title="工作台模式：带入当前素材，逐图对比、批量出片"
            aria-label="工作台"
            @click="goWorkbench"
          >
            <ToolIcon name="workbench" :size="17" />
            <span class="rail-arrow" aria-hidden="true">↗</span>
          </button>

          <span class="rail-sep" aria-hidden="true" />

          <button
            v-for="it in railTools"
            :key="itemKey(it)"
            class="rail-item"
            :class="{ on: itemActive(it), planned: !itemReady(it) }"
            type="button"
            :title="itemReady(it) ? `${itemLabel(it)} · ${itemDesc(it)}` : `${itemLabel(it)}（规划中）`"
            :aria-label="itemLabel(it)"
            @click="activateItem(it)"
          >
            <ToolIcon :name="it.icon" :size="17" />
            <span v-if="itemBusy(it)" class="side-dot" aria-hidden="true" />
            <span v-else-if="!itemReady(it)" class="rail-plan" aria-hidden="true" />
            <span v-else-if="it.kind === 'depth'" class="rail-arrow" aria-hidden="true">↗</span>
          </button>
        </div>

        <div class="side-group" v-if="!ui.navCollapsed">
          <h3 class="side-h">快速出图</h3>
          <button
            class="side-item"
            :class="{ on: active === primary.id }"
            type="button"
            :title="primary.desc"
            @click="selectTool(primary)"
          >
            <span class="side-ico"><ToolIcon :name="primary.icon" :size="15" /></span>
            <span class="side-name">{{ primary.label }}</span>
            <span v-if="toolBusy(primary.id)" class="side-dot" title="任务运行中" aria-label="任务运行中" />
            <OriginTag v-else :info="primaryOrigin" variant="short" no-title />
          </button>
          <button
            class="side-item"
            type="button"
            title="工作台模式：带入当前素材，逐图对比、批量出片"
            @click="goWorkbench"
          >
            <span class="side-ico"><ToolIcon name="workbench" :size="15" /></span>
            <span class="side-name">工作台</span>
            <span class="side-arrow" aria-hidden="true">↗</span>
          </button>
        </div>

        <div class="side-group" v-if="!ui.navCollapsed">
          <button class="side-toggle" type="button" :aria-expanded="singleOpen" @click="singleOpen = !singleOpen">
            <h3 class="side-h">单步工具</h3>
            <span class="side-chevron" :class="{ open: singleOpen }" aria-hidden="true">›</span>
          </button>

          <template v-if="singleOpen">
            <!-- 全部展开 / 全部折叠：与分组头左缘对齐的一个图标按钮。
                 图标 + title：左栏只有 168px，一行文字会把搜索框与分组头
                 挤在一起；图标既占得少，语义也直（向下=摊开，向上=收起）。 -->
            <div class="side-acts">
              <button
                class="side-act"
                type="button"
                :aria-label="allGroupsOpen ? '全部折叠' : '全部展开'"
                :aria-expanded="allGroupsOpen"
                :title="
                  allGroupsOpen
                    ? '全部折叠：把所有分组收回，只留下分组头'
                    : '全部展开：一次摊开所有分组（默认仍是一组一组地看）'
                "
                @click="toggleAllGroups"
              >
                <svg
                  viewBox="0 0 16 16"
                  class="side-act-ico"
                  :class="{ up: allGroupsOpen }"
                  aria-hidden="true"
                >
                  <path d="M4 5.6L8 9.2l4-3.6" />
                  <path d="M4 9.6L8 13.2l4-3.6" />
                </svg>
              </button>
            </div>

            <!--
              按类型分组（FEAT-169）：用户想的是「我要改什么」，不是「跑在哪」。
              改成手风琴（BUG-2026-1122-009）：一次只展开一组，
              任一决策点的可见选项回到 ≤4。
            -->
            <template v-for="g in navGroups" :key="g.id">
              <button
                class="side-sub side-sub-toggle"
                type="button"
                :aria-expanded="groupOpen(g.id)"
                :title="g.desc"
                @click="toggleGroup(g.id)"
              >
                <span>{{ g.label }}</span>
                <span class="side-sub-count">{{ g.items.length }}</span>
                <span class="side-chevron" :class="{ open: groupOpen(g.id) }" aria-hidden="true">›</span>
              </button>

              <div v-show="groupOpen(g.id)" class="side-sub-items">
                <button
                  v-for="it in g.items"
                  :key="itemKey(it)"
                  class="side-item"
                  :class="{ on: itemActive(it) }"
                  type="button"
                  :title="itemDesc(it)"
                  @click="activateItem(it)"
                >
                  <span class="side-ico"><ToolIcon :name="it.icon" :size="15" /></span>
                  <span class="side-name">{{ itemLabel(it) }}</span>
                  <span v-if="itemBusy(it)" class="side-dot" title="任务运行中" aria-label="任务运行中" />
                  <span v-else-if="!itemReady(it)" class="side-tag">规划</span>
                  <!-- 光影与景深：不在工坊内开面板，带素材跳工作台，用 ↗ 与工具区分 -->
                  <span v-else-if="it.kind === 'depth'" class="side-arrow" aria-hidden="true">↗</span>
                  <!-- 来源角标（FEAT-199）：本机算法 / 本机模型 / API 模型·本地 / API 模型·云端 / 未配置。
                       左栏窄，用 short 形态（本机 / 本地 API / 云端 API）；完整标签在标题行。
                       悬停说明由 OriginTag 自带。 -->
                  <OriginTag v-else :info="originTag(it.tool.id)" variant="short" />
                </button>
              </div>
            </template>
          </template>
        </div>
      </aside>

      <!-- 右栏：当前工具的工作区 -->
      <div class="ws-main">
        <header class="main-head">
          <span class="main-ico"><ToolIcon :name="activeDef.icon" :size="18" /></span>
          <h2 class="main-title">{{ activeDef.label }}</h2>
          <span class="main-sub">{{ activeDef.desc }}</span>
          <button
            v-if="chainOpId"
            class="ai-ghost"
            type="button"
            style="margin-left: auto"
            title="带到工作台的创意组合：素材与本工具对应的组件已就位，可继续串其它组件"
            @click="openInChain"
          >
            在创意组合中打开 ↗
          </button>
          <button
            class="ai-ghost"
            type="button"
            :style="chainOpId ? '' : 'margin-left: auto'"
            @click="settingsOpen = true"
          >
            ⚙ 模型设置
          </button>
        </header>

        <!-- 来源行（FEAT-199）：切到哪个工具就说清「这一步跑在哪、花不花钱」。
             只在这一处渲染，不在 14 个面板组件里各加一遍 —— 面板只管自己的参数区。 -->
        <p class="origin-row" :class="activeOrigin.origin">
          <OriginTag :info="activeOrigin" no-title />
          <span class="origin-detail">{{ activeOrigin.detail }}</span>
        </p>

        <!-- 素材托盘：所有工具共用一份输入 -->
        <PhotoTray
          :paths="tray"
          :active-index="activePhoto"
          @select="pickPhoto"
          @add="addPhotos"
          @remove="removePhoto"
          @clear="clearTray"
        />

        <!-- 由 catalog 分发表驱动，取代 12 分支 v-else-if -->
        <component
          :is="activeComponent"
          v-if="activeComponent"
          :paths="tray"
          v-bind="pickProps"
        />

        <!-- 规划中：不假装能跑，把"将来会怎么用"写清楚 -->
        <section v-else-if="!activeDef.ready" class="planned">
          <p class="planned-title">「{{ activeDef.label }}」还在做，当前版本不可用。</p>
          <ol v-if="activeDef.steps?.length" class="steps">
            <template v-for="(s, i) in activeDef.steps" :key="s">
              <li class="step">
                <span class="step-n">{{ i + 1 }}</span>
                <span class="step-t">{{ s }}</span>
              </li>
              <li v-if="i < (activeDef.steps?.length ?? 0) - 1" class="step-arrow" aria-hidden="true">›</li>
            </template>
          </ol>
          <p v-if="activeDef.note" class="planned-note">{{ activeDef.note }}</p>
          <p class="planned-note dim">功能上线后，这里会直接在同一个素材托盘上工作，不需要重新选照片。</p>
        </section>

        <section v-else class="planned">
          <p class="planned-title">「{{ activeDef.label }}」暂未接入面板。</p>
          <p class="planned-note dim">工具已在清单中登记（{{ TOOLS.length }} 项），面板组件待补齐。</p>
        </section>

        <p class="colophon pm-reading-surface">
          这里只接 LR 导出的 JPG/PNG：本机步骤免费离线、照片不上传；模型步骤会把所选照片发到你配置的服务
          （可用本机 Ollama / LM Studio，也可用云端 API）。产物只写进你自己选的文件夹，原图不动。
        </p>
        <p class="colophon lock-note pm-reading-surface">
          <span class="lock-h">形状不变</span>
          影调与滤镜类工具只改颜色与质感，不改任何物体的形状：本机走逐色查表天然几何恒等；
          模型步骤会额外做结构校验，一旦检出脸型或构图被改就告警并回退。
        </p>
      </div>
    </div>

    <AiSettingsDialog v-model="settingsOpen" />
  </div>
</template>

<style scoped>
/* 页面壳：布局与相册页 / 时间线页一致 —— 左栏导航 + 右栏内容，
   左右留白用全站 --gutter（= --sp-8 = 52px） */
.ws-page {
  min-height: 100vh;
  padding-bottom: 48px;
}

.ws-layout {
  display: grid;
  /* 左栏宽度由页面按「展开 168 / 收起 40」下发（--ws-nav-w），
     媒体查询里整条替换成单栏时不受影响。 */
  grid-template-columns: var(--ws-nav-w, 168px) minmax(0, 1fr);
  gap: 30px;
  padding: 16px var(--gutter) 0;
  align-items: start;
  transition: grid-template-columns var(--dur-2) var(--ease-out);
}

/* 左栏吸顶：工具切换始终可点；桌面端对齐参考稿的独立侧栏面板 */
/* 根节点材质由 v-glass 下发，此处只声明吸顶几何 */
.ws-side {
  position: sticky;
  top: 66px;
}

.side-group + .side-group {
  margin-top: 18px;
}

/* ---------- 左栏收纳（折叠 / 图标轨） ---------- */

/* 收起/展开按钮：展开态压在栏顶右侧（不占一行高度，避免栏顶多出一条空行）；
   收起态居中 —— 它此时是整条轨唯一的「宽」控件。 */
.side-collapse {
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  margin: 0 0 6px auto;
  padding: 0;
  border: 1px solid var(--c-rule);
  border-radius: 5px;
  background: none;
  color: var(--fg-2);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out);
}
.side-collapse:hover {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.side-collapse:focus-visible {
  outline: none;
  border-color: color-mix(in srgb, var(--c-accent) 60%, transparent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--c-accent) 28%, transparent);
}
.nav-collapsed .side-collapse {
  margin: 2px auto 10px;
}

/* 收起态图标轨：一列可直接点的图标。
   40px 宽下每项 30px 见方，图标 17px —— 命中区比展开态的行高（27px）还大一点，
   收起不是「变得更难点」，而是「少看了字、少了可点面积上的歧义」。
   图标轨比展开态高（15 项 × 33px ≈ 495px），矮窗口（本项目最小 600px 高）会溢出
   视口 —— 所以它自己滚，而不是把页面撑长（.ws-side 是 sticky，撑长后底部永远够不着）。 */
.side-rail {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 3px;
  max-height: calc(100vh - 130px);
  overflow-y: auto;
  scrollbar-width: none;
}
.side-rail::-webkit-scrollbar {
  display: none;
}

.rail-item {
  position: relative;
  display: grid;
  place-items: center;
  width: 30px;
  height: 30px;
  padding: 0;
  border: none;
  border-radius: var(--r-cover);
  background: none;
  color: var(--fg-2);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    background var(--dur-2) var(--ease-out);
}
.rail-item:hover {
  color: var(--fg);
  background: var(--hover);
}
/* 选中态与展开态同一套语言：提亮 + 底部 1.5px 强调下划线（不用左侧竖条） */
.rail-item.on {
  color: var(--fg);
  background: var(--hover);
}
.rail-item.on::after {
  content: "";
  position: absolute;
  left: 7px;
  right: 7px;
  bottom: 2px;
  height: 1.5px;
  border-radius: 2px;
  background: var(--c-accent);
}
.rail-item.planned {
  opacity: 0.62;
}
.rail-arrow {
  position: absolute;
  right: 1px;
  bottom: 1px;
  font-size: 8.5px;
  line-height: 1;
  color: var(--fg-3, var(--fg-2));
}
/* 规划中小点：与展开态的「规划」文字同一语义，只是压成一个点 */
.rail-plan {
  position: absolute;
  right: 5px;
  top: 5px;
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: var(--fg-3, var(--fg-2));
}
.rail-sep {
  width: 18px;
  height: 1px;
  margin: 6px 0;
  background: var(--c-rule);
}

/* ③ 单步工具默认折叠：一个折叠开关，不是再加一层分组壳。
   高度显式给 26px：里面是 9.5px 的 h3，内容撑出来只有 16px —— 那不是可点的行，
   是个碰运气的小目标。
   position:relative 是必需的：.side-toggle 没有定位时，
   绝对定位的箭头会退回 .ws-side（sticky）当包含块，被推到容器右缘外 6px。 */
.side-toggle {
  position: relative;
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  height: 26px;
  padding: 0;
  border: none;
  background: none;
  cursor: pointer;
  text-align: left;
}
.side-toggle .side-h {
  margin-bottom: 0;
  /* 标题吸收剩余空间，箭头贴右。
     用 flex:1（basis auto）而不是 1 1 0：flex-basis:0 时浏览器按
     min-content 兜底算最小尺寸，「单步工具」+ .15em 字距的 min-content
     仍比可用空间宽，于是标题占 166px，把 16px 的箭头挤出容器（实测溢出 6px）。 */
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.side-chevron {
  margin-left: auto;
  flex-shrink: 0;
  /* 固定宽度 + 文字居中：箭头是 4.3px 宽的字形，rotate(90deg) 绕自身原点转后
     变成 16px 宽，若按字形原点转就会向右溢出容器（实测 6px）。
     给一个 16px 的槽位并让字形居中，旋转后仍在槽内。 */
  width: 16px;
  text-align: center;
  font-size: var(--fs-body);
  line-height: 1;
  color: var(--fg-2);
  transition: transform var(--dur-2) var(--ease-out);
}
.side-chevron.open {
  transform: rotate(90deg);
}
.side-sub {
  margin: 10px 0 4px 9px;
  font-size: var(--fs-label);
  letter-spacing: 0.1em;
  font-weight: 600;
  color: var(--fg-3, var(--fg-2));
}

/* 分组手风琴（BUG-2026-1122-009）：分组头从静态小标变成可点的开关。
   一次只展开一组 —— 任一决策点的可见选项回到 ≤4（原来是 17 个可读项）。 */
.side-sub-toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  width: calc(100% - 9px);
  height: 26px;
  margin: 8px 0 0 9px;
  padding: 0 6px 0 0;
  border: none;
  border-radius: var(--r-cover);
  background: none;
  text-align: left;
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
.side-sub-toggle:hover {
  color: var(--fg-2);
  background: var(--hover);
}
.side-sub-toggle .side-chevron {
  margin-left: 0;
  font-size: var(--fs-meta);
}
.side-sub-count {
  font-size: var(--fs-label);
  color: var(--fg-3, var(--fg-2));
  font-variant-numeric: tabular-nums;
}
/* 展开的分组：标题提亮，让"当前这一组是开着的"一眼可见 */
.side-sub-toggle[aria-expanded="true"] {
  color: var(--fg-2);
}
/* 组内工具：缩进一级，视觉上从属于分组头 */
.side-sub-items {
  margin: 3px 0 0;
}

/* 全部展开 / 全部折叠：与分组头左缘对齐的一个图标按钮。
   不做成主按钮 —— 它是「看全部」的旁路入口，不是默认路径。 */
.side-acts {
  display: flex;
  gap: 4px;
  margin: 6px 0 0 9px;
}
.side-act {
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  margin: 0;
  padding: 0;
  border: 1px solid var(--c-rule);
  border-radius: 5px;
  background: none;
  color: var(--fg-2);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out);
}
.side-act-ico {
  width: 13px;
  height: 13px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
  transition: transform var(--dur-2) var(--ease-out);
}
/* 已全开 → 箭头翻上去，表示「再点就收回」 */
.side-act-ico.up {
  transform: rotate(180deg);
}
.side-act:hover:not(:disabled) {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.side-act:disabled {
  opacity: 0.45;
  cursor: default;
}

.side-arrow {
  font-size: var(--fs-meta);
  color: var(--fg-2);
}

/* 光影与景深组条目：与工具项同形（同一 .side-item），仅多一个 ↗ ——
   语义是「带你离开本页去工作台」，不是「在本页开面板」。
   悬停时箭头跟文字一起提亮，与「工作台」入口（.side-arrow）同一套语言。 */
.side-item .side-arrow {
  flex-shrink: 0;
  transition: color var(--dur-2) var(--ease-out);
}
.side-item:hover .side-arrow,
.side-item.on .side-arrow {
  color: var(--fg);
}

/* 分组小标：与全站小标同一字阶（9.5px / .15em / 600 / --fg-2） */
.side-h {
  margin: 0 0 6px;
  font-size: 9.5px;
  letter-spacing: 0.15em;
  text-transform: uppercase;
  font-weight: 600;
  color: var(--fg-2);
}

/* 工具项：整行可点。选中 = 文字提亮 + 底部 1.5px 强调下划线，底只给 --hover ——
   不用整块高亮：一栏 4 项每项一块底，会变成"一堆小卡片"，读不出层级。
   不用左侧 2px 竖条：那是「圆角盒子单侧边条」（craft-floor 绝对禁令）——
   border-radius 会把竖条两端切出弯钩，读起来像独立的小板块。
   下划线与相册页 `.side-item.on`、顶栏导航 `.mh-nav-item.on` 用同一套语言 ——
   三处左栏/导航在同一屏里切换时不能差 3px，否则会被读成"两个组件"。 */
.side-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  height: 27px;
  padding: 0 7px 0 9px;
  border: none;
  border-radius: 5px;
  background: none;
  font-size: 12.5px;
  color: var(--fg-2);
  text-align: left;
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    background var(--dur-2) var(--ease-out);
}

.side-item:hover {
  color: var(--fg);
  background: var(--hover);
}

.side-item.on {
  color: var(--fg);
  font-weight: 600;
  background: var(--hover);
}

.side-item.on::after {
  content: "";
  position: absolute;
  left: 9px;
  right: 7px;
  bottom: 2px;
  height: 1.5px;
  border-radius: 2px;
  background: var(--c-accent);
}

.side-ico {
  display: grid;
  place-items: center;
  width: 15px;
  height: 15px;
  flex-shrink: 0;
}

.side-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 规划中标记：弱色一行小字，不做成彩色徽标 —— 它只是"暂时还不能用"，
   不是这一栏里最重要的信息。字阶与相册页的计数 `.side-n` 一致。
   注：不再在栏底写「N / M 个可用」—— 每一项自己已经标了「规划」，
   再汇总一次等于同一件事说两遍，还占掉左栏最显眼的位置。 */
.side-tag {
  font-size: 10.5px;
  color: var(--fg-3, var(--fg-2));
  font-variant-numeric: tabular-nums;
}

/* 运行中圆点：轻微脉动，只提示"这个工具还有后台任务在跑"，不抢工具名的注意力 */
.side-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--c-accent);
  flex-shrink: 0;
  animation: side-dot-pulse 1.6s ease-out infinite;
}

@keyframes side-dot-pulse {
  0% {
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--c-accent) 55%, transparent);
  }
  70% {
    box-shadow: 0 0 0 5px transparent;
  }
  100% {
    box-shadow: 0 0 0 0 transparent;
  }
}

/* ---------- 右栏 ---------- */
.ws-main {
  min-width: 0;
}

.main-head {
  display: flex;
  align-items: center;
  gap: 10px;
  /* 与相册页 `.main-head` 同一间距 */
  margin-bottom: 10px;
}

.main-ico {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  color: var(--c-accent);
  box-shadow: inset 0 0 0 1px var(--c-rule);
  flex-shrink: 0;
}

.main-title {
  margin: 0;
  font-size: var(--fs-head);
  font-weight: var(--fw-strong);
  color: var(--fg);
  flex-shrink: 0;
}

.main-sub {
  font-size: var(--fs-meta);
  color: var(--fg-2);
  line-height: 1.5;
  min-width: 0;
}

/* 来源行（FEAT-199）：一枚档位角标 + 一句说明。
   不做成卡片或彩色条 —— 它是「切到这个工具时顺手确认一句」的信息，
   与页脚旁注同级；用分隔线压住一段空间即可。 */
.origin-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 0 0 12px;
  padding: 0 0 10px;
  border-bottom: 1px solid var(--c-rule);
  font-size: var(--fs-meta);
  line-height: 1.5;
}

/* 档位角标在这里承担「首要信息」，给一点字重；颜色仍由 OriginTag 决定 */
.origin-row :deep(.origin-tag) {
  font-weight: 600;
  flex: none;
}

.origin-detail {
  min-width: 0;
  color: var(--fg-2);
  text-wrap: pretty;
}

/* 未配置模型：这一行是「现在点了会报错」的预告，底色点到为止 */
.origin-row.unconfigured {
  border-bottom-color: color-mix(in srgb, var(--c-danger) 35%, var(--c-rule));
}

/* ---------- 规划中 ---------- */
.planned {
  padding: 18px 20px;
  border-radius: var(--r-ui);
  border: 1px dashed var(--c-rule);
  background: var(--hover, rgba(120, 120, 130, 0.05));
}

.planned-title {
  margin: 0 0 10px;
  font-size: var(--fs-title);
  font-weight: var(--fw-em);
  color: var(--fg);
}

/* 流程条：横排四步（右栏宽度够，横读成一句"选图 › 抽主题 › 套版 › 出图"） */
.steps {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0 0 12px;
  padding: 0;
  list-style: none;
}

.step {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 26px;
  padding: 0 11px 0 7px;
  border-radius: var(--r-pill);
  box-shadow: inset 0 0 0 1px var(--c-rule);
  font-size: var(--fs-meta);
  color: var(--fg);
}

.step-n {
  display: grid;
  place-items: center;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  font-size: 9.5px;
  color: var(--c-accent);
  background: color-mix(in srgb, var(--c-accent) 16%, transparent);
  font-variant-numeric: tabular-nums;
}

/* 箭头单独成项：放进 pill 里会把圆角切开 */
.step-arrow {
  margin: 0 -2px;
  font-size: var(--fs-body);
  color: var(--fg-2);
  list-style: none;
}

.planned-note {
  margin: 0 0 6px;
  font-size: var(--fs-body);
  line-height: 1.6;
  color: var(--fg-2);
}

.dim {
  opacity: 0.82;
}

/* 页脚旁注：这页工具的承诺，写在最下方一句带过 */
.colophon {
  margin: 22px 0 0;
  padding-top: 14px;
  border-top: 1px solid var(--c-rule);
  font-size: var(--fs-meta);
  color: var(--fg-2);
  line-height: 1.65;
}

/* 第二条旁注接着排，不再重复一条分隔线（同一段承诺的两句）。
   背景图模式下两条各自带承载面（.pm-reading-surface）：承载面本身就是分隔，
   所以原来的 border-top 分隔线要去掉（否则会叠在承载面上缘外侧，读作两条线），
   间距改用承载面之间的 8px 间隙；纯色模式下仍是原来那条连排的排版。 */
.colophon + .colophon {
  margin-top: 8px;
  padding-top: 0;
  border-top: none;
}
body.theme-on-image .colophon {
  /* 承载面自带内边距与圆角，上方的 border-top 分隔线要撤掉 */
  margin-top: 22px;
  padding-top: 10px;
  border-top: none;
}
body.theme-on-image .colophon + .colophon {
  margin-top: 8px;
  padding-top: 10px;
}

/* 「形状不变」这句是硬承诺，不是补充说明：用小标 + 提亮一词点出来，
   不做成彩色徽标 —— 它不该抢走工具列表的注意力。 */
.lock-h {
  margin-right: 7px;
  font-weight: 600;
  color: var(--fg);
}

.lock-h::after {
  content: "·";
  margin-left: 7px;
  color: var(--fg-3, var(--fg-2));
}

/* ---------- 窄窗：左栏折成横向工具条 ---------- */
@media (max-width: 900px) {
  .ws-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 14px;
    padding: 12px var(--sp-5) 0;
  }
  .ws-side {
    position: static;
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
    overflow-x: auto;
    padding-bottom: 2px;
    /* 滚动条不再藏：原来 scrollbar-width:none + ::-webkit-scrollbar{display:none}
       把提示一起藏了 —— 390px 下 12/15 个工具在视口外，用户完全不知道右边还有。
       改成细滚动条（6px），横向溢出有形可见的提示。 */
    scrollbar-width: thin;
    scrollbar-color: rgba(255, 255, 255, 0.18) transparent;
  }
  .ws-side::-webkit-scrollbar {
    height: 6px;
  }
  .ws-side::-webkit-scrollbar-thumb {
    background: rgba(255, 255, 255, 0.18);
    border-radius: 3px;
  }
  .side-group,
  .side-group + .side-group {
    display: flex;
    align-items: center;
    gap: 6px;
    margin-top: 0;
  }
  /* 「单步工具」组内部要能换行：分组与工具各自成行 */
  .side-group:last-child {
    flex: 1 0 100%;
    flex-wrap: wrap;
  }
  /* 分组标题在窄窗里不再被压成 10.5px 宽的竖排（那是原来没处理 h4 的后果）：
     它现在是可点的开关，做成药丸，整行可点、不会挤成一列字。 */
  .side-sub-toggle {
    width: auto;
    margin: 6px 0 0;
    padding: 0 9px;
    height: 26px;
    border-radius: var(--r-ui);
    background: var(--hover);
    box-shadow: inset 0 0 0 1px var(--c-rule);
  }
  .side-sub-items {
    display: flex;
    align-items: center;
    gap: 6px;
    margin: 6px 0 0;
    flex-wrap: wrap;
  }
  .side-h {
    display: none;
  }
  /* 「单步工具」那个总开关：不能塌成 4×16px（原来 h3 隐藏后只剩一个箭头）。
     给它一个药丸形态，标题也留着 —— 窄窗下它就是那 5 个分组药丸的上一个入口。 */
  .side-toggle {
    width: auto;
    height: 26px;
    padding: 0 9px;
    border-radius: var(--r-ui);
    background: var(--hover);
    box-shadow: inset 0 0 0 1px var(--c-rule);
  }
  .side-toggle .side-h {
    display: block;
    margin: 0;
  }
  .side-item {
    width: auto;
    height: 28px;
    padding: 0 10px 0 8px;
    white-space: nowrap;
    box-shadow: inset 0 0 0 1px var(--c-rule);
  }
  /* 横向条里下划线贴在药丸内侧读不出来（药丸有描边，底部空间只有 1px），
     改成整圈强调色描边 —— 这是 craft-floor 允许的"full border"形态，
     而不是被禁的"单侧边条"。 */
  .side-item.on::after {
    display: none;
  }
  .side-item.on {
    box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--c-accent) 50%, transparent);
  }
  .side-name {
    flex: 0 0 auto;
  }
  /* 收起态图标轨在窄窗里改横排：竖排一列 30px 图标会把整页压成一条缝，
     横排则与展开态的「横向工具条」是同一个形态，收起/展开不再跳变。 */
  .side-rail {
    flex-direction: row;
    flex-wrap: wrap;
    gap: 6px;
  }
  .side-collapse {
    margin: 0;
  }
  .rail-sep {
    display: none;
  }
  .main-sub {
    display: none;
  }
}
</style>

<style scoped>
/* ===== 四大组件侧栏统一视觉（放在末尾以压过本页早期左栏覆盖规则） ===== */
.ws-side {
  isolation: isolate;
  color: var(--color-text, var(--fg));
}
.ws-side > :not(.module-sidebar-veil) {
  position: relative;
  z-index: 1;
}
.ws-side .side-h,
.ws-side .side-sub-toggle,
.ws-side .side-sub-count,
.ws-side .side-tag,
.ws-side .side-arrow {
  color: var(--color-text-2, var(--fg-2));
}
.ws-side .side-item {
  color: var(--color-text-2, var(--fg-2));
}
.ws-side .side-item:hover,
.ws-side .side-sub-toggle:hover {
  color: var(--color-text, var(--fg));
}
.ws-side-head-wrap {
  flex: none;
  padding: 0 4px 14px;
  border-bottom: 1px solid var(--rule);
}
.ws-side-head-top {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  min-width: 0;
}
.ws-module-mark {
  display: grid;
  place-items: center;
  width: 40px;
  height: 40px;
  flex: none;
  border-radius: 13px;
  color: var(--color-link, var(--c-accent));
  background-color: color-mix(in srgb, var(--color-primary) 12%, transparent);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--color-primary) 16%, transparent);
}
.ws-module-copy {
  min-width: 0;
  flex: 1;
}
.ws-module-copy strong {
  display: block;
  font-size: 15px;
  line-height: 1.35;
  font-weight: 650;
  letter-spacing: -0.01em;
  color: var(--color-text, var(--fg));
}
.ws-module-copy small {
  display: block;
  margin-top: 5px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--color-text-2, var(--fg-2));
}
.ws-side-home {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  height: 32px;
  margin-top: 12px;
  padding: 0 9px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--color-text-2, var(--fg-2));
  font-size: 11.5px;
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background-color var(--dur-2) var(--ease-out);
}
.ws-side-home:hover {
  color: var(--fg);
  background-color: var(--hover);
}

@media (min-width: 901px) {
  .ws-side {
    display: flex;
    flex-direction: column;
    max-height: calc(100vh - 78px);
    box-sizing: border-box;
    padding: 16px 12px;
    border-radius: 18px;
    overflow-x: hidden;
    overflow-y: auto;
    scrollbar-width: thin;
    scrollbar-color: var(--ctrl-line) transparent;
  }
  .ws-side.nav-collapsed {
    padding: 16px 8px 12px;
    overflow-y: hidden;
  }
  .ws-side .side-collapse {
    display: grid;
    place-items: center;
    width: 34px;
    height: 34px;
    margin: -3px -3px 0 0;
    padding: 0;
    border: 0;
    border-radius: 9px;
    background: transparent;
    color: var(--fg-2);
  }
  .ws-side .side-collapse:hover {
    color: var(--fg);
    background-color: var(--hover);
    border-color: transparent;
  }
  .ws-side .side-group {
    flex: none;
  }
  .ws-side .side-group + .side-group {
    margin-top: 18px;
  }
  .ws-side .side-h {
    margin: 0 0 6px;
    padding: 0 8px;
    font-size: 10.5px;
    line-height: 1.4;
    letter-spacing: 0.08em;
    text-transform: none;
    color: var(--color-text-2, var(--fg-2));
  }
  .ws-side .side-item {
    position: relative;
    display: flex;
    align-items: center;
    gap: 10px;
    width: 100%;
    min-height: 40px;
    height: 40px;
    margin: 3px 0;
    padding: 0 10px;
    border: 1px solid transparent;
    border-radius: 11px;
    background: transparent;
    font-size: 12.5px;
    color: var(--color-text-2, var(--fg-2));
    box-shadow: none;
  }
  .ws-side .side-item:hover {
    color: var(--fg);
    background-color: var(--hover);
  }
  .ws-side .side-item.on {
    color: var(--color-link, var(--c-accent));
    font-weight: 650;
    background-color: color-mix(in srgb, var(--color-primary) 13%, transparent);
    border-color: color-mix(in srgb, var(--color-primary) 18%, transparent);
    box-shadow: none;
  }
  .ws-side .side-item.on::after {
    display: none;
  }
  .ws-side .side-ico {
    display: grid;
    place-items: center;
    width: 19px;
    height: 19px;
    flex: none;
  }
  .ws-side .side-name {
    flex: 1;
    min-width: 0;
  }
  .ws-side .side-toggle {
    width: 100%;
    height: 36px;
    margin: 0 0 4px;
    padding: 0 8px;
    border: 1px solid transparent;
    border-radius: 9px;
    background: transparent;
  }
  .ws-side .side-toggle:hover {
    background-color: var(--hover);
  }
  .ws-side .side-toggle .side-h {
    margin: 0;
    padding: 0;
    font-size: 11px;
  }
  .ws-side .side-toggle .side-chevron {
    position: static;
    margin-left: auto;
  }
  .ws-side .side-sub-toggle {
    width: calc(100% - 4px);
    height: 32px;
    margin: 4px 0 2px 4px;
    padding: 0 8px;
    border: 1px solid transparent;
    border-radius: 9px;
    font-size: 11.5px;
    letter-spacing: 0.02em;
    color: var(--fg-2);
  }
  .ws-side .side-sub-toggle:hover {
    background-color: var(--hover);
    color: var(--fg);
  }
  .ws-side .side-sub-count {
    margin-left: auto;
    padding: 2px 6px;
    border-radius: 999px;
    font-size: 10px;
    color: var(--fg-2);
    background-color: var(--hover);
  }
  .ws-side .side-sub-toggle .side-chevron {
    position: static;
    margin-left: 0;
  }
  .ws-side .side-sub-items .side-item {
    padding-left: 20px;
  }
  .ws-side .side-acts {
    margin: 4px 0 6px 8px;
  }
  .ws-side .side-act {
    width: 26px;
    height: 26px;
    border-radius: 8px;
  }
  .ws-side .side-rail {
    flex: 1;
    max-height: none;
    min-height: 0;
    margin: 6px -4px 0;
    padding: 4px 0;
    gap: 3px;
    overflow-y: auto;
  }
  .ws-side .rail-item {
    width: 44px;
    height: 44px;
    margin: 1px auto;
    border: 1px solid transparent;
    border-radius: 11px;
    background: transparent;
  }
  .ws-side .rail-item:hover {
    background-color: var(--hover);
  }
  .ws-side .rail-item.on {
    color: var(--color-link, var(--c-accent));
    background-color: color-mix(in srgb, var(--color-primary) 13%, transparent);
    border-color: color-mix(in srgb, var(--color-primary) 18%, transparent);
  }
  .ws-side .rail-item.on::after {
    display: none;
  }
  .ws-side.nav-collapsed .ws-side-head-wrap {
    padding: 0 0 10px;
  }
  .ws-side.nav-collapsed .ws-side-head-top {
    flex-direction: column;
    align-items: center;
    gap: 8px;
  }
  .ws-side.nav-collapsed .ws-module-mark {
    width: 38px;
    height: 38px;
  }
  .ws-side.nav-collapsed .ws-module-copy,
  .ws-side.nav-collapsed .ws-home-label {
    display: none;
  }
  .ws-side.nav-collapsed .side-collapse {
    margin: 0;
    width: 44px;
    height: 40px;
  }
  .ws-side.nav-collapsed .ws-side-home {
    justify-content: center;
    width: 44px;
    min-height: 44px;
    height: 44px;
    margin: 8px auto 0;
    padding: 0;
  }
}

@media (max-width: 900px) {
  /* 窄屏保留原有横向工具条，同时折叠键仍在第一格可点 */
  .ws-side-head-wrap,
  .ws-side-head-top {
    display: contents;
  }
  .ws-side .ws-module-mark,
  .ws-side .ws-module-copy,
  .ws-side-home {
    display: none;
  }
  .ws-side .side-collapse {
    flex: none;
    margin: 0;
  }
}

.ws-side .side-collapse {
  color: var(--color-text-2, var(--color-text));
}
.ws-side .side-collapse:hover {
  color: var(--color-text, var(--fg));
}
</style>
