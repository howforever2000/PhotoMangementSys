/**
 * 工作台「创意组合」步骤链 —— 纯计算层（FEAT-177 / FEAT-197）
 * ===================================================================
 * 职责只有一件事：**链条 ⇄ 执行计划** 的转换，以及围绕它的纯函数
 * （默认值、依赖排序、参数视图、摘要、配方导入）。
 *
 * 为什么单独一个文件：
 *   - 组件只负责画，store 只负责存；转换逻辑必须能被单测直接钉住
 *     （顺序错一步，后端 `pipeline.validate_plan` 会直接拒单）。
 *   - 链条的合法顺序由 `op_catalog.json` 的 `stage` / `requiresBefore` 决定，
 *     前端不在界面上给排序控件（本机算子是**全序**，人工排序没有合法自由度）。
 *
 * ## FEAT-197：每一步有自己的 uid
 *
 * 用户要「同一组件多次插入」（例如连做两次胶片模拟看叠加效果），所以 `op` 不再是
 * 唯一键 —— 每一步有稳定 `uid`，增删改一律按 uid 定位。连带影响：
 *   - `:key` 用 uid（用 op 会触发 Vue 重复 key）；
 *   - 单步微调的基线 / 「不处理」标记也按 uid 对齐；
 *   - 排序仍按 stage 稳定排序，同 stage 的多次插入保持用户插入顺序。
 *
 * 另外放开了算子来源：云端模型（美颜 / 滤镜迁移 / 云端超分）与本地组件都能进链条。
 * 预览只跑本机步（`preview.py` 会摘掉云端步并给提示），提交时云端步照常执行。
 *
 * 不发请求、不碰 store、不 import 任何组件。
 */
import recipesJson from "../../python/ai_studio/recipes.json" with { type: "json" };
import {
  OPS,
  TOOLS,
  defaultParams,
  opById,
  type OpSpec,
  type ParamSpec,
} from "./toolCatalog.ts";
import { AUTOGRADE_STYLES, CT_METHODS, UPSCALE_SCALES } from "./aiPresets.ts";
import { frameLayoutSummary } from "./frameLayout.ts";
import type { RunPlan } from "../types/ai";

/** 链条里的一步：稳定 uid + 算子 id + 是否启用 + 原始参数（与 catalog 同值域） */
export interface WbChainStep {
  /** 稳定 id：增删改与 UI key 都按它定位（允许同一算子出现多次） */
  uid: string;
  op: string;
  enabled: boolean;
  params: Record<string, number | string | boolean>;
}

/** 创意组合的步骤上限（与后端 `pipeline.MAX_STEPS` 同一口径） */
export const MAX_CHAIN_STEPS = 10;

/** uid 计数器：模块级自增，保证同一次会话内不重复（测试可预测） */
let uidSeq = 0;

function nextUid(op: string): string {
  uidSeq += 1;
  return `${op}#${uidSeq}`;
}

/** 有明确单位的参数按实际值呈现，其他滑杆保留 0~100 的百分比。 */
export interface ChainParamView {
  key: string;
  label: string;
  /**
   * `layout`：版式 JSON（加边框）—— 它不是给用户在这里改的参数，
   * 头行只显示摘要，正文给一个「回调加边框工具改」的按钮。
   */
  kind: "range" | "select" | "reference" | "layout";
  /** range */
  min: number;
  max: number;
  step?: number;
  slider: number;
  /** select 的可选项与当前值（字符串化，便于 v-model） */
  options: { value: string; label: string }[];
  value: string;
}

/**
 * 可进链条的原子组件。
 * 判据：catalog 里非 internal（内部算子不直接编排）。
 * 云端与本地一视同仁 —— 预览层会摘掉云端步并给提示，出片时照常执行。
 */
export function chainableOps(): OpSpec[] {
  return OPS.filter((o) => !o.internal);
}

/** 该算子是不是云端（决定「本机免费 / 按模型计费」文案与预览能力） */
export function isCloudOp(op: string): boolean {
  return opById(op)?.backend === "cloud";
}

/** 链条里是否存在云端步（费用文案、预览提示共用的判据） */
export function chainHasCloud(steps: WbChainStep[]): boolean {
  return steps.some((s) => s.enabled && isCloudOp(s.op));
}

export function opSpec(op: string): OpSpec | undefined {
  return opById(op);
}

