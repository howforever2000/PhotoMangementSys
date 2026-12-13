/**
 * AI 修图工作台 store（独立视图 · FEAT-160 系列 / FEAT-177 重构）
 * ===================================================================
 * 只服务 `/workshop/workbench` 这个**独立视图**，与原有创意工坊（`workshopUi`）分开：
 *   - 创意工坊是「选工具 → 对一组图做一次加工」的工具台，输入是共享托盘；
 *   - 工作台是「导入一批图 → 逐图套用同一修图方案 → 前后对比 → 导出并入册」的
 *     批处理空间，需要的是**每张图各自的状态**（待处理/处理中/完成/失败），
 *     这是托盘那种 `string[]` 表达不了的。
 *
 * 为什么状态放 Pinia 而不是组件局部 ref：`App.vue` 的 `<router-view/>` 没有
 * keep-alive，离开 `/workshop/workbench` 组件即销毁；把工作集、方案、输出设置
 * 提到 store，切去相册看一眼再回来，选好的照片和进度都还在（与 `workshopUi`
 * 同一考量）。
 *
 * FEAT-177 的两处结构性调整：
 *   ① 出片方式从「配方 / AI / 本地增强（再选 7 个工具之一）」改成
 *      「配方 / 模型理解 / 创意组合（步骤链）」，本地工具不再是并列选项；
 *   ② 输出目录只留一个：`outputDir` 既是产物落盘处，也是「创意工坊」相册的
 *      指向目录。原 `albumDir` 与它并列，导致用户要选两次、且漏选时
 *      「自动导入」会静默失效。
 *
 * ## 滑条跨会话记忆（FEAT-2xx）
 *
 * 三类滑条要「刷新后还在」：模型理解的强度 / 步数、单步微调的按配方滑条、
 * 创意组合的按算子滑条。为什么放在 store 而不是三个面板组件里：
 *   - `WorkbenchTune` / `WorkbenchSteps` 的纪律是「纯展示 + 事件」，把读写
 *     localStorage 塞进去会直接破坏它（它们连 props 都不改，更别说碰存储）；
 *   - 记忆要跟「当前配方 / 当前链条」这个 store 状态对齐，面板拿不到全貌；
 *   - 面板切走即卸载，卸载钩子不可靠；store 是单例，生命周期与页面一致。
 *
 * 分工：`utils/workbenchMemory.ts` 只做读/写/校验（纯函数），`utils/toolParamsMemory.ts`
 * 负责强度/步数那一份（既有白名单 `workbench_ai`），本文件只做**接线与防抖**。
 */
import { defineStore } from "pinia";
import { effectScope, watch } from "vue";
import { baseName } from "../utils/pathParts";
import { opById } from "../utils/toolCatalog";
import {
  cloneSteps,
  insertOp,
  paramsOverride,
  recipeById,
  removeOp,
  restoreTune,
  setEnabled,
  setParam,
  tuneOffKey,
  tunePlan as buildTunePlan,
  chainFromRecipe,
  type TuneOff,
  type WbChainStep,
} from "../utils/workbenchPlan";
import {
  clearToolParams,
  differsFromDefaults,
  loadToolParams,
  saveToolParams,
} from "../utils/toolParamsMemory";
import {
  fieldKeyOf,
  loadWorkbenchParams,
  saveWorkbenchParams,
  splitFieldKey,
  stepKeyOf,
  type WorkbenchScalar,
} from "../utils/workbenchMemory";
import { targetItems } from "../utils/workbenchScope";
import { loadRailLayout, saveRailLayout } from "../utils/railLayout";
import {
  mergeChainSteps,
  syncChainSteps,
  withStepParams,
} from "../utils/workbenchChainOps";

/* ==================================================================
 * 记忆接入：常量与纯辅助（都在 store 外面，一眼可辨哪些是管道）
 * ================================================================== */

/** 模型理解引擎的默认强度 / 步数（与界面滑条范围一致：0~100 / 1~30） */
const AI_PARAMS_DEFAULTS = { strength: 64, renderSteps: 1 };
const AI_PARAMS_CLAMP = { strength: [0, 100] as const, renderSteps: [1, 30] as const };

/**
 * 手工搭的链条（不从配方起步）用的记忆桶。
 *
 * 为什么需要它：`saveWorkbenchParams` 的桶 id 就是键，空串会把「配方起步的链」
 * 与「手搭的链」混成一桶互相串值。
 */
const CHAIN_SOLO_BUCKET = "__chain__";

/**
 * 停手多久后写盘。
 *
 * 拖滑条会连续触发几十次 `input`：每次写 localStorage 是同步 IO，又会把整份
 * JSON 反复序列化，拖起来会发涩。300ms 足够「停手即记住」；离散动作（复位 / 删步）
 * 不走防抖，直接落盘（删掉的键必须马上从记录里消失）。
 */
