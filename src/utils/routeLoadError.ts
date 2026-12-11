/**
 * 路由懒加载失败的诊断与一次性自动恢复（BUG 修复：扫描分组工具点不进去）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么需要这一层
 * ──────────────────────────────────────────────────────────────────────────
 * 扫描分组工具是 `/scan/test`，它在本项目里是**按需 chunk**（`() => import(...)`），
 * 另外三块分区（全局扫描 / 重复清理 / 废片清理 / 入库体检）都打包在 ScanHub 同一份
 * chunk 里。于是出现一种极不对称的故障：
 *
 *   · dev server 重启过 → 老页面的 chunk 名已失效 → 点分组工具**一点反应都没有**；
 *   · 而点其他三块照样能切 —— 因为它们不需要再去取 chunk。
 *
 * 真因是调用处一律 `router.push(...).catch(() => {})`：这行本意是吞掉
 * 「重复导航」这种无害 reject，同时也把「chunk 取不到」一起吞了。
 * 用户看到的是「按钮能 hover、点了没动静」，没有任何可执行的提示。
 *
 * 所以这里做三件事，且**只做这三件**：
 *   1. 判定一个错误是不是「组件加载失败」（区别于普通导航失败，后者不该弹窗）；
 *   2. 首次失败自动整页重载一次（dev 重启场景下重载即恢复）；
 *   3. 短时间内再次失败就不再自动重载（避免死循环），改为常驻错误提示。
 *
 * 纯函数 + 显式注入存储，便于单测；不 import 组件、不碰 Pinia。
 */

/** 组件 chunk 取不到时，浏览器 / vue-router 给出的错误特征 */
const LOAD_ERROR_HINTS = [
  "Failed to fetch dynamically imported module",
  "Importing a module script failed",
  "error loading dynamically imported module",
  "Loading chunk",
  "ChunkLoadError",
];

/**
 * 这个错误是不是「页面组件加载失败」
 *
 * 判断依据是消息特征而不是错误类型：WebView2 / Chromium / Firefox 是三种不同
 * 的错误对象，唯一稳定的共同点只有文案。所以对「类 Error 的对象」按
 * `name: message` 拼串，对其余值直接 String()（有的库会 reject 一个字符串）。
 */
export function isChunkLoadError(err: unknown): boolean {
  let msg: string;
  if (err instanceof Error) {
    msg = `${err.name}: ${err.message}`;
  } else if (err && typeof err === "object" && ("message" in err || "name" in err)) {
    const e = err as { name?: unknown; message?: unknown };
    msg = `${String(e.name ?? "")}: ${String(e.message ?? "")}`;
  } else {
    msg = String(err ?? "");
  }
  return LOAD_ERROR_HINTS.some((hint) => msg.includes(hint));
}

/** 自动重载的节流窗口：窗口内再次失败就说明不是「一次性 chunk 失效」 */
export const RELOAD_GUARD_MS = 60_000;
/** 存储键：上一次自动重载的时间戳 */
export const RELOAD_GUARD_KEY = "pm-route-reload-at";
/** 存储键：重载前想去但没去成的目标路径（重载后自动补跳） */
export const PENDING_NAV_KEY = "pm-route-pending";

/** 只依赖三个方法，便于单测注入假存储 */
export type GuardStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function resolveStorage(storage?: GuardStorage | null): GuardStorage | null {
  if (storage !== undefined) return storage;
  return typeof sessionStorage === "undefined" ? null : sessionStorage;
}

/**
 * 现在是否允许自动重载一次
 *
 * 无存储（隐私模式 / 非浏览器环境）一律返回 false：宁可只提示也不重载，
 * 否则「每次失败都刷新」会变成用户完全无法操作的死循环。
 */
export function shouldAutoReload(now = Date.now(), storage?: GuardStorage | null): boolean {
  const s = resolveStorage(storage);
  if (!s) return false;
  try {
    const raw = s.getItem(RELOAD_GUARD_KEY);
    const last = raw ? Number(raw) : NaN;
    if (Number.isFinite(last) && now - last < RELOAD_GUARD_MS) return false;
    s.setItem(RELOAD_GUARD_KEY, String(now));
    return true;
  } catch {
    return false;
  }
}

/**
 * 记下「这次没去成，重载后请替我去」
 *
 * 只重载不补跳是半截修复：用户点了 tab，页面闪一下回到原处，他仍看不到
 * 那页 —— 只是从「点了没反应」变成「点了闪一下还是没反应」。
 */
export function savePendingNav(path: string, storage?: GuardStorage | null): void {
  const s = resolveStorage(storage);
  if (!s || !path) return;
  try {
    s.setItem(PENDING_NAV_KEY, path);
  } catch {
    /* 存不下就只重载，退化成旧行为，不影响主流程 */
  }
}

/**
 * 取出并清空待补跳路径
 *
 * 「取出即清空」是必须的：留着它会让下一次重载莫名其妙跳到旧页面。
 * 只在目标与当前路径不同时返回，避免无意义的重复导航。
 */
export function takePendingNav(currentPath: string, storage?: GuardStorage | null): string | null {
  const s = resolveStorage(storage);
  if (!s) return null;
  try {
    const target = s.getItem(PENDING_NAV_KEY);
    s.removeItem(PENDING_NAV_KEY);
    if (!target || target === currentPath) return null;
    return target;
  } catch {
    return null;
  }
}

/**
 * 用户可见文案：必须说清「发生了什么」和「怎么办」。
 *
 * 只在**没有自动重载**时出现（首次失败会直接重载，用户不需要读这段），
 * 所以不能说「已为你重新载入」—— 那时它没发生，说了就是骗。
 */
export const CHUNK_LOAD_MESSAGE =
  "页面组件没能加载（前端资源已更新或开发服务刚重启）。请再打开一次本页；若反复出现，请完全退出应用后重新启动。";
