/**
 * `utils/relightStage.ts` 单元测试：3D 打光台的投影 / 射线 / az-el 换算。
 *
 * 这些约定组件（Canvas 绘制 + 指针事件）与后端光向量各写一半，写歪的表现是
 * 「拖太阳往左转、画面往右亮」这种没人报错但一眼假的错位。纯函数在这里钉死。
 */
import { describe, test } from "node:test";
import assert from "node:assert/strict";

import {
  activePresetOf,
  additiveShade,
  azElToDir,
  cameraPosition,
  clampEl,
  DEFAULT_CAMERA,
  dirToAzEl,
  EL_MAX,
  EL_MIN,
  LIGHT_PRESETS,
  nudgeAzEl,
  normalizeAz,
  projectPoint,
  dragSunToPointer,
  sunPixelRadius,
  sunScreen,
  type StageCamera,
} from "./relightStage.ts";

const W = 520;
const H = 300;

describe("az/el ↔ 方向向量", () => {
  test("方位角：0 正前、90 右、180 背后、270 左", () => {
    // `+ 0` 把 Math.sin 位出来的 -0 收成 0（deepEqual 区分 ±0）
    const r = (v: readonly number[]) => v.map((n) => Math.round(n) + 0);
    assert.deepEqual(r(azElToDir(0, 0)), [0, 0, 1]);
    assert.deepEqual(r(azElToDir(90, 0)), [1, 0, 0]);
    assert.deepEqual(r(azElToDir(180, 0)), [0, 0, -1]);
    assert.deepEqual(r(azElToDir(270, 0)), [-1, 0, 0]);
  });

  test("仰角 90 是正顶光（+y）", () => {
    assert.deepEqual(azElToDir(37, EL_MAX).map((n) => Math.round(n) + 0), [0, 1, 0]);
  });

  test("往返换算误差 < 0.01°", () => {
    for (const [az, el] of [
      [0, 0],
      [45, 35],
      [180, 60],
      [270, 12],
      [359, 89],
      [123.4, 7.5],
    ] as const) {
      const back = dirToAzEl(azElToDir(az, el));
      assert.ok(Math.abs(back.az - az) < 0.01, `${az}/${el} → az ${back.az}`);
      assert.ok(Math.abs(back.el - el) < 0.01, `${az}/${el} → el ${back.el}`);
    }
  });

  test("方位角归一到 [0,360)，仰角夹到后端参数域", () => {
    assert.equal(normalizeAz(-10), 350);
    assert.equal(normalizeAz(360), 0);
    assert.equal(normalizeAz(720.5), 0.5);
    assert.equal(clampEl(-20), EL_MIN);
    assert.equal(clampEl(120), EL_MAX);
    // dirToAzEl 也守同一条域：负仰角方向（下方光源）夹成 0
    assert.equal(dirToAzEl([0, -1, 0]).el, EL_MIN);
  });
});

describe("相机与投影", () => {
  test("yaw=0 pitch=0 时相机在 +z 轴上，轴心投到画面正中", () => {
    const cam = { yaw: 0, pitch: 0, dist: 5 };
    const pos = cameraPosition(cam);
    assert.ok(Math.abs(pos[0]) < 1e-9 && Math.abs(pos[1]) < 1e-9 && Math.abs(pos[2] - 5) < 1e-9);
    const p = projectPoint([0, 0, 0], cam, W, H);
    assert.ok(p);
    assert.equal(Math.round(p.x), W / 2);
    assert.equal(Math.round(p.y), H / 2);
    assert.ok(Math.abs(p.depth - 5) < 1e-9);
  });

  test("相机背后的点不投影（不画鬼影）", () => {
    const cam = { yaw: 0, pitch: 0, dist: 5 };
    assert.equal(projectPoint([0, 0, 9], cam, W, H), null);
  });
});

