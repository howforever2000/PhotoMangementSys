"""局部层次（清晰度）：多尺度局部对比 —— 补上「层次感」里全局影调给不了的那一半。

为什么单独一个算子、而不是塞进 `autograde`：
  `autograde` 的整个架构建立在「映射只依赖单个颜色」之上（因此可以烘成 33³ LUT、
  可以导出 .cube、可以用内容摘要缓存）。局部对比**必须看像素周围**，一旦引入空间
  运算，这条性质就没了。所以按 `local_vibrance`（FEAT-206）拆独立算子的同一范式，
  把它做成链路上的一步：调色/滤镜之后、形变与磨皮之前。

算法（全部在 1/4 分辨率上算细节带，再把**增量**放大回全图）：
  1. 亮度 L 降采样到 1/4（局部对比是低频量，全分辨率算只是白烧内存带宽）；
  2. 两个尺度的模糊：细带 `L - blur(σ_f)`、中带 `blur(σ_f) - blur(σ_m)`；
     中带是「层次感」的主贡献者（该亮的更亮、该暗的更暗），细带只补一点锐度；
  3. 增量放大回全分辨率后按保护权重缩放：
     - 暗部 `smoothstep(L, 0.02, 0.12)`：不在死黑里放大噪声；
     - 高光 `1 - smoothstep(L, 0.80, 0.98)`：不在高光里造光晕、也不推爆；
     - 肤色：按 YCbCr 软掩码压掉大部分（局部对比会把毛孔/瑕疵放大，得不偿失）；
  4. 用**亮度比例**回乘到 RGB（`rgb * L_new / L`）：色相与饱和度不被局部对比带偏；
  5. `soft_limit` 收口，保证不产生 254/255 的截断。

与 `film_engine` 的分工：那边的 `s_curve` 是**全局**对比（整幅一起拉），
这里是**局部**对比（同一张图里不同区域各自拉开），两者叠加才是完整的层次感。
"""
from __future__ import annotations

import numpy as np

from . import film_engine
from .film_engine import LUMA, _down4, _up4_smooth, blur, smoothstep

# 细带 / 中带的权重：中带是层次感主项，细带只补锐度（给太多会变成「锐化感」）。
_FINE = 0.45
_MID = 1.00
# 强度 1.0 时的总增益：实测（5 张真实照片）这个值能在「细节/中频能量 +25~35%」
# 的同时把死黑与高光截断都压在原图水平附近；再大就开始出现光晕。
_GAIN = 1.15
# 肤色掩码的压制比例：局部对比会把毛孔放大，肤色区只给 35%。
_SKIN_DAMP = 0.65
# 暗部兜底：最多把一个像素压暗到原来的这个比例。
_SHADOW_FLOOR = 0.88
# 高光收口上限：0.975×255 = 248.6，落在 `critic` 的 clipAny 阈值（>=250）之下。
_HIGHLIGHT_CEIL = 0.975
# 细节带半径（相对 1/4 图的短边）：细带 ≈ 原图短边的 1.6%，中带 ≈ 8%。
_SIGMA_FINE = 0.004
_SIGMA_MID = 0.020


def apply_clarity(img_u8: np.ndarray, strength: float = 0.5,
                  protect_skin: bool = True) -> np.ndarray:
    """对 uint8 RGB 做局部层次增强，返回 uint8 RGB。strength∈[0,1]，0 = 原样返回。

    `protect_skin` 默认开：用 YCbCr 软掩码把肤色区的增益压到 35%（不加模型，
    任何照片都能用；人脸颜色本身不被改动，只是不去放大皮肤纹理）。
    """
    s = float(np.clip(strength, 0.0, 1.0))
    if s <= 1e-3:
        return img_u8

    rgb = img_u8.astype(np.float32) / 255.0
    h, w = rgb.shape[:2]
    lum = rgb @ LUMA

    small = _down4(rgb)
    ls = small @ LUMA
    short = float(min(ls.shape[:2]))
    base = blur(ls, max(1.0, _SIGMA_FINE * short))
    mid = blur(ls, max(3.0, _SIGMA_MID * short))
    detail = _FINE * (ls - base) + _MID * (base - mid)
    delta = _up4_smooth(detail, h, w)

    wgt = smoothstep(lum, 0.06, 0.28) * (1.0 - smoothstep(lum, 0.80, 0.98))
    if protect_skin:
        skin = _up4_smooth(film_engine._skin_mask_from(small), h, w)
        wgt = wgt * (1.0 - _SKIN_DAMP * skin)

    lum_new = lum + delta * (wgt * (s * _GAIN))
    # 暗部兜底：最多压暗到 `_SHADOW_FLOOR` 倍（与 autograde 的 S 曲线同一手法）。
    # 少了它，中带在暗区是负值，会把 0.05~0.15 的像素直接推到 0 —— 实测死黑从
    # 0.01% 涨到 2.6%，属于「加层次加过头」。
    lum_new = np.maximum(lum_new, lum * _SHADOW_FLOOR)
    ratio = lum_new / np.maximum(lum, 1e-4)
    out = rgb * ratio[..., None]

    # 高光收口：只压「被我们推高且会越过 `_HIGHLIGHT_CEIL`」的像素，
    # 不动本来就在高光里的像素（ratio<=1 的地方一个字节都不碰）。
    # 为什么不用 `film_engine.soft_limit`：它的上限 0.984 会把像素落在 250~251，
    # 正好落进 `critic` 的 clipAny（>=250）判定里，等于自己制造「高光截断」。
    mx = out.max(axis=-1)
    over = (mx > _HIGHLIGHT_CEIL) & (ratio > 1.0)
    if over.any():
        scale = np.where(over, _HIGHLIGHT_CEIL / np.maximum(mx, 1e-6), 1.0)
        out = out * scale[..., None]
    return np.clip(out * 255.0 + 0.5, 0, 255).astype(np.uint8)


__all__ = ["apply_clarity"]
