/**
 * 链条参数落位 · 纯函数单测（2026-12-13 用户口径）
 *
 * 钉住三件事：
 *   1. 导入工具 = 只留这一步 + 带上携带的参数（「导入无记忆，但设置要记住」）；
 *   2. 回程 = 合并：只更新那一步，用户在链条里搭的其它步骤不动；
 *   3. 版式同步 = 只改已存在的步，绝不因为「同步参数」凭空多出一步。
 *
 * 为什么测这一层：store 依赖 pinia + localStorage，node 里不好直接跑；
 * 把「参数放到哪一步」抽成 utils 后，三种语义都能逐条钉死。
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  insertOp,
  type WbChainStep,
} from "./workbenchPlan.ts";
import { mergeChainSteps, syncChainSteps, withStepParams } from "./workbenchChainOps.ts";

const LAYOUT_A = JSON.stringify({ ratio: "4:5", longEdge: 3000, elements: [{ type: "photo" }] });
const LAYOUT_B = JSON.stringify({ ratio: "1:1", longEdge: 2000, elements: [{ type: "photo" }] });

const opsOf = (steps: WbChainStep[]) => steps.map((s) => s.op);

test("withStepParams：导入时只留这一步，并带上携带参数", () => {
  const fresh = insertOp([], "frame");
  const out = withStepParams(fresh, "frame", { layout: LAYOUT_A });
  assert.deepEqual(opsOf(out), ["frame"]);
  assert.equal(out[0].params.layout, LAYOUT_A, "设置要记住：携带的版式必须落进这一步");
  assert.equal(fresh[0].params.layout, "", "不改入参");
});

test("withStepParams：没有该 op 时原样返回同一个引用", () => {
  const chain = insertOp([], "local_film");
  assert.equal(withStepParams(chain, "frame", { layout: LAYOUT_A }), chain);
});

test("mergeChainSteps：回程只更新那一步，其它步保留", () => {
  const chain = insertOp(insertOp([], "local_film"), "frame");
  const before = opsOf(chain);
  const out = mergeChainSteps(chain, "frame", { layout: LAYOUT_B }, insertOp);
  assert.deepEqual(opsOf(out), before, "其它步不能被删");
  assert.equal(out.find((s) => s.op === "frame")!.params.layout, LAYOUT_B);
  assert.equal(out.find((s) => s.op === "local_film")!.params.lut,
    chain.find((s) => s.op === "local_film")!.params.lut, "其它步参数不受影响");
});

test("mergeChainSteps：链里还没有那一步时补插（按 stage 排在最后）", () => {
  const out = mergeChainSteps(insertOp([], "local_film"), "frame", { layout: LAYOUT_A }, insertOp);
  assert.deepEqual(opsOf(out), ["local_film", "frame"]);
});

test("mergeChainSteps：同名步被停用也会被重新启用", () => {
  const chain = insertOp([], "frame").map((s) => ({ ...s, enabled: false }));
  const out = mergeChainSteps(chain, "frame", { layout: LAYOUT_A }, insertOp);
  assert.equal(out[0].enabled, true);
});

test("syncChainSteps：只改已存在的步，绝不新增", () => {
  const chain = insertOp([], "local_film");
  assert.equal(syncChainSteps(chain, "frame", { layout: LAYOUT_A }), chain, "没这一步就什么都不做");

  const withFrame = insertOp(chain, "frame");
  const synced = syncChainSteps(withFrame, "frame", { layout: LAYOUT_A });
  assert.deepEqual(opsOf(synced), ["local_film", "frame"]);
  assert.equal(synced.find((s) => s.op === "frame")!.params.layout, LAYOUT_A);
});

test("syncChainSteps：值没变时返回同一个引用（上游据此跳过重渲染与写盘）", () => {
  const chain = withStepParams(insertOp([], "frame"), "frame", { layout: LAYOUT_A });
  assert.equal(syncChainSteps(chain, "frame", { layout: LAYOUT_A }), chain);
});
