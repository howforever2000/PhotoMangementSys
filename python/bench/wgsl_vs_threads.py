"""WGSL(GPU) vs 多线程 numpy(CPU)：同一套滤镜算法、两条实现路径的耗时对比。

用法（仓库根目录）：
  $env:PYTHONPATH="C:\\Users\\Admin\\AppData\\Local\\Temp\\wgsl_libs"
  python\\.venv-vcr\\Scripts\\python.exe python\\bench\\wgsl_vs_threads.py ^
      --images "C:\\Users\\Admin\\Pictures\\实机照片\\*.jpg" --reps 2 --threads 1,4,8,16

三个工作量（都是 u8 进、u8 出的真实口径，中间的运算全在 float32）：

  W1 点运算链   解码 → 曝光 → 胶片底片 gamma → S 曲线 → 保亮度饱和
                → 10 轮色域压缩 → soft_limit → 编码
                （对应 film_engine 里除模糊/颗粒之外的主干）
  W2 3D LUT     33³ 三线性插值查表，输入输出都过 sRGB 编解码
                （对应 _bake_film_lut → _lookup 那一段）
  W3 邻域模糊   r=8 盒式模糊，水平一趟 + 垂直一趟
                （对应 clarity / halation 里的模糊段）

口径说明（很重要，不然数字没有可比性）：
  - 两条路径用同一串公式、同一份常量，GPU 输出必须和 CPU 单线程输出逐像素对齐，
    差异超过 2 级就把那行标记为 PARITY_FAIL ——那样的耗时不可信，不能拿来选型；
  - CPU「多线程」= 按目标行分带 + ThreadPoolExecutor；numpy 的 ufunc 在 C 层释放 GIL，
    所以这是真并行，不是假并发。模糊有半径，分带时带 halo，边界不发黑；
  - GPU 计时含 write_buffer 上传 + dispatch + readback。产品里像素也要读回来（存盘/显示），
    只算 dispatch 会偏袒 GPU；
  - 每档先预热 1 次，取 reps 次里的最小值。最小值比均值更抗系统抖动，
    而且这里比较的是「同一个算法换个执行器」，不是比较机器的稳定性。

已知这台机器的特殊性：
  - GPU 是 AMD Radeon R7 430（GCN 1.0 时代的老卡，2GB 显存），不是 780M；
  - 驱动 26.20.12028.2（2018 年前后），D3D12 能用但已经是「能跑」水平，不代表现代核显；
  - 24MP 一张图 sin/cos 全开的链子在 2GB 卡上要小心显存，本脚本每图 3 个 96MB buffer，
    用完即 destroy。
"""
from __future__ import annotations

import argparse
import glob
import json
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image

# ---------------------------------------------------------------- 算法常量
EXPOSURE = 1.12
GAMMA = 0.92          # 底片 gamma
CURVE_P = 1.85        # S 曲线
SAT = 1.18            # 保亮度饱和度
GAMUT_ITERS = 10      # 色域压缩轮数
GAMUT_PULL = 0.12
SOFT = 0.35           # 高光软限
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
LUT_N = 33
BLUR_R = 8

WORKLOADS = ("w1_point", "w2_lut", "w3_blur")


# ---------------------------------------------------------------- CPU 参考实现
def srgb_decode(c: np.ndarray) -> np.ndarray:
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4).astype(np.float32)


def srgb_encode(x: np.ndarray) -> np.ndarray:
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * (x ** (1.0 / 2.4)) - 0.055).astype(np.float32)


def _to_f32(rgb_u8: np.ndarray) -> np.ndarray:
    return rgb_u8.astype(np.float32) * np.float32(1.0 / 255.0)


def _to_u8(f: np.ndarray) -> np.ndarray:
    return np.clip(np.floor(f * 255.0 + 0.5), 0, 255).astype(np.uint8)


