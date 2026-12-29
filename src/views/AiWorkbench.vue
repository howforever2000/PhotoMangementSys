<script setup lang="ts">
/**
 * AI 修图工作台（独立视图 · FEAT-160 系列 / FEAT-177 重构 / FEAT-180 布局重排 / FEAT-197）
 * ===================================================================
 * 创意工坊（`/workshop`）左栏的「工作台」到达本页（FEAT-197 之前叫「批量套用」）。
 * 工坊保持原样；本页是一个**专门的修图工作空间**：导入一批 → 逐图状态 →
 * 前后对比 → 批量出片 → 导出并自动进「创意工坊」相册。
 *
 * ## 三条出片路线（FEAT-177 / FEAT-197）
 *   ① 配方：与 ①一键出片共用 `RecipePicker` 与同一个 recipe 作业（默认，懒人主路径）
 *   ② 模型理解：语言模型规划 + 文生图模型执行（按调用计费）。
 *      **只用云端模型**：原图 → 短边 1080 → 规划 → 执行 → 1K 出图 →（可选）上采样。
 *      可调「文生图步数」与「上采样」（默认不勾、默认 2×、4× 用 2× 跑两遍）。
 *   ③ 创意组合：原子组件串成链，本机与云端都能插、同一组件可重复、上限 10 步。
 * 三者只换「提交哪个作业、带什么参数」，导入/进度回填/前后对比/导出配册完全共用。
 *
 * ## 固定工作区（FEAT-180）
 * 页面不再整页滚动：顶栏/工具条之后，两栏吃满剩余高度。
 *   - 中栏 = 对比大图（占满剩余高度）+ 底部 LR 式胶片条；要一次看完就切「网格」；
 *   - 右栏可折叠成一条竖排窄轨，折叠后中栏吃掉整窗宽度；
 *   - 右栏面板自己滚，最后一段不会再被视口裁掉。
 * 排版口径参考经典修图软件（Lightroom / Capture One）：一条工具栏、一块
 * 右侧面板（段与段之间只用发丝线分隔，不是四张浮起来的卡片）、一条横贯整宽的
 * 底部导出条。
 * 为什么不再让对比框锁 16:9/420px：竖构图照片在 420px 高的框里只剩三百多像素宽，
 * 用户看不清修图细节（FEAT-180 的直接动因）。
 *
 * ## 单步微调（FEAT-180）
 * 配方每一步的参数面板默认**存在且折叠**，抽完样片自动展开一次。
 * 参数表由 `op_catalog.json` 驱动（`workbenchPlan.paramViews`），与后端
 * `TUNABLE_PARAMS` 逐键一致；改完只把差量 `paramsOverride` 交给 `/preview`
 * 与正式作业，不再手工维护第二份白名单。
 *
 * ## 为什么本页没有 `.panel` 类名
 * 全局 `src/assets/main.css` 的 `body.theme-dark .panel` 特异性 (0,2,1) 会压过本页
 * scoped 样式，把右栏卡片刷成藏青玻璃（页面底色是松夜绿）。本页统一用 `.wb-card`，
 * 容器面走一个 `--wb-surface`，见下方样式注释。
 *
 * 编排都在这里（CS1 入口层）：作业提交、进度回填、相册入库、费用预估；
 * 纯计算在 `utils/workbenchPlan.ts`、抽样在 `utils/samplePick.ts`、预览请求在
 * `composables/useWorkbenchPreview.ts`，对比框/胶片条/网格/微调各自一个组件。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { invoke } from "@tauri-apps/api/core";

import AppHeader from "../components/ui/AppHeader.vue";
import LocalModelHint from "../components/workshop/ai/LocalModelHint.vue";
import RawCodecCard from "../components/workshop/ai/RawCodecCard.vue";
import RecipePicker from "../components/workshop/ai/RecipePicker.vue";
import JobStepsPanel from "../components/workshop/ai/JobStepsPanel.vue";
import WorkbenchCompare from "../components/workshop/ai/WorkbenchCompare.vue";
import WorkbenchCollageDrop from "../components/workshop/ai/WorkbenchCollageDrop.vue";
import BokehFocusFrame from "../components/workshop/ai/BokehFocusFrame.vue";
import WorkbenchSteps from "../components/workshop/ai/WorkbenchSteps.vue";
import WorkbenchTune from "../components/workshop/ai/WorkbenchTune.vue";
import WorkbenchFilmstrip from "../components/workshop/ai/WorkbenchFilmstrip.vue";
import WorkbenchGrid from "../components/workshop/ai/WorkbenchGrid.vue";
import RailChevron from "../components/ui/RailChevron.vue";
import RailStub from "../components/ui/RailStub.vue";
import { pickPhotos, pickDirectory } from "../composables/useOpenDialog";
import { opById } from "../utils/toolCatalog";
import { defaultFrameDoc, parseFrameDoc } from "../utils/frameLayout";
import { buildCollageDoc, templateForCount } from "../utils/collageLayout";
import { collageDropGeometry, type CollageDropGeometry } from "../utils/collageDrop";
import { useWorkbenchStore, type WbEngine } from "../stores/workbench";
import { useWorkshopUiStore } from "../stores/workshopUi";
import { useAiStudioStore } from "../stores/aiStudio";
import { useAlbumStore } from "../stores/album";
import { useContentStore } from "../stores/content";
import { useNotify } from "../composables/useNotify";
import { useAiBilling } from "../composables/useAiBilling";
import { useWorkbenchPreview } from "../composables/useWorkbenchPreview";
import { DEPTH_OPS, DEPTH_PREVIEW_MAX_EDGE, isDepthEffect } from "../utils/previewSchedule";
import { DEPTH_MODEL_DOWNLOAD, downloadNamesOf } from "../utils/modelCatalog";
import { usePhotoSrcMap } from "../composables/usePhotoSrcMap";
import { useWorkbenchThumbs } from "../composables/useWorkbenchThumbs";
import { baseName } from "../utils/pathParts";
import { RAIL_WIDTHS } from "../utils/railLayout";
import {
  scopeText as scopeTextOf,
  scopeWord,
  targetCount as targetCountOf,
} from "../utils/workbenchScope";
import { dedupePhotoPaths, splitPhotoPaths } from "../utils/workshopHandoff";
import { qcHeadline, qcTone, summarizeQc, verdictLabel } from "../utils/workbenchQc";
import { pickSample } from "../utils/samplePick";
import {
  MODEL_STYLES,
  modelStyleLabel,
  switchStyleText,
  toggleStyle,
} from "../utils/modelStylePresets";
import type { RunPlan } from "../types/ai";
import type { WbThumbItem } from "../types/workbench";
import {
  chainHasCloud,
  chainPlan,
  chainSummary,
  chainableOps,
  canAddOp,
  isCloudOp,
  opLabel,
  planRunnable,
  recipeById,
  RECIPES,
  chainFromRecipe,
} from "../utils/workbenchPlan";
import type { WbChainStep } from "../utils/workbenchPlan";
import {
  originOfChain,
  originOfRecipe,
  originOfTool,
  type OriginInfo,
} from "../utils/modelOrigin";

const route = useRoute();
const router = useRouter();
const wb = useWorkbenchStore();
const ui = useWorkshopUiStore();
const ai = useAiStudioStore();
const albumStore = useAlbumStore();
const contentStore = useContentStore();
const notify = useNotify();
const billing = useAiBilling();
const preview = useWorkbenchPreview();

/* ---------------- 缩略图 ---------------- */
//   - srcMap      → 原图或导出产物，光影交互预览单独限制对照图长边；
//   - thumbSrcMap → **≤384px 缩略图**：胶片条（96×64）与网格（148px）用。
// 过去三者共用 srcMap，等于让 96px 的格子去解码 24MP 原图（一屏 10~18 次）。
const { srcMap, ensureSrc, prune } = usePhotoSrcMap();
const { srcMap: thumbSrcMap, ensure: ensureThumb, prune: pruneThumbs } = useWorkbenchThumbs();
const depthBefore = useWorkbenchThumbs(DEPTH_PREVIEW_MAX_EDGE);
const previewReady = ref(false);
const previewOn = ref(true);
const hasDepth = computed(() =>
  wb.engine === "chain" && wb.chain.some((s) => s.enabled && isDepthEffect(s.op)),
);
const neededPaths = computed(() => {
  const s = new Set<string>();
  for (const it of wb.items) {
    s.add(it.path);
    if (it.outputPath) s.add(it.outputPath);
  }
  return [...s];
});
/** 只有原图路径需要大图地址（产物路径只喂对比框用它自己的解析） */
const neededPhotoPaths = computed(() => wb.items.map((it) => it.path));
watch(
  neededPaths,
  (list) => {
    // 先剪掉已移出工作集的地址，再补齐新增的；条目数不会随「导入过多少张」单调增长
    prune(list);
    list.forEach((p) => void ensureSrc(p));
  },
  { immediate: true },
);
watch(
  neededPhotoPaths,
  (list) => {
    pruneThumbs(list);
    list.forEach((p) => ensureThumb(p));
  },
  { immediate: true },
);

/** 胶片条 / 网格共用的行数据（状态机仍在 store 里） */
const thumbs = computed<WbThumbItem[]>(() =>
  wb.items.map((it) => ({
    path: it.path,
    name: it.name,
    // 胶片条/网格用缩略图（≤384px），不是原图 —— 见 useWorkbenchThumbs 头注
    src: thumbSrcMap.value[it.path] ?? "",
    status: it.status,
    progress: it.progress,
    selected: wb.selected.includes(it.path),
    sample: wb.samplePaths.includes(it.path),
  })),
);

/* ---------------- 当前对比项 ---------------- */
const currentPath = ref<string>("");
/**
 * 只依赖「路径序列」：当前图被移出时改选第一张。
 * 不用 `deep:true` —— 进度回填每 700ms 改一次 items 内层字段，deep 会跟着整表遍历；
 * 也不能只看 `items.length` —— 先删后加同一批（长度不变）会漏掉。
 */
const itemPaths = computed(() => wb.items.map((i) => i.path));
watch(
  itemPaths,
  (list) => {
    if (!list.includes(currentPath.value)) {
      currentPath.value = list[0] ?? "";
    }
  },
  { immediate: true },
);
const current = computed(() => wb.items.find((i) => i.path === currentPath.value) ?? null);
// 光影模式只为当前比较图取一张 ≤1024px 的缓存图，等待时先用胶片条缩略图。
const depthBeforePath = computed(() =>
  previewReady.value && previewOn.value && hasDepth.value && wb.viewMode === "loupe" ? currentPath.value : "",
);
watch(depthBeforePath, (path) => {
  depthBefore.prune(path ? [path] : []);
  if (path) depthBefore.ensure(path);
});
const beforeSrc = computed(() => {
  if (!previewReady.value || !current.value) return "";
  const path = current.value.path;
  if (previewOn.value && hasDepth.value) {
    return depthBefore.srcMap.value[path] || thumbSrcMap.value[path] || "";
  }
  return srcMap.value[path] ?? "";
});

/** 对比框按当前照片真实宽高比排版（3:2 / 4:5 都不裁切） */
const aspect = ref(16 / 9);
let aspectSeq = 0;
watch(
  beforeSrc,
  (src) => {
    if (!src) return;
    // 只认最后一次：快速切图时旧的 onload 后到会覆盖新图的宽高比
    const mine = ++aspectSeq;
    const img = new Image();
    img.onload = () => {
      if (mine !== aspectSeq) return;
      if (img.naturalWidth && img.naturalHeight) aspect.value = img.naturalWidth / img.naturalHeight;
    };
    img.src = src;
  },
  { immediate: true },
);

/* ---------------- 出片质检（FEAT-173） ---------------- */
const job = computed(() => ai.jobOfTool(activeTool.value));
const qc = computed(() => summarizeQc(job.value?.meta?.verifications));
const qcText = computed(() => qcHeadline(qc.value));
const qcClass = computed(() => qcTone(qc.value));
const currentVerdict = computed(() => {
  const list = job.value?.meta?.verifications ?? [];
  const i = wb.items.findIndex((it) => it.path === currentPath.value);
  return i >= 0 ? list[i] : undefined;
});

/* ---------------- 即时预览（本机算子才开） ---------------- */
/**
 * 预览是否按**原图分辨率**算（默认关 = 长边 1280，速度与内存都友好）。
 * 为什么要这个开关：1280px 在缩略/适应窗口下够看，但用户想在对比框里放大看
 * 皮肤细节、发丝、噪点时，预览本身已经被缩到 1280 就永远看不出全量出片的真实效果。
 * 默认关是因为原图分辨率会按原图尺寸重算（24MP 一张预览几百毫秒到几秒、
 * 且解码后内存翻十倍），只该在用户明确要看细节时打开。
 */
const previewFullRes = ref(false);
/** 链条里需要的本地模型（缺了只在悬停提示，不阻断） */
const chainModelIds = computed(() => {
  const ids = new Set<string>();
  for (const s of wb.chain) {
    if (!s.enabled) continue;
    // 依赖由 catalog 的 requires.models 声明，这里不另抄一份映射（漏抄会静默不提示）
    const models = (opById(s.op)?.requires?.models ?? []) as unknown[];
    for (const m of models) {
      // det_10g 是扫描区共享件，不在工坊下载表里
      if (typeof m === "string" && m !== "det_10g") ids.add(m);
    }
  }
  return [...ids];
});
/**
 * 本链需要的本地模型里还没下载的（下载项 `done=false`）。
 * 判定与「本地模型管理」列表读同一份 `PYTHON_MODEL_DOWNLOAD` 映射，不写死某个模型名；
 * 列表未加载（`modelDownloads` 为空）时不当成缺失，避免刚进页就误报。
 */
