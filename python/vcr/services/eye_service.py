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

from .. import config, timing

# 眼部 patch 边长（模型输入 32×32）
_EYE_PATCH = 32
# 闭眼判定阈值：closed 概率 ≥ 此值算闭眼。
# MRL 训练域偏近红外/弱光，普通 RGB 相册图留校准余量取 0.6 而非 argmax 的 0.5。
CLOSED_PROB_MIN = 0.6

_UNTESTED = -1.0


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
    """单眼 closed 概率（index 1）。走 registry.run：GPU 会话自动过串行锁。"""
    outs = registry.run("eye_closed", _eye_tensor(patch_rgb))
    arr = np.asarray(outs[0]).reshape(-1)
    return float(arr[1]) if arr.size >= 2 else 0.0


def _crop_patch(img, center, dec_kps_half: int):
    """按眼中心从解码图裁 32×32 patch，越界部分补 114 灰（det 灰底口径）。

    返回 RGB ndarray 或 None（完全出界）。中心用解码图坐标。
    """
    w, h = img.size
    cx, cy = int(round(center[0])), int(round(center[1]))
    x1, y1 = cx - dec_kps_half, cy - dec_kps_half
    x2, y2 = cx + dec_kps_half, cy + dec_kps_half
    if x2 <= 0 or y2 <= 0 or x1 >= w or y1 >= h:
        return None
    arr = np.asarray(img, dtype=np.uint8)
    canvas = np.full((_EYE_PATCH, _EYE_PATCH, 3), 114, dtype=np.uint8)
    px1, py1, px2, py2 = max(x1, 0), max(y1, 0), min(x2, w), min(y2, h)
    if px2 <= px1 or py2 <= py1:
        return None
    patch = arr[py1:py2, px1:px2]
    if patch.shape[0] != _EYE_PATCH or patch.shape[1] != _EYE_PATCH:
        from PIL import Image as _I

        patch = np.asarray(
            _I.fromarray(patch).resize((_EYE_PATCH, _EYE_PATCH), _I.BILINEAR),
            dtype=np.uint8,
        )
    oy, ox = py1 - max(y1, 0), px1 - max(x1, 0)
    canvas[oy:oy + patch.shape[0], ox:ox + patch.shape[1]] = patch
    return canvas


def analyze_faces(img, faces, registry, dec_scale: float = 1.0) -> dict:
    """对已检出的 SCRFD 人脸批量判闭眼 + 清晰度。

    参数：
      img       ：解码图（PIL RGB，preprocess.open_image_ex 的产物）
      faces     ：face_service.detect_faces 的 Face 列表（bbox/kps 为原图坐标）
      registry  ：ModelRegistry（读 eye_closed 会话）
      dec_scale ：解码图长边 / 真实原图长边（face.kps 乘它换到解码图坐标）

    返回 {"closed_ratio": float, "face_blur_avg": float}：
      - closed_ratio：闭眼脸数 / 总脸数（3 位小数）；无人脸 → -1.0
      - face_blur_avg：各脸对齐 112 张量的 Laplacian 方差均值；无人脸 → -1.0
    任何异常 → 双 -1.0（未测），调用方按未知处理。
    """
    out = {"closed_ratio": _UNTESTED, "face_blur_avg": _UNTESTED}
    if not faces:
        return out
    try:
        from .face_service import aligned_blur

        sess = registry.eye_closed
        closed_n = 0
        blur_sum = 0.0
        blur_n = 0
        half = _EYE_PATCH // 2
        for f in faces:
            kps = np.asarray(f.kps, dtype=np.float32)
            if dec_scale != 1.0:
                kps = kps * dec_scale
            # 1) 清晰度：对齐 112 张量 → Laplacian 方差（与质量闸门同口径）
            with timing.span("eye.pre"):
                tensor = _align_or_none(img, kps)
            if tensor is not None:
                blur_sum += aligned_blur(tensor)
                blur_n += 1
            # 2) 闭眼：左右眼各判一次取平均（模型缺失时整条跳过，指标保持未测语义）
            if sess is not None:
                probs = []
                for eye_center in (kps[0], kps[1]):  # 5 点序：le, re_, nose, mouth_l, mouth_r
                    patch = _crop_patch(img, eye_center, half)
                    if patch is None:
                        continue
                    probs.append(_closed_prob(registry, sess, patch))
                if probs and float(np.mean(probs)) >= CLOSED_PROB_MIN:
                    closed_n += 1
        if blur_n:
            out["face_blur_avg"] = round(blur_sum / blur_n, 1)
        out["closed_ratio"] = round(closed_n / len(faces), 3)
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
