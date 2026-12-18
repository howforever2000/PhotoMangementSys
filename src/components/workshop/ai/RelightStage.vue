<script setup lang="ts">
/**
 * 3D 太阳光工作台（scene_relight 专用）
 *
 * 把「方位角 / 仰角 / 强度 / 色温」这组本来只能拖滑杆的参数，给一个和摄影布光一致的空间
 * 控制面：中间是当前照片的 2.5D 深度曲面（深度网格来自本机深度模型，与重打光共享同一张深度图），
 * 太阳球沿球面空间轨道绕主体转，拖太阳 = 改方位/仰角；可绕到主体背后打逆光。
 *
 * 分工：
 *   - 几何/投影/拖动换算全在 `utils/relightStage.ts`（纯函数 + node:test 覆盖）；
 *   - 本组件只负责画（Canvas 2D）和指针事件，不自己推导坐标；
 *   - 参数写回走 `param` 事件（父级沿用既有「改链参数 → 防抖预览」链路），
 *     组件不持有参数状态，也不发预览请求。
 *
 * 降级：深度模型没下 / 读图失败 / 非 Tauri 环境（纯浏览器开发）时退回「球体与地面」
 * 演示网格，3D 台仍然可用（仍然只改那 4 个参数）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { invoke } from "@tauri-apps/api/core";
import {
  activePresetOf,
  azElToDir,
  cameraBasis,
  clampEl,
  DEFAULT_CAMERA,
  dragSunToPointer,
  LIGHT_PRESETS,
  nudgeAzEl,
  normalizeAz,
  projectPoint,
  sunPixelRadius,
  sunScreen,
  type LightPreset,
  type StageCamera,
} from "../../../utils/relightStage";

interface DepthMesh {
  width: number;
  height: number;
  /** 行优先的 near 量化值（0..1000，近 1000 远 0） */
  near: number[];
}

const props = defineProps<{
  /** 当前照片路径（取深度网格用；空 = 直接演示球体） */
  photoPath?: string;
  azimuth: number;
  elevation: number;
  intensity: number;
  kelvin: number;
  disabled?: boolean;
}>();

const emit = defineEmits<{
  /** 改一步参数（父级原样转给 workbench 的 setChainParam） */
  param: [key: string, value: number];
}>();

/* ---------------- 深度网格（按路径缓存，最多 8 条） ---------------- */
const MESH_CACHE_MAX = 8;
const meshCache = new Map<string, DepthMesh | null>();
const mesh = ref<DepthMesh | null>(null);
const meshState = ref<"idle" | "loading" | "ready" | "fallback">("idle");

function fallbackGrid(): DepthMesh {
  // 「球体与地面」的球：near = sqrt(1 - r²)，中心最近（与参考打光台的演示场景同形状）
  const n = 24;
  const near: number[] = [];
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      const x = ((c + 0.5) / n - 0.5) * 2;
      const y = ((r + 0.5) / n - 0.5) * 2;
      const r2 = Math.min(1, x * x + y * y);
      near.push(Math.round(Math.sqrt(1 - r2) * 1000));
    }
  }
  return { width: n, height: n, near };
}
const DEMO_MESH = fallbackGrid();

async function loadMesh(path: string | undefined): Promise<void> {
  if (!path) {
    mesh.value = DEMO_MESH;
    meshState.value = "fallback";
    schedule();
    return;
  }
  if (meshCache.has(path)) {
    const hit = meshCache.get(path) ?? null;
    mesh.value = hit ?? DEMO_MESH;
    meshState.value = hit ? "ready" : "fallback";
    schedule();
    return;
  }
  meshState.value = "loading";
  try {
    const r = await invoke<DepthMesh>("ai_depth_map", { path, maxEdge: 1024 });
    const ok =
      r && Array.isArray(r.near) && r.width > 1 && r.height > 1 && r.near.length === r.width * r.height;
    if (!ok) throw new Error("深度网格数据不合法");
    meshCache.set(path, r);
    if (meshCache.size > MESH_CACHE_MAX) {
      const oldest = meshCache.keys().next().value;
      if (oldest !== undefined) meshCache.delete(oldest);
    }
    mesh.value = r;
    meshState.value = "ready";
  } catch {
    // 模型未就绪 / 非 Tauri 环境：记住失败（不反复请求），退回演示球体
    meshCache.set(path, null);
    mesh.value = DEMO_MESH;
    meshState.value = "fallback";
  }
  schedule();
}