const missingDownloads = computed(() => {
  const names = downloadNamesOf(chainModelIds.value);
  return names.filter((n) => contentStore.modelDownloads.find((m) => m.name === n)?.done === false);
});
const missingLabels = computed(() => {
  const list = contentStore.modelDownloads;
  return missingDownloads.value.map((n) => list.find((m) => m.name === n)?.label || n).join("、");
});
/** 本地模型面板（创意工坊公共下载列表）是否展开：缺模型时自动展开 */
const modelPanelOpen = ref(false);
watch(
  missingDownloads,
  (names) => {
    if (names.length) modelPanelOpen.value = true;
  },
  { immediate: true },
);
// 下载列表现由本页主动拉一次：面板未展开时 ModelDownloadRows 还没挂载，
// 没人触发 listModelDownloads 就会出现「明明缺模型却显示已就绪」的鸡生蛋。
watch(
  () => chainModelIds.value.length > 0,
  (needed) => {
    if (needed) void contentStore.listModelDownloads().catch(() => undefined);
  },
  { immediate: true },
);
const depthMissing = computed(() => hasDepth.value && missingDownloads.value.includes(DEPTH_MODEL_DOWNLOAD));
const depthPreviewFailed = computed(() =>
  hasDepth.value && !!(preview.error.value || preview.dropped.value.some(isDepthEffect)),
);

/**
 * 本次出片的参数载体（预览 / 样片 / 全量共用一处，避免三处各拼一份）：
 *   - 创意组合 → 显式 plan；
 *   - 配方且存在「不处理」→ 显式 plan（recipeId + 覆盖参数无法跳过步骤）；
 *   - 配方且没有不处理 → recipeId + 差量覆盖（保持原路径与后端白名单语义）。
 *
 * `steps` 是文生图采样步数：只有创意组合里出现云端步时才随配方通道下发
 * （纯本机链条无云端调用，传了也没人读）。
 */
type EditOptions =
  | { plan: RunPlan; steps?: number; photoTable?: string[] }
  | { recipeId: string; plan: RunPlan; photoTable?: string[] }
  | {
      recipeId: string;
      paramsOverride: Record<string, Record<string, number | string | boolean>>;
      steps?: number;
      photoTable?: string[];
    };

const editOptions = computed<EditOptions>(() => {
  if (wb.engine === "chain") {
    const plan = chainPlan(wb.chain);
    // 拼图素材表（FEAT-274）：链里有启用的「拼图」步才下发（托盘顺序 = 格子号）。
    // 只在这一条链路传：其余链路请求与缓存键逐字不变。
    const table = collageNeedsTable(wb.chain) ? photoTableForCollage() : undefined;
    // 纯本机链条不传步数：免得「选了步数」给人一种云端真的跑了的错觉
    return chainHasCloud(wb.chain)
      ? { plan, steps: wb.renderSteps, ...(table ? { photoTable: table } : {}) }
      : { plan, ...(table ? { photoTable: table } : {}) };
  }
  if (wb.tuneUsesPlan) return { recipeId: wb.recipeId, plan: wb.tunePlan };
  return { recipeId: wb.recipeId, paramsOverride: wb.tuneOverrides, steps: wb.renderSteps };
});

/** 链里是否有启用的拼图步（决定 photoTable 是否随请求下发） */
function collageNeedsTable(steps: WbChainStep[]): boolean {
  return steps.some((s) => s.enabled && s.op === "collage");
}

/**
 * 拼图素材表：顺序即格子号（srcIndex）。
 * **始终取当前工作集**（与底部胶片条同源），保证胶片条里每一张的下标与拼图表逐一对应、
 * 拖动落格时下标不漂移。以前优先用「工坊托盘」：托盘和胶片条是两套顺序，拖入时还会
 * 把新照片补进托盘改变表长，导致别的格子的 srcIndex 撞车串成别的照片（用户反馈
 * 「换成了其他照片、子格不对」）。托盘在工作台模式本就已载入工作集，用工作集即可。
 */
function photoTableForCollage(): string[] {
  return wb.items.map((i) => i.path);
}

const previewReq = computed(() => {
  const p = current.value?.path;
  if (!previewReady.value || !p || wb.engine === "ai" || !previewOn.value || depthMissing.value) return null;
  if (hasDepth.value && wb.viewMode !== "loupe") return null;
  const opts = editOptions.value;
  // 所有步都不处理 → 没有可执行计划，交给空态而不是让后端报「计划为空」
  if ("plan" in opts && !opts.plan.steps.length) return null;
  // 预览只跑本机算子，`steps`（文生图步数）在预览链路里没有消费者，不往请求里塞。
  // `maxEdge`：0 = 原图分辨率，undefined = 走默认长边 1280（见 useWorkbenchPreview）。
  // 两条分支都要带上，否则「配方 + 覆盖参数」分支打开开关后仍是 1280。
  const maxEdge = hasDepth.value ? DEPTH_PREVIEW_MAX_EDGE : previewFullRes.value ? 0 : undefined;
  // 拼图素材表随预览一并下发（仅拼图链）：预览与出片必须同一份口径（FEAT-274）
  const table = "plan" in opts && opts.photoTable ? opts.photoTable : undefined;
  if ("plan" in opts) return { path: p, plan: opts.plan, maxEdge, photoTable: table };
  return { path: p, recipeId: opts.recipeId, paramsOverride: opts.paramsOverride, maxEdge };
});

/** 产物图（批量跑出来的） */
const productSrc = computed(() =>
  current.value?.outputPath ? srcMap.value[current.value.outputPath] ?? "" : "",
);
/** 效果图：优先即时预览（反映当前参数），否则用批量产物 */
const afterSrc = computed(() => {
  if (previewOn.value && hasDepth.value) {
    return depthMissing.value || depthPreviewFailed.value ? "" : preview.src.value ?? "";
  }
  if (previewOn.value && preview.src.value) return preview.src.value;
  return productSrc.value;
});

const slider = ref(52);
/** 对比方式：分割线（默认）/ 左右并排 —— FEAT-274 用户要求「在现在基础上加」 */
const compareMode = ref<"split" | "side">("split");
/**
 * 链条里是否有「合成即成品」的步骤（拼图 collage / 加边框 frame，FEAT-275）。
 * 这类链没有可比的「原图侧」—— 效果就是一张合成好的成品，拿原图并排/分割对比没有意义，
 * 所以中栏强制「呈效」：整幅显示成品，不留原图那条参照。
 */
const composeChain = computed(
  () =>
    wb.engine === "chain" &&
    wb.chain.some((s) => s.enabled && (s.op === "frame" || s.op === "collage")),
);
/** 中栏实际使用的呈现方式：合成链强制 effect，其余按用户选的 split / side */
const viewerMode = computed<"split" | "side" | "effect">(() =>
  composeChain.value ? "effect" : compareMode.value,
);
/** 对比框当前缩放倍率（1 = 适应窗口）；只用于说明文案，缩放状态在组件内 */
const viewerZoom = ref(1);

/* ---------------- 工作台拼图：拖动胶片条照片替换某一格（FEAT-276） ---------------- */
/** 链条里第一个启用的拼图步（拖拽只对拼图有意义） */
const collageStep = computed<WbChainStep | null>(
  () => wb.chain.find((s) => s.enabled && s.op === "collage") ?? null,
);
/** 只在「链条含拼图 + 呈效看片」时显示格子投放层，其余链路一概不受影响。
 *  支持两种情况：纯拼图链；以及「拼图 + 外面再套加边框」——后者成品是边框画布、
 *  拼图缩在边框的图片窗口里，需要把拼图格子换算进边框画布坐标（见 collageDropLayout）。 */
const collageDropActive = computed(
  () => wb.engine === "chain" && !!collageStep.value && composeChain.value && wb.viewMode === "loupe",
);
/**
 * 投放层几何：把拼图的每个格子换算成**成品画布**（若是「加边框套拼图」，成品画布是
 * 边框画布）的归一化矩形与整幅宽高比；`WorkbenchCollageDrop` 据此叠加在成品图上。
 *
 * 三种情形：
 *  1. 纯拼图：格子 = 拼图版式元素，aspect = 拼图宽高比。
 *  2. 边框套拼图：成品画布 ratio = 边框版式（`photo` 时跟随拼图）；拼图整幅按 `fit`
 *     （cover/contain）放进边框的图片窗口，再把每个拼图格子叠算进画布坐标。
 */
const collageDropLayout = computed<CollageDropGeometry | null>(() => {
  const step = collageStep.value;
  if (!step) return null;
  const cRaw = typeof step.params.layout === "string" ? step.params.layout : "";
  const cdoc = parseFrameDoc(cRaw) ?? buildCollageDoc(templateForCount(4));
  // 外层若还有启用的「加边框」步 → 成品是边框画布，格子要换算进边框坐标
  const frameStep = wb.chain.find((s) => s.enabled && s.op === "frame") ?? null;
  const fRaw = frameStep && typeof frameStep.params.layout === "string" ? frameStep.params.layout : "";
  const fdoc = frameStep ? parseFrameDoc(fRaw) ?? defaultFrameDoc() : null;
  return collageDropGeometry(cdoc, fdoc, aspect.value > 0 ? aspect.value : 1.5);
});

/* ---------------- 景深虚化：画面上的绿色对焦框（取代「对焦距离」滑条） ---------------- */
/** 链条里第一个启用的景深虚化步（多次插入时只服务第一步，不随机改到别的步） */
const bokehStep = computed<WbChainStep | null>(
  () => wb.chain.find((s) => s.enabled && s.op === "depth_bokeh") ?? null,
);
/**
 * 对焦框只在「看照片本身」时出现：链条模式、单张对比、有当前照片，且
 * 不是合成链（加边框 / 拼图）—— 那时中栏是成品画布，框的坐标对不上照片。
 *
 * 分割线与并排两种对比方式都显示：
 *   - 分割线：一个交互框（左右是同一张照片的同一坐标）；
 *   - 并排：交互框只放在右栏（效果图）上 —— BUG-2026-1222-006 用户口径：
 *     原图就是原图，不该出现对焦框；框是「选哪里清晰」的操作件，只属于效果图。
 */
const bokehFrameActive = computed(
  () =>
    wb.engine === "chain" &&
    !!bokehStep.value &&
    wb.viewMode === "loupe" &&
    !composeChain.value &&
    (viewerMode.value === "split" || viewerMode.value === "side") &&
    previewReady.value &&
    !!currentPath.value,
);
/** 对焦框绑定的步骤参数（0 = 最近、100 = 最远；与 `depth_effects.bokeh` 同口径） */
const bokehFocus = computed(() => {
  const f = Number(bokehStep.value?.params.focus ?? 30);
  return Number.isFinite(f) ? f : 30;
});
/** 对焦框换算出的对焦距离写回该步参数 → 既有的防抖即时预览链路自动重算 */
function onBokehFocus(value: number): void {
  const step = bokehStep.value;
  if (!step) return;
  wb.setChainParam(step.uid, "focus", value);
}

/**
 * 并排模式的两栏定位：`.wbc-side` 是 flex 左右各半、中间 2px 缝。
 * 对焦框铺满整个 overlay，再用 left/宽度框住右栏（效果图侧）；
 * 左栏原图不放框（BUG-2026-1222-006）。框内部的 contain 坐标换算不用改。
 */
const sideHalf = "calc(50% - 1px)";
const sideFocusStyle = computed<Record<string, string>>(() => ({
  left: viewerMode.value === "side" ? "calc(50% + 1px)" : "",
  width: viewerMode.value === "side" ? sideHalf : "",
  overflow: "hidden",
}));

/**
 * 落格：把胶片条拖来的照片替换到拼图的某一格。
 *
 * 只改**这一格**元素的 `srcIndex`，其它格与模板原样保留；`srcIndex` 指向
 * 「拼图素材表」（与预览/出片同一口径：托盘优先、空则当前工作集）。照片不在
 * 托盘里时按用户选择自动补进托盘。写回拼图步 layout → 触发即时预览重算。
 */
function onCollageCellDrop(payload: { cellIndex: number; path: string; trayIndex: number | null }): void {
  const step = collageStep.value;
  if (!step) return;
  const raw = typeof step.params.layout === "string" ? step.params.layout : "";
  const doc = parseFrameDoc(raw) ?? buildCollageDoc(templateForCount(4));
  const target = doc.elements[payload.cellIndex];
  if (!target || target.type !== "photo") return;

  // 解析照片路径：胶片条给路径；托盘下标兜底映射到 ui.tray
  const path = payload.path || (payload.trayIndex != null ? ui.tray[payload.trayIndex] ?? "" : "");
  if (!path) return;

  // 素材表 = 当前工作集（与胶片条同源），胶片条照片必在其中；找不到就不动（不再改托盘，
  // 避免改表长导致其它格的 srcIndex 串图）。
  const idx = photoTableForCollage().indexOf(path);
  if (idx < 0) return;

  target.srcIndex = idx;
  wb.syncOpParams("collage", { layout: JSON.stringify(doc) });
  // 拖完要能立刻看到这一格的变化：即时预览没开就先打开（本机免费）
  if (!previewOn.value) previewOn.value = true;
}

/* ---------------- 入口：带入照片 ---------------- */
/**
 * 进入工作台时的照片来源，按优先级合并（全部去重保序）：
 *   1. `?photos=a|b|c` / 旧键 `?photo=`：从相册/灯箱/多选条带进来的；
 *   2. 工坊素材托盘：**工作台模式默认载入**（FEAT-197）。只在本次工作集为空时载入，
 *      否则「离开再回来」会把已经调过参数的批次和托盘混在一起。
 *
 * 还接受 `?engine=chain&op=<算子id>`（单步工具「在创意组合中打开」的落地协议）：
 * 切到创意组合并把链重置为只含该算子。op 必须在可入链清单里，且不覆盖用户
 * 已经在跑的作业（busy 时只带照片、不动方案）。
 */
