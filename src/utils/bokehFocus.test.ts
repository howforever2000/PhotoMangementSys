/**
 * `utils/bokehFocus.ts` 单元测试
 *
 * 对焦框的换算决定了「框拖到哪、哪就清晰」：
 * 深度口径（near 1 = 最近）与参数 `focus`（0 = 最近、100 = 最远）必须和
 * `depth_effects.bokeh` 的 `focus = 1 - focus/100` 严格一致，反了就是「框对着脸、背景清晰」。
 */
import { describe, test } from "node:test";
import assert from "node:assert/strict";

import {
  containRect,
  focusFromNear,
  gridUsable,
  nearAt,
  nearestPoint,
  type DepthGrid,
} from "./bokehFocus.ts";

/** 2×2 网格：左上最近(1000) 右上 700 左下 300 右下最远(0) */
const GRID: DepthGrid = { width: 2, height: 2, near: [1000, 700, 300, 0] };

describe("containRect", () => {
  test("容器比图片更宽时左右留黑、高度顶满", () => {
    const r = containRect(400, 200, 1);
    assert.deepEqual(r, { left: 100, top: 0, width: 200, height: 200 });
  });

  test("容器比图片更高时上下留黑、宽度顶满", () => {
    const r = containRect(200, 400, 2);
    assert.deepEqual(r, { left: 0, top: 150, width: 200, height: 100 });
  });

  test("宽高比非法时按 1:1 兜底，尺寸为 0 时返回空矩形", () => {
    assert.deepEqual(containRect(100, 100, 0), { left: 0, top: 0, width: 100, height: 100 });
    assert.deepEqual(containRect(0, 100, 1), { left: 0, top: 0, width: 0, height: 0 });
  });
});

describe("gridUsable", () => {
  test("尺寸与数据长度对得上才算可用", () => {
    assert.equal(gridUsable(GRID), true);
    assert.equal(gridUsable(null), false);
    assert.equal(gridUsable({ width: 1, height: 4, near: [0, 1, 2, 3] }), false);
    assert.equal(gridUsable({ width: 2, height: 2, near: [0, 1] }), false);
  });
});

describe("nearAt", () => {
  test("四个角取到各自格子的深度", () => {
    assert.equal(nearAt(GRID, { x: 0, y: 0 }), 1);
    assert.equal(nearAt(GRID, { x: 1, y: 0 }), 0.7);
    assert.equal(nearAt(GRID, { x: 0, y: 1 }), 0.3);
    assert.equal(nearAt(GRID, { x: 1, y: 1 }), 0);
  });

  test("中心是双线性平均；越界坐标按边界夹取", () => {
    assert.ok(Math.abs(nearAt(GRID, { x: 0.5, y: 0.5 }) - 0.5) < 1e-6);
    assert.equal(nearAt(GRID, { x: -3, y: -3 }), 1);
    assert.equal(nearAt(GRID, { x: 9, y: 9 }), 0);
  });
});

describe("focusFromNear", () => {
  test("最近处对焦 = focus 0，最远处 = focus 100", () => {
    assert.equal(focusFromNear(1), 0);
    assert.equal(focusFromNear(0), 100);
    assert.equal(focusFromNear(0.7), 30);
  });

  test("四舍五入并夹取到 0..100", () => {
    assert.equal(focusFromNear(0.666), 33);
    assert.equal(focusFromNear(1.5), 0);
    assert.equal(focusFromNear(-1), 100);
  });
});

describe("nearestPoint", () => {
  test("focus 0（最近）落在 near=1 的格子中心", () => {
    assert.deepEqual(nearestPoint(GRID, 0), { x: 0.25, y: 0.25 });
  });

  test("focus 100（最远）落在 near=0 的格子中心", () => {
    assert.deepEqual(nearestPoint(GRID, 100), { x: 0.75, y: 0.75 });
  });

  test("focus 30（目标近 0.7）落在 near=700 的格子", () => {
    assert.deepEqual(nearestPoint(GRID, 30), { x: 0.75, y: 0.25 });
  });

  test("同样接近时优先靠近 prefer（框不会跳到画面另一头）", () => {
    const flat: DepthGrid = { width: 2, height: 2, near: [500, 500, 500, 500] };
    assert.deepEqual(nearestPoint(flat, 50, { x: 0.9, y: 0.9 }), { x: 0.75, y: 0.75 });
    assert.deepEqual(nearestPoint(flat, 50, { x: 0.1, y: 0.1 }), { x: 0.25, y: 0.25 });
  });

  test("框拖到某点后换算的 focus，再反推位置仍留在该点附近（往返自洽）", () => {
    const p = { x: 0.75, y: 0.25 };
    const focus = focusFromNear(nearAt(GRID, p));
    assert.equal(focus, 30);
    assert.deepEqual(nearestPoint(GRID, focus, p), p);
  });
});
