# 滤镜调色改造报告：色彩四原理（直接改当前 6 套滤镜）

日期：2026-12-09 ｜ 状态：已完成、测试通过、A/B 探针验证

## 1. 改造思路
用户要求「从调色角度优化并直接改当前滤镜，不新增滤镜」。做法是在通用着色引擎 `python/ai_studio/film_engine.py`
的唯一色度核心 `_chroma_core` 里，加入三条**参数化**色彩原理，由 `python/ai_studio/film_styles.py` 的 6 套既有滤镜参数驱动——
不写 per-style 分支、不改函数签名语义、默认参数下旧滤镜**零漂移**（把新参数清零即还原改造前输出）。

- ① 主色检测 `analyze_palette`：加权色相直方图 → 环形平滑 → 取互间隔>40° 的峰（hues/weights）；黑白/暗图返回空表。
- ② 主色保留 / 互补去灰：`s *= (1-pk*(1-pw))*(1-cp*cw)`，主色峰处 pw≈1 基本不掉饱和，非主色/互补色被去灰。
- ③ 三段影调分离 `tone_shading`：按 L 划 shadow/mid/high（平滑权重），每段配 (色相微移 dh°, 饱和增量 ds)。

## 2. 代码改动
| 文件 | 改动 |
|---|---|
| `python/ai_studio/film_engine.py` | 新增 `analyze_palette` 及 `_palette_lut/_tone_pair/_param_meta/_hue_dist_deg`；`analyze()` 写入 `stats['palette']`；`_chroma_core` 接入主色/互补/三段影调；`adapt_params` 增加 palette 入参；`_lut_key` 纳入新参数；`render/render_lut` 透传 palette、按 look 缩放 tone_shading |
| `python/ai_studio/film_styles.py` | 6 套滤镜新增 `primary_keep/complement/tone_shading`（见下） |
| `python/tests/test_film_engine.py` | 新增 `TestColorPrinciples`（声明四原理 / palette 彩色非空黑白为空 / tone_shading 接线改变输出） |
| `color_principles_demo/probe.py` | A/B 隔离探针：清零基线 vs 现参数，出成片 + 色度比表 + 对比拼图 |

6 套数值（primary_keep / complement / tone_shading={(dh°,ds) shadow,mid,high}）：
- provia_base 0.12 / 0.10 / sh(2,.03) mid(0,0) hi(-2,-.04)
- portra400 0.22 / 0.12 / sh(3,.05) mid(0,.02) hi(4,-.03)
- teal_orange 0.26 / 0.22 / sh(-4,.10) mid(0,.02) hi(-6,-.05)
- cc_chrome 0.16 / 0.16 / sh(5,.04) mid(0,.06) hi(-4,-.06)
- nc_neg 0.18 / 0.14 / sh(-6,.06) mid(0,.03) hi(3,-.04)
- jp_fresh 0.22 / 0.18 / sh(3,.02) mid(0,.05) hi(-5,-.06)

## 3. 验证结果
单测：`test_film_engine.py` 22 OK、`test_film_lut.py` 10 OK、`test_film_styles_sync.py` 3 OK。

A/B 隔离探针（色度 = 现参数 / 清零基线；>1 变艳，<1 变淡）：

sunset（hues 295/55）：
```
style          main   comp nonmain   shad    mid   high
provia_base   0.945  0.827   0.924  0.965  0.936  0.927
portra400     0.924  0.776   0.897  0.947  0.906  0.908
teal_orange   0.913  0.718   0.871  0.948  0.886  0.888
jp_fresh      0.938  0.720   0.907  0.964  0.924  0.913
```
night（hues 265）：main 0.99~1.03、comp 0.72~0.82、high 均 <0.87。
face（hues 345/35）：main 0.92~0.96、nonmain 0.79~0.90；comp 无像素(nan)。

结论：**main > nonmain > comp** 层级成立（主色保留、互补去灰有效）；high 段随负 ds 系统性降饱和（三段分层有效）。
方向全对，6 套出片肉眼可辨且自然。

## 4. 对比图
![sunset](out/compare_sunset.jpg)
![night](out/compare_night.jpg)
![face](out/compare_face.jpg)
（每张：原图 + provia_base/portra400/teal_orange/cc_chrome/nc_neg/jp_fresh）

## 5. 复现
```
# 单测（bundled python，禁写字节码避免沙箱拒写 __pycache__）
set PYTHONDONTWRITEBYTECODE=1
python -B python/tests/test_film_engine.py
python -B python/tests/test_film_lut.py
python -B python/tests/test_film_styles_sync.py
# 探针（成片写 %TEMP%/color_principles_out）
python -B color_principles_demo/probe.py
```

## 6. 二次调优（2026-12-09，回应两处观感问题）

问题：① 「经典纪实」与「电影青橙」肉眼几乎无差别；② 「日系清新」不够清新通透、需偏冷。
根因：**经典纪实被做成了「温和版青橙」**——冷影调 + 暖高光 + 蓝→青推色，结构雷同于青橙，只是更淡。
改法：把两套的成分**拆开**，而非调强弱。

