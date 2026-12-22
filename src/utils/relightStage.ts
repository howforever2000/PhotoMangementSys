/**
 * 3D 打光台（太阳光工作台）的纯几何 / 视角数学。
 *
 * 从组件里抽出来的原因：投影、射线求交、az/el 往返换算这类「CSS/Canvas 与 JS 各写一半」
 * 的约定在这里只有一份，能被 node:test 直接测（`relightStage.test.ts`）。组件只管画，
 * 不自己推导坐标。
 *
 * 坐标约定（与 python `ai_studio.relight_engine` 的加法光场同口径）：
 *   x 向右、y 向上、z 朝镜头（指向观察者）。
 *   方位角 az：0° 正前方（镜头侧），90° 右侧，180° 背后，270° 左侧；
 *   仰角 el：0° 与主体等高，90° 正顶光。
 *   L = (sin(az)·cos(el), sin(el), cos(az)·cos(el))
 */

export type Vec3 = readonly [number, number, number];

/** 打光台相机：绕原点轨道（yaw/pitch 角度制，dist 世界单位） */
export interface StageCamera {
  yaw: number;
  pitch: number;
  dist: number;
}

/** 与后端参数域对齐：方位 0..360、仰角 0..90（光场不支持负仰角的地板光） */
export const AZ_MIN = 0;
export const AZ_MAX = 360;
export const EL_MIN = 0;
export const EL_MAX = 90;

/** 竖直视场角（度）：决定焦距，测试与绘制都读这一个数 */
export const FOV_DEG = 38;
/** 太阳球的轨道半径（世界单位）：比主体网格稍大一圈，拖拽时不会插进曲面里 */
export const SUN_ORBIT_R = 1.55;

export const DEFAULT_CAMERA: StageCamera = { yaw: 24, pitch: 18, dist: 4.4 };

const RAD = Math.PI / 180;

function add(a: Vec3, b: Vec3): Vec3 {
  return [a[0] + b[0], a[1] + b[1], a[2] + b[2]];
}
function sub(a: Vec3, b: Vec3): Vec3 {
  return [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
}
function scale(a: Vec3, s: number): Vec3 {
  return [a[0] * s, a[1] * s, a[2] * s];
}
function dot(a: Vec3, b: Vec3): number {
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
}
function cross(a: Vec3, b: Vec3): Vec3 {
  return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
}
function len(a: Vec3): number {
  return Math.hypot(a[0], a[1], a[2]) || 1;
}
function unit(a: Vec3): Vec3 {
  return scale(a, 1 / len(a));
}
function clamp(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v));
}

/** 方位角归一到 [0, 360) */
export function normalizeAz(az: number): number {
  const v = ((az % AZ_MAX) + AZ_MAX) % AZ_MAX;
  // -0 与小负数的浮点尾巴都收成 0
  return Math.abs(v) < 1e-9 || Math.abs(v - AZ_MAX) < 1e-9 ? 0 : v;
}

/** 仰角夹到后端参数域 [0, 90] */
export function clampEl(el: number): number {
  return clamp(el, EL_MIN, EL_MAX);
}

/** (az, el) → 单位方向向量（从主体指向光源） */
export function azElToDir(az: number, el: number): Vec3 {
  const a = az * RAD;
  const e = el * RAD;
  return [Math.sin(a) * Math.cos(e), Math.sin(e), Math.cos(a) * Math.cos(e)];
}

/**
 * 曲面片在「加法补光」模型下的显示颜色（0..255 RGB）。
 *
 * 与 python `relight_engine` 同口径：底色保持不动，只把受光面的新增光叠上去
 * （wrap-Lambert + Blinn 高光 + 低量底光），背光面不压暗；色温只给新增光上色。
 * 3D 台因此显示真实输出的明暗关系：受光侧变亮、背光侧保持原样。
 */
