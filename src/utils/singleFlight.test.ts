/**
 * `utils/singleFlight.ts` 单元测试 —— 同键请求合并
 *
 * 钉死四条不变量（bug BUG-2026-1211-003 的回归守卫）：
 *   1. 飞行中的同键请求只真正发起一次，其余复用同一个 Promise；
 *   2. settle 之后清位，下一次调用重新发起（不缓存结果）；
 *   3. 失败原样抛给所有等待者，但**不缓存失败** —— 重试必须能真的重试；
 *   4. 不同键互不影响。
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { createInflightMap, singleFlight } from "./singleFlight.ts";

/** 手动控制 resolve 时刻的 deferred */
function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test("同键飞行中只发一次，等待者拿到同一个 Promise", async () => {
  const inflight = createInflightMap();
  const d = deferred<string>();
  let calls = 0;
  const run = () => {
    calls += 1;
    return d.promise;
  };

  const a = singleFlight(inflight, "list_vcr_models", run);
  const b = singleFlight(inflight, "list_vcr_models", run);
  const c = singleFlight(inflight, "list_vcr_models", run);

  assert.equal(calls, 1, "飞行中应复用，不得重复发起");
  assert.equal(a, b);
  assert.equal(b, c);

  d.resolve("ok");
  assert.equal(await a, "ok");
  assert.equal(await b, "ok");
});

test("settle 之后清位：下一次调用重新发起（不缓存结果）", async () => {
  const inflight = createInflightMap();
  let calls = 0;
  const run = async () => {
    calls += 1;
    return calls;
  };

  assert.equal(await singleFlight(inflight, "k", run), 1);
  assert.equal(await singleFlight(inflight, "k", run), 2, "已完成的结果不得被复用");
  assert.equal(calls, 2);
  assert.equal(inflight.size, 0, "结束后表里不应留键");
});

test("失败原样抛给所有等待者，且不缓存失败（可重试）", async () => {
  const inflight = createInflightMap();
  const d = deferred<string>();
  let calls = 0;
  const run = () => {
    calls += 1;
    return d.promise;
  };

  const a = singleFlight(inflight, "k", run);
  const b = singleFlight(inflight, "k", run);
  d.reject(new Error("识别服务暂不可用"));

  await assert.rejects(() => a, /识别服务暂不可用/);
  await assert.rejects(() => b, /识别服务暂不可用/);
  assert.equal(calls, 1, "同一次飞行中的两个等待者只消耗一次调用");
  assert.equal(inflight.size, 0, "失败后必须清位，否则重试永远是同一个 rejected");

  const retried = await singleFlight(inflight, "k", async () => "recovered");
  assert.equal(retried, "recovered", "失败后必须能重新发起");
});

test("不同键互不影响", async () => {
  const inflight = createInflightMap();
  const da = deferred<string>();
  const db = deferred<string>();
  let aCalls = 0;
  let bCalls = 0;

  const a = singleFlight(inflight, "get_vcr_accel", () => {
    aCalls += 1;
    return da.promise;
  });
  const b = singleFlight(inflight, "get_vcr_threads", () => {
    bCalls += 1;
    return db.promise;
  });

  assert.equal(aCalls, 1);
  assert.equal(bCalls, 1);
  assert.notEqual(a, b);
  assert.equal(inflight.size, 2);

  da.resolve("accel");
  db.resolve("threads");
  assert.equal(await a, "accel");
  assert.equal(await b, "threads");
});