const MEMORY_SAVE_DEBOUNCE_MS = 300;

type MemorySlot = "ai" | "tune" | "chain";

/** store 里参与记忆的字段（结构化类型：action 里的 `this` 天然满足） */
interface MemoryTarget {
  strength: number;
  renderSteps: number;
  chain: WbChainStep[];
  chainBase: WbChainStep[];
  chainRecipeId: string;
  tuneSteps: WbChainStep[];
  tuneBase: WbChainStep[];
  tuneRecipeId: string;
}

/**
 * 每个 store 实例的管道状态（计时器 + 是否已装 watch）。
 * 不进 Pinia state：这是运行时管道，不是业务数据，塞进 state 只会被 devtools 反复序列化。
 */
interface MemoryRuntime {
  bound: boolean;
  timers: Partial<Record<MemorySlot, ReturnType<typeof setTimeout>>>;
}
const runtimes = new WeakMap<object, MemoryRuntime>();

function runtimeOf(store: object): MemoryRuntime {
  let rt = runtimes.get(store);
  if (!rt) {
    rt = { bound: false, timers: {} };
    runtimes.set(store, rt);
  }
  return rt;
}

/**
 * 步骤 → 记忆键（`算子名#同名序号`）。
 *
 * 为什么不用 uid：uid 是 `op#模块级自增号`（见 utils/workbenchPlan.ts），跨会话会变，
 * 存进记忆就等于「刷新一次全错位」。链条顺序由 catalog 的 stage 全序决定，
 * 所以「第几个该算子」在跨会话之间是稳定的。
 */
function stepKeysOf(steps: WbChainStep[]): Map<string, string> {
  const seen = new Map<string, number>();
  const out = new Map<string, string>();
  for (const s of steps) {
    const n = seen.get(s.op) ?? 0;
    seen.set(s.op, n + 1);
    out.set(s.uid, stepKeyOf(s.op, n));
  }
  return out;
}

/** 这个参数值不值得记：只要滑条（range）与下拉（enum） */
function isMemorizableParam(op: string, key: string): boolean {
  const spec = opById(op)?.params[key];
  return spec?.type === "range" || spec?.type === "enum";
}

/** 把记忆叠到步骤上（键对齐 `stepKeysOf`；记忆层已校验值域，这里只按 uid 铺值） */
function applyMemo(steps: WbChainStep[], memo: Record<string, WorkbenchScalar>): WbChainStep[] {
  const keys = stepKeysOf(steps);
  const byStep = new Map<string, Record<string, WorkbenchScalar>>();
  for (const [field, value] of Object.entries(memo)) {
    const parts = splitFieldKey(field);
    if (!parts) continue;
    const patch = byStep.get(parts.stepKey) ?? {};
    patch[parts.paramKey] = value;
    byStep.set(parts.stepKey, patch);
  }
  return steps.map((s) => {
    const patch = byStep.get(keys.get(s.uid) ?? "");
    if (!patch) return s;
    const params = { ...s.params };
    for (const [key, value] of Object.entries(patch)) {
      // 参数在当前 catalog 里不存在 / 已不是滑条（配方改过字段名）→ 不铺，让它保持基线
      if (key in params && isMemorizableParam(s.op, key)) params[key] = value;
    }
    return { ...s, params };
  });
}

/**
 * 步骤 vs 基线 → 记忆里该存的那份差量。
 *
 * 为什么只存差量而不是整份参数：
 *   - 复位 = 回配方基线，差量自然变空，记录也随之消失（存整份的话复位后又会写回基线，
 *     「下次进来还是旧值」）；
 *   - 配方基线将来改了，差量仍然语义正确，而整份会把旧基线钉死。
 */
function diffOf(steps: WbChainStep[], base: WbChainStep[]): Record<string, WorkbenchScalar> {
  const keys = stepKeysOf(steps);
  const baseMap = new Map(base.map((s) => [s.uid, s.params]));
  const out: Record<string, WorkbenchScalar> = {};
  for (const s of steps) {
    const before = baseMap.get(s.uid);
    const stepKey = keys.get(s.uid) ?? "";
    if (!stepKey) continue;
    for (const [key, value] of Object.entries(s.params)) {
      if (before && before[key] === value) continue;
      if (!isMemorizableParam(s.op, key)) continue;
      out[fieldKeyOf(stepKey, key)] = value;
    }
  }
  return out;
}

/** 当前链条的记忆桶：配方起步的是配方 id，手工搭的用独立桶 */
function chainBucketOf(store: MemoryTarget): string {
  return store.chainRecipeId || CHAIN_SOLO_BUCKET;
}

/* ---------------- 落盘（三份各管各的） ---------------- */

