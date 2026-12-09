import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
from PIL import Image
from ai_studio import film_engine, film_styles, film_render

IMG = os.path.join(os.environ["USERPROFILE"], "Downloads", "mmexport1795966843695.jpg")
img = Image.open(IMG).convert("RGB")
arr = np.asarray(img, dtype=np.uint8)
print("size", arr.shape, arr.dtype)

# stats
t=time.perf_counter(); stats = film_engine.analyze(arr); print("analyze", int((time.perf_counter()-t)*1000),"ms")

vision_style="provia_base"
engine, recipe = film_styles.resolve(vision_style, "auto")
print("engine", engine)

p = film_engine.adapt_params(recipe, stats["features"])
p.setdefault("skin_protect",0.0); p.setdefault("s_curve",1.0)

# lin decode
t=time.perf_counter(); lin=film_engine.decode_u8(arr); print("decode_u8", int((time.perf_counter()-t)*1000),"ms")

# build/get LUT timing (first call may build)
t=time.perf_counter(); flat=film_engine.film_lut(p, 1.0, 0.0); print("film_lut(build-or-hit)", int((time.perf_counter()-t)*1000),"ms", flat.shape)
t=time.perf_counter(); flat=film_engine.film_lut(p, 1.0, 0.0); print("film_lut(hit)", int((time.perf_counter()-t)*1000),"ms")

# lookup timing
t=time.perf_counter(); y=film_engine._lookup(lin, flat); print("_lookup", int((time.perf_counter()-t)*1000),"ms", y.shape)

# full render_lut
t=time.perf_counter(); out,_=film_engine.render_lut(arr, recipe, stats); print("render_lut", int((time.perf_counter()-t)*1000),"ms")

# grain timing
t=time.perf_counter(); g=film_engine.add_grain(y, 0.12, 0); print("add_grain", int((time.perf_counter()-t)*1000),"ms")

# full film_render.apply as used by local_film
t=time.perf_counter()
o,_=film_render.apply(arr, {"style":"provia_base","engine":"auto","strength":0.3,"grain":0.0,"vignette":0.0}, lut_file_path=None, seed=0, stats=stats)
print("film_render.apply(strength=0.3)", int((time.perf_counter()-t)*1000),"ms")
