import sys, time, os, io
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image
from ai_studio import preview, recipecatalog, pipeline
from ai_studio.logutil import log

IMG = os.path.join(os.environ["USERPROFILE"], "Downloads", "mmexport1795966843695.jpg")

def bench(recipe, max_edge):
    plan = recipecatalog.apply_overrides(recipe, None)
    local_plan, dropped, warnings = preview._local_only(plan)
    ready_plan, _, _ = recipecatalog.drop_unready(local_plan)
    t0 = time.perf_counter()
    src = preview._load_source(IMG)
    t_load = (time.perf_counter() - t0) * 1000
    full_res = preview._requires_full_res(ready_plan, max_edge)
    exec_src = src if full_res else preview._fit_long_edge(src, max_edge)
    t_resize = (time.perf_counter() - t0) * 1000 - t_load
    events = []
    t1 = time.perf_counter()
    out = pipeline.execute_plan(exec_src, ready_plan, None, on_step=events.append, log_tag=None)
    t_exec = (time.perf_counter() - t1) * 1000
    fitted = preview._fit_long_edge(out, max_edge) if full_res else out
    t2 = time.perf_counter()
    url = preview._jpeg_data_url(fitted)
    t_jpeg = (time.perf_counter() - t2) * 1000
    total = (time.perf_counter() - t0) * 1000
    print(f"[{recipe} maxEdge={max_edge}] src={src.width}x{src.height} exec={exec_src.width}x{exec_src.height} out={fitted.width}x{fitted.height}")
    print(f"   load={t_load:.0f}ms resize={t_resize:.0f}ms exec={t_exec:.0f}ms jpeg={t_jpeg:.0f}ms total={total:.0f}ms url={len(url)/1e6:.2f}MB")
    for ev in events:
        if ev.get("status") in ("done", "failed", "skipped"):
            print(f"     - {ev.get('op'):16s} {ev.get('ms')}ms {ev.get('status')}")
    return total

if __name__ == "__main__":
    print("image:", IMG, os.path.getsize(IMG), "bytes")
    for recipe in ("clear", "film"):
        bench(recipe, 0)
