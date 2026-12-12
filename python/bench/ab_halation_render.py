"""光晕 A/B 成片对照：同图同风格，只改 halation 倍数。

产出（`_ab_out/`）：
  film_<名>_h0.jpg    关掉光晕
  film_<名>_h1.jpg    配方原值（默认）
  film_<名>_h18.jpg   加强到 180%（界面滑杆上限附近）

同时打印「相对 h0 的逐像素增量统计」——光晕是低幅度层，平均值看不出，
所以报**最大增量、被影响像素占比、以及各通道的平均增量**（后者能直接看出
红光晕是否真的偏红：红 > 绿 > 蓝）。

为什么这是验收的一部分：光晕改坏的两种典型表现都不报错 ——
「根本没效果」和「整幅发灰」。前者看最大增量，后者看影响占比。

用法：python bench/ab_halation_render.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PIL import Image

from ai_studio import film_render

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(REPO, "_ab_out")
STYLE = "provia_base"

SOURCES = [
    # 实拍夜景：大量点光源，光晕最该出现的地方
    ("night", os.path.join(REPO, "night_city.jpg")),
]


def _backlit(h: int = 600, w: int = 800) -> np.ndarray:
    """合成「逆光 / 大面积亮面 + 暗环境」：亮面占 25%，暗底 0.03。

    为什么不用 test_fixture_photos：那五张全是**纯色测试图**（peak == median），
    `glow - src` 结构下残差恒为 0，本来就该一点效果都没有 —— 拿它们做 A/B 只能
    得出「参数没生效」的错误结论（第一版就踩了这个坑）。
    """
    img = np.full((h, w, 3), 0.03, dtype=np.float32)
    img[h // 5: 3 * h // 5, w // 5: 3 * w // 5] = 0.92
    # 加一条亮窗横条：验证不同大小的亮面都有层次，而不是只有大块才有光晕
    img[h // 2 - 4: h // 2 + 4, w - 40:] = 1.0
    return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    for name, path in SOURCES:
        if not os.path.isfile(path):
            print(f"跳过（缺文件）：{path}")
            continue
        arr = np.asarray(Image.open(path).convert("RGB"), dtype=np.uint8)
        _run(name, arr)
    _run("backlit", _backlit())
    print(f"\n已写出到 {OUT}")
    return 0


def _run(name: str, arr: np.ndarray) -> None:
    base = None
    print(f"\n[{name}] {arr.shape[1]}x{arr.shape[0]}  style={STYLE}")
    for tag, hv in (("h0", 0.0), ("h1", 1.0), ("h18", 1.8)):
        out, meta = film_render.apply(
            arr, {"style": STYLE, "engine": "film", "halation": hv})
        Image.fromarray(out).save(os.path.join(OUT, f"film_{name}_{tag}.jpg"), quality=95)
        if base is None:
            base = out.astype(np.int16)
            continue
        d = out.astype(np.int16) - base
        touched = float((d.max(axis=2) >= 2).mean() * 100.0)
        per_ch = [float(d[..., c].mean()) for c in range(3)]
        print(f"  {tag:<4} halation={meta['halation']:<4} "
              f"最大增量 {int(d.max())} 色阶 | ≥2色阶像素 {touched:5.1f}% | "
              f"通道均值 R{per_ch[0]:+.2f} G{per_ch[1]:+.2f} B{per_ch[2]:+.2f}")


if __name__ == "__main__":
    raise SystemExit(main())
