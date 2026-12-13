"""胶片风格注册表：内置 LUT 风格 + 参数化渲染风格（单一真相源）。

分层（与「方案_参数化自适应胶片模拟」§4 / §8 对应）：
  LUT 风格     config.LUTS 里的 7 套 .cube，**行为一个字节都不动**；
  参数化风格   本文件的 RECIPES，纯标量参数，由 film_engine 渲染。

## 新版目录（UI 只暴露这 6 套）

用户口径：「现在这套滤镜去掉，换成**自适应**风格 —— 富士 NC / CC / 柯达 Portra 400
（人像）/ 青橙色调 / 富士 Provia 基准（自然有味道）；都要用照片本身的影调、要自然、
人脸颜色不要变太多，细节留在后端不交给前端调」。
后续按剪映「日系清透胶片」7 步补第 6 套「日系清新」（jp_fresh）。

NC / CC 是**富士的两款经典胶片模拟**，不是一套：
  - CC = CLASSIC CHROME —— 低饱和（尤其红、绿）、暗部反差加强、冷静沉稳，纪实/街拍/建筑
  - NC = CLASSIC Neg.   —— 色彩更浓、影调硬朗、层次更深，复古「老派」感

所以新版 6 套**全部走参数化引擎**（没有 .cube），并且都带：
  - `skin_protect`  肤色蒙版，覆盖彩度 / 色相 / 串色 / 分色调四层；
  - `color_look`    照片越接近无色，越不硬塞颜色（场景收敛）；
  - `exp_norm`      曝光归一力度低于老口径，不替用户重新曝光。

命名口径：界面主名用**最易懂的中文**（富士自然 / 暖调人像 / 电影青橙 / 经典纪实 /
复古胶片 / 日系清新），品牌型号放在 `SUBTITLES` 里当副标题，避免用户面对缩写。

## 兼容纪律（老 id 一个都不能删）

老 id 是**已落盘的产物名**（`_胶片_velvia`）与老配方 / 老计划里写死的值：
改名会让历史产物变成「未知风格」，参数夹取会把老计划悄悄改成别的风格。
所以老风格全部留在 RECIPES / config.LUTS 里继续可执行，只是**不再进 UI 目录**
（`catalog()` 给它们打 `legacy: True`，前端不渲染）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import config

# 新版目录：UI 暴露这几套，全部参数化引擎 + 场景自适应 + 肤色保护
NEW_STYLES: tuple[str, ...] = (
    "provia_base", "portra400", "teal_orange", "cc_chrome", "nc_neg", "jp_fresh",
)

# 老版目录：继续可执行（历史产物 / 老配方 / 老计划），但不再进 UI
LEGACY_STYLES: tuple[str, ...] = (
    "provia", "velvia", "astia", "classic_chrome", "classic_neg", "eterna",
    "nostalgic_neg", "kodak_2383",
)

# 界面主名（通俗中文）+ 副标题（品牌 / 型号 / 一句话性格）
# 主名不出现任何缩写和英文型号 —— 用户只看「自然 / 人像 / 青橙 / 纪实 / 复古」就能选。
NAMES: Dict[str, str] = {
    "provia_base": "富士自然",
    "portra400": "暖调人像",
    "teal_orange": "电影青橙",
    "cc_chrome": "经典纪实",
    "nc_neg": "复古胶片",
    "jp_fresh": "日系清新",
}

SUBTITLES: Dict[str, str] = {
    "provia_base": "富士 Provia 基准 · 通透耐看",
    "portra400": "柯达 Portra 400 · 肤质柔和",
    "teal_orange": "红橙 / 绿黄 / 蓝青 · 电影感",
    "cc_chrome": "富士 CLASSIC CHROME · 低饱和、硬朗",
    "nc_neg": "富士 CLASSIC Neg. · 色彩浓、层次深",
    "jp_fresh": "日系清透胶片 · 通透空气感",
}

# 场景标签：给 UI 与「按场景推荐」用
SCENES: Dict[str, Dict[str, str]] = {
    "provia_base": {"scene": "通用基准 / 不知道选什么时", "why": "最中性的一套：轻微提亮、绿色不发艳、高光带一点暖；先定基准再谈风味"},
    "portra400": {"scene": "人像 / 自拍 / 合影", "why": "肤色最稳：低反差、暖高光、天空转灰蓝；人脸单独蒙版保护"},
    "teal_orange": {"scene": "城市 / 夜景 / 旅行 / 电影感", "why": "红偏橙、绿偏黄、蓝偏青，三色为主，其余减饱和；阴影压青、高光提暖"},
    "cc_chrome": {"scene": "扫街 / 城市 / 建筑 / 纪实", "why": "低饱和（尤其红、绿）、暗部反差加强，颜色退到后面让形状和明暗说话"},
    "nc_neg": {"scene": "街拍 / 逆光 / 复古 / 日常", "why": "色彩更浓、影调硬朗、层次更深；青绿阴影配暖中调，负片味"},
    "jp_fresh": {"scene": "日常 / 人像 / 旅行 / 日系小清新", "why": "提亮拉对比、自然饱和，蓝天偏青、草木偏青绿；阴影轻抬带冷调、高光柔化有空气感"},
    # ---- 以下为老风格，仅供兼容 ----
    "kodak_2383": {"scene": "复古 / 怀旧 / 电影氛围", "why": "青橙分离 + 抬黑，印片质感"},
    "velvia": {"scene": "山 / 海 / 森林 / 旅行", "why": "蓝绿爆发力最强（老版 .cube）"},
    "classic_chrome": {"scene": "扫街 / 城市 / 建筑 / 纪实", "why": "低饱和高反差、冷静叙事（老版 .cube）"},
    "provia": {"scene": "通用基准", "why": "中性、轻微提亮（老版 .cube）"},
    "astia": {"scene": "柔和人像 / 阴天", "why": "低对比、奶雾黑位（老版 .cube）"},
    "classic_neg": {"scene": "街拍 / 逆光", "why": "青绿阴影 + 暖中调，负片味（老版 .cube）"},
    "eterna": {"scene": "电影 / 夜景", "why": "抬黑、最寡淡（老版 .cube）"},
    "nostalgic_neg": {"scene": "怀旧 / 黄昏", "why": "全调琥珀、强光晕（老版 .cube）"},
}

# ---------------------------------------------------------------------------
# 参数化配方（字段与 film_engine / lab 的 adaptive_film 完全一致）
#
# 前 7 套 = 内置 LUT 的 faithful 复刻配方（指纹来自 lut_fingerprint.json）。
# 后 2 套 = 场景化新增（与 Velvia / Classic Chrome 重合的两套**故意不在这里重复定义**，
#           避免「同名两版」在同一 id 下打架）。
# ---------------------------------------------------------------------------
RECIPES: Dict[str, Dict[str, Any]] = {
    # =======================================================================
    # 新版 6 套（UI 目录 = NEW_STYLES）：全部参数化引擎 + 场景自适应 + 肤色保护
    #
    # 三个新键的含义（老配方都没有，因此老行为逐位不变）：
    #   skin_protect  肤色蒙版强度。覆盖彩度 / 色相 / 串色 / 分色调四层，
    #                 目标是「脸的色相与彩度基本不动」，不是「脸被减饱和」。
    #   color_look    照片越接近无色越收敛（0 = 不收敛）。防止黑白/极淡的照片
    #                 被硬塞进青橙。
    #   exp_norm      曝光归一力度（老口径 0.80）。新版取 0.35：滤镜给风味，
    #                 不替用户重新曝光 —— 实测 0.80 会把明亮日光片整体压暗 7%。
    #                 又实测 0.50 仍然太狠：明亮逆光片被压暗 15%（s_mid=0.851），
    #                 高光段连带被拉进肩部压死区，原图最亮 5% 的层次从 25.4 级
    #                 掉到 6.8 级（云、白裙、浪花糊成一片）。降到 0.35 后同样条件下
    #                 回到 19.5 级，且亮度中位数漂移仍在 ±6% 契约内（0.20 会超）。
    #
    # 色相角口径（CIELAB，h = atan2(b, a)）：
    #   红 ≈ 40 · 黄 ≈ 94 · 绿 ≈ 134 · 青 ≈ 196 · 蓝 ≈ 302 · 品红 ≈ 324 · 肤色 ≈ 20~45
    # =======================================================================
    "provia_base": {
        "name": "富士自然",
        "gamma": 2.56, "knee": 0.805, "shoulder": 0.861, "fog": 0.004,
        "crosstalk": 0.026, "ch_gamma": (1.000, 1.005, 1.015), "ch_pivot": (0.00, 0.00, 0.01),
        "sat": 1.06, "sat_hi": 0.45, "vibrance": 0.14, "s_base": 1.34,
        "chroma": [(0, 1.04), (40, 1.04), (94, 1.02), (134, 1.08), (180, 1.02),
                   (240, 0.97), (302, 0.98), (330, 1.00)],
        "hue_shift": [(20, 3), (60, 1), (94, 1), (134, 4), (180, 2), (240, -3),
                      (302, -7), (330, -2)],
        "hue_strength": 0.90,
        "shadow_tint": (-0.004, 0.003, -0.002), "high_tint": (0.006, 0.002, -0.003),
        "halation": 0.10, "grain": 0.050, "pivot": 0.16, "ev_bias": 0.04,
        "skin_protect": 0.55, "color_look": 0.30, "exp_norm": 0.35,
        # 色彩四原理（2026-12-09）：主色保留 / 互补去灰 / 明亮三段分层（dh°, 饱和倍数增量）
        "primary_keep": 0.12, "complement": 0.10,
        "tone_shading": {"shadow": (2.0, 0.03), "mid": (0.0, 0.0), "high": (-2.0, -0.04)},
    },
    "portra400": {
        "name": "暖调人像",
        # 2026-12-07 补影调：s_base 1.12→1.38、fog 0.022→0.006、shoulder 1.32→1.55。
        # 原值在 5 张真实照片上把 L 标准差从 19.89 压到 16.13（-18%）、p5-p95 从 68.53
        # 压到 54.71（-20%），比 provia_base 的 66.04 低了一大截 —— 「人像要柔」是设计意图，
        # 但 20% 的影调损失过头了，柔不等于平。hue_strength 0.70→0.95 让色相偏移读得出来。
        # s_base 定在 1.38 而不是 1.46：1.46 实测 p5-p95 65.23，已经追平青橙（65.10），
        # 丢掉「人像片比电影感更软」这层身份。1.38 刚过闸门（63.45）且仍明显更软。
        "gamma": 2.80, "knee": 0.775, "shoulder": 0.903, "fog": 0.006,
        "crosstalk": 0.034, "ch_gamma": (1.016, 1.000, 0.980), "ch_pivot": (0.02, 0.00, -0.02),
        "sat": 0.90, "sat_hi": 0.44, "vibrance": 0.22, "s_base": 1.44,
        "chroma": [(0, 1.02), (30, 1.08), (60, 1.04), (120, 0.92), (180, 0.90),
                   (240, 0.88), (300, 0.94)],
        "hue_shift": [(15, 4), (40, 2), (60, 0), (90, -2), (130, 2), (205, -4),
                      (250, -8), (290, -6), (335, 0)],
        "hue_strength": 0.95,
        "shadow_tint": (0.002, 0.005, 0.003), "high_tint": (0.026, 0.007, -0.017),
        "halation": 0.16, "grain": 0.045, "pivot": 0.16, "ev_bias": 0.06,
        "skin_protect": 0.70, "color_look": 0.40, "exp_norm": 0.35,
        # 人像：保肤/暖主色为主色，暗部微暖、亮部略收；互补轻去灰保通透
        "primary_keep": 0.22, "complement": 0.12,
        "tone_shading": {"shadow": (3.0, 0.05), "mid": (0.0, 0.02), "high": (4.0, -0.03)},
    },
    "teal_orange": {
        "name": "电影青橙",
        "gamma": 2.60, "knee": 0.790, "shoulder": 0.817, "fog": 0.008,
        "crosstalk": 0.042, "ch_gamma": (1.015, 1.000, 0.975), "ch_pivot": (0.012, 0.00, -0.012),
        "sat": 1.02, "sat_hi": 0.50, "vibrance": 0.10, "s_base": 1.44,
        # 三主色（橙 40 / 黄 94 / 青 196~240）保留并强提；绿（134）与品红（324）狠减饱和
        "chroma": [(0, 1.08), (40, 1.16), (70, 1.06), (94, 1.06), (134, 0.80),
                   (180, 0.92), (196, 1.14), (240, 1.16), (280, 0.86), (302, 0.98),
                   (324, 0.64), (350, 0.92)],
        # 红→橙（+12）、绿→黄（-30）、蓝→青（-50）；黄与青本身不动
        "hue_shift": [(0, 12), (40, 10), (70, 4), (94, 0), (134, -30), (180, -8),
                      (196, 0), (240, -22), (302, -50), (324, -10), (350, 6)],
        "hue_strength": 1.05,
        "shadow_tint": (-0.024, 0.010, 0.038), "high_tint": (0.052, 0.012, -0.032),
        "halation": 0.14, "grain": 0.050, "pivot": 0.16, "ev_bias": 0.02,
        "skin_protect": 0.74, "color_look": 0.85, "exp_norm": 0.35,
        # 青橙（强化版）：背景绿/品红压到主色之外（primary_keep 最强），互补去灰最重；暗部重加青、亮部重加暖
        "primary_keep": 0.28, "complement": 0.26,
        "tone_shading": {"shadow": (-6.0, 0.12), "mid": (0.0, 0.02), "high": (-8.0, -0.06)},
    },
    # ---- CC = 富士 CLASSIC CHROME：参数在老 classic_chrome 基础上加三个自适应键 ----
    # 低饱和（尤其红 60 / 绿 120）、暗部反差加强、整体冷静；肤色彩度靠 skin_protect 拉回，
    # 否则「脸也被一起减饱和」是这类风格最常见的翻车点。
    #
    # 2026-12-07 补色彩层次：**影调不动**（实测 L 标准差 20.04 / p5-p95 67.43 本来就是
    # 5 套里最硬的），问题在彩度比只有 0.779 —— 砍掉 22% 色彩后，眼睛读不出色彩分离，
    # 影调再硬也显得平。所以只抬 sat 0.88→0.96 与 chroma 表（240° 的 0.74 最狠，抬到 0.84），
    # 同时加大 hue_shift 幅度（原来 -15~+8 太保守），让「冷静」读成风格而不是「发灰」。
    "cc_chrome": {
        "name": "经典纪实",
        "gamma": 2.52, "knee": 0.810, "shoulder": 0.854, "fog": 0.005,
        "crosstalk": 0.036, "ch_gamma": (0.985, 1.000, 1.025), "ch_pivot": (0.00, 0.00, 0.01),
        "sat": 0.86, "sat_hi": 0.55, "vibrance": 0.16, "s_base": 1.38,
        "chroma": [(0, 1.00), (40, 1.00), (60, 0.92), (120, 0.84), (180, 0.82), (240, 0.80), (300, 0.84)],
        "hue_shift": [(15, 6), (55, -5), (90, -3), (130, 8), (205, -6), (250, -9),
                      (290, -9), (335, -4)],
        "hue_strength": 1.05,
        "shadow_tint": (-0.005, 0.001, 0.002), "high_tint": (0.004, 0.002, -0.001),
        "halation": 0.05, "grain": 0.055, "pivot": 0.16, "ev_bias": 0.03,
        "skin_protect": 0.70, "color_look": 0.35, "exp_norm": 0.35,
        # 纪实（Classic Chrome）：低饱和、近中性偏冷、硬朗反差；**不做青橙分离**（与 teal_orange 拉开）
        "primary_keep": 0.10, "complement": 0.12,
        "tone_shading": {"shadow": (0.0, 0.02), "mid": (0.0, 0.05), "high": (-2.0, -0.04)},
    },
    # ---- NC = 富士 CLASSIC Neg.：参数在老 classic_neg 基础上加三个自适应键 ----
    # 色彩更浓、影调硬朗、层次更深；绿往黄绿推 16°、红往橙推 10°，是「负片味」的来源。
    #
    # 肤色保护比 CC 更用力：老 classic_neg 的 sat=0.78 配 chroma 0.88~0.90 会把脸一起
    # 减饱和（实测脸彩度比 0.861），所以把肤色所在的 0~60° 彩度抬回 1.0 附近，
    # 再靠 skin_protect 0.80 把脸拉回原图彩度 —— 「风格减饱和」与「脸不变」不冲突。
    #
    # 2026-12-07 补影调：s_base 1.18→1.46、fog 0.026→0.006。原值把 L 标准差从 19.89 压到
    # 16.31、p5-p95 从 68.53 压到 55.32 —— 「负片要抬黑」是设计意图，但 0.026 的 fog
    # 把暗部抬成一片灰，层次直接没了。减到 0.006 保留一点抬黑，影调不再塌。
    # s_base 取 1.46 而 portra400 只取 1.38：CLASSIC Neg. 本来就比 Portra 硬，
    # 这样 5 套影调排成 portra400(63.45) < nc_neg(64.35) < 青橙(65.10) < provia(66.04) < CC(67.30)，
    # 风格差异主要靠颜色（彩度比 0.80 vs 0.88、色相偏移、分色调）而不是靠影调。
    # 风格化读不出来的根因是 ΔE 10.02（5 套最高）都花在「减饱和 + 压平」上，
    # 所以同时把 sat 0.78→0.86、chroma 表整体上移，让 130°→+16（绿推黄绿）这类
    # 色相偏移有颜色可推。
    "nc_neg": {
        "name": "复古胶片",
        "gamma": 2.80, "knee": 0.785, "shoulder": 0.903, "fog": 0.006,
        "crosstalk": 0.046, "ch_gamma": (1.025, 1.012, 0.960), "ch_pivot": (0.04, -0.01, -0.05),
        "sat": 0.86, "sat_hi": 0.40, "vibrance": 0.18, "s_base": 1.46,
        "chroma": [(0, 1.00), (60, 0.98), (120, 0.96), (180, 0.88), (240, 0.84), (300, 0.92)],
        "hue_shift": [(15, 10), (55, -4), (90, -6), (130, 16), (205, -6), (250, -7),
                      (290, -8), (335, 3)],
        "hue_strength": 1.15,
        "shadow_tint": (-0.018, 0.009, -0.006), "high_tint": (0.015, -0.002, -0.009),
        "halation": 0.15, "grain": 0.056, "pivot": 0.16, "ev_bias": 0.0,
        "skin_protect": 0.80, "color_look": 0.45, "exp_norm": 0.35,
        # 负片：暗部偏绿、亮部微暖（分层），保留黄绿交叉偏离（偏离合滤镜特点）；主色略收背景
        "primary_keep": 0.18, "complement": 0.14,
        "tone_shading": {"shadow": (-6.0, 0.06), "mid": (0.0, 0.03), "high": (3.0, -0.04)},
    },
    # =======================================================================
    # 日系清新（jp_fresh）—— 剪映「日系清透胶片」7 步的参数化复刻
    #
    # 7 步 → 引擎参数映射：
    #   ① Apple Log→709 还原：素材级预处理，普通素材跳过（引擎只吃已还原的 sRGB）。
    #   ② 曲线提亮拉通透：gamma 2.56→2.42（中间调更亮）、s_base 1.34→1.42（拉对比）、
    #      knee 抬到 0.835 保住高光，fog 0.010 留一点空气感。
    #   ③ 基础参数：vibrance 0.30（自然饱和）、sat_hi 0.52（高光不过饱和）、ev_bias +0.10 提亮。
    #   ④ HSL 局部（负值=色相角减小）：蓝 302→青 -22、青 196→绿 -14、绿 134→青 +15、
    #      黄 94→绿 +12、橙 60→红 -10；蓝/青降饱和(chroma<1)、绿/黄/橙提饱和(chroma>1)。
    #      引擎无逐色相「亮度」控制，用降饱和近似「降亮度」的观感。
    #   ⑤ 二次曲线：叠到 ②③ 的 s_base / ev_bias 上（合并成一条曲线，避免二次截断）。
    #   ⑥ 暗角：recipe["vignette"]（film_render 读取）；旋转变焦是视频转场，照片无对应，跳过。
    #   ⑦ 光影重塑 + 黑柔：shadow_tint 轻抬偏冷、high_tint 微暖、halation 0.20 做柔光过渡。
    #
    # 肤色保护 0.78：④ 的「橙→红」会把脸推红，必须靠肤色蒙版压住（否则人像翻车）。
    # =======================================================================
    "jp_fresh": {
        "name": "日系清新",
        "gamma": 2.36, "knee": 0.845, "shoulder": 0.876, "fog": 0.008,
        "crosstalk": 0.022, "ch_gamma": (0.975, 1.000, 1.045), "ch_pivot": (0.00, 0.00, 0.012),
        "sat": 0.98, "sat_hi": 0.56, "vibrance": 0.34, "s_base": 1.34,
        "chroma": [(0, 1.00), (40, 1.02), (60, 1.02), (94, 1.04), (134, 1.06),
                   (180, 0.96), (196, 0.94), (240, 0.96), (302, 0.92), (330, 0.98)],
        "hue_shift": [(20, 2), (40, -2), (60, -8), (94, 10), (134, 14), (180, -4),
                      (196, -10), (240, -8), (302, -18), (330, -4)],
        "hue_strength": 0.95,
        "shadow_tint": (-0.014, 0.006, 0.024), "high_tint": (0.000, 0.007, 0.012),
        "halation": 0.18, "grain": 0.020, "pivot": 0.16, "ev_bias": 0.14,
        "skin_protect": 0.78, "color_look": 0.60, "exp_norm": 0.35,
        # 日系（更冷更通透）：整体偏冷（红降蓝升）、提亮去灰、绿/青清透、亮部干净降彩
        "primary_keep": 0.20, "complement": 0.16,
        "tone_shading": {"shadow": (2.0, 0.02), "mid": (0.0, 0.05), "high": (-6.0, -0.07)},
        "vignette": 0.10,
    },
    # =======================================================================
    # 老版（兼容用，不再进 UI）：前 7 套是内置 LUT 的 faithful 复刻配方，
    # 后 1 套是原来的场景化新增。id 与产物名保持不变，resolve() 行为不变。
    # =======================================================================
    "provia": {
        "name": "Provia 标准",
        "gamma": 2.56, "knee": 0.805, "shoulder": 0.866, "fog": 0.004,
        "crosstalk": 0.026, "ch_gamma": (1.000, 1.005, 1.015), "ch_pivot": (0.00, 0.00, 0.01),
        "sat": 1.04, "sat_hi": 0.45, "vibrance": 0.12, "s_base": 1.30,
        "chroma": [(0, 1.04), (60, 1.04), (120, 1.10), (180, 1.00), (240, 0.96), (300, 1.00)],
        "hue_shift": [(15, 3), (55, 1), (90, 2), (130, 5), (205, -4), (250, -8), (290, -7), (335, -1)],
        "hue_strength": 0.90,
        "shadow_tint": (-0.004, 0.002, -0.003), "high_tint": (0.003, 0.001, -0.001),
        "halation": 0.08, "grain": 0.052, "pivot": 0.16, "ev_bias": 0.04,
    },
    "velvia": {
        "name": "Velvia 浓郁",
        "gamma": 2.60, "knee": 0.800, "shoulder": 0.805, "fog": 0.002,
        "crosstalk": 0.022, "ch_gamma": (1.000, 1.012, 1.035), "ch_pivot": (0.00, 0.00, 0.02),
        "sat": 1.30, "sat_hi": 0.26, "vibrance": 0.00, "s_base": 1.52,
        "chroma": [(0, 1.14), (60, 1.18), (120, 1.34), (180, 0.95), (240, 0.90), (300, 0.98)],
        "hue_shift": [(15, 9), (55, 3), (90, 4), (130, 10), (205, -8), (250, -16), (290, -14), (335, -3)],
        "hue_strength": 1.20,
        "shadow_tint": (-0.005, 0.002, -0.001), "high_tint": (0.006, 0.001, -0.002),
        "halation": 0.10, "grain": 0.062, "pivot": 0.16, "ev_bias": 0.06,
    },
    "astia": {
        "name": "Astia 柔和",
        "gamma": 2.84, "knee": 0.775, "shoulder": 0.953, "fog": 0.018,
        "crosstalk": 0.030, "ch_gamma": (1.010, 1.000, 0.996), "ch_pivot": (0.02, 0.00, 0.00),
        "sat": 0.90, "sat_hi": 0.52, "vibrance": 0.20, "s_base": 1.16,
        "chroma": [(0, 1.00), (60, 1.02), (120, 1.02), (180, 0.98), (240, 0.98), (300, 1.00)],
        "hue_shift": [(15, 3), (55, 1), (90, 2), (130, 4), (205, -5), (250, -10), (290, -10), (335, -3)],
        "hue_strength": 0.80,
        "shadow_tint": (-0.003, 0.001, -0.003), "high_tint": (0.003, 0.002, 0.002),
        "halation": 0.14, "grain": 0.042, "pivot": 0.16, "ev_bias": 0.02,
    },
    "classic_chrome": {
        "name": "Classic Chrome",
        "gamma": 2.52, "knee": 0.810, "shoulder": 0.854, "fog": 0.005,
        "crosstalk": 0.036, "ch_gamma": (0.950, 1.000, 1.060), "ch_pivot": (0.00, 0.00, 0.01),
        "sat": 0.88, "sat_hi": 0.58, "vibrance": 0.22, "s_base": 1.34,
        "chroma": [(0, 1.00), (60, 0.94), (120, 0.86), (180, 0.78), (240, 0.74), (300, 0.82)],
        "hue_shift": [(15, 8), (55, -5), (90, -2), (130, 7), (205, -7), (250, -14), (290, -15), (335, -4)],
        "hue_strength": 1.20,
        "shadow_tint": (-0.008, 0.002, 0.005), "high_tint": (0.015, 0.009, -0.009),
        "halation": 0.06, "grain": 0.055, "pivot": 0.16, "ev_bias": 0.04,
    },
    "classic_neg": {
        "name": "Classic Negative",
        "gamma": 2.80, "knee": 0.785, "shoulder": 0.903, "fog": 0.026,
        "crosstalk": 0.046, "ch_gamma": (1.025, 1.012, 0.960), "ch_pivot": (0.04, -0.01, -0.05),
        "sat": 0.78, "sat_hi": 0.40, "vibrance": 0.18, "s_base": 1.18,
        "chroma": [(0, 0.90), (60, 0.88), (120, 0.94), (180, 0.82), (240, 0.76), (300, 0.86)],
        "hue_shift": [(15, 10), (55, -4), (90, -6), (130, 16), (205, -6), (250, -7), (290, -8), (335, 3)],
        "hue_strength": 1.15,
        "shadow_tint": (-0.018, 0.009, -0.006), "high_tint": (0.015, -0.002, -0.009),
        "halation": 0.15, "grain": 0.056, "pivot": 0.16, "ev_bias": 0.0,
    },
    "eterna": {
        "name": "Eterna 电影",
        "gamma": 2.88, "knee": 0.765, "shoulder": 0.98, "fog": 0.042,
        "crosstalk": 0.044, "ch_gamma": (1.012, 1.000, 0.975), "ch_pivot": (0.03, 0.00, -0.03),
        "sat": 0.70, "sat_hi": 0.58, "vibrance": 0.06, "s_base": 1.12,
        "chroma": [(0, 1.00), (60, 0.94), (120, 0.86), (180, 0.82), (240, 0.74), (300, 0.86)],
        "hue_shift": [(15, 4), (55, 2), (90, 3), (130, 5), (205, -8), (250, -16), (290, -18), (335, -6)],
        "hue_strength": 1.10,
        "shadow_tint": (-0.005, 0.005, 0.003), "high_tint": (0.007, 0.002, -0.004),
        "halation": 0.13, "grain": 0.050, "pivot": 0.16, "ev_bias": 0.0,
    },
    "nostalgic_neg": {
        "name": "Nostalgic Neg",
        "gamma": 2.64, "knee": 0.795, "shoulder": 0.903, "fog": 0.018,
        "crosstalk": 0.038, "ch_gamma": (1.035, 1.000, 0.960), "ch_pivot": (0.06, -0.01, -0.05),
        "sat": 0.96, "sat_hi": 0.45, "vibrance": 0.12, "s_base": 1.28,
        "chroma": [(0, 1.06), (60, 1.00), (120, 0.94), (180, 0.84), (240, 0.80), (300, 0.88)],
        "hue_shift": [(15, 14), (55, -1), (90, -2), (130, 4), (205, -6), (250, -13), (290, -17), (335, 0)],
        "hue_strength": 1.20,
        "shadow_tint": (0.008, -0.001, -0.011), "high_tint": (0.018, -0.002, -0.026),
        "halation": 0.17, "grain": 0.060, "pivot": 0.16, "ev_bias": 0.0,
    },
    # ---------------- 老版场景化新增（没有同名 LUT；保留供老计划/老产物兼容）
    "kodak_2383": {
        "name": "Kodak 2383（电影）",
        "gamma": 2.58, "knee": 0.800, "shoulder": 0.78, "fog": 0.018,
        "crosstalk": 0.052, "ch_gamma": (1.020, 1.000, 0.960), "ch_pivot": (0.03, 0.00, -0.03),
        "sat": 0.84, "sat_hi": 0.50, "vibrance": 0.10, "s_base": 1.34,
        "chroma": [(0, 1.04), (60, 1.00), (120, 0.90), (180, 0.88), (240, 0.86), (300, 0.94)],
        "hue_shift": [(15, 6), (60, -2), (90, 2), (130, 4), (205, -6), (250, -9), (290, -7), (335, 0)],
        "hue_strength": 0.90,
        "shadow_tint": (-0.018, 0.018, 0.034), "high_tint": (0.048, 0.012, -0.034),
        "halation": 0.22, "grain": 0.052, "pivot": 0.16, "ev_bias": 0.0,
    },
}

# L2 后调层（「滤镜 + 后调」的后调）：在风格渲染结果上叠的分色调 / 降饱和 / 对比 / 抬黑
GRADES: Dict[str, Dict[str, Any]] = {
    "teal_orange": {
        "name": "青橙",
        "shadow": (0.000, 0.010, 0.032), "mid": (0.004, 0.002, 0.004),
        "high": (0.048, 0.006, -0.022), "sat": 0.92, "contrast": 1.12, "fog": 0.000,
    },
    "vintage_amber": {
        "name": "复古琥珀",
        "shadow": (0.020, 0.008, -0.020), "mid": (0.018, 0.004, -0.012),
        "high": (0.035, 0.010, -0.030), "sat": 0.84, "contrast": 1.06, "fog": 0.028,
    },
    "cold_cyan": {
        "name": "冷青灰",
        "shadow": (-0.016, 0.004, 0.026), "mid": (-0.008, 0.002, 0.014),
        "high": (-0.010, 0.002, 0.018), "sat": 0.72, "contrast": 1.22, "fog": 0.010,
    },
}


def lut_entry(style_id: str) -> Optional[dict]:
    return next((l for l in config.LUTS if l["id"] == style_id), None)


def has_lut(style_id: str) -> bool:
    return lut_entry(style_id) is not None


def known(style_id: str) -> bool:
    return style_id in RECIPES


def resolve(style_id: str, engine: str = "auto") -> tuple[str, dict]:
    """把 (风格 id, 引擎) 解析成 (实际引擎, 配方)。

    规则：
      - auto：有 LUT 走 lut（**老行为优先**），没有 LUT 才走 film；
      - lut ：必须真有 .cube，否则明确报错（不悄悄换引擎）；
      - film：必须有配方（全部都有），老 id 显式走 film = 用户主动选参数化版。

    空 id 的默认值从 `provia` 改成 `provia_base`：新计划不再默认落到老 .cube 上，
    显式写了老 id 的老计划 / 老配方 / 老产物不受影响。
    """
    sid = (style_id or "provia_base").strip() or "provia_base"
    if not known(sid):
        raise ValueError(f"未知的胶片风格: {sid}")
    eng = (engine or "auto").strip().lower() or "auto"
    if eng == "auto":
        eng = "lut" if has_lut(sid) else "film"
    if eng == "lut":
        if not has_lut(sid):
            raise ValueError(
                f"「{RECIPES[sid]['name']}」没有对应的 .cube，只能用参数化引擎（engine=film）"
            )
        return "lut", RECIPES[sid]
    if eng == "film":
        return "film", RECIPES[sid]
    raise ValueError(f"未知的引擎: {engine}（可选 auto / lut / film）")


def catalog() -> List[dict]:
    """给 /local/models 的风格清单。

    顺序：**新版 6 套在前**（UI 只渲染 `legacy: false` 的），老版 7 套 LUT + 2383 在后
    并打上 `legacy: True`。老条目继续返回，是为了让「老计划为什么还能跑」可查，
    以及前端在收到老 id 时能回落而不是显示空白。

    新版条目多带一个 `subtitle`：界面主名（`name`）是最易懂的中文，品牌 / 型号放在
    副标题里，用户不需要认识 Provia / Portra / CLASSIC CHROME 这些缩写。
    """
    out: List[dict] = []
    for sid in NEW_STYLES:
        out.append(
            {
                "id": sid,
                "name": NAMES.get(sid, RECIPES[sid]["name"]),
                "subtitle": SUBTITLES.get(sid, ""),
                "file": "",
                "exists": True,
                "engine": "film",
                "hasLut": False,
                "film": True,
                "scene": SCENES.get(sid, {}).get("scene", ""),
                "why": SCENES.get(sid, {}).get("why", ""),
                "new": True,
                "legacy": False,
            }
        )
    for lut in config.LUTS:
        sid = lut["id"]
        out.append(
            {
                "id": sid,
                "name": lut["name"],
                "file": lut["file"],
                "exists": True,
                "engine": "lut",
                "hasLut": True,
                "film": sid in RECIPES,
                "scene": SCENES.get(sid, {}).get("scene", ""),
                "why": SCENES.get(sid, {}).get("why", ""),
                "new": False,
                "legacy": True,
            }
        )
    for sid in LEGACY_STYLES:
        if has_lut(sid):
            continue
        out.append(
            {
                "id": sid,
                "name": RECIPES[sid]["name"],
                "file": "",
                "exists": True,
                "engine": "film",
                "hasLut": False,
                "film": True,
                "scene": SCENES.get(sid, {}).get("scene", ""),
                "why": SCENES.get(sid, {}).get("why", ""),
                "new": False,
                "legacy": True,
            }
        )
    return out
