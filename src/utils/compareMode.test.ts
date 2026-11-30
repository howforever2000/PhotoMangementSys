/**
 * `utils/compareMode.ts` 单元测试
 *
 * 钉死的语义：
 *   1. **没有效果图时只有 `origin` 合法**——否则从「效果」模式切到一张没出片的照片，
 *      中间那块会整片空白（这是本次改造最容易漏的回归点）；
 *   2. 有效果图时非法值一律回落 `split`（默认档），而不是随手挑一个；
 *   3. 分段控件的按钮顺序由 `COMPARE_MODES` 决定，界面不自己排序；
 *   4. 角标文案「分模式」但不制造既有措辞漂移（split 仍是「原图」）。
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  availableModes,
  clampMode,
  COMPARE_MODES,
  modeTag,
  type CompareMode,
} from "./compareMode.ts";

/* ---------------- 可用模式 ---------------- */

test("没有效果图时可用模式只有 origin", () => {
  assert.deepEqual(availableModes(false), ["origin"]);
});

test("有效果图时三种模式都可选（顺序 origin → split → effect）", () => {
  assert.deepEqual(availableModes(true), ["origin", "split", "effect"]);
});

/* ---------------- clamp：无效果图 ---------------- */

test("没有效果图时，任何输入都回落 origin（不能让画面空白）", () => {
  const inputs: (string | undefined | null)[] = [
    "effect",
    "split",
    "origin",
    "bogus",
    "",
    undefined,
    null,
  ];
  for (const m of inputs) {
    assert.equal(clampMode(m, false), "origin", `输入 ${String(m)} 必须回落 origin`);
  }
});

/* ---------------- clamp：有效果图 ---------------- */

test("有效果图时：合法值原样返回", () => {
  assert.equal(clampMode("origin", true), "origin");
  assert.equal(clampMode("split", true), "split");
  assert.equal(clampMode("effect", true), "effect");
});

test("有效果图时：undefined / 非法值回落 split（默认档）", () => {
  assert.equal(clampMode(undefined, true), "split");
  assert.equal(clampMode(null, true), "split");
  assert.equal(clampMode("bogus", true), "split");
  assert.equal(clampMode("", true), "split");
});

/* ---------------- 界面顺序即真相源 ---------------- */

test("COMPARE_MODES 顺序是 origin → split → effect，且文案非空", () => {
  assert.deepEqual(
    COMPARE_MODES.map((o) => o.value),
    ["origin", "split", "effect"],
  );
  for (const o of COMPARE_MODES) {
    assert.ok(o.label.length > 0, `${o.value} 缺按钮文案`);
    assert.ok(o.hint.length > 0, `${o.value} 缺 title 提示`);
  }
});

test("availableModes 返回的每一项都出现在 COMPARE_MODES 里（防漂移）", () => {
  const known = new Set(COMPARE_MODES.map((o) => o.value));
  for (const m of availableModes(true)) {
    assert.ok(known.has(m), `${m} 不在 COMPARE_MODES 中`);
  }
  for (const m of availableModes(false)) {
    assert.ok(known.has(m), `${m} 不在 COMPARE_MODES 中`);
  }
});

/* ---------------- 角标文案 ---------------- */

test("角标文案四种组合", () => {
  const cases: [CompareMode, boolean, string][] = [
    ["split", true, "原图"],
    ["origin", true, "原图 · 整图"],
    ["effect", true, "效果 · 整图"],
    // 没有效果图时无论传什么都只可能是原图（clampMode 已保证模式是 origin）
    ["origin", false, "原图"],
  ];
  for (const [mode, hasAfter, want] of cases) {
    assert.equal(modeTag(mode, hasAfter), want, `${mode}/${hasAfter}`);
  }
});

test("没有效果图时角标一律「原图」（即使传了 effect）", () => {
  assert.equal(modeTag("effect", false), "原图");
  assert.equal(modeTag("split", false), "原图");
});

/* ---------------- 组合：clamp 之后一定自洽 ---------------- */

test("clampMode 的结果一定在 availableModes 里", () => {
  const inputs: (string | undefined | null)[] = ["origin", "split", "effect", "x", undefined, null];
  for (const hasAfter of [true, false]) {
    const ok = new Set(availableModes(hasAfter));
    for (const m of inputs) {
      const mode = clampMode(m, hasAfter);
      assert.ok(ok.has(mode), `hasAfter=${hasAfter} 输入 ${String(m)} → ${mode} 不在可选集`);
    }
  }
});
