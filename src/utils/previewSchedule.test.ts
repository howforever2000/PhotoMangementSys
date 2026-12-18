import { test } from "node:test";
import assert from "node:assert/strict";
import {
  previewSchedulePlan,
  requestedPreviewEdge,
  PREVIEW_MAX_EDGE,
  DEBOUNCE_MS,
  TIER_MS,
  DRAFT_MAX_EDGE,
  DRAFT_MS,
  FULL_SETTLE_MS,
} from "./previewSchedule.ts";

test("重打光与景深虚化都限制预览长边，覆盖切图直发、默认及原图档", () => {
  for (const op of ["scene_relight", "depth_bokeh"]) {
    const steps = [{ op: "auto_grade" }, { op }];
    for (const edge of [undefined, -1, 0, 1280, 4096]) {
      const limited = requestedPreviewEdge(edge, steps);
      assert.equal(limited, 1024);
      assert.equal(previewSchedulePlan(limited).full, null);
    }
    assert.equal(requestedPreviewEdge(640, steps), 640);
  }
  assert.equal(requestedPreviewEdge(0, [{ op: "auto_grade" }]), 0);
  assert.equal(requestedPreviewEdge(undefined), PREVIEW_MAX_EDGE);
});

test("常态（长边 1280）：只排交互档，无草稿档、无精细档", () => {
  const p = previewSchedulePlan(PREVIEW_MAX_EDGE);
  assert.equal(p.draft, null);
  assert.deepEqual(p.tier, { delay: DEBOUNCE_MS, maxEdge: PREVIEW_MAX_EDGE });
  assert.equal(p.full, null);
});

test("自定义长边（如 640）：交互档按该长边，无草稿档、无精细档", () => {
  const p = previewSchedulePlan(640);
  assert.equal(p.draft, null);
  assert.deepEqual(p.tier, { delay: DEBOUNCE_MS, maxEdge: 640 });
  assert.equal(p.full, null);
});

test("原图档（maxEdge=0）：排「640 草稿 + 1280 交互 + 停手补原图」三档", () => {
  const p = previewSchedulePlan(0);
  assert.deepEqual(p.draft, { delay: DRAFT_MS, maxEdge: DRAFT_MAX_EDGE });
  assert.deepEqual(p.tier, { delay: TIER_MS, maxEdge: PREVIEW_MAX_EDGE });
  assert.deepEqual(p.full, { delay: FULL_SETTLE_MS, maxEdge: 0 });
});

test("三档体感：草稿档最快 < 交互档 < 常态防抖，原图最晚", () => {
  assert.ok(DRAFT_MS < TIER_MS, "草稿档应比交互档更早触发");
  assert.ok(TIER_MS < DEBOUNCE_MS, "交互档防抖应比常态短");
  assert.ok(FULL_SETTLE_MS > DEBOUNCE_MS, "原图补帧应晚于常态防抖");
  assert.ok(FULL_SETTLE_MS > TIER_MS, "原图补帧应晚于交互档");
});

test("负数/非法长边按原图档兜底（<=0 均视为原图）", () => {
  const p = previewSchedulePlan(-1);
  assert.notEqual(p.draft, null);
  assert.notEqual(p.full, null);
});
