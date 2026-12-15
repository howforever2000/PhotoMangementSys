"""祛痘 / 去红印：只修「连成片」的局部偏移，不碰毛孔级的细碎纹理。

为什么需要这个模块（而不是把磨皮旋钮拧大一点）：
    磨皮的高频分离对「噪点」和「痘印」一视同仁 —— 想压掉痘印就必须把高频整体压下去，
    结果毛孔也跟着消失，出来是塑料脸。用户要的是「默认就祛痘、同时留毛孔」，
    只有把两类内容**分开判别**才可能同时成立。

判别依据：尺度 + 极性
    - 痘印/红印是 5~20px 级的斑块：它在半径 0.6·radius 的低通里仍然保有可观的偏移量；
    - 毛孔、噪点是 1~2px 级的细碎起伏：在同一个低通里被平均掉了。
    所以本模块先算「原始残差」，再对残差做一次**斑点尺度低通**，只用低通结果当判据
    （`coh_L` / `coh_a`）。高频细节在低通里趋近 0 → 通过量≈0 → 原样保留。

为什么是 Lab 而不是 RGB：
    红印的本质是 a* 偏高，暗斑是 L* 偏低，亮斑/白头是 L* 偏高 —— 在 Lab 里三者
    都是**加性的局部偏移**，可以直接用阈值归一化成一个 0~1 的通过量。
    在 RGB 里「红」和「暗」会纠缠在同一个通道变化上，没法分开收。

为什么往**局部均值**回归而不是往固定色值拉：
    局部均值带着皮肤本身的明暗层次（颧骨高光、下颌阴影）。回归局部均值 =
    「把斑块拉回它周围的皮肤」，低频结构天然保留，也不会把整片皮肤压成一个平色块。

为什么最后还要用掩码羽化贴回：
    与 `skinretouch.paste_region` 同一条纪律 —— 掩码边界上的混合若不过渡，
    脸与头发/嘴唇的交界会留一圈硬边。羽化后的 alpha 再乘回掩码，
    保证掩码外严格 0（掩码外像素逐字节不变是硬约束）。
"""
from __future__ import annotations

import numpy as np

from . import colortransfer

# 默认通过量：0.65 是「肉眼明显祛痘但不留修图痕迹」的档位
# （1.0 会把斑块的局部色差一次性抹平，边界能看出被擦过的痕迹）
DEFAULT_AMOUNT = 0.65

# 判据阈值（Lab 单位）：a* 超过局部均值多少算红印 / L* 低于多少算暗斑 / 高于多少算白头。
# 红印的阈值最低（人眼对皮肤上的红点最敏感，少量偏红就该收）；
# 亮斑阈值最高（高光、油光都是正向 L* 偏移，不能当痘点压掉）。
RED_THRESH = 3.0
DARK_THRESH = 4.5
BRIGHT_THRESH = 7.0

# 斑点尺度 / 羽化尺度：都挂钩主半径，保证「斑」和「羽化」的比例在任何脸宽下一致
_COHERENCE_SCALE = 0.6
_FEATHER_SCALE = 0.5
# 红印多收 10%：a* 的可见性比同量级的 L* 更弱，靠幅度补回来，避免红点收不干净
_RED_GAIN = 1.1
# 用 3 遍盒式模糊近似高斯（中心极限），与 facewarp._box_blur 同口径
_BOX_PASSES = 3

__all__ = [
    "DEFAULT_AMOUNT",
    "RED_THRESH",
    "DARK_THRESH",
    "BRIGHT_THRESH",
    "blemish_radius_for_face",
    "blur_f",
    "retouch_blemishes",
]


def blemish_radius_for_face(face_width_px: float) -> float:
    """按人脸宽度推算祛痘半径（像素），夹在 6~28px。

    为什么挂脸宽：痘印是 5~20px 级的斑点，它的物理尺度跟着脸走而不是跟着图幅走。
    同一张脸在 6000px 原图与 1024px 缩略图上脸宽差 6 倍，斑点尺度也跟着差 6 倍；
    若按图幅取半径，缩略图上会把整片皮肤当成一个大斑块处理。
    比例取 0.06（≈ 脸宽的 1/17），落在「一块痘印占满判据窗口」的量级上。
    """
    return float(np.clip(float(face_width_px) * 0.06, 6.0, 28.0))


def blur_f(arr: np.ndarray, radius: float) -> np.ndarray:
    """float32 图的近似高斯模糊（积分图盒式模糊 × 3 遍）。

    为什么不用 PIL 的 GaussianBlur：它对 float 图不支持，而本模块全程在 float32 的
    Lab 残差上工作（残差有正负，转 uint8 会被截断）。积分图写法只用 cumsum，
    numpy 原生且比逐像素卷积快一个量级，精度对「判据尺度」的要求绰绰有余。
    公开导出：`skinretouch` 复用它算高频细节（同一套模糊口径才能比较）。
    """
    out = np.asarray(arr, dtype=np.float32)
    if radius is None or float(radius) <= 0.0:
        return out.astype(np.float32, copy=True)

    r = max(1, int(round(float(radius))))
    k = 2 * r + 1
    pad_width = [(r, r), (r, r)] + [(0, 0)] * max(0, out.ndim - 2)

    for _ in range(_BOX_PASSES):
        # 边缘复制填充（mode="edge"）：避免零填充在画面边界制造假的暗边残差，
        # 那会被误判成「一片暗斑」
        pad = np.pad(out, pad_width, mode="edge")
        c = np.cumsum(pad, axis=0)
        c = np.concatenate([np.zeros((1,) + c.shape[1:], dtype=c.dtype), c], axis=0)
        a2 = (c[k:] - c[:-k]) / k
        c = np.cumsum(a2, axis=1)
        c = np.concatenate([np.zeros((c.shape[0], 1) + c.shape[2:], dtype=c.dtype), c], axis=1)
        out = (c[:, k:] - c[:, :-k]) / k
    return out.astype(np.float32, copy=False)


