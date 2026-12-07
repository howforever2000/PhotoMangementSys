"""服务层：闭眼判定通道（open-closed-eye-0001，FEAT-237）

职责：
  1. 对已检出的 SCRFD 人脸，按 5 点关键点裁左右眼 32×32 patch（BGR，(x-127)/255）
  2. 双眼各推理一次取平均 closed 概率 → 闭眼脸占比
  3. 顺带产出每张脸对齐 112×112 后的 Laplacian 方差均值（人脸清晰度）

模型事实（OpenVINO Model Zoo，Apache-2.0，下载注册表名 `eye-closed`）：
  - 输入  `input.1` = (1,3,32,32) float32，BGR 通道序，(x-127)/255
  - 输出  `19`      = (1,2,1,1) softmax，语义 [open, closed] → index 1 = 闭眼
  - MRL Eye 测试集精度 95.84%；仅 45KB，CPU 单眼亚毫秒级

降级语义：模型缺失 / 推理异常一律返回 -1.0（=「未测」），绝不阻塞人脸主链路 ——
闭眼只是废片规则之一，不值得为它让人物识别失败。

坐标系纪律（与 face_service.embed_checked 相同）：
  face.kps 是**真实原图**坐标，裁切在**解码图**上做 → kps 必须先乘 dec_scale，
  否则 P-DEC1 走 draft() 降采样时会采到脸旁边的一块。
"""
from __future__ import annotations

import numpy as np
from PIL import Image

from .. import config, timing

# 眼部 patch 边长（模型输入 32×32）
_EYE_PATCH = 32
# 取窗：以两眼中点为心、边长 = 2×half 的正方形，再归一化到 32×32。
#
# 为什么不能固定 16px（= 32×32 原图像素）：模型是在 MRL Eye 上训的，训练图里
# 眼睛几乎充满整张 32×32。固定像素窗口只在「眼距≈32px」的人像上恰好合规；
# 反面实测（2026-12-05，1511 张人脸照片）：拼图/截图里的**小脸**眼距只有
# 6~12px，32×32 窗口里装的是整张脸 → 模型输出恒为「闭眼」，714 张照片被判成
# 「100% 闭眼」（占已测的 47%），废片规则差点批量误报。
# 所以窗口跟眼距走：half = 0.35×眼距（人的眼宽≈0.5×眼距），限幅 [8, 200]。
# 上限取 200 而不是 40：实测眼距 440px 的大头照，half 被卡在 40 时窗口只有 80px，
# 而眼宽 ≈ 220px —— 裁到的是眼皮/睫毛碎片，模型只能瞎猜（拼接图上一眼就看得出）。
_EYE_HALF_RATIO = 0.35
_EYE_HALF_MIN = 8
_EYE_HALF_MAX = 200
# 解码图眼距 < 此值就不判（放大到 32×32 已是纯插值噪声，宁可认「判不了」）。
# 兼容别名：实际闸门用下面的 EYE_DIST_GATE（45.0，2026-12-05 收紧）。
_EYE_DIST_MIN = 45.0
# 闭眼判定阈值：closed 概率 ≥ 此值算闭眼。
# 2026-12-05 复测（120 张误判样本离线复跑 + 人眼复核眼块）：单一阈值救不了——
# 误判照片的眼块概率 p50=0.98（暗蓝光/小脸/逆光/动漫/关键点偏移，模型真看到
# 「像闭眼的东西」），真睁眼组在任何阈值下都 0 误伤。所以阈值提到 0.75 的同时
# 必须加眼块质量闸门（下方三常量），质量不足的图块直接「不判」而非判睁眼。
CLOSED_PROB_MIN = 0.75
# ── 眼块质量闸门（2026-12-05 实测定值，组合模拟 120 flagged + 60 open）──────
# 眼块感知亮度（Rec.601 加权）下限：暗蓝光水族馆/暗教室里 SCRFD 检出的人脸，
# 眼块是深色一团，模型只能瞎猜。低于此值不判（保持该脸未参与口径）。
# 实测 L35：flag 组命中 120→76，open 组 0 误伤。
EYE_LUMA_MIN = 35.0
# 眼块拉普拉斯方差下限：兜住两类硬伤——极端模糊（低光糊脸）与 SCRFD 关键点
# 偏移（裁到眉毛/纯色背景，实测出现过纯蓝色块）。方差低 = 没有眼睛细节可看。
# 实测 V30 与 L35 组合效果见模块底部 docstring。
EYE_VAR_MIN = 30.0
# 解码图眼距下限（旧 _EYE_DIST_MIN=20 的收紧版）：眼距 20~45px 的脸判定结果
# 不稳定（同一个人两只眼一边 0.9 一边 0.1），是制造假阳性的重灾区。
# 实测 D45 再砍掉一批小脸误判；decode 长边 1600 下 45px ≈ 原图脸宽 270px。
EYE_DIST_GATE = 45.0

_UNTESTED = -1.0