/**
 * 算子所属的展示分组。分组声明在**工具**上（`op_catalog.json` 的 tools[].group），
 * 算子本身没有 group；链条按「影调与滤镜 / 人像 / 画质 / 创作」分组时走这里查。
 */
export function opGroup(op: string): string {
  return TOOLS.find((t) => t.op === op)?.group ?? opById(op)?.group ?? "utility";
}

export function opStage(op: string): number {
  return opById(op)?.stage ?? 0;
}

/**
 * 算子在界面上的名字。
 * 优先取「映射到这个算子的工具名」——用户认识的是工坊里那个入口（智能调色 / 胶片模拟 /
 * 本地美颜 / 画质增强），不是算子内部名（自适应调色 / 分区磨皮 / 本机超分）。
 */
export function opLabel(op: string): string {
  const tool = TOOLS.find((t) => t.op === op);
  return tool?.label ?? opById(op)?.label ?? op;
}

/** 单步默认值：直接取 catalog 的 default，不手抄 */
export function defaultStep(op: string): WbChainStep {
  const spec = opById(op);
  return {
    uid: nextUid(op),
    op,
    enabled: true,
    params: defaultParams(spec) as WbChainStep["params"],
  };
}

/** 按依赖 stage 升序（稳定排序，同 stage 保持原顺序 —— 同算子多次插入靠这个保序） */
export function sortChain(steps: WbChainStep[]): WbChainStep[] {
  return [...steps].sort((a, b) => opStage(a.op) - opStage(b.op));
}

/** 该算子还能再加几步（受总上限约束） */
export function canAddOp(steps: WbChainStep[]): boolean {
  return steps.length < MAX_CHAIN_STEPS;
}

/**
 * 加入一步：**允许同一算子多次插入**（各步 uid 不同）。
 * 插到依赖位（按 stage 稳定排序），所以用户不用管先后。
 */
export function insertOp(steps: WbChainStep[], op: string): WbChainStep[] {
  if (!canAddOp(steps)) return steps;
  return sortChain([...steps, defaultStep(op)]);
}

/** 按 uid 删除（不是按 op：同名算子只删被点的那一步） */
export function removeOp(steps: WbChainStep[], uid: string): WbChainStep[] {
  return steps.filter((s) => s.uid !== uid);
}

export function setEnabled(steps: WbChainStep[], uid: string, enabled: boolean): WbChainStep[] {
  return steps.map((s) => (s.uid === uid ? { ...s, enabled } : s));
}

/** 写一个参数（值域与 catalog 一致，不在此处换算滑杆） */
export function setParam(
  steps: WbChainStep[],
  uid: string,
  key: string,
  value: number | string | boolean,
): WbChainStep[] {
  return steps.map((s) => (s.uid === uid ? { ...s, params: { ...s.params, [key]: value } } : s));
}

/**
 * 当前顺序是否满足 requiresBefore（正常情况下永远成立，用于防御与测试）。
 * 与后端 `pipeline.validate_plan` 同一口径：按「前置算子的首次出现位置」判断，
 * 这样同名算子重复出现时判定依然正确。
 */
export function orderIssues(steps: WbChainStep[]): string[] {
  const firstPos = new Map<string, number>();
  steps.forEach((s, i) => {
    if (!firstPos.has(s.op)) firstPos.set(s.op, i);
  });
  const out: string[] = [];
  steps.forEach((s, i) => {
    for (const dep of opById(s.op)?.requiresBefore ?? []) {
      const j = firstPos.get(dep);
      if (j !== undefined && j > i) {
        out.push(`${opLabel(s.op)} 必须排在 ${opLabel(dep)} 之后`);
      }
    }
  });
  return out;
}

/**
 * 链条 → 受约束计划。
 * 只包含**启用**的步；`intent` 是给后端 critic 的一句话说明（不是提示词）。
 */
export function chainPlan(steps: WbChainStep[]): RunPlan {
  return {
    intent: chainSummary(steps),
    steps: sortChain(steps.filter((s) => s.enabled)).map((s) => ({
      op: s.op,
      params: { ...s.params },
    })),
  };
}

/** 计划里是否有可以提交的步 */
export function planRunnable(steps: WbChainStep[]): boolean {
  return steps.some((s) => s.enabled);
}

/* ---------------- 参数视图（滑杆统一 0~100） ---------------- */

const RANGE_MAX_RAW = 1;