/* ---------------- 画布尺寸 / 相机 ---------------- */
const wrap = ref<HTMLDivElement | null>(null);
const canvas = ref<HTMLCanvasElement | null>(null);
const size = ref({ w: 460, h: 210 });
const cam = ref<StageCamera>({ ...DEFAULT_CAMERA });
let observer: ResizeObserver | null = null;
let raf = 0;

function schedule(): void {
  if (raf) return;
  raf = requestAnimationFrame(() => {
    raf = 0;
    draw();
  });
}

/* ---------------- 网格 → 世界坐标 + 法线 ---------------- */
interface Grid {
  cols: number;
  rows: number;
  pos: Float32Array;
  nrm: Float32Array;
}

const grid = computed<Grid>(() => {
  const m = mesh.value ?? DEMO_MESH;
  const cols = m.width;
  const rows = m.height;
  const aspect = cols / rows;
  const half = 1.25;
  const halfW = aspect >= 1 ? half : half * aspect;
  const halfH = aspect >= 1 ? half / aspect : half;
  const pos = new Float32Array(cols * rows * 3);
  const depth = 0.85;
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      const i = (r * cols + c) * 3;
      const u = cols > 1 ? c / (cols - 1) : 0.5;
      const v = rows > 1 ? r / (rows - 1) : 0.5;
      const near = (m.near[r * cols + c] ?? 0) / 1000;
      pos[i] = (u - 0.5) * 2 * halfW;
      pos[i + 1] = (0.5 - v) * 2 * halfH;
      pos[i + 2] = (near - 0.4) * depth;
    }
  }
  // 中心差分法线（y 向上为正，与相机/光向量同一坐标系）
  const nrm = new Float32Array(cols * rows * 3);
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      const i = (r * cols + c) * 3;
      const cl = Math.max(0, c - 1);
      const cr = Math.min(cols - 1, c + 1);
      const rt = Math.max(0, r - 1);
      const rb = Math.min(rows - 1, r + 1);
      const il = (r * cols + cl) * 3;
      const ir = (r * cols + cr) * 3;
      const it = (rt * cols + c) * 3;
      const ib = (rb * cols + c) * 3;
      const dx = pos[ir] - pos[il] || 1e-6;
      const dy = pos[it + 1] - pos[ib + 1] || 1e-6;
      const dzdx = (pos[ir + 2] - pos[il + 2]) / dx;
      const dzdy = (pos[it + 2] - pos[ib + 2]) / dy;
      const len = Math.hypot(dzdx, dzdy, 1) || 1;
      nrm[i] = -dzdx / len;
      nrm[i + 1] = -dzdy / len;
      nrm[i + 2] = 1 / len;
    }
  }
  return { cols, rows, pos, nrm };
});

/* ---------------- 颜色（色温 → 冷暖偏色） ---------------- */
function tintOf(kelvin: number): [number, number, number] {
  const t = Math.max(-1, Math.min(1, (kelvin - 5500) / 3500));
  return [0.62 + 0.3 * t, 0.68, 0.82 - 0.3 * t];
}