- **经典纪实 cc_chrome → 低饱和·近中性·硬朗纪实**：`sat 0.96→0.86`；`ch_gamma (0.95,1,1.06)→(0.985,1,1.025)`（去掉强冷cast）；
  `shadow_tint (-.008,.002,.005)→(-.005,.001,.002)`、`high_tint (.015,.009,-.009)→(.004,.002,-.001)`（**取消青橙分离**）；
  蓝/青色相偏移大幅收窄（`302: -42→-9` 级别，hue_strength 1.20→1.05）；`skin_protect 0.50→0.70`、40° 彩度抬回 1.00 以保脸。
- **电影青橙 teal_orange → 更浓更硬**：`s_base 1.36→1.44`；`shadow_tint→(-.024,.010,.038)`（暗部重青）、`high_tint→(.052,.012,-.032)`（亮部重暖）；
  绿→黄 `-26→-30`、蓝→青 `-42→-50`；青/橙 chroma 1.10→1.16、品红 0.70→0.64；`primary_keep/complement 0.26/0.22→0.28/0.26`。
- **日系清新 jp_fresh → 更冷更通透**：整体偏冷 `ch_gamma (1.005,1,1.01)→(0.975,1,1.045)`（红降蓝升）、`shadow_tint→(-.014,.006,.024)`、`high_tint→(0,0.007,.012)`（高光也转冷）；
  提亮 `gamma 2.42→2.36`、`ev_bias .10→.14`、`s_base 1.42→1.34`、`grain .028→.020`、`vignette .14→.10`（更干净通透）。

四原理参数同步更新：teal_orange 0.28/0.26 / sh(-6,.12) mid(0,.02) hi(-8,-.06)；cc_chrome 0.10/0.12 / sh(0,.02) mid(0,.05) hi(-2,-.04)；jp_fresh 0.20/0.16 / sh(2,.02) mid(0,.05) hi(-6,-.07)。

**量化（ΔE 越大越能区分，CIE76；探针 `probe_ab_diff.py`）**：

| 样张 | 旧 ΔE(经典纪实 vs 电影青橙) | 新 ΔE | 提升 |
|---|---|---|---|
| sunset | 5.68 | 8.59 | +2.92 |
| night | **1.92**（几乎一样，正是用户反馈） | **5.89** | +3.97 |
| face | 2.42 | 2.92 | +0.50 |

**日系清新更冷更通透（对原图偏移，b* 越小越冷、L 越大越亮）**：sunset `db -4.03 / dL +5.68`、night `db -2.51 / dL +5.23`、face `db -1.38 / dL +2.62`（三张均更冷、更亮、更干净）。
单测复跑：`test_film_engine 22 OK / test_film_lut 10 OK / test_film_styles_sync 3 OK`（cc_chrome 脸彩度比 0.86→>0.92 已过肤色保护闸门）。

## 7. 天空分层修复（2026-12-09，回应「天空有分层，是不是 LUT 密度导致」）

**现象**：出片天空/水面等平滑渐变出现横向色阶带；实拍 IMG_20261204_144235 的天空竖向取列只有 57~63 个不同色、最长连续平台 30+ 行、相邻行最大跳 6~7 级。

**根因（不是参数，是查表采样）**：参数化路径默认走 `render_lut`，把逐像素链烘成 3D LUT（`_FILM_LUT_N=33` 源表 → `_densify` 到 `_FILM_DENSE_N=97` 稠密表），运行时 `_lookup` 用**最近邻**查这张 97 级表。97 级把连续渐变量化成 97 个台阶，窄色域的天空进一步被压到十几级 → 可见分层。**与「LUT 密度」相关，但症结是最近邻采样**——同样的表改成插值就不分层。

**改法**：`_lookup` 查表前给坐标加 `[-0.5,0.5]` 格的**按坐标哈希的 2D 抖动**（`_hash_offsets(row,col)`，splitmix 哈希），`render_lut` 传 `dither_w=w` 开启；纯最近邻仍作缺省（`dither_w=None`，供肤色子集等矩形子集复用，保持与整图逐位一致）。

- 为什么不用三线性：三线性（8-gather）12MP 要 8~10s，太重；抖动只 +约 25% 查表耗时（实图 1.9MP：655ms→811ms）。
- 为什么用坐标哈希而非取值哈希：取值哈希会让「同一行同相位」，反而生成新的横条（实测更糟）；坐标哈希是 2D 随机，条纹消失。

**量化（`probe_realval.py`，实拍原图天空区）**：

| 路径 | 均台阶 | 最长平台(行) | 均唯一色 |
|---|---|---|---|
| 旧最近邻 | 0.87 | 46 | 59.2 |
| 新抖动 | 3.13 | 14 | 114.1 |
| exact | 0.61 | 39 | 121.9 |

（均台阶升高是抖动细噪而非分层；最长平台 46→14、唯一色 59→114 说明台阶被打散，逼近 exact 的 122。）

**改动/测试**：`python/ai_studio/film_engine.py`（新增 `_hash_offsets` + `_lookup(dither_w=)` + `render_lut` 传 `dither_w=w`）；`python/tests/test_film_lut.py` 新增 `test_dither_breaks_lut_banding`。全量 **36 tests OK**。对比图：`out/real_sky_old_jp_fresh.jpg` / `out/real_sky_fixed_jp_fresh.jpg` / `out/real_sky_sheet.png`。