def cpu_point_chain(rgb_u8: np.ndarray, y0: int, y1: int) -> np.ndarray:
    lin = srgb_decode(_to_f32(rgb_u8[y0:y1]))
    lin = np.maximum(lin * np.float32(EXPOSURE), 0.0)
    lin = np.power(lin, np.float32(GAMMA))
    # 底片 gamma 后必须钳到 [0,1]：高光超过 1 会让 1-lin 变负、pow 出 NaN
    np.clip(lin, 0.0, 1.0, out=lin)
    a = np.power(lin, np.float32(CURVE_P))
    b = np.power(np.float32(1.0) - lin, np.float32(CURVE_P))
    lin = a / (a + b + np.float32(1e-6))
    l = (lin @ LUMA).astype(np.float32)
    lin = l[..., None] + (lin - l[..., None]) * np.float32(SAT)
    for _ in range(GAMUT_ITERS):
        lu = np.maximum(lin @ LUMA, np.float32(1e-6)).astype(np.float32)
        d = lin - lu[..., None]
        np.maximum(d, 0.0, out=d)
        lin = lin - d * np.float32(GAMUT_PULL)
    lin = lin / (np.float32(1.0) + np.float32(SOFT) * lin)
    np.clip(lin, 0.0, 1.0, out=lin)
    return _to_u8(srgb_encode(lin))


def _box_axis(f: np.ndarray, r: int, axis: int) -> np.ndarray:
    """沿 axis 做半径 r 的盒式均值（边缘 clamp 复制），float64 前缀和保证精度。"""
    pad = [(0, 0)] * f.ndim
    pad[axis] = (r, r)
    p = np.pad(f.astype(np.float64), pad, mode="edge")
    cs = np.cumsum(p, axis=axis)
    zero_shape = list(cs.shape)
    zero_shape[axis] = 1
    cs = np.concatenate([np.zeros(zero_shape, np.float64), cs], axis=axis)
    n = 2 * r + 1
    hi = [slice(None)] * f.ndim
    lo = [slice(None)] * f.ndim
    hi[axis] = slice(n, None)
    lo[axis] = slice(0, -n)
    return ((cs[tuple(hi)] - cs[tuple(lo)]) / n).astype(np.float32)


def cpu_blur(rgb_u8: np.ndarray, y0: int, y1: int, halo: int) -> np.ndarray:
    """分带模糊：为了纵向也准确，向上/下各多取 halo 行，算完裁掉。"""
    h = rgb_u8.shape[0]
    s = max(0, y0 - halo)
    e = min(h, y1 + halo)
    f = _to_f32(rgb_u8[s:e])
    f = _box_axis(f, BLUR_R, 1)      # 水平
    # 垂直方向需要整段（含 halo）都算，最后由调用方按 halo 裁切
    f = _box_axis(f, BLUR_R, 0)      # 垂直
    out = _to_u8(f)
    return out[y0 - s: y0 - s + (y1 - y0)]


def cpu_lut(rgb_u8: np.ndarray, y0: int, y1: int, table_u8: np.ndarray) -> np.ndarray:
    """33³ 三线性插值查表，table_u8 形状 (N,N,N,3)，索引 [bz][gy][rx]。"""
    v = srgb_decode(_to_f32(rgb_u8[y0:y1]))
    p = np.clip(v, 0.0, 1.0) * np.float32(LUT_N - 1)
    i0 = np.floor(p).astype(np.int32)
    np.clip(i0, 0, LUT_N - 2, out=i0)
    fr = (p - i0).astype(np.float32)
    flat = table_u8.reshape(-1, 3).astype(np.float32) * np.float32(1.0 / 255.0)

    r0, g0, b0 = i0[..., 0], i0[..., 1], i0[..., 2]
    fr_, fg_, fb_ = fr[..., 0:1], fr[..., 1:2], fr[..., 2:3]

    def corner(dz: int, dy: int, dx: int) -> np.ndarray:
        idx = ((b0 + dz) * LUT_N + (g0 + dy)) * LUT_N + (r0 + dx)
        return flat[idx]                       # (h,w,3)

    c000, c100 = corner(0, 0, 0), corner(0, 0, 1)
    c010, c110 = corner(0, 1, 0), corner(0, 1, 1)
    c001, c101 = corner(1, 0, 0), corner(1, 0, 1)
    c011, c111 = corner(1, 1, 0), corner(1, 1, 1)
    c00 = c000 + (c100 - c000) * fr_
    c01 = c001 + (c101 - c001) * fr_
    c10 = c010 + (c110 - c010) * fr_
    c11 = c011 + (c111 - c011) * fr_
    c0 = c00 + (c10 - c00) * fg_
    c1 = c01 + (c11 - c01) * fg_
    out = c0 + (c1 - c0) * fb_
    np.clip(out, 0.0, 1.0, out=out)
    return _to_u8(srgb_encode(out))


