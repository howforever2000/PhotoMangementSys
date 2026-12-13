/**
 * `utils/workbenchMemory.ts` 单元测试 —— 工作台按配方记住滑条
 *
 * 钉死六条不变量：
 *   1. **按配方隔离**：人像配方调过的瘦脸不许污染风景配方（tune 与 chain 各一份）；
 *   2. 坏 JSON / 结构不对 → 回空，绝不抛（记忆是增强，不能挡住出片）；
 *   3. 版本不符 → 整份丢弃（宁可回默认，不把半旧字段灌进界面）；
 *   4. 非法值一律丢：未知参数、string/bool 参数、类型不符、越界（夹取）、
 *      枚举不在 catalog 名单内；写进去的也要被过滤（读回来不能变多）；
 *   5. 清某个配方不影响别的配方；清到一条不剩把整条键删掉；
 *   6. 没有 localStorage / 写不进去（配额满）时静默降级。
 *
 * 存储全部用注入的假对象，不依赖 Node 里没有的 localStorage。
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  WORKBENCH_PARAMS_KEY,
  WORKBENCH_PARAMS_VERSION,
  clearWorkbenchParams,
  fieldKeyOf,
  loadWorkbenchParams,
  saveWorkbenchParams,
  splitFieldKey,
  stepKeyOf,
  type ParamsStorage,
} from "./workbenchMemory.ts";

/** 极简内存版 localStorage（够用即可，不实现 Storage 的全部方法） */
function mkStorage(
  init: Record<string, string> = {},
): ParamsStorage & { dump: () => Record<string, string> } {
  const m = new Map(Object.entries(init));
  return {
    getItem: (k) => m.get(k) ?? null,
    setItem: (k, v) => void m.set(k, v),
    removeItem: (k) => void m.delete(k),
    dump: () => Object.fromEntries(m),
  };
}

/** 所有键都写不进去的存储（模拟配额满 / 隐私模式） */
const READONLY_STORAGE: ParamsStorage = {
  getItem: () => null,
  setItem: () => {
    throw new Error("QuotaExceededError");
  },
  removeItem: () => {
    throw new Error("SecurityError");
  },
};

/** 常用键：人像配方第 1 个 face_reshape 的瘦脸 */
const PORTRAIT_SLIM = fieldKeyOf(stepKeyOf("face_reshape", 0), "slim");
/** 常用键：胶片配方第 0 个 local_film 的强度 */
const FILM_STRENGTH = fieldKeyOf(stepKeyOf("local_film", 0), "strength");

test("按配方隔离：两个配方各存各的（tune 与 chain 都不串）", () => {
  const s = mkStorage();
  saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.5 } }, s);
  saveWorkbenchParams("film", { tune: { [FILM_STRENGTH]: 0.3 } }, s);

  assert.deepEqual(loadWorkbenchParams("portrait", s).tune, { [PORTRAIT_SLIM]: 0.5 });
  assert.deepEqual(loadWorkbenchParams("film", s).tune, { [FILM_STRENGTH]: 0.3 });
  // 风景配方读不到人像配方调过的瘦脸（需求原文：不许污染）
  assert.equal(loadWorkbenchParams("film", s).tune[PORTRAIT_SLIM], undefined);

  saveWorkbenchParams("film", { chain: { [FILM_STRENGTH]: 0.9 } }, s);
  assert.deepEqual(loadWorkbenchParams("film", s).chain, { [FILM_STRENGTH]: 0.9 });
  assert.deepEqual(loadWorkbenchParams("portrait", s).chain, {}, "chain 也没串到别的配方");
});

test("同一配方的 tune 与 chain 分开存，互不覆盖", () => {
  const s = mkStorage();
  saveWorkbenchParams("film", { tune: { [FILM_STRENGTH]: 0.2 } }, s);
  saveWorkbenchParams("film", { chain: { [FILM_STRENGTH]: 0.7 } }, s);
  assert.equal(loadWorkbenchParams("film", s).tune[FILM_STRENGTH], 0.2);
  assert.equal(loadWorkbenchParams("film", s).chain[FILM_STRENGTH], 0.7);
});

test("坏 JSON → 回空且不抛", () => {
  const s = mkStorage({ [WORKBENCH_PARAMS_KEY]: "{ 这不是 JSON" });
  assert.deepEqual(loadWorkbenchParams("portrait", s), { tune: {}, chain: {} });
  // 坏数据上继续写不该炸：读写各自兜住
  saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.4 } }, s);
  assert.equal(loadWorkbenchParams("portrait", s).tune[PORTRAIT_SLIM], 0.4);
});

test("结构不对（null / 数组 / 缺 recipes）→ 回空", () => {
  for (const bad of ["null", "[]", '"x"', "42", '{"v":1}', '{"v":1,"recipes":[]}']) {
    const s = mkStorage({ [WORKBENCH_PARAMS_KEY]: bad });
    assert.deepEqual(loadWorkbenchParams("portrait", s), { tune: {}, chain: {} }, `坏结构 ${bad}`);
  }
});

