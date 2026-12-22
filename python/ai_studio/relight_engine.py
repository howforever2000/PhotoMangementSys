"""第一性原理照片打光引擎（photo-flash 式加法补光）：法线 → 受光 → 投影/AO → 高光 → 色温。

为什么是「加法补光」而不是「居中重打光」：
用户对比 v2（自然柔光）后的反馈是「现行有阴影表现在人脸就是不自然的黑影，参考
photo flash（这个很自然）」。参考打光台（flash-photo-skill）的核心口径是：
  base_lin 线性光 + base_lin · gain_lin        （只把新光叠在原片上）
  gain 只来自面光源的 N·L、面光锥、距离衰减与屏幕空间遮挡；被遮挡处 gain 变小 → 保留
  原图像素，而**不会低于原图**。原片本身的旧阴影不被动，所以不会出现「把脸压黑」
  的双重阴影；高光用 headroom 软肩压住，色相不漂移。

本引擎沿用同一物理链路，只用自己的可商用深度图（不引入不可商用模型）：
  1. 几何：相对逆深度 → 法线（tanh 软限幅 + 深度断层抑制）；低频 log 亮度 → 光度法线；
  2. 受光：wrap-Lambert 漫反射（softplus 平滑明暗交界）；
  3. 可见性：屏幕空间光线步进投影 + AO + 天空掩码，只衰减新增光，不压暗原图；
  4. 高光：Blinn-Phong 半程向量，只在连续表面上留；
  5. 色彩：K 值决定新增光的冷暖（受光面偏暖/冷，背光面保持原样）；
  6. 合成：EV ≥ 0 的加法 EV + 线性光 headroom 软肩（不硬切 255、三通道统一保色相）。

人脸层（`face_field`）用 68 点关键点重建解析面部曲面（下颌轮廓驱动的椭圆截面 +
鼻梁/鼻尖/鼻翼/眉弓/眼窝/颧骨/嘴/下巴的解析起伏）给出平滑法线，与场景同向的
wrap-Lambert 加法补光 + 皮肤高光；**不做高度场自阴影、不做负 EV**，所以不会有
鼻影/眼窝/下颌的「黑影」。缺关键点/不可信时走 `face_fallback_field`：同一加法口径
的椭圆穹顶补光（只加不减），不再回落到旧乘性 `relight.relight_roi`。

合成（`compose_u8`）优先走 GPU（`gpu/relight_engine.py` 的 WGSL 全分辨率合成趟），
不可用/图太小/失败时回落本模块的 CPU 参考实现，两者同一公式。
"""
from __future__ import annotations

import math

import cv2
import numpy as np
from PIL import Image

from . import depth_effects as _fx

_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

# 场景光场参数。相对逆深度没有真实尺度，所有长度都按光场长边归一化。
SCENE = {
    "res": 768,          # 光场分辨率上限（法线 / 投影 / AO 都在这个尺度上算）
    "relief": 0.22,      # 深度 → 高度换算：长边的 22%
    "photo_k": 0.22,     # 光度法线增益（log 亮度梯度 → 斜率）
    "photo_sig": 0.030,  # 光度法线平滑尺度（长边的 3%）
    "wrap": 0.30,        # wrap-Lambert 包裹量（背光面保留柔和过渡）
    "diff_pow": 0.85,
    "q_lo": 15.0,        # 受光强度下分位（最暗的这部分不加光）
    "q_hi": 92.0,        # 受光强度上分位归一化
    "rel_max": 1.35,     # 相对受光上限
    "amp_ev": 0.85,      # 相对受光 1.0 的新增光 EV（再乘强度）
    "ao_w": 0.30,
    "spec_w": 0.85,
    "spec_pow": 36.0,
    "fill_base": 0.03,
    "fill_dark": 0.08,
    "tint_w": 0.35,      # 新增光的色温偏移强度
    "shadow_k": 0.72,    # 投影对新增光的遮蔽比例
}

# 人脸层参数（强度已按 _subject_face_light 传入的 0.55×intensity 标定）
FACE = {
    "grid": 300,         # 面部曲面网格上限（ROI 长边）
    "h_sig": 0.016,      # 高度场平滑（脸宽的比例）
    "height": 1.0,
    "D0": 0.26,          # 面部基础深度（脸宽的比例）
    "prof_pow": 0.38,    # 椭圆截面的圆顶指数
    "forehead_h": 0.34,
    "chin_h": 0.02,
    "nose_a0": 0.075,
    "nose_a1": 0.095,
    "nose_sig": 0.095,
    "tip": 0.050,
    "wing": 0.028,
    "brow": 0.026,
    "brow_sig": 0.060,
    "socket": 0.032,
    "cheek": 0.022,
    "mouth": 0.020,
    "chin": 0.026,
    "height_clip": 2.2,  # 斜率 tanh 软限幅
    "sfs_w": 0.35,       # 皮肤微法线（SFS）权重
    "sfs_sig": 0.045,
    "sfs_k": 0.22,
    "light_m": 0.88,     # 光向屏幕内分量比例（剩余给朝向镜头）
    "wrap": 0.30,
    "diff_pow": 0.90,
    "spec_pow": 44.0,
    "spec_w": 0.9,       # 加法高光（只加不压）
    "amp_ev": 1.35,      # 受光 1.0 对应的新增光 EV（再乘强度）
    "fill_base": 0.08,   # 新增光的环境底（只加不减）
    "fill_dark": 0.30,   # 暗脸额外补光
    "ov_out": 1.38,      # 椭圆软遮罩外沿 / 内沿（按检测框半宽归一化）
    "ov_in": 0.82,
    "mask_gain": 1.0,
}