onMounted(async () => {
  /* 开启滑条记忆的持久化接线（强度 / 步数靠 store 内部 watch，必须在页面里启一次）。
     放在最前面：后面的跳转分支可能直接 return，不能因此漏装。 */
  wb.bootMemory();
  const q = route.query;
  const one = typeof q.photo === "string" ? q.photo : "";
  const incoming = dedupePhotoPaths([one, ...splitPhotoPaths(q.photos)]);
  if (incoming.length) wb.addPaths(incoming);

  if (!wb.items.length && ui.tray.length) {
    wb.addPaths(dedupePhotoPaths(ui.tray));
    notify.info("已载入工坊素材", `${ui.tray.length} 张照片进入工作集`);
  }

  // 交接只能取一次：先取出来再判条件。如果等到「engine=chain 且不 busy」才取，
  // 作业跑着时进页会把一份旧版式留在 store 里（下次进工作台莫名多盖一个）。
  const handoff = ui.takeChainHandoff();
  const depthClick = performance.getEntriesByName("workshop-depth-open", "mark")[0];
  performance.clearMarks("workshop-depth-open");

  // 落地协议：engine=chain + 可选 op（合法性这里校验，拼装在 workshopHandoff）
  if (q.engine === "chain" && !wb.busy) {
    const op = typeof q.op === "string" ? q.op : "";
    const valid = !!op && chainableOps().some((o) => o.id === op);
    if (valid && handoff && handoff.op === op && handoff.merge) {
      // 回程：只更新链条里那一步（从步骤卡进加边框改版式的情形）
      wb.engine = "chain";
      wb.upsertChainOp(op, handoff.params);
      notify.info("已更新创意组合", `「${opLabel(op)}」已同步为当前设置`);
    } else if (valid) {
      // 导入：干净起步 —— 只含这一步（用户口径：不要出现上一次的小工具组合），
      // 但带上刚在面板里调好的参数（**设置**要记住）。
      wb.engine = "chain";
      wb.resetChainToOp(op, handoff && handoff.op === op ? handoff.params : {});
      if (isDepthEffect(op)) {
        if (incoming.length) currentPath.value = incoming[0];
        wb.setViewMode("loupe");
        if (wb.rightHidden) wb.expandRail("right");
        if (wb.total) firstDepthClick = depthClick?.startTime;
      }
      notify.info("已进入创意组合", `步骤链只有「${opLabel(op)}」，可继续添加组件`);
    } else if (!op) {
      wb.engine = "chain";
    }
  }

  // 工作台里的「带版式」步（加边框 / 拼图，FEAT-274）始终跟随画布上的当前版式：
  // 用户在画布上改完直接回来（没走页头按钮）时，步骤里那份快照会是旧的 ——
  // 表现就是「工作台参数不对，回到面板又对了」。这里只同步已存在的那一步，
  // 不凭空新增步骤，且按 draft 来源工具写回对应算子（加边框/拼图各回各的步）。
  syncFrameFromDraft();
  // 上一次工作台方案可能还在 store 中。等路由交接完成再允许首帧，避免旧任务占住单飞队列。
  previewReady.value = true;
  watch(
    () => ui.frameDraft,
    () => syncFrameFromDraft(),
  );

  // 来源标注（FEAT-199）要读已绑定的供应商地址；读失败静默（标注只是提示）
  void ai.loadSettings().catch(() => undefined);
});

async function addPhotos() {
  wb.addPaths(await pickPhotos());
}

/** 把画布上的当前版式同步给链条里对应的版式步（加边框/拼图各回各的，没有那一步就什么都不做） */
function syncFrameFromDraft(): void {
  const json = ui.frameDraft;
  if (!json) return;
  const op = ui.frameDraftTool;
  if (!wb.chain.some((s) => s.op === op)) return;
  wb.syncOpParams(op, { layout: json });
}

/**
 * 「加边框 / 拼图」步里改版式：回工坊的对应画布（FEAT-274 按 op 分流）。
 *
 * 先把当前工作集当作托盘带过去 — 版式是在具体照片上看的，空托盘会使画布只能
 * 显示占位块；改完点页头的「在创意组合中打开」就会带着版式回到本页，
 * 由 `upsertChainOp` **只更新那一步**，不重置已经搭好的其它步。
 * 拼图步回程顺带把拼图素材表对齐到托盘（素材表本来就是托盘顺序）。
 */
function openLayoutTool(op: string): void {
  const list = wb.items.map((i) => i.path);
  if (list.length) ui.tray = [...new Set([...ui.tray, ...list])];
  // 标记「本次是去改链条里那一步的版式」：回程只更新那一步，不重置链条
  ui.setFrameEdit(true);
  router.push({ path: "/workshop", query: { tool: op === "collage" ? "collage" : "frame" } });
}

/** 导入文件夹：借扫描命令拿到目录内全部图片路径（递归） */
async function importFolder() {
  const dir = await pickDirectory("选择要导入的文件夹");
  if (!dir) return;
  try {
    const rows = await invoke<{ path: string }[]>("scan_album_photos", { path: dir });
    wb.addPaths(rows.map((r) => r.path).filter(Boolean));
  } catch (e) {
    notify.error("导入失败", String(e));
  }
}

function loadFromWorkshop() {
  if (!ui.tray.length) {
    notify.info("工坊素材是空的", "先到创意工坊里添加照片，再回这里载入");
    return;
  }
  const before = wb.total;
  wb.addPaths(dedupePhotoPaths(ui.tray));
  const added = wb.total - before;
  notify.info(
    added ? `已载入 ${added} 张` : "没有新照片",
    added ? "已在工作集里的不会重复加入" : "工坊素材都已经在工作集里了",
  );
}

async function pickOutputDir() {
  const dir = await pickDirectory("选择输出目录");
  if (dir) wb.outputDir = dir;
}

/* ---------------- 删除 ---------------- */
function removeOne(path: string) {
  wb.removePath(path);
}
function removeSelected() {
  if (!wb.selectedCount) {
    notify.info("先勾选照片", "勾选后再点「删除所选」");
    return;
  }
  const n = wb.selectedCount;
  wb.removePaths([...wb.selected]);
  notify.info(`已移出 ${n} 张`, "只移出工作集，原图不动");
}

/* ---------------- 花费预估 ---------------- */
const visionPrice = computed(() => billing.modelPrice("vision"));
const editPrice = computed(() => billing.modelPrice("edit"));
const upscalePrice = computed(() => billing.modelPrice("upscale"));
/**
 * 本次要处理多少张。
 *
 * 有勾选 = 勾选的那些；没勾选 = 全量（`wb.targets` 的回退规则）。
 * 两种情况**说法必须不同**：不勾选时按钮要说「全部 N 张」，
 * 否则用户看到「批量套用到 12 张」会以为只处理了勾选的那 12 张 ——
 * 而实际是全量 12 张里一张没勾。
 */
const targetCount = computed(() => targetCountOf(wb.items, wb.selected));
/** 按钮文案里的张数说法：「已选 N 张」还是「全部 N 张」 */
const targetWord = computed(() => scopeWord(wb.selectedCount));

/**
 * 每张预计调用次数（**必须与后端真实调用一致**，否则用户在确认框里看到的是假价）：
 *   - 模型理解：规划 1 次理解；规划出的云端步各 1 次编辑（步数在跑之前未知，
 *     所以按「最少 1 次」估下限，并在文案里标明「按实际步数」）；上采样 N 遍超分；
 *     反思再 +1 次理解。
 *   - 配方 / 创意组合：按计划里云端步的数量算（本机步 0 元）。
 */
function expectedCalls(): { v: number; e: number; u: number } {
  if (wb.engine === "ai") {
    const ups = wb.upsample ? (wb.upsampleScale === 4 ? 2 : 1) : 0;
    return { v: 1 + (wb.reflect ? 1 : 0), e: 1, u: ups };
  }
  const plan = "plan" in editOptions.value ? editOptions.value.plan : null;
  let e = 0;
  let u = 0;
  for (const st of plan?.steps ?? []) {
    if (!isCloudOp(st.op)) continue;
    if (st.op === "upscale") u += 1;
    else e += 1;
  }
  return { v: 0, e, u };
}

/** 当前方案的完整说法。配方路线要说清是**哪一个**配方（自然/通透/胶片/人像）——
    原来只写「配方 · 一键出片」，那是工具名不是方案名，用户看不出这批会用哪套参数。 */
const currentPlanLabel = computed(() => {
  if (wb.engine === "recipe") {
    const r = recipeById(wb.recipeId);
    return r ? `配方 · ${r.label}` : "配方";
  }
  if (wb.engine === "ai") return "模型理解";
  return chainOpsLabel.value;
});

const estimateText = computed(() => {
  const n = targetCount.value;
  // 未配置模型（FEAT-199）：比「多少钱」更该先说「现在还跑不起来」
  if (engineOrigin.value.origin === "unconfigured") return `⚠ ${engineOrigin.value.detail}`;
  // 整条路线都不出本机（纯算法 / 自带模型 / 回环地址的本地 API）→ 直接说免费，
  // 不摆价格栏；只有「API 模型 · 云端」那一档才走下面的金额计算
  if (!engineOrigin.value.leavesDevice) {
    return `免费（${engineOrigin.value.detail}）`;
  }
  if (wb.engine === "chain" && !chainHasCloud(wb.chain))
    return "免费（整条链都是本机算子，不调用外部模型）";
  const { v, e, u } = expectedCalls();
  if (wb.engine === "recipe" && !e && !u) return "免费（本机算子，不调用外部模型）";
  if (visionPrice.value <= 0 && editPrice.value <= 0 && upscalePrice.value <= 0)
    return "未配置模型单价，无法预估（在创意工坊 › 模型设置 › 计费里填写）";
  const total = (v * visionPrice.value + e * editPrice.value + u * upscalePrice.value) * n;
  const parts = [
    v ? `理解 ${v}` : "",
    wb.engine === "ai" ? `编辑 ≥${e}` : e ? `编辑 ${e}` : "",
    u ? `超分 ${u}` : "",
  ].filter(Boolean);
  /* 「≈」是承诺，「至少」是事实 —— 这里的数字是**下界**：
     模型理解路线的规划步数在跑之前未知（expectedCalls 的 e 恒取 1），
     实际编辑次数可能高出好几倍。用「≈」会让人以为这就是最终价。
     所以正文说「至少」，把上界由什么决定写清楚。 */
  if (wb.engine === "ai") {
    return `至少 ${billing.formatMoney(total)}（${n} 张 × [${parts.join(" + ")}]；编辑步数按实际规划结果，可多可少）`;
  }
  return `约 ${billing.formatMoney(total)}（${n} 张 × [${parts.join(" + ")}]）`;
});

/* ---------------- 样片两阶段 ---------------- */
const SAMPLE_COUNT = 5;
const sampleJob = computed(() => ai.jobOfTool("recipe"));

/** 单步微调面板展开状态：默认折叠，抽完样片自动展开一次（FEAT-180） */
const tuneOpen = ref(false);

/** 右栏 ② 卡头的小标：改了/跳过了几个参数（FEAT-182） */
const tuneSummary = computed(() =>
  [
    wb.tuneChangedCount ? `已改 ${wb.tuneChangedCount} 处` : "",
    wb.tuneSkippedCount ? `跳过 ${wb.tuneSkippedCount} 项` : "",
  ]
    .filter(Boolean)
    .join(" · "),
);

/** 配方步骤就是微调对象：参数来自 recipes.json + catalog 默认值，换配方才重建基线 */
watch(
  () => wb.recipeId,
  (id) => {
    wb.ensureTune(id, chainFromRecipe(id));
    if (wb.samplePhase !== "idle") wb.endSample();
  },
  { immediate: true },
);

/**
 * 离开工作台时把还在防抖窗口里的改动补落一次。
 *
 * store 里的滑条记忆是 300ms 防抖写的；`<router-view/>` 没有 keep-alive，页面卸载后
 * 计时器会被丢掉，「拖完滑条立刻走」正好丢掉最后一次改动。记忆的读写逻辑仍在 store
 * （这里只负责告知生命周期），两个纯展示面板不受影响。
 */
onBeforeUnmount(() => wb.flushMemory());

const currentVerdictOf = (p: string) => {
  const list = sampleJob.value?.meta?.verifications ?? [];
  const i = wb.samplePaths.indexOf(p);
  return i >= 0 ? list[i] : undefined;
};
const sampleVerdictLabel = (p: string) => {
  const v = currentVerdictOf(p);
  return v ? verdictLabel(v) : "";
};
const outputSrcOf = (path: string): string => {
  const it = wb.items.find((i) => i.path === path);
  return it?.outputPath ? srcMap.value[it.outputPath] ?? "" : "";
};

/** 样片作业产物回填 → 进入微调，并把微调面板推到眼前 */
watch(
  () => {
    const j = sampleJob.value;
    return wb.samplePhase === "sampling" && j ? `${j.status}|${j.outputs.length}` : "";
  },
  () => {
    const j = sampleJob.value;
    if (!j || wb.samplePhase !== "sampling") return;
    if (j.status === "done") {
      j.outputs.forEach((out, i) => {
        const p = wb.samplePaths[i];
        if (p && out) wb.patch(p, { status: "done", progress: 100, outputPath: out });
      });
      wb.beginTuning();
      tuneOpen.value = true;
    } else if (j.status === "failed" || j.status === "cancelled") {
      notify.error("样片失败", j.error || "已取消");
      wb.endSample();
    }
  },
);

/** 自动抽 5 张（等距，不是取前 5 张）→ 跑样片 */
async function runSampleAuto() {
  if (busy.value) return;
  if (!guardReady()) return;
  const paths = pickSample(wb.items.map((i) => i.path), SAMPLE_COUNT);
  if (!paths.length) {
    notify.warning("还没有照片", "先导入一批照片");
    return;
  }
  await submitSample(paths, true);
}

/** 自选样片：进入中栏点选模式（张数不限） */
function startPicking() {
  if (busy.value) return;
  if (!wb.total) {
    notify.warning("还没有照片", "先导入一批照片");
    return;
  }
  wb.startPicking();
  wb.setViewMode("grid");
}

async function startPickedSample() {
  if (!wb.samplePaths.length) {
    notify.warning("还没选样片", "在中栏点缩略图勾选，想选几张都行");
    return;
  }
  if (guardReady()) await submitSample([...wb.samplePaths], false);
}

function guardReady(): boolean {
  if (depthMissing.value) {
    notify.warning("请先下载深度模型", "在步骤下方的「本地模型管理」下载，完成后会自动刷新预览。");
    return false;
  }
  if (!wb.total) {
    notify.warning("还没有照片", "先导入一批照片");
    return false;
  }
  if (!wb.outputDir) {
    notify.warning("还没有输出目录", "先在底部「出片」条里选择结果要放在哪个文件夹");
    return false;
  }
  if (wb.engine === "chain" && !planRunnable(wb.chain)) {
    notify.warning("步骤链是空的", "至少启用一步，或在 ② 里从配方起步");
    return false;
  }
  if (wb.engine === "recipe" && !wb.tuneRunnable) {
    notify.warning(
      "所有步骤都设成了不处理",
      "至少保留一个参数参与出片；再点一次「不处理」即可恢复",
    );
    return false;
  }
  return true;
}