describe("拖太阳（指针 → 球面）", () => {
  test("从太阳当前屏幕位置拖回原角度（误差 < 0.01°，含逆光背面）", () => {
    for (const cam of [DEFAULT_CAMERA, { yaw: -40, pitch: 30, dist: 3.6 }] as StageCamera[]) {
      for (const [az, el] of [
        [0, 15],
        [90, 30],
        [180, 20],
        [270, 45],
        [335, 8],
      ] as const) {
        const p = sunScreen(cam, W, H, az, el);
        assert.ok(p, "太阳应可见");
        const got = dragSunToPointer(cam, W, H, p.x, p.y, az, el);
        const dAz = Math.min(Math.abs(got.az - az), 360 - Math.abs(got.az - az));
        assert.ok(dAz < 0.01, `az ${az} → ${got.az}`);
        assert.ok(Math.abs(got.el - el) < 0.01, `el ${el} → ${got.el}`);
      }
    }
  });

  test("往右拖太阳就往右走、往上拖就往上走（逆光也不例外）", () => {
    for (const [az, el] of [
      [0, 15],
      [180, 20],
      [270, 45],
    ] as const) {
      const before = sunScreen(DEFAULT_CAMERA, W, H, az, el);
      assert.ok(before);
      const r = dragSunToPointer(DEFAULT_CAMERA, W, H, before.x + 30, before.y, az, el);
      const rp = sunScreen(DEFAULT_CAMERA, W, H, r.az, r.el);
      assert.ok(rp);
      assert.ok(rp.x > before.x + 1, `az ${az}: 右拖应右移 ${before.x} → ${rp.x}`);
      const u = dragSunToPointer(DEFAULT_CAMERA, W, H, before.x, before.y - 20, az, el);
      const up = sunScreen(DEFAULT_CAMERA, W, H, u.az, u.el);
      assert.ok(up);
      assert.ok(up.y < before.y - 1, `az ${az}: 上拖应上移 ${before.y} → ${up.y}`);
    }
  });

  test("拖到画面下方也不越过后端参数域（仰角夹在 0..90）", () => {
    for (const [sx, sy] of [
      [W / 2, H],
      [W, H],
      [0, 0],
      [-50, -50],
    ] as const) {
      const got = dragSunToPointer(DEFAULT_CAMERA, W, H, sx, sy, 45, 20);
      assert.ok(Number.isFinite(got.az) && got.az >= 0 && got.az < 360);
      assert.ok(got.el >= EL_MIN && got.el <= EL_MAX, `el=${got.el}`);
    }
    // 指针拖到画面顶部 → 顶光（90 度）附近
    const top = dragSunToPointer(DEFAULT_CAMERA, W, H, W / 2, -200, 0, 20);
    assert.ok(top.el > 45, `el=${top.el}`);
  });

  test("太阳屏幕半径随拉远变小（命中判定与绘制共用同一个数）", () => {
    const near = sunPixelRadius({ ...DEFAULT_CAMERA, dist: 3 }, W, H, 45, 20);
    const far = sunPixelRadius({ ...DEFAULT_CAMERA, dist: 8 }, W, H, 45, 20);
    assert.ok(near > far && far > 0);
  });
});

describe("布光预设与键盘步进", () => {
  test("每个预设都在后端参数域内", () => {
    for (const p of LIGHT_PRESETS) {
      assert.ok(p.azimuth >= 0 && p.azimuth < 360, p.id);
      assert.ok(p.elevation >= EL_MIN && p.elevation <= EL_MAX, p.id);
      assert.ok(p.intensity > 0 && p.intensity <= 2, p.id);
    }
  });

  test("全字段相等才算命中预设", () => {
    const p = LIGHT_PRESETS[2];
    assert.equal(
      activePresetOf({ azimuth: p.azimuth, elevation: p.elevation, intensity: p.intensity, kelvin: p.kelvin }),
      p.id,
    );
    assert.equal(
      activePresetOf({ azimuth: p.azimuth, elevation: p.elevation, intensity: p.intensity, kelvin: p.kelvin + 400 }),
      null,
    );
  });

  test("方向键步进：左右改方位并环绕，上下改仰角并夹住", () => {
    assert.deepEqual(nudgeAzEl(358, 30, "right"), { az: 3, el: 30 });
    assert.deepEqual(nudgeAzEl(2, 30, "left"), { az: 357, el: 30 });
    assert.deepEqual(nudgeAzEl(10, 88, "up"), { az: 10, el: 90 });
    assert.deepEqual(nudgeAzEl(10, 3, "down"), { az: 10, el: 0 });
  });
});

describe("加法补光着色（3D 台）", () => {
  const light = azElToDir(90, 15); // 从右侧（+x）打光
  const lit = additiveShade([1, 0, 0], light, 0.8, 5500);
  const dark = additiveShade([-1, 0, 0], light, 0.8, 5500);
  const off = additiveShade([1, 0, 0], light, 0, 5500);

  test("受光面变亮、背光面保持底色（只加不减）", () => {
    assert.ok(lit[0] > dark[0] + 40, `lit ${lit[0]} vs dark ${dark[0]}`);
    assert.ok(dark[0] <= 64, `dark ${dark[0]} 应保持底色附近`);
    assert.equal(off[0], off[1]);
    assert.ok(Math.abs(dark[0] - off[0]) < 8);
    assert.ok(lit[0] >= off[0] && lit[0] <= 255);
  });

  test("色温只染新增光：暖光偏红、冷光偏蓝，背光面基本不染色", () => {
    const warm = additiveShade([1, 0, 0], light, 0.8, 3000);
    const cool = additiveShade([1, 0, 0], light, 0.8, 8000);
    assert.ok(warm[0] > warm[2], `warm ${warm}`);
    assert.ok(cool[2] > cool[0], `cool ${cool}`);
    const darkWarm = additiveShade([-1, 0, 0], light, 0.8, 3000);
    assert.ok(Math.abs(darkWarm[0] - darkWarm[2]) <= 3);
  });

  test("强度越大新增光越亮，且有界不溢出", () => {
    const a = additiveShade([1, 0, 0], light, 0.4, 5500);
    const b = additiveShade([1, 0, 0], light, 1.2, 5500);
    assert.ok(b[0] >= a[0]);
    for (const v of b) assert.ok(v >= 0 && v <= 255);
  });
});
