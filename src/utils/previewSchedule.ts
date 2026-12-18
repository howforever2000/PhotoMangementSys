/**
 * 预览调度决策（纯函数，无 Vue / Tauri 依赖，便于单测）
 * ===================================================================
 * 即时预览分三档（「三级渲染」），目标是「拖拽期一定快、停手才出精细、原图最后补」：
 *   - **草稿档**：长边 640，单帧最快（配合源缓存约 ~0.1s），拖拽/刚开原图时的第一帧；
 *   - **交互档**：长边 1280（默认），单帧 ~0.3s，稳住后跟手的中清图；
 *   - **精细档**：长边 0（= 原图分辨率），一帧 24MP 要 1.5~2.5s，只在停手后补。
 *
 * 行为（`previewSchedulePlan` 返回「该设哪几个定时器」）：
 *   - `maxEdge > 0`（常态）：只排一个交互档（`DEBOUNCE_MS` 防抖）——常态本就快，
 *     不再叠草稿档，避免每次调参多发一次请求；
 *   - `maxEdge <= 0`（用户打开「原图分辨率」，最慢路径）：排三档——
 *       ① 立即（`DRAFT_MS`）出 640 草稿，先给反馈；
 *       ② `TIER_MS` 出 1280 交互图，稳定画面；
 *       ③ 停手 `FULL_SETTLE_MS` 再补原图。
 *     持续拖动会不断重置三个定时器，拖动期间基本只出草稿/交互档，停手才出原图。
 *
 * 为什么不用 pointerdown/up 判断「是否在拖」：滑杆分散在 SchemaForm / WorkbenchTune /
 * 各 Tool 组件里，逐个挂事件侵入大且易漏；用「短防抖出小图 + 长防抖出原图」的多定时器
 * 即可在任意入口（滑杆 / 输入框 / 选择器）得到同样体感，且只改一处。
 */
export const PREVIEW_MAX_EDGE = 1280;
export const DEPTH_PREVIEW_MAX_EDGE = 1024;
export const DEPTH_OPS = ["scene_relight", "depth_bokeh"] as const;

export function isDepthEffect(op: string): boolean {
  return DEPTH_OPS.some((id) => id === op);
}

/** 切图直发、滑杆防抖和缓存键共用同一个上限。0 表示原图，仅普通步骤可以使用。 */
export function requestedPreviewEdge(edge?: number, steps?: readonly { op: string }[]): number {
  const requested = edge ?? PREVIEW_MAX_EDGE;
  if (!steps?.some((s) => isDepthEffect(s.op))) return requested;
  return requested > 0 ? Math.min(requested, DEPTH_PREVIEW_MAX_EDGE) : DEPTH_PREVIEW_MAX_EDGE;
}
/** 交互档防抖：停手 220ms 发一次 1280 */
export const DEBOUNCE_MS = 220;
/** 三档模式下的交互档防抖：比常态更短，尽量跟手 */
export const TIER_MS = 120;
/** 三档模式下的草稿档长边与防抖：最快给反馈 */
export const DRAFT_MAX_EDGE = 640;
export const DRAFT_MS = 70;
/** 三档模式下「停手多久补原图」：太短会在拖动中途白算 24MP，太长则出图慢 */
export const FULL_SETTLE_MS = 900;

export interface SchedulePlan {
  /** 草稿档（仅「原图分辨率」模式启用，先出 640 快速反馈）；null = 不启用 */
  draft: { delay: number; maxEdge: number } | null;
  /** 交互档请求（一定存在） */
  tier: { delay: number; maxEdge: number };
  /** 精细档请求（仅当用户要原图分辨率时存在） */
  full: { delay: number; maxEdge: number } | null;
}

/**
 * 根据请求的长边口径决定调度方案。
 * @param maxEdge 已归一化的长边（0 = 原图分辨率；>0 = 该长边）
 */
export function previewSchedulePlan(maxEdge: number): SchedulePlan {
  if (maxEdge <= 0) {
    return {
      draft: { delay: DRAFT_MS, maxEdge: DRAFT_MAX_EDGE },
      tier: { delay: TIER_MS, maxEdge: PREVIEW_MAX_EDGE },
      full: { delay: FULL_SETTLE_MS, maxEdge: 0 },
    };
  }
  return { draft: null, tier: { delay: DEBOUNCE_MS, maxEdge }, full: null };
}
