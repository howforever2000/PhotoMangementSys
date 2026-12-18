/**
 * 加边框布局模型 · 单测（FEAT-256）
 *
 * 守的是「几何约定」这类最容易悄悄漂移的东西：
 *   - 比例 → 像素的换算（预览与 Python 出图共用同一口径）；
 *   - 占位符替换（缺值保留原文、大小写不敏感）；
 *   - 坏布局的容错（读坏 localStorage 不能让画布空掉）；
 *   - 编辑操作的**不可变**语义（不改入参，父组件才敢只比引用）；
 *   - 出图计划（逐张 vs 拼贴）与 Python 侧一致。
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  FRAME_PRESETS,
  RATIO_ASPECT,
  addElement,
  alignElement,
  applyTokens,
  canvasPixels,
  duplicateElement,
  frameJobPlan,
  holeRects,
  moveElement,
  normalizeFrameDoc,
  normalizeElement,
  patchElement,
  photoElement,
  reorderElement,
  resizeElement,
  snapPosition,
  textElement,
  tokensFromMeta,
} from "./frameLayout.ts";

test("canvasPixels：长边固定，短边按比例（竖图也不例外）", () => {
  assert.deepEqual(canvasPixels({ ratio: "3:2", longEdge: 3000 }), { width: 3000, height: 2000 });
  assert.deepEqual(canvasPixels({ ratio: "1:1", longEdge: 3000 }), { width: 3000, height: 3000 });
  // 竖图：长边是**高**
  const tall = canvasPixels({ ratio: "4:5", longEdge: 3000 });
  assert.equal(tall.height, 3000);
  assert.equal(tall.width, 2400);
  // 跟随原图：用传入的宽高比
  assert.deepEqual(canvasPixels({ ratio: "photo", longEdge: 1200 }, 2), { width: 1200, height: 600 });
  // 比例表本身自洽
  assert.equal(canvasPixels({ ratio: "16:9", longEdge: 1600 }).height, 900);
  assert.ok(Math.abs(RATIO_ASPECT["4:5"] - 0.8) < 1e-9);
  // 6:5 = 胶片条（齿孔带需要比 3:2 更窄的画布才像胶片）
  assert.deepEqual(canvasPixels({ ratio: "6:5", longEdge: 3000 }), { width: 3000, height: 2500 });
});

test("holeRects：方孔、两端对齐、按宽度自动算孔数", () => {
  const band = holeRects(2880, 117);
  assert.ok(band.length >= 8, "3000px 长的齿孔带不能只排几个孔");
  // 方孔：宽 = 高（用比例算会被画布宽高比拉长）
  for (const h of band) assert.equal(h.w, h.h);
  // 两端对齐：首孔贴左、末孔贴右
  assert.equal(band[0].x, 0);
  assert.ok(Math.abs(band[band.length - 1].x + band[band.length - 1].w - 2880) < 1e-9);
  // 间距均分
  const gaps = band.slice(1).map((h, i) => h.x - (band[i].x + band[i].w));
  for (const g of gaps) assert.ok(Math.abs(g - gaps[0]) < 1e-9, "孔距必须相等");
  // 垂直居中
  assert.ok(Math.abs(band[0].y + band[0].h / 2 - 117 / 2) < 1e-9);
});

test("holeRects：孔高跟着盒子高度走，孔数随宽度增加", () => {
  const small = holeRects(2880, 60);
  const big = holeRects(2880, 120);
  assert.ok(big.length < small.length, "孔变大，孔数自然变少");
  assert.equal(small[0].h, 60);
  assert.equal(big[0].h, 120);
  // 退入参数不能抛错、不能返回负尺寸
  assert.deepEqual(holeRects(0, 0), []);
  assert.ok(holeRects(10, 1000).every((h) => h.w > 0 && h.h > 0));
});

test("applyTokens：已知键替换、未知键保留原文、键名大小写不敏感", () => {
  const tokens = { date: "2024-12-21", shutter: "1/3000s" };
  assert.equal(applyTokens("{date} {shutter}", tokens), "2024-12-21 1/3000s");
  assert.equal(applyTokens("{DATE}", tokens), "2024-12-21");
  // 打错/缺值保留原文：用户能在预览里立刻看出问题，而不是看到一个空洞
  assert.equal(applyTokens("{camera}", tokens), "{camera}");
  assert.equal(applyTokens("", tokens), "");
  assert.equal(applyTokens("没有占位符", tokens), "没有占位符");
});

test("tokensFromMeta：时间拆成日期/时间，机型/镜头照原样透传", () => {
  const t = tokensFromMeta("D:\\photos\\DJI_0001.jpg", {
    shoot_time: "2024-12-21 10:57:25",
    shutter_speed: "1/3000s",
    aperture: "f/1.7",
    iso: "100",
    focal_length: "6.72mm",
    camera: "DJI FC8482",
  });
  assert.equal(t.filename, "DJI_0001.jpg");
  assert.equal(t.date, "2024-12-21");
  assert.equal(t.time, "10:57");
  assert.equal(t.year, "2024");
  assert.equal(t.iso, "ISO 100");
  assert.equal(t.camera, "DJI FC8482");
  // 缺值的键被删掉 → applyTokens 会保留原文（不会悄悄变空白）
  assert.equal(t.lens, undefined);
  assert.equal(applyTokens("{lens}", t), "{lens}");
});

test("normalizeFrameDoc：坏输入能修就修，绝不整份失败", () => {
  const empty = normalizeFrameDoc(null);
  assert.equal(empty.version, 1);
  assert.ok(empty.elements.length >= 1, "没有元素时补一张照片，画布不能是空的");

  const bad = normalizeFrameDoc({
    ratio: "9:16", // 不在支持列表 → 回落 photo
    longEdge: 999999, // 夹到上限内
    bg: "not-a-color", // 非法颜色 → 白底
    elements: [
      { type: "text", x: "a", w: -5, text: 123 },
      { type: "unknown" }, // 未知类型 → 丢掉
      null,
    ],
  });
  assert.equal(bad.ratio, "photo");
  assert.ok(bad.longEdge <= 12000);
  assert.equal(bad.bg, "#ffffff");
  assert.equal(bad.elements.length, 1);
  const text = bad.elements[0];
  assert.equal(text.type, "text");
  assert.equal(text.x, 0);
  assert.ok(text.w > 0, "宽度被夹到正数");
  assert.equal(text.fontSize! > 0, true);
});

test("normalizeElement：比例与字号都有下限，不会出现 0 尺寸元素", () => {
  const el = normalizeElement({ type: "photo", w: 0, h: 0, radius: 9, strokeWidth: -1, srcIndex: -3 });
  assert.ok(el);
  assert.equal(el!.w >= 0.002, true);
  assert.equal(el!.h >= 0.001, true);
  assert.equal(el!.radius, 0.5);
  assert.equal(el!.strokeWidth, 0);
  assert.equal(el!.srcIndex, 0);
});

test("编辑操作是纯函数：不改入参，返回新文档", () => {
  const doc = normalizeFrameDoc({ elements: [photoElement(0)] });
  const id = doc.elements[0].id;
  const moved = moveElement(doc, id, 0.1, 0.05);
  assert.notEqual(moved, doc, "返回新文档");
  assert.equal(doc.elements[0].x, 0.08, "原文档未被改写");
  assert.equal(moved.elements[0].x, 0.18);
  assert.ok(Math.abs(moved.elements[0].y - 0.13) < 1e-9);

  const resized = resizeElement(doc, id, -10, -10);
  assert.equal(resized.elements[0].w, 0.005, "最小 0.5% 画布，缩不成看不见的线");
  assert.equal(resized.elements[0].h, 0.002);

  const patched = patchElement(doc, id, { srcIndex: 2 });
  assert.equal(patched.elements[0].srcIndex, 2);
  assert.equal(patchElement(doc, "不存在", { x: 0 }), doc, "找不到元素时原样返回");
});

test("层级 / 对齐 / 复制", () => {
  const a = textElement("A");
  const b = textElement("B", { x: 0.3 });
  const doc = addElement(normalizeFrameDoc({ elements: [photoElement(0)] }), a);
  const doc2 = addElement(doc, b);
  assert.deepEqual(
    doc2.elements.map((e) => e.id).slice(-2),
    [a.id, b.id],
  );
  const up = reorderElement(doc2, a.id, 1);
  assert.equal(up.elements[up.elements.length - 2].id, b.id);
  assert.equal(up.elements[up.elements.length - 1].id, a.id);

  const centered = alignElement(doc2, b.id, "center");
  const cb = centered.elements.find((e) => e.id === b.id)!;
  assert.ok(Math.abs(cb.x - (1 - cb.w) / 2) < 1e-9);

  const dup = duplicateElement(doc2, b.id);
  assert.equal(dup.elements.length, doc2.elements.length + 1);
  const copy = dup.elements[dup.elements.length - 1];
  assert.notEqual(copy.id, b.id, "副本必须有新 id");
  assert.equal(copy.text, b.text);
});

test("snapPosition：贴近画布边/中线时吸附，远离时不动", () => {
  // 左边贴 0
  assert.equal(snapPosition(0.005, 0.4, 0.2, 0.1).x, 0);
  // 水平居中：x=(1-w)/2
  assert.equal(snapPosition(0.399, 0.4, 0.2, 0.1).x, 0.4);
  // 右边贴 1
  assert.equal(snapPosition(0.797, 0.4, 0.2, 0.1).x, 0.8);
  // 远离吸附点：原样返回
  assert.equal(snapPosition(0.23, 0.37, 0.2, 0.1).x, 0.23);
  assert.equal(snapPosition(0.23, 0.37, 0.2, 0.1).y, 0.37);
});

test("frameJobPlan：单图版式逐张出片，多图版式拼成一张", () => {
  const one = normalizeFrameDoc({ elements: [photoElement(0)] });
  assert.deepEqual(frameJobPlan(one, 5), { mode: "batch", jobs: 5 });
  assert.deepEqual(frameJobPlan(one, 0), { mode: "batch", jobs: 1 });

  const collage = normalizeFrameDoc({ elements: [photoElement(0), photoElement(1)] });
  assert.deepEqual(frameJobPlan(collage, 5), { mode: "collage", jobs: 1 });

  // 两个元素引用同一张照片 → 仍是批处理（否则会白白拼出一张重复图）
  const same = normalizeFrameDoc({ elements: [photoElement(0), photoElement(0)] });
  assert.equal(frameJobPlan(same, 3).mode, "batch");
});

test("预设：每一份都能被 normalize 完整保留下来", () => {
  assert.ok(FRAME_PRESETS.length >= 5);
  for (const p of FRAME_PRESETS) {
    const built = p.build();
    const doc = normalizeFrameDoc(built);
    assert.equal(doc.elements.length, built.elements.length, `${p.id} 丢了元素`);
    for (const el of doc.elements) {
      assert.ok(el.w > 0 && el.h > 0, `${p.id} 出现零尺寸元素`);
      if (el.type === "photo") assert.ok((el.srcIndex ?? 0) >= 0);
    }
  }
});

test("预设：磨砂玻璃 = 原图铺满模糊底 + 中间清晰原图（无文字）", () => {
  const p = FRAME_PRESETS.find((x) => x.id === "frost");
  assert.ok(p, "缺磨砂玻璃预设");
  const doc = normalizeFrameDoc(p.build());
  const photos = doc.elements.filter((e) => e.type === "photo");
  assert.equal(photos.length, 2);
  const bg = photos.find((e) => (e.blur ?? 0) > 0);
  const fg = photos.find((e) => !(e.blur ?? 0));
  assert.ok(bg && fg, "底图要模糊、前景要清晰");
  assert.equal(bg.fit, "cover");
  assert.ok((bg.blur ?? 0) > 0.03, "磨砂底模糊半径太小会看不出");
  assert.ok(fg.w < 1 && fg.x > 0, "前景要内缩留出磨砂边框");
  assert.equal(doc.elements.filter((e) => e.type === "text").length, 0, "无文字");
});

test("normalizeElement：blur/veil 夹到合法区间并默认 0", () => {
  const a = normalizeElement({ type: "photo", blur: 9, veil: 5 });
  assert.ok(a, "规范化结果不应为 null");
  assert.equal(a.blur, 0.5);
  assert.equal(a.veil, 1);
  const b = normalizeElement({ type: "photo" });
  assert.ok(b, "规范化结果不应为 null");
  assert.equal(b.blur, 0);
  assert.equal(b.veil, 0);
});

test("预设：胶片边框必须真的有齿孔带（上下一共两条）", () => {
  const films = FRAME_PRESETS.filter((p) => p.id.startsWith("film"));
  // 用户口径（2026-12-13）：只留常用的一档，浅色扫描 / 电影扫描已下线
  assert.equal(films.length, 1, "胶片只留一档");
  for (const p of films) {
    const doc = p.build();
    assert.equal(doc.ratio, "6:5", `${p.id} 应当用胶片条比例`);
    const bands = doc.elements.filter((e) => e.type === "holes");
    assert.equal(bands.length, 2, `${p.id} 应当是上下两条齿孔带`);
    // 同一份几何：上带在上半、下带在下半
    assert.ok(bands[0].y < 0.5 && bands[1].y > 0.5, `${p.id} 齿孔带位置不对`);
    // 齿孔带占短边 13%（与 PhotoFrame 同口径）-> 允许±2%的版式微调
    assert.ok(Math.abs(bands[0].h - 0.0468) < 0.02, `${p.id} 孔高偏离太远`);
  }
});
