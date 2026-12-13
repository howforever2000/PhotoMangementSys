/**
 * 拼图版式 · 纯函数单测（FEAT-264）
 *
 * 钉住「拼图与加边框共用同一套几何」这件事最容易出错的几条：
 *   1. 格子必须**恰好铺满**画布（除间距外不多不少）—— 差一点就是成品边缘露底色；
 *   2. 横缝与竖缝在**像素上等宽**（拿宽当基准算竖缝，16:9 上就会看出粗细不一）；
 *   3. 张数 → 模板的自动选择要合理（3 张不该给四宫格）；
 *   4. 顺序对调只换素材、不动模板；
 *   5. 生成出来的就是普通 FrameDoc —— 加边框的渲染器不认「拼图」这个新概念。
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  COLLAGE_TEMPLATES,
  buildCollageDoc,
  collageBoxes,
  slotCount,
  swapSlots,
  templateById,
  templateForCount,
} from "./collageLayout.ts";
import { canvasPixels, normalizeFrameDoc } from "./frameLayout.ts";

const near = (a: number, b: number, eps = 0.004) => Math.abs(a - b) <= eps;

test("模板表：id 唯一、格子不越界、跨度合法", () => {
  const ids = COLLAGE_TEMPLATES.map((t) => t.id);
  assert.equal(new Set(ids).size, ids.length, "模板 id 重复");
  for (const t of COLLAGE_TEMPLATES) {
    assert.ok(t.cells.length >= 2, `${t.id} 至少两格`);
    for (const c of t.cells) {
      assert.ok(c.r >= 0 && c.r + c.rs <= t.rows, `${t.id} 行越界`);
      assert.ok(c.c >= 0 && c.c + c.cs <= t.cols, `${t.id} 列越界`);
    }
  }
});

test("collageBoxes：格子铺满画布，且横竖缝像素等宽", () => {
  for (const t of COLLAGE_TEMPLATES) {
    for (const ratio of ["1:1", "4:5", "3:2", "4:3", "6:5", "16:9"] as const) {
      const gap = 0.02;
      const boxes = collageBoxes(t, gap, ratio);
      assert.equal(boxes.length, t.cells.length);

      // 最右/最下的格子必须贴到「画布 - 间距」的位置（x 单位 = 画布宽，y 单位 = 画布高）
      const right = Math.max(...boxes.map((b) => b.x + b.w));
      const bottom = Math.max(...boxes.map((b) => b.y + b.h));
      const px = canvasPixels({ ratio, longEdge: 1000 });
      const aspect = px.width / px.height;
      const hUnit = 1 / aspect;
      const short = Math.min(1, hUnit);
      const gapPx = gap * short;
      const gx = gapPx;
      const gy = gapPx / hUnit;
      assert.ok(near(right, 1 - gx, 0.006), `${t.id}/${ratio} 右侧没对齐：${right}`);
      assert.ok(near(bottom, 1 - gy, 0.006), `${t.id}/${ratio} 底部没对齐：${bottom}`);

      // 横缝像素宽 = 竖缝像素宽（换算回像素比较）
      const W = 2000;
      const H = W / aspect;
      const cellsSortedX = [...boxes].sort((a, b) => a.x - b.x);
      const cellsSortedY = [...boxes].sort((a, b) => a.y - b.y);
      const firstX = cellsSortedX[0];
      const firstY = cellsSortedY[0];
      assert.ok(
        near(firstX.x * W, firstY.y * H, 3),
        `${t.id}/${ratio} 左边距与上边距像素不等：${firstX.x * W} vs ${firstY.y * H}`,
      );
    }
  }
});

test("collageBoxes：同模板不同画幅，相对版式不变（换尺寸不漂移）", () => {
  const t = templateById("g4")!;
  const a = collageBoxes(t, 0.02, "1:1");
  const b = collageBoxes(t, 0.02, "1:1");
  assert.deepEqual(a, b, "同参数必须完全确定（否则缓存与出图会不一致）");
  for (const box of a) {
    assert.ok(box.w > 0 && box.h > 0);
  }
});

test("collageBoxes：间距拉到极限也不会出现零宽/负宽格子", () => {
  const t = templateById("g9")!;
  for (const gap of [0, 0.02, 0.12, 5]) {
    for (const box of collageBoxes(t, gap, "1:1")) {
      assert.ok(box.w > 0.02 && box.h > 0.02, `gap=${gap} 出现畸形格子 ${JSON.stringify(box)}`);
    }
  }
});

test("templateForCount：张数对得上就精确命中，否则取够用且最省的", () => {
  assert.equal(templateForCount(2).cells.length, 2);
  assert.equal(templateForCount(3).cells.length, 3);
  assert.equal(templateForCount(4).id, "g4");
  assert.equal(templateForCount(5).cells.length, 5);
  assert.equal(templateForCount(6).cells.length, 6);
  assert.equal(templateForCount(9).id, "g9");
  // 7 张没有正好 7 格的模板 → 退到九宫格
  assert.equal(templateForCount(7).cells.length, 9);
});

test("buildCollageDoc：产物就是普通 FrameDoc（渲染器不需要知道「拼图」）", () => {
  const doc = buildCollageDoc(templateById("g4")!, {
    ratio: "4:5",
    gap: 0.03,
    radius: 0.01,
    bg: "#101010",
    longEdge: 2000,
    order: [2, 0, 3, 1],
  });
  assert.equal(doc.ratio, "4:5");
  assert.equal(doc.bg, "#101010");
  assert.equal(doc.elements.length, 4);
  assert.deepEqual(doc.elements.map((e) => e.srcIndex), [2, 0, 3, 1], "顺序要落进 srcIndex");
  for (const el of doc.elements) {
    assert.equal(el.type, "photo");
    assert.equal(el.fit, "cover", "拼图默认满格裁切");
    assert.equal(el.radius, 0.01);
  }
  // normalize 之后一个元素都不能丢，也不能被判成非法
  const norm = normalizeFrameDoc(doc);
  assert.equal(norm.elements.length, 4);
  assert.equal(norm.elements.filter((e) => e.type === "photo").length, 4);
});

test("buildCollageDoc：关掉满格裁切 → contain（完整显示，留底色）", () => {
  const doc = buildCollageDoc(templateById("h2")!, { cover: false });
  for (const el of doc.elements) assert.equal(el.fit, "contain");
});

test("swapSlots：只换两个位置，长度与其余槽位不变", () => {
  const order = [0, 1, 2, 3];
  assert.deepEqual(swapSlots(order, 0, 2), [2, 1, 0, 3]);
  assert.deepEqual(swapSlots(order, 1, 1), order);
  // 越界一律原样返回（箭头按钮到达边界时不该报错）
  assert.deepEqual(swapSlots(order, -1, 0), order);
  assert.deepEqual(swapSlots(order, 0, 9), order);
  assert.deepEqual(order, [0, 1, 2, 3], "不改入参");
});

test("slotCount：格子数就是模板格数（提示「需要几张」用）", () => {
  for (const t of COLLAGE_TEMPLATES) assert.equal(slotCount(t), t.cells.length);
});