async function submitSample(paths: string[], auto: boolean) {
  wb.runningBatch = paths;
  for (const p of paths) wb.patch(p, { status: "queued", progress: 0, error: undefined });
  wb.startSample(paths, auto);
  // 样片跑起来就回单张对比：选片是上一动作，接下来要看的是效果
  wb.setViewMode("loupe");
  try {
    await ai.run({
      tool: "recipe",
      paths,
      prompt: "",
      outputDir: wb.outputDir,
      options: editOptions.value,
    });
  } catch (e) {
    for (const p of paths) wb.patch(p, { status: "failed", error: String(e) });
    wb.runningBatch = [];
    wb.endSample();
    notify.error("样片提交失败", String(e));
  }
}

/** 应用到全部：带当前参数跑全量 */
async function applyTuned() {
  if (busy.value) return;
  const ok = await applyBatch();
  if (ok) wb.endSample();
}

function discardSample() {
  wb.endSample();
  notify.info("已回到主路径", "样片产物保留在输出目录，可直接使用");
}

/* ---------------- 步骤链 ---------------- */
const chainOpsLabel = computed(() => chainSummary(wb.chain));

function loadRecipeIntoChain(id: string) {
  wb.loadChainFromRecipe(id);
  notify.info(`已载入「${recipeById(id)?.label}」`, `${chainFromRecipe(id).length} 步，可继续增减`);
}

function addStep(op: string) {
  if (isDepthEffect(op)) {
    wb.setViewMode("loupe");
    previewOn.value = true;
  }
  wb.addChainOp(op);
}

/**
 * 选中一款影调风格（FEAT-198）：把它的中文原文接在用户描述后面，界面可见可编辑。
 * 再点同一款 = 取消（摘回那段原文；用户已手改过则原样保留，不擅自删他的字）。
 */
function pickStyle(id: string): void {
  if (busy.value) return;
  const next = toggleStyle(wb.styleId, id);
  if (next === wb.styleId) return;
  wb.prompt = switchStyleText(wb.prompt, wb.styleId, next);
  wb.styleId = next;
}

/* ---------------- 批量出片 ---------------- */
const activeTool = computed(() => (wb.engine === "ai" ? "smart_edit" : "recipe"));
const busy = computed(
  () =>
    wb.busy ||
    (!!job.value && (job.value.status === "queued" || job.value.status === "running")),
);

async function applyBatch(): Promise<boolean> {
  if (busy.value) return false;
  const target = wb.targets;
  if (!target.length) {
    notify.warning("还没有照片", "先导入一批照片再出片");
    return false;
  }
  if (!guardReady()) return false;

  const paths = target.map((i) => i.path);
  const what =
    wb.engine === "recipe" ? "一键出片" : wb.engine === "ai" ? "智能修图" : "创意组合";
  /* 确认框要把「范围」说清楚：没勾选时是**全量**，不是「处理了一部分」。
     这是花钱的动作，范围含糊不得。 */
  const scope = scopeTextOf(wb.selectedCount, paths.length);
  const ok = await notify.confirm(
    `批量${what} ${paths.length} 张？`,
    `${scope}；${estimateText.value}；产物写到 ${wb.outputDir}，原图不动。`,
    { confirmText: "开始处理", type: "primary" },
  );
  if (!ok) return false;  wb.runningBatch = paths;
  for (const p of paths) wb.patch(p, { status: "queued", progress: 0, error: undefined });
  try {
    await ai.run(
      wb.engine === "ai"
        ? {
            tool: "smart_edit",
            paths,
            prompt: wb.prompt,
            outputDir: wb.outputDir,
            options: {
              reflect: wb.reflect,
              rounds: 1,
              steps: wb.renderSteps,
              upsample: wb.upsample,
              upsampleScale: wb.upsampleScale,
              styleId: wb.styleId,
              strength: wb.strength / 100,
            },
          }
        : {
            tool: "recipe",
            paths,
            prompt: "",
            outputDir: wb.outputDir,
            options: editOptions.value,
          },
    );
  } catch (e) {
    for (const p of paths) wb.patch(p, { status: "failed", error: String(e) });
    wb.runningBatch = [];
    notify.error("提交失败", String(e));
    return false;
  }
  return true;
}

// 从触发预览算到效果图解码后的下一次绘制机会，包含排队、防抖和图像传输。
// 计时对象与图片地址双重校验，旧图的 load 或切换对比方式都不能覆盖新一轮计时。
let firstDepthClick: number | undefined;
let depthTiming: { start: number; previous: string | null } | null = null;
const depthElapsed = ref<number | null>(null);
async function onEffectLoad(image: HTMLImageElement) {
  const timing = depthTiming;
  const src = image.currentSrc;
  if (!timing || src !== preview.src.value || src === timing.previous) return;
  try {
    await image.decode();
  } catch {
    return;
  }
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (timing !== depthTiming || src !== preview.src.value || !image.isConnected) return;
    depthElapsed.value = Math.round(performance.now() - timing.start);
    depthTiming = null;
  }));
}

/* 预览触发：参数/方案/当前图任一变化就重算（防抖在 composable 里）。
   `previewReq` 已经把「步骤链 / 配方 / 引擎 / 当前图 / 预览开关」全部读进依赖，
   不再额外拼 `JSON.stringify(wb.chain)` 当 watch 源（每次改参数都做一次全链序列化）。
   放在这里而不是文件靠前位置 —— 这里所有被依赖的 computed 都已定义。 */
watch(
  previewReq,
  (req, previous) => {
    depthElapsed.value = null;
    depthTiming = req && hasDepth.value
      ? { start: firstDepthClick ?? performance.now(), previous: preview.src.value }
      : null;
    firstDepthClick = undefined;
    if (!req) {
      preview.reset();
      return;
    }
    const enteringDepth = hasDepth.value && !previous?.plan?.steps.some((s) => isDepthEffect(s.op));
    if (enteringDepth || (previous && previous.path !== req.path)) {
      // 首次加入光影效果或切图直接发请求，丢弃上一张或之前原图分辨率的预览。
      preview.reset();
      void preview.run(req);
    } else {
      preview.schedule(req);
    }
  },
  { immediate: true },
);

function onCancel() {
  const id = ai.activeJobId(activeTool.value);
  if (id) void ai.cancel(id);
}

/* 作业状态 → 回填每张图状态 */
watch(
  () => {
    const j = job.value;
    return j ? `${j.status}|${j.progress}|${j.outputs.length}` : "";
  },
  () => {
    const j = job.value;
    const batch = wb.runningBatch;
    if (!j || !batch.length) return;
    if (j.status === "queued" || j.status === "running") {
      for (const p of batch) wb.patch(p, { status: "running", progress: j.progress });
    } else if (j.status === "done") {
      batch.forEach((p, i) => {
        const out = j.outputs[i];
        wb.patch(p, { status: "done", progress: 100, outputPath: out ?? undefined });
      });
      void afterBatchDone(j.outputs.length || batch.length);
    } else if (j.status === "failed" || j.status === "cancelled") {
      for (const p of batch) wb.patch(p, { status: "failed", error: j.error || "已取消" });
      wb.runningBatch = [];
    }
  },
);

/** 批量完成后：提示 + 自动导入「创意工坊」相册（目录就是 outputDir） */
async function afterBatchDone(count: number) {
  wb.runningBatch = [];
  notify.success("修图完成", `已处理 ${count} 张，产物在 ${wb.outputDir}`);
  if (!wb.autoImport || !wb.outputDir) return;
  try {
    const albumId = await ensureAlbum();
    try {
      await contentStore.scanAlbumContent(albumId);
    } catch {
      /* 入库失败降级：文件已在输出目录，打开相册可再扫 */
    }
    await albumStore.fetchAlbums();
    notify.success("已自动导入『创意工坊』相册", "打开相册即可看到本次成品");
  } catch (e) {
    notify.warning("产物已写入目录，但相册入库失败", String(e));
  }
}

/** 确保「创意工坊」相册存在并指向 outputDir */
async function ensureAlbum(): Promise<number> {
  const norm = (p: string) => p.replace(/[\\/]+$/, "").replace(/\\/g, "/").toLowerCase();
  const albums = await albumStore.fetchAlbums();
  const hit = albums.find((a) => norm(a.path) === norm(wb.outputDir));
  if (hit) return hit.id;
  const created = await albumStore.createAlbum({
    name: "创意工坊",
    path: wb.outputDir,
    description: "AI 修图工作台产物自动导入",
  });
  return created.id;
}

/* ---------------- 顶部步骤条（本轮工作台改版） ---------------- */
/**
 * 四步不是向导 —— 页面仍是自由工作区 —— 而是「流程在哪一段」的状态摘要 + 快捷跳转。
 * 状态全部由现有 store 派生（引擎 / 微调 / 效果图 / 完成数），不新增任何后端接口。
 *
 * 对应参考稿的 ①选组合 ②调参数 ③预览效果 ④导出设置；这里改用本项目语汇：
 * 选组合 / 调参数 / 看效果 / 出片。第一个未完成的步高亮为「进行中」。
 */
const stepCard1 = ref<HTMLElement | null>(null);
const stepCard2 = ref<HTMLElement | null>(null);
const exportBar = ref<HTMLElement | null>(null);

type StepState = "done" | "current" | "todo";
interface WbStep {
  key: "combo" | "tune" | "preview" | "export";
  label: string;
  state: StepState;
  detail: string;
}

const wbSteps = computed<WbStep[]>(() => {
  const tuneDone: StepState =
    wb.engine === "ai"
      ? wb.prompt.trim() || wb.styleId
        ? "done"
        : "todo"
      : "done"; // 配方有基线参数即可出片；链条建链即至少一步
  const tuneDetail =
    wb.engine === "recipe"
      ? tuneSummary.value || "配方级"
      : wb.engine === "ai"
        ? wb.prompt.trim()
          ? "意图已写"
          : "待写意图"
        : `${wb.chain.filter((s) => s.enabled).length} 步`;
  const hasEffect = Boolean(afterSrc.value) || wb.doneCount > 0;
  const list: WbStep[] = [
    { key: "combo", label: "选组合", state: "done", detail: currentPlanLabel.value },
    { key: "tune", label: "调参数", state: tuneDone, detail: tuneDetail },
    {
      key: "preview",
      label: "看效果",
      state: hasEffect ? "done" : "todo",
      detail: afterSrc.value ? (previewOn.value ? "即时预览" : "已出片") : "尚未出片",
    },
    {
      key: "export",
      label: "出片",
      state: wb.doneCount ? "done" : busy.value || wb.samplePhase === "tuning" ? "current" : "todo",
      detail: `${targetWord.value} ${targetCount.value} 张`,
    },
  ];
  const firstTodo = list.find((x) => x.state === "todo");
  if (firstTodo) firstTodo.state = "current";
  return list;
});

/** 点击步骤：①/② 滚到右栏对应卡（收起时先展开），③回单张对比，④滚到底部出片条 */
function goToStep(key: WbStep["key"]): void {
  if (key === "preview") {
    wb.setViewMode("loupe");
    return;
  }
  if (key === "export") {
    exportBar.value?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    return;
  }
  if (wb.rightHidden) wb.expandRail("right");
  void nextTick(() => {
    (key === "combo" ? stepCard1 : stepCard2).value?.scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  });
}

/* ---------------- 视图与选片 ---------------- */

/**
 * 两栏栅格宽度（本轮改版：左栏撤除，照片选择收进底部胶片条、导入在胶片条行头、
 * 输出设置进底部出片条 —— 对应参考稿的「无左栏，照片在底部选」）。
 *
 * 数值唯一真相点在 `utils/railLayout.ts` 的 `RAIL_WIDTHS`：视图只读常量，
 * 不要在模板或 CSS 里再写 200 / 312 这类数字（那正是宽度在三个文件里漂移的成因）。
 * 专注模式通过 getter `rightHidden` 参与判断 —— 视图不自己 OR。
 */
const layoutCols = computed(
  () =>
    `minmax(0, 1fr) ` +
    `${wb.rightHidden ? `${RAIL_WIDTHS.workbenchStub}px` : `${RAIL_WIDTHS.workbenchRight}px`}`,
);

/**
 * 右栏折叠快捷键：`F` 单独按下（不抢 Tab —— 浏览器里 Tab 是键盘导航主干，
 * 劫持它等于把只用键盘的用户关在门外；LR 用 Tab 是因为它是桌面原生应用）。
 *
 * 为什么是「切右栏」而不是原来的「专注模式」：本页已经撤掉左栏，
 * 「两侧一起收起」和「收起右栏」是同一个动作 —— 面板头那颗 chevron 与这个键
 * 指向的是同一件事，全页因此只有**一个**折叠开关（两处同义的按钮会被读成两件事）。
 *
 * 排除条件缺一不可：在输入框里打字、弹窗开着、带修饰键 —— 否则
 * 「在提示词里敲一个 f」就会把侧栏全收起来。
 */
function onGlobalKey(e: KeyboardEvent): void {
  if (e.key !== "f" && e.key !== "F") return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const el = e.target as HTMLElement | null;
  const tag = el?.tagName?.toLowerCase() ?? "";
  if (tag === "input" || tag === "textarea" || tag === "select" || el?.isContentEditable) return;
  if (document.querySelector('[aria-modal="true"]')) return;
  e.preventDefault();
  wb.toggleRail("right");
}

onMounted(() => window.addEventListener("keydown", onGlobalKey));
onBeforeUnmount(() => window.removeEventListener("keydown", onGlobalKey));

/** 当前图：自选样片模式下点格子是勾样片，不是换对比对象 */
function selectPhoto(path: string) {
  currentPath.value = path;
  if (wb.samplePhase === "picking") wb.toggleSample(path);
}

/** 从样片卡/网格双击进单张对比 */
function focusPhoto(path: string) {
  currentPath.value = path;
  wb.setViewMode("loupe");
}

function toggleAll() {
  if (wb.selectedCount === wb.total) wb.clearSelection();
  else wb.selectAll();
}

const modeNotes: Record<WbEngine, string> = {
  recipe: "选一个配方整批跑完；主路径两次点击出片。",
  ai: "一句话说需求：语言模型规划 → 文生图模型执行 → 1K 出图；按调用计费。",
  chain: "创意组合原子组件：本机与云端都能插，同一组件可重复；本机步免费。",
};

