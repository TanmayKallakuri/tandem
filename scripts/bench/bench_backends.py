"""Per-frame grab latency: mss vs dxcam vs windows-capture. Run with the throwaway benchvenv python.
Captures only; never injects input."""
from __future__ import annotations

import statistics as st
import sys
import threading
import time


def stats(xs):
    xs = sorted(xs)
    return st.median(xs), xs[min(len(xs) - 1, int(len(xs) * 0.9))]


def report(name, xs, extra=""):
    if not xs:
        print(f"{name:45s} no frames {extra}")
        return
    m, p = stats(xs)
    print(f"{name:45s} med {m:7.1f} ms  p90 {p:7.1f} ms  n={len(xs)} {extra}")


def bench_mss(n=30):
    import mss
    with mss.MSS() as s:
        m = s.monitors[1]
        s.grab(m)
        xs = []
        for _ in range(n):
            t = time.perf_counter(); r = s.grab(m); xs.append((time.perf_counter() - t) * 1000)
        report("mss grab (BGRA bytes, 2560x1600)", xs, str(r.size))
        from PIL import Image
        xs = []
        for _ in range(n):
            t = time.perf_counter(); r = s.grab(m); Image.frombytes("RGB", r.size, r.bgra, "raw", "BGRX"); xs.append((time.perf_counter() - t) * 1000)
        report("mss grab + PIL", xs)


def bench_dxcam(n=30):
    try:
        import dxcam
    except Exception as e:
        print("dxcam import failed:", e); return
    try:
        cam = dxcam.create(output_color="BGRA")
    except Exception as e:
        print("dxcam create failed:", e); return
    print("dxcam output", cam.width, cam.height)
    # 1) pull-mode grab(): returns None when nothing changed since last frame
    xs, nones = [], 0
    for _ in range(n * 3):
        t = time.perf_counter(); f = cam.grab(); dt = (time.perf_counter() - t) * 1000
        if f is None:
            nones += 1
        else:
            xs.append(dt)
        time.sleep(0.02)
    report("dxcam grab() (frames with new content)", xs, f"None-returns={nones}/{n*3} (None = screen unchanged)")
    # 2) capture thread + get_latest_frame: always returns last frame
    cam.start(target_fps=60)
    time.sleep(0.5)
    xs = []
    for _ in range(n):
        t = time.perf_counter(); f = cam.get_latest_frame(); xs.append((time.perf_counter() - t) * 1000)
        time.sleep(0.02)
    report("dxcam start()+get_latest_frame()", xs, f"shape={None if f is None else f.shape}")
    cam.stop()
    del cam


def bench_wgc(n=30):
    try:
        from windows_capture import WindowsCapture, Frame, InternalCaptureControl
    except Exception as e:
        print("windows-capture import failed:", e); return
    stamps = []
    lat = []
    done = threading.Event()
    try:
        cap = WindowsCapture(cursor_capture=False, draw_border=False, monitor_index=1)
    except Exception as e:
        print("windows-capture create failed:", e); return

    @cap.event
    def on_frame_arrived(frame: Frame, ctl: InternalCaptureControl):
        t0 = time.perf_counter()
        buf = frame.frame_buffer  # numpy BGRA copy
        lat.append((time.perf_counter() - t0) * 1000)
        stamps.append(time.perf_counter())
        if len(lat) == 1:
            print("wgc frame", frame.width, frame.height, buf.shape)
        if len(lat) >= n:
            ctl.stop()

    @cap.event
    def on_closed():
        done.set()

    t0 = time.perf_counter()
    ctl = cap.start_free_threaded()
    # time to first frame (session startup cost)
    while not stamps and time.perf_counter() - t0 < 5:
        time.sleep(0.005)
    first = (stamps[0] - t0) * 1000 if stamps else float("nan")
    done.wait(8)
    try:
        ctl.stop()
    except Exception:
        pass
    print(f"wgc startup->first frame: {first:.0f} ms; frames received {len(stamps)}")
    report("wgc frame_buffer read (copy to numpy)", lat[1:])


if __name__ == "__main__":
    which = sys.argv[1:] or ["mss", "dxcam", "wgc"]
    if "mss" in which: bench_mss()
    if "dxcam" in which: bench_dxcam()
    if "wgc" in which: bench_wgc()
