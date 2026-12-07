/**
 * `utils/toolParamsMemory.ts` 单元测试 —— 创意工坊参数记忆
 *
 * 钉死五条不变量：
 *   1. 白名单外的字段永不落盘、也永不被恢复（肤色这类中性档不许被记住）；
 *   2. 类型不对 / 越界 / 枚举非法 → 一律退回默认值，绝不半信半疑地用；
 *   3. 版本不符或 JSON 坏掉 → 整份丢弃回默认（宁可丢记忆，不可灌脏值）；
 *   4. 写某个工具不覆盖别的工具；
 *   5. 「恢复默认」只清当前工具。
 *
 * 存储全部用注入的假对象，不依赖 Node 里没有的 localStorage。
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  REMEMBERED_FIELDS,
  TOOL_PARAMS_KEY,
  TOOL_PARAMS_VERSION,
  clearToolParams,
  coerceScalar,
  differsFromDefaults,
  loadToolParams,
  normalizeToolParams,
  saveToolParams,
  type ParamsStorage,
} from "./toolParamsMemory.ts";

/** 极简内存版 localStorage（够用即可，不实现 Storage 的全部方法） */
function mkStorage(init: Record<string, string> = {}): ParamsStorage & { dump: () => Record<string, string> } {
  const m = new Map(Object.entries(init));
  return {
    getItem: (k) => m.get(k) ?? null,
    setItem: (k, v) => void m.set(k, v),
    removeItem: (k) => void m.delete(k),
    dump: () => Object.fromEntries(m),
  };
}

const BEAUTY_DEFAULTS = { level: "0.6", texture: 35, skin: "natural" };
const RESHAPE_DEFAULTS = { slim: "0.15", eyes: "0.2", eyeBright: 10 };

test("白名单外的字段不恢复（肤色永远回默认）", () => {
  const got = normalizeToolParams(
    "local_beauty",
    { level: "0.8", texture: 60, skin: "fair" },
    BEAUTY_DEFAULTS,
  );
  assert.equal(got.level, "0.8");
  assert.equal(got.texture, 60);
  assert.equal(got.skin, "natural", "肤色不在白名单，必须回默认");
});

test("类型不对 → 回默认值", () => {
  const got = normalizeToolParams("local_beauty", { texture: "60", level: 7 }, BEAUTY_DEFAULTS);
  assert.equal(got.texture, 35);
  assert.equal(got.level, "0.6");
});

test("数值越界按调用方给的控件范围夹取", () => {
  const opts = { clamp: { texture: [0, 90] as const, eyeBright: [0, 100] as const } };
  assert.equal(normalizeToolParams("local_beauty", { texture: 999 }, BEAUTY_DEFAULTS, opts).texture, 90);
  assert.equal(normalizeToolParams("local_beauty", { texture: -3 }, BEAUTY_DEFAULTS, opts).texture, 0);
});

test("枚举非法 → 回默认；枚举合法 → 保留", () => {
  const allowed = { allowed: { eyes: ["0", "0.2", "0.3", "0.5"] } };
  assert.equal(normalizeToolParams("face_reshape", { eyes: "0.9" }, RESHAPE_DEFAULTS, allowed).eyes, "0.2");
  assert.equal(normalizeToolParams("face_reshape", { eyes: "0.5" }, RESHAPE_DEFAULTS, allowed).eyes, "0.5");
});

test("脏输入（null / 数组 / 数字）一律回默认", () => {
  for (const raw of [null, undefined, 42, "x", []]) {
    const got = normalizeToolParams("face_reshape", raw, RESHAPE_DEFAULTS);
    assert.deepEqual(got, RESHAPE_DEFAULTS);
  }
});

test("写盘只存白名单字段，且不动别的工具", () => {
  const s = mkStorage();
  saveToolParams("local_beauty", { level: "0.8", texture: 60, skin: "fair", outputDir: "/tmp" }, s);
  saveToolParams("face_reshape", { slim: "0.3", eyes: "0.2", eyeBright: 20 }, s);
  const blob = JSON.parse(s.dump()[TOOL_PARAMS_KEY]);
  assert.deepEqual(blob.tools.local_beauty, { level: "0.8", texture: 60 }, "skin / outputDir 不许落盘");
  assert.deepEqual(blob.tools.face_reshape, { slim: "0.3", eyes: "0.2", eyeBright: 20 });
  assert.equal(blob.v, TOOL_PARAMS_VERSION);
});

