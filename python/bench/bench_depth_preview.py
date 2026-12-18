"""Run from repo root: python python/bench/bench_depth_preview.py covers/cover.jpg --runs 10

One fresh worker per effect. Measures the Python part only; use the workbench timer for UI.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


def worker(image: str, op: str, runs: int) -> dict:
    t0 = perf_counter()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ai_studio import preview
    from PIL import Image
    import onnxruntime as ort

    imports = perf_counter() - t0
    # Isolate the JPEG cache. Each render also changes a slider to avoid output memoization.
    elapsed = []
    with TemporaryDirectory() as tmp:
        os.environ["LUMA_PREVIEW_CACHE_DIR"] = tmp
        for i in range(runs + 1):
            params = {"azimuth": 45 + i * 0.2} if op == "scene_relight" else {"focus": 30 + i * 0.1}
            plan = {"steps": [{"op": op, "params": params}]}
            start = perf_counter()
            result = preview.render(image, plan=plan, max_edge=1024)
            elapsed.append(round((perf_counter() - start) * 1000, 1))
            if result["dropped"] or result["warnings"] or result.get("cached") or not result["image"]:
                raise RuntimeError(f"Invalid preview: {result['warnings']}")
    with Image.open(image) as src:
        size = src.size
    return dict(op=op, source=size, preview=[result["width"], result["height"]],
                ort=ort.__version__, available=ort.get_available_providers(),
                import_ms=round(1000 * imports, 1), cold_ms=elapsed[0], warm_runs=runs,
                warm_median_ms=round(statistics.median(elapsed[1:]), 1),
                warm_p95_ms=sorted(elapsed[1:])[math.ceil(.95 * runs) - 1],
                max_ms=max(elapsed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jpeg", type=Path)
    parser.add_argument("--runs", type=int, default=10)
    effects = ("scene_relight", "depth_bokeh")
    parser.add_argument("--op", choices=effects)
    args = parser.parse_args()
    if not args.jpeg.is_file() or not 1 <= args.runs <= 300:
        parser.error("Specify a JPEG and 1..300 warm renders")
    if args.op:
        with redirect_stdout(sys.stderr):
            report = worker(str(args.jpeg.resolve()), args.op, args.runs)
        print(json.dumps(report))
        sys.exit(int(report["max_ms"] > 5000))
    codes = [subprocess.call([sys.executable, __file__, str(args.jpeg), "--runs", str(args.runs),
                              "--op", name]) for name in effects]
    sys.exit(int(any(codes)))
