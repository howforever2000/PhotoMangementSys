"""把「富士自然」的影调曲线画成表：输入亮度 → 输出亮度 → 局部斜率。

为什么要看斜率而不是看终点：层次感=影调分离能力，本质是曲线的**局部斜率**。
斜率 1.0 = 原样保留；斜率 <1 = 相邻两级被压到一起（细节消失）；斜率 >1 = 反差被拉开。
只看「变亮/变暗」会漏掉压平这件事——一条整体平移但斜率 0.7 的曲线，亮度没变，
细节却没了三成。

输出三列：
  输入   —— 原图某灰阶（0~255）
  输出   —— 走完「曝光归一 + 胶片曲线」后的灰阶
  斜率   —— 该点附近 d输出/d输入（以 8bit 灰阶为单位）
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import numpy as np

from ai_studio import film_engine as fe
from ai_studio import film_styles as fs

from probe_layering_loss import _lake

STYLE = "provia_base"


def _curve_probe(exp_scale: float, p: dict) -> tuple[np.ndarray, np.ndarray]:
    """返回 (输出灰阶表, 斜率表)，输入为 0~255 的 256 级灰阶。"""
    tabs = fe.curve_tables(p)
    lv = np.arange(256, dtype=np.float32) / 255.0
    lin = np.where(lv <= 0.04045, lv / 12.92, ((lv + 0.055) / 1.055) ** 2.4).astype(np.float32)
    lin3 = np.repeat(lin[:, None], 3, axis=1)
    y = fe.curve_apply(lin3, exp_scale, tabs)[:, 0]
    # 回到 display：引擎输出走 soft_limit 后直接 *255，这里按同口径还原
    out8 = np.clip(y * 255.0 + 0.5, 0, 255)
    slope = np.gradient(out8)
    return out8, slope


def main() -> int:
    lake = _lake()
    for name, arr in (("湖景（明亮逆光，接近你的照片）", lake),):
        stats = fe.analyze(arr)
        p = fe.adapt_params(fs.RECIPES[STYLE], stats["features"], stats.get("palette"))
        # exposure_for 吃的是**线性光**，不是 uint8（第一版直接把 arr 传进去，
        # 算出 scale=0.300 这种荒谬值，整张曲线表跟着错位）
        exp_scale, info = fe.exposure_for(
            fe.decode_u8(arr), stats["features"],
            float(p.get("ev_bias", 0.0)), float(p.get("exp_norm", 0.50)))
        out8, slope = _curve_probe(exp_scale, p)
        print(f"\n[{name}]  exp_scale={exp_scale:.3f}  exp_norm={p.get('exp_norm')}  "
              f"s_curve={p.get('s_curve')}  pivot={p.get('pivot')}")
        print(f"{'输入':>5}{'输出':>7}{'斜率':>7}   {'状态':<22}")
        for lv in (0, 8, 16, 24, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 192, 208, 224, 240, 255):
            s = float(slope[lv])
            if out8[lv] <= 0.6 and lv > 4:
                tag = "压到纯黑（细节全丢）"
            elif s >= 1.10:
                tag = "拉开反差"
            elif s <= 0.60:
                tag = "★ 压平（细节丢约 %d%%）" % round((1 - s) * 100)
            elif s <= 0.85:
                tag = "偏平"
            else:
                tag = "基本保留"
            print(f"{lv:>5}{out8[lv]:>7.0f}{s:>7.2f}   {tag:<22}")

        # 汇总：有多少输入灰阶被压到 0
        crushed = int((out8[1:] <= 0.6).sum())
        flat = int(((slope < 0.75) & (out8 > 0.6)).sum())
        print(f"\n  被压到纯黑：{crushed} 级（输入 1~{max(crushed,0)}）")
        print(f"  斜率 <0.75 的输入灰阶：{flat} 级")
        print(f"  曲线全程平均斜率：{float(slope[8:248].mean()):.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
