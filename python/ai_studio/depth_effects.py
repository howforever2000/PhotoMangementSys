"""单张照片的 2.5D 打光与景深。near 是已对齐、近 1 远 0 的相对逆深度。

只能用可见表面估计法线、遮挡与弥散圈。保留原 RGB 的细节，不推测被遮住的内容。
所有颜色的乘法、卷积和插值均在线性光空间进行。
"""
from __future__ import annotations

import math

import cv2
import numpy as np
from PIL import Image


def _transfer_tables():
    s = np.linspace(0, 1, 256, dtype=np.float32)
    linear = np.where(s <= 0.04045, s / 12.92, ((s + 0.055) / 1.055) ** 2.4)
    x = np.linspace(0, 1, 65536, dtype=np.float32)
    srgb = np.where(x <= 0.0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - 0.055)
    return linear, np.rint(srgb * 255).astype(np.uint8)


_DECODE, _ENCODE = _transfer_tables()
_TILE = 768


def _encode(linear: np.ndarray) -> np.ndarray:
    np.clip(linear, 0, 1, out=linear)
    return _ENCODE[np.rint(linear * 65535).astype(np.uint16)]


def _tiles(height, width):
    for y in range(0, height, _TILE):
        for x in range(0, width, _TILE):
            yield np.s_[y:min(y + _TILE, height), x:min(x + _TILE, width)]


