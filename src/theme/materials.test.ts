/**
 * 材质注册表单元测试（FEAT-252）
 *
 * 钉死「注册一条即全站生效」所需的三条不变量：
 *   1. prefs 白名单、默认值、body 类名全部由注册表派生（不手写、不漂移）；
 *   2. 未知 / 历史遗留的材质名一律回落默认档，绝不抛错；
 *   3. 应用引擎按注册表清旧类 —— 切档后 body 上只留当前档的类。
 *
 * 加材质时本文件不用改：所有断言都是对 MATERIALS 的遍历（见 probe-add-material.ps1）。
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  DEFAULT_MATERIAL_ID,
  MATERIALS,
  MATERIAL_IDS,
  getMaterial,
  isMaterialId,
} from "./materials.ts";
import { applyMaterialTo, materialBackdropCss } from "./applyMaterial.ts";
import { DEFAULTS, normalizePrefs } from "../utils/prefs.ts";

/** 极简 body 桩：只实现引擎用到的 classList / setAttribute */
function makeBody(): HTMLElement {
  const set = new Set<string>();
  return {
    classList: {
      toggle(name: string, force?: boolean) {
        if (force) set.add(name);
        else set.delete(name);
        return set.has(name);
      },
      add: (n: string) => set.add(n),
      remove: (n: string) => set.delete(n),
      contains: (n: string) => set.has(n),
    },
    setAttribute() {},
    getAttribute: () => null,
    __classes: () => [...set],
  } as unknown as HTMLElement & { __classes: () => string[] };
}

test("注册表自洽：id 唯一、bodyClass 唯一、默认档在表内", () => {
  assert.equal(new Set(MATERIAL_IDS).size, MATERIALS.length);
  assert.equal(new Set(MATERIALS.map((m) => m.bodyClass)).size, MATERIALS.length);
  assert.ok(MATERIAL_IDS.includes(DEFAULT_MATERIAL_ID));
  assert.equal(DEFAULTS.material, DEFAULT_MATERIAL_ID);
});

test("prefs 白名单已派生：每个注册材质都被 normalizePrefs 原样接受", () => {
  for (const id of MATERIAL_IDS) {
    assert.equal(normalizePrefs({ material: id }).material, id, `材质 ${id} 不在白名单里`);
  }
});

test("未注册的材质名回落默认档，不抛错", () => {
  // 用「注册 id + 后缀」构造必然未注册的值，避免与将来新增的材质撞名
  const unknowns = [...MATERIAL_IDS.map((id) => `${id}-legacy`), "glazed", "widgetMaterial"];
  for (const raw of [...unknowns, "", null, 123, undefined]) {
    assert.equal(normalizePrefs({ material: raw }).material, DEFAULT_MATERIAL_ID);
  }
  assert.equal(getMaterial("definitely-not-a-material").id, DEFAULT_MATERIAL_ID);
  assert.equal(isMaterialId("definitely-not-a-material"), false);
});

test("应用引擎按注册表清旧类：切档后 body 只留当前档的类", () => {
  const body = makeBody() as HTMLElement & { __classes: () => string[] };
  const target = MATERIALS[MATERIALS.length - 1];

  applyMaterialTo(body, target.id);
  assert.deepEqual(body.__classes(), [target.bodyClass]);

  for (const m of MATERIALS) {
    applyMaterialTo(body, m.id);
    assert.deepEqual(body.__classes(), [m.bodyClass], `切到 ${m.id} 后类名不干净`);
  }
});

test("backdrop 判定单点：不开滤镜的档给 none，其余引用 blur 令牌", () => {
  for (const m of MATERIALS) {
    const css = materialBackdropCss(m.id);
    if (!m.backdrop) {
      assert.equal(css, "none", `${m.id} 应显式下发 none（内联会盖掉类规则）`);
    } else if (m.optics === "refraction") {
      /* 折射档的光学长在伪元素上，宿主必须保持不模糊 ——
         否则伪元素采样到的是宿主已模糊的画面，边缘弯折会完全不可见
         （实测：单层边缘 std = 0，双层边缘 std = 51）。 */
      assert.equal(css, "none", `${m.id} 是折射档，宿主不应再叠一层模糊`);
    } else {
      assert.match(css, /blur\(var\(--glass-blur\)\)/, `${m.id} 应引用令牌`);
    }
  }
});

test("FEAT-298 磨砂档：注册为折射档，且带 rf-glass 的光学分级", () => {
  const frost = MATERIALS.find((m) => m.id === "frost");
  assert.ok(frost, "缺磨砂玻璃档");
  assert.equal(frost?.bodyClass, "mat-frost");
  assert.equal(frost?.optics, "refraction");
  assert.equal(frost?.backdrop, true);
  assert.equal(frost?.widget, "glass");
  assert.ok((frost?.budgetMaxSurfaces ?? 0) > 0, "折射档必须登记预算");
  /* rf 的 Look::regular：暗玻璃 lum 0.80 / contrast 1.0，亮玻璃 lum 1.0 / contrast 0.9 */
  assert.deepEqual(frost?.grade?.dark, [0.8, 1]);
  assert.deepEqual(frost?.grade?.light, [1, 0.9]);
  /* 棱色必须两档都给（浅底 / 深底） */
  assert.ok(frost?.rim?.light.specular && frost?.rim?.dark.specular);
});

test("每个材质的 grade/rim 两档都齐（缺一档 = 换背景明度时有一条路没值）", () => {
  for (const m of MATERIALS) {
    if (m.grade) {
      assert.equal(m.grade.light.length, 2, `${m.id} 的 grade.light 必须是 [brightness, contrast]`);
      assert.equal(m.grade.dark.length, 2, `${m.id} 的 grade.dark 必须是 [brightness, contrast]`);
    }
    if (m.rim) {
      assert.ok(m.rim.light.specular && m.rim.light.depth, `${m.id} 的 rim.light 不全`);
      assert.ok(m.rim.dark.specular && m.rim.dark.depth, `${m.id} 的 rim.dark 不全`);
    }
  }
});
