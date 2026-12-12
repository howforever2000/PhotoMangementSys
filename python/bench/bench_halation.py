"""光晕（halation）改前/改后对照基线。

用途：把 `film_engine.add_halation` 从「空间域三次 box 近似高斯」换成
「频域双指数 PSF」之前/之后，用**同一条命令、同一张图、同一组强度**产出：

  1) 各强度下的耗时（ms）—— 改前改后可直接相比（性能优先性要求实测数据）；
  2) 「光晕层」单独可视化：`add_halation(lin, s) - lin` 归一化后存 PNG。

为什么只存**差值层**而不是成片：成片里还叠着色调曲线、彩度表、肤色蒙版、
分色调、颗粒，那些环节本次一个都没改；存差值能让 A/B 只反映光晕自身的形状
变化，不被无关环节的微小差异干扰判断。

用法：
    python bench/bench_halation.py before
    python bench/bench_halation.py after

输出落在 `<repo>/_ab_out/halation_<tag>_*.png` 与同目录 `_timings_<tag>.txt`。
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PIL import Image

from ai_studio import film_engine

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SRC = os.path.join(REPO, "night_city.jpg")
OUT = os.path.join(REPO, "_ab_out")

# 与 15 条配方的 halation 取值范围对齐（film_styles.RECIPES：0.05 ~ 0.22）
STRENGTHS = (0.05, 0.10, 0.15, 0.22)


def _save_gray(arr: np.ndarray, name: str) -> None:
    """把浮点层压到 0~255 存 8bit PNG（按自身最大值归一，只看形状不看绝对量）。"""
    a = np.asarray(arr, dtype=np.float32)
    m = float(a.max())
    if m <= 0:
        Image.fromarray(np.zeros(a.shape[:2], np.uint8)).save(os.path.join(OUT, name))
        return
    Image.fromarray(np.clip(a / m * 255.0 + 0.5, 0, 255).astype(np.uint8)).save(
        os.path.join(OUT, name)
    )


def _bench_one(tag: str, label: str, lin: np.ndarray, lines: list[str]) -> None:
    """测一组强度下的耗时，并把光晕层存图。"""
    h, w = lin.shape[:2]
    lines.append(f"\n[{label}] {w}x{h} = {h * w / 1e6:.2f} MP")

    for s in STRENGTHS:
        # 预热一次（首次调用含 numpy 内部惰性初始化，单独计会污染数据）
        film_engine.add_halation(lin, s)
        # 取 3 次的最小值：平均值会被偶发 GC / 后排进程拉高，最小值才是真实成本
        best, out = 1e9, None
        for _ in range(3):
            t0 = time.perf_counter()
            out = film_engine.add_halation(lin, s)
            best = min(best, (time.perf_counter() - t0) * 1000.0)
        lines.append(f"  strength={s:<5} {best:8.1f} ms")
        print(f"  {label} strength={s:<5} {best:8.1f} ms")

        glow = out - lin
        lum = np.asarray(glow, dtype=np.float32).mean(axis=2)
        _save_gray(lum, f"halation_{tag}_{label}_s{int(s * 100):03d}.png")

        # 光晕的能量分布：超过自身最大值 1% 的像素占比（衡量"泛光范围"）
        if lum.max() > 0:
            spread = float((lum > lum.max() * 0.01).mean())
            lines.append(f"            覆盖 {spread * 100:.1f}% 画面 | 峰值 {lum.max():.4f}")


def _bench_steps(lin: np.ndarray, lines: list[str]) -> None:
    """把 add_halation 内部各步单独计时，定位真正的耗时点。"""
    y = film_engine.luma_of(lin)
    thr = np.percentile(y, 99.0)
    m = np.clip((y - thr) / max(1.0 - thr, 1e-3), 0.0, 1.0)
    src = (y * m).astype(np.float32)
    h, w = lin.shape[:2]

    def _t(fn, name: str) -> np.ndarray:
        fn()
        best, r = 1e9, None
        for _ in range(3):
            t0 = time.perf_counter()
            r = fn()
            best = min(best, (time.perf_counter() - t0) * 1000.0)
        lines.append(f"  {name:<18} {best:8.1f} ms")
        print(f"  {name:<18} {best:8.1f} ms")
        return r

    lines.append("\n[各步耗时]")
    small = _t(lambda: film_engine._down4(src), "_down4")
    sigma = max(1.0, 0.010 * min(small.shape[:2]))
    glow = _t(lambda: film_engine.blur(small, sigma), f"blur(sigma={sigma:.1f})")
    _t(lambda: film_engine._up4_smooth(glow, h, w), "_up4_smooth(->全分辨率)")


def main() -> int:
    tag = (sys.argv[1] if len(sys.argv) > 1 else "before").strip()
    os.makedirs(OUT, exist_ok=True)

    if not os.path.isfile(SRC):
        print(f"缺少素材：{SRC}")
        return 1

    img = Image.open(SRC).convert("RGB")
    lines: list[str] = [f"tag={tag}", f"src={os.path.basename(SRC)} {img.width}x{img.height}"]

    # 1) 原生尺寸（预览口径）
    arr = np.asarray(img, dtype=np.uint8)
    lin_native = film_engine.decode_u8(arr)
    _bench_one(tag, "native", lin_native, lines)

    # 2) 8MP 口径（出片口径）—— 用时只看尺寸，内容由 LANCZOS 放大即可
    big = img.resize((4000, 3000), Image.LANCZOS)
    lin_big = film_engine.decode_u8(np.asarray(big, dtype=np.uint8))
    _bench_one(tag, "8mp", lin_big, lines)

    _bench_steps(lin_big, lines)

    path = os.path.join(OUT, f"_timings_{tag}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\n已写出 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