test("版本不符 → 整份丢弃（所有配方一起回默认）", () => {
  const s = mkStorage({
    [WORKBENCH_PARAMS_KEY]: JSON.stringify({
      v: 999,
      recipes: { portrait: { tune: { [PORTRAIT_SLIM]: 0.5 } } },
    }),
  });
  assert.deepEqual(loadWorkbenchParams("portrait", s), { tune: {}, chain: {} });
  // 写一次就整份覆盖成当前版本，不会留住旧版本数据
  saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.2 } }, s);
  const blob = JSON.parse(s.dump()[WORKBENCH_PARAMS_KEY]);
  assert.equal(blob.v, WORKBENCH_PARAMS_VERSION);
  assert.deepEqual(Object.keys(blob.recipes), ["portrait"]);
});

test("未知参数 / 非滑条参数一律丢（string 参考图、bool 开关都不记）", () => {
  const s = mkStorage();
  saveWorkbenchParams(
    "film",
    {
      tune: {
        // 合法：local_film.strength 是 range 0~1
        [FILM_STRENGTH]: 0.4,
        // 非法：catalog 里没有这个参数
        [fieldKeyOf(stepKeyOf("local_film", 0), "nope")]: 1,
        // 非法：算子不存在
        [fieldKeyOf(stepKeyOf("not_an_op", 0), "strength")]: 1,
        // 非法：string 参数（参考图路径）不在记忆口径内
        [fieldKeyOf(stepKeyOf("color_transfer", 0), "reference_path")]: "/tmp/a.jpg",
        // 非法：bool 开关不在记忆口径内
        [fieldKeyOf(stepKeyOf("color_transfer", 0), "keep_exposure")]: false,
        // 非法：键格式残缺
        "local_film": 0.5,
        "": 0.5,
      },
    },
    s,
  );
  assert.deepEqual(Object.keys(loadWorkbenchParams("film", s).tune), [FILM_STRENGTH]);
});

test("类型不符 → 丢弃（不半信半疑地用）", () => {
  const s = mkStorage({
    [WORKBENCH_PARAMS_KEY]: JSON.stringify({
      v: WORKBENCH_PARAMS_VERSION,
      recipes: {
        film: {
          tune: {
            [FILM_STRENGTH]: "0.4", // range 收到字符串
            [fieldKeyOf(stepKeyOf("local_film", 0), "lut")]: 7, // 字符串枚举收到数字
          },
        },
      },
    }),
  });
  assert.deepEqual(loadWorkbenchParams("film", s).tune, {});
});

test("越界值按 catalog 值域夹取（不是丢，也不是原样用）", () => {
  const s = mkStorage({
    [WORKBENCH_PARAMS_KEY]: JSON.stringify({
      v: WORKBENCH_PARAMS_VERSION,
      recipes: {
        portrait: {
          tune: {
            // face_reshape.slim 值域 0~0.8
            [PORTRAIT_SLIM]: 9,
            // face_reshape.eyes 值域 0~0.5
            [fieldKeyOf(stepKeyOf("face_reshape", 0), "eyes")]: -1,
          },
        },
      },
    }),
  });
  const tune = loadWorkbenchParams("portrait", s).tune;
  assert.equal(tune[PORTRAIT_SLIM], 0.8);
  assert.equal(tune[fieldKeyOf(stepKeyOf("face_reshape", 0), "eyes")], 0);
});

test("枚举不在 catalog 名单内 → 丢弃；在名单内 → 保留", () => {
  const lut = fieldKeyOf(stepKeyOf("local_film", 0), "lut");
  const s = mkStorage({
    [WORKBENCH_PARAMS_KEY]: JSON.stringify({
      v: WORKBENCH_PARAMS_VERSION,
      recipes: { film: { tune: { [lut]: "kodak_9999" } } },
    }),
  });
  assert.deepEqual(loadWorkbenchParams("film", s).tune, {}, "不存在的枚举 id 不许灌进界面");

  // 2026-12-13 老滤镜下线后 `velvia` 已不在枚举里 —— 它是「丢弃」那一类。
  // 注意：这只影响**记住的参数**；方案步骤链里的 `velvia` 会原样保留，由后端 ALIASES 映射。
  saveWorkbenchParams("film", { tune: { [lut]: "velvia" } }, s);
  assert.deepEqual(loadWorkbenchParams("film", s).tune, {}, "已下线的风格 id 应被丢弃");

  saveWorkbenchParams("film", { tune: { [lut]: "nc_neg" } }, s);
  assert.equal(loadWorkbenchParams("film", s).tune[lut], "nc_neg", "在名单内的应保留");
});

