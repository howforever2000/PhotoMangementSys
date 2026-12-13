/**
 * 工作台链条的参数落位（纯函数，2026-12-13）
 *
 * ## 为什么单独抽出来
 *
 * 三个动作长得像但不是一回事，写在 store 里只能靠读代码区分，也没法单测
 * （store 依赖 pinia + localStorage）：
 *
 *   - `syncChainSteps`   **只改已存在的步**：画布上的版式变了 → 链条里那一步跟上，
 *                        但绝不因此多出一步；
 *   - `mergeChainSteps`  **没有就插入**：从步骤卡进加边框改完版式再回来，
 *                        只更新那一步，用户在链条里搭的其它步骤必须保留；
 *   - `withStepParams`   **换掉某一步的参数**：导入工具时「干净起步 + 带上我的设置」。
 *
 * 与 `workbenchPlan.ts` 的关系：那边负责「链条 → 计划」与排序语义，
 * 这里只做「按 op 把参数放到该放的位置」，两步都保持无副作用。
 */
import type { WbChainStep } from "./workbenchPlan.ts";

export type StepParams = Record<string, number | string | boolean>;

/** 给链里所有同名步覆盖参数（不改入参；没有匹配时原样返回同一个数组引用） */
export function withStepParams(
  steps: WbChainStep[],
  op: string,
  params: StepParams,
): WbChainStep[] {
  if (!steps.some((s) => s.op === op)) return steps;
  return steps.map((s) => (s.op === op ? { ...s, params: { ...s.params, ...params } } : s));
}

/**
 * 合并进链：已有该 op 的步 → 覆盖参数；没有则插入一步（按 stage 排序）。
 *
 * 注意：插入用调用方给的 `insert`（store 传 `insertOp`），
 * 这样上限与排序口径仍然只有 `workbenchPlan` 一份实现。
 */
export function mergeChainSteps(
  steps: WbChainStep[],
  op: string,
  params: StepParams,
  insert: (steps: WbChainStep[], op: string) => WbChainStep[],
): WbChainStep[] {
  const base = steps.some((s) => s.op === op) ? steps : insert(steps, op);
  return withStepParams(base, op, params).map((s) => (s.op === op ? { ...s, enabled: true } : s));
}

/**
 * 只同步已存在的步；值没变时返回**同一个数组引用**（上游据此跳过一次重渲染与写盘）。
 */
export function syncChainSteps(
  steps: WbChainStep[],
  op: string,
  params: StepParams,
): WbChainStep[] {
  const changed = steps.some(
    (s) => s.op === op && Object.entries(params).some(([k, v]) => s.params[k] !== v),
  );
  return changed ? withStepParams(steps, op, params) : steps;
}
