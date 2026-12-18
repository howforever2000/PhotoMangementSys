"""人像肤色保真（FEAT-208）：以原图皮肤色度为锚，抵消调色/滤镜偏色，再叠加白黄·嫩红偏置。

分层职责（与 `skinretouch` 同一纪律：本模块只做「给定掩码与锚点 → 怎么改像素」）：
  - **全部是纯函数**：不检测人脸、不读盘；皮肤掩码与锚点由调用方提供
    （`ops_local.skin_tone_image` / `workflows/local_beauty.py`），因此可离线单测；
  - 色度操作在 CIELAB 极坐标 (C, h) 里做，与 `autograde._saturate_lch` /
    `_vibrance_lch` 同一体系（`.dsh/knowledge/local-enhance.md` §25）；
  - 所有校正都是**逐像素增量**，不是全脸统一赋值：全脸统一转到同一色相角会把
    鼻尖/耳朵/颊部的自然色相差抹平（h_sd 压到 ~0），脸变成色卡 —— 「不自然」的
    技术来源。实测逐像素增量可把 h_sd 从 13.64° 保到 13.59°。

三条实测换来的设计定案（2026-11-21，12 张真实人像）：
  1. **锚点 = 原图皮肤中位色度 + 有界偏移**，不是固定「白黄」值。素材一半是室内
     暖光人像（原图 h≈23~36°，本就偏红），固定 58° 会把这类照片整个改写成另一种
     肤色 —— 违反「接近原图肤色」，也不自然。
  2. **彩度校正用加性平移（C + dc）而不是比例缩放（C × ratio）**：平移完整保留
     彩度离散度 C_sd；比例缩放会把面部彩度层次整体压扁（实测 7.12 → 4.70）。
     且平移形式天然幂等：校正到位后 dc → 0，二次应用不再漂移。
  3. **明度提亮必须带高光保护**：硬提 +2 无收口实测引入 40009px 通道截断；
     权重随 L 升高线性衰减，L ≥ L_SAFE 的高光（额头油光/鼻尖反光）完全不动
     （local-enhance §9：提亮会洗掉面部立体感）。
  4. **明度双向（白皙↔黝黑，交互简化 2026-11-26）**：brighten 扩为 -4~+4，
     0=中性（滑条中点）。<0 压暗必须带**暗部保护**（与高光保护镜像）：
     L ≤ L_DARK_SAFE 的深阴影/发丝完全不动，防止压成死黑。
  5. **变白是「自然白」不是干提曝光**（用户口径 2026-11-26）：单滑条契约下
     白黄/白净偏置随提亮幅度联动推导（`SkinParams.from_raw`）—— 色相往黄 3°、
     彩度往**下**收 1.6（白皙 = 白净：降红黄饱和度，不是更红）。压暗侧反向收
     白黄、轻微增饱和（晒黑暖调，不是往灰里压）。显式给 hue_shift/chroma 的
     旧契约（本地美颜档位/旧存档）不做联动、原样生效。
  6. **白皙的观感量级要单独调**（用户口径「参考美图秀秀白皙」，2026-11-27）：
     联动偏置只解决「往哪个方向白」，不解决「白到什么程度」。满幅白皙旧实测
     +4.03 L* / ΔC -1.15，偏轻且缺层次。三把旋钮都只在白皙侧生效：
     `WHITEN_GAIN`（提亮增益）、`WHITEN_SHADOW_BOOST`（中低明度补光＝透亮）、
     `WHITE_CHROMA_RATIO`（按像素彩度相对收＝白净）。为什么改算法而不是抬
     brighten 的量程：量程 4.0 是 op_catalog.json 的滑条契约，牵动前端档位与
     旧存档；「满幅多白」是手感，属于算法侧。brighten=0 仍然是逐字节恒等。

「嫩红」的实现：颊部 a* 的**加性增量**，同样朝锚点+偏置拉 —— 血色集中在苹果肌
而不是全脸泛红。颊部定位用检测框几何近似（零新增模型依赖），68 点留作后续增强；
颊部掩码必须**羽化**后再作用（硬边的矩形边界在强嫩红下会出现直线色块，实测
blush=3 时边界阶跃 3.5 个 Lab 单位）。

性别侧重（FEAT-209 / 2026-11-26 修订）：「女性更白更嫩红」中的**嫩红**与
**白度**分开了 —— `for_gender` 只决定要不要嫩红（blush），白度与白黄/白净偏置
一律照用户档位执行（旧实现把男生的白度打到 40% 并把白黄归零，实测滑条拉满只有
+1.6 L*，用户口径「白皙没效果」，FEAT-223）。两档都先做锚点还原，把滤镜带来的
偏色拉回原图；判定的发长启发式在 `hairlength`（零新增模型）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageFilter

from . import colortransfer, skinretouch

# ---------------- 常量（全部有实测依据，改动前先跑 test_skintone.py） ----------------

# 色域判定的浮点容差：与 autograde._GAMUT_EPS 同口径。sRGB 原色恰在边界上，
# Lab 往返的浮点误差有 1e-7 量级越界，不留容差会把合法像素判为越界。
_GAMUT_EPS = 1e-5
# 色域回收的二分次数：区间压到 1/256，8bit 输出足够。
_GAMUT_ITERS = 8
# 低于此彩度不做色相旋转/彩度平移：C≈0 时色相角是噪声，动了只会给灰区染色。
C_LOW = 4.0
# 明度提亮的高光保护：L ≥ L_SAFE 视为反光/油光，权重衰减到 0；L ≤ L_FULL 全量提。
# L_FULL 从 40 提到 70（FEAT-209）：旧曲线在中间调肤色（L≈59）只给 0.5 权重，标称
# 1.5 的提亮实际只有 +0.75 L*，用户反馈「不够白」。现在中间调拿满权重，只在
# 70~78 这段收口，高光保护（L≥78 逐字节不动）不变。
L_SAFE = 78.0
L_FULL = 70.0
# 压暗（brighten < 0）的暗部保护：与提亮的高光保护镜像 —— L ≤ L_DARK_SAFE 视为
# 深阴影/发丝，权重衰减到 0（压暗最怕把暗部推成死黑）；L ≥ L_DARK_FULL 全量压。
# 取值与 L_SAFE/L_FULL 关于中点 50 镜像（100-78=22、100-70=30）。
L_DARK_SAFE = 22.0
L_DARK_FULL = 30.0
# ---------------- 「提亮」（白色色阶，2026-12-20） ----------------
#
# 用户口径：「肤色加一个提亮滑条，自然可以拉高肤色区域（脸部）的白色色阶，默认为 0」。
# 与 brighten（黝黑↔白皙）分工：brighten 是全明度段的整体提亮/压暗，且 L≥L_SAFE 的
# 高光被完全保护（额头油光/鼻尖反光一个字节都不动）—— 它天然拉不高「白色色阶」。
# lift 只抬**高段的皮肤明度**：权重随 L 升高（L_LIFT_LO 以下几乎不动），带软肩收口
# 到 L_LIFT_CEIL（97）保细节、不截断，给人的观感是「白得更亮、更通透」而不是整脸发白。
# 单向 0~4（与 brighten 同量程手感），默认 0 = 不执行 → 与改动前逐字节一致。
L_LIFT_LO = 40.0      # 低于此明度的皮肤几乎不提（权重 0）
L_LIFT_HI = 95.0      # 权重升到 1 的位置（smoothstep 上端）
L_LIFT_KNEE = 86.0    # 白色色阶软肩起点
L_LIFT_CEIL = 97.0    # 软肩渐近上限：不推到 100，避免通道截断死白
LIFT_GAIN = 2.4       # 满幅（lift=4）在高段的明度增量 ≈ +9.6 L*（再经软肩收口）

# 颊部掩码羽化半径（占脸短边的比例）：嫩红必须软边，否则矩形边界露出直线色块。
CHEEK_FEATHER_RATIO = 0.045
# 皮肤掩码羽化半径（px）：与验证脚本同口径；贴回无硬边即可，不需要跟脸宽走。
FEATHER_RADIUS = 3
# 统计可信下限：掩码像素低于此值时中位数不稳，该脸跳过（宁不动不动歪）。
MIN_SKIN_PX = 800

# 参数合法区间（与 op_catalog.json 的 schema 一致；workflow 直读 opts 时在这里兜底夹取）
PARAM_RANGES = {
    "hue_shift": (-8.0, 8.0),
    "chroma": (-6.0, 6.0),
    "brighten": (-4.0, 4.0),
    "lift": (0.0, 4.0),
    "blush": (0.0, 3.0),
}

# 双向滑条（白皙↔黝黑）的联动偏置（设计定案 #5）：白皙侧 t=brighten/4 随幅度加
# 「白黄 + 白净」——色相往黄走 3°（收红），彩度**往下**收（白皙＝白净，不是更红）。
# 旧值 +1.5 是增饱和：与「更白」相反，满幅白皙反而显得更红（用户口径「白皙没效果」，
# FEAT-223 改为降饱和）；黝黑侧反向收白黄、轻微增饱和（晒黑暖调，不偏灰）。
WHITEN_HUE = 3.0
# 加性收彩度从 -1.6 加到 -2.2（2026-11-27，用户口径「对齐美图白皙」）：统一平移
# 只管「整体淡一点」，缺的是白皙的「净」；配合下面的 WHITE_CHROMA_RATIO 相对收，
# 满幅白皙实测把 C≈20 的皮肤收到 ~14.2（ΔC≈-5.8，旧实现只有 -1.15）。
WHITEN_CHROMA = -2.2
DARKEN_HUE = 2.0
DARKEN_CHROMA = 1.0
# brighten 的单侧满幅（联动推导的分母，= PARAM_RANGES brighten 上界）。
TONE_SPAN = 4.0

# ---------------- 白皙侧的「观感量级」（对齐美图秀秀白皙档，2026-11-27） ----------------
#
# 用户口径：「人脸肤色可以参考美图秀秀 白皙 的调节效果」。旧实现的满幅白皙实测只
# 有 +4.03 L* / ΔC -1.15，量级偏轻，也缺少「透亮/白净」的层次。下面三把旋钮都在
# 白皙侧（brighten>0）才生效，压暗（黝黑）侧完全不经过这些代码。
#
# 1) WHITEN_GAIN：白皙侧整体提亮增益。为什么不直接抬 brighten 的量程：
#    PARAM_RANGES/brighten 上界 4.0 是 op_catalog.json 的滑条契约，改它会牵动
#    前端档位、旧存档与脚本；「满幅白皙到底多白」属于观感量级（手感），应当留在
#    算法侧。brighten=4 → 有效 +5.2 L*（增益 1.3，实测中间调 +5.30）。
WHITEN_GAIN = 1.3
# 2) WHITEN_SHADOW_BOOST：中间调补光（「透亮」的来源）。纯线性提亮会把整张脸抬成
#    一片平白、丢掉立体感；美图的白皙在阴影/中间调上更「透」。所以对 L < L_FULL 的
#    皮肤按 (1 - L/L_FULL) 加权额外补光 —— L=0 最大、L≥L_FULL 归零，与既有高光
#    保护曲线天然衔接（L≥L_SAFE 依旧逐字节不动）。
#    取值：0.22 是「看起来合理」的初猜，但实测阴影/中间调提亮比只有 1.08，够不到
#    「阴影更透」的 1.15 验收线（中间调也在拿线性提亮，差距被摊薄了），所以抬到
#    0.55 —— 实测 L≈34 阴影 +6.29 vs L≈66 中间调 +5.33，倍率 1.18。
WHITEN_SHADOW_BOOST = 0.55
# 3) WHITE_CHROMA_RATIO：相对收彩度（不是又一层统一平移）。白皙＝白净，越红的地方
#    收得越多，脸才「白得干净」；统一平移会让本来就淡的区域（C≈C_LOW）也发灰。
#    满幅白皙（brighten=4 → t=1）收 18% 的**像素自身彩度**，与 WHITEN_CHROMA 的
#    加性偏置叠加生效。
WHITE_CHROMA_RATIO = 0.18


@dataclass(frozen=True)
class SkinParams:
    """一次肤色校正的四个配方级量。默认值即「人像」配方档（中性亮度 + 5% 红嫩）。

    hue_shift/chroma 现在由两种来源填充：单滑条契约下由 `from_raw` 按 brighten
    联动推导（自然白/晒黑暖调）；显式给键的旧契约（本地美颜档位）原样生效。
    """

    hue_shift: float = 0.0    # 色相偏移（度，>0 往黄「白黄」，<0 收黄偏红棕）
    chroma: float = 0.0       # 彩度平移（Lab C 单位，>0 更艳，<0 更白净）
    brighten: float = 0.0     # 明度（L* 单位，>0 提亮带高光保护 / <0 压暗带暗部保护；0=中性）
    blush: float = 0.15       # 颊部 a* 增量（红嫩；0.15 = 0~3 量程的 5%）
    lift: float = 0.0         # 白色色阶（0~4 单向；只升高段皮肤明度，0 = 不动）

    @classmethod
    def from_raw(cls, raw: dict | None) -> "SkinParams":
        """任意来源（配方 / 前端 options）→ 夹到合法区间。

        双契约（交互简化 2026-11-26）：
        - raw 显式含 hue_shift/chroma 键（本地美颜档位 / 旧存档配方）→ 旧四参
          契约，偏置原样夹取生效，不做联动；
        - 否则为单滑条契约：hue_shift/chroma 由 brighten 联动推导 —— 白皙侧随
          幅度加白黄并往白净收彩度（自然白，不是干提曝光，也不是更红），
          黝黑侧反向收白黄并轻微增饱和。
        """
        raw = raw if isinstance(raw, dict) else {}
        defaults = cls()

        def _one(key: str, fallback: float) -> float:
            try:
                v = float(raw.get(key, fallback))
            except (TypeError, ValueError):
                return fallback
            lo, hi = PARAM_RANGES[key]
            return max(lo, min(hi, v))

        if "hue_shift" in raw or "chroma" in raw:
            return cls(
                hue_shift=_one("hue_shift", defaults.hue_shift),
                chroma=_one("chroma", defaults.chroma),
                brighten=_one("brighten", defaults.brighten),
                blush=_one("blush", defaults.blush),
                lift=_one("lift", defaults.lift),
            )

        brighten = _one("brighten", 0.0)
        t = brighten / TONE_SPAN
        if t >= 0.0:
            hue, chroma = WHITEN_HUE * t, WHITEN_CHROMA * t
        else:
            hue, chroma = -DARKEN_HUE * abs(t), DARKEN_CHROMA * abs(t)
        return cls(
            hue_shift=hue,
            chroma=chroma,
            brighten=brighten,
            blush=_one("blush", defaults.blush),
            lift=_one("lift", defaults.lift),
        )

    def is_noop(self) -> bool:
        """四项全 0 = 该脸不做任何事（仍会做锚点统计，用于跳过判断）。"""
        return (
            abs(self.hue_shift) < 1e-3
            and abs(self.chroma) < 1e-3
            and abs(self.brighten) < 1e-3
            and abs(self.blush) < 1e-3
            and abs(self.lift) < 1e-3
        )


def for_gender(p: SkinParams, long_hair: bool) -> SkinParams:
    """这一张脸实际使用的四个量（性别侧重，FEAT-209 / 2026-11-26 修订）。

    - 长发（女性侧重）：用户档位原样生效；
    - 非长发（男性侧重）：**白度与白黄/白净偏置照用户档位执行**，只去掉嫩红（blush）。

    旧实现（FEAT-209）把提亮打折到 40%、并把白黄与彩度偏置一起归零，结果男生把
    「黝黑↔白皙」拉满也只有 +1.6 L*、且不带任何白黄 —— 用户口径「白皙调节没有效果」
    （FEAT-223）。滑条是用户显式意图，性别侧重只该决定「要不要血色」，不否决白度。

    注意「还原」不靠参数：它由锚点差算出（`correction_amounts`），所以男性档
    依然会把滤镜带偏的肤色拉回原图。
    """
    if long_hair:
        return p
    return SkinParams(
        hue_shift=p.hue_shift,
        chroma=p.chroma,
        brighten=p.brighten,
        blush=0.0,
        lift=p.lift,
    )


@dataclass(frozen=True)
class SkinAnchor:
    """一张脸在**原图**上的皮肤色度基准（Lab 中位数）。

    全部来自原图：调色/滤镜对肤色的任何污染都体现在「当前值 − 锚点」的差里，
    校正就是把这个差（加上固定偏置）抵消掉。
    """

    hue: float       # 皮肤中位色相角（度）
    chroma: float    # 皮肤中位彩度（Lab C）
    cheek_a: float   # 颊部 a* 中位（嫩红基准）


def wrap_deg(d: float) -> float:
    """色相角差 wrap 到 [-180, 180)。"""
    return (float(d) + 180.0) % 360.0 - 180.0


def cheek_region(shape: tuple[int, int]) -> np.ndarray:
    """检测框裁切图内的颊部近似区域（bool [h,w]）。

    用框内相对坐标（左右两块 × 下半段），不依赖 68 点 —— 零新增模型依赖。
    侧脸/大角度下会偏，但颊部增量本身只有 ~1 个 Lab 单位，偏一点可接受；
    更精细的解剖分区留给 68 点增强版。
    """
    h, w = shape
    yy, xx = np.mgrid[0:h, 0:w]
    fx = xx / max(w - 1, 1)
    fy = yy / max(h - 1, 1)
    return (((fx > 0.18) & (fx < 0.46)) | ((fx > 0.54) & (fx < 0.82))) & (fy > 0.42)


def _cheek_alpha(cheek_mask: np.ndarray) -> np.ndarray:
    """颊部掩码 → 羽化 alpha（半径挂脸短边，复用磨皮的同一把羽化刀）。

    统计口径仍用二值掩码（`predicted_cheek_a`），只有**作用**用羽化后的 alpha：
    边界不再是一刀切的阶跃，强嫩红也不会在脸上留下矩形色块。
    """
    h, w = cheek_mask.shape
    radius = max(2, int(round(CHEEK_FEATHER_RATIO * min(h, w))))
    return skinretouch._feather(np.clip(cheek_mask, 0.0, 1.0), radius)


def _to_lab(rgb_u8: np.ndarray) -> np.ndarray:
    return colortransfer.rgb_to_lab(np.clip(rgb_u8, 0, 255).astype(np.uint8)).astype(np.float32)


def _lab_to_linear(lab: np.ndarray) -> np.ndarray:
    """Lab → 线性 sRGB，不裁剪（超色域判定必须看裁剪前的值）。

    常量复用 `colortransfer` 同一份（autograde 已踩过「手抄矩阵漏 .T」的坑）。
    """
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    fy = (L + 16.0) / 116.0
    fx = fy + a / 500.0
    fz = fy - b / 200.0
    d = 6.0 / 29.0

    def finv(t):
        return np.where(t > d, t ** 3, 3.0 * d * d * (t - 4.0 / 29.0))

    xyz = np.stack([finv(fx), finv(fy), finv(fz)], axis=-1) * colortransfer._WHITE
    return xyz @ colortransfer._MINV.T


def _in_gamut(lab: np.ndarray) -> np.ndarray:
    lin = _lab_to_linear(lab)
    return np.all((lin >= -_GAMUT_EPS) & (lin <= 1.0 + _GAMUT_EPS), axis=-1)


def _fit_ab_scale(l_fixed: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """逐像素二分：保持 L 与 (a,b) 方向，求能把颜色收回 sRGB 的最大幅度 ∈ [0,1]。

    为什么不用 `autograde._chroma_headroom`：那是「固定 h 缩放 C」的场景，这里
    校正后的 (a,b) 方向逐像素不同（颊部还叠了 a* 增量），统一按向量幅度二分。

    性能：绝大多数像素根本不越界。先整查一次，只对越界像素的**子集**做 8 轮
    二分 —— 全量跑的实测代价是肤色步从 ~200ms 涨到 ~400ms（脸大时更高）。
    """
    ok = _in_gamut(np.stack([l_fixed, a, b], axis=-1))
    if bool(ok.all()):
        return np.ones_like(a)
    s = np.ones_like(a)
    idx = np.nonzero(~ok)
    lo = np.zeros(int(idx[0].size))
    hi = np.ones(int(idx[0].size))
    lf = l_fixed[idx]
    af = a[idx]
    bf = b[idx]
    for _ in range(_GAMUT_ITERS):
        mid = (lo + hi) * 0.5
        cand = np.stack([lf, af * mid, bf * mid], axis=-1)
        good = _in_gamut(cand)
        lo = np.where(good, mid, lo)
        hi = np.where(good, hi, mid)
    s[idx] = lo
    return s


def _erode(mask: np.ndarray, radius: int) -> np.ndarray:
    """把掩码向内腐蚀 radius 像素（羽化带不参与统计）。

    为什么：贴回时羽化带内的像素是「原值与校正值」的混合，若把它们算进统计，
    下一轮的 dh/平移量会被混合值稀释（实测残差 ~1.8°）；腐蚀后统计集合只含
    完全校正的内部像素，目标精确命中、幂等成立。
    """
    img = Image.fromarray((np.clip(mask, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8), "L")
    img = img.filter(ImageFilter.MinFilter(2 * radius + 1))
    return np.asarray(img, dtype=np.float32) / 255.0


def region_stats(
    lab: np.ndarray, skin_mask: np.ndarray, cheek_mask: np.ndarray | None = None
) -> dict[str, float] | None:
    """一张脸的皮肤色度统计（L 分位过滤后的**向量均值**口径）。样本不足返回 None。

    为什么必须是向量均值而不是中位数：校正把每个像素的 (a,b) 向量**旋转同一
    角度**再全脸统一平移 —— 只有均值满足「旋转/平移下线性」，目标才能精确命中，
    二次应用才真正幂等。中位数口径下 atan2(中位 a, 中位 b) 对旋转非线性，
    实测残差达 1.6~2.2°。
    离群值防护不靠中位数，改用两层过滤：彩度过低（C < C_LOW）的灰区不参与；
    明度取 8%~92% 分位带（滤高光/阴影，L 在旋转/平移下不变 → 集合稳定）。
    """
    m = skin_mask > 0
    if int(m.sum()) < MIN_SKIN_PX:
        return None
    a = lab[..., 1]
    b = lab[..., 2]
    L = lab[..., 0]
    conf = m & (np.hypot(a, b) >= C_LOW)
    if int(conf.sum()) < MIN_SKIN_PX // 2:
        conf = m                      # 全灰图退化：退回硬掩码集合
    inner = conf & (_erode(skin_mask, FEATHER_RADIUS) > 0.5)
    if int(inner.sum()) < MIN_SKIN_PX // 3:
        inner = conf                  # 小脸退化：不腐蚀
    # 明度分位带：滤掉高光（额头油光）与深阴影，它们的色度不代表皮肤本色。
    # L 在旋转/平移下不变 → 集合在两轮应用间稳定，线性关系不破坏。
    lo, hi = np.percentile(L[inner], (8.0, 92.0))
    core = inner & (L >= lo) & (L <= hi)
    if int(core.sum()) < MIN_SKIN_PX // 3:
        core = inner
    mean_a = float(np.mean(a[core]))
    mean_b = float(np.mean(b[core]))
    out = {
        "mean_a": mean_a,
        "mean_b": mean_b,
        "hue": float(np.degrees(np.arctan2(mean_b, mean_a))),
        "chroma": float(np.hypot(mean_a, mean_b)),
    }
    cheek_a = mean_a
    cheek_core = core & (cheek_mask > 0) if cheek_mask is not None else None
    if cheek_core is not None and int(cheek_core.sum()) >= max(MIN_SKIN_PX // 4, 200):
        cheek_a = float(np.median(a[cheek_core]))
    out["cheek_a"] = cheek_a
    out["core"] = core          # 供 correct_region 预测颊部校正后值（含 ndarray，仅内部使用）
    return out


def anchor_from_pixels(
    rgb_u8: np.ndarray, skin_mask: np.ndarray, cheek_mask: np.ndarray | None = None
) -> SkinAnchor | None:
    """从原图像素算锚点。掩码由调用方提供（BiSeNet 解析结果）。"""
    stats = region_stats(_to_lab(rgb_u8), skin_mask, cheek_mask)
    if stats is None:
        return None
    return SkinAnchor(hue=stats["hue"], chroma=stats["chroma"], cheek_a=stats["cheek_a"])


def correction_amounts(
    anchor: SkinAnchor, cur: dict[str, float], p: SkinParams
) -> tuple[float, float, float]:
    """整体色度校正量：(色相旋转 dh、色度向量平移 dax/day)。

    语义：先逐像素旋转把滤镜造成的色相偏移抵消，再全脸统一平移色度向量到
    「锚点 + 偏置」。旋转下均值线性、平移下均值线性 → 目标精确命中，二次
    应用时 dh/dax/day 全部归零，天然幂等。

    颊部增量 da 不在这里算：它与旋转/平移统计耦合（旋转本身就会改变颊部
    a* 的中位数，若按「旋转前统计」算 da 会把旋转副作用误判成红润变化，
    实测产生 −2.4 的伪校正把向量拽偏 ~2°）。da 改由 `predicted_cheek_a`
    在「旋转+平移后」的预测值上计算，彻底解耦。
    """
    t_h = anchor.hue + p.hue_shift
    t_c = max(anchor.chroma + p.chroma, 0.0)
    dh = wrap_deg(t_h - cur["hue"])
    rad = np.radians(dh)
    rot_a = cur["mean_a"] * np.cos(rad) - cur["mean_b"] * np.sin(rad)
    rot_b = cur["mean_a"] * np.sin(rad) + cur["mean_b"] * np.cos(rad)
    dax = t_c * np.cos(np.radians(t_h)) - rot_a
    day = t_c * np.sin(np.radians(t_h)) - rot_b
    return float(dh), float(dax), float(day)


def predicted_cheek_a(
    lab: np.ndarray, core_mask: np.ndarray, cheek_mask: np.ndarray,
    dh: float, dax: float,
) -> float | None:
    """预测「旋转 + 平移后」的颊部 a* 中位数（不真跑一遍校正）。

    嫩红基准的当前值必须取自校正**之后**的色度 —— 否则旋转副作用会混进来。
    样本不足返回 None（该脸不做颊部校正，宁缺勿歪）。
    """
    m = core_mask & (cheek_mask > 0)
    if int(m.sum()) < max(MIN_SKIN_PX // 4, 200):
        return None
    a = lab[..., 1]
    b = lab[..., 2]
    C = np.hypot(a, b)
    h2 = np.degrees(np.arctan2(b, a)) + np.where(C >= C_LOW, dh, 0.0)
    a2 = C * np.cos(np.radians(h2)) + np.where(C >= C_LOW, dax, 0.0)
    return float(np.median(a2[m]))


def correct_region(
    rgb_u8: np.ndarray,
    skin_mask: np.ndarray,
    cheek_mask: np.ndarray,
    anchor: SkinAnchor | None,
    p: SkinParams,
) -> np.ndarray:
    """对一张脸的 ROI 应用肤色校正，返回新的 uint8 RGB。

    `anchor` 缺省（拿不到原图）时从当前像素自估锚点 —— 还原项退化为 0，
    只剩白黄·嫩红偏置（单步「本地美颜」场景就是这条路径）。
    """
    roi = rgb_u8.astype(np.float32)
    lab = _to_lab(rgb_u8)
    m = skin_mask > 0
    if not m.any():
        return rgb_u8

    # GPU 通路：Lab 旋转/平移/颊部增量/明度曲线/色域二分收收/贴回（ROI 上 CPU 约 570ms）；
    # 统计与标量仍在 CPU（region_stats）。不可用/失败返回 None → 走下面的原 CPU 实现。
    from .gpu import skintone_apply

    gpu_out = skintone_apply.correct_region_u8(rgb_u8, skin_mask, cheek_mask, anchor, p)
    if gpu_out is not None:
        return gpu_out

    cur = region_stats(lab, skin_mask, cheek_mask)
    if cur is None:
        return rgb_u8
    if anchor is None:
        anchor = SkinAnchor(hue=cur["hue"], chroma=cur["chroma"], cheek_a=cur["cheek_a"])

    dh, dax, day = correction_amounts(anchor, cur, p)
    da = 0.0
    if p.blush > 1e-3 or anchor.cheek_a != cur["cheek_a"]:
        pred = predicted_cheek_a(lab, cur["core"], cheek_mask, dh, dax)
        if pred is not None:
            da = (anchor.cheek_a + p.blush) - pred
    # 参数全 0 ≠ 跳过：还原项（dh/向量平移/da）仍会执行 —— 那是本算子的存在意义；
    # 「完全不跑」由调用方用 SkinParams.is_noop() 判断后直接不进来。
    if (
        abs(dh) < 1e-3 and abs(dax) < 1e-3 and abs(day) < 1e-3
        and abs(da) < 1e-3 and abs(p.brighten) < 1e-3 and abs(p.lift) < 1e-3
    ):
        return rgb_u8

    L = lab[..., 0]
    a = lab[..., 1]
    b = lab[..., 2]
    C = np.hypot(a, b)
    confident = C >= C_LOW
    # 白皙侧幅度（0~1）。baked 成标量：下面的补光/相对收只认「白皙」这一侧，
    # 压暗侧（brighten<0）t_w 恒为 0，行为与改动前逐字节一致。
    t_w = max(0.0, p.brighten / TONE_SPAN)

    # 1) 色相：逐像素增量旋转（C 低的像素不转，那是灰区/噪声）
    h2 = np.degrees(np.arctan2(b, a)) + np.where(confident, dh, 0.0)
    hr = np.radians(h2)
    # 2) 色度向量：逐像素旋转后的 (a,b) 上叠加全脸统一平移（灰区不动）
    rot_a = C * np.cos(hr)
    rot_b = C * np.sin(hr)
    # 2b) 白皙侧再叠一层**相对收**：C_reduce = t * WHITE_CHROMA_RATIO * C_pix。
    #     为什么相对：白皙＝白净，越红的像素收得越多，脸才白得干净；统一平移会让
    #     本来就淡的区域也发灰。只缩「旋转后的像素色度」，不缩加性平移 —— 缩了等于
    #     把上面定好的目标色度打折，目标就不再精确命中。
    #     灰区（C < C_LOW）不参与，保持「灰区不被染色」的纪律。
    if t_w > 1e-3:
        keep = np.where(confident, 1.0 - t_w * WHITE_CHROMA_RATIO, 1.0)
        rot_a = rot_a * keep
        rot_b = rot_b * keep
    a2 = rot_a + np.where(confident, dax, 0.0)
    b2 = rot_b + np.where(confident, day, 0.0)
    # 3) 颊部嫩红：a* 加性增量（为负 = 滤镜把颊部推太红，往回拉）。
    #    掩码必须羽化：颊部区域是框内矩形，硬边在强嫩红下会露出直线色块。
    if abs(da) > 1e-3:
        alpha_c = _cheek_alpha(cheek_mask)
        a2 = a2 + da * alpha_c
    # 4) 明度：一次性提亮/压暗（唯一不幂等的量，属「手感」范畴）。
    #    >0 提亮带高光保护（L ≥ L_SAFE 不动）；<0 压暗带暗部保护（L ≤ L_DARK_SAFE
    #    的深阴影/发丝不动，防止压成死黑）；两条权重曲线关于中点 50 互为镜像。
    if p.brighten > 1e-3:
        w = np.clip((L_SAFE - L) / max(L_SAFE - L_FULL, 1.0), 0.0, 1.0)
        # 「透亮」：中低明度再补一点光，做成轻微 S 形而不是线性抬整脸。
        # shadow_w 下界 clip 到 0 —— L > L_FULL 时这一项必须是 0，否则会**压暗**
        # 中间偏上的皮肤，把高光保护弄成反向作用。
        shadow_w = np.clip(1.0 - L / L_FULL, 0.0, 1.0)
        boost = p.brighten * t_w * WHITEN_SHADOW_BOOST * shadow_w
        L2 = np.clip(L + p.brighten * WHITEN_GAIN * w + boost, 0.0, 100.0)
    elif p.brighten < -1e-3:
        w = np.clip((L - L_DARK_SAFE) / max(L_DARK_FULL - L_DARK_SAFE, 1.0), 0.0, 1.0)
        L2 = np.clip(L + p.brighten * w, 0.0, 100.0)
    else:
        L2 = L
    # 4b) 白色色阶（lift）：只提高段的皮肤明度，权重随 L 升高（smoothstep），
    #     软肩收口到 L_LIFT_CEIL —— 提亮但不把最亮的皮肤推成死白（L≥L_SAFE 的
    #     高光保护属于 brighten，lift 是用户显式要拉白场，按自己的软肩收口）。
    if p.lift > 1e-3:
        t_l = np.clip((L2 - L_LIFT_LO) / max(L_LIFT_HI - L_LIFT_LO, 1.0), 0.0, 1.0)
        wl = t_l * t_l * (3.0 - 2.0 * t_l)
        added = L2 + p.lift * LIFT_GAIN * wl
        span_l = max(L_LIFT_CEIL - L_LIFT_KNEE, 1.0)
        L2 = np.where(
            added > L_LIFT_KNEE,
            L_LIFT_KNEE + span_l * (1.0 - np.exp(-(added - L_LIFT_KNEE) / span_l)),
            added,
        )
        L2 = np.clip(L2, 0.0, 100.0)

    # 5) 色域回收：逐像素沿 (a2,b2) 方向收回 sRGB
    s = _fit_ab_scale(L2, a2, b2)
    new_lab = np.stack([L2, a2 * s, b2 * s], axis=-1)
    new_rgb = colortransfer.lab_to_rgb(new_lab).astype(np.float32)

    # 6) 羽化贴回（复用磨皮的同一把羽化刀，皮肤/头发交界不出硬边）
    alpha = skinretouch._feather(skin_mask, FEATHER_RADIUS)
    alpha = (alpha * m)[..., None]
    out = roi * (1.0 - alpha) + new_rgb * alpha
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)


__all__ = [
    "PARAM_RANGES",
    "SkinAnchor",
    "SkinParams",
    "for_gender",
    "MIN_SKIN_PX",
    "C_LOW",
    "L_SAFE",
    "L_FULL",
    "L_DARK_SAFE",
    "L_DARK_FULL",
    "L_LIFT_LO",
    "L_LIFT_HI",
    "L_LIFT_KNEE",
    "L_LIFT_CEIL",
    "LIFT_GAIN",
    "WHITEN_HUE",
    "WHITEN_CHROMA",
    "WHITEN_GAIN",
    "WHITEN_SHADOW_BOOST",
    "WHITE_CHROMA_RATIO",
    "DARKEN_HUE",
    "DARKEN_CHROMA",
    "TONE_SPAN",
    "wrap_deg",
    "cheek_region",
    "region_stats",
    "anchor_from_pixels",
    "correction_amounts",
    "predicted_cheek_a",
    "correct_region",
]
