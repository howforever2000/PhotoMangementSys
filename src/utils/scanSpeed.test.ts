/**
 * 扫描速度平滑（FEAT-234）
 *
 * 运行：node --experimental-strip-types --test src/utils/scanSpeed.test.ts
 */
import test from "node:test";
import assert from "node:assert/strict";
import { nextScanSpeed, type SpeedState } from "./scanSpeed.ts";

const fresh = (): SpeedState => ({ speed: 0, sample: null });

test("首次采样只建锚点，速度为 0", () => {
  const s = nextScanSpeed(fresh(), 1000, 0);
  assert.deepEqual(s, { speed: 0, sample: { t: 1000, n: 0 } });
});

test("窗口内不更新，避免同批事件放大速度", () => {
  const s1 = nextScanSpeed(fresh(), 1000, 0);
  const s2 = nextScanSpeed(s1, 1200, 8);
  assert.deepEqual(s2, s1);
});

test("满窗口后按 张/秒 计算", () => {
  const s1 = nextScanSpeed(fresh(), 1000, 0);
  const s2 = nextScanSpeed(s1, 2000, 10);
  assert.equal(s2.speed, 10); // 10 张 / 1s
  assert.deepEqual(s2.sample, { t: 2000, n: 10 });
});

test("后续样本做指数平滑（新样本权重 0.4）", () => {
  let s = nextScanSpeed(fresh(), 1000, 0);
  s = nextScanSpeed(s, 2000, 10); // 10
  s = nextScanSpeed(s, 3000, 30); // 本窗 20 张/秒 → 10*0.6 + 20*0.4 = 14
  assert.equal(s.speed, 14);
});

test("张数回退不产生负速度", () => {
  let s = nextScanSpeed(fresh(), 1000, 0);
  s = nextScanSpeed(s, 2000, 10);
  s = nextScanSpeed(s, 3000, 4); // 切换相册时计数归一
  assert.ok(s.speed >= 0);
});

test("停止后重置，再启动从锚点重新开始", () => {
  const s0 = nextScanSpeed(fresh(), 1000, 0);
  const s1 = nextScanSpeed(s0, 2000, 10);
  const reset = nextScanSpeed(fresh(), 5000, 10);
  assert.equal(reset.speed, 0);
  assert.deepEqual(reset.sample, { t: 5000, n: 10 });
  assert.equal(s1.speed, 10);
});