def lap_var(gray: np.ndarray) -> float:
    """灰度图的拉普拉斯方差（清晰度代理；与 face_service.aligned_blur 同族口径）。

    眼块质量闸门用：眼睛是高纹理区域，方差 < 30 基本 = 纯色/糊成一片，
    模型对这种图块的任何输出都是瞎猜。
    """
    g = gray.astype(np.float32)
    k = g[1:-1, 1:-1] * 4 - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    return float(k.var())


def _eye_tensor(patch_rgb: np.ndarray) -> np.ndarray:
    """RGB patch (H,W,3) uint8 → 模型输入 (1,3,32,32) float32。

    两条预处理纪律（来自 model.yml，别改）：
      - RGB → BGR（模型训练通道序）
      - (x - 127) / 255（mean=127, std=255）
    """
    t = patch_rgb[:, :, ::-1].astype(np.float32)
    t = (t - 127.0) / 255.0
    return t.transpose(2, 0, 1)[None].astype(np.float32)


def _closed_prob(registry, sess, patch_rgb: np.ndarray) -> float:
    """单眼 **闭眼** 概率（output[0]）。走 registry.run：GPU 会话自动过串行锁。

    维度语义必须按实测定，不能凭猜（2026-12-05 踩过）：
      · 四只肉眼可见、瞳孔清晰的**睁眼** → out=[0.000, 1.000]
      · 一眼分明闭合的样本 → out=[1.000, 0.000]
    ⇒ **index 0 = closed，index 1 = open**。旧代码取 arr[1]，等于把「睁眼概率」
    当成了「闭眼比例」—— 废片规则把「全员睁眼」的合照判成闭眼/反之，
    库里的 eyes_closed_ratio 全是反的（已作废重测，BUG-2026-1205-001）。
    """
    outs = registry.run("eye_closed", _eye_tensor(patch_rgb))
    arr = np.asarray(outs[0]).reshape(-1)
    return float(arr[0]) if arr.size >= 2 else 0.0


def _crop_patch(img, center, dec_kps_half: int):
    """按眼中心从解码图裁 (2×half)² 的方窗，归一化到 32×32，越界补 114 灰。

    返回 RGB ndarray 或 None（完全出界）。中心用解码图坐标。

    为什么用 PIL 裁而不是 numpy 切片（2026-12-05 实测）：旧写法每次裁切都先
    `np.asarray(img)` 把**整张解码图**转成 numpy —— 2136×1428 实测 8.8~10.9ms/次，
    而一只眼只需要几十个像素。一张 3 张脸的照片有 6 只眼 ⇒ 白白多花 57~64ms/张，
    比闭眼模型本身（CPU 单眼 **0.049ms**）贵了一千倍 —— 日志里 eye 40ms/张
    全是这个转换，模型一点都不慢。PIL 的 crop 只复制那块小矩形，~0.02ms/次。

    窗口边长必须是 **2×half**（不是固定的 32）。half 跟眼距走，写成固定 32 时
    窗口左上角跟着中心偏移、右下角却抳死，裁到的是眼睛**左上角的一块皮肤**
    —— 模型对着一块皮肤当然乱判（2026-12-05 排查到这一步：验证关键点明明在
    眼上，裁出来的图却全是頟头/头发）。
    """
    w, h = img.size
    side = max(2, int(dec_kps_half) * 2)
    cx, cy = int(round(center[0])), int(round(center[1]))
    x1, y1 = cx - side // 2, cy - side // 2
    x2, y2 = x1 + side, y1 + side
    if x2 <= 0 or y2 <= 0 or x1 >= w or y1 >= h:
        return None
    px1, py1 = max(x1, 0), max(y1, 0)
    px2, py2 = min(x2, w), min(y2, h)
    if px2 <= px1 or py2 <= py1:
        return None
    canvas = Image.new("RGB", (_EYE_PATCH, _EYE_PATCH), (114, 114, 114))
    box = img.crop((px1, py1, px2, py2))
    if box.size != (_EYE_PATCH, _EYE_PATCH):
        # 窗口跟眼距走（half≠16）时要归一到模型输入尺寸；小图 resize 成本可忽略
        box = box.resize((_EYE_PATCH, _EYE_PATCH), Image.BILINEAR)
    canvas.paste(box, (px1 - x1, py1 - y1))
    return np.asarray(canvas, dtype=np.uint8)


def analyze_faces(img, faces, registry, dec_scale: float = 1.0) -> dict:
    """对已检出的 SCRFD 人脸批量判闭眼 + 清晰度（人脸框/kps 为**原图**坐标）。"""
    kpss = []
    for f in faces:
        kps = np.asarray(f.kps, dtype=np.float32)
        if dec_scale != 1.0:
            kps = kps * dec_scale
        kpss.append(kps)
    return analyze_kps(img, kpss, registry)