def run_bands(fn, h: int, threads: int, halo: int = 0) -> np.ndarray:
    """把 h 行切成 threads 段，fn(y0,y1) 返回该段结果，按序拼回。"""
    if threads <= 1:
        return fn(0, h)
    step = (h + threads - 1) // threads
    spans = [(i, min(h, i + step)) for i in range(0, h, step)]
    with ThreadPoolExecutor(max_workers=threads) as ex:
        parts = list(ex.map(lambda s: fn(s[0], s[1]), spans))
    return np.concatenate(parts, axis=0)


# ---------------------------------------------------------------- WGSL
SRGB_FNS = """
const LUMA = vec3<f32>(0.2126, 0.7152, 0.0722);

fn srgb_decode(c: vec3<f32>) -> vec3<f32> {
  let lo = c / 12.92;
  let hi = pow((c + vec3<f32>(0.055)) / 1.055, vec3<f32>(2.4));
  return select(hi, lo, c <= vec3<f32>(0.04045));
}

fn srgb_encode(x: vec3<f32>) -> vec3<f32> {
  let lo = x * 12.92;
  let hi = 1.055 * pow(x, vec3<f32>(1.0 / 2.4)) - 0.055;
  return select(hi, lo, x <= vec3<f32>(0.0031308));
}

fn unpack(px: u32) -> vec3<f32> {
  return vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u)) * (1.0 / 255.0);
}

fn pack(c: vec3<f32>) -> u32 {
  let q = vec3<u32>(clamp(c * 255.0 + 0.5, vec3<f32>(0.0), vec3<f32>(255.0)));
  return q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

WGSL_POINT = SRGB_FNS + """
struct Params { exposure: f32, sat: f32, gamma: f32, soft: f32,
                width: u32, height: u32, pad0: u32, pad1: u32 };
@group(0) @binding(0) var<uniform> P: Params;
@group(0) @binding(1) var<storage, read> src: array<u32>;
@group(0) @binding(2) var<storage, read_write> dst: array<u32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= P.width || gid.y >= P.height) { return; }
  let i = gid.y * P.width + gid.x;
  var lin = srgb_decode(unpack(src[i]));
  lin = max(lin * P.exposure, vec3<f32>(0.0));
  lin = clamp(pow(lin, vec3<f32>(P.gamma)), vec3<f32>(0.0), vec3<f32>(1.0));
  let a = pow(lin, vec3<f32>(1.85));
  let b = pow(vec3<f32>(1.0) - lin, vec3<f32>(1.85));
  lin = a / (a + b + vec3<f32>(1e-6));
  let l = dot(lin, LUMA);
  lin = vec3<f32>(l) + (lin - vec3<f32>(l)) * P.sat;
  for (var k: i32 = 0; k < 10; k = k + 1) {
    let lu = max(dot(lin, LUMA), 1e-6);
    let d = max(lin - vec3<f32>(lu), vec3<f32>(0.0));
    lin = lin - d * 0.12;
  }
  lin = lin / (vec3<f32>(1.0) + P.soft * lin);
  dst[i] = pack(srgb_encode(clamp(lin, vec3<f32>(0.0), vec3<f32>(1.0))));
}
"""

WGSL_BLUR_H = """
struct BP { width: u32, height: u32, radius: u32, pad: u32 };
@group(0) @binding(0) var<uniform> B: BP;
@group(0) @binding(1) var<storage, read> src: array<u32>;
@group(0) @binding(2) var<storage, read_write> dst: array<u32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= B.width || gid.y >= B.height) { return; }
  let r = i32(B.radius);
  let y = i32(gid.y);
  var acc = vec3<f32>(0.0);
  for (var k: i32 = -r; k <= r; k = k + 1) {
    let x = clamp(i32(gid.x) + k, 0, i32(B.width) - 1);
    let px = src[u32(y) * B.width + u32(x)];
    acc = acc + vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u));
  }
  let o = acc / f32(2 * r + 1);
  let q = vec3<u32>(clamp(o + 0.5, vec3<f32>(0.0), vec3<f32>(255.0)));
  dst[u32(y) * B.width + gid.x] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