test("读回时经归一化，可直接与默认值合并", () => {
  const s = mkStorage();
  saveToolParams("face_reshape", { slim: "0.3", eyes: "0.2", eyeBright: 20 }, s);
  const got = loadToolParams("face_reshape", RESHAPE_DEFAULTS, {}, s);
  assert.deepEqual(got, { slim: "0.3", eyes: "0.2", eyeBright: 20 });
});

test("版本不符 → 整份丢弃回默认", () => {
  const s = mkStorage({
    [TOOL_PARAMS_KEY]: JSON.stringify({ v: 999, tools: { face_reshape: { slim: "0.8" } } }),
  });
  assert.deepEqual(loadToolParams("face_reshape", RESHAPE_DEFAULTS, {}, s), RESHAPE_DEFAULTS);
});

test("坏 JSON → 回默认且不抛", () => {
  const s = mkStorage({ [TOOL_PARAMS_KEY]: "{ 这不是 JSON" });
  assert.deepEqual(loadToolParams("local_beauty", BEAUTY_DEFAULTS, {}, s), BEAUTY_DEFAULTS);
});

test("清掉某工具只影响它自己", () => {
  const s = mkStorage();
  saveToolParams("local_beauty", { level: "0.8", texture: 60 }, s);
  saveToolParams("face_reshape", { slim: "0.3", eyes: "0.2", eyeBright: 20 }, s);
  clearToolParams("local_beauty", s);
  assert.deepEqual(loadToolParams("local_beauty", BEAUTY_DEFAULTS, {}, s), BEAUTY_DEFAULTS);
  assert.equal(loadToolParams("face_reshape", RESHAPE_DEFAULTS, {}, s).slim, "0.3", "别的工具不受影响");
});

test("清到一条不剩时把整条键删掉", () => {
  const s = mkStorage();
  saveToolParams("local_beauty", { level: "0.8" }, s);
  assert.ok(s.dump()[TOOL_PARAMS_KEY], "先有记录");
  clearToolParams("local_beauty", s);
  assert.equal(s.dump()[TOOL_PARAMS_KEY], undefined, "空表不该留键");
});

test("没有 localStorage 时全部走默认，不抛异常", () => {
  assert.deepEqual(loadToolParams("local_beauty", BEAUTY_DEFAULTS, {}, null), BEAUTY_DEFAULTS);
  saveToolParams("local_beauty", { level: "0.8" }, null);
  clearToolParams("local_beauty", null);
});

test("全是默认值 → 判定为「没调过」（不落记录）", () => {
  assert.equal(differsFromDefaults("local_beauty", { ...BEAUTY_DEFAULTS }, BEAUTY_DEFAULTS), false);
  assert.equal(differsFromDefaults("local_beauty", { ...BEAUTY_DEFAULTS, texture: 70 }, BEAUTY_DEFAULTS), true);
  // 白名单外的字段变了也不算「调过」（肤色永远回默认，不该触发落盘）
  assert.equal(differsFromDefaults("local_beauty", { ...BEAUTY_DEFAULTS, skin: "fair" }, BEAUTY_DEFAULTS), false);
});

// ─────────────────────────────────────────────────────────────────────
// 新增白名单：图库缩略图尺寸 / 分类匹配度 / AI 工作台
// ─────────────────────────────────────────────────────────────────────

const GRID_DEFAULTS = { cellSize: 160, gap: 8 };
const CATEGORY_DEFAULTS = { match: 70, mode: "ai" };
const WORKBENCH_DEFAULTS = {
  strength: 50,
  renderSteps: 20,
  prompt: "a cat",
  outputDir: "/tmp/out",
};

test("图库三处缩略图尺寸各自一桶，互不干扰", () => {
  // 用户明确要求收藏页 / 人物页可以与主图库分开调，所以同名字段必须分桶存
  const s = mkStorage();
  saveToolParams("grid_photo", { cellSize: 120 }, s);
  saveToolParams("grid_person", { cellSize: 200 }, s);
  saveToolParams("grid_collection", { cellSize: 260 }, s);
  assert.equal(loadToolParams("grid_photo", GRID_DEFAULTS, {}, s).cellSize, 120);
  assert.equal(loadToolParams("grid_person", GRID_DEFAULTS, {}, s).cellSize, 200);
  assert.equal(loadToolParams("grid_collection", GRID_DEFAULTS, {}, s).cellSize, 260);
});

