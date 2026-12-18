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

# ---------------- 自适应强度（自动调色入口用）----------------
#
# 「强度按本图统计自适应」的统计量是 `midband_ratio`（中频层次相对量），参考值取
# 26 张手机实拍（12MP，含夜景 / 逆光 / 高调）比值的**中位数**（实测 p25≈0.063、
# p50≈0.10、p75≈0.137、p90≈0.17）：比值落在中位数上的图，强度按用户给的值原样执行。
#   factor = sqrt(_AUTO_REF / ratio)，再夹到 [_AUTO_CUT, _AUTO_BOOST]：
#   比值减半 → ×1.41（封顶 1.35）；比值翻倍 → ×0.71（托底 0.65）。
# 用平方根而不是线性：线性会把「比值差一倍」直接变成 2 倍强度，跨图观感差太大。
_AUTO_REF = 0.10
_AUTO_BOOST = 1.35
_AUTO_CUT = 0.65
# 归一化分母的下限：欠曝图按「参考中灰 0.35」而不是它自己的平均亮度。
# 为什么必须有这个下限：只除以平均亮度时，暗而平的图（中频绝对量很小）会因为
# 分母小而被判成「已经很硬」—— 实测 26 张里有 8 张平均亮度 < 0.35，其中
# mmexport1795966833153（均亮 0.19、层次跨度只有 0.34）比值 0.118 高于中位数，
# 会被少给层次，方向正好相反。0.35 取在调色管线「合理曝光带 [0.40, 0.50]」下限之下。
_AUTO_LUM_FLOOR = 0.35


def _detail_band(ls: np.ndarray) -> np.ndarray:
    """1/4 图亮度上的细节带：细带 `L - blur(σ_f)` 与中带 `blur(σ_f) - blur(σ_m)` 的加权和。

    `apply_clarity` 与 `midband_ratio` 共用这同一个定义 —— 「按本图统计自适应」的
    统计量必须就是被增强的那条带，否则统计与效果脱节（改权重/半径时两处一起变）。
    """
    short = float(min(ls.shape[:2]))
    base = blur(ls, max(1.0, _SIGMA_FINE * short))
    mid = blur(ls, max(3.0, _SIGMA_MID * short))
    return _FINE * (ls - base) + _MID * (base - mid)


def apply_clarity(img_u8: np.ndarray, strength: float = 0.5,
                  protect_skin: bool = True) -> np.ndarray:
    """对 uint8 RGB 做局部层次增强，返回 uint8 RGB。strength∈[0,1]，0 = 原样返回。

    `protect_skin` 默认开：用 YCbCr 软掩码把肤色区的增益压到 35%（不加模型，
    任何照片都能用；人脸颜色本身不被改动，只是不去放大皮肤纹理）。
    """
    s = float(np.clip(strength, 0.0, 1.0))
    if s <= 1e-3:
        return img_u8

    # GPU 通路：全分辨率两趟（下采样 / 合成）在 GPU，细节带与肤色掩码在 1/4 图
    # （CPU 小图段）。不可用/失败返回 None → 走下面的原 numpy 实现。
    if getattr(img_u8, "ndim", 0) == 3 and img_u8.shape[2] >= 3:
        from .gpu import clarity_apply

        gpu_out = clarity_apply.apply_clarity_u8(img_u8, s, protect_skin)
        if gpu_out is not None:
            return gpu_out

    rgb = img_u8.astype(np.float32) / 255.0
    h, w = rgb.shape[:2]
    lum = rgb @ LUMA

    small = _down4(rgb)
    ls = small @ LUMA
    delta = _up4_smooth(_detail_band(ls), h, w)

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