/**
 * 内置胶片风格的 id → 中文名。
 * 单一真相源：步骤链与单步微调共用这一份；id 与 `python/ai_studio/film_styles.NEW_STYLES` 对齐。
 * `local_film.lut` 在 `op_catalog.json` 里只有 id 枚举、没有中文标签，标签只在前端。
 *
 * 只列这 6 套参数化风格。老 .cube 风格（provia / velvia / astia / classic_chrome /
 * classic_neg / eterna / nostalgic_neg / kodak_2383）已从 catalog 的 `values` 里下线，
 * 后端用 `film_styles.ALIASES` 把它们映射到性格最接近的新风格，所以老计划仍能出片；
 * 前端这边只需要把「下拉里没有的旧 id」原样留住、不篡改用户存的参数（见下方枚举分支）。
 *
 * 命名口径：主名用**最易懂的中文**，品牌 / 型号放 `sub`（副标题）。用户不需要认识
 * Provia / Portra / CLASSIC CHROME 这些缩写 —— 看到「自然 / 人像 / 青橙 / 纪实 / 复古」就能选。
 */
const FILM_LUTS: { value: string; label: string; sub: string }[] = [
  { value: "provia_base", label: "富士自然", sub: "Provia 基准 · 通透耐看" },
  { value: "portra400", label: "暖调人像", sub: "柯达 Portra 400 · 肤质柔和" },
  { value: "teal_orange", label: "电影青橙", sub: "红橙 / 绿黄 / 蓝青" },
  { value: "cc_chrome", label: "经典纪实", sub: "富士 CLASSIC CHROME · 低饱和、硬朗" },
  { value: "nc_neg", label: "复古胶片", sub: "富士 CLASSIC Neg. · 色彩浓、层次深" },
  { value: "jp_fresh", label: "日系清新", sub: "日系清透胶片 · 通透空气感" },
];

/** 枚举标签：复用 aiPresets 的既有表，不另抄一份 */
function enumOptions(op: string, key: string): { value: string; label: string }[] {
  if (op === "scene_relight" && key === "remove_original") {
    return [{ value: "off", label: "自然受光" }, { value: "on", label: "均衡补光" }];
  }
  if (op === "scene_relight" && key === "subject_light") {
    return [{ value: "auto", label: "自动" }, { value: "off", label: "关闭" }];
  }
  if (op === "scene_relight" && key === "auto_align") {
    return [{ value: "on", label: "自动对齐" }, { value: "off", label: "手动设定" }];
  }
  if (op === "depth_bokeh" && key === "shape") {
    return [{ value: "circle", label: "圆形" }, { value: "hexagon", label: "六边形" }];
  }
  if (op === "depth_bokeh" && key === "subject_protect") {
    return [{ value: "on", label: "开启" }, { value: "off", label: "关闭" }];
  }
  if (op === "local_film" && key === "lut") {
    return FILM_LUTS.map((o) => ({ value: o.value, label: o.label }));
  }
  if (op === "auto_grade" && key === "style") {
    return AUTOGRADE_STYLES.map((o) => ({ value: o.value, label: o.label }));
  }
  if ((op === "local_upscale" || op === "upscale") && key === "scale") {
    return UPSCALE_SCALES.map((o) => ({ value: String(o.value), label: o.label }));
  }
  if (op === "color_transfer" && key === "method") {
    return CT_METHODS.map((o) => ({ value: o.value, label: o.label }));
  }
  if (op === "beauty" && key === "style") {
    return [
      { value: "natural", label: "自然" },
      { value: "crisp", label: "清晰" },
      { value: "film", label: "胶片" },
    ];
  }
  if (op === "beauty" && key === "level") {
    return [
      { value: "light", label: "轻" },
      { value: "medium", label: "中" },
      { value: "strong", label: "强" },
    ];
  }
  if (op === "style_transfer" && key === "mode") {
    return [
      { value: "autograde", label: "一句话调色" },
      { value: "transfer", label: "按参考图迁移" },
    ];
  }
  return [];
}

/**
 * raw → 滑杆（0~100）。
 *
 * FEAT-206：开始尊重 `spec.min` —— 旧实现写死 `n / max * 100`，隐含「min 恒为 0」，
 * 所有既有参数（min:0）结果不变；但独立自然饱和度是**双向值域**（-0.25~+0.25），
 * 中性值 0 必须落在滑条**中间 50**（用户口径：不是压在最左的 0），否则
 * 「往右拉才加饱和、往左没东西」且默认位置看起来像「已经减到底」。
 */
