/**
 * 路由懒加载失败判定与一次性自动重载（BUG：扫描分组工具点不进去）
 *
 * 这两条逻辑一旦写错，代价都很高：
 *   · 判定过宽 → 任何普通导航失败（例如重复点同一个 tab）都会触发整页刷新，
 *     用户正在填的表单会被清空；
 *   · 判定过窄 → 又退回「点了没反应」的静默失败。
 * 所以把两种错误的报文都钉成用例。
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  PENDING_NAV_KEY,
  RELOAD_GUARD_KEY,
  RELOAD_GUARD_MS,
  isChunkLoadError,
  savePendingNav,
  shouldAutoReload,
  takePendingNav,
  type GuardStorage,
} from "./routeLoadError.ts";

/** 最小假存储：只实现用到的三个方法 */
function fakeStorage(seed: Record<string, string> = {}): GuardStorage & { dump(): Record<string, string> } {
  const map = new Map(Object.entries(seed));
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, String(v)),
    removeItem: (k) => void map.delete(k),
    dump: () => Object.fromEntries(map),
  };
}

test("认出三种浏览器的动态导入失败报文", () => {
  assert.equal(
    isChunkLoadError(new TypeError("Failed to fetch dynamically imported module: http://x/TestScan.vue")),
    true,
  );
  assert.equal(isChunkLoadError(new Error("Loading chunk 42 failed.")), true);
  assert.equal(isChunkLoadError(new Error("error loading dynamically imported module")), true);
  assert.equal(isChunkLoadError({ name: "ChunkLoadError", message: "x" }), true);
  // 字符串形式的 rejection（有的 polyfill 直接 reject 字符串）
  assert.equal(isChunkLoadError("Importing a module script failed."), true);
});

test("普通导航失败不算组件加载失败（否则会误触发整页刷新）", () => {
  assert.equal(isChunkLoadError(new Error("Avoided redundant navigation to current location")), false);
  assert.equal(isChunkLoadError(new Error("Navigation aborted")), false);
  assert.equal(isChunkLoadError(undefined), false);
  assert.equal(isChunkLoadError(null), false);
});

test("首次失败允许自动重载一次", () => {
  const s = fakeStorage();
  assert.equal(shouldAutoReload(1_000, s), true);
  assert.equal(s.dump()[RELOAD_GUARD_KEY], "1000");
});

test("节流窗口内再失败不重载（避免刷新死循环）", () => {
  const s = fakeStorage();
  assert.equal(shouldAutoReload(1_000, s), true);
  assert.equal(shouldAutoReload(1_000 + RELOAD_GUARD_MS - 1, s), false);
});

test("过了节流窗口又允许重载（用户手动重试仍有效）", () => {
  const s = fakeStorage();
  assert.equal(shouldAutoReload(1_000, s), true);
  assert.equal(shouldAutoReload(1_000 + RELOAD_GUARD_MS, s), true);
});

test("存储不可用（隐私模式 / 非浏览器）一律不重载", () => {
  assert.equal(shouldAutoReload(1_000, null), false);
});

test("存储里的脏值（手改过）按「没记录」处理，允许重载一次", () => {
  const s = fakeStorage({ [RELOAD_GUARD_KEY]: "not-a-number" });
  assert.equal(shouldAutoReload(5_000, s), true);
});

test("重载前记下目标路径，重载后取出并清空", () => {
  const s = fakeStorage();
  savePendingNav("/scan/test", s);
  assert.equal(s.dump()[PENDING_NAV_KEY], "/scan/test");
  assert.equal(takePendingNav("/scan", s), "/scan/test");
  // 取出即清空：不能留到下一次重载莫名其妙再跳一遍
  assert.equal(s.dump()[PENDING_NAV_KEY], undefined);
  assert.equal(takePendingNav("/scan", s), null);
});

test("目标就是当前页时不补跳（避免无意义的 replace）", () => {
  const s = fakeStorage();
  savePendingNav("/scan/test", s);
  assert.equal(takePendingNav("/scan/test", s), null);
});

test("存储不可用时不补跳、不抛错", () => {
  assert.doesNotThrow(() => savePendingNav("/scan/test", null));
  assert.equal(takePendingNav("/scan", null), null);
});