/**
 * 当前路线的模型来源（FEAT-199）：路线按钮旁与卡头都用它。
 *
 * 三条路线分别按「它实际会跑什么」判：
 *   - 配方 → 该配方的算子集合（「人像」要本地形变/磨皮，「自然」是纯算法）；
 *   - 模型理解 → 只用云端（FEAT-197 已锁死），但仍可能被绑到本机网关，所以照常
 *     走 `originOfTool` 读绑定地址，而不是硬编码「云端 API」；
 *   - 创意组合 → 只看启用中的步。
 */
const engineOrigin = computed<OriginInfo>(() => {
  if (wb.engine === "ai") return originOfTool("smart_edit", ai.settings);
  if (wb.engine === "chain") return originOfChain(wb.chain, ai.settings);
  return originOfRecipe(wb.recipeId, ai.settings);
});

function setMode(m: WbEngine) {
  if (busy.value || wb.engine === m) return;
  wb.engine = m;
  if (wb.samplePhase !== "idle") wb.endSample();
}

const previewNote = computed(() => {
  if (!afterSrc.value) return "";
  if (!(wb.engine !== "ai" && previewOn.value && preview.src.value)) return "";
  // 标实际长边而不是写死 1280：打开「原图分辨率」后这里会变成原图长边，
  // 用户一眼就能确认开关真的生效了。`size` 未知（缓存命中/刚 reset）时只写「即时预览」。
  const w = preview.size.value;
  const elapsed = depthElapsed.value === null ? "" : ` · ${depthElapsed.value} ms`;
  return w > 0 ? `即时预览 · ${w}px${elapsed}` : "即时预览";
});
</script>