function rawToSlider(spec: ParamSpec, raw: unknown): number {
  const n = typeof raw === "number" ? raw : Number(raw);
  if (spec.unit) return Number.isFinite(n) ? n : Number(spec.default);
  if (!Number.isFinite(n)) return 100;
  const min = spec.min ?? 0;
  const max = spec.max ?? RANGE_MAX_RAW;
  const span = max - min || 1;
  return Math.max(0, Math.min(100, Math.round(((n - min) / span) * 100)));
}

function sliderToRaw(spec: ParamSpec, slider: number): number {
  const min = spec.min ?? 0;
  const max = spec.max ?? RANGE_MAX_RAW;
  if (spec.unit) return Math.max(min, Math.min(max, slider));
  const span = max - min || 1;
  const v = min + (Math.max(0, Math.min(100, slider)) / 100) * span;
  return Math.round(v * 1000) / 1000;
}

/**
 * 版式步的摘要文案：空版式时各算子的兜底说法不同 —— 加边框落「默认白边」
 * （后端 parse_layout 兜底），拼图落「默认四宫格」（FEAT-274，`op_collage` 兜底）。
 */
export function layoutSummaryOf(op: string, raw: string): string {
  const fallback = op === "collage" ? "默认四宫格（当前张 + 托盘前 3 张）" : "默认白边（底部带拍摄参数）";
  return frameLayoutSummary(raw, fallback);
}

/** 某一步在界面上要渲染的参数列表（顺序即 catalog 声明顺序；`hidden` 的契约参数不渲染） */
export function paramViews(step: WbChainStep): ChainParamView[] {
  const spec = opById(step.op);
  if (!spec) return [];
  return Object.entries(spec.params).flatMap(([key, p]) => {
    if (p.hidden) return [];
    // 版式 JSON（加边框 / 拼图，FEAT-274）：界面不展示原 JSON —— 2KB 的大括号对用户
    // 是噪声，这里只给一句「几张图几个字」的摘要；改版式回对应工具（那里有真画布）。
    // 按「参数名是 layout」判定而不是写死算子 id：新加带版式的算子自动获得同款交互。
    if (key === "layout") {
      return {
        key,
        label: p.label,
        kind: "layout" as const,
        min: 0,
        max: 100,
        slider: 0,
        options: [],
        value: layoutSummaryOf(step.op, String(step.params[key] ?? "")),
      };
    }
    if (p.type === "enum") {
      const opts = enumOptions(step.op, key);
      const raw = String(step.params[key] ?? p.default);
      // 老链条里可能还带着已下线的风格 id（例如 `velvia`，它会由后端 ALIASES 映射到新风格）：
      // options 里没有它时补一个占位，否则 <select> 会显示成空白，用户以为参数丢了。
      // 这里**故意不自动改写**成映射后的新 id —— 一保存就把用户原本选的风格永久换掉，
      // 而映射关系属于后端策略（以后可能调整），前端不应把它固化进用户的方案。
      const options =
        opts.length && !opts.some((o) => o.value === raw)
          ? [{ value: raw, label: `${raw}（旧版，自动映射）` }, ...opts]
          : opts;
      return {
        key,
        label: p.label,
        kind: "select" as const,
        min: 0,
        max: 100,
        slider: 0,
        options,
        value: raw,
      };
    }
    if (p.type === "range") {
      return {
        key,
        label: p.label,
        kind: "range" as const,
        min: p.unit ? p.min ?? 0 : 0,
        max: p.unit ? p.max ?? RANGE_MAX_RAW : 100,
        step: p.unit ? p.step : 1,
        slider: rawToSlider(p, step.params[key] ?? p.default),
        options: [],
        value: rangeText(step, key),
      };
    }
    // 参考图路径：界面上渲染成「选择参考图」按钮，不是只读文本
    if (p.type === "string" && key === "reference_path") {
      return {
        key,
        label: p.label,
        kind: "reference" as const,
        min: 0,
        max: 100,
        slider: 0,
        options: [],
        value: String(step.params[key] ?? p.default),
      };
    }
    // 其余 bool / string 参数按只读文本展示（云端算子的说明性字段）
    return {
      key,
      label: p.label,
      kind: "select" as const,
      min: 0,
      max: 100,
      slider: 0,
      options: [],
      value: String(step.params[key] ?? p.default),
    };
  });
}

