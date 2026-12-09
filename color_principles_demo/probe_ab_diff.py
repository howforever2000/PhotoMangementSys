"""对比「经典纪实 vs 电影青橙」改造前/改造后的区分度（ΔE），验证拉开程度。"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

PHOTOS = {
    "sunset": r"prototype\grade_lab\samples\login_sunset.jpg",
    "night": r"prototype\grade_lab\samples\night_city.jpg",
    "face": r"prototype\grade_lab\samples\face_adele.png",
}

# 改造前旧配方（cc_chrome / teal_orange）
OLD_CC = {
    "gamma": 2.52, "knee": 0.810, "shoulder": 1.75, "fog": 0.005,
    "crosstalk": 0.036, "ch_gamma": (0.950, 1.000, 1.060), "ch_pivot": (0.00, 0.00, 0.01),
    "sat": 0.96, "sat_hi": 0.58, "vibrance": 0.22, "s_base": 1.34,
    "chroma": [(0, 1.00), (60, 0.96), (120, 0.90), (180, 0.86), (240, 0.84), (300, 0.90)],
    "hue_shift": [(15, 12), (55, -8), (90, -4), (130, 11), (205, -11), (250, -20), (290, -21), (335, -6)],
    "hue_strength": 1.20,
    "shadow_tint": (-0.008, 0.002, 0.005), "high_tint": (0.015, 0.009, -0.009),
    "halation": 0.06, "grain": 0.055, "pivot": 0.16, "ev_bias": 0.04,
    "skin_protect": 0.50, "color_look": 0.35, "exp_norm": 0.50,
    "primary_keep": 0.16, "complement": 0.16,
    "tone_shading": {"shadow": (5.0, 0.04), "mid": (0.0, 0.06), "high": (-4.0, -0.06)},
}
OLD_TO = {
    "gamma": 2.62, "knee": 0.790, "shoulder": 1.85, "fog": 0.008,
    "crosstalk": 0.040, "ch_gamma": (1.010, 1.000, 0.985), "ch_pivot": (0.01, 0.00, -0.01),
    "sat": 0.98, "sat_hi": 0.48, "vibrance": 0.10, "s_base": 1.36,
    "chroma": [(0, 1.06), (40, 1.10), (70, 1.04), (94, 1.06), (134, 0.84), (180, 0.94), (196, 1.08), (240, 1.10), (280, 0.90), (302, 0.96), (324, 0.70), (350, 0.92)],
    "hue_shift": [(0, 12), (40, 10), (70, 4), (94, 0), (134, -26), (180, -8), (196, 0), (240, -18), (302, -42), (324, -10), (350, 6)],
    "hue_strength": 1.00,
    "shadow_tint": (-0.014, 0.008, 0.022), "high_tint": (0.036, 0.010, -0.022),
    "halation": 0.14, "grain": 0.050, "pivot": 0.16, "ev_bias": 0.02,
    "skin_protect": 0.72, "color_look": 0.85, "exp_norm": 0.50,
    "primary_keep": 0.26, "complement": 0.22,
    "tone_shading": {"shadow": (-4.0, 0.10), "mid": (0.0, 0.02), "high": (-6.0, -0.05)},
}


def load(path, edge=900):
    im = Image.open(os.path.join(ROOT, path)).convert("RGB")
    w, h = im.size
    m = max(w, h)
    if m > edge:
        im = im.resize((max(1, int(w * edge / m)), max(1, int(h * edge / m))), Image.LANCZOS)
    return np.asarray(im, np.uint8)


def lab(u8):
    return film_engine._rgb01_to_lab(u8.astype(np.float32) / 255.0)


def dE(a, b):
    la, lb = lab(a), lab(b)
    return float(np.sqrt(((la - lb) ** 2).sum(-1)).mean())


def render(src, rec):
    film_engine._FILM_LUT_CACHE.clear()
    o, _ = film_engine.render_lut(src, rec, film_engine.analyze(src), seed=0)
    return o


print(f"{'photo':10s} {'旧ΔE(CC vs TO)':>16s} {'新ΔE(CC vs TO)':>16s} {'提升':>8s}")
for pname, ppath in PHOTOS.items():
    src = load(ppath)
    old = dE(render(src, OLD_CC), render(src, OLD_TO))
    new = dE(render(src, film_styles.RECIPES["cc_chrome"]), render(src, film_styles.RECIPES["teal_orange"]))
    print(f"{pname:10s} {old:16.2f} {new:16.2f} {new-old:+8.2f}")
