# -*- coding: utf-8 -*-
"""产品口径的 GPU(WGSL) 滤镜基准：CPU numpy 路径 vs GPU 路径，同一套输入、同一套算子。

与 `wgsl_vs_threads.py`（wgpu 可行性实验）的分工：
  - 那份证明「同一段 WGSL 算法在 GPU 上比 numpy 快 1~2 个数量级」；
  - 这份测**产品真实调用路径**（film_render.film_array / clarity.apply_clarity /
    ops_local.grade_image），包含 CPU 侧的小图准备（统计、曝光、LUT 烘焙）与
    上传/读回，数字才是能写进验收报告的口径。

用法（仓库根目录）：
  python\.venv-ai\Scripts\python.exe python\bench\bench_gpu_filters.py
  python\.venv-ai\Scripts\python.exe python\bench\bench_gpu_filters.py --image 某张照片.jpg
  python\.venv-ai\Scripts\python.exe python\bench\bench_gpu_filters.py --sizes 1280,full --rounds 3

口径：
  - 每档先预热 1 次（含 shader 编译 / LUT 烘焙 / 纹理上传），再取 rounds 次里的最小值；
  - CPU 参考 = AI_STUDIO_GPU_FILTER=0 走原 numpy 路径（单线程，与单张预览/出片一致）；
  - 24MP 默认用合成图（含高光/深暗/肤色块），也可传 --image 用真图；
  - 默认同时打印 GPU 与 CPU 的逐像素差（mean/p99/max），确认加速没换来画质漂移。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from ai_studio import clarity, film_engine, film_render, film_styles, ops_local  # noqa: E402
from ai_studio import blemish, facewarp, relight, skinretouch, skintone  # noqa: E402
from ai_studio.gpu import device  # noqa: E402

_MODE = device.MODE_ENV


def synth(w: int, h: int) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = 0.55 + 0.40 * np.sin(xx / 53.0)
    g = 0.50 + 0.35 * np.sin(yy / 41.0 + 1.1)
    b = 0.85 - 0.30 * (yy / h)
    img = np.stack([r, g, b], -1)
    img[: h // 3, :, 2] = 1.0
    img[h // 2:, : w // 3, 0] = 0.95
    img[h // 2:, w // 2:, :] *= 0.10
    img[h // 3: h // 2, w // 3: w // 2] = (0.82, 0.62, 0.52)
    return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)


def _set_mode(mode: str) -> None:
    if mode == "auto":
        os.environ.pop(_MODE, None)
    else:
        os.environ[_MODE] = mode


def _bench(fn, rounds: int):
    fn()  # 预热
    best = float("inf")
    out = None
    for _ in range(rounds):
        t0 = time.perf_counter()
        out = fn()
        best = min(best, (time.perf_counter() - t0) * 1000.0)
    return best, out


def _diff(a: np.ndarray, b: np.ndarray) -> str:
    d = np.abs(a.astype(np.int16) - b.astype(np.int16))
    return (f"mean {d.mean():.2f} · p99 {np.percentile(d, 99):.0f} · "
            f"max {d.max()} · >2级 {(d > 2).mean() * 100:.3f}%")


def run_size(label: str, rgb: np.ndarray, rounds: int) -> None:
    h, w = rgb.shape[:2]
    print(f"\n=== {label}  {w}x{h}  ({h * w / 1e6:.1f}MP) ===")
    stats = film_engine.analyze(rgb)
    _, recipe = film_styles.resolve("portra400", "auto")
    pil = Image.fromarray(rgb)

    cases = [
        ("胶片 portra400", lambda: film_render.film_array(rgb, recipe, stats)),
        ("胶片 + 后调 vintage_amber",
         lambda: film_render.film_array(rgb, recipe, stats,
                                        grade="vintage_amber", grade_strength=0.8)),
        ("局部层次 clarity(0.35)",
         lambda: clarity.apply_clarity(rgb, 0.35, True)),
        ("自适应调色 auto_grade(natural)",
         lambda: np.asarray(ops_local.grade_image(pil, "natural", 1.0)[0])),
    ]
    print(f"{'算子':<28}{'CPU(ms)':>10}{'GPU(ms)':>10}{'加速':>8}   对齐")
    for name, fn in cases:
        _set_mode("0")
        cpu_ms, cpu_out = _bench(fn, 1 if label == "full" else rounds)
        _set_mode("auto")
        gpu_ms, gpu_out = _bench(fn, rounds)
        same = isinstance(gpu_out, np.ndarray) and isinstance(cpu_out, np.ndarray)
        par = _diff(cpu_out, gpu_out) if same else "(PIL)"
        print(f"{name:<28}{cpu_ms:>10.1f}{gpu_ms:>10.1f}{cpu_ms / max(gpu_ms, 1e-6):>7.1f}x   {par}")
    _set_mode("auto")


def run_roi_section(rounds: int) -> None:
    """人脸 ROI 皮肤算子（1200×1000 合成脸）：疾痘 / 磨皮 / 肤色 / 液化重采样 / 打光低通。"""
    h, w = 1000, 1200
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    rng = np.random.default_rng(7)
    base = np.stack([
        0.80 + 0.05 * np.sin(xx / 90.0),
        0.62 + 0.04 * np.sin(yy / 70.0),
        0.52 + 0.03 * np.cos(xx / 50.0),
    ], -1) + rng.normal(0, 0.02, (h, w, 3))
    for cy, cx, r in ((300, 400, 12), (520, 700, 9), (700, 350, 15)):
        wgt = np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * r * r))
        base[..., 0] += 0.16 * wgt
        base[..., 1] += 0.03 * wgt
        base[..., 2] += 0.03 * wgt
    face = np.clip(base * 255.0 + 0.5, 0, 255).astype(np.uint8)
    del base, yy, xx
    mask = np.zeros((h, w), np.float32)
    mask[200:800, 250:950] = 0.9
    cheek = np.zeros((h, w), np.float32)
    cheek[420:620, 300:500] = 1.0
    cheek[420:620, 700:900] = 1.0
    dx = (rng.random((h, w)).astype(np.float32) - 0.5) * 20.0
    dy = (rng.random((h, w)).astype(np.float32) - 0.5) * 20.0
    p = skintone.SkinParams(brighten=2.0, blush=2.5, hue_shift=2.0, chroma=3.0)
    anchor = skintone.SkinAnchor(hue=250.0, chroma=22.0, cheek_a=12.0)
    face_f = face.astype(np.float32)
    skin_luma = face_f[..., 0] * 0.9
    cases = [
        ("疾痘 retouch_blemishes", lambda: blemish.retouch_blemishes(face, mask, 0.42, 28.0)),
        ("磨皮 smooth_skin", lambda: skinretouch.smooth_skin(
            face, mask, 0.45, 6.0, 0.55, blemish_radius=18.0)),
        ("肤色 correct_region", lambda: skintone.correct_region(face, mask, cheek, anchor, p)),
        ("液化 _remap", lambda: facewarp._remap(face_f, dx, dy)),
        ("打光 low_pass", lambda: relight.low_pass(skin_luma, 83.0)),
    ]
    print(f"\n=== ROI 皮肤算子  1200x1000（24MP 真脸框同量级）===")
    print(f"{'算子':<24}{'CPU(ms)':>10}{'GPU(ms)':>10}{'加速':>8}   对齐")
    for name, fn in cases:
        _set_mode("0")
        cpu_ms, cpu_out = _bench(fn, 1)
        _set_mode("auto")
        gpu_ms, gpu_out = _bench(fn, rounds)
        a, b = np.asarray(cpu_out), np.asarray(gpu_out)
        if a.dtype == np.uint8:
            par = _diff(a, b)
        else:
            d = np.abs(a - b)
            par = f"max {d.max():.4f}"
        print(f"{name:<24}{cpu_ms:>10.1f}{gpu_ms:>10.1f}{cpu_ms / max(gpu_ms, 1e-6):>7.1f}x   {par}")
    _set_mode("auto")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="", help="真图路径；缺省用合成图")
    ap.add_argument("--sizes", default="1280,full", help="1280,full 或像素长边")
    ap.add_argument("--rounds", type=int, default=3)
    args = ap.parse_args()

    print(f"[gpu] {device.status(probe=True)}")
    if not device.available():
        print("GPU 不可用，退出")
        return 1
    sizes = [s.strip() for s in args.sizes.split(",") if s.strip()]

    if args.image:
        base = Image.open(args.image).convert("RGB")
        base_np = np.asarray(base, np.uint8)
    else:
        base = None
        base_np = None

    for sz in sizes:
        if base_np is None:
            if sz == "full":
                rgb = synth(6000, 4000)
                label = "full"
            else:
                long_edge = int(sz)
                s = long_edge / 1280.0
                rgb = synth(int(1280 * s), int(853 * s))
                label = sz
        else:
            if sz == "full":
                rgb = base_np
                label = "full"
            else:
                long_edge = int(sz)
                m = max(base.size)
                if m > long_edge:
                    s = long_edge / float(m)
                    im = base.resize((round(base.size[0] * s), round(base.size[1] * s)),
                                     Image.LANCZOS)
                else:
                    im = base
                rgb = np.asarray(im, np.uint8)
                label = sz
        run_size(label, rgb, args.rounds)
    run_roi_section(args.rounds)
    print("\n[gpu] 结束状态:", device.status())
    return 0


if __name__ == "__main__":
    sys.exit(main())