def analyze_kps(img, kpss, registry, want_closed: bool = True, want_blur: bool = True) -> dict:
    """按**已在解码图坐标系**的 5 点关键点批量判闭眼 + 人脸清晰度。

    FEAT-237：抽成独立函数是为了「不检测也算得出指标」。
    `want_closed` / `want_blur`：只算缺的那一项 —— 对齐 112 + Laplacian 与两次
    小模型推理是两回事，只缺闭眼时不必再对齐，反之亦然。

    参数：
      img   ：解码图（PIL RGB）
      kpss  ：[(5,2) float] 解码图坐标的关键点，顺序 le, re_, nose, mouth_l, mouth_r
      registry：ModelRegistry（读 eye_closed 会话）

    返回 {"closed_ratio": float, "face_blur_avg": float}：
      - closed_ratio：闭眼脸数 / **真判过的脸数**（3 位小数）；
                     模型缺失 → -1.0（未测）；有脸但全太小 → 0.0（无可判定）
      - face_blur_avg：各脸对齐 112 张量的 Laplacian 方差均值；无人脸 → -1.0
    任何异常 → 双 -1.0（未测），调用方按未知处理。
    """
    out = {"closed_ratio": _UNTESTED, "face_blur_avg": _UNTESTED}
    if not kpss:
        return out
    try:
        from .face_service import aligned_blur

        sess = registry.eye_closed if want_closed else None
        closed_n = 0
        judged = 0
        blur_sum = 0.0
        blur_n = 0
        for kps in kpss:
            kps = np.asarray(kps, dtype=np.float32)
            # 1) 清晰度：对齐 112 张量 → Laplacian 方差（与质量闸门同口径）
            if want_blur:
                with timing.span("eye.pre"):
                    tensor = _align_or_none(img, kps)
                if tensor is not None:
                    with timing.span("eye.blur"):
                        blur_sum += aligned_blur(tensor)
                    blur_n += 1
            # 2) 闭眼：左右眼各判一次取（双眼 min）（模型缺失时整条跳过，指标保持未测语义）
            if sess is None:
                continue
            # 窗口跟眼距走，眼距太小则本张脸不参与判定（理由见模块顶部常量注释）
            eye_dist = float(np.linalg.norm(kps[0] - kps[1]))
            if eye_dist < EYE_DIST_GATE:
                continue
            half = int(round(min(max(eye_dist * _EYE_HALF_RATIO, _EYE_HALF_MIN), _EYE_HALF_MAX)))
            probs = []
            with timing.span("eye.run"):
                for eye_center in (kps[0], kps[1]):  # 5 点序：le, re_, nose, mouth_l, mouth_r
                    patch = _crop_patch(img, eye_center, half)
                    if patch is None:
                        continue
                    # 质量闸门两件套在裁块处一次算完（感知亮度 + 拉普拉斯方差）：
                    # 暗光/关键点偏移的眼块直接不判——把它们判成「睁眼」或「闭眼」
                    # 都是在制造假数据（2026-12-05 实测：误判样本眼块 p50 亮度 <30）。
                    arr = np.asarray(patch, dtype=np.float32)
                    gray = arr.mean(axis=2) if arr.ndim == 3 else arr
                    if arr.ndim == 3:
                        luma = float(
                            (0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).mean()
                        )
                    else:
                        luma = float(gray.mean())
                    if luma < EYE_LUMA_MIN or lap_var(gray) < EYE_VAR_MIN:
                        probs = []
                        break
                    probs.append(_closed_prob(registry, sess, patch))
            if not probs:
                continue
            judged += 1
            # 聚合口径：双眼 min（一只眼 ≥0.75 且另一只也 ≥0.75 才算闭眼）。
            # 旧「取平均」口径单眼被头发/眼镜拖过线就误报；min 是更严的双票确认。
            if float(min(probs)) >= CLOSED_PROB_MIN:
                closed_n += 1
        if blur_n:
            out["face_blur_avg"] = round(blur_sum / blur_n, 1)
        # 口径：分母是**真判过的脸**，不是检出的脸。
        #   · 模型缺失（sess=None）→ -1.0（未测）：不能报 0.0，0.0 的语义是
        #     「确实看过，全睁着」，会把「没测」当成实测零闭眼写进库；
        #   · 检出脸但全太小（眼距 < 阈值）→ 0.0，但这是「无一张脸可判定」，
        #     不是「全睁开」；这么定是因为 <0 在建库侧落成 NULL，会让这些照片
        #     每一轮都被当成「缺指标」重跑，永远补不完（用户视角就是卡在 xxx 张）。
        if sess is None:
            out["closed_ratio"] = _UNTESTED
        elif judged:
            out["closed_ratio"] = round(closed_n / judged, 3)
        else:
            out["closed_ratio"] = 0.0
        return out
    except Exception:
        return {"closed_ratio": _UNTESTED, "face_blur_avg": _UNTESTED}


def _align_or_none(img, kps):
    """5 点对齐到 112 张量；关键点退化（越界/异常）返回 None。"""
    try:
        from .. import preprocess

        return preprocess.face_align(img, kps)
    except Exception:
        return None