/** 强度 / 步数：走既有白名单 `workbench_ai`；全默认时清记录（不留「进来过就算记住」的空条目） */
function saveAiParams(store: MemoryTarget): void {
  const values = { strength: store.strength, renderSteps: store.renderSteps };
  if (differsFromDefaults("workbench_ai", values, AI_PARAMS_DEFAULTS)) {
    saveToolParams("workbench_ai", values);
  } else {
    clearToolParams("workbench_ai");
  }
}

function saveTuneMemo(store: MemoryTarget): void {
  if (!store.tuneRecipeId) return;
  saveWorkbenchParams(store.tuneRecipeId, { tune: diffOf(store.tuneSteps, store.tuneBase) });
}

function saveChainMemo(store: MemoryTarget): void {
  saveWorkbenchParams(chainBucketOf(store), { chain: diffOf(store.chain, store.chainBase) });
}

const SAVERS: Record<MemorySlot, (store: MemoryTarget) => void> = {
  ai: saveAiParams,
  tune: saveTuneMemo,
  chain: saveChainMemo,
};

/** 停手 300ms 后落盘（拖滑条时用） */
function scheduleSave(store: MemoryTarget, slot: MemorySlot): void {
  const rt = runtimeOf(store);
  const pending = rt.timers[slot];
  if (pending !== undefined) clearTimeout(pending);
  rt.timers[slot] = setTimeout(() => {
    delete rt.timers[slot];
    SAVERS[slot](store);
  }, MEMORY_SAVE_DEBOUNCE_MS);
}

/** 立刻落盘（离散动作用）：先取消待写的定时器，避免同一份数据写两次 */
function flushSave(store: MemoryTarget, slot: MemorySlot): void {
  const rt = runtimeOf(store);
  const pending = rt.timers[slot];
  if (pending !== undefined) {
    clearTimeout(pending);
    delete rt.timers[slot];
  }
  SAVERS[slot](store);
}

/** 只取消、不写（删步时用：待写的那份已失效） */
function cancelPendingSave(store: MemoryTarget, slot: MemorySlot): void {
  const rt = runtimeOf(store);
  const pending = rt.timers[slot];
  if (pending !== undefined) {
    clearTimeout(pending);
    delete rt.timers[slot];
  }
}

/**
 * 装持久化接线（每个 store 实例一次）：强度 / 步数的改动走防抖写盘。
 *
 * 为什么用 watch 而不是在视图的 `@input` 里调：滑条在视图里是 `v-model.number`，
 * 视图只应该「绑值」；而这两个字段只有这一个入口，在 store 里盯住它最省事，
 * 视图侧零改动。链条 / 微调走 action，各自在 action 里排防抖。
 *
 * 为什么套一层 `effectScope(true)`（detached）：store 通常是在页面 setup 里第一次
 * 用到的，普通 watch 会绑到**那个组件**的作用域，页面一离开 watcher 就被停了；
 * 而 store 是单例、下次回来不会重建 → 第二次进工作台起就不再记强度/步数了。
 * 脱钩后生命周期跟着 store，而不是跟着首次打开它的那个页面。
 */
function attachMemory(store: MemoryTarget): void {
  const rt = runtimeOf(store);
  if (rt.bound) return;
  rt.bound = true;
  effectScope(true).run(() => {
    watch(
      () => [store.strength, store.renderSteps] as const,
      () => scheduleSave(store, "ai"),
      // 同步触发：默认的微任务时机下，「改完值立刻卸载 / 关窗口」时回调还没跑，
      // 于是根本没人排这个防抖 → 最后一次改动直接丢。回调本身只设一个定时器，开销可忽略。
      { flush: "sync" },
    );
  });
}

/** 有没有在等写（视图卸载时据此补落，见 AiWorkbench.vue） */
function hasPendingSave(store: MemoryTarget, slot: MemorySlot): boolean {
  return runtimeOf(store).timers[slot] !== undefined;
}

export type WbItemStatus = "idle" | "queued" | "running" | "done" | "failed";

/**
 * 出片方案（FEAT-177 / FEAT-197）：
 *   - recipe ：现成配方（懒人主路径，与创意工坊「一键出片」同一条链路）
 *   - ai     ：模型理解意图后规划步骤（语言模型 + 文生图模型，按调用计费）
 *   - chain  ：创意组合原子组件（本机 + 云端都能插，同名组件可重复，最多 10 步）
 * 三者共用同一套「导入 → 群图状态 → 前后对比 → 导出并配册」流程。
 */
export type WbEngine = "recipe" | "ai" | "chain";

export interface WbItem {
  /** 原图绝对路径（唯一键） */
  path: string;
  /** 文件名（列表显示） */
  name: string;
  status: WbItemStatus;
  /** 该图进度 0~100 */
  progress: number;
  /** 修图产物路径（done 后由作业 outputs 回填） */
  outputPath?: string;
  /** 失败原因 */
  error?: string;
}