/** 滑杆值 → 写回参数（有单位时直接按实际值写回） */
export function applySlider(step: WbChainStep, key: string, slider: number): WbChainStep["params"] {
  const spec = opById(step.op)?.params[key];
  if (!spec) return step.params;
  return { ...step.params, [key]: sliderToRaw(spec, slider) };
}

/** 参数值 → 滑杆位置（用于初值） */
export function sliderOf(step: WbChainStep, key: string): number {
  const spec = opById(step.op)?.params[key];
  if (!spec) return 0;
  return rawToSlider(spec, step.params[key] ?? spec.default);
}

/** 面板和步骤摘要使用相同读数，光圈按摄影习惯把 f/ 放在数字前面。 */
function rangeText(step: WbChainStep, key: string): string {
  const unit = opById(step.op)?.params[key]?.unit ?? "%";
  const value = sliderOf(step, key);
  return unit === "f/" ? `f/${value}` : `${value}${unit}`;
}

/**
 * 下拉选出来的字符串 → catalog 里的真实枚举值（`local_upscale.scale` 是数字 2/4，
 * 直接传 "2" 会被后端当字符串，夹取时静默回落默认值）。
 */
export function coerceEnum(op: string, key: string, raw: string): number | string {
  const spec = opById(op)?.params[key];
  const hit = (spec?.values ?? []).find((v) => String(v) === raw);
  return hit ?? raw;
}

/** 枚举参数的显示名 */
export function enumText(step: WbChainStep, key: string): string {
  const spec = opById(step.op)?.params[key];
  if (!spec) return "";
  const raw = String(step.params[key] ?? spec.default);
  return enumOptions(step.op, key).find((o) => o.value === raw)?.label ?? raw;
}

/* ---------------- 文案 ---------------- */

/**
 * 步骤摘要：界面上每一步右侧那行小字。
 * 只取前两个 range 参数，枚举单独处理（换滤镜比滑杆更值得先说）。
 * `hidden` 的枚举仍要显示（方法名是有效信息），`hidden` 的滑条/开关不占名额。
 */
export function stepSummary(step: WbChainStep): string {
  const parts: string[] = [];
  const spec = opById(step.op);
  if (!spec) return "";
  // 带版式的步（加边框 / 拼图）：版式是几 KB 的 JSON，不适合直接展示 —— 用一句摘要代替
  if (spec.params.layout) return layoutSummaryOf(step.op, String(step.params.layout ?? ""));
  for (const [key, p] of Object.entries(spec.params)) {
    if (p.type === "enum") {
      const t = enumText(step, key);
      if (t) parts.push(t);
      continue;
    }
    if (p.hidden) continue;
    if (p.type === "range" && parts.length < 2) {
      parts.push(`${p.label} ${rangeText(step, key)}`);
    }
  }
  return parts.join(" · ");
}

/**
 * 整条链的一句话（用作 plan.intent 与界面提示）。
 * 同名算子多次出现时各自列一遍 —— 用户要看到「跑了两遍」这件事。
 */
export function chainSummary(steps: WbChainStep[]): string {
  const list = sortChain(steps.filter((s) => s.enabled));
  return list.length ? list.map((s) => opLabel(s.op)).join(" → ") : "自定义组合";
}

/* ---------------- 从配方起步 ---------------- */

interface RecipeLite {
  id: string;
  label: string;
  steps: Array<{ op: string; params?: Record<string, number | string | boolean | boolean> }>;
}

export const RECIPES: RecipeLite[] = (recipesJson as unknown as { recipes: RecipeLite[] }).recipes;

export function recipeById(id: string): RecipeLite | undefined {
  return RECIPES.find((r) => r.id === id);
}

/**
 * 配方 → 链条：配方本来就是「别人配好的步骤链」，所以可以直接接着改。
 * 参数用配方里的值（不是 catalog 默认值），否则「从配方起步」就等于什么都没带过来。
 */
export function chainFromRecipe(id: string): WbChainStep[] {
  const r = recipeById(id);
  if (!r) return [];
  return sortChain(
    r.steps.map((s) => ({
      uid: nextUid(s.op),
      op: s.op,
      enabled: true,
      params: { ...(defaultStep(s.op).params as Record<string, number | string | boolean>), ...(s.params ?? {}) },
    })),
  );
}

/* ---------------- 单步微调：基线 / 差量覆盖 / 复位 ---------------- */