<template>
  <div class="wb-page">
    <AppHeader
      title="工作台"
      icon="🖼"
      :meta="`${wb.total} 张 · 已完成 ${wb.doneCount} · 进行中 ${wb.runningCount}`"
    />

    <!--
      顶部命令条（参考经典修图软件的「工具栏」层：左边流程读数，右边视图与选片操作）。
      这一层做了三处减法：
        ① 面包屑里那句「固定工作区 · 胶片条横向滑动 · 网格一次看完」删掉 ——
           那是写给开发看的自述，不是给用户的操作指引；经典软件的工具栏不挂这种句子。
        ② 「专注」按钮删掉 —— 收起右栏这件事已经由右栏面板头那颗 chevron 承担，
           一屏两个折叠按钮会被读成两件事（一个「关面板」、一个「换布局」）。
           快捷键 F 留着，改为直接开关右栏（本页已无左栏，两者本就是同一件事）。
        ③ 顶部那份重复的「出片」按钮删掉 —— 与底部出片条是同一个动作
           （同一个 applyBatch），经典软件也只有页面右下角一个导出按钮。
      面包屑的「← 创意工坊 / 工作台」压成一颗返回键：页头已经有「工作台」标题，
      再写一遍是重复；面包屑真正有用的只有「往回走」这个动作。
    -->
    <div class="wb-bar">
      <button class="wb-back" type="button" title="返回创意工坊" @click="router.push('/workshop')">
        ← 创意工坊
      </button>
      <span class="wb-bar-div" aria-hidden="true"></span>
      <nav class="wb-steps" aria-label="出片流程">
        <template v-for="(st, i) in wbSteps" :key="st.key">
          <span v-if="i" class="stp-link" aria-hidden="true"></span>
          <button
            class="stp"
            :class="st.state"
            type="button"
            :title="
              st.state === 'done'
                ? `${st.label}：${st.detail}（点击查看）`
                : `${st.label}：${st.detail}（点击前往）`
            "
            @click="goToStep(st.key)"
          >
            <b>{{ st.state === "done" ? "✓" : i + 1 }}</b>
            <span class="stp-l">{{ st.label }}</span>
            <span class="stp-d">{{ st.detail }}</span>
          </button>
        </template>
      </nav>
      <div class="wb-bar-acts">
        <div v-if="wb.total" class="seg2" role="group" aria-label="中栏视图">
          <button
            type="button"
            :class="{ on: wb.viewMode === 'loupe' }"
            title="单张对比"
            @click="wb.setViewMode('loupe')"
          >
            单张
          </button>
          <button
            type="button"
            :class="{ on: wb.viewMode === 'grid' }"
            title="网格选片（双击回单张）"
            @click="wb.setViewMode('grid')"
          >
            网格
          </button>
        </div>
        <button v-if="wb.total" class="main-act" type="button" @click="toggleAll">
          {{ wb.selectedCount === wb.total ? "取消全选" : "全选" }}
        </button>
        <button
          v-if="wb.selectedCount"
          class="main-act danger"
          type="button"
          title="只移出工作集，原图不动"
          @click="removeSelected"
        >
          删除所选
        </button>
        <span v-if="wb.selectedCount" class="sel-n">{{ wb.selectedCount }} 张已选</span>
      </div>
    </div>

    <div class="wb-layout" :style="{ gridTemplateColumns: layoutCols }">
      <!-- ============ 中栏：步骤条 / 对比 / 网格 + 胶片条 + 出片条 ============ -->
      <section class="wb-main">
        <!-- 自选样片提示条：张数不限 -->
        <div v-if="wb.samplePhase === 'picking'" class="pick-banner">
          <span>正在选样片：点缩略图勾选，<b>张数不限</b>（已选 {{ wb.samplePaths.length }} 张）</span>
          <span class="pick-actions">
            <button type="button" @click="startPickedSample">开始出样片</button>
            <button type="button" @click="wb.endSample()">取消</button>
          </span>
        </div>

        <div v-if="!wb.total" class="empty-tray">
          <p class="empty-title">工作集还是空的</p>
          <p class="dim">把照片放进来：单张、整个文件夹，或先去创意工坊挑好素材。</p>
          <div class="empty-acts">
            <button class="empty-add" type="button" @click="addPhotos">＋ 添加照片</button>
            <button class="empty-add" type="button" @click="importFolder">⤓ 导入文件夹</button>
            <button class="empty-add" type="button" @click="loadFromWorkshop">⧉ 载入工坊素材</button>
          </div>
        </div>

        <template v-else>
          <div v-if="wb.viewMode === 'loupe'" class="wb-stage">
            <div class="wb-viewer">
              <WorkbenchCompare
                v-model:pos="slider"
                v-model:zoom="viewerZoom"
                :before-src="beforeSrc"
                :after-src="afterSrc"
                :aspect="aspect"
                :previewing="preview.previewing.value"
                :preview-note="previewNote"
                :mode="viewerMode"
                @after-load="onEffectLoad"
              >
                <template #empty>
                  <span v-if="depthMissing">缺少深度模型 · 在右侧「本地模型管理」下载</span>
                  <span v-else-if="depthPreviewFailed">光影预览失败，请查看右侧提示</span>
                  <span v-else-if="hasDepth && previewOn">正在生成光影预览…</span>
                  <span v-else>尚未出片 · 先跑样片，或直接批量套用</span>
                </template>
                <template v-if="(collageDropActive && collageDropLayout) || bokehFrameActive" #overlay>
                  <WorkbenchCollageDrop
                    v-if="collageDropActive && collageDropLayout"
                    :cells="collageDropLayout.cells"
                    :aspect="collageDropLayout.aspect"
                    @drop="onCollageCellDrop"
                  />
                  <!-- 景深虚化对焦框：框在哪、哪最清晰；拖动/方向键写回该步 focus 参数。
                       并排模式下布局是「左原图 + 2px 缝 + 右效果」，两个半栏各占一半，
                       交互框放左栏原图，右栏效果图放同一位置的只读镜像框。 -->
                  <!-- 景深虚化对焦框：框在哪、哪最清晰；拖动/方向键写回该步 focus 参数。
                       BUG-2026-1222-006：并排模式下框只放在右栏（效果图）上，
                       左栏原图不放框 —— 原图就是原图；且效果图上拖的必须是
                       可交互的主框，不能是只读投影。 -->
                  <template v-if="bokehFrameActive">
                    <BokehFocusFrame
                      :photo-path="currentPath"
                      :aspect="aspect"
                      :focus="bokehFocus"
                      :disabled="busy"
                      :style="viewerMode === 'side' ? sideFocusStyle : undefined"
                      @focus="onBokehFocus"
                    />
                  </template>
                </template>
              </WorkbenchCompare>
            </div>
            <div v-if="current" class="cmp-cap">
              <span class="cmp-name">{{ current.name }}</span>
              <span v-if="bokehFrameActive" class="cmp-bokeh-hint">绿框 = 对焦点（拖动选择）</span>
              <span v-if="currentVerdict" class="cmp-verdict" :class="currentVerdict.verdict">
                {{ verdictLabel(currentVerdict) }}
              </span>
              <span class="cmp-hint">
                {{
                  composeChain
                    ? afterSrc
                      ? collageStep
                        ? viewerZoom > 1
                          ? "拖动平移 · 把照片拖到格子里替换 · Ctrl+滚轮缩放"
                          : "把底部照片拖到拼图格子里替换 · Ctrl+滚轮缩放"
                        : viewerZoom > 1
                          ? "拖动平移 · Ctrl+滚轮缩放"
                          : "成品效果 · Ctrl+滚轮缩放"
                      : "点胶片条切换照片"
                    : afterSrc
                      ? compareMode === "side"
                        ? viewerZoom > 1
                          ? "拖动平移 · Ctrl+滚轮缩放"
                          : "左原图 · 右效果 · Ctrl+滚轮缩放"
                        : viewerZoom > 1
                          ? "拖动平移 · 拖白线对比 · Ctrl+滚轮缩放"
                          : "拖动竖线对比 · Ctrl+滚轮缩放"
                      : "点胶片条切换对比对象"
                }}
              </span>
              <!-- 对比方式（FEAT-274）：分割线（默认）/ 左右并排；有效果图才有得比，
                   合成链（拼图/加边框）没有原图侧可比，不显示切换 -->
              <span v-if="afterSrc && !composeChain" class="cmp-mode" role="group" aria-label="对比方式">
                <button
                  type="button"
                  :class="{ on: compareMode === 'split' }"
                  title="拖动分割线对比"
                  @click="compareMode = 'split'"
                >
                  分割线
                </button>
                <button
                  type="button"
                  :class="{ on: compareMode === 'side' }"
                  title="左右并排：左边原图，右边效果"
                  @click="compareMode = 'side'"
                >
                  并排
                </button>
              </span>
              <span class="cmp-right">
                <label
                  v-if="wb.engine !== 'ai'"
                  class="pv-toggle"
                  title="改参数后用当前这张重算预览（本机免费）"
                >
                  <input v-model="previewOn" type="checkbox" />
                  即时预览
                </label>
                <!-- 原图分辨率：只在「即时预览」打开时有意义（关掉预览就没有请求可放大），
                     所以一并置灰，而不是让它看起来能点却什么也不发生。 -->
                <span v-if="hasDepth" title="限即时预览，导出仍使用原图">长边 ≤ {{ DEPTH_PREVIEW_MAX_EDGE }}px</span>
                <label
                  v-else-if="wb.engine !== 'ai'"
                  class="pv-toggle"
                  title="改用原图尺寸重算预览（更清晰，但更慢、占用内存更多）"
                >
                  <input v-model="previewFullRes" type="checkbox" :disabled="!previewOn" />
                  原图分辨率
                </label>
                <span
                  v-if="preview.dropped.value.length"
                  class="pv-warn"
                  :title="preview.error.value || '云端步每次都是计费调用，预览只跑本机算子；正式出片时仍会执行'"
                >
                  未包含 {{ preview.dropped.value.map(opLabel).join("、") }}
                </span>
              </span>
            </div>
          </div>

          <WorkbenchGrid
            v-else
            class="wb-gridview"
            :items="thumbs"
            :current-path="currentPath"
            :picking="wb.samplePhase === 'picking'"
            @pick="selectPhoto"
            @toggle-select="wb.toggleSelect"
            @remove="removeOne"
            @loupe="wb.setViewMode('loupe')"
          />

          <!-- 照片选择收在底部（参考稿口径）：胶片条 + 行头（导入/全选/删除） -->
          <div v-if="wb.viewMode !== 'grid'" class="film-zone">
            <div class="film-head">
              <span class="fh-t">照片选择</span>
              <span class="fh-count">
                {{ wb.total }} 张
                <template v-if="wb.doneCount">· 完成 {{ wb.doneCount }}</template>
                <template v-if="wb.runningCount">· 进行中 {{ wb.runningCount }}</template>
                <template v-if="wb.failedCount">· <b class="bad">失败 {{ wb.failedCount }}</b></template>
              </span>
              <span class="fh-acts">
                <button type="button" title="从文件挑选照片加入工作集" @click="addPhotos">＋ 添加</button>
                <button type="button" title="导入一个文件夹里的全部图片（递归）" @click="importFolder">⤓ 文件夹</button>
                <button type="button" title="把工坊素材托盘里的照片载入工作集" @click="loadFromWorkshop">⧉ 工坊素材</button>
                <i class="fh-sep" aria-hidden="true"></i>
                <button type="button" @click="wb.clearAll()">清空</button>
              </span>
            </div>
            <WorkbenchFilmstrip
              :items="thumbs"
              :current-path="currentPath"
              :picking="wb.samplePhase === 'picking'"
              :draggable-cells="collageDropActive"
              @pick="selectPhoto"
              @toggle-select="wb.toggleSelect"
            />
          </div>

        </template>
      </section>

      <!-- ============ 右栏：出片方案面板（整块面板 + 分段） ============ -->
      <aside class="wb-right wb-card" :class="{ collapsed: wb.rightHidden }">
        <template v-if="!wb.rightHidden">
          <!--
            面板头：标题 + **全页唯一**的折叠开关。
            经典修图软件把收起开关放在面板自己头上（Lightroom 每个面板右上角一颗
            chevron），所以它天然只作用于「这一栏」；顶栏再挂一个「专注」就会被读成
            另一个动作（一个像「关面板」、一个像「换布局」）。两处同义 → 只留这一颗，
            F 键是它的快捷键。
          -->
          <div class="rail-head">
            <span class="rail-head-t">出片方案</span>
            <button
              class="rail-toggle"
              type="button"
              title="收起右栏，画布吃满整宽（F）"
              aria-label="收起右栏"
              @click="wb.toggleRail('right')"
            >
              <RailChevron dir="right" />
            </button>
          </div>

          <div class="rail-scroll">
            <!-- 1 推荐组合：三条路线 + 该路线的「起点选择」（配方 / 风格意图 / 起步链） -->
            <section ref="stepCard1" class="wb-sec">
              <div class="sec-h">
                <span class="num">1</span><h3>推荐组合</h3>
                <span class="sec-meta">{{ currentPlanLabel }}</span>
              </div>
              <div class="seg3">
                <button
                  v-for="m in (['recipe', 'ai', 'chain'] as WbEngine[])"
                  :key="m"
                  type="button"
                  :class="{ on: wb.engine === m }"
                  :disabled="busy"
                  @click="setMode(m)"
                >
                  {{ m === "recipe" ? "配方" : m === "ai" ? "模型理解" : "创意组合" }}
                </button>
              </div>
              <p class="side-note">{{ modeNotes[wb.engine] }}</p>

              <template v-if="wb.engine === 'recipe'">
                <RecipePicker v-model="wb.recipeId" :disabled="busy" />
              </template>

              <template v-else-if="wb.engine === 'ai'">
                <textarea
                  v-model="wb.prompt"
                  class="intent"
                  rows="4"
                  placeholder="用一句话描述想要的统一风格，例如：把整组照片调成温暖通透的胶片感，皮肤自然通透一点，天空压暗但保留层次。"
                />
                <div class="chips">
                  <button
                    v-for="s in MODEL_STYLES"
                    :key="s.id"
                    class="chip"
                    type="button"
                    :class="{ on: wb.styleId === s.id }"
                    :disabled="busy"
                    :title="s.zh"
                    @click="pickStyle(s.id)"
                  >
                    {{ s.label }}
                  </button>
                  <button v-if="wb.styleId" class="chip" type="button" :disabled="busy" @click="pickStyle('')">
                    清空风格
                  </button>
                </div>
                <p v-if="wb.styleId" class="side-note">
                  已把「{{ modelStyleLabel(wb.styleId) }}」的描述接在下面这段文字后面（可直接改）。
                  它描述影调与光线，不改构图与物体形状。
                </p>
              </template>

              <template v-else>
                <div class="from-recipe">
                  <span>从配方开始：</span>
                  <button
                    v-for="r in RECIPES"
                    :key="r.id"
                    type="button"
                    :disabled="busy"
                    @click="loadRecipeIntoChain(r.id)"
                  >
                    {{ r.label }}
                  </button>
                </div>
                <div class="from-recipe">
                  <span>光影与景深</span>
                  <button
                    v-for="op in DEPTH_OPS" :key="op" type="button"
                    :disabled="busy || !canAddOp(wb.chain)" @click="addStep(op)"
                  >
                    ＋ {{ opLabel(op) }}
                  </button>
                </div>
                <p v-if="depthMissing" class="side-note side-note-warn" role="status">
                  缺少深度模型：在下方「本地模型管理」下载，完成后自动刷新预览。
                </p>
                <p v-else-if="depthPreviewFailed" class="side-note side-note-warn" role="alert">
                  {{ preview.error.value || "未能生成光影效果，请检查下方「本地模型管理」中的深度模型。" }}
                </p>
              </template>

              <!--
                隐私提示（BUG-2026-1122-010）：「模型理解」这条路线会把照片发到
                云端模型。费用栏写了「按调用计费」，但**没说照片会离开本机** ——
                对在意隐私的用户，这比多少钱更该先说。
                「创意组合」也可能含云端步，所以两条路线都要说清。
              -->
              <p
                v-if="wb.engine === 'ai'"
                class="side-note side-note-warn"
                title="这条路线会用云端模型处理照片：照片会发到你配置的模型服务"
              >
                ⚠ 这条路线会用云端模型：<b>所选照片会发到你配置的模型服务</b>。
              </p>
              <p
                v-else-if="wb.engine === 'chain' && chainHasCloud(wb.chain)"
                class="side-note side-note-warn"
                title="这条链里含云端步骤：相关照片会发到你配置的模型服务"
              >
                ⚠ 这条链含云端步骤：<b>相关照片会发到你配置的模型服务</b>。
              </p>
            </section>

            <!-- 2 调整参数：路线定了之后的细调（配方=单步微调；组合=步骤链；AI=强度+高级选项） -->
            <section ref="stepCard2" class="wb-sec">
              <div class="sec-h">
                <span class="num">2</span>
                <h3>调整参数</h3>
                <span class="sec-meta">
                  {{
                    wb.engine === "chain"
                      ? `${wb.chain.filter((s) => s.enabled).length} 步 · ${chainHasCloud(wb.chain) ? "含云端步" : "全本机免费"}`
                      : wb.engine === "ai"
                        ? "按模型计费"
                        : tuneSummary || "配方级"
                  }}
                </span>
              </div>

              <template v-if="wb.engine === 'recipe'">
                <WorkbenchTune
                  v-model:open="tuneOpen"
                  :steps="wb.tuneSteps"
                  :base="wb.tuneBase"
                  :off="wb.tuneOff"
                  :changed-count="wb.tuneChangedCount"
                  :skipped-count="wb.tuneSkippedCount"
                  :disabled="busy"
                  @param="wb.setTuneParam"
                  @off="wb.setTuneOff"
                  @reset-step="wb.resetTuneStep"
                  @reset-all="wb.resetTune"
                />
              </template>

              <template v-else-if="wb.engine === 'ai'">
                <div class="field">
                  <div class="field-head"><span>强度</span><span class="field-val">{{ wb.strength }}%</span></div>
                  <input v-model.number="wb.strength" class="strength" type="range" min="0" max="100" />
                </div>

                <!-- 高级选项：低频参数折叠（参考稿的「高级选项」行）。
                     步数/上采样/反思都影响费用与时延，默认收起不扰主路径。 -->
                <details class="adv-fold">
                  <summary>高级选项（步数 · 上采样 · 反思复核）</summary>
                  <div class="adv-body">
                    <!-- 文生图采样步数（FEAT-197）：不可设置时默认 1，默认档不写进请求体 -->
                    <div class="field">
                      <div class="field-head"><span>步数</span><span class="field-val">{{ wb.renderSteps }}</span></div>
                      <input
                        v-model.number="wb.renderSteps"
                        class="strength"
                        type="range"
                        min="1"
                        max="30"
                        step="1"
                        :disabled="busy"
                      />
                      <p class="side-note">文生图的采样步数，越大越细但越慢越贵；默认 1。</p>
                    </div>

                    <label class="row-check">
                      <input v-model="wb.upsample" type="checkbox" :disabled="busy" />
                      上采样（出图后再放大）
                    </label>
                    <div v-if="wb.upsample" class="seg">
                      <button
                        v-for="s in [2, 4]"
                        :key="s"
                        type="button"
                        class="seg-btn"
                        :class="{ on: wb.upsampleScale === s }"
                        :disabled="busy"
                        @click="wb.upsampleScale = s"
                      >
                        {{ s }}×
                      </button>
                    </div>
                    <p v-if="wb.upsample" class="side-note">
                      默认 2×；4× 用 2× 跑两遍，细节比一次写 4× 更实，但费用也是两倍。
                    </p>

                    <label class="row-check" style="margin-top: 8px">
                      <input v-model="wb.reflect" type="checkbox" :disabled="busy" />
                      反思复核（出图后自检一轮）
                    </label>
                    <p class="side-note">
                      这条路线只用云端模型：原图 → 短边 1080 → 语言模型规划 → 文生图执行 → 1K 出图。
                      想用本机免费组件请切「创意组合」。
                    </p>
                  </div>
                </details>
              </template>

              <template v-else>
                <WorkbenchSteps
                  :steps="wb.chain"
                  :disabled="busy"
                  :photo-path="currentPath"
                  @add="addStep"
                  @remove="wb.removeChainOp"
                  @toggle="wb.toggleChainOp"
                  @param="wb.setChainParam"
                  @edit-frame="openLayoutTool"
                />
                <div v-if="chainModelIds.length" class="model-hint">
                  <div class="model-hint-row">
                    <span
                      class="model-hint-text"
                      :class="{ warn: missingDownloads.length }"
                      :title="missingDownloads.length ? `缺少：${missingLabels}` : ''"
                    >
                      {{ missingDownloads.length ? `缺少 ${missingDownloads.length} 个本地模型` : "✓ 本地模型已就绪" }}
                    </span>
                    <button
                      type="button"
                      class="ai-ghost model-hint-btn"
                      :aria-expanded="modelPanelOpen"
                      @click="modelPanelOpen = !modelPanelOpen"
                    >
                      {{ modelPanelOpen ? "收起" : missingDownloads.length ? "去下载" : "管理" }}
                    </button>
                  </div>
                  <!-- 不传 ids = 创意工坊公共模型下载列表（全部 local-* 本地增强模型），
                       不再按本链只列一个模型。 -->
                  <LocalModelHint v-if="modelPanelOpen" />
                  <!-- 可选组件：RAW 解码包单独一张卡，避免被「一键补全」连带下载几百兆 -->
                  <RawCodecCard v-if="modelPanelOpen" />
                </div>
              </template>

              <JobStepsPanel :job="job" />
            </section>

            <!-- 3 样片 -->
            <section v-if="wb.engine !== 'ai'" class="wb-sec">
              <div class="sec-h">
                <span class="num">3</span><h3>样片</h3>
                <span class="sec-meta">
                  {{
                    wb.samplePhase === "idle"
                      ? "自动 5 张"
                      : wb.samplePhase === "picking"
                        ? `已选 ${wb.samplePaths.length} 张`
                        : wb.samplePhase === "sampling"
                          ? "正在出样片…"
                          : "调完可套全量"
                  }}
                </span>
              </div>

              <template v-if="wb.samplePhase === 'idle'">
                <div class="s-row">
                  <button class="s-btn primary" type="button" :disabled="busy" @click="runSampleAuto">
                    自动抽 5 张
                  </button>
                  <button class="s-btn" type="button" :disabled="busy" @click="startPicking">自选样片</button>
                </div>
                <p class="side-note">
                  先跑几张看效果，满意再套全量；自动抽是<b>等距取</b>（首中尾都有），自选<b>不限张数</b>。
                </p>
              </template>

              <template v-else>
                <div class="sample-strip">
                  <div
                    v-for="p in wb.samplePaths"
                    :key="p"
                    class="sample-cell"
                    :class="{ on: p === currentPath }"
                    @click="focusPhoto(p)"
                  >
                    <img v-if="srcMap[p]" :src="srcMap[p]" :alt="baseName(p)" loading="lazy" />
                    <span v-else class="sample-ph" />
                    <span
                      v-if="outputSrcOf(p)"
                      class="sample-after"
                      :style="{ backgroundImage: `url(${outputSrcOf(p)})` }"
                    />
                    <span class="sample-name">{{ baseName(p) }}</span>
                    <span v-if="sampleVerdictLabel(p)" class="sample-verdict">{{ sampleVerdictLabel(p) }}</span>
                  </div>
                </div>

                <template v-if="wb.samplePhase === 'tuning'">
                  <p class="side-note">
                    要改就展开 <b>② 单步微调</b>（同一处改参，右侧对比框即时刷新）。
                  </p>
                  <div class="sample-actions">
                    <!-- 「应用」与「出片」是两件事：这里是把样片阶段调好的参数
                         推到全量，不是再跑一遍新配方。所以动词保持「应用」。 -->
                    <button class="sample-apply" type="button" :disabled="busy" @click="applyTuned">
                      应用到全部 {{ targetCount }} 张
                    </button>
                    <button class="sample-discard" type="button" :disabled="busy" @click="discardSample">
                      放弃
                    </button>
                  </div>
                </template>
              </template>
            </section>

            <!-- 4 质检 -->
            <section class="wb-sec qc" :class="qcClass">
              <div class="sec-h">
                <span class="num">4</span><h3>出片质检</h3>
                <span class="qc-badge" :class="qcClass">{{ qcText }}</span>
              </div>
              <p v-if="!qc.total" class="side-note">出片后自动复核高光 / 暗部 / 肤色 / 锐度；本地零模型、免费。</p>
              <template v-else>
                <dl class="qc-grid">
                  <div><dt>通过</dt><dd class="ok">{{ qc.pass }}</dd></div>
                  <div><dt>异常</dt><dd :class="{ bad: qc.fail }">{{ qc.fail }}</dd></div>
                  <div><dt>待核</dt><dd>{{ qc.unknown }}</dd></div>
                </dl>
                <ul v-if="qc.issues.length" class="qc-issues">
                  <li v-for="(s, i) in qc.issues" :key="i">{{ s }}</li>
                </ul>
                <p v-else class="side-note">未发现客观指标异常。</p>
              </template>
            </section>

          </div>
        </template>

        <RailStub
          v-else
          side="right"
          label="出片方案"
          :count="wb.tuneChangedCount"
          unit="处改动"
          :title="
            wb.tuneChangedCount
              ? `展开右栏（${wb.tuneChangedCount} 处改动）`
              : '展开右栏'
          "
          @expand="wb.expandRail('right')"
        />
      </aside>
    </div>

    <!--
      底部出片条：横贯整宽（不再只占中栏那半边）。
      经典修图软件的导出条也是整窗一条，右栏与画布同宽收口 ——
      否则右栏会「比画布矮一截」，整屏看着像拼歪了。
      出片前必须同屏看到「写到哪、处理哪几张、大概花多少钱」；格式/尺寸是后端
      固定口径，只作展示不作选择（适配现有接口，不虚构后端没有的设置项）。
    -->
    <div v-if="wb.total" ref="exportBar" class="wb-exportbar">
      <button
        class="dir-btn"
        type="button"
        :title="wb.outputDir || '选择输出目录'"
        @click="pickOutputDir"
      >
        📁 {{ wb.outputDir || "选择输出目录" }}
      </button>
      <label class="row-check" title="产物目录会建为相册「创意工坊」并自动扫入">
        <input v-model="wb.autoImport" type="checkbox" />
        自动入相册
      </label>
      <span
        class="xb-spec"
        :title="`格式 JPG · 品质高；尺寸${chainPlan(wb.chain).steps.some((s) => s.op === 'local_upscale') ? '按倍数放大' : '保持原图'}`"
      >
        JPG{{ chainPlan(wb.chain).steps.some((s) => s.op === "local_upscale") ? " · 放大" : " · 原尺寸" }}
      </span>
      <span class="xb-plan" :title="`当前方案：${currentPlanLabel}`">{{ currentPlanLabel }}</span>
      <span class="xb-cost" :title="estimateText">{{ estimateText }}</span>
      <span class="xb-cta">
        <button v-if="busy" class="cancel-inline" type="button" @click="onCancel">取消</button>
        <button
          class="apply-inline"
          type="button"
          :disabled="busy || !wb.total"
          :title="estimateText"
          @click="applyBatch"
        >
          {{ busy ? "处理中…" : `▶ 出片 · ${targetWord} ${targetCount} 张` }}
        </button>
      </span>
    </div>
  </div>
