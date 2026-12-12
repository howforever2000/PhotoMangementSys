/**
 * 概览快照的持久化键（FEAT-153 的 localStorage 缓存，多账号安全的取键方式）
 *
 * 为什么单独抽出来：FEAT-153 把概览快照落 localStorage 以便「先渲染后校验」，
 * 但键里没有账号维度 —— 换账号登录会把上一个账号的概览（人物列表含姓名/头像）
 * 先渲染出来，等后台校验回来才纠正。2026-12-12 那次「人物库按账号隔离」（FEAT-255）
 * 之后这是唯一还漏的跨账号可见面，所以键改成 `...:u{uid}`。
 *
 * 结构变化时升版本号（v2 起带账号段），旧数据自然作废 —— 快照是纯派生数据，
 * 丢掉的代价只是下次进概览多一次 2~4 KB 的 IPC。
 */

/** 键前缀（版本号一升，旧键自动无人读取） */
export const OVERVIEW_LS_PREFIX = "overview.snapshot.v2";

/** 未登录（uid 0 / 空）时的键：只可能由登录前的空会话写入 */
export function overviewSnapshotKey(userId?: number | null): string {
  const uid = Number.isFinite(userId) && (userId as number) > 0 ? Math.trunc(userId as number) : 0;
  return `${OVERVIEW_LS_PREFIX}:u${uid}`;
}