/** 深拷贝一份链条：微调基线必须与用户正在编辑的那份互不共享 params 对象。 */
export function cloneSteps(steps: WbChainStep[]): WbChainStep[] {
  return steps.map((s) => ({ uid: s.uid, op: s.op, enabled: s.enabled, params: { ...s.params } }));
}

/**
 * 只把**用户改过**的参数抽成后端 `paramsOverride` 形状 `{op:{key:value}}`。
 *
 * 为什么不整条计划重发：配方里可能含后端会夹取/补默认的参数，整发等于替后端做决定；
 * 只发改动项则「没动过 = 完全走配方原值」，与后端 `apply_overrides` 的语义一致。
 * 基线里没有的键也算改动（未来 catalog 新增参数不会丢）。
 *
 * 按 uid 对齐基线（同名算子各算各的），但输出仍按 op 汇总成后端口径；
 * 同名算子多次出现时后写覆盖先写 —— 配方本身不含重复算子，这是已知边界。
 */
export function paramsOverride(
  steps: WbChainStep[],
  base: WbChainStep[],
): Record<string, Record<string, number | string | boolean>> {
  const baseMap = new Map(base.map((s) => [s.uid, s.params]));
  const out: Record<string, Record<string, number | string | boolean>> = {};
  for (const s of steps) {
    const before = baseMap.get(s.uid);
    for (const [key, value] of Object.entries(s.params)) {
      if (before && before[key] === value) continue;
      (out[s.op] ??= {})[key] = value;
    }
  }
  return out;
}

/**
 * 复位：传 `uid` 只复位那一步，否则全部复位。参数与启用状态都回到基线。
 * 复位不是「删掉这一步」，而是回到进入微调时冻结的配方默认值。
 */
export function restoreTune(steps: WbChainStep[], base: WbChainStep[], uid?: string): WbChainStep[] {
  const baseMap = new Map(base.map((s) => [s.uid, { enabled: s.enabled, params: s.params }]));
  return steps.map((s) => {
    if (uid && s.uid !== uid) return s;
    const before = baseMap.get(s.uid);
    return before ? { ...s, enabled: before.enabled, params: { ...before.params } } : s;
  });
}

/* ---------------- 单参数「不处理」 ---------------- */

/** 扁平键：`uid.key` → 是否不处理（按步定位，同名算子互不干扰） */
export type TuneOff = Record<string, boolean>;

export const tuneOffKey = (uid: string, key: string): string => `${uid}.${key}`;

/**
 * 「不处理」→ 真正下发到计划里的步骤。
 *
 * 语义（与界面一致）：
 *   - **滑杆（range）**：不设单独开关，拉到中性值就是不做 —— 既有可调 range 全部
 *     以 0 为中性（调色力度 / 胶片强度 / 颗粒 / 暗角 / 瘦脸 / 大眼 / 磨皮）；
 *     FEAT-206 起自然饱和度是**双向值域**（-0.25~+0.25），中性 0 落在滑条中间 50。
 *     0 只是一个普通参数值，因此数值参数不会让步骤消失；
 *   - **下拉（enum）**：LUT / 风格没有中性值，选「不处理」→ 整步不参与；
 *   - bool/string 当前算子族没有可调项，保持原值。
 *
 * 只返回启用中的步骤；排序交给 `tunePlan`。
 */
export function effectiveTuneSteps(steps: WbChainStep[], off: TuneOff): WbChainStep[] {
  const out: WbChainStep[] = [];
  for (const s of steps) {
    if (!s.enabled) continue;
    const spec = opById(s.op);
    const skipStep = Object.entries(spec?.params ?? {}).some(
      ([key, p]) => p.type === "enum" && Boolean(off[tuneOffKey(s.uid, key)]),
    );
    if (!skipStep) out.push({ ...s, params: { ...s.params } });
  }
  return out;
}

/**
 * 微调步骤 + 不处理标记 → 配方执行计划（与后端 `options.plan` 同形）。
 * 只要存在不处理标记，页面就改发这条计划；全都不处理时 steps 为空，由入口层拦下。
 */
export function tunePlan(steps: WbChainStep[], off: TuneOff, intent = ""): RunPlan {
  return {
    intent,
    steps: sortChain(effectiveTuneSteps(steps, off)).map((s) => ({
      op: s.op,
      params: { ...s.params },
    })),
  };
}