WGSL_BLUR_V = WGSL_BLUR_H.replace(
    """    let x = clamp(i32(gid.x) + k, 0, i32(B.width) - 1);
    let px = src[u32(y) * B.width + u32(x)];""",
    """    let yy = clamp(y + k, 0, i32(B.height) - 1);
    let px = src[u32(yy) * B.width + gid.x];""",
).replace("let y = i32(gid.y);", "let y = i32(gid.y);")

WGSL_LUT = SRGB_FNS + f"""
struct LP {{ width: u32, height: u32, pad0: u32, pad1: u32 }};
@group(0) @binding(0) var<uniform> L: LP;
@group(0) @binding(1) var<storage, read> src: array<u32>;
@group(0) @binding(2) var<storage, read_write> dst: array<u32>;
@group(0) @binding(3) var lut_tex: texture_3d<f32>;
@group(0) @binding(4) var lut_smp: sampler;

const LUT_N = {LUT_N}.0;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {{
  if (gid.x >= L.width || gid.y >= L.height) {{ return; }}
  let i = gid.y * L.width + gid.x;
  let lin = clamp(srgb_decode(unpack(src[i])), vec3<f32>(0.0), vec3<f32>(1.0));
  // 采样点落在 texel 中心，和 CPU 的三线性插值对齐
  let uv = (lin * (LUT_N - 1.0) + vec3<f32>(0.5)) / LUT_N;
  let o = textureSampleLevel(lut_tex, lut_smp, uv, 0.0).rgb;
  dst[i] = pack(srgb_encode(clamp(o, vec3<f32>(0.0), vec3<f32>(1.0))));
}}
"""