test("cellSize 越界按 clamp 夹取", () => {
  const s = mkStorage();
  saveToolParams("grid_photo", { cellSize: 9999 }, s);
  const opts = { clamp: { cellSize: [80, 320] as const } };
  assert.equal(loadToolParams("grid_photo", GRID_DEFAULTS, opts, s).cellSize, 320);
});

test("分类匹配度存非数字 → 回默认值", () => {
  assert.equal(normalizeToolParams("category_match", { match: "abc" }, CATEGORY_DEFAULTS).match, 70);
});

test("AI 工作台只记强度与步数，prompt / 输出目录不落盘", () => {
  const s = mkStorage();
  saveToolParams(
    "workbench_ai",
    { strength: 80, renderSteps: 8, prompt: "a dog", outputDir: "/tmp/x" },
    s,
  );
  const blob = JSON.parse(s.dump()[TOOL_PARAMS_KEY]);
  assert.deepEqual(blob.tools.workbench_ai, { strength: 80, renderSteps: 8 }, "prompt / outputDir 不许落盘");
  // 读回也不该凭空多出这两个字段
  const got = loadToolParams("workbench_ai", WORKBENCH_DEFAULTS, {}, s);
  assert.equal(got.strength, 80);
  assert.equal(got.renderSteps, 8);
});

test("coerceScalar：数字夹取 / 布尔类型不符 → undefined / 字符串按 allowed 过滤", () => {
  // 数字：范围内原样、越界夹到边界
  assert.equal(coerceScalar(150, 160), 150);
  assert.equal(coerceScalar(9999, 160, [80, 320]), 320);
  assert.equal(coerceScalar(-5, 160, [80, 320]), 80);
  // 数字：类型不对或非有限数 → undefined
  assert.equal(coerceScalar("150", 160), undefined);
  assert.equal(coerceScalar(Number.NaN, 160), undefined);
  // 布尔：类型不符一律 undefined
  assert.equal(coerceScalar(true, false), true);
  assert.equal(coerceScalar(1, false), undefined);
  assert.equal(coerceScalar("true", false), undefined);
  // 字符串：命中 allowed 保留，未命中 undefined，空串 undefined
  assert.equal(coerceScalar("0.5", "0.2", undefined, ["0", "0.2", "0.5"]), "0.5");
  assert.equal(coerceScalar("0.9", "0.2", undefined, ["0", "0.2", "0.5"]), undefined);
  assert.equal(coerceScalar("", "0.2"), undefined);
});

test("白名单字段名必须在默认对象里存在（防字段名漂移）", () => {
  // 白名单写错字段名不会报错，只会静悄悄地永不生效；这张表把「默认对象」也钉住
  const table: { toolId: string; defaults: Record<string, unknown> }[] = [
    { toolId: "auto_grade", defaults: { strength: 50 } },
    {
      toolId: "film_sim",
      defaults: { lut: "provia_base", strength: 50 },
    },
    { toolId: "color_transfer", defaults: { strength: 50 } },
    { toolId: "face_reshape", defaults: { slim: "0.15", eyes: "0.2", eyeBright: 10, nose: 0 } },
    { toolId: "local_beauty", defaults: { level: "0.6", texture: 35 } },
    { toolId: "smart_edit", defaults: { renderSteps: 20, upsampleScale: 2 } },
    { toolId: "grid_photo", defaults: { cellSize: 160 } },
    { toolId: "grid_person", defaults: { cellSize: 160 } },
    { toolId: "grid_collection", defaults: { cellSize: 160 } },
    // 废片结果网格（FEAT-237e）：默认 132px，与 JunkPanel 的 JUNK_CELL_DEFAULT 一致
    { toolId: "grid_junk", defaults: { cellSize: 132 } },
    { toolId: "category_match", defaults: { match: 70 } },
    { toolId: "workbench_ai", defaults: { strength: 50, renderSteps: 20 } },
  ];
  // 每个桶都要在这张表里被覆盖到，否则新增桶会漏测
  assert.deepEqual(
    table.map((r) => r.toolId).sort(),
    Object.keys(REMEMBERED_FIELDS).sort(),
    "白名单里的每个桶都必须在这张表里有默认值",
  );
  for (const { toolId, defaults } of table) {
    const fields = REMEMBERED_FIELDS[toolId] ?? [];
    assert.ok(fields.length > 0, `${toolId} 白名单不该为空`);
    for (const key of fields) {
      assert.ok(key in defaults, `${toolId}.${key} 在默认对象里不存在（字段名漂移）`);
    }
  }
});