</template>

<style scoped>
/* ==========================================================================
   容器面：一个令牌统一所有卡片。
   为什么不用 `.panel` 这个类名：全局 main.css 里的 `body.theme-dark .panel`
   特异性更高，会把卡片刷成藏青玻璃（页面是松夜绿），这就是用户问的
   「为什么面板和背景色不同」。改名 + 一个 surface 令牌，两边都不再打架。
   ========================================================================== */
.wb-page {
  /* 两侧组件底色 = 主题预设里的「组件底色」（主题 store 下发的 --color-surface，
     与 Home / 其他 glass-card 同一个填充），中间查看器仍保持自己的黑底。 */
  --wb-surface: var(--color-surface, rgba(255, 255, 255, 0.03));
  /* FEAT-180：固定工作区 —— 顶栏/面包屑之后所有高度归三栏，页面本身不滚 */
  display: flex;
  flex-direction: column;
  height: 100vh;
  overflow: hidden;
}

/* ==========================================================================
   顶部命令条（.wb-bar）—— 参考经典修图软件的「工具栏」层
   一条工具栏吃两件事：左边是「流程读到哪了」，右边是「视图与选片怎么操作」。
   工具栏是页面结构，不该再挂句子：原来那句「固定工作区 · 胶片条横向滑动 · …」
   是写给开发看的自述，删掉后这一行才读得出「结构」而不是「说明」。
   ========================================================================== */
