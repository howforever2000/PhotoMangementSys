/**
 * AI 修图工作台「滑条记忆」—— 持久层（读 / 写 / 校验 / 版本）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么不并把东西塞进 `pm-tool-params`
 * ──────────────────────────────────────────────────────────────────────────
 * 那一份是「按工具 id 分桶、桶内扁平字段」：一个工具一份记录。工作台要记的是
 * **按配方**（`natural` / `portrait` / …）分开的滑条，桶里还得再分「单步微调」
 * 与「创意组合链条」两块，且链里同一个算子可能出现多次。结构不是同一层，
 * 硬塞进去要么改既有结构（会动到别的 10 个使用方），要么把配方 id 编成
 * `workbench:portrait` 这样的假工具 id（白名单就变成了动态的，校验逻辑跟着散架）。
 * 所以独立一个键、独立结构；**校验规则仍然复用** `coerceScalar`（唯一实现），
 * 不在这份文件里另写一套「类型 + 值域」判断（CS1）。
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么键是 `op#序号`，不是步骤 uid
 * ──────────────────────────────────────────────────────────────────────────
 * uid 是 `op#自增号`（见 utils/workbenchPlan.ts）：同一次会话内稳定，**跨会话会变**
 * —— 自增号取决于本次会话里先后创建了多少步。存 uid 的话，刷新一次就全错位，
 * 「跨会话记住」直接失效，而且是静默失效（没有报错，只是值不见了）。
 * 配方生成的链条顺序由 catalog 的 stage 全序决定，所以「第几个该算子」在跨会话
 * 之间是稳定的，`local_film#1.strength` 这类键能真正对上。
 * 代价：配方在版本间插入/删除算子时序号会挪位 —— 键里带算子名，挪位后只可能
 * 「认不出」（丢弃），不会把 A 算子的值写进 B 算子。
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么只记 range / enum
 * ──────────────────────────────────────────────────────────────────────────
 * 需求口径是「滑条」：换一个值就等于换一次效果。`string` 参数是参考图路径、
 * 提示词、补充要求这类**上次做的东西**，记了会在下次进配方时凭空带进一张旧图
 * 的路径；`bool` 是开关（保持曝光 / 保护肤色），属于风格口径，同上不记。
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 容错口径
 * ──────────────────────────────────────────────────────────────────────────
 * 记忆是**增强**，绝不能挡住出片：坏 JSON / 没有 localStorage / 配额满
 * 一律静默回退（读回空、写入放弃），绝不抛错。值本身一律过校验：类型不符就丢、
 * 越界夹到控件边界、枚举不在 catalog 名单里就丢 —— 不半信半疑地用。
 *
 * 存法：单个键 `pm-workbench-params`，值 `{ v, recipes: { <bucket>: { tune, chain } } }`。
 * 版本不匹配整份丢弃（宁可回默认，也不要把半旧字段灌进界面）。
 *
 * 纯函数 + 显式注入存储：不 import 任何组件、不碰 store、不做防抖（防抖是绑定层的事）。
 */
import { opById, type ParamSpec } from "./toolCatalog.ts";
import { coerceScalar, type ParamsStorage } from "./toolParamsMemory.ts";

export type { ParamsStorage };

/** localStorage 键：一份 JSON 存全部配方 */
export const WORKBENCH_PARAMS_KEY = "pm-workbench-params";
/** 结构版本：不匹配即整份丢弃（升降级都安全，代价只是回到默认值） */
export const WORKBENCH_PARAMS_VERSION = 1;

/** 能记住的值只有这三种（catalog 的 range / enum） */
export type WorkbenchScalar = number | string | boolean;

/** 一个配方的记忆：两块分开存，微调配方与创意组合互不覆盖 */
export interface WorkbenchRecipeMemo {
  /** 单步微调：`<op#序号>.<参数名>` → 值（只存「与配方基线不同」的那些） */
  tune: Record<string, WorkbenchScalar>;
  /** 创意组合：`<op#序号>.<参数名>` → 值（存「与该步初始默认值不同」的那些） */
  chain: Record<string, WorkbenchScalar>;
}

