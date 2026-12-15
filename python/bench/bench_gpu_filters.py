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
    print("\n[gpu] 结束状态:", device.status())
    return 0


if __name__ == "__main__":
    sys.exit(main())