.wb-bar {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px var(--gutter);
  border-bottom: 1px solid var(--c-rule);
}
.wb-back {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 26px;
  padding: 0 8px;
  border: 1px solid transparent;
  border-radius: var(--r-ui);
  background: none;
  color: var(--fg-2);
  font: inherit;
  font-size: var(--fs-meta);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    background var(--dur-2) var(--ease-out);
}
.wb-back:hover {
  color: var(--fg);
  background: var(--hover);
}
/* 竖线：把「往回走」和「流程读数」分开，一眼看出这两件事不同类 */
.wb-bar-div {
  flex: none;
  width: 1px;
  height: 16px;
  background: var(--c-rule);
}
/* 右端那组操作：视图切换 + 选片。贴右边缘，和左边的流程读数各占一端。 */
.wb-bar-acts {
  margin-left: auto;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.wb-layout {
  flex: 1;
  min-height: 0;
  display: grid;
  gap: 14px;
  padding: 12px var(--gutter) 0;
  align-items: stretch;
  transition: grid-template-columns var(--dur-2, 0.2s) var(--ease-out, ease);
}

/* ---------- 右栏：一整块面板（折叠 = 一条窄轨，整条可点展开） ---------- */
.wb-right {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
/* 收起态：整栏是「一条窄轨」，轨道本身（RailStub）负责撑满高度。
   必须是 flex 容器 —— RailStub 用 flex:1 拿到剩余高度；
   写 height:100% 会因为父高来自 grid 分配而退化成 min-height。 */
.wb-right.collapsed {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  padding-top: 0;
}

/* ---------- 流程读数（①②③④） ----------
   四步状态摘要：完成 ✓ 金色、进行中实心金圆、待办灰。点击跳对应段/视图/出片条。
   不是向导 —— 页面仍是自由工作区，这只是「流程在哪一段」的仪表读数。
   字阶只有两档：步名（正文档）比步摘要（次级档）大一档，扫一眼就分得清
   哪个是「这一步叫什么」、哪个是「这一步现在是什么状态」。 */
.wb-steps {
  display: flex;
  align-items: center;
  gap: 2px;
  min-width: 0;
  overflow: hidden;
}
.stp {
  display: flex;
  align-items: center;
  gap: 7px;
  height: 28px;
  padding: 0 10px 0 6px;
  border: none;
  border-radius: var(--r-pill);
  background: none;
  color: var(--fg-2);
  font: inherit;
  font-size: var(--fs-meta);
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
.stp:hover {
  color: var(--fg);
  background: var(--hover, rgba(127, 127, 127, 0.14));
}
.stp b {
  flex: none;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: 10.5px;
  font-weight: 600;
  background: var(--hover, rgba(127, 127, 127, 0.18));
  color: var(--fg-2);
}
.stp.done {
  color: var(--fg-2);
}
.stp.done b {
  color: var(--c-accent);
  background: color-mix(in srgb, var(--c-accent) 18%, transparent);
}
.stp.current {
  color: var(--fg);
  font-weight: 600;
  background: color-mix(in srgb, var(--c-accent) 12%, transparent);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--c-accent) 40%, transparent);
}
.stp.current b {
  background: var(--c-accent);
  color: #1a1608;
}
.stp-l {
  flex: none;
  font-size: var(--fs-body);
}
.stp-d {
  font-size: var(--fs-meta);
  color: var(--fg-3, var(--fg-2));
  max-width: 150px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.stp.current .stp-d {
  color: var(--fg-2);
}
/* 步与步之间的连线：短横线，不抢步骤本身的戏 */
.stp-link {
  flex: none;
  width: 14px;
  height: 1px;
  background: var(--c-rule);
}
.side-note {
  margin: 8px 0 0;
  font-size: var(--fs-meta);
  color: var(--fg-3, var(--fg-2));
  line-height: 1.55;
}
.side-note b {
  color: var(--fg-2);
  font-weight: 600;
}
/* 隐私提示：照片要离开本机 —— 这条比费用更该先说，用危险色点出来。
   只在「真的会出本机」时出现（模型理解 / 含云端步的链）。 */
.side-note-warn {
  color: var(--c-danger);
}
.side-note-warn b {
  color: var(--c-danger);
  font-weight: 600;
}
.row-check {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  margin-top: 10px;
  font-size: var(--fs-body);
  color: var(--fg);
  cursor: pointer;
}
.row-check input {
  accent-color: var(--c-accent);
  width: 14px;
  height: 14px;
}

/* ---------- 中栏 ---------- */
.wb-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}
.seg2 {
  display: flex;
  gap: 2px;
  padding: 2px;
  border-radius: 7px;
  border: 1px solid var(--c-rule);
}
.seg2 button {
  height: 22px;
  padding: 0 9px;
  border: none;
  border-radius: 5px;
  background: none;
  color: var(--fg-2);
  font-size: 10.5px;
  cursor: pointer;
}
.seg2 button.on {
  color: #1a1608;
  background: var(--c-accent);
}
.main-act {
  height: 26px;
  padding: 0 10px;
  border-radius: var(--r-ui);
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: var(--fs-meta);
  cursor: pointer;
}
.main-act:hover {
  color: var(--fg);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.main-act.danger:hover {
  color: var(--c-danger);
}
.sel-n {
  font-size: var(--fs-meta);
  color: var(--c-accent);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.pick-banner {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  padding: 7px 12px;
  border-radius: var(--r-ui);
  border: 1px solid color-mix(in srgb, var(--c-accent) 55%, transparent);
  background: color-mix(in srgb, var(--c-accent) 10%, transparent);
  font-size: var(--fs-meta);
  color: var(--fg);
}
.pick-banner b {
  color: var(--c-accent);
}
.pick-actions {
  margin-left: auto;
  display: flex;
  gap: 6px;
}
.pick-actions button {
  height: 24px;
  padding: 0 10px;
  border-radius: 5px;
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: var(--fs-meta);
  cursor: pointer;
}
.pick-actions button:hover {
  color: var(--fg);
}

.wb-stage {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.wb-viewer {
  position: relative;
  flex: 1;
  min-height: 0;
}
.wb-gridview {
  flex: 1;
  min-height: 0;
}
.cmp-cap {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 8px 0 0;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  min-height: 22px;
}
.cmp-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cmp-hint {
  color: var(--fg-3, var(--fg-2));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
/* 景深虚化对焦框的图例（绿框 = 对焦点）：跟其它标题项同排，绿色呼应画面里的框 */
.cmp-bokeh-hint {
  flex: none;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, #46e28c 55%, transparent);
  color: #46e28c;
  font-size: 10.5px;
  white-space: nowrap;
}
/* 对比方式切换（FEAT-274）：两粒分段小按钮，选中态描金 */
.cmp-mode {
  flex: none;
  display: inline-flex;
  padding: 2px;
  border-radius: var(--r-pill);
  background: var(--panel-2, rgba(127, 127, 127, 0.12));
  box-shadow: inset 0 0 0 1px var(--c-rule);
}
.cmp-mode button {
  padding: 2px 10px;
  border: none;
  border-radius: var(--r-pill);
  background: none;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  cursor: pointer;
}
.cmp-mode button.on {
  color: var(--c-accent);
  background: var(--panel-1, rgba(127, 127, 127, 0.1));
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.cmp-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
.pv-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  cursor: pointer;
  white-space: nowrap;
}
.pv-toggle input {
  accent-color: var(--c-accent);
  width: 12px;
  height: 12px;
}
/* 「即时预览」关掉时「原图分辨率」无处可施：整行淡出，免得看着能点却没反应 */
.pv-toggle:has(input:disabled) {
  opacity: 0.45;
  cursor: not-allowed;
}
.pv-warn {
  font-size: 10px;
  color: var(--c-danger);
}
.cmp-verdict {
  flex: none;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: var(--fs-meta);
  border: 1px solid currentColor;
}
.cmp-verdict.pass {
  color: var(--c-ok, #6cd48a);
}
.cmp-verdict.fail {
  color: var(--c-danger, #e2706d);
}
.cmp-verdict.unknown {
  color: var(--fg-2);
}

.empty-tray {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 40px 20px;
  border: 1px dashed var(--c-rule);
  border-radius: var(--r-ui);
  text-align: center;
  color: var(--fg-2);
  font-size: var(--fs-body);
}
.empty-title {
  margin: 0;
  color: var(--fg);
  font-weight: 600;
}
.empty-tray .dim {
  margin: 0;
  opacity: 0.8;
  font-size: var(--fs-meta);
}
.empty-acts {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
  margin-top: 6px;
}
.empty-add {
  margin-top: 10px;
  height: 30px;
  padding: 0 14px;
  border: 1px solid color-mix(in srgb, var(--c-accent) 45%, transparent);
  border-radius: var(--r-ui);
  background: none;
  color: var(--c-accent);
  font-size: var(--fs-body);
  cursor: pointer;
}

/* ---------- 胶片条区（照片选择收在底部） ----------
   行头：标题 + 工作集统计 + 导入/清空小钮；胶片条本体仍是 WorkbenchFilmstrip。 */
.film-zone {
  flex: none;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--c-rule);
}
.film-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 0 6px;
}
.fh-t {
  flex: none;
  font-size: 10.5px;
  letter-spacing: 0.15em;
  text-transform: uppercase;
  font-weight: 600;
  color: var(--fg-2);
}
.fh-count {
  font-size: var(--fs-meta);
  color: var(--fg-3, var(--fg-2));
  white-space: nowrap;
}
.fh-count .bad {
  color: var(--c-danger);
  font-weight: 600;
}
.fh-acts {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 4px;
}
.fh-acts button {
  height: 22px;
  padding: 0 8px;
  border-radius: 5px;
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: var(--fs-meta);
  cursor: pointer;
  white-space: nowrap;
}
.fh-acts button:hover {
  color: var(--fg);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.fh-sep {
  width: 1px;
  height: 14px;
  margin: 0 3px;
  background: var(--c-rule);
}

/* 高级选项折叠（模型理解路线的低频参数）：原生 details，样式跟卡内语汇 */
.adv-fold {
  margin-top: 10px;
}
.adv-fold summary {
  cursor: pointer;
  font-size: var(--fs-meta);
  color: var(--fg-3, var(--fg-2));
  user-select: none;
  list-style: none;
  display: flex;
  align-items: center;
  gap: 6px;
}
.adv-fold summary::-webkit-details-marker {
  display: none;
}
.adv-fold summary::before {
  content: "›";
  flex: none;
  transition: transform var(--dur-2) var(--ease-out);
}
.adv-fold[open] summary::before {
  transform: rotate(90deg);
}
.adv-fold summary:hover {
  color: var(--fg);
}
.adv-body {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed var(--c-rule);
}

/* ---------- 右栏 ---------- */
.rail-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 8px 9px 12px;
  border-bottom: 1px solid var(--c-rule);
}
.rail-head-t {
  font-size: var(--fs-label);
  letter-spacing: 0.18em;
  font-weight: 600;
  color: var(--fg-2);
  text-transform: uppercase;
}
/* 全页唯一的折叠开关：裸 chevron，不装盒子。
   经典修图软件的面板收起键就是面板头上的一颗箭头（Lightroom 每个面板右上角），
   位置本身就在说「它只作用于这一栏」，不需要额外的文字说明。 */
.rail-toggle {
  margin-left: auto;
  flex: none;
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--r-ui);
  background: none;
  color: var(--fg-2);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    background var(--dur-2) var(--ease-out);
}
.rail-toggle:hover {
  color: var(--c-accent);
  background: var(--hover);
}
.rail-toggle:focus-visible {
  outline: none;
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--c-accent) 28%, transparent);
}
.rail-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  display: flex;
  flex-direction: column;
  /* 段与段之间靠各自的 padding + 发丝线分隔，这里不能再有 gap，
     否则发丝线会被撑开成「两条线之间夹一段空白」。 */
  gap: 0;
  padding-right: 2px;
  scrollbar-width: thin;
  scrollbar-color: rgba(255, 255, 255, 0.16) transparent;
}
.rail-scroll::-webkit-scrollbar {
  width: 6px;
}
.rail-scroll::-webkit-scrollbar-thumb {
  background: rgba(255, 255, 255, 0.14);
  border-radius: 3px;
}

/* ── 材质统一（FEAT-086 管线）：右栏面板面成为材质消费方 ──
   填充/描边/模糊/阴影全部读主题下发令牌：液态自动带 blur(16px) + 壁厚 inset
   阴影 + 湿边高光层 + 1px 棱环（高光/棱环由 main.css 的 body.mat-liquid .wb-card
   系列规则补齐），普通（plain）自动回落实心、关模糊。--wb-surface 只作令牌缺失
   时的兜底。

   为什么右栏是**一整块**而不是四张卡：四块浮起来的圆角盒子会把右栏读成
   「四件不相干的事」，而它其实是**一件**事（出片方案）的四个段落 ——
   经典修图软件的右侧面板就是一整块，段落用小标题 + 发丝线分开。
   少三道描边、三层阴影、三层模糊，页面立刻安静下来。 */
.wb-card {
  position: relative;
  border: 1px solid var(--glass-border, var(--c-rule));
  border-radius: var(--r-ui);
  background-color: var(--glass-bg, var(--wb-surface));
  -webkit-backdrop-filter: blur(var(--glass-blur, 0px)) saturate(var(--glass-saturate, 1))
    brightness(var(--glass-brightness, 1)) contrast(var(--glass-contrast, 1));
  backdrop-filter: blur(var(--glass-blur, 0px)) saturate(var(--glass-saturate, 1))
    brightness(var(--glass-brightness, 1)) contrast(var(--glass-contrast, 1));
  box-shadow: var(--shadow-1);
  overflow: hidden;
}
/* 普通材质：与 body.mat-plain .glass-surface 同一口径 —— 关掉模糊与明度位移 */
body.mat-plain .wb-card {
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}
/* 磨砂材质（FEAT-298）：宿主必须关掉自带模糊 —— 磨砂的光学长在 ::after（中心磨砂层）上，
   伪元素采样的是宿主之下已渲染的画面；宿主自己再模糊一次，边缘折射就作用在糊图上、
   完全看不见（实测边缘 std = 0）。 */
body.mat-frost .wb-card {
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}
/* 收起态：窄轨自己就是全部，再套一层面板面会多出一道框 */
.wb-right.collapsed.wb-card {
  border: none;
  background: none;
  box-shadow: none;
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}

/* ---------- 右栏分段 ---------- */
.wb-sec {
  padding: 12px 12px 14px;
}
/* 段与段之间只隔一根发丝线：这是「一件事的四个段落」，不是四张卡 */
.wb-sec + .wb-sec {
  border-top: 1px solid var(--c-rule);
}
.sec-h {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 10px;
}
.sec-h h3 {
  margin: 0;
  flex: none;
  white-space: nowrap;
  font-size: var(--fs-label);
  letter-spacing: 0.15em;
  text-transform: uppercase;
  font-weight: 600;
  color: var(--fg-2);
}
.sec-meta {
  margin-left: auto;
  min-width: 0;
  font-size: var(--fs-meta);
  color: var(--fg-3, var(--fg-2));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.num {
  flex: none;
  width: 17px;
  height: 17px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: 9.5px;
  color: var(--c-accent);
  border: 1px solid color-mix(in srgb, var(--c-accent) 55%, transparent);
}

.seg3 {
  display: flex;
  gap: 6px;
}
.seg3 button {
  flex: 1;
  height: 28px;
  border-radius: 6px;
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: 11.5px;
  cursor: pointer;
  transition: color var(--dur-2), border-color var(--dur-2), background var(--dur-2);
}
.seg3 button:hover:not(:disabled) {
  color: var(--fg);
}
.seg3 button.on {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 55%, transparent);
  background: color-mix(in srgb, var(--c-accent) 12%, transparent);
}
.seg3 button:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.intent {
  width: 100%;
  resize: vertical;
  min-height: 72px;
  border-radius: var(--r-ui);
  border: 1px solid var(--c-rule);
  /* 深浅主题自适应：深底上是一层微亮，浅底上是一层微暗 */
  background: color-mix(in srgb, var(--fg) 8%, transparent);
  color: var(--fg);
  font-family: inherit;
  font-size: var(--fs-body);
  line-height: 1.6;
  padding: 9px 11px;
  box-sizing: border-box;
}
.chips {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin: 10px 0 4px;
}
.chip {
  height: 25px;
  padding: 0 10px;
  border-radius: var(--r-pill);
  border: none;
  box-shadow: inset 0 0 0 1px var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: 11px;
  cursor: pointer;
}
.chip:hover {
  color: var(--fg);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
/* 选中的影调风格（FEAT-198）：用金色描边而不是填充，与左栏「已选用」一致 */
.chip.on {
  color: var(--fg);
  box-shadow: inset 0 0 0 1px var(--c-accent);
}
.chip:disabled {
  opacity: 0.45;
  cursor: default;
}
.field {
  margin: 12px 0;
}
.field-head {
  display: flex;
  justify-content: space-between;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  margin-bottom: 6px;
}
.field-val {
  color: var(--c-accent);
  font-variant-numeric: tabular-nums;
}
.strength {
  width: 100%;
  accent-color: var(--c-accent);
}
.seg {
  display: flex;
  gap: 6px;
  margin-top: 8px;
}
.seg-btn {
  flex: 1;
  height: 26px;
  border-radius: 6px;
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: var(--fs-meta);
  cursor: pointer;
}
.seg-btn.on {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 55%, transparent);
}

.from-recipe {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}
.from-recipe span {
  font-size: 10.5px;
  color: var(--fg-3, var(--fg-2));
}
.from-recipe button {
  height: 22px;
  padding: 0 8px;
  border-radius: var(--r-pill);
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: 10.5px;
  cursor: pointer;
}
.from-recipe button:hover:not(:disabled) {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.model-hint {
  margin-top: 10px;
}
/* 本地模型入口：一行状态 + 展开/收起公共下载列表（缺模型时自动展开） */
.model-hint-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-text-2);
}
.model-hint-row .warn {
  color: var(--color-warn, #d8a657);
}
.model-hint-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.model-hint-btn {
  flex: 0 0 auto;
  white-space: nowrap;
}

.s-row {
  display: flex;
  gap: 6px;
}
.s-btn {
  flex: 1;
  height: 30px;
  border-radius: 6px;
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: var(--fs-meta);
  cursor: pointer;
}
.s-btn:hover:not(:disabled) {
  color: var(--fg);
}
.s-btn.primary {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 55%, transparent);
  background: color-mix(in srgb, var(--c-accent) 10%, transparent);
}
.s-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.sample-strip {
  display: flex;
  gap: 8px;
  overflow-x: auto;
  padding-bottom: 4px;
}
.sample-cell {
  position: relative;
  flex: none;
  width: 96px;
  height: 72px;
  border-radius: var(--r-ui);
  overflow: hidden;
  border: 1px solid var(--c-rule);
  cursor: pointer;
}
.sample-cell.on {
  border-color: var(--c-accent);
  box-shadow: 0 0 0 1px var(--c-accent);
}
.sample-cell img,
.sample-ph {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.sample-ph {
  display: grid;
  place-items: center;
  background: var(--hover, rgba(120, 120, 130, 0.08));
  color: var(--fg-2);
}
.sample-after {
  position: absolute;
  inset: 0 0 0 50%;
  background-size: cover;
  background-position: center;
  box-shadow: inset 1px 0 0 rgba(255, 255, 255, 0.6);
}
.sample-name {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 1px 4px;
  font-size: 9.5px;
  color: #fff;
  background: rgba(0, 0, 0, 0.45);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sample-verdict {
  position: absolute;
  top: 3px;
  right: 3px;
  padding: 0 5px;
  border-radius: 999px;
  font-size: 8.5px;
  background: rgba(10, 9, 13, 0.7);
  /* 压在缩略图上的深色角标：不跟主题文字色走，浅色主题下也要白字 */
  color: #fff;
}
.sample-actions {
  display: flex;
  gap: 8px;
  margin-top: 10px;
}
.sample-apply {
  flex: 1;
  height: 32px;
  border: none;
  border-radius: var(--r-ui);
  background: var(--c-accent);
  color: #221803;
  font-size: var(--fs-body);
  font-weight: 650;
  cursor: pointer;
}
.sample-discard {
  flex: none;
  height: 32px;
  padding: 0 12px;
  border-radius: var(--r-ui);
  border: 1px solid var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: var(--fs-body);
  cursor: pointer;
}

.qc .sec-h {
  justify-content: flex-start;
}
.qc-badge {
  margin-left: auto;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: var(--fs-meta);
  letter-spacing: 0;
  text-transform: none;
  border: 1px solid currentColor;
}
.qc-badge.idle {
  color: var(--fg-2);
}
.qc-badge.ok {
  color: var(--c-ok, #6cd48a);
}
.qc-badge.warn {
  color: var(--c-danger, #e2706d);
}
.qc-badge.muted {
  color: var(--fg-2);
}
.qc-grid {
  display: flex;
  gap: 16px;
  margin: 0 0 8px;
}
.qc-grid > div {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.qc-grid dt {
  font-size: var(--fs-meta);
  color: var(--fg-2);
}
.qc-grid dd {
  margin: 0;
  font-size: var(--fs-body);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.qc-grid dd.ok {
  color: var(--c-ok, #6cd48a);
}
.qc-grid dd.bad {
  color: var(--c-danger, #e2706d);
}
.qc-issues {
  margin: 0;
  padding-left: 16px;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  line-height: 1.6;
}

/* ---------- 底部出片条 ----------
   主 CTA + 费用预估 + 输出设置钉在页面底部，不随右栏滚动；
   材质与右栏卡片同源（下方共享规则统一给面）。
   格式/尺寸是后端固定口径，只作展示不作选择（不虚构后端没有的设置项）。 */
.wb-exportbar {
  position: relative;
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 10px;
  margin: 10px var(--gutter) 12px;
  padding: 9px 12px;
  border: 1px solid var(--glass-border, var(--c-rule));
  border-radius: var(--r-ui);
  background-color: var(--glass-bg, var(--wb-surface));
  -webkit-backdrop-filter: blur(var(--glass-blur, 0px)) saturate(var(--glass-saturate, 1))
    brightness(var(--glass-brightness, 1)) contrast(var(--glass-contrast, 1));
  backdrop-filter: blur(var(--glass-blur, 0px)) saturate(var(--glass-saturate, 1))
    brightness(var(--glass-brightness, 1)) contrast(var(--glass-contrast, 1));
  box-shadow: var(--shadow-1);
}
body.mat-plain .wb-exportbar {
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}
/* 磨砂材质（FEAT-298）：宿主必须关掉自带模糊 —— 磨砂的光学长在 ::after（中心磨砂层）上，
   伪元素采样的是宿主之下已渲染的画面；宿主自己再模糊一次，边缘折射就作用在糊图上、
   完全看不见（实测边缘 std = 0）。 */
body.mat-frost .wb-exportbar {
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
}
.wb-exportbar .dir-btn {
  flex: 0 1 300px;
  min-width: 140px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--r-ui);
  border: 1px dashed var(--c-rule);
  background: none;
  color: var(--fg-2);
  font-size: var(--fs-meta);
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;
}
.wb-exportbar .dir-btn:hover {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}
.wb-exportbar .row-check {
  margin-top: 0;
  font-size: var(--fs-meta);
  color: var(--fg-2);
  white-space: nowrap;
}
.wb-exportbar .row-check:hover {
  color: var(--fg);
}
.xb-spec {
  flex: none;
  padding: 3px 9px;
  border-radius: var(--r-ui);
  background: color-mix(in srgb, var(--fg) 6%, transparent);
  font-size: var(--fs-meta);
  color: var(--fg-2);
  white-space: nowrap;
}
.xb-plan {
  flex: none;
  max-width: 200px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-meta);
  color: var(--fg-2);
}
.xb-cost {
  flex: 1;
  min-width: 120px;
  font-size: var(--fs-meta);
  color: var(--fg-3, var(--fg-2));
  text-align: right;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.xb-cta {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
}
.apply-inline {
  height: 34px;
  padding: 0 18px;
  border: none;
  border-radius: var(--r-ui);
  background: var(--c-accent);
  color: #221803;
  font-size: var(--fs-body);
  font-weight: 650;
  cursor: pointer;
}
.apply-inline:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.cancel-inline {
  height: 34px;
  padding: 0 14px;
  border: 1px solid var(--c-danger);
  border-radius: var(--r-ui);
  background: none;
  color: var(--c-danger);
  font-size: var(--fs-body);
  cursor: pointer;
}

/* ---------- 窄窗：回退为整页滚动，右栏折到下方 ---------- */
@media (max-width: 1180px) {
  .wb-page {
    height: auto;
    min-height: 100vh;
    overflow: visible;
  }
  .wb-layout {
    display: block;
    padding: 12px var(--sp-5) 0;
  }
  /* 工具栏允许换行：窄窗下「流程读数」和「视图/选片」各占一行，不挤成一团 */
  .wb-bar {
    flex-wrap: wrap;
    row-gap: 8px;
  }
  .wb-bar-acts {
    margin-left: auto;
  }
  /* 出片条随页面滚动（窄窗已不是固定工作区），左右留白跟内容区一致 */
  .wb-exportbar {
    margin: 10px var(--sp-5) 16px;
  }
  .wb-right {
    position: static;
    max-height: none;
    overflow: visible;
    margin-top: 14px;
  }
  .wb-right {
    display: block;
  }
  .rail-scroll {
    overflow: visible;
  }
  /* 窄窗没有「剩余高度」可分，给一个明确视口高度；必须先解掉 base 的 flex:1，
     否则 flex-basis:0 会压过 height，只剩 min-height。 */
  .wb-stage {
    flex: none;
    height: 56vh;
    min-height: 320px;
  }
  .wb-gridview {
    flex: none;
    height: 62vh;
  }
  /* 窄窗没有「剩余高度」可分：收起态改回一条横排小条（竖排标签在横条里读不出来） */
  .rail-mini,
  .wb-right.collapsed {
    flex-direction: row;
    align-items: center;
    height: auto;
    gap: 8px;
    padding: 4px 0;
  }
  .wb-right.collapsed :deep(.rail-stub) {
    flex: none;
    flex-direction: row;
    width: auto;
    height: 30px;
    padding: 0 12px;
    gap: 7px;
  }
  .wb-right.collapsed :deep(.stub-label) {
    writing-mode: horizontal-tb;
    letter-spacing: 0.08em;
  }
  /* 窄窗下步骤条的详情摘要不再挤在同行（保留步号与步名） */
  .stp-d {
    display: none;
  }
}
</style>