# ---------------------------------------------------------------- GPU 后端
class GpuBackend:
    def __init__(self):
        import wgpu
        self.wgpu = wgpu
        adapter = wgpu.gpu.request_adapter_sync(power_preference="high-performance")
        if adapter is None:
            raise RuntimeError("没有可用的 WebGPU 适配器")
        self.adapter = adapter
        self.device = adapter.request_device_sync()
        self.queue = self.device.queue
        self.info = dict(adapter.info)
        self._pipes = {}

    # -- 基础设施
    def _pipe(self, key, code):
        if key in self._pipes:
            return self._pipes[key]
        wgpu = self.wgpu
        mod = self.device.create_shader_module(code=code)
        pipe = self.device.create_compute_pipeline(
            layout="auto", compute={"module": mod, "entry_point": "main"}
        )
        self._pipes[key] = pipe
        return pipe

    def _buf(self, nbytes, extra=0):
        wgpu = self.wgpu
        return self.device.create_buffer(
            size=nbytes,
            usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST | wgpu.BufferUsage.COPY_SRC | extra,
        )

    def _uniform(self, payload: bytes):
        wgpu = self.wgpu
        buf = self.device.create_buffer(
            size=len(payload), usage=wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST
        )
        self.queue.write_buffer(buf, 0, payload)
        return buf

    def _dispatch(self, pipe, bg, w, h):
        import math
        enc = self.device.create_command_encoder()
        cp = enc.begin_compute_pass()
        cp.set_pipeline(pipe)
        cp.set_bind_group(0, bg)
        cp.dispatch_workgroups(math.ceil(w / 8), math.ceil(h / 8), 1)
        cp.end()
        self.queue.submit([enc.finish()])

    def _read(self, buf, nbytes):
        raw = self.queue.read_buffer(buf)
        return np.frombuffer(bytes(raw[:nbytes]), np.uint8)

    # -- 三个工作量
    def point_chain(self, packed: bytes, w, h):
        pipe = self._pipe("point", WGSL_POINT)
        n = len(packed)
        src = self._buf(n)
        dst = self._buf(n)
        p = self.device.create_bind_group(
            layout=pipe.get_bind_group_layout(0),
            entries=[
                {"binding": 0, "resource": {"buffer": self._uniform(
                    struct.pack("<4f4I", EXPOSURE, SAT, GAMMA, SOFT, w, h, 0, 0))}},
                {"binding": 1, "resource": {"buffer": src, "offset": 0, "size": n}},
                {"binding": 2, "resource": {"buffer": dst, "offset": 0, "size": n}},
            ],
        )
        self.queue.write_buffer(src, 0, packed)
        self._dispatch(pipe, p, w, h)
        out = self._read(dst, n)
        src.destroy(); dst.destroy()
        return out

    def lut_lookup(self, packed: bytes, w, h, table_u8):
        wgpu = self.wgpu
        pipe = self._pipe("lut", WGSL_LUT)
        n = len(packed)
        src = self._buf(n)
        dst = self._buf(n)
        if "lut_tex" not in self.__dict__:
            tex = self.device.create_texture(
                size=(LUT_N, LUT_N, LUT_N),
                dimension="3d",
                format="rgba8unorm",
                usage=wgpu.TextureUsage.TEXTURE_BINDING | wgpu.TextureUsage.COPY_DST,
            )
            rgba = np.ones((LUT_N, LUT_N, LUT_N, 4), np.uint8) * 255
            rgba[..., :3] = table_u8
            self.queue.write_texture(
                {"texture": tex},
                rgba.tobytes(),
                {"bytes_per_row": LUT_N * 4, "rows_per_image": LUT_N},
                (LUT_N, LUT_N, LUT_N),
            )
            self.lut_tex = tex
            self.lut_view = tex.create_view()
            self.lut_smp = self.device.create_sampler(
                mag_filter="linear", min_filter="linear",
                address_mode_u="clamp-to-edge", address_mode_v="clamp-to-edge",
                address_mode_w="clamp-to-edge",
            )
        p = self.device.create_bind_group(
            layout=pipe.get_bind_group_layout(0),
            entries=[
                {"binding": 0, "resource": {"buffer": self._uniform(struct.pack("<4I", w, h, 0, 0))}},
                {"binding": 1, "resource": {"buffer": src, "offset": 0, "size": n}},
                {"binding": 2, "resource": {"buffer": dst, "offset": 0, "size": n}},
                {"binding": 3, "resource": self.lut_view},
                {"binding": 4, "resource": self.lut_smp},
            ],
        )
        self.queue.write_buffer(src, 0, packed)
        self._dispatch(pipe, p, w, h)
        out = self._read(dst, n)
        src.destroy(); dst.destroy()
        return out

    def blur(self, packed: bytes, w, h):
        pipe_h = self._pipe("blur_h", WGSL_BLUR_H)
        pipe_v = self._pipe("blur_v", WGSL_BLUR_V)
        n = len(packed)
        src = self._buf(n)
        tmp = self._buf(n)
        dst = self._buf(n)
        uni = self._uniform(struct.pack("<4I", w, h, BLUR_R, 0))
        bg1 = self.device.create_bind_group(layout=pipe_h.get_bind_group_layout(0), entries=[
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src, "offset": 0, "size": n}},
            {"binding": 2, "resource": {"buffer": tmp, "offset": 0, "size": n}},
        ])
        bg2 = self.device.create_bind_group(layout=pipe_v.get_bind_group_layout(0), entries=[
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": tmp, "offset": 0, "size": n}},
            {"binding": 2, "resource": {"buffer": dst, "offset": 0, "size": n}},
        ])
        self.queue.write_buffer(src, 0, packed)
        self._dispatch(pipe_h, bg1, w, h)
        self._dispatch(pipe_v, bg2, w, h)
        out = self._read(dst, n)
        src.destroy(); tmp.destroy(); dst.destroy()
        return out


# ---------------------------------------------------------------- 编排
def load_image(path: Path, long_edge: int | None) -> np.ndarray:
    with Image.open(path) as im:
        im = im.convert("RGB")
        if long_edge and max(im.size) > long_edge:
            s = long_edge / max(im.size)
            im = im.resize((max(1, round(im.size[0] * s)), max(1, round(im.size[1] * s))), Image.LANCZOS)
        return np.asarray(im, np.uint8)


def pack_rgba(rgb: np.ndarray) -> bytes:
    h, w, _ = rgb.shape
    buf = np.empty((h, w, 4), np.uint8)
    buf[..., :3] = rgb
    buf[..., 3] = 255
    return buf.tobytes()


