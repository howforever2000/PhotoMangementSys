import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
from PIL import Image
from ai_studio import film_engine, film_styles

IMG = os.path.join(os.environ["USERPROFILE"], "Downloads", "mmexport1795966843695.jpg")
arr = np.asarray(Image.open(IMG).convert("RGB"), dtype=np.uint8)
stats = film_engine.analyze(arr)
eng, recipe = film_styles.resolve("provia_base", "auto")
p = film_engine.adapt_params(recipe, stats["features"])
p.setdefault("skin_protect", 0.0); p.setdefault("s_curve", 1.0)
print("halation", p["halation"], "grain", p["grain"], "skin_protect", p["skin_protect"])

def tm(name, fn):
    t=time.perf_counter(); r=fn(); print(f"{name:20s} {int((time.perf_counter()-t)*1000):6d}ms"); return r

lin = tm("decode_u8", lambda: film_engine.decode_u8(arr))
g = 1.0 + (stats["wb_gains"]-1.0)*stats["wb_strength"]
lin = np.clip(lin * g.astype(np.float32), 0, None)
exp_scale,_ = tm("exposure_for", lambda: film_engine.exposure_for(lin, stats["features"], float(p.get("ev_bias",0.0)), float(p.get("exp_norm",0.80))))
lin2 = tm("add_halation", lambda: film_engine.add_halation(lin, float(p["halation"])))
flat = film_engine.film_lut(p, exp_scale, 0.0)
y = tm("_lookup", lambda: film_engine._lookup(lin2, flat))
y = tm("add_grain", lambda: film_engine.add_grain(y, float(p["grain"]), 0))
out = tm("clip_astype", lambda: np.clip(y*255.0+0.5,0,255).astype(np.uint8))
