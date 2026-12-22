"""`relight_engine.compose_u8` 的 GPU 执行器：WGSL 全分辨率合成趟。

分工：光照场（几何 / 光度法线、投影、AO、高光、色温）在 CPU 的 ≤768 场分辨率上算
（每像素成本低，且要用 cv2 的 Sobel / remap / 形态学语义）；**逐像素合成**是全分辨率
上唯一的 O(像素) 工作 —— sRGB 解码 → ×2^EV → headroom 软肩 → sRGB 编码 —— 正好交给
GPU。与 `clarity_apply` 同构：入口返回 None 时调用方走 CPU 参考实现。

数值口径与 CPU `relight_engine._compose_cpu` 完全一致：
  - sRGB 解码 / 编码用同一分段公式；
  - EV 场按像素中心双线性采样（clamp 边界，等价 cv2.resize INTER_LINEAR）；
  - 软肩三通道统一收敛系数 c_need（按最激进通道求解），色相不漂移；
  - 结果写回 packed RGBA（alpha 恒 255）。
"""
from __future__ import annotations

import struct

import numpy as np

from . import device, engine

_MIN_PIXELS = 160_000

WGSL_RELIGHT_COMPOSE = """
struct U {
  w: u32,
  h: u32,
  fw: u32,
  fh: u32,
};
@group(0) @binding(0) var<uniform> u: U;
@group(0) @binding(1) var<storage, read> src: array<u32>;
@group(0) @binding(2) var<storage, read_write> dst: array<u32>;
@group(0) @binding(3) var<storage, read> evf: array<f32>;

fn to_lin(c: f32) -> f32 {
  let s = clamp(c, 0.0, 1.0);
  return select(pow((s + 0.055) / 1.055, 2.4), s / 12.92, s <= 0.04045);
}

fn to_srgb(v: f32) -> f32 {
  let x = clamp(v, 0.0, 1.0);
  return select(1.055 * pow(x, 1.0 / 2.4) - 0.055, x * 12.92, x <= 0.0031308);
}

fn ev_at(ix: u32, iy: u32) -> vec3<f32> {
  let b = (iy * u.fw + ix) * 3u;
  return vec3<f32>(evf[b], evf[b + 1u], evf[b + 2u]);
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= u.w || gid.y >= u.h) {
    return;
  }
  let fw = f32(u.fw);
  let fh = f32(u.fh);
  let fx = (f32(gid.x) + 0.5) * fw / f32(u.w) - 0.5;
  let fy = (f32(gid.y) + 0.5) * fh / f32(u.h) - 0.5;
  let cx = clamp(fx, 0.0, fw - 1.0);
  let cy = clamp(fy, 0.0, fh - 1.0);
  let ix0 = u32(floor(cx));
  let iy0 = u32(floor(cy));
  let ix1 = min(ix0 + 1u, u.fw - 1u);
  let iy1 = min(iy0 + 1u, u.fh - 1u);
  let tx = cx - floor(cx);
  let ty = cy - floor(cy);
  let e0 = mix(ev_at(ix0, iy0), ev_at(ix1, iy0), tx);
  let e1 = mix(ev_at(ix0, iy1), ev_at(ix1, iy1), tx);
  let e = mix(e0, e1, ty);

  let word = src[gid.y * u.w + gid.x];
  let r = to_lin(f32(word & 0xFFu) / 255.0);
  let g = to_lin(f32((word >> 8u) & 0xFFu) / 255.0);
  let b = to_lin(f32((word >> 16u) & 0xFFu) / 255.0);

  let gain = exp2(e);
  let delta = gain - vec3<f32>(1.0);
  let dmax = max(delta.x, max(delta.y, delta.z));
  let peak = max(r, max(g, b));
  let peak_eff = min(peak * 1.06, 1.0);
  var c_need = 0.0;
  if (dmax > 1e-6) {
    c_need = max((peak_eff * (1.0 + dmax) - 1.0) / dmax, 0.0);
  }
  let k = vec3<f32>(1.0) + delta;
  let den = vec3<f32>(1.0) + delta * c_need;
  let lr = clamp(r * k.x / den.x, 0.0, 1.0);
  let lg = clamp(g * k.y / den.y, 0.0, 1.0);
  let lb = clamp(b * k.z / den.z, 0.0, 1.0);

  let orr = u32(round(to_srgb(lr) * 255.0));
  let og = u32(round(to_srgb(lg) * 255.0));
  let ob = u32(round(to_srgb(lb) * 255.0));
  dst[gid.y * u.w + gid.x] = orr | (og << 8u) | (ob << 16u) | (255u << 24u);
}
"""


def apply_ev_u8(img_u8: np.ndarray, ev_rgb: np.ndarray) -> np.ndarray | None:
    """GPU 版 `compose_u8`；不可用 / 太小 / 失败返回 None（调用方走 CPU 参考实现）。"""
    if not device.filters_enabled():
        return None
    img = np.ascontiguousarray(img_u8)
    if img.ndim != 3 or img.shape[2] < 3:
        return None
    ev = np.ascontiguousarray(ev_rgb, dtype=np.float32)
    if ev.ndim != 3 or ev.shape[2] != 3:
        return None
    h, w = img.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    if not device.available():
        return None
    try:
        with device.compute_guard("relight") as dev:
            return _run(dev, img[..., :3], ev)
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "relight")
        return None


def _run(dev, rgb: np.ndarray, ev: np.ndarray) -> np.ndarray:
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    fh, fw = ev.shape[:2]
    nbytes = h * w * 4
    hold: list = []
    try:
        src = engine.upload(dev, engine.pack_rgba(rgb))
        hold.append(src)
        dst = dev.acquire(nbytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        hold.append(dst)
        evbuf = engine.storage_f32(dev, ev)
        hold.append(evbuf)
        uni = engine.upload(
            dev,
            struct.pack("<4I", w, h, fw, fh),
            wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
        )
        hold.append(uni)
        pipe = dev.pipeline("relight_compose", WGSL_RELIGHT_COMPOSE)
        engine.run_pass(
            dev, pipe,
            [
                {"binding": 0, "resource": {"buffer": uni}},
                {"binding": 1, "resource": {"buffer": src, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": dst, "offset": 0, "size": nbytes}},
                {"binding": 3, "resource": {"buffer": evbuf, "offset": 0, "size": fw * fh * 12}},
            ],
            engine.dispatch_grid(w, h),
        )
        raw = engine.read_bytes(dev, dst, nbytes)
    finally:
        for b in hold:
            dev.release(b)
    return engine.unpack_rgb(raw, h, w)


__all__ = ["WGSL_RELIGHT_COMPOSE", "apply_ev_u8"]
