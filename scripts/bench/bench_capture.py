"""Capture stage timings (no input injection). Run with tandem's .venv python."""
from __future__ import annotations

import io
import statistics as st
import time

from PIL import Image

from tandem import capture as cap

N = 25


def stats(xs):
    xs = sorted(xs)
    return st.median(xs), xs[min(len(xs) - 1, int(len(xs) * 0.9))]


def timeit(fn, n=N):
    fn()
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    return stats(out)


def row(name, r):
    print(f"{name:42s} med {r[0]:7.1f} ms  p90 {r[1]:7.1f} ms")


scr = cap.MssScreen()
mon = scr.select_monitor_primary()
print("monitor", mon.width, mon.height)

row("grab (mss + BGRX->RGB)", timeit(lambda: scr._grab_rgb(mon)))
raw_t = timeit(lambda: scr._sct().grab({"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height}))
row("  mss.grab only", raw_t)
raw = scr._sct().grab({"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height})
row("  to-PIL frombytes BGRX", timeit(lambda: Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")))
img = scr._grab_rgb(mon)
row("signature_of(full)", timeit(lambda: cap.signature_of(img)))
row("full_rgb tobytes", timeit(img.tobytes))

for edge in (1280, 1024, 800):
    k = edge / max(img.size)
    size = (round(img.width * k), round(img.height * k))
    r_ds = timeit(lambda: img.resize(size, cap._DOWNSCALE_RESAMPLE, reducing_gap=cap._DOWNSCALE_GAP))
    row(f"downscale to {size[0]}x{size[1]} (BILINEAR gap2)", r_ds)
    small = img.resize(size, cap._DOWNSCALE_RESAMPLE, reducing_gap=cap._DOWNSCALE_GAP)
    for q in (70, 55):
        def enc(q=q):
            b = io.BytesIO()
            small.save(b, "JPEG", quality=q, optimize=False)
            return b.getvalue()
        r = timeit(enc)
        b = io.BytesIO(); small.save(b, "JPEG", quality=q)
        row(f"  jpeg q{q} @{edge}  ({len(b.getvalue())/1024:.0f} KB)", r)
    # reduce() alternative (box filter, integer factor) for comparison
    row(f"  alt: draft-style img.reduce(2) then resize", timeit(lambda: img.reduce(2).resize(size, Image.Resampling.BILINEAR)))
    for q in (70, 55):
        s2 = cap.MssScreen(max_edge=edge, jpeg_quality=q)
        s2.select_monitor_primary()
        row(f"capture() total edge{edge} q{q}", timeit(s2.capture))

# wait_settled on idle screen
for qs in (0.3,):
    ts, grabs = [], []
    n_grabs = []
    for _ in range(8):
        calls = {"n": 0}
        orig = scr._grab
        def counting(m, orig=orig, calls=calls):
            calls["n"] += 1
            return orig(m)
        scr._grab = counting
        t = time.perf_counter()
        f, settled = scr.wait_settled(quiet_s=qs, timeout_s=1.5)
        ts.append((time.perf_counter() - t) * 1000)
        n_grabs.append(calls["n"])
        scr._grab = orig
    r = stats(ts)
    print(f"wait_settled(0.3,1.5): med {r[0]:.0f} ms p90 {r[1]:.0f} ms  grabs median {st.median(n_grabs)} (settled={settled})")