def make_lut_table() -> np.ndarray:
    """构造一条有代表性的 33³ 表：轻度提亮 + 轻微去饱和 + 高光滚降。"""
    idx = np.linspace(0, 1, LUT_N, dtype=np.float32)
    z, y, x = np.meshgrid(idx, idx, idx, indexing="ij")   # [b][g][r]
    lin = np.stack([x, y, z], -1)
    lin = np.power(lin, np.float32(0.94))
    l = (lin @ LUMA)[..., None]
    lin = l + (lin - l) * np.float32(0.96)
    lin = lin / (np.float32(1.0) + np.float32(0.12) * lin)
    np.clip(lin, 0, 1, out=lin)
    srgb = srgb_encode(lin.astype(np.float32))
    return _to_u8(srgb)


def bench_cpu(fn, threads: int, reps: int) -> float:
    fn()  # 预热
    best = float("inf")
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        best = min(best, (time.perf_counter() - t0) * 1000)
    return best


def bench_gpu(fn, reps: int) -> float:
    fn()  # 预热（含 shader 编译 / 纹理上传）
    best = float("inf")
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        best = min(best, (time.perf_counter() - t0) * 1000)
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--images", default=r"C:\Users\Admin\Pictures\实机照片\*.jpg")
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--threads", default="1,4,8,16")
    ap.add_argument("--long-edge", type=int, default=0, help="0=原图；1280=预览档")
    ap.add_argument("--only", default="", help="只跑指定工作量，逗号分隔：w1_point,w2_lut,w3_blur")
    ap.add_argument("--no-gpu", action="store_true")
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    thread_list = [int(t) for t in args.threads.split(",") if t.strip()]
    want = [w for w in (args.only.split(",") if args.only else WORKLOADS) if w]
    files: list[Path] = []
    for pat in args.images.split(";"):
        pat = pat.strip().strip('"')
        if pat:
            files.extend(Path(p) for p in sorted(glob.glob(pat)))
    if not files:
        print("没找到图片：", args.images)
        return 2

    gpu = None
    if not args.no_gpu:
        try:
            gpu = GpuBackend()
            print(f"[gpu] {gpu.info.get('device')} / {gpu.info.get('backend_type')} / "
                  f"{gpu.info.get('adapter_type')}")
        except Exception as e:            # noqa: BLE001
            print(f"[gpu] 不可用：{type(e).__name__}: {e}")

    table_u8 = make_lut_table()
    results: dict = {"env": {"gpu": gpu.info if gpu else None, "threads": thread_list,
                             "reps": args.reps, "long_edge": args.long_edge},
                     "images": {}}

    for path in files:
        rgb = load_image(path, args.long_edge or None)
        h, w = rgb.shape[:2]
        mp = h * w / 1e6
        packed = pack_rgba(rgb)
        row: dict = {"size": f"{w}x{h}", "mp": round(mp, 2), "runs": {}}
        print(f"\n=== {path.name}  {w}x{h}  {mp:.1f}MP ===")

        # CPU 单线程参考结果，用于 parity 比对
        ref = {}

        if "w1_point" in want:
            f = lambda: cpu_point_chain(rgb, 0, h)   # noqa: E731
            ref["w1_point"] = f()
            for t in thread_list:
                ms = bench_cpu(lambda t=t: run_bands(lambda a, b: cpu_point_chain(rgb, a, b), h, t),
                               t, args.reps)
                row["runs"].setdefault("w1_point", {})[f"cpu_{t}t"] = round(ms, 1)
                print(f"  W1 点运算链  CPU {t:2d} 线程 : {ms:8.1f} ms")
            if gpu:
                ms = bench_gpu(lambda: gpu.point_chain(packed, w, h), args.reps)
                got = gpu.point_chain(packed, w, h).reshape(h, w, 4)[..., :3]
                row["runs"]["w1_point"]["gpu_wgsl"] = round(ms, 1)
                row["runs"]["w1_point"]["parity"] = parity(ref["w1_point"], got)
                print(f"  W1 点运算链  GPU      : {ms:8.1f} ms   parity={row['runs']['w1_point']['parity']}")

        if "w2_lut" in want:
            f = lambda: cpu_lut(rgb, 0, h, table_u8)   # noqa: E731
            ref["w2_lut"] = f()
            for t in thread_list:
                ms = bench_cpu(lambda t=t: run_bands(lambda a, b: cpu_lut(rgb, a, b, table_u8), h, t),
                               t, args.reps)
                row["runs"].setdefault("w2_lut", {})[f"cpu_{t}t"] = round(ms, 1)
                print(f"  W2 3D LUT    CPU {t:2d} 线程 : {ms:8.1f} ms")
            if gpu:
                ms = bench_gpu(lambda: gpu.lut_lookup(packed, w, h, table_u8), args.reps)
                got = gpu.lut_lookup(packed, w, h, table_u8).reshape(h, w, 4)[..., :3]
                row["runs"]["w2_lut"]["gpu_wgsl"] = round(ms, 1)
                row["runs"]["w2_lut"]["parity"] = parity(ref["w2_lut"], got)
                print(f"  W2 3D LUT    GPU      : {ms:8.1f} ms   parity={row['runs']['w2_lut']['parity']}")

        if "w3_blur" in want:
            f = lambda: cpu_blur(rgb, 0, h, 0)   # noqa: E731
            ref["w3_blur"] = f()
            for t in thread_list:
                ms = bench_cpu(lambda t=t: run_bands(
                    lambda a, b: cpu_blur(rgb, a, b, BLUR_R if t > 1 else 0), h, t,
                    halo=BLUR_R if t > 1 else 0), t, args.reps)
                row["runs"].setdefault("w3_blur", {})[f"cpu_{t}t"] = round(ms, 1)
                print(f"  W3 邻域模糊  CPU {t:2d} 线程 : {ms:8.1f} ms")
            if gpu:
                ms = bench_gpu(lambda: gpu.blur(packed, w, h), args.reps)
                got = gpu.blur(packed, w, h).reshape(h, w, 4)[..., :3]
                row["runs"]["w3_blur"]["gpu_wgsl"] = round(ms, 1)
                row["runs"]["w3_blur"]["parity"] = parity(ref["w3_blur"], got)
                print(f"  W3 邻域模糊  GPU      : {ms:8.1f} ms   parity={row['runs']['w3_blur']['parity']}")

        results["images"][path.name] = row

    print_table(results)
    if args.json:
        Path(args.json).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON → {args.json}")
    return 0


