import assert from "node:assert/strict";
import { test } from "node:test";
import { OVERVIEW_LS_PREFIX, overviewSnapshotKey } from "./overviewCache.ts";

test("概览快照键带账号维度：不同账号不共用一个快照", () => {
  assert.notEqual(overviewSnapshotKey(1), overviewSnapshotKey(2));
  assert.equal(overviewSnapshotKey(2), `${OVERVIEW_LS_PREFIX}:u2`);
});

test("未登录 / 脏输入落到 u0，不会拼出非法键", () => {
  for (const bad of [undefined, null, 0, -1, NaN, 3.9]) {
    const k = overviewSnapshotKey(bad as number | null | undefined);
    assert.match(k, /^overview\.snapshot\.v2:u\d+$/, `脏输入 ${String(bad)} 生成的键不合法：${k}`);
  }
  assert.equal(overviewSnapshotKey(undefined), `${OVERVIEW_LS_PREFIX}:u0`);
  // 小数按整数截断（uid 一定是整数，这里只是不让脏数据拼出两个不同键）
  assert.equal(overviewSnapshotKey(3.9), `${OVERVIEW_LS_PREFIX}:u3`);
});
