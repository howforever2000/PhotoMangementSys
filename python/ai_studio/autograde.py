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
    },
    "vivid": {
        "name": "鲜明",
        "contrast": 0.85,
        "saturation": 1.18,
        "vibrance": 0.32,
        "warmth": 0.02,
        "wb": 0.70,
    },
    "warm": {
        "name": "暖调",
        "contrast": 0.60,
        "saturation": 1.08,
        "vibrance": 0.20,
        "warmth": 0.06,
        "wb": 0.55,
    },
    "cool": {
        "name": "冷调",
        "contrast": 0.60,
        "saturation": 1.05,
        "vibrance": 0.18,
        "warmth": -0.06,
        "wb": 0.60,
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

    black, white = _levels(lum, small)

    # 中间调 gamma：目标从常数 0.46 改为「合理曝光带 [0.40, 0.50]」——
    # 均亮已在带内的图 gamma=1（不动亮度）；欠曝图向上修、过曝图向下修，
    # gamma 区间同步收紧到 [0.85, 1.30]（原 [0.75, 1.35] 的 0.75 端正是
    # 把正常图拉亮 20% 的那档）。
    mean_lum = float(np.clip(lum.mean(), 0.02, 0.98))
    target = float(np.clip(mean_lum, 0.40, 0.50))
    gamma = float(np.clip(np.log(target) / np.log(max(mean_lum, 1e-4)), 0.85, 1.30))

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

    # S 曲线的不动点：取**影调之后**的亮度中位数（拉伸 + gamma 之后的位置），
    # 这样「加对比」不会顺带改变整体明暗 —— pivot 两侧对称地拉开。
    span = max(white - black, 1e-4)
    median = float(np.percentile(lum, 50.0))
    pivot = float(np.clip((median - black) / span, 0.02, 0.98) ** gamma)
    contrast = 1.0 + float(cfg.get("contrast", 0.0)) * _CONTRAST_GAIN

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


def eval_colors(stats: GradeStats, rgb: np.ndarray) -> np.ndarray:
    """逐色映射：0~1 的 RGB 进，0~1 的 RGB 出。**不得引入任何空间运算**。

    顺序固定为：白平衡 → 黑白场拉伸 → 中间调 → 对比度 S 曲线 → 色温 → 饱和度
    → 自然饱和度 → 高光肩部。先做白平衡再做影调，是因为灰世界增益是线性乘法，放前面才不会被
    后面的曲线把它补偿掉。

    饱和度与自然饱和度这两步在 **LCh** 里做（固定色相角与明度、只缩放彩度 C），
    见 `_saturate_lch` / `_vibrance_lch`；其余五步维持原样。

    中间步骤一律 `np.clip()` 收口，**只在最后压一次肩部**：
    肩部是有损压缩，叠加 N 次等于把 knee 逐级降低（实测每步都压会让 P99 掉 30 级）。
    """
    x = np.clip(rgb, 0.0, 1.0).astype(np.float32)

    # 1) 白平衡。增益 >1 会直接把单通道推过 1.0，此处**必须用肩部而非硬裁剪**：
    #    硬裁剪在此丢掉的层次，后面的肩部再压也救不回来（实测 DSC01493 残留 1%）。
    x = x * np.array([stats.gain_r, stats.gain_g, stats.gain_b], dtype=np.float32)
    x = _shoulder(x) if max(stats.gain_r, stats.gain_g, stats.gain_b) > 1.005 else np.clip(x, 0.0, 1.0)

    # 2) 黑白场拉伸
    span = max(stats.white - stats.black, 1e-4)
    x = np.clip((x - stats.black) / span, 0.0, 1.0)

    # 3) 中间调 gamma。gamma<1 是提亮，会等比推高所有通道，必须用肩部收口，
    #    否则暗部提亮的同时把高光整体推出边界（DSC01755 gamma=1.22 残留 0.78%）。
    if abs(stats.gamma - 1.0) > 1e-3:
        x = np.power(x, stats.gamma)
        x = _shoulder(x) if stats.gamma < 0.999 else np.clip(x, 0.0, 1.0)

    # 3.5) 对比度 S 曲线 —— 层次感的来源（此前整条管线缺这一环）。
    #    在**亮度**上算、再按比例回乘到三个通道：色相与饱和度不被对比度带偏
    #    （直接对三通道各做一次 S 曲线会让高饱和色的色相漂移）。
    if abs(stats.contrast - 1.0) > 1e-3:
        lum = _luma(x)
        lum_new = _contrast_curve(lum, stats.pivot, stats.contrast)
        x = x * (lum_new / np.maximum(lum, 1e-4))[..., None]
        # 对比度会把高光推过 1.0，必须用肩部收口而不是硬裁剪。
        x = _shoulder(x) if stats.contrast > 1.0 else np.clip(x, 0.0, 1.0)

    # 3.6) 「光晕」的高光点亮：按当前亮度的 smoothstep 权重把高光侧再推亮一档
    #     （glow=0 整段不执行 → 旧行为逐字节不变）。只能逐色算，所以能进 LUT。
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

    # 5) 饱和度：在 LCh 里固定色相角与明度、只缩放彩度 C。
    #    为什么不用 RGB 线性缩放：通道硬裁会同时改变明度与色相（见 _saturate_lch 注释）。
    if abs(stats.saturation - 1.0) > 1e-3:
        x = _saturate_lch(x, stats.saturation)

    # 6) 自然饱和度：只提「还不够艳」的颜色，本来就艳的少动（同样只动 C，带色域回收）
    if stats.vibrance > 1e-3:
        x = _vibrance_lch(x, stats.vibrance)

    # 7) 收口：只要链路里发生过「会推高单通道」的动作就压肩部。
    #    三个来源：黑白场拉伸（1/span）、白平衡增益、色温偏移。
    #    已曝光正确且无偏色的图（拉伸=1、gain=1、warmth=0）跳过，不无故压暗高光。
    stretch = 1.0 / span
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
          lut_size: int = 33, glow: float = 0.0,
          ) -> tuple[np.ndarray, GradeStats, tuple[np.ndarray, int]]:
    """一步到位：分析 → 建 LUT → 套用。返回 (成片, 统计, LUT)。

    暴露 LUT 是为了让调用方可以导出 .cube 复用，而不必重算统计。
    独立自然饱和度微调已拆到 `vibrance_adjust` / `local_vibrance` 算子（FEAT-206），
    调色管线自身只按风格派生值走（FEAT-186 的配方级 vibrance_extra 链路已随
    内嵌滑条一并移除）。
    """
    from . import lutcube

    stats = analyze(img_u8, style=style, strength=strength, glow=glow)
    lut = build_lut(stats, size=lut_size)
    return lutcube.apply_cube(img_u8, lut, strength=1.0), stats, lut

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