/** 落盘结构：值来路不明（手改 / 旧版本），读出来一律过校验 */
interface StoredRecipe {
  tune?: Record<string, unknown>;
  chain?: Record<string, unknown>;
}

export interface WorkbenchParamsBlob {
  v: number;
  recipes: Record<string, StoredRecipe>;
}

/* ---------------- 键格式（唯一真相点） ---------------- */

/**
 * 步骤的稳定身份：`算子 id#同名序号`。
 *
 * 序号从 0 起、按链条（已按 stage 排序）里的出现顺序给，同一算子重复插入也能
 * 各记各的。不认识的格式（手改过、旧版写过别的形状）一律当非法丢弃。
 */
export function stepKeyOf(op: string, index: number): string {
  return `${op}#${index}`;
}

/** 字段键：`<步骤键>.<参数名>` */
export function fieldKeyOf(stepKey: string, paramKey: string): string {
  return `${stepKey}.${paramKey}`;
}

/**
 * 拆字段键。参数名与算子 id 都不含 `.`，用最后一个点分段最稳
 * （万一将来参数名里带点，也不会把步骤键切坏）。
 */
export function splitFieldKey(key: string): { stepKey: string; paramKey: string } | null {
  const i = key.lastIndexOf(".");
  if (i <= 0 || i === key.length - 1) return null;
  return { stepKey: key.slice(0, i), paramKey: key.slice(i + 1) };
}

/** `op#序号` → 算子 id（认不出返回空串） */
function opOfStepKey(stepKey: string): string {
  const i = stepKey.lastIndexOf("#");
  return i > 0 ? stepKey.slice(0, i) : "";
}

/* ---------------- 单值校验（复用 coerceScalar） ---------------- */

/**
 * 把一个来路不明的值收敛成「可安全使用的一个」，不合格返回 undefined（调用方丢弃）。
 *
 * 为什么还要按 `spec.type` 分派：`coerceScalar` 只按**默认值的类型**判断，
 * 而 catalog 里的枚举有两种形态 —— 字符串枚举（LUT / 风格）和**数字枚举**
 * （`local_upscale.scale` 是 2/4）。数字枚举走到 `coerceScalar` 的数字分支时
 * 不认识 allowed（那是字符串分支的参数），所以成员资格要在这里先比一次。
 */
function coerceParamValue(spec: ParamSpec, raw: unknown): WorkbenchScalar | undefined {
  if (spec.type === "range") {
    const def = typeof spec.default === "number" ? spec.default : 0;
    const v = coerceScalar(raw, def, [spec.min ?? 0, spec.max ?? 1]);
    return typeof v === "number" ? v : undefined;
  }
  if (spec.type === "enum") {
    const allowed = spec.values ?? [];
    if (typeof spec.default === "number") {
      const v = coerceScalar(raw, spec.default);
      return typeof v === "number" && allowed.some((a) => a === v) ? v : undefined;
    }
    const v = coerceScalar(raw, spec.default, undefined, allowed);
    return typeof v === "string" ? v : undefined;
  }
  // string / bool 不在记忆口径内（见文件头：那是「上次做的东西」与开关口径）
  return undefined;
}

/**
 * 键 → 可记忆的值：键要能解析成「catalog 里真实存在的 range/enum 参数」，
 * 值要过类型与值域校验。任何一步不合格就丢弃（不半信半疑地用）。
 */
function coerceField(fieldKey: string, raw: unknown): WorkbenchScalar | undefined {
  const parts = splitFieldKey(fieldKey);
  if (!parts) return undefined;
  const op = opOfStepKey(parts.stepKey);
  if (!op) return undefined;
  const spec = opById(op)?.params[parts.paramKey];
  if (!spec) return undefined;
  return coerceParamValue(spec, raw);
}

/** 收敛一整个分区（读和写都走这里：写入的也是「能被读回来的」那一份） */
function cleanSection(raw: unknown): Record<string, WorkbenchScalar> {
  const out: Record<string, WorkbenchScalar> = {};
  if (!raw || typeof raw !== "object") return out;
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    const ok = coerceField(key, value);
    if (ok !== undefined) out[key] = ok;
  }
  return out;
}

/* ---------------- 存储读写 ---------------- */

