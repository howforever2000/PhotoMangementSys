/**
 * 单飞（single-flight）请求合并 —— 同一个异步请求在飞行中复用同一个 Promise。
 *
 * ## 为什么需要它（BUG-2026-1211-003）
 *
 * 识别服务的每条状态命令（`get_vcr_accel` / `list_vcr_models` /
 * `get_vcr_threads` / `get_face_tier_info`）在 Rust 侧都会先走
 * `vision::ensure_service_ready`，那里有一把 `ENSURE_LOCK` 保「启动/收养/重启」
 * 只做一次。冷启动一个 vcr-server 约 6.6s，于是：
 *
 *   打开设置 → ModelGpuSettings 挂载时同时发 3 条
 *            → AccelSection / ThreadsSection / FaceTierSection 各自再发 1 条
 *            → 7 条命令一起挤在 ENSURE_LOCK 上排队
 *
 * 后端 AOP 计时**从命令入口开始**，排队那 6.6s 全被记进「服务耗时」，
 * 于是日志里 7 条一模一样的 `SLOW | 耗时 6600ms`；而紧跟其后的
 * `ensure 完成（A段直接命中）| 耗时 8ms` 才说明服务本身只用了 8ms。
 * 用户看到的是「满屏 SLOW 告警」，实际没有任何调用真的慢。
 *
 * 前端合并之后，同一时刻同类请求只有 1 条真正落到 IPC，排队从 7 条降到 1 条。
 *
 * ## 语义
 *
 * - **只合并「进行中」的请求**：已有飞行中的 Promise 就返回它，不新发；
 * - 请求 settle（成功或失败）后立即清位，下一次调用重新发；
 * - **失败不缓存**：错误会原样抛给所有等待者，但不会让后续调用永久失败
 *   （重试必须能真的重试，否则「点重试没反应」）。
 *
 * 注意这里**不做时间窗缓存**：状态类命令的结果会随后端重建而变，
 * 缓存 1 秒都可能让用户看到过期读数。合并飞行中是零风险的。
 */

/** 一张「键 → 飞行中 Promise」的表；按 store 实例各自持有 */
export type InflightMap = Map<string, Promise<unknown>>;

/**
 * 在 `inflight` 里按 `key` 合并请求：已在飞行则复用，否则调用 `run` 并登记。
 *
 * @param inflight 调用方持有的表（通常是模块级 Map，生命周期 = 应用）
 * @param key      合并键（建议用命令名）
 * @param run      真正发起请求的函数
 */
export function singleFlight<T>(
  inflight: InflightMap,
  key: string,
  run: () => Promise<T>,
): Promise<T> {
  const existing = inflight.get(key) as Promise<T> | undefined;
  if (existing) return existing;

  const p = run().finally(() => {
    // 只在「当前这条还是我」时清位：理论上同 key 不会并发两次，
    // 但万一 run() 同步抛错导致后续调用抢先登记，这里也不误删别人的 Promise。
    if (inflight.get(key) === p) inflight.delete(key);
  });
  inflight.set(key, p);
  return p;
}

/** 造一张空表（供 store 的 state 初始化） */
export function createInflightMap(): InflightMap {
  return new Map();
}