/**
 * 样片两阶段状态机（FEAT-174，workshop-positioning.md 修订记录）：
 *   idle     —— 主路径：不点「先看样片」就没有任何面板，≤3 次点击出片不变
 *   picking  —— 自选样片：中栏点缩略图勾选，张数不限
 *   sampling —— 样片作业跑着
 *   tuning   —— 样片出来了，参数就地可调（改完即时预览）
 *   applying —— 「应用到全部」跑全量（带 paramsOverride / plan）
 * 主路径（直接点「批量套用」）完全绕过这台状态机，两者互不阻塞。
 */
export type WbSamplePhase = "idle" | "picking" | "sampling" | "tuning" | "applying";

interface WbState {
  items: WbItem[];
  /** 已勾选的图片路径 */
  selected: string[];
  /** 本次批量作业覆盖的图片路径（作业回调据此回填状态） */
  runningBatch: string[];
  /* ---------------- 方案 ---------------- */
  engine: WbEngine;
  /** 配方引擎：配方 id（与 recipes.json 同源） */
  recipeId: string;
  /** 创意组合：步骤链（顺序由依赖决定，见 utils/workbenchPlan） */
  chain: WbChainStep[];
  /**
   * 链条的「记忆基线」：每次从配方 / 单个算子重建链条时冻结一份。
   * 判「滑条改了没有」与存差量都靠它（与单步微调的 tuneBase 同一口径）。
   */
  chainBase: WbChainStep[];
  /** 链条的记忆桶：从配方起步就是配方 id，手工搭的是 `__chain__`（空串会让两者串值） */
  chainRecipeId: string;
  /* ---------------- AI 引擎 ---------------- */
  /** 修图意图（一句话） */
  prompt: string;
  /** 强度 0~100（进入规划提示词的补充要求） */
  strength: number;
  /** 是否做一轮反思自检（免费本地 critic + 云端复核，不改出图质量） */
  reflect: boolean;
  /** 反思轮次（界面固定 1；保留字段供旧作业 / 接口兼容） */
  rounds: number;
  /** 文生图采样步数（FEAT-197：界面「步数」；默认 1，不写进请求体） */
  renderSteps: number;
  /** 影调风格预设 id（FEAT-198；空串 = 不追加风格） */
  styleId: string;
  /** 上采样：默认不勾（每张多一次云端调用） */
  upsample: boolean;
  /** 上采样倍率：2 或 4（4 由「2× 跑两遍」实现） */
  upsampleScale: number;
  /* ---------------- 输出 ---------------- */
  /** 输出目录：产物写到这里；「创意工坊」相册也指向这里 */
  outputDir: string;
  /** 导出后自动导入「创意工坊」相册 */
  autoImport: boolean;
  /* ---------------- 样片两阶段（FEAT-174 / FEAT-177） ---------------- */
  samplePhase: WbSamplePhase;
  /** 样片路径（自选不限张数；与 items 同源，仅用于作业提交） */
  samplePaths: string[];
  /** 样片是自动等距抽的还是用户自选的（决定提示文案） */
  sampleAuto: boolean;
  /* ---------------- 单步微调（FEAT-180） ---------------- */
  /** 配方步骤 + 当前微调参数（catalog 值域；与 op_catalog.json 同源） */
  tuneSteps: WbChainStep[];
  /** 进入微调时冻结的配方默认值：判「改了没有」与复位都靠它 */
  tuneBase: WbChainStep[];
  /** 下拉参数的「不处理」：`op.key` → true（枚举没有中性值，整步不参与；滑杆不用标记） */
  tuneOff: TuneOff;
  /** 当前微调绑定的配方 id：只有换配方才重建基线，切页面回来不冲掉用户改动 */
  tuneRecipeId: string;
  /* ---------------- 工作区视图（FEAT-180） ---------------- */
  /** 中栏视图：单张三段对比 / 选片网格 */
  viewMode: "loupe" | "grid";
  /** 左右栏折叠（LR 式收纳，只留一条窄轨）*/
  leftRailCollapsed: boolean;
  rightRailCollapsed: boolean;
  /**
   * 专注模式：两侧栏**临时**一起收起，画布吃满整宽（对应 LR 的 Tab 隐藏面板）。
   *
   * 为什么是第三个字段而不是「把左右两个都置 true」：
   *   - 退出专注要能**还原用户原来的收纳形状** —— 用户可能本来就收着右栏，
   *     专注结束时不该把它展开；
   *   - 它是一次性的临时动作，**不落盘**（见 utils/railLayout.ts 的说明）。
   */
  focusMode: boolean;
}