def _sample(field, xs, ys):
    """按全图像素中心重采样局部，避免为大图展开整张浮点增益图。"""
    return cv2.remap(field, *np.meshgrid(xs, ys), cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def _shadow(z, lx, ly, lz, relief):
    """沿屏幕内光线取样。越过光线的深度差产生遮挡，远处的半影更宽。


    面光源半影：对光源盘取主方向 ± 两个抖动方向各走一遍，三路遮挡平均 ——
    影子接触处三路都挡（硬），边缘只有部分方向挡（软），影缘出现自然渐变带，
    物体不再被「刀刃阴影」钉在地上。抖动角 4° ≈ 太阳 0.5° 视直径的放大版，
    半影带宽度肉眼可见但不会把投影糊掉。
    """
    occ = _shadow_ray(z, lx, ly, lz, relief)
    for ang in (0.07, -0.07):  # ≈ ±4°
        ca, sa = math.cos(ang), math.sin(ang)
        occ += _shadow_ray(z, lx * ca - ly * sa, lx * sa + ly * ca, lz, relief)
    return occ * (1.0 / 3.0)


def _shadow_ray(z, lx, ly, lz, relief):
    """单方向的光线步进遮挡（原 _shadow 主体）。"""
    h, w = z.shape
    edge = max(h, w)
    projection = math.hypot(lx, ly)
    occ = np.zeros_like(z)
    if projection < 1e-4:
        return occ
    # 接近正面时光线很快越过最前表面。背光时只允许实际更近的表面投影，
    # 避免整个平面被自身遮住。屏幕外没有证据，不补采样。
    slope = max(lz, 0.0) / (projection * relief)
    reach = min(edge * 0.22, 1.0 / max(slope, 1e-6))
    for dist in np.linspace(1, reach, min(32, int(reach))):
        dx, dy = round(dist * lx / projection), round(dist * ly / projection)
        if abs(dx) >= w or abs(dy) >= h:
            break
        y0, y1 = max(0, -dy), min(h, h - dy)
        x0, x1 = max(0, -dx), min(w, w - dx)
        blocker = z[y0 + dy:y1 + dy, x0 + dx:x1 + dx] - z[y0:y1, x0:x1]
        blocker -= 0.018 + dist * slope
        blocker /= 0.045 + dist * 0.7 / edge
        np.minimum(blocker, 1.0, out=blocker)
        blocker *= 1 - (dist / reach) ** 2
        dest = occ[y0:y1, x0:x1]
        np.maximum(dest, blocker, out=dest)
    return cv2.GaussianBlur(occ, (0, 0), max(0.7, edge * 0.003))


def _ambient_occlusion(near, size, edge):
    """屏幕空间环境光遮蔽（SSAO）：凹角、缝隙、物体接地处的低频压暗。


    与光向无关的几何暗部 —— 真实照片里墙角、树冠下、物体贴地处总有一圈「光进不来」
    的暗带，缺了它物体就「浮」在场景上。实现：8 方向短程步进找邻近遮挡，
    遮挡物比受光点近得越多、越密集，AO 越强；只取低频（大高斯），不碰纹理。
    强度保守（最大 -0.16），天空区由调用方的 surface 掩码统一压掉。
    """
    z = cv2.resize(near, size, interpolation=cv2.INTER_AREA)
    z = cv2.GaussianBlur(z, (0, 0), max(1.0, 0.004 * edge))
    h, w = z.shape
    reach = max(4, int(edge * 0.03))
    occ = np.zeros((h, w), np.float32)
    dirs = 8
    for k in range(dirs):
        ang = (k / dirs) * 2.0 * math.pi
        dx, dy = math.cos(ang), math.sin(ang)
        for dist in (reach * 0.4, reach * 0.75, reach):
            sx, sy = int(round(dx * dist)), int(round(dy * dist))
            if abs(sx) >= w or abs(sy) >= h:
                continue
            y0, y1 = max(0, -sy), min(h, h - sy)
            x0, x1 = max(0, -sx), min(w, w - sx)
            neighbor = z[y0 + sy:y1 + sy, x0 + sx:x1 + sx]
            # 近邻比当前点「近」超过带宽 → 该方向有遮挡；比例随距离衰减
            blocked = np.maximum(neighbor - z[y0:y1, x0:x1] - 0.01, 0.0)
            occ[y0:y1, x0:x1] += blocked * (1.0 - dist / (reach * 1.2))
    occ /= dirs * 0.35
    occ = np.clip(occ, 0.0, 1.0)
    # 只取低频：AO 是「缝里的暗」，高频部分属于纹理，交给原图
    return cv2.GaussianBlur(occ, (0, 0), max(3.0, 0.012 * edge))


def _sky_mask(near, size, edge):
    """防自然光：天空 / 远景平滑区掩码（0=天空，1=表面）。

    为什么需要：深度模型把天空推到最远，但天空在自己的区域内是**平坦的远景**，
    既没有可感表面朝向（法线是深度量化噪声），也不该接收投影与表面明暗 ——
    对它做 2.5D 表面打光只会产生假明暗（技术方案 v4 §2 列举的失败模式，
    当时把天空掩膜删了，本函数把它以更稳的口径补回来）。

    判定口径（不依赖 RGB 颜色，纯深度几何，单测可造）：
      - 「远」：near < 远景阈值（全景深度分位数的低段）；
      - 「平」：局部深度起伏小（远景区域内 GaussianBlur 前后差 < 0.004），
        天空 / 白墙 / 水面都是这个形态；远景中真实有结构的建筑、山体起伏大，不误伤。
    两者同时满足才判天空；只远不平（远处建筑）仍正常受光。
    """
    small = cv2.resize(near, size, interpolation=cv2.INTER_AREA)
    # 深度无动态范围（合成均匀图 / 纯色墙面特写）时没有「远近」可言，
    # 全图按正常表面处理 —— 防护只在确有近远景分层时启用。
    p10, p60 = np.percentile(small, [10, 60])
    if p60 - p10 < 0.08:
        return np.ones(size[::-1], np.float32)
    # 以中位数为基准：天空 / 远景明显低于画面「典型」深度。不能用低分位做基准 ——
    # 天空占画面很大时 p10 本身就落在天空里，切线会低于天空值导致漏判。
    far_cut = np.percentile(small, 50) * 0.5
    far = small < max(far_cut, 0.02)
    if not far.any():
        return np.ones(size[::-1], np.float32)
    # 「平」用局部梯度而不是平滑残差：高斯残差对波长 ≫ σ 的缓变结构（远山、大建筑
    # 的立面）几乎为 0，会把它们误判成天空。先 9×9 均值抑制深度噪点再求梯度：
    # 真正常量平面（天空 / 水面 / 白墙）梯度≈0（量化噪声 2e-4/px 量级），
    # 缓变真实结构（每 px 2.5e-3 的远山立面）也不会掉进阈值以下。
    pre = cv2.blur(small, (9, 9))
    gx = cv2.Sobel(pre, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(pre, cv2.CV_32F, 0, 1, ksize=3)
    grad = np.maximum(np.abs(gx), np.abs(gy)) * (1.0 / 8.0)
    flat = grad < 0.0008
    sky = (far & flat).astype(np.float32)
    # 形态学闭 + 大羽化：让边界渐变过渡，避免天空边缘出现硬接缝
    k = max(3, int(edge * 0.02) | 1)
    sky = cv2.morphologyEx(sky, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
    sky = cv2.GaussianBlur(sky, (0, 0), max(2.0, 0.012 * edge))
    return (1.0 - sky).astype(np.float32)


def _softplus(x, k: float = 0.05) -> np.ndarray:
    """平滑 softplus：给明暗交界一条连续渐近，消掉 max(0,·) 的硬折点。"""
    y = x / k
    return np.where(y > 30.0, x, k * np.log1p(np.exp(np.minimum(y, 30.0)))).astype(np.float32)


def _coherent_mix(fields: np.ndarray, z: np.ndarray, mix) -> np.ndarray:
    """深度一致邻域平滑：只在相近深度层内混合（权重按 |Δz|/z 指数衰减）。

    法线来自低分辨率相对深度，量化噪声会在头发、衣领等陡变处切成块状明暗；
    8 邻域按深度一致加权平均把噪声块揉开，同时用边缘复制避免 np.roll 跨图
    边界把对侧亮度卷到边缘。mix 可为标量或每通道权重（光场 2 通道 + 天空
    染色 3 通道共用同一组权重，只算一遍指数）。
    """
    squeeze = fields.ndim == 2
    f = fields[..., None].astype(np.float32, copy=False) if squeeze else fields.astype(np.float32, copy=False)
    h, w, c = f.shape
    m = np.asarray(mix, np.float32)
    if m.ndim == 0:
        m = np.full(c, float(m), np.float32)
    if c == 1:
        m = np.full(1, float(m[0]), np.float32)
    pf = np.pad(f, ((1, 1), (1, 1), (0, 0)), mode="edge")
    zf = np.asarray(z, np.float32)
    pz = np.pad(zf, 1, mode="edge")
    acc = f.copy()
    wsum = np.ones((h, w), np.float32)
    denom = 0.06 * np.maximum(zf, 0.04)
    for dy, dx, w0 in ((0, 1, 1.0), (0, -1, 1.0), (1, 0, 1.0), (-1, 0, 1.0),
                       (1, 1, 0.5), (1, -1, 0.5), (-1, 1, 0.5), (-1, -1, 0.5)):
        fq = pf[1 + dy:1 + dy + h, 1 + dx:1 + dx + w, :]
        zq = pz[1 + dy:1 + dy + h, 1 + dx:1 + dx + w]
        wgt = w0 * np.exp(-np.abs(zq - zf) / denom)
        acc += wgt[..., None] * fq
        wsum += wgt
    out = f + (acc / wsum[..., None] - f) * m[None, None, :]
    out = out.astype(np.float32)
    return out[..., 0] if squeeze else out


def _subject_mask_field(raw, size, edge):
    """人物掩码 → 光场分辨率 + 膨胀羽化（只用于压制场景光在人物区的过冲）。"""
    if raw is None:
        return None
    try:
        sm = np.nan_to_num(np.asarray(raw, np.float32), nan=0.0, posinf=1.0, neginf=0.0)
        if sm.ndim != 2 or sm.size == 0 or float(sm.max()) < 1e-3:
            return None
        sm = cv2.resize(sm, size, interpolation=cv2.INTER_AREA)
        sm = np.clip(sm, 0.0, 1.0)
        k = max(3, int(round(0.045 * edge)) | 1)
        sm = cv2.dilate(sm, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
        sm = cv2.GaussianBlur(sm, (0, 0), max(2.0, 0.012 * edge))
        return np.clip(sm, 0.0, 1.0).astype(np.float32)
    except Exception:  # noqa: BLE001 —— 掩码异常按无主体处理
        return None


def _light_field(rgb, near, params):
    """在限制分辨率的高度场上求环境光修正与有色方向光分量。

    自然感关键（相对旧实现）：
      - 深度先平滑（0.0045×长边）且法线坡度 tanh 软限幅：低分辨率深度噪声不再
        在发丝/衣领处生成随机陡坡 → 去掉块状分层与轮廓亮边；
      - 漫反射带 wrap 0.28 + softplus 连续过渡，环境光随阴影/AO 平缓变化；
      - direct / ambient / 天空染色做「深度一致邻域平滑」，只混合同深度层；
      - 人物掩码区衰减场景直射/环境/高光/染色，避免场景强光把人脸推成死白，
        人物明暗交给 `_subject_face_light` 的柔和方向增益场。
    """
    h, w = near.shape
    scale = min(1.0, 1024 / max(h, w))
    size = max(1, round(w * scale)), max(1, round(h * scale))
    edge = max(size)
    fw, fh = size
    z = cv2.resize(near, size, interpolation=cv2.INTER_AREA)
    z = cv2.GaussianBlur(z, (0, 0), max(0.7, 0.0045 * edge))
    # x 向右、y 向下、z 朝相机。相对深度缺少真实尺度，用长边的 18% 作高度范围。
    az = math.radians(float(params.get("azimuth", 45)))
    el = math.radians(float(params.get("elevation", 35)))
    lx, ly, lz = math.sin(az) * math.cos(el), -math.sin(el), math.cos(az) * math.cos(el)
    relief = 0.18 * edge
    nx = cv2.Sobel(z, cv2.CV_32F, 1, 0, scale=-relief / 8)
    ny = cv2.Sobel(z, cv2.CV_32F, 0, 1, scale=-relief / 8)
    # 坡度软限幅：陡峭处渐近 2.2 而不是无限放大；既保留大起伏方向感，又不让
    # 深度量化噪声做出正对光源的假高光面。
    mag = np.hypot(nx, ny)
    lim = 2.2
    fac = lim * np.tanh(mag / lim) / np.maximum(mag, 1e-6)
    nx = nx * fac
    ny = ny * fac
    nz = 1 / np.sqrt(1 + nx * nx + ny * ny)
    ndotl = (nx * lx + ny * ly + lz) * nz
    # wrap + softplus：明暗交界平滑过渡，背光面保留柔和环境底而不是硬 0 折点。
    wrap = 0.28
    diffuse = _softplus((ndotl + wrap) / (1.0 + wrap), 0.05)
    diffuse = np.minimum(diffuse, 1.0) ** 0.85
    # 高光带：只信连续表面，深度断层处的 spec 用梯度衰减压掉。
    spec = np.clip((ndotl - 0.5) / 0.5, 0.0, 1.0) ** 2
    grad_mag = np.abs(cv2.Sobel(z, cv2.CV_32F, 1, 0, ksize=3)) + np.abs(
        cv2.Sobel(z, cv2.CV_32F, 0, 1, ksize=3)
    )
    grad_thr = np.percentile(grad_mag, 85) + 1e-6
    edge_damp = np.clip(1.0 - grad_mag / (grad_thr * 1.2), 0.0, 1.0)
    spec *= edge_damp
    diffuse *= 0.78 + 0.22 * edge_damp
    diffuse += 0.55 * max(0.0, -lz) * (1 - nz) ** 2
    # 遮挡图只负责低频明暗，可在半分辨率步进。
    occl_size = max(1, fw // 2), max(1, fh // 2)
    small = cv2.resize(z, occl_size, interpolation=cv2.INTER_AREA)
    shadow = _shadow(small, lx, ly, lz, 0.18 * max(occl_size))
    shadow = cv2.resize(shadow, size)
    surface = _sky_mask(near, size, edge)
    ao = _ambient_occlusion(near, size, edge)
    # 距离衰减：太阳建模成「有限远的光」。主体（深度高分位）全额受光，
    # 远景按 (z_subject / z) 的 0.8 次幂衰减到约 65% —— 近景/远景拉开一档亮度层次。
    z_subject = float(np.percentile(z, 75))
    falloff = np.power(np.clip(z_subject / np.maximum(z, 1e-4), 0.0, 1.0), 0.8)
    falloff = 0.65 + 0.35 * falloff
    sm = _subject_mask_field(params.get("_subject_mask"), size, edge)
    shadow_eff = shadow * (1.0 - 0.65 * sm) if sm is not None else shadow
    direct = (1.15 * diffuse + 0.35 * spec) * (1 - 0.8 * shadow_eff) * surface * (1.0 - 0.35 * ao) * falloff
    ambient = (-0.18 - 0.14 * shadow - 0.16 * ao) * surface
    if sm is not None:
        direct *= 1.0 - 0.45 * sm
        ambient *= 1.0 - 0.70 * sm
    # 天空色环境光：亮部靠画面自身天色染色，天空区本身由 surface 归零不受影响。
    sky_sel = surface < 0.2
    dye = None
    if sky_sel.any():
        sky_rgb = cv2.resize(rgb, size, interpolation=cv2.INTER_AREA)
        sky_mean = sky_rgb[sky_sel].mean(axis=0) / 255.0
        sky_lin = np.where(
            sky_mean <= 0.04045, sky_mean / 12.92, ((sky_mean + 0.055) / 1.055) ** 2.4
        ).astype(np.float32)
        sky_lin = sky_lin / max(float(sky_lin @ np.array([0.2126, 0.7152, 0.0722], np.float32)), 1e-4)
        sky_lin = np.clip(sky_lin / np.max(sky_lin), 0.0, 1.6).astype(np.float32)
        dye = (0.06 * np.clip(diffuse.max() - diffuse, 0.0, 1.0))[..., None] * sky_lin[None, None, :]
        if sm is not None:
            dye = dye * (1.0 - 0.5 * sm)[..., None]
        dye = (dye * surface[..., None]).astype(np.float32)
    if dye is not None:
        stack = np.concatenate([ambient[..., None], direct[..., None], dye], axis=-1)
        mixed = _coherent_mix(stack, z, np.array([0.55, 0.55, 0.275, 0.275, 0.275], np.float32))
        mixed *= surface[..., None]
        ambient, direct, dye = mixed[..., 0], mixed[..., 1], mixed[..., 2:5]
    else:
        stack = np.concatenate([ambient[..., None], direct[..., None]], axis=-1)
        mixed = _coherent_mix(stack, z, 0.55)
        mixed *= surface[..., None]
        ambient, direct = mixed[..., 0], mixed[..., 1]
    if params.get("remove_original", "off") == "on":
        # 单张图分不清物体固有色与光照。仅削弱低频明暗起伏，保留细节和黑位。
        small_rgb = cv2.resize(rgb, size, interpolation=cv2.INTER_AREA)
        base = np.log(8.0 + cv2.cvtColor(small_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32))
        box = 2 * round(edge * 0.035) + 1
        for _ in range(3):
            base = cv2.blur(base, (box, box))
        ambient = ambient + np.clip((base.mean() - base) * 0.40, -0.15, 0.25) * surface
    if dye is not None:
        return cv2.merge((
            np.ascontiguousarray(ambient, np.float32),
            np.ascontiguousarray(direct, np.float32),
            np.ascontiguousarray(dye[..., 0], np.float32),
            np.ascontiguousarray(dye[..., 1], np.float32),
            np.ascontiguousarray(dye[..., 2], np.float32),
        ))
    return cv2.merge((
        np.ascontiguousarray(ambient, np.float32),
        np.ascontiguousarray(direct, np.float32),
    ))


def _sun_glow(out: np.ndarray, orig: np.ndarray, strength: float, tint: np.ndarray,
              near=None, subject_mask=None) -> np.ndarray:
    """太阳光辉（sun bloom）：「太阳光感」最直接的视觉线索 —— 被新光照亮的受光面
    发一圈暖光。只对**新光显著提亮**的区域起光（added = lum(out) − lum(orig) 门限）：
    天空与原图固有高光（防自然光保护区，delta≈0）不发光、逐像素不变。
    `subject_mask`（人物 / 主体，非空时）：辉光**避开人物区域** —— 人脸提亮后
    辉光扩散到发际/背景会形成一圈脸周光晕（用户反馈「人物脸有光晕感」的根因），
    人物边界外的背景辉光照常。
    辉光是低频信号，在 ≤512 低分辨率上算，再按全分辨率 tile 贴回。
    """
    h, w = out.shape[:2]
    edge = max(h, w)
    scale = min(1.0, 512.0 / edge)
    sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
    lum_w = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
    lin_out = cv2.LUT(cv2.resize(out, (sw, sh), interpolation=cv2.INTER_AREA), _DECODE)
    lin_orig = cv2.LUT(cv2.resize(orig, (sw, sh), interpolation=cv2.INTER_AREA), _DECODE)
    lum_out = lin_out @ lum_w
    lum_orig = lin_orig @ lum_w
    added = np.maximum(lum_out - lum_orig, 0.0)
    # 近饱和像素（峰值已 ≥0.93）既不叠辉光也不向外发光 —— 视觉上本就在截断区，
    # 叠了会让通道间出现 1 级灰阶抖动；而且「亮脸向暗发际扩散」正是脸周光晕的来源。
    peak_out = lin_out.max(axis=-1)
    near_sat = np.clip((0.93 - peak_out) / 0.12, 0.0, 1.0)
    # 暗场景也能出辉光：门限按线性亮度低段设置（sRGB 45 提到 80 的 added≈0.05 即起光）
    hl = np.clip((added - 0.012) / 0.10, 0.0, 1.0) * np.clip((lum_out - 0.03) / 0.22, 0.0, 1.0)
    hl = hl * near_sat
    if float(hl.max()) < 0.02:
        return out
    sigma = max(2.0, min(sw, sh) * 0.05)
    glow = cv2.GaussianBlur(hl, (0, 0), sigma)
    glow *= near_sat
    if subject_mask is not None:
        # 人物区域不发光、也不叠辉光：人脸被提亮后辉光扩散到发际/背景会形成
        # 一圈「脸周光晕」（非自然）。人物边界由 subject_analysis 羽化，过渡平滑。
        try:
            sm = cv2.resize(
                np.asarray(subject_mask, np.float32), (sw, sh), interpolation=cv2.INTER_AREA
            )
            glow *= 1.0 - np.clip(sm, 0.0, 1.0)
        except Exception:  # noqa: BLE001 —— 掩码异常按无主体处理
            pass
    if near is not None:
        # 深度断层（山脊线 / 楼边）不发光：那里 added 常因法线噪声尖峰，辉光会把
        # 轮廓描成一圈白边。按 near 梯度衰减，只留连续受光面上的柔光。
        z_small = cv2.resize(near.astype(np.float32), (sw, sh), interpolation=cv2.INTER_AREA)
        g = np.abs(cv2.Sobel(z_small, cv2.CV_32F, 1, 0, ksize=3)) + np.abs(
            cv2.Sobel(z_small, cv2.CV_32F, 0, 1, ksize=3)
        )
        thr = float(np.percentile(g, 88)) + 1e-6
        glow *= np.clip(1.0 - g / (thr * 1.5), 0.0, 1.0)
    alpha = min(0.35, 0.14 * float(strength))
    glow_rgb = glow[..., None] * (tint * alpha)[None, None, :]
    if float(glow.max()) < 1e-4:
        return out
    res = np.empty_like(out)
    for region in _tiles(h, w):
        ys, xs = region
        gx = (np.arange(xs.start, xs.stop, dtype=np.float32) + 0.5) * (sw / w) - 0.5
        gy = (np.arange(ys.start, ys.stop, dtype=np.float32) + 0.5) * (sh / h) - 0.5
        g = _sample(glow_rgb, gx, gy)
        lin = cv2.LUT(out[region], _DECODE)
        lin += g
        res[region] = _encode(lin)
    return res

def relight(img: Image.Image, near: np.ndarray, params: dict) -> Image.Image:
    """对线性 RGB 乘以低频光照增益（中低调全额、峰值像素收敛到物理上限 1/peak），
    黑位保留、色温只作用于新光源。"""
    strength = float(params.get("intensity", 0.8))
    if strength <= 0:
        return img
    rgb = np.asarray(img)
    h, w = near.shape
    field = _light_field(rgb, near, params)
    # 以 5500 K 为中性，按倒色温差近似红蓝比例，再归一化亮度。
    kelvin = float(params.get("kelvin", 5500))
    warm = math.exp(0.0035 * (1e6 / kelvin - 1e6 / 5500))
    tint = np.array([warm, 1.0, 1.0 / warm], dtype=np.float32)
    tint /= tint @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
    # 冷暖分离：受光面按色温偏暖/冷，阴影（ambient 负值）往反方向微偏 ——
    # 暖阳下影子偏冷蓝、冷光下影子偏暖，是「太阳光」色彩上的标志性对比。
    amb_tint = (1.0 + (tint - 1.0) * (-0.35)).astype(np.float32)
    out = np.empty_like(rgb)
    for region in _tiles(h, w):
        if field.shape[:2] == (h, w):
            light = field[region]
        else:
            ys, xs = region
            x = (np.arange(xs.start, xs.stop, dtype=np.float32) + 0.5) * (field.shape[1] / w) - 0.5
            y = (np.arange(ys.start, ys.stop, dtype=np.float32) + 0.5) * (field.shape[0] / h) - 0.5
            light = _sample(field, x, y)
        # 通道拆分必须显式：0=ambient(标量)、1=direct(标量)、2:5=天空染色 RGB。
        # 不能用 light[..., 1:]（5 通道时会带上 dye 一起乘 tint）。
        delta = strength * (light[..., 0:1] * amb_tint + light[..., 1:2] * tint)
        if light.shape[-1] > 2:
            # 通道 2:5 是天空色环境光染色的 R/G/B（已含 surface 掩码与羽化）
            delta = delta + strength * light[..., 2:5]
        linear = cv2.LUT(rgb[region], _DECODE)
        peak = np.maximum(np.maximum(linear[..., 0], linear[..., 1]), linear[..., 2])
        # 高光软肩：收敛因子取「刚好不溢出」的解析解（最亮通道顶格 sRGB 255），
        # peak_eff 提前 6% 进入收敛 —— 渐变带从 ~sRGB 240 开始，饱和附近有平滑过渡
        # 而不是突然钉死。**三通道统一一个 c**（按最激进通道求解）—— 逐通道收敛会
        # 让 RGB 比例随亮度漂移破坏单调性（色相偏移）。中低调 c≤0 → 全额增益：
        # 旧公式对全区间收敛，delta=0.4 在 peak=0.2 的中间调也被打 76 折，
        # 是照片端「光影感弱」的另一半根因。
        dmax = delta.max(axis=-1, keepdims=True)
        peak_eff = np.minimum(peak * 1.06, 1.0)[..., None]
        c_need = np.maximum((peak_eff * (1.0 + dmax) - 1.0) / np.maximum(dmax, 1e-6), 0.0)
        linear *= (1.0 + delta) / (1.0 + delta * c_need)
        out[region] = _encode(linear)
    # 太阳光辉：新光照亮的高光向周围扩散暖光（天空/固有不发光，见 _sun_glow）。
    # `_glow` 是内部开关（不进 catalog）：单测测纯色调曲线（单调/软肩）时关掉，
    # 管线参数经 norm_params 过滤，线上始终默认 on。
    if str(params.get("_glow", "on")) != "off":
        out = _sun_glow(out, rgb, strength, tint, near, params.get("_subject_mask"))
    return Image.fromarray(out)


def _aperture_kernel(radius, hexagon):
    """亚像素覆盖率抗锯齿。六边形为外接圆半径相同的正六边形。"""
    n = 2 * math.ceil(radius) + 1
    x = np.abs((np.arange(n * 6, dtype=np.float32) + 0.5) / 6 - n / 2)
    y = x[:, None]
    if hexagon:
        inside = (y <= radius * math.sqrt(3) / 2) & (x + y / math.sqrt(3) <= radius)
    else:
        inside = x * x + y * y <= radius * radius
    kernel = inside.reshape(n, 6, n, 6).mean(axis=(1, 3), dtype=np.float32)
    return kernel / kernel.sum()


def _layer_weight(coc, left, center, right):
    """相邻两个半径的权重相加为 1，焦点两侧的同半径不共享颜色。"""
    weight = np.minimum((coc - left) / (center - left), (right - coc) / (right - center))
    return np.maximum(weight, 0, out=weight)


_COVERAGE_EPS = 1.0 / 64.0


def _coc(near, mask, focus, scale):
    """弥散圈半径场：深度差 × 长边标定；mask 非空时主体向 0 收敛。

    主循环与分层卷积必须共用这一个口径 —— 源像素属于哪一层、目标像素按哪一层
    混合，两边不一致就会出现「没有任何像素属于该层」的空层。
    """
    coc = (near - focus) * scale
    if mask is not None:
        coc *= 1.0 - mask
    return coc


def _blur_layer(rgb, near, mask, region, bounds, focus, scale, hexagon):
    """预乘图层蒙版后再降采样和卷积，避免背景沾上前景色。按全图对齐采样网格。

    源像素的层归属与 `bokeh` 主循环同一份 `_coc`（含主体掩码）。旧实现这里用
    未加掩码的深度重算 CoC：掩码羽化带上目标像素按掩码后的 CoC 选了中间层，
    而孔径内没有任何像素属于该层，覆盖率与颜色同时为 0 —— 整条羽化带被写成
    纯黑（创意工坊里人物头部周围的黑色拱门）。
    """
    ys, xs = region
    h, w = near.shape
    radius = abs(bounds[1])
    stride = 1
    while radius / stride > 8:
        stride *= 2
    kernel = _aperture_kernel(radius / stride, hexagon)
    pad = kernel.shape[0] // 2 + 1
    x0 = max(0, xs.start // stride - pad) * stride
    y0 = max(0, ys.start // stride - pad) * stride
    x1 = min(w, (math.ceil(xs.stop / stride) + pad) * stride)
    y1 = min(h, (math.ceil(ys.stop / stride) + pad) * stride)
    sw, sh = math.ceil((x1 - x0) / stride), math.ceil((y1 - y0) / stride)
    layer = np.empty((sh, sw, 4), np.float32)
    # 大半径只在小图卷积。分条生成小图，避免整张全尺寸 RGBA 浮点图常驻。
    rows = max(1, _TILE ** 2 // (sw * stride ** 2))
    for row in range(0, sh, rows):
        count = min(rows, sh - row)
        start = y0 + row * stride
        src = np.s_[start:min(y1, start + count * stride), x0:x1]
        coc = _coc(near[src], None if mask is None else mask[src], focus, scale)
        weight = _layer_weight(coc, *bounds)
        premul = cv2.LUT(rgb[src], _DECODE)
        premul *= weight[..., None]
        block = cv2.merge((*cv2.split(premul), weight))
        if stride > 1:
            bottom, right = count * stride - block.shape[0], sw * stride - block.shape[1]
            if bottom or right:
                block = cv2.copyMakeBorder(block, 0, bottom, 0, right, cv2.BORDER_REPLICATE)
            block = cv2.resize(block, (sw, count), interpolation=cv2.INTER_AREA)
        layer[row:row + count] = block
    cv2.filter2D(layer, -1, kernel, dst=layer, borderType=cv2.BORDER_REPLICATE)
    if stride == 1:
        return layer[ys.start - y0:ys.stop - y0, xs.start - x0:xs.stop - x0]
    x = (np.arange(xs.start - x0, xs.stop - x0, dtype=np.float32) + 0.5) / stride - 0.5
    y = (np.arange(ys.start - y0, ys.stop - y0, dtype=np.float32) + 0.5) / stride - 0.5
    return _sample(layer, x, y)


def bokeh(img: Image.Image, near: np.ndarray, params: dict, subject_mask=None) -> Image.Image:
    """以有符号弥散圈半径插值相邻景深层，焦平面逐像素保留原图。

    `subject_mask`（主体识别保护，[H,W] float32 0~1）：1 = 主体人物。它只做两件事，
    不改变「该多虚」（虚化强度仍由深度决定）：

      1. 掩码内像素的 CoC 在分层卷积里向 0 收敛 —— 人物的颜色不参与背景的虚化层，
         背景不会被人物的深色「蹭」出一圈暗边；
      2. 最后按掩码把原图合成回结果 —— 人物与羽化带内侧字节级保锐，羽化带上
         虚化强度线性过渡，不产生硬边。

    深度已经把主体判在焦点上时两者自然一致；深度误判（人物与背景同深度）时
    掩码兜底，避免「人脸被虚化」。
    """
    strength = float(params.get("strength", 1))
    if strength <= 0:
        return img
    aperture = float(params.get("aperture", 2.8))
    focus = 1.0 - float(params.get("focus", 30)) / 100.0
    hexagon = params.get("shape", "circle") == "hexagon"
    h, w = near.shape
    # 薄透镜近似：弥散圈半径正比于逆深度差、反比于光圈值。
    # 深度无物理单位，用长边标定，预览与导出保持相对尺寸一致。
    scale = max(h, w) * 0.06 * strength / aperture
    levels = [1.0]
    while levels[-1] < scale:
        levels.append(levels[-1] * 1.7)
    levels.append(levels[-1] * 1.7)
    levels = [-x for x in reversed(levels)] + [0.0] + levels
    rgb = np.asarray(img)
    out = np.empty_like(rgb)
    if subject_mask is not None:
        try:
            if subject_mask.shape != (h, w):
                subject_mask = cv2.resize(
                    subject_mask, (w, h), interpolation=cv2.INTER_LINEAR
                )
            subject_mask = np.clip(subject_mask, 0.0, 1.0).astype(np.float32)
        except Exception:  # noqa: BLE001 —— 掩码形状异常时按无保护处理
            subject_mask = None
    for region in _tiles(h, w):
        ys, xs = region
        coc = (near[region] - focus) * scale
        low, high = coc.min(), coc.max()
        sharp = cv2.LUT(rgb[region], _DECODE)
        acc = np.zeros((*coc.shape, 3), dtype=np.float32)
        for bounds in zip(levels, levels[1:], levels[2:]):
            left, center, right = bounds
            if right <= low or left >= high:
                continue
            weight = _layer_weight(coc, *bounds)
            x, y, tw, th = cv2.boundingRect((weight > 0).view(np.uint8))
            if not tw:
                continue
            roi = np.s_[y:y + th, x:x + tw]
            dest = np.s_[ys.start + y:ys.start + y + th, xs.start + x:xs.start + x + tw]
            if center == 0:
                acc[roi] += sharp[roi] * weight[roi][..., None]
                continue
            layer = _blur_layer(rgb, near, subject_mask, dest, bounds, focus, scale, hexagon)
            # 用本层实际覆盖率归一化后，按目标像素的连续 CoC 混合。
            alpha = layer[..., 3]
            # 归一化只在孔径内确有本层像素时可信：深度断层与主体羽化带的陡梯度上，
            # 目标像素的 CoC 会落在「邻居没人属于」的层，layer[..., :3] 与 alpha
            # 同时趋 0 —— 直接相除再乘权重就是一片纯黑。覆盖率不足时退回目标像素
            # 自身的颜色（虚化本就是加权平均，不能凭空写出比原图更暗的像素）。
            trust = np.minimum(alpha * (1.0 / _COVERAGE_EPS), 1.0)[..., None]
            color = layer[..., :3] / np.maximum(alpha, 1e-6)[..., None]
            color *= trust
            color += sharp[roi] * (1.0 - trust)
            acc[roi] += color * weight[roi][..., None]
        if subject_mask is not None:
            # 归一化卷积会让边界两侧互相渗色：主体必须由原图按掩码合成回来。
            m = subject_mask[region][..., None]
            acc *= 1.0 - m
            acc += sharp * m
        out[region] = _encode(acc)
    return Image.fromarray(out)