def parity(a: np.ndarray, b: np.ndarray) -> dict:
    d = np.abs(a.astype(np.int16) - b.astype(np.int16))
    maxd = int(d.max())
    p99 = float(np.percentile(d, 99))
    over2 = float((d > 2).mean() * 100)
    return {"max": maxd, "p99": round(p99, 2), "pct_gt2": round(over2, 3),
            "verdict": "OK" if (maxd <= 2 and over2 < 0.01) else "FAIL"}


def print_table(res: dict) -> None:
    imgs = res["images"]
    print("\n\n## 结果\n")
    for wl, title in (("w1_point", "W1 点运算链"), ("w2_lut", "W2 3D LUT 查表"), ("w3_blur", "W3 邻域模糊 r=8")):
        rows = [(n, r) for n, r in imgs.items() if wl in r["runs"]]
        if not rows:
            continue
        cols = list(rows[0][1]["runs"][wl].keys())
        head = "| 图 | 像素 | " + " | ".join(_col_label(c) for c in cols) + " |"
        sep = "|" + "---|" * (len(cols) + 2)
        print(f"### {title}\n")
        print(head)
        print(sep)
        for n, r in rows:
            cells = []
            for c in cols:
                v = r["runs"][wl][c]
                if isinstance(v, (int, float)):
                    cells.append(f"{v:.1f}")
                elif isinstance(v, dict):
                    cells.append(f"{v['verdict']}(Δmax {v['max']})")
                else:
                    cells.append("-")
            print(f"| {n[:34]} | {r['size']} | " + " | ".join(cells) + " |")
        print()


def _col_label(c: str) -> str:
    if c.startswith("cpu_"):
        return "CPU " + c[4:].replace("t", " 线程")
    if c == "gpu_wgsl":
        return "GPU(WGSL)"
    return c


if __name__ == "__main__":
    sys.exit(main())