export const useWorkbenchStore = defineStore("workbench", {
  state: (): WbState => {
    /* 强度 / 步数从记忆里读：刷新页面后仍是上次调好的值，而不是回默认（滑条在视图里
       直接 v-model 绑这两项，所以初始化必须在这里做，视图只绑值）。 */
    const ai = loadToolParams("workbench_ai", AI_PARAMS_DEFAULTS, { clamp: AI_PARAMS_CLAMP });
    /* 两侧栏的折叠状态跨会话记住：习惯全屏看对比图的用户不必每次进来先收一遍。
       与滑条同一口径 —— 读失败一律回展开（记忆是增强，不该挡住出片）。 */
    const rails = loadRailLayout();
    /* 初始链条与「从配方起步」同源：基线是配方原值，展示的链叠上用户上次的改动 */
    const chainInitial = chainFromRecipe("film");
    return {
      items: [],
      selected: [],
      runningBatch: [],
      engine: "recipe",
      recipeId: "natural",
      chain: applyMemo(cloneSteps(chainInitial), loadWorkbenchParams("film").chain),
      chainBase: cloneSteps(chainInitial),
      chainRecipeId: "film",
      prompt: "",
      strength: ai.strength as number,
      reflect: true,
      rounds: 1,
      renderSteps: ai.renderSteps as number,
      styleId: "",
      upsample: false,
      upsampleScale: 2,
      outputDir: "",
      autoImport: true,
      samplePhase: "idle",
      samplePaths: [],
      sampleAuto: true,
      tuneSteps: [],
      tuneBase: [],
      tuneOff: {},
      tuneRecipeId: "",
      viewMode: "loupe",
      leftRailCollapsed: rails.workbenchLeft,
      rightRailCollapsed: rails.workbenchRight,
      focusMode: false,
    };
  },

  getters: {
    total: (s) => s.items.length,
    doneCount: (s) => s.items.filter((i) => i.status === "done").length,
    runningCount: (s) =>
      s.items.filter((i) => i.status === "running" || i.status === "queued").length,
    failedCount: (s) => s.items.filter((i) => i.status === "failed").length,
    selectedCount: (s) => s.selected.length,
    /** 正在跑（用于禁用按钮） */
    busy: (s) => s.items.some((i) => i.status === "running" || i.status === "queued"),
    /** 本次要处理的目标：有勾选就是勾选的，否则全量（语义见 utils/workbenchScope.ts） */
    targets: (s) => targetItems(s.items, s.selected),
    /** 单步微调的差量覆盖（只含改过的键；空对象 = 完全走配方原值） */
    tuneOverrides: (s) => paramsOverride(s.tuneSteps, s.tuneBase),
    /** 改过的参数个数（不含被标为「不处理」的键，避免与「跳过」重复计数） */
    tuneChangedCount: (s) => {
      const base = new Map(s.tuneBase.map((x) => [x.uid, x.params]));
      let n = 0;
      for (const st of s.tuneSteps) {
        const before = base.get(st.uid);
        for (const [k, v] of Object.entries(st.params)) {
          if (s.tuneOff[tuneOffKey(st.uid, k)]) continue;
          if (!before || before[k] !== v) n++;
        }
      }
      return n;
    },
    /** 标为「不处理」的参数个数 */
    tuneSkippedCount: (s) => Object.values(s.tuneOff).filter(Boolean).length,
    /** 有任一参数不处理 → 提交改成显式 plan（recipeId+paramsOverride 无法跳过步骤） */
    tuneUsesPlan: (s) => Object.values(s.tuneOff).some(Boolean),
    /** 微调后的执行计划（intent 用配方名；空 steps = 全都不处理） */
    tunePlan: (s) => buildTunePlan(s.tuneSteps, s.tuneOff, recipeById(s.recipeId)?.label ?? ""),
    /** 至少还有一步参与出片（后端 validate_plan 拒绝空计划） */
    tuneRunnable: (s) =>
      buildTunePlan(s.tuneSteps, s.tuneOff, recipeById(s.recipeId)?.label ?? "").steps.length > 0,
    /**
     * 渲染口径的「这一栏现在是否收起」= 用户自己收的 **或** 正在专注模式。
     *
     * 视图只该读这两个 getter，不该自己去 OR：一旦某处漏了 focusMode，
     * 就会在专注模式下露出一条本该消失的侧栏（而这在任何截图里都像「布局坏了」）。
     */
    leftHidden: (s) => s.focusMode || s.leftRailCollapsed,
    rightHidden: (s) => s.focusMode || s.rightRailCollapsed,
  },

  actions: {
    /**
     * 追加照片（去重）。
     *
     * **不自动勾选**（BUG-2026-1122-008）：原来每张新加入都 push 进 selected，
     * 于是「导入 200 张」= 「默认勾选 200 张」，用户没做任何选择动作，
     * 却可能直接点「批量出片」把 200 张发到云端 —— 而费用栏当时只显示一个
     * 带「≈」的下界。勾选是用户对「哪些照片要处理」的明确表态，
     * 不该由程序替他做。
     *
     * 不勾选时 `targets` 仍回退到全量（见 getters），所以「全量」这条路没断，
     * 只是按钮文案会明说「全部 N 张」而不是含糊的「N 张」。
     */
    addPaths(list: string[]): void {
      const have = new Set(this.items.map((i) => i.path));
      for (const p of list) {
        if (!p || have.has(p)) continue;
        have.add(p);
        this.items.push({ path: p, name: baseName(p), status: "idle", progress: 0 });
      }
    },
    /** 单张移出工作集（不动原图） */
    removePath(path: string): void {
      this.items = this.items.filter((i) => i.path !== path);
      this.selected = this.selected.filter((p) => p !== path);
      this.runningBatch = this.runningBatch.filter((p) => p !== path);
      this.samplePaths = this.samplePaths.filter((p) => p !== path);
    },
    /** 批量移出工作集（「删除所选」） */
    removePaths(list: string[]): void {
      const kill = new Set(list);
      this.items = this.items.filter((i) => !kill.has(i.path));
      this.selected = this.selected.filter((p) => !kill.has(p));
      this.runningBatch = this.runningBatch.filter((p) => !kill.has(p));
      this.samplePaths = this.samplePaths.filter((p) => !kill.has(p));
    },
    clearAll(): void {
      this.items = [];
      this.selected = [];
      this.runningBatch = [];
      this.samplePaths = [];
      this.samplePhase = "idle";
    },
    /** 打补丁（状态/进度/产物） */
    patch(path: string, partial: Partial<Omit<WbItem, "path" | "name">>): void {
      const it = this.items.find((i) => i.path === path);
      if (it) Object.assign(it, partial);
    },
    toggleSelect(path: string): void {
      this.selected = this.selected.includes(path)
        ? this.selected.filter((p) => p !== path)
        : [...this.selected, path];
    },
    selectAll(): void {
      this.selected = this.items.map((i) => i.path);
    },
    invertSelection(): void {
      this.selected = this.items.filter((i) => !this.selected.includes(i.path)).map((i) => i.path);
    },
    clearSelection(): void {
      this.selected = [];
    },
    /* ---------------- 步骤链（创意组合） ---------------- */
    /**
     * 加一步（允许同一组件多次插入；到 10 步上限时原样返回）。
     *
     * 新步同时进基线（取 catalog 默认值）：否则它的每个参数都会被当成「改过」，
     * 一个没动过的步就会被记满一整份参数 —— 「进来过就算记住」正是要避免的。
     * 新步不必叠记忆：删步时那份记录已经随之清掉（见 removeChainOp），
     * 所以「删掉再加回」拿到的就是 catalog 默认值，语义干净。
     */
    addChainOp(op: string): void {
      const before = new Set(this.chain.map((s) => s.uid));
      this.chain = insertOp(this.chain, op);
      for (const s of this.chain) {
        if (!before.has(s.uid)) this.chainBase.push(cloneSteps([s])[0]);
      }
      scheduleSave(this, "chain");
    },
    /**
     * 带着参数把某个算子放进链条（加边框的「版式」就是这么进链的）。
     *
     * 与 `resetChainToOp` 的区别：**不重置整条链**。用户在创意组合里搭好的其它
     * 步骤不能因为「又去调了一下版式」而被清掉 —— 只更新那一步（没有就插入）。
     * 参数直接写进链，不叠记忆：携带的版式就是用户刚在画布上拖出来的那个，
     * 比上回存下的参数更新。
     */
    upsertChainOp(op: string, params: Record<string, WorkbenchScalar>): void {
      flushSave(this, "chain");
      this.chain = mergeChainSteps(this.chain, op, params, insertOp);
      // 基线跟着当前状态走：带着版式进来的步不算「用户改过」，微调差量不该包含它
      this.chainBase = cloneSteps(this.chain);
      this.engine = "chain";
    },
    /**
     * 链条重置为**只含一个算子**（单步工具「在创意组合中打开」的落地动作）。
     *
     * 用户口径（2026-12-13）：「我只是把工具导入到工作台就会出现之前的小工具组合，
     * 这里应该无记忆，退出就默认」—— 所以导入 = 干净起步：链里只留这一步，
     * 旧配方 / 旧组合全部清掉。带进来的参数（如加边框的版式）覆盖在上（**设置**还是要记住）。
     *
     * 记忆桶随之切成该算子自己的桶：不同算子调过的值不能互相污染。
     */
    resetChainToOp(op: string, params: Record<string, WorkbenchScalar> = {}): void {
      // 切走前的最后 300ms 改动得先落到**旧**桶名下，否则会写到新桶头上
      flushSave(this, "chain");
      this.chainRecipeId = `op:${op}`;
      const base = insertOp([], op);
      // 记忆只用来恢复**这个算子自己的参数**（设置要记住）；组合本身不恢复。
      const withMemo = applyMemo(cloneSteps(base), loadWorkbenchParams(this.chainRecipeId).chain);
      // 携带参数放最后：它比上一次存下的值更新。
      this.chain = withStepParams(withMemo, op, params);
      // 携带参数直接进基线，否则「微调差量」会把它们当成用户改动再存一次。
      this.chainBase = cloneSteps(this.chain);
    },
    /**
     * 只把参数同步到**已存在**的同名步骤上（不新增、不重置其它步）。
     *
     * 用途：工作台里的「加边框」步应当始终跟随工坊画布上的当前版式 ——
     * 用户在画布上改完版式直接回工作台（没走页头按钮）时，步骤里存的那份快照
     * 会是旧的，表现就是「工作台参数不对，回到面板又对了」。
     */
    syncOpParams(op: string, params: Record<string, WorkbenchScalar>): void {
      const next = syncChainSteps(this.chain, op, params);
      if (next === this.chain) return;
      this.chain = next;
      // 同步过来的值也进基线：它不是「用户调过的参数」，不该被微调差量记住
      this.chainBase = cloneSteps(this.chain);
    },
    /**
     * 删一步。
     *
     * 顺序：先取消待写的定时器（那一份是按「删之前」的链条算的差量，直接到期会把
     * 刚删掉那步的键写回记录），再删除、再同步落盘。
     * 删步不整桶清空 —— 同配方其它步调过的东西不该被连坐。
     */
    removeChainOp(uid: string): void {
      cancelPendingSave(this, "chain");
      this.chain = removeOp(this.chain, uid);
      this.chainBase = removeOp(this.chainBase, uid);
      flushSave(this, "chain");
    },
    toggleChainOp(uid: string): void {
      const cur = this.chain.find((s) => s.uid === uid);
      if (cur) this.chain = setEnabled(this.chain, uid, !cur.enabled);
    },
    /** 改一个链条参数：值变了就排一次防抖写盘（拖滑条不逐帧写） */
    setChainParam(uid: string, key: string, value: number | string | boolean): void {
      this.chain = setParam(this.chain, uid, key, value);
      scheduleSave(this, "chain");
    },
    /**
     * 从配方起步：链条换成该配方，**并叠上该配方上次调过的值**。
     * 基线保持「配方原值」，否则「改了没有」永远判不出来。
     */
    loadChainFromRecipe(recipeId: string): void {
      flushSave(this, "chain");
      const base = chainFromRecipe(recipeId);
      this.chainRecipeId = recipeId;
      this.chainBase = cloneSteps(base);
      this.chain = applyMemo(cloneSteps(base), loadWorkbenchParams(recipeId).chain);
    },
    /* ---------------- 样片两阶段（FEAT-174） ---------------- */
    /** 进入自选样片 */
    startPicking(): void {
      this.samplePhase = "picking";
      this.samplePaths = [];
      this.sampleAuto = false;
    },
    /** 选/取消一张样片（自选不限张数） */
    toggleSample(path: string): void {
      this.samplePaths = this.samplePaths.includes(path)
        ? this.samplePaths.filter((p) => p !== path)
        : [...this.samplePaths, path];
    },
    /** 开始跑样片（自动抽样由组件给 paths） */
    startSample(paths: string[], auto: boolean): void {
      this.samplePaths = paths;
      this.sampleAuto = auto;
      this.samplePhase = "sampling";
    },
    /** 样片出来了：进入微调（微调面板由页面自动展开一次） */
    beginTuning(): void {
      this.samplePhase = "tuning";
    },
    /**
     * 开启持久化接线（页面 onMounted 调一次；幂等）。
     *
     * 为什么需要这一步：强度 / 步数在视图里是 `v-model.number` 直绑，没有 action
     * 可挂钩，只能用 store 内部的 watch；而 Pinia 不会自动跑 options 里的方法，
     * 所以得有个明确的入口。幂等 → 进出工作台多次也只装一份 watcher。
     */
    bootMemory(): void {
      attachMemory(this);
    },
    /**
     * 准备单步微调的编辑副本与基线（页面在配方变化时调用）。
     * 同配方重复调用直接返回：切去相册再回来，用户调过的参数不能被重置。
     *
     * 换配方时把该配方**上次调过的值**叠到刚生成的那份步骤上（需求原文：按配方各记
     * 一份，人像调过的瘦脸不能污染风景）；基线仍用配方原值 —— 否则「改了没有」永远判不出来，
     * 复位也会「复位成上次调过的值」。
     */
    ensureTune(recipeId: string, steps: WbChainStep[]): void {
      if (this.tuneRecipeId === recipeId && this.tuneBase.length) return;
      // 切走前的最后 300ms 改动得先落到**旧**配方名下，否则会写到新配方头上
      if (this.tuneRecipeId) flushSave(this, "tune");
      this.tuneRecipeId = recipeId;
      this.tuneBase = cloneSteps(steps);
      this.tuneSteps = applyMemo(cloneSteps(steps), loadWorkbenchParams(recipeId).tune);
      this.tuneOff = {};
    },
    /** 改一个微调参数：值变了就排一次防抖写盘（拖滑条不逐帧写） */
    setTuneParam(uid: string, key: string, value: number | string | boolean): void {
      this.tuneSteps = setParam(this.tuneSteps, uid, key, value);
      scheduleSave(this, "tune");
    },
    /** 下拉「不处理」：只对枚举参数生效（数值参数直接拉到 0，不占标记） */
    setTuneOff(uid: string, key: string, off: boolean): void {
      const k = tuneOffKey(uid, key);
      const next: TuneOff = { ...this.tuneOff };
      if (off) next[k] = true;
      else delete next[k];
      this.tuneOff = next;
    },
    /** 复位单步：参数与「不处理」标记都回基线（记忆里那份也得马上清，否则下次进来又是旧值） */
    resetTuneStep(uid: string): void {
      this.tuneSteps = restoreTune(this.tuneSteps, this.tuneBase, uid);
      this.tuneOff = Object.fromEntries(
        Object.entries(this.tuneOff).filter(([k]) => !k.startsWith(`${uid}.`)),
      );
      flushSave(this, "tune");
    },
    /** 复位全部：参数与「不处理」标记都回基线（同上，立即落盘） */
    resetTune(): void {
      this.tuneSteps = restoreTune(this.tuneSteps, this.tuneBase);
      this.tuneOff = {};
      flushSave(this, "tune");
    },
    /**
     * 视图卸载时的补落：先取消待写的定时器，必要时同步写一次。
     *
     * 为什么必须有：拖完滑条立刻离开 `/workshop/workbench`（或关窗口）时，300ms 的
     * 防抖计时器会被页面一起带走，最后一次改动就丢了 —— 正是用户最容易注意到的那一次。
     */
    flushMemory(): void {
      for (const slot of ["ai", "tune", "chain"] as const) {
        if (hasPendingSave(this, slot)) flushSave(this, slot);
      }
    },
    /** 中栏在「单张对比」与「网格选片」之间切换 */
    setViewMode(mode: "loupe" | "grid"): void {
      this.viewMode = mode;
    },
    /**
     * 收起 / 展开某一侧栏，并记住这次收纳。
     *
     * 落盘是**读-改-写**（见 utils/railLayout.ts）：左右两栏各写各的键，
     * 整份覆盖会让后写的那次把另一次抹回默认。
     */
    toggleRail(side: "left" | "right"): void {
      if (side === "left") {
        this.leftRailCollapsed = !this.leftRailCollapsed;
        saveRailLayout({ workbenchLeft: this.leftRailCollapsed });
        return;
      }
      this.rightRailCollapsed = !this.rightRailCollapsed;
      saveRailLayout({ workbenchRight: this.rightRailCollapsed });
    },
    /**
     * 专注模式：两侧栏临时一起收起 / 还原。
     *
     * 还原的是**进入专注之前**的收纳形状，而不是「都展开」——
     * 用户可能本来就收着右栏，专注结束时不该替他把右栏打开。
     * 正因如此它不能靠「把两个 collapsed 都置 true」实现：那样原状态就丢了。
     */
    toggleFocusMode(): void {
      this.focusMode = !this.focusMode;
    },
    /**
     * 从窄轨展开某一侧栏。
     *
     * 专注模式下点窄轨 = 「我要看这一栏」：先退出专注，再把这个方向打开。
     * 不这么做的话，点了窄轨也看不见内容（因为专注模式仍然让两侧都是隐藏的），
     * 是典型的「点了没反应」。
     */
    expandRail(side: "left" | "right"): void {
      this.focusMode = false;
      if (side === "left") {
        this.leftRailCollapsed = false;
        saveRailLayout({ workbenchLeft: false });
        return;
      }
      this.rightRailCollapsed = false;
      saveRailLayout({ workbenchRight: false });
    },
    /** 结束样片流程（应用完成或用户放弃），回到主路径；微调参数保留给下一次 */
    endSample(): void {
      this.samplePhase = "idle";
      this.samplePaths = [];
    },
  },
});