def midband_ratio(img_u8: np.ndarray) -> float:
    """本图中频层次的相对量：细节带平均绝对值 ÷ max(平均亮度, `_AUTO_LUM_FLOOR`)。

    回答「这张图本身硬不硬」：比值小 = 中频层次少（发灰发平），值得多给层次；
    比值大 = 明暗块面已经够硬，再加容易出光晕。
    分母下限见 `_AUTO_LUM_FLOOR`：除以平均亮度是为了让这个量与曝光无关，但纯
    相对量会把欠曝的平图误判成「已经很硬」，所以暗图统一按参考中灰归一。
    在 1/4 图上算（与 `apply_clarity` 同一分辨率），单张 12MP 约几十毫秒。
    """
    # GPU 通路：下采样 + 两尺度盒模糊在 GPU（与 apply_clarity 同一套 kernel，
    # 只回读两张 1/4 图）；不可用/太小时返回 None → 走下面的原 CPU 实现。
    if getattr(img_u8, "ndim", 0) == 3 and img_u8.shape[2] >= 3:
        from .gpu import clarity_apply

        gpu_val = clarity_apply.midband_ratio_u8(img_u8)
        if gpu_val is not None:
            return float(gpu_val)
    rgb = img_u8.astype(np.float32) / 255.0
    ls = _down4(rgb) @ LUMA
    if ls.size == 0:
        return 0.0
    return float(np.abs(_detail_band(ls)).mean() / max(float(ls.mean()), _AUTO_LUM_FLOOR))


# ---------------- 滑杆→强度 的感知增益（2026-12-20） ----------------
#
# 用户口径：「光晕滑条的增幅效果不明显」。根因：滑杆 0~1 直接当 clarity 强度用，
# 默认 10% 档实得 s≈0.10（再×自适应 0.65~1.35 → 0.065~0.135）× _GAIN 1.15 =
# 局部对比增量只有 ~10%，肉眼几乎看不出。这里加一层「滑杆→强度」感知曲线：
#   strength = base ** _SLIDER_POWER（幂曲线，0→0、1→1，前半段更陡）
# 实测：10% → 0.25（约 2.5 倍）、20% → 0.38、50% → 0.66、100% → 1.0，全程单调
# 而非到 50% 就顶满（否则滑杆后半段是空的）。
# auto_grade（单步算子 + 批量工作流 + GPU 会话）统一走这里；local_clarity 算子不受影响。
_SLIDER_POWER = 0.6


def slider_strength(base: float) -> float:
    """滑杆值（0~1）→ 实际基准强度（幂曲线）。0 = 关闭（与旧版逐字节一致）。"""
    b = float(np.clip(base, 0.0, 1.0))
    if b <= 1e-3:
        return 0.0
    return float(min(1.0, b ** _SLIDER_POWER))


def auto_strength_from_ratio(base: float, ratio: float) -> float:
    """已知本图 `midband_ratio` 时算实际强度（`auto_strength` 与 GPU 会话共用）。"""
    b = float(np.clip(base, 0.0, 1.0))
    if b <= 1e-3:
        return 0.0
    factor = float(np.clip(np.sqrt(_AUTO_REF / max(ratio, 1e-6)), _AUTO_CUT, _AUTO_BOOST))
    return float(np.clip(b * factor, 0.0, 1.0))


def auto_strength(img_u8: np.ndarray, base: float) -> tuple[float, float]:
    """把基准强度按本图统计折算成实际强度，返回 `(实际强度, 本图 ratio)`。

    `base` 是用户给的基准强度（0~1，0 = 关闭）。实际强度 = base ×
    sqrt(`_AUTO_REF` / ratio)，夹在 `[base×_AUTO_CUT, base×_AUTO_BOOST]` 并收进 [0,1]。
    `base≤0` 时直接返回 `(0.0, 0.0)`：关闭路径不做任何统计，也不起任何作用。
    """
    b = float(np.clip(base, 0.0, 1.0))
    if b <= 1e-3:
        return 0.0, 0.0
    ratio = midband_ratio(img_u8)
    return auto_strength_from_ratio(base, ratio), ratio


__all__ = ["apply_clarity", "auto_strength", "midband_ratio", "slider_strength"]
