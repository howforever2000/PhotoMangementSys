/**
 * 拼图格子投放层几何 · 纯函数单测（FEAT-276）
 *
 * 钉住「工作台把照片拖到拼图某格」的坐标换算：
 *   1. 纯拼图：投放格 = 拼图版式元素矩形，整幅宽高比 = 拼图宽高比；
 *   2. 边框套拼图 · contain：拼图等比缩进边框图片窗口并居中，格子落在窗口内；
 *   3. 边框套拼图 · cover：拼图放大铺满窗口，格子可超出窗口（会被窗口裁掉）；
 *   4. 边框 ratio='photo'：成品画布跟随拼图宽高比。
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { buildCollageDoc, templateForCount } from "./collageLayout.ts";
import type { FrameDoc } from "./frameLayout.ts";
import { collageDropGeometry } from "./collageDrop.ts";

const near = (a: number, b: number, eps = 0.005) => Math.abs(a - b) <= eps;

function frameDoc(box: { x: number; y: number; w: number; h: number; fit?: "cover" | "contain" }, ratio: FrameDoc["ratio"] = "1:1"): FrameDoc {
  return {
    version: 1,
    ratio,
    bg: "#ffffff",
    longEdge: 2000,
    elements: [
      { id: "p", type: "photo", x: box.x, y: box.y, w: box.w, h: box.h, fit: box.fit ?? "contain", radius: 0, strokeWidth: 0, strokeColor: "#111", srcIndex: 0, opacity: 1 },
    ],
  };
}

test("纯拼图：格子即版式元素，aspect = 拼图宽高比", () => {
  const doc = buildCollageDoc(templateForCount(4)); // 默认 1:1 四宫格
  const geo = collageDropGeometry(doc, null, 1.5);
  const photos = doc.elements.filter((e) => e.type === "photo");
  assert.equal(geo.cells.length, photos.length);
  assert.equal(geo.aspect, 1);
  geo.cells.forEach((c, i) => {
    assert.equal(c.index, doc.elements.indexOf(photos[i]));
    assert.ok(near(c.x, photos[i].x) && near(c.y, photos[i].y));
    assert.ok(near(c.w, photos[i].w) && near(c.h, photos[i].h));
  });
});

test("边框套拼图 · contain：拼图等比缩进窗口并居中，格子落在窗口内", () => {
  const cdoc = buildCollageDoc(templateForCount(4)); // 1:1
  const fdoc = frameDoc({ x: 0.1, y: 0.1, w: 0.8, h: 0.6, fit: "contain" }, "1:1");
  const geo = collageDropGeometry(cdoc, fdoc, 1.5);
  assert.equal(geo.aspect, 1);
  // 窗口像素 0.8×0.6，拼图 1:1 contain → 0.6×0.6，居中：左右各留 0.1，纵向顶到
  // 第一格（左上角，拼图内约 (0.02,0.02)）→ x≈0.1+0.1+0.02*0.6≈0.212，y≈0.1+0.02*0.6≈0.112
  const c0 = geo.cells[0];
  assert.ok(near(c0.x, 0.212, 0.02), `x=${c0.x}`);
  assert.ok(near(c0.y, 0.112, 0.02), `y=${c0.y}`);
  // 所有格子都在窗口范围内
  for (const c of geo.cells) {
    assert.ok(c.x >= 0.1 - 0.01 && c.x + c.w <= 0.9 + 0.01, `横向越界 ${JSON.stringify(c)}`);
    assert.ok(c.y >= 0.1 - 0.01 && c.y + c.h <= 0.7 + 0.01, `纵向越界 ${JSON.stringify(c)}`);
  }
});

test("边框套拼图 · cover：拼图铺满窗口，格子可超出窗口", () => {
  const cdoc = buildCollageDoc(templateForCount(4)); // 1:1
  // 窗口偏扁 0.8×0.4 → cover 时拼图高度按 0.8 铺满，纵向溢出
  const fdoc = frameDoc({ x: 0.1, y: 0.3, w: 0.8, h: 0.4, fit: "cover" }, "1:1");
  const geo = collageDropGeometry(cdoc, fdoc, 1.5);
  assert.equal(geo.cells.length, 4);
  // 拼图实际显示 0.8×0.8，纵向居中于 0.4 高窗口 → 上下各溢出 0.2
  // 第一格 y 应显著小于窗口顶 0.3
  assert.ok(geo.cells[0].y < 0.3, `cover 应溢出窗口顶，y=${geo.cells[0].y}`);
});

test("边框 ratio='photo'：成品画布跟随拼图宽高比", () => {
  const cdoc = buildCollageDoc(templateForCount(4), { ratio: "4:5" }); // 0.8
  const fdoc = frameDoc({ x: 0, y: 0, w: 1, h: 1 }, "photo");
  const geo = collageDropGeometry(cdoc, fdoc, 1.5);
  assert.ok(near(geo.aspect, 0.8), `aspect=${geo.aspect}`);
});

test("短边塞不满时 contain 也在窗口内", () => {
  const cdoc = buildCollageDoc(templateForCount(4), { ratio: "16:9" }); // 1.777
  const fdoc = frameDoc({ x: 0.05, y: 0.05, w: 0.9, h: 0.9, fit: "contain" }, "1:1");
  const geo = collageDropGeometry(cdoc, fdoc, 1.5);
  for (const c of geo.cells) {
    assert.ok(c.x >= 0.05 - 0.02 && c.x + c.w <= 0.95 + 0.02, `横向越界 ${JSON.stringify(c)}`);
    assert.ok(c.y >= 0.05 - 0.02 && c.y + c.h <= 0.95 + 0.02, `纵向越界 ${JSON.stringify(c)}`);
  }
});
