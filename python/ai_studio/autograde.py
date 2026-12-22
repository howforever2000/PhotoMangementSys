"""自适应调色：从画面统计推导出一个「色彩→色彩」映射，再固化成 3D LUT。

设计原则（为什么不用生成模型）：
    文生图/图生图会整幅重绘，破坏身份、细节与分辨率。这里走工业界通行做法 ——
    只让算法决定「怎么调」，像素由可逆的查表完成：
      1. `analyze` 只看统计量（黑/白点、灰世界白平衡、中间调、饱和度）；
      2. `eval_colors` 是一个**只依赖单个颜色**的映射函数（无空间运算）；
      3. 因为映射逐色独立，可以把它精确预计算成 3D LUT 交给 `lutcube` 查表，
         12MP 单张约 0.6s，且保分辨率、零重绘、可导出 .cube 复用。

本模块只做「统计 → 映射」这一件事；读图/写文件/进度在 workflows/auto_grade.py。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import colortransfer

# 调色风格 → 目标参数。数值是实测调出来的保守区间：宁可欠一点，不要过火。
STYLES: dict[str, dict] = {
    "natural": {
        "name": "自然",
        "contrast": 0.55,
        "saturation": 1.06,
        "vibrance": 0.18,
        "warmth": 0.0,
        "wb": 0.65,
        # 颜色层次（2026-12-21）：非主色收敛 / 互补去灰 / 高光降彩 / 暗部去杂
        "pk": 0.14,
        "cp": 0.10,
        "high_desat": 0.08,
        "shadow_clean": 0.04,
    },
    "vivid": {
        "name": "鲜明",
        "contrast": 0.85,
        "saturation": 1.18,
        "vibrance": 0.32,
        "warmth": 0.02,
        "wb": 0.70,
        "pk": 0.20,
        "cp": 0.14,
        "high_desat": 0.10,
        "shadow_clean": 0.05,
    },
    "warm": {
        "name": "暖调",
        "contrast": 0.60,
        "saturation": 1.08,
        "vibrance": 0.20,
        "warmth": 0.06,
        "wb": 0.55,
        "pk": 0.14,
        "cp": 0.10,
        "high_desat": 0.07,
        "shadow_clean": 0.04,
    },
    "cool": {
        "name": "冷调",
        "contrast": 0.60,
        "saturation": 1.05,
        "vibrance": 0.18,
        "warmth": -0.06,
        "wb": 0.60,
        "pk": 0.14,
        "cp": 0.10,
        "high_desat": 0.08,
        "shadow_clean": 0.04,
    },
}

DEFAULT_STYLE = "natural"

# 统计采样上限：统计量不需要全分辨率，12MP 全量算分位数很慢（约 1s+），
# 每边步进抽样到约 40 万像素即可稳定。
_STAT_SAMPLES = 400_000

# 拉伸倍率上限：1/span 是拉伸倍数。纯色图、灰片、雾天图的 span 极小，
# 不设限会把 6 倍以上的拉伸直接压上去 —— 暗部噪声被放大成彩色麻点，
# 亮部直接溢出成一片白。这是「自动调色过火」最常见的成因。
_MAX_STRETCH = 2.2

# 高光肩部：超过 knee 后渐近压缩到 target，不给到 1.0。
#
# 为什么需要：黑白场拉伸把白点推到 1.0，是按**亮度**算的；但单个通道
# （蓝天里的 B、云里的 R）本来就在 240 以上，同一个 1.19× 会把它推过 255。
# 实测 DSC01493 单通道截断 0.008% → 22.6%，用户感知为「提亮了但细节没了」。
#
# 为什么只在「真的拉伸过」时才压（见 eval_colors 末步）：
# 曝光已正确的图 white≥0.93 会被 _levels 保护成 1.0、完全不拉伸，
# 此时再压肩部等于无故压暗 P99（实测 230 → 200，整体发灰）。
_SHOULDER_KNEE = 0.86
# target 必须让 0.98 以下留出余量：0.98×255=249.9 会四舍五入回 250，
# 边界像素仍被判为截断（实测残留 0.78%）。0.97×255=247.4 才真正落在 250 之下。
_SHOULDER_TARGET = 0.97
# 动态范围低于此值时视为「没有可拉伸的层次」，只做极轻微校正。
_FLAT_SPAN = 0.18

# ---------------- 对比度（S 曲线）——「层次感」的唯一来源 ----------------
#
# 为什么以前没有层次感：`STYLES` 里每个风格都声明了 `contrast`，但**从来没有被读过**
# （`analyze` 只取 saturation / vibrance / warmth），整条管线因此只有「黑白场拉伸 +
# 中间调 gamma + 高光肩部」，没有任何把中间调拉开的一步。防过火做得很足，代价是
# 结果干净但发平，四个风格档看起来也几乎一样。
#
# 现在把它接回来，做成一条 **pivot 保持不变**的 S 曲线（logit 域）：
#   - f(pivot) = pivot：加对比不改变整体亮度，避免「加对比顺便变暗/变亮」；
#   - 斜率 k 在 pivot 处等于 contrast，k=1 为恒等；
#   - 暗部一侧只给 `_CONTRAST_SHADOW` 比例的对比：层次感主要来自中间调与高光的分离，
#     暗部再压就容易死黑（这正是「自然不过分」的边界）。
_CONTRAST_GAIN = 0.50      # 风格 contrast(0~1) → pivot 处斜率增量
_CONTRAST_SHADOW = 0.35    # 暗部一侧的对比只给 35%
_CONTRAST_MAX = 1.55       # 硬上限：再高就是「滤镜感」而不是层次感
# 暗部兜底：S 曲线最多把一个像素压暗到原来的这个比例。
# 两条都是单调递增函数，max() 之后仍然单调，不会破坏 LUT 的单调性。
# 实测（5 张真实照片）：没有这道兜底时「死黑像素」占比会涨到 0.285%（原 0.034%），
# 属于「加对比加过头」；加上之后涨幅收到约 0.1% 以内，而细节/中频的层次感收益基本不变。
_SHADOW_FLOOR = 0.82

# ---------------- 「光晕」的高光点亮（2026-12-20） ----------------
#
# 用户口径：「光晕滑条的增幅效果不明显，但自动调色不加光晕也会把高光部分提亮，
# 这部分融入到光晕滑条」（保留基础调色的高光提亮）。所以 `glow` 是「光晕」追在
# 调色里的点运算分量：高光侧按亮度加权额外提亮（高光越亮加得越多，中间调几乎不动），
# 跟自光晕的 clarity 局部层次用同一个生效强度 `final`。
# 为何写在 `eval_colors` 里（而不是单独的算子）：它只依赖单个颜色 → 可以照原样
# 烘进 33³ LUT，GPU 会话、.cube 导出、预览缓存全部自动获得，不用再加一条通道。
# `glow = 0`（clarity=0 或旧调用）时整段不执行 → 与改动前逐字节一致。
_GLOW_LO = 0.45       # 高光权重起点（低于此亮度不加）
_GLOW_HI = 0.95       # 权重升到 1 的位置
_GLOW_GAIN = 0.75     # glow=1 时满权重处增益 +75%（默认 10% 档 ≈ +15%）

# 白平衡修正力度：风格 `wb` × 这个系数。取 0.77 是为了让 natural(0.65) 恰好等于
# 旧版写死的 0.5 —— 自然档的既有行为一个字节都不变，只把另外三档的意图接回来。
_WB_GAIN = 0.77

# ---------------- 感知灰度层（2026-12-21）：L* 域影调 + 彩度联动 ----------------
# 旧的影调四步（黑白场 / gamma / S 曲线）都乘在 RGB 三通道上：高饱和色被推亮时
# 撞色域边界、被压暗时彩度跟着掉。现在统一在 CIELAB L*（0~100）上做，色相固定，
# 彩度按明度比做幂函数联动（指数 0.6，夹在 0.85~1.15，放大时按 headroom 回收）。
# 仍是纯逐色函数 → 照原样烘进 33³ LUT。
_L_MEAN_BAND = (0.43, 0.53)   # L*/100 的合理曝光带（≈ 旧 luma 带 [0.40, 0.50]）
_CHROMA_TONE_GAMMA = 0.6      # 彩度随明度联动指数：高光滚降时彩度自然收敛、暗部不压灰
_CHROMA_TONE_LO = 0.85
_CHROMA_TONE_HI = 1.15

# ---------------- 颜色层次：主色 / 互补（逐色可烘 LUT） ----------------
# 主色按「面积最多」取：有色像素（C≥12、L*≥12）的 36 格色相直方图，按彩度显著度加权，
# 环形平滑两遍后贪心取峰（间隔 ≥40°、最多 5 个、覆盖率 ≥4%）。无有效主色（黑白/低饱和）
# 返回空表 → 整层跳过（no-op）。
_PALETTE_BINS = 36
_PALETTE_MIN_SEP = 40.0
_PALETTE_MIN_CHROMA = 12.0
_PALETTE_MIN_L = 12.0
_PALETTE_MAX_PEAKS = 5
_PALETTE_MIN_COVERAGE = 0.04
_PALETTE_MIN_COLORED_FRAC = 0.03
_PALETTE_SIGMA_P = 28.0       # 主色保护高斯宽（度）
_PALETTE_SIGMA_C = 24.0       # 互补去灰高斯宽（度）
_PALETTE_CODOM_DEG = 35.0     # 互补色相落在另一主色 ±35° 内 → 视为双主色和谐，不压
_PALETTE_NEUTRAL_LO = 4.0     # 近中性像素（C<4）色相不稳定，不参与主色/互补调制
_PALETTE_NEUTRAL_HI = 12.0
_SKIN_HUE_CENTER = 52.0       # Lab 肤色色相带（度）：30°~70° 软保护
_SKIN_HUE_SIGMA = 20.0
_SKIN_PROTECT = 0.75          # 肤色带内主色/互补调制向 1 拉回的比例
_CHROMA_REDUCE_FLOOR = 0.72   # 非主色/互补/影调带叠加后的彩度缩减下限（防发灰）

# ---------------- 影调带：暗部 / 高光分别调节 ----------------
_SH_LO, _SH_HI = 0.18, 0.42   # 暗部权重 1→0 的 L* 过渡带（L*/100）
_HI_LO, _HI_HI = 0.58, 0.85   # 高光权重 0→1 的过渡带
_BAND_CAST_MIN = 3.0          # 带内偏色与中间调差 <3 Lab 单位视为一致，不修
_BAND_CAST_GAIN = 0.25        # 只修差异的 1/4
_BAND_CAST_CAP = 2.5          # 单带修正幅度上限（Lab 单位）

# ---------------- 人像 / 肤色蒙版（LUT 之后的空间步骤） ----------------
# 调色 LUT 是逐色的，蒙版带空间信息，不能进 LUT：protect_portrait 在查表后按蒙版
# 把肤色色相/彩度拉回原图锚点（肤色不能改变太多），并做自然偏白（小幅提亮 + 轻微
# 收彩 + 色相往黄 1.2°）。全部零模型、确定性；蒙版覆盖率过低 → 原样返回。
_PORTRAIT_FAIR_L = 1.4        # 满力度中间调 L* 提亮量（自然偏白一点）
_PORTRAIT_FAIR_CHROMA = 0.04  # 彩度相对收（白皙=白净，不是更红）
_PORTRAIT_FAIR_HUE = 1.2      # 色相往黄偏（度）
_PORTRAIT_PROTECT = 0.85      # 肤色向原图色相/彩度锚点拉回比例
_PORTRAIT_HL_FULL = 65.0      # L*≤65 提亮满权重
_PORTRAIT_HL_SAFE = 82.0      # L*≥82（额头油光/鼻尖反光）完全不动
_PORTRAIT_SH_LO = 8.0         # L*≤8 深阴影不动
_PORTRAIT_SH_HI = 25.0        # L*≥25 满权重
_PORTRAIT_MIN_COVERAGE = 0.002


@dataclass(frozen=True)
class GradeStats:
    """一次自适应调色推导出的目标参数（全部与画面尺寸无关）。"""

    black: float          # 黑场（归一化 0~1）
    white: float          # 白场
    gamma: float          # 中间调 gamma
    gain_r: float         # 白平衡增益（相对绿通道）
    gain_g: float
    gain_b: float
    saturation: float
    vibrance: float
    warmth: float
    # 以下两项是后加的，必须带默认值：既有单测/调用方按关键字构造 GradeStats，
    # 缺省即「不加对比」（contrast=1 为恒等）。
    contrast: float = 1.0   # pivot 处的斜率；1.0 = 不加对比
    pivot: float = 0.45     # S 曲线的不动点（已换算到影调之后的亮度域）
    # 「光晕」的高光点亮（0~1，缺省 0 = 不加）—— 与 clarity 局部层次同一个生效强度
    glow: float = 0.0
    # ---- 颜色层次（2026-12-21）：全部带默认值，缺省 = 整层不启用（旧构造仍恒等） ----
    palette: tuple = ()            # ((色相度, 覆盖率), ...)，空 = 无主色（黑白/低饱和）
    pk: float = 0.0                # 非主色收敛强度（0 = 关）
    cp: float = 0.0                # 互补去灰强度（0 = 关）
    high_desat: float = 0.0        # 高光彩度收敛（0 = 关）
    shadow_clean: float = 0.0      # 暗部去杂（0 = 关）
    shadow_cast: tuple = (0.0, 0.0)  # 暗部相对中间调的偏色修正 (da, db)
    high_cast: tuple = (0.0, 0.0)    # 高光相对中间调的偏色修正 (da, db)

    def as_meta(self) -> dict:
        return {
            "black": round(self.black, 4),
            "white": round(self.white, 4),
            "gamma": round(self.gamma, 4),
            "wbGain": [round(self.gain_r, 4), round(self.gain_g, 4), round(self.gain_b, 4)],
            "saturation": round(self.saturation, 4),
            "vibrance": round(self.vibrance, 4),
            "warmth": round(self.warmth, 4),
            "contrast": round(self.contrast, 4),
            "pivot": round(self.pivot, 4),
            "glow": round(self.glow, 4),
            "palette": [[round(float(h), 1), round(float(c), 4)] for h, c in (self.palette or ())],
            "pk": round(self.pk, 4),
            "cp": round(self.cp, 4),
            "highDesat": round(self.high_desat, 4),
            "shadowClean": round(self.shadow_clean, 4),
            "shadowCast": [round(float(v), 3) for v in (self.shadow_cast or (0.0, 0.0))],
            "highCast": [round(float(v), 3) for v in (self.high_cast or (0.0, 0.0))],
        }


def _luma(rgb: np.ndarray) -> np.ndarray:
    """Rec.709 亮度（输入输出都在 0~1 的浮点域）。"""
    return rgb[..., 0] * 0.2126 + rgb[..., 1] * 0.7152 + rgb[..., 2] * 0.0722


def sample_stride(h: int, w: int) -> int:
    """`_subsample` 用的步进（供 GPU 会话在驻留缓冲上抽同一批像素）。"""
    return max(1, int(np.sqrt(h * w / float(_STAT_SAMPLES))))


def _subsample(img_u8: np.ndarray) -> np.ndarray:
    """把图压到 ~40 万像素做统计：步进抽样比缩放快，且不引入插值带来的假色。"""
    h, w = img_u8.shape[:2]
    step = sample_stride(h, w)
    return img_u8[::step, ::step]


def _levels(lum: np.ndarray, rgb: np.ndarray | None = None) -> tuple[float, float]:
    """由亮度分布定出 (black, white)，并保证拉伸倍数不超过 `_MAX_STRETCH`。

    三个保命条件（实测踩出来的）：
      1. 层次本来就少（纯色、灰片、雾天、大面积白墙）→ **完全不拉伸**，返回恒等
         [0,1]。这类图没有可拉伸的直方图，硬拉只会把噪声放大成麻点、把亮部压成灰。
      2. 其余情况限制拉伸倍率：暗部噪声会被同等放大，超过 2.2× 就开始脏。
      3. 高光保护（BUG-2026-1114-001）：白点已接近 1（≥0.93）或黑点已接近 0
         （≤0.07）时该端不做拉伸 —— 已曝光正确的图里，245~250 的云层/浅色
         细节被 1.04× 的「小」拉伸推过 255，高光溢出 0.13%→3.7%（28 倍）。
         拉伸只该发生在「动态范围确实被压缩」的欠曝/过曝图上。
    `_FLAT_SPAN` 用「1%~99% 分位跨度」判定，比 min/max 抗个别像素干扰。

    BUG-2026-1117-006：白点改为**按单通道分位**取，不再只按亮度。
    为什么必须这样：亮度是 R/G/B 加权和，蓝天照里 B 通道可到 250 而亮度只有 190。
    只按亮度定白点（0.843 → 1.0，1.19×）时 B 通道被推过 255，整片天空单通道饱和
    —— 这正是「提亮了但细节没了」的机制根因。取「各通道 99.5 分位的最大值」当白点，
    等于按最亮的那个通道定上限，拉伸就不会把任一通道推出边界。
    """
    lo, hi = np.percentile(lum, [1, 99])
    span = float(hi - lo)
    if span < _FLAT_SPAN:
        return 0.0, 1.0
    black = float(np.percentile(lum, 0.5))
    white = float(np.percentile(lum, 99.5))
    if rgb is not None:
        # 单通道分位：任一通道接近白场就该停手
        ch_white = float(np.percentile(rgb.reshape(-1, 3), 99.5, axis=0).max())
        white = max(white, ch_white)
    # 高光/暗部保护：端点已贴边就不动该端，避免「小拉伸推掉贴边细节」
    if white >= 0.93:
        white = 1.0
    if black <= 0.07:
        black = 0.0
    span = max(white - black, 1e-4)
    if 1.0 / span > _MAX_STRETCH:
        # 先向外扩窗口把倍率压下来；扩到 [0,1] 边界仍不够（图本身极暗或极亮）时，
        # 剩下的交给 gamma —— 影调整体偏移适合用幂函数表达，而不是继续放大对比。
        need = (1.0 / _MAX_STRETCH) - span
        black = max(0.0, black - need * 0.5)
        white = min(1.0, white + need * 0.5)
    return black, white


def _clamp_output(stats: GradeStats) -> GradeStats:
    """把参数夹到「不会毁图」的硬边界内。

    统计驱动的参数偶有极端值（近全黑图算出的 gamma 0.75 仍可能过冲），
    这里统一收口：任何一条超界都按边界执行，保证最坏情况也只是「没效果」，
    不会出现死白/死黑/色彩溢出。
    """
    return GradeStats(
        black=float(np.clip(stats.black, 0.0, 0.45)),
        white=float(np.clip(stats.white, 0.55, 1.0)),
        gamma=float(np.clip(stats.gamma, 0.82, 1.22)),
        gain_r=float(np.clip(stats.gain_r, 0.90, 1.10)),
        gain_g=float(np.clip(stats.gain_g, 0.90, 1.10)),
        gain_b=float(np.clip(stats.gain_b, 0.90, 1.10)),
        saturation=float(np.clip(stats.saturation, 0.85, 1.30)),
        vibrance=float(np.clip(stats.vibrance, 0.0, 0.45)),
        warmth=float(np.clip(stats.warmth, -0.10, 0.10)),
        contrast=float(np.clip(stats.contrast, 1.0, _CONTRAST_MAX)),
        pivot=float(np.clip(stats.pivot, 0.12, 0.70)),
        glow=float(np.clip(stats.glow, 0.0, 1.0)),
        palette=tuple(
            (float(h) % 360.0, float(np.clip(c, 0.0, 1.0)))
            for h, c in (stats.palette or ())
        ),
        pk=float(np.clip(stats.pk, 0.0, 0.35)),
        cp=float(np.clip(stats.cp, 0.0, 0.35)),
        high_desat=float(np.clip(stats.high_desat, 0.0, 0.35)),
        shadow_clean=float(np.clip(stats.shadow_clean, 0.0, 0.35)),
        shadow_cast=(
            float(np.clip((stats.shadow_cast or (0.0, 0.0))[0], -3.0, 3.0)),
            float(np.clip((stats.shadow_cast or (0.0, 0.0))[1], -3.0, 3.0)),
        ),
        high_cast=(
            float(np.clip((stats.high_cast or (0.0, 0.0))[0], -3.0, 3.0)),
            float(np.clip((stats.high_cast or (0.0, 0.0))[1], -3.0, 3.0)),
        ),
    )


def analyze(
    img_u8: np.ndarray,
    style: str = DEFAULT_STYLE,
    strength: float = 1.0,
    glow: float = 0.0,
) -> GradeStats:
    """看图推导调色参数。strength∈[0,1] 把「推导值」向「中性值」插值。

    strength 只影响幅度，不改变映射的函数形式，所以产物仍是一个合法 LUT。

    BUG-2026-1114-001 修复：中间调目标从「盲拉 0.46」改为「向合理曝光带收敛」。
    旧逻辑把晴天人像（均亮 ~0.38，曝光本来正确）强行提亮 20%：天空/云高光溢出
    28 倍（≥250 像素 0.13%→3.7%），脸颊高光洗掉明暗立体感 —— 用户感知为
    「脸变胖 + 过曝」。曝光正确的图现在完全不动亮度。
    """
    cfg = STYLES.get(style) or STYLES[DEFAULT_STYLE]
    return _analyze_small(_subsample(img_u8), style, strength, glow=glow)


def _analyze_small(small_u8: np.ndarray, style: str = DEFAULT_STYLE,
                   strength: float = 1.0, glow: float = 0.0) -> GradeStats:
    """已抽样的 u8 小图（~40 万像素）→ GradeStats。`analyze` 与 GPU 会话共用。"""
    cfg = STYLES.get(style) or STYLES[DEFAULT_STYLE]
    small = small_u8.astype(np.float32) / 255.0
    lum = _luma(small)
    # 感知灰度层：黑白场 / gamma / S 曲线都改在 L*（0~100）上定义，先算一次浮点 Lab
    lab_s = _rgb_to_lab_f(small)
    l01 = np.clip(lab_s[..., 0] / 100.0, 0.0, 1.0)

    black, white = _levels(l01, small)

    # 中间调 gamma：目标从常数 0.46 改为「合理曝光带」—— L*/100 的 [0.43, 0.53]
    # 对应旧 luma 的 [0.40, 0.50]；均亮已在带内的图 gamma=1（不动亮度）；欠曝图
    # 向上修、过曝图向下修，区间收紧到 [0.85, 1.30]。
    mean_l = float(np.clip(l01.mean(), 0.02, 0.98))
    target = float(np.clip(mean_l, _L_MEAN_BAND[0], _L_MEAN_BAND[1]))
    gamma = float(np.clip(np.log(target) / np.log(max(mean_l, 1e-4)), 0.85, 1.30))

    # 白平衡：灰世界假设。**自适应地决定要不要动**：
    #   - 用中间调像素（亮度 8%~92% 分位之间）统计，排除死黑死白与高光溢出；
    #   - 只有「色偏方向一致且幅度足够」才修正 —— 大面积单色场景（蓝天、草地、
    #     夕阳）本身就偏离中性，硬校正会把它们拉成灰，这是自动白平衡最常见的翻车。
    lo, hi = np.percentile(lum, [8, 92])
    mid_mask = (lum >= lo) & (lum <= hi)
    if mid_mask.any():
        mid_rgb = small[mid_mask]
        means = mid_rgb.mean(axis=0) + 1e-6
        gray = float(means.mean())
        raw_gains = np.clip(gray / means, 0.82, 1.18)
        raw_gains = raw_gains / raw_gains[1]
        # 偏离中性的幅度：超过 6% 才认为是真色偏，并把超出部分等比收一半，
        # 避免「蓝天照被修成阴天灰」。
        dev = float(np.abs(raw_gains - 1.0).max())
        if dev > 0.06:
            # 修正力度由风格的 `wb` 决定（此前是写死的 0.5，`wb` 键从未被读过）。
            # `_WB_GAIN` 让 natural(0.65) 恰好等于旧值 0.5，其余风格按各自意图偏移：
            # 暖调/冷调本身要靠 warmth 表达意图，白平衡收得少一点，避免和场景色偏打架。
            gains = 1.0 + (raw_gains - 1.0) * (float(cfg.get("wb", 0.65)) * _WB_GAIN)
        else:
            gains = np.ones(3, dtype=np.float32)
    else:
        gains = np.ones(3, dtype=np.float32)

    s = float(max(0.0, min(1.0, strength)))

    def toward(derived: float, neutral: float) -> float:
        return neutral + (derived - neutral) * s

    # S 曲线的不动点：取**影调之后**的感知明度中位数（拉伸 + gamma 之后的位置），
    # 这样「加对比」不会顺带改变整体明暗 —— pivot 两侧对称地拉开。
    span = max(white - black, 1e-4)
    median = float(np.percentile(l01, 50.0))
    pivot = float(np.clip((median - black) / span, 0.02, 0.98) ** gamma)
    contrast = 1.0 + float(cfg.get("contrast", 0.0)) * _CONTRAST_GAIN

    # 颜色层次：主色（按面积取 3~5 个）+ 影调带偏色（只在带间明显不一致时修）
    # 力度 0 时全部归零/空表 → 逐色映射严格恒等（既有语义）。
    palette = _analyze_palette(lab_s) if s > 1e-6 else ()
    sh_cast, hi_cast = _analyze_bands(lab_s) if s > 1e-6 else ((0.0, 0.0), (0.0, 0.0))
    pk = float(cfg.get("pk", 0.0)) * s
    cp = float(cfg.get("cp", 0.0)) * s
    high_desat = float(cfg.get("high_desat", 0.0)) * s
    shadow_clean = float(cfg.get("shadow_clean", 0.0)) * s
    sh_cast = (sh_cast[0] * s, sh_cast[1] * s)
    hi_cast = (hi_cast[0] * s, hi_cast[1] * s)

    return _clamp_output(
        GradeStats(
            black=toward(black, 0.0),
            white=toward(white, 1.0),
            gamma=toward(gamma, 1.0),
            gain_r=toward(float(gains[0]), 1.0),
            gain_g=toward(float(gains[1]), 1.0),
            gain_b=toward(float(gains[2]), 1.0),
            saturation=toward(cfg["saturation"], 1.0),
            vibrance=cfg["vibrance"] * s,
            warmth=cfg["warmth"] * s,
            # 力度 0 时必须回到恒等（contrast=1），否则「力度 0 = 原图」这条既有语义会破。
            contrast=toward(contrast, 1.0),
            # pivot 是位置不是幅度，不随力度插值：contrast=1 时它本来就不起作用。
            pivot=pivot,
            # 高光点亮与 clarity 用同一个生效强度（0 = 不加，与旧版逐字节一致）。
            glow=float(np.clip(glow, 0.0, 1.0)),
            palette=palette,
            pk=pk,
            cp=cp,
            high_desat=high_desat,
            shadow_clean=shadow_clean,
            shadow_cast=sh_cast,
            high_cast=hi_cast,
        )
    )


def _contrast_curve(lum: np.ndarray, pivot: float, k: float) -> np.ndarray:
    """pivot 保持不变的 S 曲线（logit 域），只依赖输入亮度 → **纯逐色函数**。

    性质（都是「层次感但不改变整体明暗」所必需的）：
      - `f(pivot) = pivot`：加对比不会顺带把整张图变暗或变亮；
      - `f'(pivot) = k`：k=1 恒等，k>1 拉开中间调；
      - 两端 `f(0)=0 / f(1)=1`，全程单调；
      - 暗部一侧斜率打折（`_CONTRAST_SHADOW`）：层次感主要来自中间调与高光的分离，
        暗部再往下压就是死黑 —— 这是「自然不过分」的边界。

    为什么用 logit 而不是幂函数：幂函数版（`y^p / (y^p + (1-y)^p)`）会把 pivot 强行
    拉到 0.5，等于加对比的同时整体改亮度；logit 版在 pivot 处斜率恰为 k 且不动点不变。
    """
    if abs(k - 1.0) < 1e-3:
        return lum
    eps = 1e-4
    lc = np.clip(lum, eps, 1.0 - eps)
    u = np.log(lc / (1.0 - lc))
    u0 = float(np.log(np.clip(pivot, eps, 1.0 - eps) / (1.0 - np.clip(pivot, eps, 1.0 - eps))))
    k_hi = float(k)
    k_lo = 1.0 + (k_hi - 1.0) * _CONTRAST_SHADOW
    kk = np.where(u >= u0, k_hi, k_lo)
    v = u0 + kk * (u - u0)
    out = 1.0 / (1.0 + np.exp(-v))
    out = np.where(lum <= 0.0, 0.0, np.where(lum >= 1.0, 1.0, out))
    # 暗部兜底：最多压暗到 `_SHADOW_FLOOR` 倍（见常量注释）。
    out = np.maximum(out, lum * _SHADOW_FLOOR)
    return out.astype(np.float32)


def _shoulder(x: np.ndarray, knee: float = _SHOULDER_KNEE, target: float = _SHOULDER_TARGET) -> np.ndarray:
    """高光肩部软压缩：把 [knee,1] 区间平滑压到 [knee,target]，取代硬 clip。

    为什么必须有这一层：黑白场拉伸把白点推到 1.0 后，原图 250~255 的云层/天空
    会被整段压平——单通道到顶即该区域层次不可恢复（实测 DSC01493 从 0.008%
    涨到 22.6%，用户感知为「提亮了但细节没了」）。

    为什么用 smoothstep 而不是 gamma：肩部要「几乎线性起步、末端渐缓」，
    smoothstep 两端一阶导为 0，接缝处没有可见折线；gamma 会整体改变中间调。

    这是**纯逐色函数**（只依赖输入值），所以 LUT 仍可预计算导出。
    """
    hi = np.clip((x - knee) / max(1.0 - knee, 1e-4), 0.0, 1.0)
    eased = hi * hi * (3.0 - 2.0 * hi)
    return np.where(x > knee, knee + (target - knee) * eased, x)


# ---------------- LCh 饱和度：只动彩度 C，固定色相角 h 与明度 L ----------------
#
# 为什么不再用 RGB 线性缩放（`l + (x-l)*k`）：通道被推出 [0,1] 后硬裁，
# 裁掉的部分同时改变明度与色相。实测（10 张真实素材，只跑这两步）：
#     RGB 线性：|ΔL| 0.230，ΔL 带符号 +0.202（拉饱和顺带整体提亮），|ΔHue| 0.836°
#     LCh：     |ΔL| 0.090，ΔL 带符号 −0.054，                       |ΔHue| 0.397°
# 色卡/色轮这类饱和素材上差距更大（|ΔL| 0.256/0.371 → 0.023/0.025）。
#
# **前提条件（缺了它这个方案比原方案更差）**：Lab→sRGB 超色域时仍会被 `np.clip`
# 裁掉，色相随之被裁歪 —— 实测朴素版把 |ΔHue| 从 0.836° 推到 1.581°。
# 所以必须先逐像素二分求出「保持 h 与 L 时 C 还能放大几倍」，缩放倍数取 min(目标, 边界)。
#
# 仍是**纯逐色函数**：LCh 只依赖单个输入颜色，无空间运算，可照原样烘焙进 33³ LUT，
# 因此 `lutcube` 内容摘要缓存、`.cube` 导出、97³ 稠密表全部继续可用。

_LCH_ITERS = 6          # 二分迭代次数：区间压到 1/64，远超 8bit 输出所需
_LCH_CEIL = 4.0         # 彩度缩放搜索上界（4 倍远超任何合理饱和档位）
_C_SOFT = 42.0          # 「够艳」的 CIELAB 彩度软阈值，用于自然饱和度的权重
_GAMUT_EPS = 1e-5       # 色域判定的浮点容差：sRGB 原色恰在边界上，不留会误判越界


def _lab_to_linear(lab: np.ndarray) -> np.ndarray:
    """Lab → **线性** sRGB，不裁剪（可能 <0 或 >1）。

    不能复用 `colortransfer.lab_to_rgb`：它末尾 `clip` 成 uint8，而判断「是否越色域」
    恰恰要看裁剪**之前**的值。
    """
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    fy = (L + 16.0) / 116.0
    fx = fy + a / 500.0
    fz = fy - b / 200.0
    d = 6.0 / 29.0

    def finv(t):
        return np.where(t > d, t ** 3, 3.0 * d * d * (t - 4.0 / 29.0))

    xyz = np.stack([finv(fx), finv(fy), finv(fz)], axis=-1) * colortransfer._WHITE
    # 必须转置：项目里所有矩阵都按「行向量左乘」约定（见 `color_transfer` 的
    # `xyz @ _MINV.T`）。漏掉 `.T` 会让纯红 (255,0,0) 算出线性值 [1.13,-0.24,-0.18]
    # 而不是 [1,0,0] —— 于是所有 sRGB 原色都被判为「越色域」，headroom 被压到
    # 0.06~0.21，拉饱和时把颜色削成灰。这个错误不报错、只表现为「饱和失效」。
    return xyz @ colortransfer._MINV.T


def _chroma_headroom(lab: np.ndarray, iters: int = _LCH_ITERS) -> np.ndarray:
    """逐像素求「保持色相角 h 与明度 L 时，彩度 C 最多能放大到几倍」。

    只缩放 (a,b) 的**长度**、不改方向 → 色相角在数学上恒定。
    没有闭式解（XYZ 对 a,b 经 finv 是三次分段函数），所以向量化二分。

    容差 `_GAMUT_EPS` 不能省：sRGB 原色（纯红/纯蓝等）正好落在色域**边界**上，
    Lab 往返的浮点误差会让线性值出现 1e-7 量级的越界。不留容差时它们会被判为
    「已越界」，headroom 直接归零 —— 表现是纯色完全失去饱和度。
    """
    L = lab[..., 0:1]
    a = lab[..., 1:2]
    b = lab[..., 2:3]
    lo = np.zeros_like(a)
    hi = np.full_like(a, _LCH_CEIL)
    for _ in range(iters):
        mid = (lo + hi) * 0.5
        lin = _lab_to_linear(np.concatenate([L, a * mid, b * mid], axis=-1))
        ok = np.all((lin >= -_GAMUT_EPS) & (lin <= 1.0 + _GAMUT_EPS),
                    axis=-1, keepdims=True)
        lo = np.where(ok, mid, lo)
        hi = np.where(ok, hi, mid)
    return lo[..., 0]


def _to_lab(x: np.ndarray) -> np.ndarray:
    """float[0,1] RGB → CIELAB。

    走 uint8 是因为 `colortransfer.rgb_to_lab` 的入口就是 uint8（与参考图调色共用
    同一实现，不在这里另写一套）；实测往返恒等（10 张图 maxdiff 全为 0），无量化损失。
    """
    return colortransfer.rgb_to_lab(
        np.clip(x * 255.0 + 0.5, 0, 255).astype(np.uint8))


def _from_lab(lab: np.ndarray) -> np.ndarray:
    return colortransfer.lab_to_rgb(lab).astype(np.float32) / 255.0


# ---------------- 自然饱和度的 LUT 化 ----------------
_VIBRANCE_LUT_SIZE = 33
# 低于这个像素数走逐像素直算：33³ 建表约 50ms，小图直算更快且零误差。
_VIBRANCE_LUT_MIN_PIXELS = 250_000
# 按 amount 缓存建好的 33³ LUT：批量里每张图都用同一个 amount，不必重复建表。
_VIBRANCE_LUT_CACHE: dict[tuple[float, float], tuple[np.ndarray, int]] = {}
_VIBRANCE_LUT_CACHE_MAX = 16


def build_vibrance_lut(amount: float, size: int = _VIBRANCE_LUT_SIZE,
                      saturation: float = 0.0) -> tuple[np.ndarray, int]:
    """把 `_chroma_lch` 烘成 3D LUT，返回 (lut[n,n,n,3] 轴序 [b,g,r], n)。

    之所以能烘：饱和度/自然饱和度都只依赖**单个颜色**（按彩度给权重、只缩放 C），
    没有任何空间运算 —— 与 `eval_colors` 同一性质，所以可以照 `build_lut` 的做法预计算。
    轴序与 `lutcube` / Adobe `.cube` 一致（红变化最快 → 数组轴 [b,g,r]）。
    """
    n = int(max(9, min(65, size)))
    line = np.linspace(0.0, 1.0, n, dtype=np.float32)
    b, g, r = np.meshgrid(line, line, line, indexing="ij")
    grid = np.stack([r, g, b], axis=-1).astype(np.float32)
    return _chroma_lch(grid, float(saturation), float(amount)).astype(np.float32), n


def _chroma_lut_cached(saturation: float, amount: float) -> tuple[np.ndarray, int]:
    key = (round(float(saturation), 4), round(float(amount), 4))
    hit = _VIBRANCE_LUT_CACHE.get(key)
    if hit is not None:
        return hit
    lut = build_vibrance_lut(key[1], saturation=key[0])
    if len(_VIBRANCE_LUT_CACHE) >= _VIBRANCE_LUT_CACHE_MAX:
        _VIBRANCE_LUT_CACHE.pop(next(iter(_VIBRANCE_LUT_CACHE)))
    _VIBRANCE_LUT_CACHE[key] = lut
    return lut


def _vibrance_lut_cached(amount: float) -> tuple[np.ndarray, int]:
    return _chroma_lut_cached(0.0, amount)


def _saturate_lch(x: np.ndarray, k: float) -> np.ndarray:
    """第 5 步的 LCh 版：彩度乘 k，色相与明度保持；越界部分按 headroom 回收。

    `k < 1`（降饱和）时 headroom 必然 > 1，等价于直接乘；
    `k > 1` 时若该颜色已贴色域边界，实际倍数被压到边界值 —— 宁可少提一点，
    也不让色相被裁歪。
    """
    lab = _to_lab(x)
    eff = np.minimum(float(k), _chroma_headroom(lab))
    out = lab.copy()
    out[..., 1] *= eff
    out[..., 2] *= eff
    return _from_lab(out)


def _chroma_lch(x: np.ndarray, saturation: float, vibrance: float) -> np.ndarray:
    """`local_vibrance` 算子的两个旋钮合成一次。

    顺序固定：**先整体饱和度、再自然饱和度**。原因是自然饱和度的权重来自「当前彩度」，
    整体饱和度先把彩度改掉，之后的权重才反映用户真正看到的颜色 —— 反过来做的话，
    拉高饱和度会让淡色变成艳色，自然饱和度反而对其失效（权重归零），两个旋钮互相抵消。

    刻意**不做单趟合并**（`(1+s)·(1+v·w)` 之类）：`_chroma_headroom` 在两步之间会变，
    合并式等于把「先削后提」改成「先提后削」，贴色域边界的颜色结果不同。这里按顺序
    调两次 `_saturate_lch` / `_vibrance_lch`，语义与单步版本逐位一致。
    """
    out = x
    if abs(saturation) > 1e-6:
        out = _saturate_lch(out, 1.0 + float(saturation))
    if abs(vibrance) > 1e-6:
        out = _vibrance_lch(out, float(vibrance))
    return out


def _vibrance_lch(x: np.ndarray, amount: float) -> np.ndarray:
    """第 6 步的 LCh 版：按当前彩度 C 给权重，只缩放 C（同样带 headroom 回收）。

    旧版权重来自 `max-min` 通道差（受明度影响）；这里直接用 CIELAB 的 C，语义更直接：
    淡色 C 小 → 权重接近 1 多加；艳色 C 大 → 权重接近 0 少加。
    """
    lab = _to_lab(x)
    a, b = lab[..., 1], lab[..., 2]
    c = np.sqrt(a * a + b * b)
    weight = np.clip(1.0 - c / _C_SOFT, 0.0, 1.0)
    eff = np.minimum(1.0 + amount * weight, _chroma_headroom(lab))
    out = lab.copy()
    out[..., 1] *= eff
    out[..., 2] *= eff
    return _from_lab(out)


# Lab ↔ 线性 sRGB 的矩阵/白点**复用 `colortransfer` 的同一份常量**，
# 不在这里另抄一遍 —— 抄写极易把矩阵方向搞错（曾漏掉 `.T`，导致 sRGB 原色
# 全被判为越色域、headroom 归零、拉饱和把颜色削成灰）。`_lab_to_linear` 与之
# 唯一的不同是末尾**不裁剪**，所以本文件只定义那个函数，不定义常量。


# ---------------- 颜色层次 / 影调带 / 人像蒙版实现（2026-12-21） ----------------
# 下面除 _skin_mask / protect_portrait（LUT 之后的空间步骤）外，全部只依赖单个输入颜色，
# 因此 eval_colors 仍可原样烘成 33³ LUT。
_LAB_D = 6.0 / 29.0


def _smoothstep_np(v, lo: float, hi: float):
    """标量/数组通用 smoothstep：v≤lo → 0，v≥hi → 1，中间三次缓动。"""
    t = np.clip((np.asarray(v, dtype=np.float32) - lo) / max(hi - lo, 1e-6), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _hue_dist_deg(h, center: float):
    """环形色相角距离（度），结果 ∈ [0, 180]。"""
    d = (np.asarray(h, dtype=np.float32) - center + 180.0) % 360.0 - 180.0
    return np.abs(d)


def _rgb_to_lab_f(rgb: np.ndarray) -> np.ndarray:
    """浮点 sRGB（0~1）→ CIELAB（float32）。

    与 colortransfer.rgb_to_lab 同一套矩阵/白点/分段函数，区别是不走 uint8 量化：
    逐色映射（LUT 烘焙）与蒙版回拉都在浮点域完成，避免每一步都损失 8bit 精度。
    """
    x = np.maximum(np.asarray(rgb, dtype=np.float32), 0.0)
    lin = np.where(x <= 0.04045, x / 12.92, np.power((x + 0.055) / 1.055, 2.4))
    xyz = (lin @ colortransfer._M.T) / colortransfer._WHITE
    d3 = _LAB_D ** 3

    def f(t):
        return np.where(t > d3, np.cbrt(t), t / (3.0 * _LAB_D * _LAB_D) + 4.0 / 29.0)

    fx, fy, fz = f(xyz[..., 0]), f(xyz[..., 1]), f(xyz[..., 2])
    return np.stack([116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)],
                    axis=-1).astype(np.float32)


def _lab_to_rgb_f(lab: np.ndarray, clip_upper: bool = True) -> np.ndarray:
    """CIELAB → 浮点 sRGB。clip_upper=False 时允许 >1（上限 1.6），留给高光肩部收口。"""
    arr = np.asarray(lab, dtype=np.float32)
    L, a, b = arr[..., 0], arr[..., 1], arr[..., 2]
    fy = (L + 16.0) / 116.0
    fx = fy + a / 500.0
    fz = fy - b / 200.0

    def finv(t):
        return np.where(t > _LAB_D, t * t * t, 3.0 * _LAB_D * _LAB_D * (t - 4.0 / 29.0))

    xyz = np.stack([finv(fx), finv(fy), finv(fz)], axis=-1) * colortransfer._WHITE
    lin = np.maximum(xyz @ colortransfer._MINV.T, 0.0)
    lin = np.minimum(lin, 1.0 if clip_upper else 4.0)
    srgb = np.where(lin <= 0.0031308, lin * 12.92,
                    1.055 * np.power(np.maximum(lin, 1e-8), 1.0 / 2.4) - 0.055)
    return np.clip(srgb, 0.0, 1.0 if clip_upper else 1.6).astype(np.float32)


def _analyze_palette(lab_s: np.ndarray) -> tuple:
    """主色检测（按面积）：返回 ((色相度, 覆盖率), ...) 按覆盖率降序，空表 = 无主色。

    只看「有效有色像素」（C≥12 且 L*≥12）；色相 36 格直方图按彩度显著度加权，
    环形 1-2-1 平滑两遍后贪心取峰：峰间至少 40°、最多 5 个、覆盖率（±30° 内有色
    像素占比）至少 4%。黑白/低饱和图直接返回空表 → 整层不启用（no-op）。
    """
    L = lab_s[..., 0]
    a = lab_s[..., 1]
    b = lab_s[..., 2]
    C = np.hypot(a, b)
    total = int(L.size)
    if total <= 0:
        return ()
    colored = (C >= _PALETTE_MIN_CHROMA) & (L >= _PALETTE_MIN_L)
    n_col = int(colored.sum())
    if n_col < max(50, int(_PALETTE_MIN_COLORED_FRAC * total)):
        return ()
    hc = np.degrees(np.arctan2(b[colored], a[colored])) % 360.0
    cc = C[colored]
    w = _smoothstep_np(cc, _PALETTE_MIN_CHROMA, 30.0)
    bin_w = 360.0 / _PALETTE_BINS
    bins = np.floor(hc / bin_w).astype(np.int32) % _PALETTE_BINS
    hist = np.bincount(bins, weights=w, minlength=_PALETTE_BINS).astype(np.float64)
    if float(hist.sum()) <= 0.0:
        return ()
    for _ in range(2):
        hist = 0.25 * np.roll(hist, 1) + 0.5 * hist + 0.25 * np.roll(hist, -1)
    peaks: list[tuple[float, float]] = []
    for idx in np.argsort(hist)[::-1]:
        if hist[idx] <= 0.0 or len(peaks) >= _PALETTE_MAX_PEAKS:
            break
        hue = float((idx + 0.5) * bin_w)
        if any(float(_hue_dist_deg(hue, p[0])) < _PALETTE_MIN_SEP for p in peaks):
            continue
        cov = float((_hue_dist_deg(hc, hue) <= 30.0).mean())
        if cov < _PALETTE_MIN_COVERAGE:
            continue
        peaks.append((hue, cov))
    if not peaks:
        return ()
    peaks.sort(key=lambda p: -p[1])
    return tuple(peaks)


def _analyze_bands(lab_s: np.ndarray):
    """影调带偏色分析：返回 (shadow_cast, high_cast)，各为相对中间调的 (da, db) 修正量。

    中间调 = L*/100 ∈ [0.35, 0.65]；暗部 < 0.30；高光 > 0.70。某带均值与中间调
    差 < 3 Lab 单位视为一致不修；否则只修差异的 1/4，且单带幅度上限 2.5。
    """
    L = lab_s[..., 0]
    a = lab_s[..., 1]
    b = lab_s[..., 2]
    l01 = np.clip(L / 100.0, 0.0, 1.0)
    mid = (l01 >= 0.35) & (l01 <= 0.65)
    if not mid.any():
        return (0.0, 0.0), (0.0, 0.0)
    ma = float(a[mid].mean())
    mb = float(b[mid].mean())
    out = []
    for m in (l01 < 0.30, l01 > 0.70):
        if not m.any():
            out.append((0.0, 0.0))
            continue
        da = float(a[m].mean()) - ma
        db = float(b[m].mean()) - mb
        mag = float(np.hypot(da, db))
        if mag <= _BAND_CAST_MIN:
            out.append((0.0, 0.0))
            continue
        k = min(_BAND_CAST_GAIN, _BAND_CAST_CAP / mag)
        out.append((-da * k, -db * k))
    return out[0], out[1]


def _tone_active(stats: GradeStats) -> bool:
    """影调层是否有任何一步不是恒等（全恒等时跳过 Lab 往返，保证 strength=0 严格恒等）。"""
    return (abs(stats.black) > 1e-6 or abs(stats.white - 1.0) > 1e-6
            or abs(stats.gamma - 1.0) > 1e-3 or abs(stats.contrast - 1.0) > 1e-3)


def _tone_lab(x: np.ndarray, stats: GradeStats) -> np.ndarray:
    """感知灰度层：黑白场 / gamma / S 曲线统一在 CIELAB L* 上做，彩度按明度比联动。

    旧做法把这三步乘在 RGB 三通道上：高饱和色被推亮时撞色域边界、被压暗时彩度
    跟着掉。现在只改 L*，色相保持，彩度乘 (L_new/L_old)^0.6（夹在 0.85~1.15，
    放大时按 headroom 回收），返回浮点 RGB（可能 >1，留给高光肩部收口）。
    """
    lab = _rgb_to_lab_f(x)
    l_in = np.clip(lab[..., 0] / 100.0, 0.0, 1.0)
    span = max(stats.white - stats.black, 1e-4)
    l = np.clip((l_in - stats.black) / span, 0.0, 1.0)
    if abs(stats.gamma - 1.0) > 1e-3:
        l = np.power(l, stats.gamma)
    if abs(stats.contrast - 1.0) > 1e-3:
        l = _contrast_curve(l, stats.pivot, stats.contrast).astype(np.float32)
    ratio = l / np.maximum(l_in, 1e-3)
    mult = np.clip(np.power(np.maximum(ratio, 1e-4), _CHROMA_TONE_GAMMA),
                   _CHROMA_TONE_LO, _CHROMA_TONE_HI)
    a0 = lab[..., 1]
    b0 = lab[..., 2]
    if bool(np.any(mult > 1.0001)):
        base = np.stack([l * 100.0, a0, b0], axis=-1)
        hr = _chroma_headroom(base)
        mult = np.where(mult > 1.0001, np.minimum(mult, np.maximum(hr, 1.0)), mult)
    out_lab = np.stack([l * 100.0, a0 * mult, b0 * mult], axis=-1)
    return _lab_to_rgb_f(out_lab, clip_upper=False)


def _grade_chroma(x: np.ndarray, stats: GradeStats) -> np.ndarray:
    """颜色层次层（一次 Lab 往返完成）：饱和度/自然饱和度 + 主色互补 + 影调带。

    1. 整体饱和度 × 自然饱和度（淡色多动、艳色少动，沿用 _C_SOFT 权重）；
    2. 主色原理：非主色（按色相高斯距离）彩度 × (1 - pk)，主色本身保持；
    3. 互补色原理：主色的互补色相（±24°）彩度 × (1 - cp)；若互补色相正好是
       另一个主色（双主色和谐）则不压；
    4. 影调带：高光降彩 (1 - high_desat) / 暗部去杂 (1 - shadow_clean)；
    5. 肤色带（Lab 色相 52°±20°）把以上调制向 1 拉回 _SKIN_PROTECT；
    6. 缩减下限 _CHROMA_REDUCE_FLOOR 防发灰；放大按 headroom 回收；
    7. 带内偏色修正 (shadow_cast / high_cast) 按 L* 权重叠加。

    参数全部中性时原样返回（strength=0 严格恒等）。
    """
    sat = float(stats.saturation)
    vib = float(stats.vibrance)
    pal = tuple(stats.palette or ())
    pk = float(stats.pk) if pal else 0.0
    cp = float(stats.cp) if pal else 0.0
    hd = float(stats.high_desat)
    sc = float(stats.shadow_clean)
    sh_cast = stats.shadow_cast or (0.0, 0.0)
    hi_cast = stats.high_cast or (0.0, 0.0)
    sh_a, sh_b = float(sh_cast[0]), float(sh_cast[1])
    hi_a, hi_b = float(hi_cast[0]), float(hi_cast[1])
    neutral = (abs(sat - 1.0) < 1e-3 and vib < 1e-3
               and pk < 1e-4 and cp < 1e-4 and hd < 1e-4 and sc < 1e-4
               and abs(sh_a) < 1e-4 and abs(sh_b) < 1e-4
               and abs(hi_a) < 1e-4 and abs(hi_b) < 1e-4)
    if neutral:
        return x

    lab = _rgb_to_lab_f(x)
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    C = np.hypot(a, b)
    h = np.degrees(np.arctan2(b, a)) % 360.0
    l01 = np.clip(L / 100.0, 0.0, 1.0)

    scale = np.full_like(C, sat)
    if vib > 1e-4:
        w_v = np.clip(1.0 - C / _C_SOFT, 0.0, 1.0)
        scale = scale * (1.0 + vib * w_v)

    mod = np.ones_like(C)
    if pal and (pk > 1e-4 or cp > 1e-4):
        w_c = _smoothstep_np(C, _PALETTE_NEUTRAL_LO, _PALETTE_NEUTRAL_HI)
        if pk > 1e-4:
            prot = np.zeros_like(C)
            for hue, _cov in pal:
                g = np.exp(-0.5 * (_hue_dist_deg(h, hue) / _PALETTE_SIGMA_P) ** 2)
                prot = np.maximum(prot, g)
            mod = mod * (1.0 - pk * w_c * (1.0 - prot))
        if cp > 1e-4:
            comp = np.zeros_like(C)
            max_cov = max(float(cv) for _hh, cv in pal) or 1.0
            for idx_p, (hue, cov) in enumerate(pal):
                comp_h = (hue + 180.0) % 360.0
                codom = any(
                    j2 != idx_p and float(_hue_dist_deg(comp_h, oh)) <= _PALETTE_CODOM_DEG
                    for j2, (oh, _oc) in enumerate(pal)
                )
                if codom:
                    continue
                gate = float(cov) / max_cov
                g = np.exp(-0.5 * (_hue_dist_deg(h, comp_h) / _PALETTE_SIGMA_C) ** 2)
                comp = np.maximum(comp, gate * g)
            mod = mod * (1.0 - cp * w_c * comp)
    w_sh = 1.0 - _smoothstep_np(l01, _SH_LO, _SH_HI)
    w_hi = _smoothstep_np(l01, _HI_LO, _HI_HI)
    if hd > 1e-4:
        mod = mod * (1.0 - hd * w_hi)
    if sc > 1e-4:
        mod = mod * (1.0 - sc * w_sh)
    mod = np.maximum(mod, _CHROMA_REDUCE_FLOOR)

    skin_w = np.exp(-0.5 * (_hue_dist_deg(h, _SKIN_HUE_CENTER) / _SKIN_HUE_SIGMA) ** 2)
    mod = 1.0 - (1.0 - mod) * (1.0 - _SKIN_PROTECT * skin_w)

    scale = scale * mod
    if bool(np.any(scale > 1.0001)):
        hr = _chroma_headroom(lab)
        scale = np.where(scale > 1.0001, np.minimum(scale, np.maximum(hr, 1.0)), scale)

    a_new = a * scale
    b_new = b * scale
    if abs(sh_a) + abs(sh_b) + abs(hi_a) + abs(hi_b) > 1e-4:
        cast_w = 1.0 - 0.5 * skin_w
        a_new = a_new + (sh_a * w_sh + hi_a * w_hi) * cast_w
        b_new = b_new + (sh_b * w_sh + hi_b * w_hi) * cast_w
    out_lab = np.stack([L, a_new, b_new], axis=-1)
    return _lab_to_rgb_f(out_lab, clip_upper=True)


def _skin_mask(src_u8: np.ndarray):
    """零模型、确定性的显示域 YCbCr 肤色蒙版（0~1，羽化后）；无肤色返回 None。

    阈值参考 film_engine._skin_mask_from 并略放宽：y∈(0.22,0.90)、cr∈(0.54,0.72)、
    cb∈(0.38,0.55)，三段 smoothstep 软边；覆盖率 <0.2% 返回 None（灰片/风景不做
    无意义的空间处理）。羽化半径 clip(min(h,w)*0.002, 2, 12) 像素。
    """
    from PIL import Image, ImageFilter

    x = src_u8.astype(np.float32) / 255.0
    r, g, b = x[..., 0], x[..., 1], x[..., 2]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    cb = 0.564 * (b - y) + 0.5
    cr = 0.713 * (r - y) + 0.5

    def band(v, lo, hi, soft):
        return _smoothstep_np(v, lo, lo + soft) * (1.0 - _smoothstep_np(v, hi - soft, hi))

    m = (band(y, 0.22, 0.90, 0.06)
         * band(cr, 0.54, 0.72, 0.04)
         * band(cb, 0.38, 0.55, 0.04))
    if float((m > 0.05).mean()) < _PORTRAIT_MIN_COVERAGE:
        return None
    h, w = src_u8.shape[:2]
    radius = float(np.clip(min(h, w) * 0.002, 2.0, 12.0))
    m8 = np.clip(m * 255.0 + 0.5, 0, 255).astype(np.uint8)
    blurred = Image.fromarray(m8, mode="L").filter(ImageFilter.GaussianBlur(radius))
    return np.asarray(blurred, dtype=np.float32) / 255.0


def protect_portrait(src_u8: np.ndarray, graded_u8: np.ndarray,
                     strength: float = 1.0) -> np.ndarray:
    """人像蒙版保护（LUT 之后的空间步骤）：肤色向原图锚点回拉 + 自然偏白一点。

    - 色相/彩度：w = 0.85 * strength 把调色后的肤色拉向「原图色相 + 往黄 1.2°、
      彩度略收 4%」；源彩度 <3 的像素色相不稳定，不拉色相（只做彩度/明度）；
    - 明度：中间调小幅提亮 1.4 * strength L*（自然偏白一点），L*≥82 的油光区与
      L*≤8 的深阴影完全不动（smoothstep 权重）；
    - 只在蒙版覆盖像素（mask>0.01）上混合，其余像素逐字节保持 graded 原值；
    - 无蒙版或 strength=0 时返回原 graded_u8 对象（不拷贝、不改变调用方语义）。
    """
    s = float(max(0.0, min(1.0, float(strength or 0.0))))
    if s <= 1e-6:
        return graded_u8
    # GPU 优先：WGSL 蒙版 + 羽化 + Lab 回拉全程驻留，整图不读回；
    # 小于 160k 像素或 GPU 不可用/失败（返回 None）回退下面的 CPU 参考实现。
    h, w = src_u8.shape[:2]
    if h * w >= 160_000:
        try:
            from .gpu import portrait_apply
            gpu_out = portrait_apply.protect_portrait_u8(src_u8, graded_u8, s)
        except Exception:  # noqa: BLE001 —— GPU 通路异常不改变语义，回退 CPU
            gpu_out = None
        if gpu_out is not None:
            return gpu_out
    mask = _skin_mask(src_u8)
    if mask is None:
        return graded_u8
    active = mask > 0.01
    if not bool(active.any()):
        return graded_u8

    src_lab = _rgb_to_lab_f(src_u8[active].astype(np.float32) / 255.0)
    grd_lab = _rgb_to_lab_f(graded_u8[active].astype(np.float32) / 255.0)
    as_, bs = src_lab[..., 1], src_lab[..., 2]
    Lg, ag, bg = grd_lab[..., 0], grd_lab[..., 1], grd_lab[..., 2]
    Cs = np.hypot(as_, bs)
    Cg = np.hypot(ag, bg)
    hs = np.degrees(np.arctan2(bs, as_))
    hg = np.degrees(np.arctan2(bg, ag))

    w = _PORTRAIT_PROTECT * s
    c_target = Cs * (1.0 - _PORTRAIT_FAIR_CHROMA * s)
    c_new = Cg + (c_target - Cg) * w
    hue_w = _smoothstep_np(Cs, 3.0, 10.0)
    dh = ((hs + _PORTRAIT_FAIR_HUE * s * hue_w - hg + 180.0) % 360.0) - 180.0
    h_new = hg + dh * w * hue_w
    a_new = c_new * np.cos(np.radians(h_new))
    b_new = c_new * np.sin(np.radians(h_new))

    w_hi = 1.0 - _smoothstep_np(Lg, _PORTRAIT_HL_FULL, _PORTRAIT_HL_SAFE)
    w_sh = _smoothstep_np(Lg, _PORTRAIT_SH_LO, _PORTRAIT_SH_HI)
    L_new = np.clip(Lg + _PORTRAIT_FAIR_L * s * w_hi * w_sh, 0.0, 98.0)

    # 色域收口：高亮肤色的色相回拉/提亮可能把目标色推出 sRGB（R 通道溢出被硬裁成
    # 一片 255）。按 headroom 只收彩度、保持 L 与色相，并留 1.5% 余量避免贴边截断。
    target_lab = np.stack([L_new, a_new, b_new], axis=-1)
    hr = _chroma_headroom(target_lab)
    scale = np.where(hr < 1.0, hr * 0.985, 1.0)
    if bool(np.any(scale < 1.0)):
        a_new = a_new * scale
        b_new = b_new * scale
        target_lab = np.stack([L_new, a_new, b_new], axis=-1)
    out_rgb = _lab_to_rgb_f(target_lab, clip_upper=True)
    # 高光侧软收口：与全链路的肩部同一套数学，避免回拉后的亮肤色贴到 250+ 被硬裁。
    out_rgb = _shoulder(out_rgb)
    m = mask[active][:, None]
    grd_f = graded_u8[active].astype(np.float32)
    blended = grd_f * (1.0 - m) + out_rgb * 255.0 * m
    res = graded_u8.copy()
    res[active] = np.clip(blended + 0.5, 0, 255).astype(np.uint8)
    return res


def eval_colors(stats: GradeStats, rgb: np.ndarray) -> np.ndarray:
    """逐色映射：0~1 的 RGB 进，0~1 的 RGB 出。**不得引入任何空间运算**。

    顺序固定为：白平衡 → 感知灰度层（L* 域黑白场/中间调/S 曲线 + 彩度联动）→
    高光点亮（glow）→ 色温 → 颜色层次（饱和度/自然饱和度/主色互补/影调带）→
    高光肩部。先做白平衡再做影调，是因为灰世界增益是线性乘法，放前面才不会被
    后面的曲线把它补偿掉。

    影调三步统一在 CIELAB L* 上做（见 _tone_lab）：只改明度、色相固定、彩度按
    明度比幂函数联动 —— 旧版乘在 RGB 三通道上，高饱和色被推亮/压暗时会撞色域
    边界，彩度与色相一起漂。颜色层次见 _grade_chroma（同样只依赖单个输入颜色）。

    中间步骤一律收口，**只在最后压一次肩部**：肩部是有损压缩，叠加 N 次等于把
    knee 逐级降低（实测每步都压会让 P99 掉 30 级）。
    """
    x = np.clip(rgb, 0.0, 1.0).astype(np.float32)

    # 1) 白平衡。增益 >1 会直接把单通道推过 1.0，此处必须用肩部而非硬裁剪：
    #    硬裁剪在此丢掉的层次，后面的肩部再压也救不回来（实测 DSC01493 残留 1%）。
    x = x * np.array([stats.gain_r, stats.gain_g, stats.gain_b], dtype=np.float32)
    x = _shoulder(x) if max(stats.gain_r, stats.gain_g, stats.gain_b) > 1.005 else np.clip(x, 0.0, 1.0)

    # 2) 感知灰度层：黑白场拉伸 / 中间调 gamma / 对比度 S 曲线都在 L* 上做。
    #    影调真的改变了明度时才压肩部（拉伸/提亮/加对比会推高高光）。
    span = max(stats.white - stats.black, 1e-4)
    stretch = 1.0 / span
    if _tone_active(stats):
        x = _tone_lab(x, stats)
        if stretch > 1.02 or stats.gamma < 0.999 or stats.contrast > 1.001:
            x = _shoulder(np.maximum(x, 0.0))

    # 3) 「光晕」的高光点亮：按当前亮度的 smoothstep 权重把高光侧再推亮一档
    #    （glow=0 整段不执行 → 旧行为逐字节不变）。只能逐色算，所以能进 LUT。
    if stats.glow > 1e-3:
        lum = _luma(x)
        t_g = np.clip((lum - _GLOW_LO) / max(_GLOW_HI - _GLOW_LO, 1e-3), 0.0, 1.0)
        hw = t_g * t_g * (3.0 - 2.0 * t_g)
        gain = 1.0 + stats.glow * _GLOW_GAIN * hw
        x = _shoulder(np.clip(x * gain[..., None], 0.0, 1.0))

    # 4) 色温（暖 = 抬红压蓝；冷反之），与亮度无关的轻微通道偏移
    if abs(stats.warmth) > 1e-4:
        w = stats.warmth
        x = x * np.array([1.0 + w, 1.0, 1.0 - w], dtype=np.float32)
        x = _shoulder(x) if w > 0 else np.clip(x, 0.0, 1.0)

    # 5) 颜色层次：饱和度 + 自然饱和度 + 主色/互补调制 + 影调带降彩与偏色修正。
    #    在 Lab 里固定色相与明度、只缩放彩度 C（带 headroom 回收，避免硬裁歪色相）。
    x = _grade_chroma(x, stats)

    # 6) 收口：只要链路里发生过「会推高单通道」的动作就压肩部。
    #    三个来源：黑白场拉伸（1/span）、白平衡增益、色温偏移。
    #    已曝光正确且无偏色的图（拉伸=1、gain=1、warmth=0）跳过，不无故压暗高光。
    gain_dev = max(abs(stats.gain_r - 1.0), abs(stats.gain_g - 1.0), abs(stats.gain_b - 1.0))
    pushed = stretch > 1.02 or gain_dev > 0.02 or abs(stats.warmth) > 0.01
    if pushed:
        x = _shoulder(x)
    return x




def build_lut(stats: GradeStats, size: int = 33) -> tuple[np.ndarray, int]:
    """把逐色映射预计算成 3D LUT，返回 (lut[n,n,n,3] 轴序 [b,g,r], n)。

    轴序必须与 `lutcube` / Adobe `.cube` 一致（红变化最快 → 数组轴 [b,g,r]），
    这里沿用 `colortransfer.build_cube_text` 的构图方式，避免通道错位。
    """
    n = int(max(9, min(65, size)))
    line = np.linspace(0.0, 1.0, n, dtype=np.float32)
    b, g, r = np.meshgrid(line, line, line, indexing="ij")   # 轴序 [b,g,r]
    grid = np.stack([r, g, b], axis=-1)                      # 每格存 (r,g,b)
    out = eval_colors(stats, grid)
    return out.astype(np.float32), n


def grade(img_u8: np.ndarray, style: str = DEFAULT_STYLE, strength: float = 1.0,
          lut_size: int = 33, glow: float = 0.0, portrait: bool = True,
          ) -> tuple[np.ndarray, GradeStats, tuple[np.ndarray, int]]:
    """一步到位：分析 → 建 LUT → 套用 →（可选）人像肤色保护。返回 (成片, 统计, LUT)。

    暴露 LUT 是为了让调用方可以导出 .cube 复用，而不必重算统计。
    独立自然饱和度微调已拆到 `vibrance_adjust` / `local_vibrance` 算子（FEAT-206），
    调色管线自身只按风格派生值走（FEAT-186 的配方级 vibrance_extra 链路已随
    内嵌滑条一并移除）。

    `portrait=True`（缺省）：查表后再做一次空间步骤 `protect_portrait` —— 人像蒙版
    内的肤色向原图锚点回拉并自然偏白一点（详见该函数）。它带空间信息、写不进 LUT，
    所以导出的 .cube 只含逐色调色部分；无肤色/strength=0 时原样返回，不改变旧行为。
    """
    from . import lutcube

    stats = analyze(img_u8, style=style, strength=strength, glow=glow)
    lut = build_lut(stats, size=lut_size)
    out = lutcube.apply_cube(img_u8, lut, strength=1.0)
    if portrait and float(strength) > 1e-6:
        out = protect_portrait(img_u8, out, float(strength))
    return out, stats, lut

def vibrance_adjust(img_u8: np.ndarray, amount: float) -> np.ndarray:
    """独立自然饱和度单步（FEAT-206）：配方链里「调色之后的最后一扳手」。

    与 `eval_colors` 第 6 步完全同一套数学（`_vibrance_lch`：LCh 里只缩放彩度 C，
    淡色权重高多动、艳色权重低少动，越色域按 headroom 回收），把它从自动调色
    管线里拆出来单独可用 —— 调色/滤镜跑完后对整体色彩做一次双向微调。

    `amount` 双向：>0 提升淡色饱和（自然饱和度语义），<0 收敛，0 = 原样返回
    （不做任何数组拷贝，配方默认值下与旧版逐字节一致）。输入输出都是 uint8 RGB。

    **为什么大图走 LUT**：`_vibrance_lch` 里的 `_chroma_headroom` 要做 6 轮二分，
    每轮都是一次全图 Lab↔线性转换 —— 实测 24MP 单张 **11.6s**、37.7MP **17.2s**，
    而它其实只依赖单个颜色（无空间运算），与 `eval_colors` 同一性质，因此可以
    照 `build_lut` 的做法烘成 33³ LUT 再查表。实测（3 张真实照片）：

        24MP   11.6s → 0.93s      37.7MP  17.2s → 0.52s      24MP  11.2s → 0.35s

    误差（对同一张图与直算逐像素比较）：均值 < 0.8 级、p99.9 ≤ 3 级、最大 6~8 级，
    超过 4 级的像素占比 ≤ 0.006% —— 与调色链路既有的 LUT 量化误差同一量级
    （既有单测的口径是均值 < 2 级）。
    33³ 已经够：65³ 的最大误差没有变小，而建表从 50ms 涨到 400ms。
    """
    amt = float(amount or 0.0)
    if abs(amt) < 1e-3:
        return img_u8
    # 小图直算：33³ 建表约 50ms，小图直算更快且零误差。两条路径的差异只在
    # 上表那点量化误差内（真实照片实测），不影响「淡色多动、艳色少动」的语义。
    if img_u8.shape[0] * img_u8.shape[1] < _VIBRANCE_LUT_MIN_PIXELS:
        x = img_u8.astype(np.float32) / 255.0
        x = _vibrance_lch(x, amt)
        return np.clip(x * 255.0 + 0.5, 0, 255).astype(np.uint8)
    from . import lutcube

    return lutcube.apply_cube(img_u8, _vibrance_lut_cached(amt), strength=1.0)


def chroma_adjust(img_u8: np.ndarray, saturation: float = 0.0,
                  vibrance: float = 0.0) -> np.ndarray:
    """`local_vibrance` 算子的入口：整体饱和度 + 自然饱和度，两个旋钮都双向。

    与 `vibrance_adjust` 的关系：后者是本函数 `saturation=0` 的特例，保留它是为了
    不动既有调用与单测。两个旋钮都是 0 时**原样返回**（不做数组拷贝）。

    `saturation` 整体缩放彩度（淡色艳色一起动），`vibrance` 按当前彩度给权重
    （淡色多动、艳色少动）。顺序与理由见 `_chroma_lch`。
    """
    sat = float(saturation or 0.0)
    vib = float(vibrance or 0.0)
    if abs(sat) < 1e-3 and abs(vib) < 1e-3:
        return img_u8
    if img_u8.shape[0] * img_u8.shape[1] < _VIBRANCE_LUT_MIN_PIXELS:
        x = img_u8.astype(np.float32) / 255.0
        x = _chroma_lch(x, sat, vib)
        return np.clip(x * 255.0 + 0.5, 0, 255).astype(np.uint8)
    from . import lutcube

    return lutcube.apply_cube(img_u8, _chroma_lut_cached(sat, vib), strength=1.0)