/* ---------------- 绘制 ---------------- */
function draw(): void {
  const cv = canvas.value;
  if (!cv) return;
  const ctx = cv.getContext("2d");
  if (!ctx) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const { w, h } = size.value;
  if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const c = cam.value;
  const { pos: camPos, forward } = cameraBasis(c);
  const g = grid.value;
  const cols = g.cols;
  const rows = g.rows;
  const az = props.azimuth;
  const el = props.elevation;

  /* 1. 地面网格（y = 底，透视参考线） */
  const groundY = -1.15;
  const extent = 1.9;
  ctx.lineWidth = 1;
  ctx.strokeStyle = "rgba(140,160,190,0.16)";
  ctx.beginPath();
  for (let i = -4; i <= 4; i++) {
    const t = (i / 4) * extent;
    const a1 = projectPoint([t, groundY, -extent], c, w, h);
    const a2 = projectPoint([t, groundY, extent], c, w, h);
    if (a1 && a2) {
      ctx.moveTo(a1.x, a1.y);
      ctx.lineTo(a2.x, a2.y);
    }
    const b1 = projectPoint([-extent, groundY, t], c, w, h);
    const b2 = projectPoint([extent, groundY, t], c, w, h);
    if (b1 && b2) {
      ctx.moveTo(b1.x, b1.y);
      ctx.lineTo(b2.x, b2.y);
    }
  }
  ctx.stroke();

  /* 2. 深度曲面（按相机深度从远到近铺四边形） */
  const count = cols * rows;
  const sx = new Float32Array(count);
  const sy = new Float32Array(count);
  const sd = new Float32Array(count);
  for (let i = 0; i < count; i++) {
    const k = i * 3;
    const p = projectPoint([g.pos[k], g.pos[k + 1], g.pos[k + 2]], c, w, h);
    sx[i] = p ? p.x : NaN;
    sy[i] = p ? p.y : NaN;
    sd[i] = p
      ? (g.pos[k] - camPos[0]) * forward[0] +
        (g.pos[k + 1] - camPos[1]) * forward[1] +
        (g.pos[k + 2] - camPos[2]) * forward[2]
      : -Infinity;
  }

  const L = azElToDir(az, el);
  const tint = tintOf(props.kelvin);
  const quads: { d: number; a: number; b: number; c2: number; d2: number; shade: number }[] = [];
  for (let r = 0; r < rows - 1; r++) {
    for (let col = 0; col < cols - 1; col++) {
      const i00 = r * cols + col;
      const i10 = i00 + 1;
      const i01 = i00 + cols;
      const i11 = i01 + 1;
      if (!Number.isFinite(sx[i00] + sy[i00] + sx[i10] + sy[i10] + sx[i01] + sy[i01] + sx[i11] + sy[i11]))
        continue;
      const n0 = i00 * 3;
      const n1 = i10 * 3;
      const n2 = i01 * 3;
      const n3 = i11 * 3;
      const nx = (g.nrm[n0] + g.nrm[n1] + g.nrm[n2] + g.nrm[n3]) / 4;
      const ny = (g.nrm[n0 + 1] + g.nrm[n1 + 1] + g.nrm[n2 + 1] + g.nrm[n3 + 1]) / 4;
      const nz = (g.nrm[n0 + 2] + g.nrm[n1 + 2] + g.nrm[n2 + 2] + g.nrm[n3 + 2]) / 4;
      const nl = Math.hypot(nx, ny, nz) || 1;
      const lam = Math.max(0, (nx * L[0] + ny * L[1] + nz * L[2]) / nl);
      quads.push({
        d: (sd[i00] + sd[i10] + sd[i01] + sd[i11]) / 4,
        a: i00,
        b: i10,
        c2: i11,
        d2: i01,
        shade: 0.16 + 0.84 * Math.pow(lam, 0.85),
      });
    }
  }
  quads.sort((p, q) => q.d - p.d);
  for (const q of quads) {
    const k = Math.max(0.12, Math.min(1, q.shade));
    ctx.fillStyle = `rgb(${Math.round(tint[0] * k * 255)},${Math.round(tint[1] * k * 255)},${Math.round(
      tint[2] * k * 255,
    )})`;
    ctx.beginPath();
    ctx.moveTo(sx[q.a], sy[q.a]);
    ctx.lineTo(sx[q.b], sy[q.b]);
    ctx.lineTo(sx[q.c2], sy[q.c2]);
    ctx.lineTo(sx[q.d2], sy[q.d2]);
    ctx.closePath();
    ctx.fill();
    ctx.strokeStyle = ctx.fillStyle;
    ctx.lineWidth = 0.6;
    ctx.stroke();
  }

  /* 3. 三条空间环绕轨道（正交大圆，提示「太阳绕主体做球面环绕」） */
  const R = 1.55;
  const circles: readonly ((t: number) => [number, number, number])[] = [
    (t) => [R * Math.cos(t), 0, R * Math.sin(t)],
    (t) => [0, R * Math.cos(t), R * Math.sin(t)],
    (t) => [R * Math.cos(t), R * Math.sin(t), 0],
  ];
  ctx.strokeStyle = "rgba(160,175,200,0.13)";
  ctx.lineWidth = 1;
  for (const f of circles) {
    ctx.beginPath();
    let started = false;
    for (let i = 0; i <= 48; i++) {
      const p = projectPoint(f((i / 48) * Math.PI * 2), c, w, h);
      if (!p) {
        started = false;
        continue;
      }
      if (started) ctx.lineTo(p.x, p.y);
      else ctx.moveTo(p.x, p.y);
      started = true;
    }
    ctx.stroke();
  }

  /* 4. 主体轴心十字 + 太阳 → 轴心虚线 */
  const origin = projectPoint([0, 0, 0], c, w, h);
  const sunPoint = sunScreen(c, w, h, az, el);
  if (sunPoint) {
    if (origin) {
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(255,215,140,0.42)";
      ctx.beginPath();
      ctx.moveTo(origin.x, origin.y);
      ctx.lineTo(sunPoint.x, sunPoint.y);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    const rad = Math.max(6, sunPixelRadius(c, w, h, az, el));
    const grad = ctx.createRadialGradient(sunPoint.x, sunPoint.y, 0, sunPoint.x, sunPoint.y, rad * 2.6);
    const lc = `rgba(${Math.round(255 * tint[0] + 40)},${Math.round(255 * tint[1] + 20)},${Math.round(
      255 * tint[2],
    )},`;
    grad.addColorStop(0, `${lc}0.85)`);
    grad.addColorStop(0.38, `${lc}0.28)`);
    grad.addColorStop(1, `${lc}0)`);
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.arc(sunPoint.x, sunPoint.y, rad * 2.6, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = `rgb(${Math.round(200 + 55 * tint[0])},${Math.round(190 + 55 * tint[1])},${Math.round(
      150 + 70 * tint[2],
    )})`;
    ctx.beginPath();
    ctx.arc(sunPoint.x, sunPoint.y, rad, 0, Math.PI * 2);
    ctx.fill();
    ctx.strokeStyle = "rgba(255,255,255,0.75)";
    ctx.lineWidth = 1.2;
    ctx.stroke();
  }
  if (origin) {
    const arms: readonly [number[], string][] = [
      [[0.28, 0, 0], "rgba(255,120,120,0.7)"],
      [[0, 0.28, 0], "rgba(140,240,160,0.7)"],
      [[0, 0, 0.28], "rgba(130,170,255,0.7)"],
    ];
    for (const [v, color] of arms) {
      const p1 = projectPoint([v[0], v[1], v[2]], c, w, h);
      const p2 = projectPoint([-v[0], -v[1], -v[2]], c, w, h);
      if (!p1 || !p2) continue;
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(p1.x, p1.y);
      ctx.lineTo(p2.x, p2.y);
      ctx.stroke();
    }
  }
}

/* ---------------- 指针交互 ---------------- */
let drag: { mode: "sun" | "orbit"; x: number; y: number } | null = null;

function localPoint(e: PointerEvent): { x: number; y: number } {
  const rect = canvas.value!.getBoundingClientRect();
  return { x: e.clientX - rect.left, y: e.clientY - rect.top };
}

function onPointerDown(e: PointerEvent): void {
  if (props.disabled) return;
  const p = localPoint(e);
  const s = sunScreen(cam.value, size.value.w, size.value.h, props.azimuth, props.elevation);
  const rad = sunPixelRadius(cam.value, size.value.w, size.value.h, props.azimuth, props.elevation) + 12;
  const hitSun = !!s && Math.hypot(p.x - s.x, p.y - s.y) <= rad;
  drag = { mode: hitSun ? "sun" : "orbit", x: p.x, y: p.y };
  canvas.value?.setPointerCapture(e.pointerId);
  canvas.value?.focus({ preventScroll: true });
  e.preventDefault();
}

function onPointerMove(e: PointerEvent): void {
  if (!drag) return;
  const p = localPoint(e);
  if (drag.mode === "sun") {
    const got = dragSunToPointer(cam.value, size.value.w, size.value.h, p.x, p.y, props.azimuth, props.elevation);
    const az = Math.round(normalizeAz(got.az)) % 360;
    const el = Math.round(clampEl(got.el));
    if (az !== Math.round(props.azimuth)) emit("param", "azimuth", az);
    if (el !== Math.round(props.elevation)) emit("param", "elevation", el);
  } else {
    const dx = p.x - drag.x;
    const dy = p.y - drag.y;
    cam.value = {
      ...cam.value,
      yaw: cam.value.yaw + dx * 0.35,
      pitch: Math.min(72, Math.max(-6, cam.value.pitch + dy * 0.3)),
    };
  }
  drag.x = p.x;
  drag.y = p.y;
}

function onPointerUp(e: PointerEvent): void {
  if (!drag) return;
  drag = null;
  try {
    canvas.value?.releasePointerCapture(e.pointerId);
  } catch {
    /* 已经释放过就算了 */
  }
}

function onWheel(e: WheelEvent): void {
  if (props.disabled) return;
  const step = e.deltaY > 0 ? 1.08 : 1 / 1.08;
  cam.value = { ...cam.value, dist: Math.min(9, Math.max(2.8, cam.value.dist * step)) };
  schedule();
}

function resetView(): void {
  cam.value = { ...DEFAULT_CAMERA };
  schedule();
}

function onKeydown(e: KeyboardEvent): void {
  if (props.disabled) return;
  const map: Record<string, "left" | "right" | "up" | "down"> = {
    ArrowLeft: "left",
    ArrowRight: "right",
    ArrowUp: "up",
    ArrowDown: "down",
  };
  const dir = map[e.key];
  if (!dir) return;
  e.preventDefault();
  const next = nudgeAzEl(props.azimuth, props.elevation, dir);
  const az = Math.round(next.az) % 360;
  const el = Math.round(next.el);
  if (az !== props.azimuth) emit("param", "azimuth", az);
  if (el !== props.elevation) emit("param", "elevation", el);
}

/* ---------------- 预设 ---------------- */
const activePreset = computed(() =>
  activePresetOf({
    azimuth: props.azimuth,
    elevation: props.elevation,
    intensity: props.intensity,
    kelvin: props.kelvin,
  }),
);

function applyPreset(p: LightPreset): void {
  if (props.disabled) return;
  emit("param", "azimuth", p.azimuth);
  emit("param", "elevation", p.elevation);
  emit("param", "intensity", p.intensity);
  emit("param", "kelvin", p.kelvin);
}

/* ---------------- 生命周期 ---------------- */
onMounted(() => {
  if (wrap.value) {
    observer = new ResizeObserver((entries) => {
      const rect = entries[0].contentRect;
      if (rect.width > 0 && rect.height > 0) {
        size.value = { w: rect.width, h: rect.height };
        schedule();
      }
    });
    observer.observe(wrap.value);
  }
  void loadMesh(props.photoPath);
  schedule();
});

onBeforeUnmount(() => {
  observer?.disconnect();
  if (raf) cancelAnimationFrame(raf);
});

watch(
  () => props.photoPath,
  (path) => void loadMesh(path),
);
watch(
  () => [props.azimuth, props.elevation, props.intensity, props.kelvin] as const,
  schedule,
);
watch(mesh, schedule);
</script>

<template>
  <div class="rst">
    <div ref="wrap" class="rst-stage">
      <canvas
        ref="canvas"
        class="rst-canvas"
        tabindex="0"
        aria-label="3D 打光台：拖动太阳改方位角与仰角，方向键也可微调；拖动空白处旋转视角"
        @pointerdown="onPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointercancel="onPointerUp"
        @wheel.prevent="onWheel"
        @dblclick="resetView"
        @keydown="onKeydown"
      />
      <span class="rst-hud" aria-live="polite">
        方位 {{ Math.round(azimuth) }}° · 仰角 {{ Math.round(elevation) }}°
      </span>
      <span v-if="meshState === 'loading'" class="rst-badge">正在读深度…</span>
      <span
        v-else-if="meshState === 'fallback'"
        class="rst-badge"
        title="深度模型未就绪或这张图读不出深度：先显示演示球体，参数照常生效"
        >演示球体</span
      >
    </div>

    <div class="rst-presets" role="group" aria-label="布光预设">
      <button
        v-for="p in LIGHT_PRESETS"
        :key="p.id"
        type="button"
        class="rst-preset"
        :class="{ on: activePreset === p.id }"
        :disabled="disabled"
        @click="applyPreset(p)"
      >
        {{ p.label }}
      </button>
    </div>

    <p class="rst-tip">
      拖太阳改方位 / 仰角（可绕到主体背后打逆光）· 拖空白转视角 · 滚轮缩放 · 双击复位 · 方向键微调
    </p>
  </div>
</template>

<style scoped>
.rst {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.rst-stage {
  position: relative;
  width: 100%;
  height: 210px;
  border-radius: var(--radius-sm, 8px);
  border: 1px solid var(--color-border);
  background:
    radial-gradient(120% 90% at 50% 0%, rgba(96, 128, 180, 0.16), transparent 62%),
    linear-gradient(180deg, #14171f, #0d1016);
  overflow: hidden;
}
.rst-canvas {
  display: block;
  width: 100%;
  height: 100%;
  cursor: grab;
  touch-action: none;
}
.rst-canvas:active {
  cursor: grabbing;
}
.rst-canvas:focus-visible {
  outline: 2px solid color-mix(in srgb, var(--color-primary) 60%, transparent);
  outline-offset: -2px;
}
.rst-hud {
  position: absolute;
  left: 8px;
  bottom: 6px;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: rgba(226, 232, 240, 0.74);
  pointer-events: none;
}
.rst-badge {
  position: absolute;
  right: 8px;
  top: 6px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  color: rgba(226, 232, 240, 0.78);
  background: rgba(20, 24, 32, 0.72);
  border: 1px solid rgba(120, 140, 170, 0.32);
  pointer-events: none;
}
.rst-presets {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.rst-preset {
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--color-border);
  background: var(--color-surface-2);
  color: var(--color-text-2);
  font-size: 11.5px;
  line-height: 1.6;
  cursor: pointer;
}
.rst-preset:hover:not(:disabled) {
  border-color: var(--color-primary);
  color: var(--color-text);
}
.rst-preset.on {
  border-color: color-mix(in srgb, var(--color-primary) 70%, transparent);
  color: var(--color-text);
  background: color-mix(in srgb, var(--color-primary) 18%, transparent);
}
.rst-preset:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.rst-tip {
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--color-text-3);
}
</style>