def _clamp_amount(amount) -> float:
    """把任意来源的通过量夹回 [0,1]；非法值回落默认档（不抛异常）。"""
    if amount is None:
        return DEFAULT_AMOUNT
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return DEFAULT_AMOUNT
    if not np.isfinite(v):
        return DEFAULT_AMOUNT
    return float(min(1.0, max(0.0, v)))


def retouch_blemishes(
    rgb_u8: np.ndarray,
    mask: np.ndarray,
    amount: float = DEFAULT_AMOUNT,
    radius: float = 0.0,
) -> np.ndarray:
    """在 `mask`（0~1，[H,W]）内祛痘/去红印，返回新的 uint8 RGB。

    amount：通过量 0~1，0 表示完全不处理（逐字节原样返回）
    radius：斑点尺度的主半径（像素）；0 表示按图幅自动（短边 2%，下限 3px）。
        调用方若知道脸宽，应传 `blemish_radius_for_face()` 的结果。

    整个函数只做一件事：判出「连成片的局部偏移」并把它们拉回局部均值。
    """
    src = np.asarray(rgb_u8, dtype=np.uint8)
    amt = _clamp_amount(amount)
    m = np.clip(np.asarray(mask, dtype=np.float32), 0.0, 1.0)
    if amt <= 0.0 or m.size == 0 or float(m.max()) <= 0.0:
        return src.copy()

    h, w = src.shape[:2]
    r = float(radius) if radius and float(radius) > 0.0 else max(3.0, min(h, w) * 0.02)
    r = max(1.0, r)
    coh_r = max(1.0, r * _COHERENCE_SCALE)
    feather_r = max(1.0, r * _FEATHER_SCALE)

    # GPU 通路（8 趟 3×盒模糊 + Lab 往返，ROI 大时是磨皮链的大头）；
    # 不可用/太小时返回 None → 走下面的原 CPU 实现（逐字节不变）。
    from .gpu import skin_apply

    gpu_out = skin_apply.retouch_blemishes_u8(src, m, amt, r)
    if gpu_out is not None:
        return gpu_out

    lab = colortransfer.rgb_to_lab(src).astype(np.float32)
    light, a_ch, b_ch = lab[..., 0], lab[..., 1], lab[..., 2]

    # 局部均值（低频）。校正就是「往它回归」，因此低频明暗层次天然保留
    l_loc = blur_f(light, r)
    a_loc = blur_f(a_ch, r)
    b_loc = blur_f(b_ch, r)

    # 原始残差 → 再做一次斑点尺度低通。这一步是「保毛孔」的核心：
    # 只有连成片（≥0.6·r）的偏移还留在这份低通里，1~2px 的毛孔/噪点被平均掉
    coh_l = blur_f(light - l_loc, coh_r)
    coh_a = blur_f(a_ch - a_loc, coh_r)

    red = np.clip(coh_a / RED_THRESH, 0.0, 1.0)          # 偏红 → 红印
    dark = np.clip(-coh_l / DARK_THRESH, 0.0, 1.0)       # 偏暗 → 痘印/暗斑
    bright = np.clip(coh_l / BRIGHT_THRESH, 0.0, 1.0)    # 偏亮 → 白头/油光点
    score = np.clip(np.maximum.reduce([red, dark, bright]), 0.0, 1.0)
    # smoothstep：让通过量在阈值附近连续过渡，避免「刚过阈值就整块补掉」的硬跳变
    alpha = score * score * (3.0 - 2.0 * score)

    # 掩码 + 羽化：斑点边缘必须软，否则修完能看到一圈硬印
    alpha = alpha * m
    alpha = blur_f(alpha, feather_r) * m      # 乘回掩码：羽化不得越出掩码（边界外严格 0）
    alpha = alpha * amt

    l2 = light + (l_loc - light) * alpha
    a2 = a_ch + (a_loc - a_ch) * alpha * _RED_GAIN
    b2 = b_ch + (b_loc - b_ch) * alpha

    fixed = colortransfer.lab_to_rgb(np.stack([l2, a2, b2], axis=-1))

    # 贴回用掩码羽化后的权重（同 skinretouch 的贴回纪律，避免硬接缝）
    edge = (blur_f(m, feather_r) * m)[..., None]
    out = src.astype(np.float32) * (1.0 - edge) + fixed.astype(np.float32) * edge
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)