def _sstep(lo, hi, x):
    """smoothstep；标量进标量出，数组进数组出（float32）。"""
    t = np.clip((np.asarray(x, np.float32) - lo) / (hi - lo), 0.0, 1.0)
    out = t * t * (3.0 - 2.0 * t)
    return float(out) if out.ndim == 0 else out.astype(np.float32)


def _scene_params(params: dict) -> dict:
    """引擎旋钮只从内部键 _scene 覆盖（catalog 参数不会误撞）。"""
    over = params.get("_scene")
    if isinstance(over, dict) and over:
        return {**SCENE, **over}
    return SCENE


def scene_field(rgb: np.ndarray, near: np.ndarray, params: dict):
    """求解场景光照场，返回 (ev_rgb [fh,fw,3] float32, dbg dict)。

    ev_rgb 是**非负加法 EV 场**：受光处叠加新增光、背光/被遮挡处趋近 0（不改原图），
    三通道分别为 [EV + 暖冷偏移, EV, EV - 暖冷偏移]（暖冷偏移限幅在 ±0.5·EV）。
    dbg 只放标量统计（单测与日志用）。
    """
    p = _scene_params(params)
    rgb = np.asarray(rgb, dtype=np.uint8)
    h, w = rgb.shape[:2]
    near = np.asarray(near, np.float32)
    if near.shape != (h, w):
        near = cv2.resize(near, (w, h), interpolation=cv2.INTER_LINEAR)
    scale = min(1.0, float(p["res"]) / max(h, w))
    fw, fh = max(8, int(round(w * scale))), max(8, int(round(h * scale)))
    edge = max(fw, fh)

    az = math.radians(float(params.get("azimuth", 45)))
    el = math.radians(float(params.get("elevation", 35)))
    lx = math.sin(az) * math.cos(el)
    ly = -math.sin(el)
    lz = math.cos(az) * math.cos(el)

    # ---- 1) 几何法线：深度平滑 → Sobel → tanh 软限幅 → 深度断层抑制 ----
    z = cv2.resize(near, (fw, fh), interpolation=cv2.INTER_AREA)
    z = cv2.GaussianBlur(z, (0, 0), max(0.7, 0.0045 * edge))
    relief = float(p["relief"]) * edge
    nx = cv2.Sobel(z, cv2.CV_32F, 1, 0, scale=-relief / 8.0)
    ny = cv2.Sobel(z, cv2.CV_32F, 0, 1, scale=-relief / 8.0)
    lim = 1.8
    mag = np.hypot(nx, ny)
    fac = lim * np.tanh(mag / lim) / np.maximum(mag, 1e-6)
    nx = nx * fac
    ny = ny * fac
    grad = np.abs(cv2.Sobel(z, cv2.CV_32F, 1, 0, ksize=3)) + np.abs(
        cv2.Sobel(z, cv2.CV_32F, 0, 1, ksize=3)
    )
    thr = float(np.percentile(grad, 85)) + 1e-6
    edge_damp = np.clip(1.0 - grad / (thr * 1.2), 0.0, 1.0).astype(np.float32)
    nx = nx * edge_damp
    ny = ny * edge_damp

    # ---- 2) 光度法线：低频 log 亮度的梯度当作「小起伏」的斜率 ----
    small = cv2.resize(rgb, (fw, fh), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    lum = small @ _LUMA
    lb = cv2.GaussianBlur(np.log(lum + 0.03), (0, 0), max(3.0, float(p["photo_sig"]) * edge))
    pk = float(p["photo_k"]) * edge / 8.0
    px = cv2.Sobel(lb, cv2.CV_32F, 1, 0, ksize=3) * pk
    py = cv2.Sobel(lb, cv2.CV_32F, 0, 1, ksize=3) * pk
    pm = np.hypot(px, py)
    pl = 0.9
    pf = pl * np.tanh(pm / pl) / np.maximum(pm, 1e-6)
    px = px * pf
    py = py * pf

    tx = nx + px
    ty = ny + py
    nl = np.sqrt(tx * tx + ty * ty + 1.0)
    Nx, Ny, Nz = tx / nl, ty / nl, 1.0 / nl

    # ---- 3) 辐照度与可见性 ----
    ndl = Nx * lx + Ny * ly + Nz * lz
    wrap = float(p["wrap"])
    D = np.minimum(_fx._softplus((ndl + wrap) / (1.0 + wrap), 0.05), 1.0) ** float(p["diff_pow"])
    ow, oh = max(1, fw // 2), max(1, fh // 2)
    sh = cv2.resize(
        _fx._shadow(
            cv2.resize(z, (ow, oh), interpolation=cv2.INTER_AREA),
            lx, ly, lz, 0.18 * max(ow, oh),
        ),
        (fw, fh),
    )
    surface = _fx._sky_mask(near, (fw, fh), edge)
    ao = _fx._ambient_occlusion(near, (fw, fh), edge)
    sm = _fx._subject_mask_field(params.get("_subject_mask"), (fw, fh), edge)
    # 人物区只部分衰减新增光：人 / 衣 / 发仍要跟背景受同一颗太阳，否则像贴片
    vis = 1.0 - float(p["shadow_k"]) * sh
    if sm is not None:
        vis = vis * (1.0 - 0.45 * sm)
        ao = ao * (1.0 - 0.50 * sm)

    # ---- 4) 高光：Blinn-Phong 半程向量，深度断层处衰减 ----
    Hv = np.array([lx, ly, lz + 1.0], np.float32)
    Hv /= float(np.linalg.norm(Hv))
    ndh = np.clip(Nx * Hv[0] + Ny * Hv[1] + Nz * Hv[2], 0.0, 1.0)
    spec = (ndh ** float(p["spec_pow"])).astype(np.float32) * edge_damp
    if sm is not None:
        spec = spec * (1.0 - 0.50 * sm)

    # ---- 5) 相对受光：按画面分位归一为 [0, rel_max] 的新增光强度 ----
    shade = (D * vis * (1.0 - float(p["ao_w"]) * ao)).astype(np.float32)
    sel = surface > 0.5
    if not sel.any():
        sel = np.ones_like(surface, dtype=bool)
    lo = float(np.percentile(shade[sel], float(p["q_lo"])))
    hi = float(np.percentile(shade[sel], float(p["q_hi"])))
    rel = np.clip(
        (shade - lo) / max(hi - lo, 0.12), 0.0, float(p["rel_max"])
    ).astype(np.float32)

    # ---- 6) 加法 EV 场：只加不减（受光 + 高光 + 暗图补光），无负 EV ----
    st = float(np.clip(params.get("intensity", 0.8), 0.0, 2.0))
    med_l = float(np.median(lum[sel])) * 255.0
    dim = 1.0 - _sstep(40.0, 110.0, med_l)
    fill = float(p["fill_base"]) + float(p["fill_dark"]) * dim
    ev = st * (float(p["amp_ev"]) * rel + float(p["spec_w"]) * spec + fill)
    if str(params.get("remove_original", "off") or "off") == "on":
        # 单张图分不清固有色与光照：只压低频起伏，且只减新增光、不压到原图以下
        base = np.log(lum + 0.03)
        box = 2 * round(edge * 0.035) + 1
        for _ in range(3):
            base = cv2.blur(base, (box, box))
        ev = np.maximum(ev + np.clip((float(base.mean()) - base) * 0.35, -0.2, 0.2), 0.0)
    ev = np.clip(ev, 0.0, 1.5) * surface

    # ---- 7) 色温：只给新增光上色（受光面偏暖/冷），限幅保证三通道非负 ----
    kelvin = float(params.get("kelvin", 5500))
    warm = math.exp(0.0035 * (1e6 / kelvin - 1e6 / 5500.0))
    tw = math.log2(warm) if warm > 0 else 0.0
    tint = st * float(p["tint_w"]) * tw * rel * surface
    tint = np.clip(tint, -0.5 * ev, 0.5 * ev)
    ev_rgb = np.stack(
        [np.maximum(ev + tint, 0.0), ev, np.maximum(ev - tint, 0.0)], axis=-1
    ).astype(np.float32)

    dbg = {
        "shade_p5": float(np.percentile(shade[sel], 5)),
        "shade_p50": float(np.percentile(shade[sel], 50)),
        "shade_p95": float(np.percentile(shade[sel], 95)),
        "std": float(np.std(shade[sel])),
        "adapt": 1.0,
        "key_p5": float(np.percentile(rel[sel], 5)),
        "key_p95": float(np.percentile(rel[sel], 95)),
        "ev_p10": float(np.percentile(ev[sel], 10)),
        "ev_p50": float(np.percentile(ev[sel], 50)),
        "ev_p90": float(np.percentile(ev[sel], 90)),
        "fill": st * fill,
        "dim": dim,
        "sh_p95": float(np.percentile(sh, 95)),
        "ao_p95": float(np.percentile(ao, 95)),
        "spec_p95": float(np.percentile(spec, 95)),
        "size": (fw, fh),
    }
    return ev_rgb, dbg


# --------------------------------------------------------------------------- 人脸
def _g2(U, V, cu, cv, su, sv, amp):
    return (amp * np.exp(-(((U - cu) / su) ** 2 + ((V - cv) / sv) ** 2))).astype(np.float32)


def _seg_d(U, V, a, b):
    ab = b - a
    t = np.clip(((U - a[0]) * ab[0] + (V - a[1]) * ab[1]) / max(float(ab @ ab), 1e-8), 0.0, 1.0)
    dx = U - (a[0] + t * ab[0])
    dy = V - (a[1] + t * ab[1])
    return np.sqrt(dx * dx + dy * dy), t


def face_surface(U, V, L, p: dict) -> np.ndarray:
    """解析面部曲面高度场（单位：脸宽 W；U/V/L 都是相对眼中点按 W 归一化的坐标）。

    下颌 17 点给出每个高度的半宽 rx(v)，横向是余弦钟形截面、纵向是深度包络；
    再叠鼻梁/鼻尖/鼻翼/眉弓/眼窝/颧骨/嘴/下巴的局部凸起。所有项都是 C1 连续的
    解析函数 —— 高斯叠加会在掠射光下形成闭合等高线斑块，这里不会。
    """
    cx = 0.5 * (float(L[0, 0]) + float(L[16, 0]))
    jaw = L[0:17]
    yu = jaw[:, 1]
    xu = np.abs(jaw[:, 0] - cx)
    order = np.argsort(yu)
    yu, xu = yu[order], xu[order]
    ygrid = np.linspace(yu[0], yu[-1], 33)
    rx_ctrl = np.interp(ygrid, yu, xu)
    k = np.hanning(9)
    k /= k.sum()
    rx_ctrl = np.convolve(np.pad(rx_ctrl, 4, mode="edge"), k, mode="valid")
    v_top = float(L[27, 1]) - float(p["forehead_h"])
    v_bot = float(L[8, 1]) + float(p["chin_h"])
    ys = np.concatenate([[v_top, v_top * 0.5 + ygrid[0] * 0.5], ygrid])
    rxs = np.concatenate([[rx_ctrl[0] * 0.90, rx_ctrl[0] * 0.98], rx_ctrl])
    rx = np.interp(V, ys, rxs).astype(np.float32)
    rx = np.maximum(rx, 0.16)          # 下巴处 rx→0 会退化成竖线伪影
    u = U - cx
    t = np.clip(np.abs(u) / rx, 0.0, 1.0)
    bell = np.maximum(0.5 + 0.5 * np.cos(np.pi * t), 0.0) ** float(p["prof_pow"])
    tv = np.clip((V - v_top) / max(v_bot - v_top, 1e-3), 0.0, 1.0)
    Dv = float(p["D0"]) * (0.82 + 0.18 * np.sin(np.pi * tv))
    Dv *= 0.45 + 0.55 * np.maximum(np.sin(np.pi * tv), 0.0) ** 0.25
    h = Dv * bell
    d, tt = _seg_d(U, V, L[27], L[30])
    h += (float(p["nose_a0"]) + float(p["nose_a1"]) * tt) * np.exp(
        -((d / float(p["nose_sig"])) ** 2)
    )
    h += _g2(U, V, L[30, 0], L[30, 1], 0.060, 0.060, float(p["tip"]))
    for idx in (31, 35):
        h += _g2(U, V, L[idx, 0], L[idx, 1], 0.055, 0.050, float(p["wing"]))
    for a0, a1 in ((17, 21), (22, 26)):
        dm = np.full(U.shape, 1e9, np.float32)
        for a in range(a0, a1):
            dd, _ = _seg_d(U, V, L[a], L[a + 1])
            dm = np.minimum(dm, dd)
        h += float(p["brow"]) * np.exp(-((dm / float(p["brow_sig"])) ** 2))
    eLs = []
    for ids in (range(36, 42), range(42, 48)):
        e = L[list(ids)].mean(0)
        eLs.append(e)
        h -= _g2(U, V, e[0], e[1], 0.10, 0.065, float(p["socket"]))
    for e, nost in ((eLs[0], L[31]), (eLs[1], L[35])):
        c = 0.55 * e + 0.45 * nost
        sgn = 1.0 if c[0] >= 0 else -1.0
        h += _g2(U, V, c[0] + 0.08 * sgn, c[1] + 0.04, 0.15, 0.12, float(p["cheek"]))
    mc = L[48:60].mean(0)
    h += _g2(U, V, mc[0], mc[1], 0.15, 0.105, float(p["mouth"]))
    h += _g2(U, V, L[8, 0], L[8, 1], 0.11, 0.08, float(p["chin"]))
    # 下颌以下（脖子）不做面部几何：淡出到平面，避免中线出现竖向脊线
    chin_y = float(L[8, 1]) + 0.02
    fade = _sstep(chin_y + 0.04, chin_y - 0.015, V)
    h = h * fade
    return (h * float(p["height"])).astype(np.float32)


def landmarks_plausible(lm, bbox_roi) -> bool:
    """关键点是否可信（68×2、有限、落在检测框外扩 40% 内、五官上下顺序正确）。"""
    if lm is None:
        return False
    try:
        p = np.asarray(lm, np.float32)
    except Exception:  # noqa: BLE001
        return False
    if p.shape != (68, 2) or not np.isfinite(p).all():
        return False
    x1, y1, x2, y2 = (float(v) for v in bbox_roi)
    bw, bh = x2 - x1, y2 - y1
    if bw < 24 or bh < 24:
        return False
    if p[:, 0].min() < x1 - 0.40 * bw or p[:, 0].max() > x2 + 0.40 * bw:
        return False
    if p[:, 1].min() < y1 - 0.40 * bh or p[:, 1].max() > y2 + 0.40 * bh:
        return False
    iod = float(np.linalg.norm(p[36:42].mean(0) - p[42:48].mean(0)))
    face_h = float(np.linalg.norm(p[8] - p[27]))
    if iod < 0.12 * bw or face_h < 0.12 * bh:
        return False
    brow_y = float(p[17:27].mean(0)[1])
    eyes_y = 0.5 * (float(p[36:42].mean(0)[1]) + float(p[42:48].mean(0)[1]))
    mouth_y = float(p[48:60].mean(0)[1])
    chin_y = float(p[8, 1])
    return bool(brow_y < eyes_y < mouth_y < chin_y)


def _ramp_alpha(alpha, w, h):
    """6% 边界渐变坡道：ROI 贴回时边界 alpha 必为 0，不出现接缝。"""
    ramp_x = np.minimum(np.arange(w) / (0.06 * w), (w - 1 - np.arange(w)) / (0.06 * w))
    ramp_y = np.minimum(np.arange(h) / (0.06 * h), (h - 1 - np.arange(h)) / (0.06 * h))
    ramp = np.clip(np.minimum(ramp_y[:, None], ramp_x[None, :]), 0.0, 1.0).astype(np.float32)
    return (np.clip(alpha, 0.0, 1.0) * ramp).astype(np.float32)


def _face_eye_center(cls_map, bbox_roi):
    """光向锚点：双眼质心（同 relight.eye_center），解析失败退回检测框中心。"""
    try:
        from . import faceparse

        ids = (faceparse.IDX["l_eye"], faceparse.IDX["r_eye"], faceparse.IDX["eye_g"])
        ys, xs = np.nonzero(np.isin(cls_map, ids))
        if len(xs) >= 8:
            return float(xs.mean()), float(ys.mean())
    except Exception:  # noqa: BLE001 —— 解析缺类目时退回框中心
        pass
    x1, y1, x2, y2 = bbox_roi
    return (x1 + x2) / 2.0, (y1 + y2) / 2.0


def face_field(roi, cls_map, skin, bbox_roi, lm_roi, strength, light_dir, params=None):
    """单脸几何打光：返回 (ev [h,w] float32 或 None, alpha [h,w], dbg dict)。

    ROI 空间输入：roi 是 uint8 RGB（已含场景光），cls_map/skin 与 roi 同尺寸，
    bbox_roi 是检测框在 ROI 坐标里的 (x1,y1,x2,y2)，lm_roi 是 68 点（ROI 坐标）。
    缺皮肤区 / 缺关键点 / 关键点不可信 → 返回 (None, 全 0, {})，由调用方回落
    同口径的加法椭圆穹顶 `face_fallback_field`。
    """
    p = {**FACE, **(params or {})}
    h, w = cls_map.shape[:2]
    zero = np.zeros((h, w), np.float32)
    if lm_roi is None or not landmarks_plausible(lm_roi, bbox_roi):
        return None, zero, {}
    if np.asarray(roi).shape[:2] != (h, w):
        return None, zero, {}
    skinf = np.clip(np.asarray(skin, np.float32), 0.0, 1.0)
    if skinf.shape != (h, w):
        return None, zero, {}
    skinb = skinf > 0.5
    if not skinb.any():
        return None, zero, {}
    strength = float(np.clip(strength, 0.0, 1.6))
    if strength <= 1e-3:
        return None, zero, {}

    # 关键点 → 以眼中点为中心、脸宽 W 归一化的坐标
    Lp = np.asarray(lm_roi, np.float32)
    jaw_w = float(np.linalg.norm(Lp[16] - Lp[0]))
    eyeL = Lp[36:42].mean(0)
    eyeR = Lp[42:48].mean(0)
    iod = float(np.linalg.norm(eyeR - eyeL))
    faceH = float(np.linalg.norm(Lp[8] - Lp[27]))
    W = max(jaw_w, 2.75 * iod, 1.15 * faceH, 12.0)
    cx, cy = (eyeL[0] + eyeR[0]) * 0.5, (eyeL[1] + eyeR[1]) * 0.5
    Ln = (Lp - np.array([cx, cy], np.float32)) / W

    scale = min(1.0, float(p["grid"]) / max(h, w))
    gw, gh = max(8, int(round(w * scale))), max(8, int(round(h * scale)))
    du = (w / gw) / W
    dv = (h / gh) / W
    u0 = (0.5 * (w / gw) - cx) / W
    v0 = (0.5 * (h / gh) - cy) / W
    us = (u0 + np.arange(gw, dtype=np.float32) * du)[None, :]
    vs = (v0 + np.arange(gh, dtype=np.float32) * dv)[:, None]
    U = np.broadcast_to(us, (gh, gw)).astype(np.float32)
    V = np.broadcast_to(vs, (gh, gw)).astype(np.float32)

    H = face_surface(U, V, Ln, p)
    sig_g = max(1.0, float(p["h_sig"]) * W / (w / gw))
    H = cv2.GaussianBlur(H, (0, 0), sig_g)
    gx = cv2.Sobel(H, cv2.CV_32F, 1, 0, ksize=3) / (8.0 * du)
    gy = cv2.Sobel(H, cv2.CV_32F, 0, 1, ksize=3) / (8.0 * dv)
    lim = float(p["height_clip"])
    mag = np.hypot(gx, gy) + 1e-6
    fac = lim * np.tanh(mag / lim) / mag
    gx = gx * fac
    gy = gy * fac

    # 皮肤微法线（SFS）：只在皮肤掩码内做归一化模糊的 log 亮度梯度
    sm = np.clip(cv2.resize(skinf, (gw, gh), interpolation=cv2.INTER_AREA), 0.0, 1.0)
    sfs_w = float(p["sfs_w"])
    if sfs_w > 0:
        arr_l = roi.astype(np.float32)
        lum = (arr_l[..., 0] * 0.2126 + arr_l[..., 1] * 0.7152 + arr_l[..., 2] * 0.0722) / 255.0
        sm_l = cv2.resize(lum, (gw, gh), interpolation=cv2.INTER_AREA)
        sig_l = max(1.2, float(p["sfs_sig"]) * W / max(du * W, 1e-3))
        ll = np.log(sm_l + 0.03)
        mb = cv2.GaussianBlur(ll * sm, (0, 0), sig_l) / np.maximum(
            cv2.GaussianBlur(sm, (0, 0), sig_l), 1e-3
        )
        px = cv2.Sobel(mb, cv2.CV_32F, 1, 0, ksize=3) / (8.0 * du) * float(p["sfs_k"])
        py = cv2.Sobel(mb, cv2.CV_32F, 0, 1, ksize=3) / (8.0 * dv) * float(p["sfs_k"])
        pm = np.hypot(px, py)
        plim = 0.8
        pf = plim * np.tanh(pm / plim) / np.maximum(pm, 1e-6)
        gx = gx + sfs_w * px * pf
        gy = gy + sfs_w * py * pf
        mag2 = np.hypot(gx, gy)
        fac2 = lim * np.tanh(mag2 / lim) / np.maximum(mag2, 1e-6)
        gx = gx * fac2
        gy = gy * fac2

    nlen = np.sqrt(gx * gx + gy * gy + 1.0)
    nx, ny, nz = -gx / nlen, -gy / nlen, 1.0 / nlen

    # 光照：纯加法补光（参考 photo-flash）——只有受光面加光，无自阴影、无负 EV
    ux, uy = float(light_dir[0]), float(light_dir[1])
    m = float(p["light_m"])
    L = np.array([ux * m, uy * m, math.sqrt(max(1e-4, 1.0 - m * m))], np.float32)
    L /= float(np.linalg.norm(L))
    wrap = float(p["wrap"])
    ndl = nx * L[0] + ny * L[1] + nz * L[2]
    D = np.minimum(_fx._softplus((ndl + wrap) / (1.0 + wrap), 0.06), 1.0) ** float(p["diff_pow"])
    shade = D

    Hv = L + np.array([0.0, 0.0, 1.0], np.float32)
    Hv /= float(np.linalg.norm(Hv))
    ndh = np.clip(nx * Hv[0] + ny * Hv[1] + nz * Hv[2], 0.0, 1.0)
    sm_sharp = np.clip(
        cv2.GaussianBlur(sm.astype(np.float32), (0, 0), max(0.7, 0.008 * W / (w / gw))) * 1.25,
        0.0, 1.0,
    )
    spec = (ndh ** float(p["spec_pow"])).astype(np.float32) * sm_sharp

    # 椭圆软遮罩（把眼 / 眼镜 / 发边也纳入光照，避免只在皮肤上贴一块）
    x1, y1, x2, y2 = bbox_roi
    rx = max((x2 - x1) / 2.0, 6.0)
    ry = max((y2 - y1) / 2.0, 6.0)
    bcx, bcy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    gxw = ((np.arange(gw, dtype=np.float32) + 0.5) * (w / gw) - bcx) / rx
    gyw = ((np.arange(gh, dtype=np.float32) + 0.5) * (h / gh) - bcy) / ry
    r = np.sqrt(gxw[None, :] ** 2 + gyw[:, None] ** 2)
    bm = _sstep(float(p["ov_out"]), float(p["ov_in"]), r) * float(p["mask_gain"])
    bm = np.clip(bm, 0.0, 1.0).astype(np.float32)

    sel = sm > 0.5
    if not sel.any():
        sel = bm > 0.3
    if not sel.any():
        return None, zero, {}
    std = float(np.std(shade[sel]))
    arrf = roi.astype(np.float32)
    lum255 = arrf[..., 0] * 0.2126 + arrf[..., 1] * 0.7152 + arrf[..., 2] * 0.0722
    med_l = float(np.median(lum255[skinb]))
    dim = 1.0 - _sstep(75.0, 150.0, med_l)
    st = strength
    fill = st * (float(p["fill_base"]) + float(p["fill_dark"]) * dim)
    sw = float(p["spec_w"]) * st
    pos = np.clip(shade, 0.0, 1.0)
    ev = bm * (st * float(p["amp_ev"]) * pos + fill) + sw * spec
    ev = np.clip(ev, 0.0, 1.4)

    def _up(a):
        return cv2.resize(a.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)

    alpha = _ramp_alpha(_up(bm), w, h)

    dbg = {
        "W": W,
        "shade_std": std,
        "key_p5": float(np.percentile(pos[sel], 5)),
        "key_p95": float(np.percentile(pos[sel], 95)),
        "sh_mean": 0.0,
        "spec_max": float(spec.max()),
        "ev_min": float(ev.min()),
        "ev_max": float(ev.max()),
        "dim": dim,
        "alpha_frac": float((alpha > 0.5).mean()),
    }
    return _up(ev), alpha, dbg


def face_fallback_field(roi, cls_map, skin, bbox_roi, strength, light_dir, params=None):
    """无关键点时的加法椭圆穹顶光场：返回 (ev [h,w] 或 None, alpha, dbg)。

    与 `face_field` 同一加法口径：椭圆穹顶法线只提供受光面分布与高光，
    不乘性压暗、不做自阴影、EV 恒 ≥ 0；缺关键点时同样只叠加新增光。
    """
    p = {**FACE, **(params or {})}
    h, w = cls_map.shape[:2]
    zero = np.zeros((h, w), np.float32)
    skinf = np.clip(np.asarray(skin, np.float32), 0.0, 1.0)
    strength = float(np.clip(strength, 0.0, 1.6))
    if skinf.shape != (h, w) or not (skinf > 0.5).any() or strength <= 1e-3:
        return None, zero, {}

    scale = min(1.0, float(p["grid"]) / max(h, w))
    gw, gh = max(8, int(round(w * scale))), max(8, int(round(h * scale)))
    cx, cy = _face_eye_center(cls_map, bbox_roi)
    x1, y1, x2, y2 = bbox_roi
    rx, ry = max((x2 - x1) / 2.0, 6.0), max((y2 - y1) / 2.0, 6.0)
    us = (np.arange(gw, dtype=np.float32) + 0.5) * (w / gw) - 0.5
    vs = (np.arange(gh, dtype=np.float32) + 0.5) * (h / gh) - 0.5
    NX = ((us - cx) / rx)[None, :]
    NY = ((vs - cy) / ry)[:, None]
    r2 = NX * NX + NY * NY
    r = np.sqrt(r2)
    nz0 = np.sqrt(np.clip(1.0 - 0.72 * r2, 0.06, 1.0))
    inv = 1.0 / np.sqrt(r2 + nz0 * nz0 + 1e-6)
    nx, ny, nz = NX * inv, NY * inv, nz0 * inv

    m = float(p["light_m"])
    ux, uy = float(light_dir[0]), float(light_dir[1])
    L = np.array([ux * m, uy * m, math.sqrt(max(1e-4, 1.0 - m * m))], np.float32)
    L /= float(np.linalg.norm(L))
    ndl = nx * L[0] + ny * L[1] + nz * L[2]
    wrap = float(p["wrap"])
    D = np.minimum(_fx._softplus((ndl + wrap) / (1.0 + wrap), 0.06), 1.0) ** float(p["diff_pow"])
    Hv = L + np.array([0.0, 0.0, 1.0], np.float32)
    Hv /= float(np.linalg.norm(Hv))
    ndh = np.clip(nx * Hv[0] + ny * Hv[1] + nz * Hv[2], 0.0, 1.0)
    spec = (ndh ** float(p["spec_pow"])).astype(np.float32)

    bm = np.clip(
        _sstep(float(p["ov_out"]), float(p["ov_in"]), r) * float(p["mask_gain"]),
        0.0, 1.0,
    )
    arrf = roi.astype(np.float32)
    lum255 = arrf[..., 0] * 0.2126 + arrf[..., 1] * 0.7152 + arrf[..., 2] * 0.0722
    med_l = float(np.median(lum255[skinf > 0.5]))
    dim = 1.0 - _sstep(75.0, 150.0, med_l)
    st = strength
    fill = st * (float(p["fill_base"]) + float(p["fill_dark"]) * dim)
    raw = bm * (st * float(p["amp_ev"]) * np.clip(D, 0.0, 1.0) + fill) + float(p["spec_w"]) * st * spec
    # 无关键点时没有真实曲面高光形状：EV 用 tanh 软饱和（上限 1.0）避免高光吹爆
    ev = np.tanh(raw).astype(np.float32)
    out = cv2.resize(ev, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    alpha = _ramp_alpha(cv2.resize(bm, (w, h), interpolation=cv2.INTER_LINEAR), w, h)
    dbg = {
        "ev_min": float(ev.min()),
        "ev_max": float(ev.max()),
        "spec_max": float(spec.max()),
        "dim": dim,
        "alpha_frac": float((alpha > 0.5).mean()),
    }
    return out, alpha, dbg


def face_light_roi(roi, cls_map, skin, bbox_roi, lm_roi, strength, light_dir):
    """单脸打光入口：有关键点走几何曲面，缺关键点走同口径加法椭圆穹顶。"""
    ev, alpha, _dbg = face_field(roi, cls_map, skin, bbox_roi, lm_roi, strength, light_dir)
    if ev is None:
        ev, alpha, _dbg = face_fallback_field(
            roi, cls_map, skin, bbox_roi, strength, light_dir
        )
    if ev is None:
        return np.asarray(roi, dtype=np.uint8).copy(), alpha
    return compose_u8(roi, ev), alpha


# --------------------------------------------------------------------------- 合成
def _compose_cpu(rgb_u8: np.ndarray, ev_rgb: np.ndarray) -> np.ndarray:
    """CPU 参考合成：sRGB 解码 → ×2^EV → headroom 软肩 → sRGB 编码（分块）。"""
    h, w = rgb_u8.shape[:2]
    if ev_rgb.shape[:2] != (h, w):
        evf = cv2.resize(ev_rgb, (w, h), interpolation=cv2.INTER_LINEAR)
    else:
        evf = ev_rgb
    out = np.empty((h, w, 3), np.uint8)
    for region in _fx._tiles(h, w):
        lin = _fx._DECODE[rgb_u8[region]]
        delta = np.exp2(evf[region]) - 1.0
        dmax = delta.max(axis=-1, keepdims=True)
        peak = lin.max(axis=-1, keepdims=True)
        peak_eff = np.minimum(peak * 1.06, 1.0)
        c_need = np.maximum((peak_eff * (1.0 + dmax) - 1.0) / np.maximum(dmax, 1e-6), 0.0)
        lin = lin * (1.0 + delta) / (1.0 + delta * c_need)
        out[region] = _fx._encode(lin.astype(np.float32))
    return out


def compose_u8(rgb_u8: np.ndarray, ev_rgb: np.ndarray) -> np.ndarray:
    """把 EV 场合成到 uint8 RGB 上：优先 GPU（WGSL），否则 CPU 参考实现。"""
    rgb = np.ascontiguousarray(rgb_u8, dtype=np.uint8)
    if rgb.ndim != 3 or rgb.shape[2] < 3:
        raise ValueError(f"compose_u8 期望 (H,W,3) RGB，收到 {rgb.shape}")
    rgb = rgb[..., :3]
    ev = np.ascontiguousarray(ev_rgb, dtype=np.float32)
    if ev.ndim == 2:
        ev = ev[..., None]
    if ev.ndim == 3 and ev.shape[2] == 1:
        ev = np.repeat(ev, 3, axis=2)   # 人脸层只给标量 EV
    if ev.ndim != 3 or ev.shape[2] != 3:
        raise ValueError(f"compose_u8 期望 EV 场 (fh,fw,3)，收到 {ev.shape}")
    try:
        from .gpu import relight_engine as _gpu

        gpu_out = _gpu.apply_ev_u8(rgb, ev)
        if gpu_out is not None:
            return gpu_out
    except Exception:  # noqa: BLE001 —— GPU 只是加速项，任何异常都回落 CPU
        pass
    return _compose_cpu(rgb, ev)


def relight(img: Image.Image, near: np.ndarray, params: dict) -> Image.Image:
    """场景打光入口（与 depth_effects.relight 同签名）：光照场 + 合成（+ 可选太阳光辉）。"""
    strength = float(params.get("intensity", 0.8))
    if strength <= 0:
        return img
    rgb = np.ascontiguousarray(np.asarray(img.convert("RGB"), dtype=np.uint8))
    h, w = rgb.shape[:2]
    near = np.asarray(near, np.float32)
    if near.shape != (h, w):
        near = cv2.resize(near, (w, h), interpolation=cv2.INTER_LINEAR)
    ev_rgb, _dbg = scene_field(rgb, near, params)
    out = compose_u8(rgb, ev_rgb)
    if str(params.get("_glow", "off") or "off") != "off":
        kelvin = float(params.get("kelvin", 5500))
        warm = math.exp(0.0035 * (1e6 / kelvin - 1e6 / 5500.0))
        tint = np.array([warm, 1.0, 1.0 / warm], dtype=np.float32)
        tint /= float(tint @ _LUMA)
        out = _fx._sun_glow(out, rgb, strength, tint, near, params.get("_subject_mask"))
    return Image.fromarray(out)


__all__ = [
    "FACE",
    "SCENE",
    "compose_u8",
    "face_fallback_field",
    "face_field",
    "face_light_roi",
    "face_surface",
    "landmarks_plausible",
    "relight",
    "scene_field",
]
