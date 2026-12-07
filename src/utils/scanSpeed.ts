/**
 * 扫描速度（张/秒）—— 纯函数，便于单测（FEAT-234）
 *
 * 为什么需要平滑：
 *   进度事件是按批到达的（默认 8 张一批），直接拿「本批张数 / 本批间隔」会跳成 0 或几十；
 *   用户要看的是「现在大概多快」，所以用指数滑动平均（新样本权重 0.4）。
 *
 * 约定：
 *   · 首次采样只记锚点，速度为 0（没有时间差就没有速度）；
 *   · 采样窗口 < 500ms 时不更新，避免同一批事件的多次重渲染把速度放大；
 *   · 张数回退（停止 / 切换相册）按 0 处理，不产生负速度。
 */
export interface SpeedSample {
  /** 采样时刻（performance.now() 或 Date.now()） */
  t: number;
  /** 累计已处理张数 */
  n: number;
}

export interface SpeedState {
  /** 平滑后的速度（张/秒） */
  speed: number;
  sample: SpeedSample | null;
}

export const SPEED_WINDOW_MS = 500;
export const SPEED_ALPHA = 0.4;

export function nextScanSpeed(
  state: SpeedState,
  now: number,
  processed: number,
): SpeedState {
  const last = state.sample;
  if (!last) return { speed: 0, sample: { t: now, n: processed } };

  const dt = now - last.t;
  if (dt < SPEED_WINDOW_MS) return state;

  const instant = Math.max(0, (processed - last.n) / (dt / 1000));
  const speed = state.speed > 0 ? state.speed * (1 - SPEED_ALPHA) + instant * SPEED_ALPHA : instant;
  return { speed, sample: { t: now, n: processed } };
}