export function additiveShade(
  normal: Vec3,
  light: Vec3,
  intensity: number,
  kelvin: number,
): [number, number, number] {
  const n = unit(normal);
  const l = unit(light);
  const wrap = 0.3;
  const raw = (dot(n, l) + wrap) / (1 + wrap);
  // softplus 平滑明暗交界（与引擎的 wrap-Lambert 同形）
  const soft = Math.log1p(Math.exp(Math.max(-20, Math.min(20, raw * 12)))) / 12;
  const diffuse = Math.min(1, Math.pow(Math.max(0, soft), 0.85));
  const h = unit(add(l, [0, 0, 1]));
  const spec = Math.pow(Math.max(0, dot(n, h)), 36);
  const st = clamp(intensity, 0, 2);
  const ev = st * (0.85 * diffuse + 0.85 * spec + 0.03);
  // 底色保持不动，只把新增光叠上去（背光面不压暗）；色温只染新增光
  const base = 0.22;
  const added = 0.95 * (1 - Math.exp(-0.95 * ev));
  const t = clamp((kelvin - 5500) / 3500, -1, 1);
  const tint: Vec3 = [1 - 0.2 * t, 1, 1 + 0.2 * t];
  const out = [0, 1, 2].map((i) => Math.round(clamp(base + added * tint[i], 0, 1) * 255));
  return [out[0], out[1], out[2]];
}

/** 方向向量 → (az, el)；az 归一到 [0,360)，el 夹到 [0,90] */
export function dirToAzEl(dir: Vec3): { az: number; el: number } {
  const el = clampEl(Math.asin(clamp(dir[1] / len(dir), -1, 1)) / RAD);
  const az = normalizeAz(Math.atan2(dir[0], dir[2]) / RAD);
  return { az, el };
}

/** 相机位置（绕原点轨道，yaw=0 时在 +z 侧正对主体） */
export function cameraPosition(cam: StageCamera): Vec3 {
  const yaw = cam.yaw * RAD;
  const pitch = cam.pitch * RAD;
  return [
    cam.dist * Math.cos(pitch) * Math.sin(yaw),
    cam.dist * Math.sin(pitch),
    cam.dist * Math.cos(pitch) * Math.cos(yaw),
  ];
}

/** 相机的正交基（right/up/forward 均为单位向量，forward 指向画面里） */
export function cameraBasis(cam: StageCamera): {
  pos: Vec3;
  right: Vec3;
  up: Vec3;
  forward: Vec3;
} {
  const pos = cameraPosition(cam);
  const forward = unit(sub([0, 0, 0], pos));
  const worldUp: Vec3 = [0, 1, 0];
  const right = unit(cross(forward, worldUp));
  const up = cross(right, forward);
  return { pos, right, up, forward };
}

/** 焦距（像素）：由视场角与画布高度决定 */
export function focalOf(height: number): number {
  return height / 2 / Math.tan((FOV_DEG * RAD) / 2);
}

export interface Projected {
  x: number;
  y: number;
  /** 相机空间深度（>0 = 在镜头前） */
  depth: number;
}

/** 世界点 → 画布像素；在相机背后返回 null */
export function projectPoint(p: Vec3, cam: StageCamera, w: number, h: number): Projected | null {
  const { pos, right, up, forward } = cameraBasis(cam);
  const d = sub(p, pos);
  const depth = dot(d, forward);
  if (depth <= 1e-3) return null;
  const f = focalOf(h);
  return {
    x: w / 2 + (f * dot(d, right)) / depth,
    y: h / 2 - (f * dot(d, up)) / depth,
    depth,
  };
}

/**
 * 拖太阳：指针像素 → 太阳方向（az/el）。
 *
 * 为什么不是「指针射线∩球面」的绝对求交：屏幕上的一点对应球面前后两个交点，逆光
 * （光源在主体背后）时只能拿到前半球，永远拖不到背面。这里改为：取**指针射线**与
 * 「太阳当前相机深度」那个平面的交点，再把它沿原点方向投回球面——指针下的点始终是
 * 太阳本身（1:1 跟随屏幕），前后半球连续可达，也不会出现「往右拖往左走」。
 */
