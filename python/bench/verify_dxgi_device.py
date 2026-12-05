"""独立端口起一个 sidecar，验证「DML 绑到哪块显卡」+ classify_batch 是否 500（换机器/装机后的现场自检）。

用法（仓库根目录下）：python python/bench/verify_dxgi_device.py [port] [K=V ...]
  · port    默认 18766
  · K=V     额外环境变量（例如 VCR_DML_DEVICE_ID=0 模拟「只认显式指定」的机器）
"""
import json, os, sqlite3, subprocess, sys, time
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PYDIR = os.path.dirname(HERE)                      # <repo>/python
ROOT = os.path.dirname(PYDIR)                      # <repo>
PORT = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 18766
DB = r"C:\Users\Administrator\AppData\Roaming\com.photomanagementsys.app\photos.db"

env = dict(os.environ, VCR_PORT=str(PORT), PYTHONIOENCODING="utf-8")
for kv in sys.argv[1:]:
    if "=" in kv:
        k, v = kv.split("=", 1)
        env[k] = v
print("extra env:", {k: v for k, v in env.items() if k.startswith("VCR_") and k != "VCR_PORT"})

proc = subprocess.Popen(
    [os.path.join(PYDIR, ".venv-vcr", "Scripts", "python.exe"), "server.py"],
    cwd=PYDIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
)
base = f"http://127.0.0.1:{PORT}"
try:
    for _ in range(180):
        try:
            if requests.get(f"{base}/health", timeout=2).ok:
                break
        except Exception:
            pass
        if proc.poll() is not None:
            print("sidecar 退出")
            sys.exit(1)
        time.sleep(1)
    else:
        print("等不到 /health")
        sys.exit(1)

    h = requests.get(f"{base}/health", timeout=10).json()
    dml = h.get("gpu", {}).get("dml", {})
    print("dml:", json.dumps({k: dml.get(k) for k in ("device_id", "adapter", "reason")},
                             ensure_ascii=False))

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    paths = [r[0] for r in con.execute(
        "SELECT path FROM photo_content_scan WHERE person_count > 0 ORDER BY path LIMIT 32")]
    bad = 0
    t0 = time.perf_counter()
    for i in range(0, len(paths), 8):
        chunk = paths[i:i + 8]
        try:
            r = requests.post(f"{base}/classify_batch", json={"paths": chunk}, timeout=180)
        except Exception as e:
            print("EXC", e); bad += len(chunk); continue
        if r.status_code != 200:
            bad += len(chunk)
            print(f"  chunk {i // 8} HTTP {r.status_code}: {r.text[:200]}")
        else:
            errs = [x for x in r.json().get("results", []) if "error" in x]
            for x in errs:
                print(f"  项内错误: {x.get('error')[:120]}")
            bad += len(errs)
    dt = time.perf_counter() - t0
    print(f"32 张 / 4 批 · {dt:.1f}s · 失败 {bad} 张")
    h2 = requests.get(f"{base}/health", timeout=10).json()
    print("sessions:", h2.get("gpu", {}).get("sessions"))
    print("accel.dml:", json.dumps(requests.get(f"{base}/accel", timeout=10).json().get("dml", {}),
                                   ensure_ascii=False)[:160])
finally:
    try:
        requests.post(f"{base}/shutdown", timeout=5)
    except Exception:
        pass
    time.sleep(1)
    if proc.poll() is None:
        proc.kill()
    out = proc.stdout.read() if proc.stdout else b""
    text = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
    print("--- sidecar 输出（末尾 16 行）---")
    print("\n".join(text.splitlines()[-16:]))