test("数字枚举（local_upscale.scale = 2/4）只认成员值", () => {
  const scale = fieldKeyOf(stepKeyOf("local_upscale", 0), "scale");
  const s = mkStorage();
  saveWorkbenchParams("film", { chain: { [scale]: 2 } }, s);
  assert.equal(loadWorkbenchParams("film", s).chain[scale], 2);

  // 3 不是成员、'4' 是字符串 —— 都不许留（数字枚举走的是数字分支，必须另比一次成员资格）
  for (const bad of [3, "4"]) {
    const s2 = mkStorage({
      [WORKBENCH_PARAMS_KEY]: JSON.stringify({
        v: WORKBENCH_PARAMS_VERSION,
        recipes: { film: { chain: { [scale]: bad } } },
      }),
    });
    assert.deepEqual(loadWorkbenchParams("film", s2).chain, {}, `${String(bad)} 不该被记住`);
  }
});

test("写某分区是整段替换（复位掉的键必须真的消失）", () => {
  const s = mkStorage();
  saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.5 } }, s);
  saveWorkbenchParams("portrait", { tune: {} }, s);
  assert.deepEqual(loadWorkbenchParams("portrait", s).tune, {}, "整段替换，不是按字段合并");
});

test("清掉某配方只影响它自己", () => {
  const s = mkStorage();
  saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.5 } }, s);
  saveWorkbenchParams("film", { tune: { [FILM_STRENGTH]: 0.3 } }, s);

  clearWorkbenchParams("portrait", s);
  assert.deepEqual(loadWorkbenchParams("portrait", s), { tune: {}, chain: {} });
  assert.equal(loadWorkbenchParams("film", s).tune[FILM_STRENGTH], 0.3, "别的配方不受影响");
});

test("清到一条不剩时把整条键删掉", () => {
  const s = mkStorage();
  saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.5 } }, s);
  assert.ok(s.dump()[WORKBENCH_PARAMS_KEY], "先有记录");
  clearWorkbenchParams("portrait", s);
  assert.equal(s.dump()[WORKBENCH_PARAMS_KEY], undefined, "空表不该留键");
});

test("写进去的全是非法值时同样不留空壳记录", () => {
  const s = mkStorage();
  saveWorkbenchParams("portrait", { tune: { [fieldKeyOf(stepKeyOf("color_transfer", 0), "reference_path")]: "/x" } }, s);
  assert.equal(s.dump()[WORKBENCH_PARAMS_KEY], undefined);
  assert.deepEqual(loadWorkbenchParams("portrait", s), { tune: {}, chain: {} });
});

test("没有 localStorage / 写不进去时静默降级，不抛", () => {
  // 显式 null = 「这个环境没有 localStorage」
  assert.deepEqual(loadWorkbenchParams("portrait", null), { tune: {}, chain: {} });
  saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.5 } }, null);
  clearWorkbenchParams("portrait", null);

  // 配额满 / 隐私模式：setItem 抛错也不能冒到调用方（记忆不该挡住出片）
  assert.doesNotThrow(() => saveWorkbenchParams("portrait", { tune: { [PORTRAIT_SLIM]: 0.5 } }, READONLY_STORAGE));
  assert.doesNotThrow(() => clearWorkbenchParams("portrait", READONLY_STORAGE));
});

test("空 recipeId 不落盘（桶 id 是键，空串会把不同来源混成一桶）", () => {
  const s = mkStorage();
  saveWorkbenchParams("", { tune: { [PORTRAIT_SLIM]: 0.5 } }, s);
  assert.equal(s.dump()[WORKBENCH_PARAMS_KEY], undefined);
});

test("键格式：`算子#同名序号.参数名` 可往返解析", () => {
  // uid 跨会话会变（模块级自增），所以键不能存 uid；靠「算子名 + 同名序号」才稳定
  assert.equal(stepKeyOf("face_reshape", 0), "face_reshape#0");
  assert.equal(stepKeyOf("local_film", 1), "local_film#1");
  const key = fieldKeyOf(stepKeyOf("local_film", 1), "grade_strength");
  assert.equal(key, "local_film#1.grade_strength");
  assert.deepEqual(splitFieldKey(key), { stepKey: "local_film#1", paramKey: "grade_strength" });

  // 认不出的形状一律 null（调用方丢弃，不猜）
  for (const bad of ["", "local_film", ".strength", "local_film#0."]) {
    assert.equal(splitFieldKey(bad), null, `${bad} 应判非法`);
  }
});

test("同一算子的多个步骤各记各的（重复插入不互相覆盖）", () => {
  const first = fieldKeyOf(stepKeyOf("local_film", 0), "strength");
  const second = fieldKeyOf(stepKeyOf("local_film", 1), "strength");
  assert.notEqual(first, second);
  const s = mkStorage();
  saveWorkbenchParams("film", { chain: { [first]: 0.2, [second]: 0.9 } }, s);
  const chain = loadWorkbenchParams("film", s).chain;
  assert.equal(chain[first], 0.2);
  assert.equal(chain[second], 0.9);
});