export function dragSunToPointer(
  cam: StageCamera,
  w: number,
  h: number,
  sx: number,
  sy: number,
  az: number,
  el: number,
  radius: number = SUN_ORBIT_R,
): { az: number; el: number } {
  const { pos, right, up, forward } = cameraBasis(cam);
  const f = focalOf(h);
  // 太阳当前在相机空间的深度（沿 forward）：拖拽过程中保持这个深度，太阳不会往镜头里钻
  const sun = scale(azElToDir(az, el), radius);
  const depth = Math.max(dot(sub(sun, pos), forward), 0.2);
  const camDir = add(add(forward, scale(right, (sx - w / 2) / f)), scale(up, -(sy - h / 2) / f));
  // Q = pos + t·camDir，要求 dot(Q − pos, forward) = depth
  const t = depth / Math.max(dot(camDir, forward), 1e-3);
  const q = add(pos, scale(camDir, t));
  return dirToAzEl(unit(q));
}

/** 太阳在画布上的像素位置（绘制太阳球/命中判定用） */
export function sunScreen(
  cam: StageCamera,
  w: number,
  h: number,
  az: number,
  el: number,
  radius: number = SUN_ORBIT_R,
): Projected | null {
  return projectPoint(scale(azElToDir(az, el), radius), cam, w, h);
}

/** 太阳球的屏幕半径（像素）：按透视缩小，做命中判定与绘制共用 */
export function sunPixelRadius(
  cam: StageCamera,
  w: number,
  h: number,
  az: number,
  el: number,
  worldRadius = 0.16,
): number {
  const p = sunScreen(cam, w, h, az, el);
  if (!p) return 0;
  return (focalOf(h) * worldRadius) / Math.max(p.depth, 0.1);
}

export interface LightPreset {
  id: string;
  label: string;
  azimuth: number;
  elevation: number;
  intensity: number;
  kelvin: number;
}

/**
 * 布光预设：只写现有 5 个参数里的 4 个（azimuth/elevation/intensity/kelvin），
 * 不引入新状态；点一下就是一组可继续手改的值。
 */
export const LIGHT_PRESETS: readonly LightPreset[] = [
  { id: "front", label: "正面光", azimuth: 0, elevation: 15, intensity: 0.8, kelvin: 5500 },
  { id: "left", label: "左侧光", azimuth: 270, elevation: 30, intensity: 0.9, kelvin: 5500 },
  { id: "right", label: "右侧光", azimuth: 90, elevation: 30, intensity: 0.9, kelvin: 5500 },
  { id: "rim", label: "逆光轮廓", azimuth: 180, elevation: 20, intensity: 1.0, kelvin: 6500 },
  { id: "top", label: "顶光", azimuth: 0, elevation: 85, intensity: 0.8, kelvin: 5600 },
  { id: "warm", label: "暖调侧逆光", azimuth: 235, elevation: 12, intensity: 0.9, kelvin: 3200 },
  { id: "cool", label: "冷调夜景", azimuth: 120, elevation: 45, intensity: 0.8, kelvin: 8000 },
];

/** 当前参数命中的预设（全字段相等才算，避免半匹配造成「看着像选中」） */
export function activePresetOf(params: {
  azimuth: number;
  elevation: number;
  intensity: number;
  kelvin: number;
}): string | null {
  const hit = LIGHT_PRESETS.find(
    (p) =>
      Math.abs(p.azimuth - params.azimuth) < 0.5 &&
      Math.abs(p.elevation - params.elevation) < 0.5 &&
      Math.abs(p.intensity - params.intensity) < 0.005 &&
      Math.abs(p.kelvin - params.kelvin) < 5,
  );
  return hit?.id ?? null;
}

/** 方向键步进（键盘可达）：左右改方位、上下改仰角 */
export function nudgeAzEl(
  az: number,
  el: number,
  key: "left" | "right" | "up" | "down",
  step = 5,
): { az: number; el: number } {
  if (key === "left") return { az: normalizeAz(az - step), el: clampEl(el) };
  if (key === "right") return { az: normalizeAz(az + step), el: clampEl(el) };
  if (key === "up") return { az: normalizeAz(az), el: clampEl(el + step) };
  return { az: normalizeAz(az), el: clampEl(el - step) };
}
