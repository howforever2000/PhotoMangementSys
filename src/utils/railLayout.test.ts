/**
 * `utils/railLayout.ts` 单元测试 —— 侧栏折叠状态的持久层
 *
 * 钉死五条不变量：
 *   1. 没有存储 / 没有这条键 → 全展开（老安装外观逐像素不变）；
 *   2. 坏 JSON / 结构不对 / 版本不符 → 全展开，绝不抛；
 *   3. 非布尔字段（手改过、旧版写过别的形状）逐字段回默认，不污染其它字段；
 *   4. `saveRailLayout` 是**读-改-写**：写一格不抹掉别的格（两页各记自己那份）；
 *   5. 写不进去（配额满）静默降级，读回来仍是默认。
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  RAIL_LAYOUT_DEFAULTS,
  RAIL_LAYOUT_KEY,
  RAIL_LAYOUT_VERSION,
  clearRailLayout,
  loadRailLayout,
  normalizeRailLayout,
  saveRailLayout,
  type RailStorage,
} from "./railLayout.ts";

/** 极简内存版 localStorage（够用即可，不实现 Storage 的全部方法） */
function mkStorage(
  init: Record<string, string> = {},
): RailStorage & { dump: () => Record<string, string> } {
  const m = new Map(Object.entries(init));
  return {
    getItem: (k) => m.get(k) ?? null,
    setItem: (k, v) => void m.set(k, v),
    removeItem: (k) => void m.delete(k),
    dump: () => Object.fromEntries(m),
  };
}

test("没有存储 → 全展开", () => {
  assert.deepEqual(loadRailLayout(null), RAIL_LAYOUT_DEFAULTS);
  assert.deepEqual(loadRailLayout(mkStorage()), RAIL_LAYOUT_DEFAULTS);
});

test("坏 JSON / 结构不对 / 版本不符 → 全展开，不抛", () => {
  assert.deepEqual(loadRailLayout(mkStorage({ [RAIL_LAYOUT_KEY]: "{{{" })), RAIL_LAYOUT_DEFAULTS);
  assert.deepEqual(
    loadRailLayout(mkStorage({ [RAIL_LAYOUT_KEY]: JSON.stringify({ v: 1, rails: "nope" }) })),
    RAIL_LAYOUT_DEFAULTS,
  );
  // 版本不符整份丢弃（宁可回默认，也不把半旧字段灌进界面）
  assert.deepEqual(
    loadRailLayout(
      mkStorage({ [RAIL_LAYOUT_KEY]: JSON.stringify({ v: 99, rails: { workshopNav: true } }) }),
    ),
    RAIL_LAYOUT_DEFAULTS,
  );
});

test("非布尔字段逐字段回默认，不污染其它字段", () => {
  const got = normalizeRailLayout({ workshopNav: "yes", workbenchLeft: true, workbenchRight: 1 });
  assert.equal(got.workshopNav, RAIL_LAYOUT_DEFAULTS.workshopNav);
  assert.equal(got.workbenchLeft, true);
  assert.equal(got.workbenchRight, RAIL_LAYOUT_DEFAULTS.workbenchRight);
});

test("写入是读-改-写：写一格不抹掉别的格", () => {
  const s = mkStorage();
  saveRailLayout({ workbenchLeft: true }, s);
  saveRailLayout({ workbenchRight: true }, s);
  assert.deepEqual(loadRailLayout(s), {
    ...RAIL_LAYOUT_DEFAULTS,
    workbenchLeft: true,
    workbenchRight: true,
  });
});

test("相册详情页左栏与工作台互不影响（同一条键、独立字段）", () => {
  const s = mkStorage();
  saveRailLayout({ albumDetailRail: true }, s);
  saveRailLayout({ workbenchLeft: true }, s);
  const got = loadRailLayout(s);
  assert.equal(got.albumDetailRail, true);
  assert.equal(got.workbenchLeft, true);
  assert.equal(got.workbenchRight, false);
  assert.equal(got.workshopNav, false);
});

test("写进去的读得回来，且带版本号", () => {
  const s = mkStorage();
  saveRailLayout({ workshopNav: true }, s);
  const blob = JSON.parse(s.dump()[RAIL_LAYOUT_KEY]) as { v: number; rails: unknown };
  assert.equal(blob.v, RAIL_LAYOUT_VERSION);
  assert.equal(loadRailLayout(s).workshopNav, true);
});

test("配额满（setItem 抛错）静默降级，读回来仍是默认", () => {
  const s = mkStorage();
  const broken: RailStorage = {
    getItem: s.getItem,
    setItem: () => {
      throw new Error("QuotaExceededError");
    },
    removeItem: s.removeItem,
  };
  assert.doesNotThrow(() => saveRailLayout({ workbenchLeft: true }, broken));
  assert.deepEqual(loadRailLayout(broken), RAIL_LAYOUT_DEFAULTS);
});

test("新增模块侧栏各自记忆，且坏字段回默认不影响既有栏位", () => {
  const s = mkStorage();
  saveRailLayout({ smartNav: true, albumLibraryRail: true }, s);
  const got = loadRailLayout(s);
  assert.equal(got.smartNav, true);
  assert.equal(got.albumLibraryRail, true);
  assert.equal(got.scanNav, false);
  assert.equal(got.workshopNav, false);

  const dirty = normalizeRailLayout({ smartNav: "collapsed", scanNav: true });
  assert.equal(dirty.smartNav, false);
  assert.equal(dirty.scanNav, true);
  assert.equal(dirty.albumLibraryRail, false);
});

test("清空后回到全展开，且键被删掉", () => {
  const s = mkStorage();
  saveRailLayout({ workbenchLeft: true }, s);
  clearRailLayout(s);
  assert.equal(s.getItem(RAIL_LAYOUT_KEY), null);
  assert.deepEqual(loadRailLayout(s), RAIL_LAYOUT_DEFAULTS);
});