/** 显式传入（含 null）时以传入为准，便于单测与「无 localStorage 环境」 */
function resolveStorage(storage?: ParamsStorage | null): ParamsStorage | null {
  if (storage !== undefined) return storage;
  return typeof localStorage === "undefined" ? null : localStorage;
}

/** 读整份 blob：坏 JSON / 版本不符 / 结构不对 → 空表（绝不半读） */
function readBlob(storage?: ParamsStorage | null): WorkbenchParamsBlob {
  const s = resolveStorage(storage);
  const empty: WorkbenchParamsBlob = { v: WORKBENCH_PARAMS_VERSION, recipes: {} };
  if (!s) return empty;
  try {
    const parsed = JSON.parse(s.getItem(WORKBENCH_PARAMS_KEY) ?? "null") as unknown;
    if (!parsed || typeof parsed !== "object") return empty;
    const rec = parsed as Record<string, unknown>;
    if (rec.v !== WORKBENCH_PARAMS_VERSION) return empty;
    const recipes = rec.recipes;
    if (!recipes || typeof recipes !== "object") return empty;
    return { v: WORKBENCH_PARAMS_VERSION, recipes: recipes as Record<string, StoredRecipe> };
  } catch {
    return empty;
  }
}

/** 写回：一个配方都不剩就把整条键删掉；写不进去（配额满 / 隐私模式）静默放弃 */
function writeBlob(blob: WorkbenchParamsBlob, storage?: ParamsStorage | null): void {
  const s = resolveStorage(storage);
  if (!s) return;
  try {
    if (!Object.keys(blob.recipes).length) {
      // 空壳没有信息量，留着只会让「复位」看起来像没生效（存储里还有一条键）
      s.removeItem(WORKBENCH_PARAMS_KEY);
      return;
    }
    s.setItem(WORKBENCH_PARAMS_KEY, JSON.stringify(blob));
  } catch {
    /* 配额不足：只丢记忆，不影响本次调参 */
  }
}

/* ---------------- 对外 API ---------------- */

/**
 * 读某配方的记忆（已归一化，可直接叠加到刚生成的步骤上）。
 *
 * `recipeId` 同时是「桶 id」：配方用配方 id，创意组合用自定义桶常量 —— 记忆层
 * 不关心桶是怎么来的，只当它是个字符串。
 */
export function loadWorkbenchParams(
  recipeId: string,
  storage?: ParamsStorage | null,
): WorkbenchRecipeMemo {
  const raw = readBlob(storage).recipes[recipeId];
  if (!raw || typeof raw !== "object") return { tune: {}, chain: {} };
  return { tune: cleanSection(raw.tune), chain: cleanSection(raw.chain) };
}

/**
 * 写某配方的记忆。
 *
 * **传了哪个分区就整段替换哪个分区**（不是按字段合并）：调用方持有该分区的
 * 完整真相（「用户改过的差量」集合），只有整段替换才能表达「复位 = 这个键
 * 从记录里消失」。按字段合并会让复位后的旧值永远删不掉。
 */
export function saveWorkbenchParams(
  recipeId: string,
  patch: Partial<WorkbenchRecipeMemo>,
  storage?: ParamsStorage | null,
): void {
  if (!recipeId) return;
  const blob = readBlob(storage);
  const cur = blob.recipes[recipeId] ?? {};
  const next: StoredRecipe = { tune: cur.tune ?? {}, chain: cur.chain ?? {} };
  if (patch.tune) next.tune = cleanSection(patch.tune);
  if (patch.chain) next.chain = cleanSection(patch.chain);
  const empty = !Object.keys(next.tune ?? {}).length && !Object.keys(next.chain ?? {}).length;
  if (empty) delete blob.recipes[recipeId];
  else blob.recipes[recipeId] = next;
  writeBlob(blob, storage);
}

/** 清掉某配方的记忆（该配方复位用）：其它配方不受影响；一个不剩就把键整个删掉 */
export function clearWorkbenchParams(recipeId: string, storage?: ParamsStorage | null): void {
  const blob = readBlob(storage);
  if (!(recipeId in blob.recipes)) return;
  delete blob.recipes[recipeId];
  writeBlob(blob, storage);
}
