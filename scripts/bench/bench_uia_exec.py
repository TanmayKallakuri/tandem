"""UIA latency + executor overhead with DryRunDriver. No input injected. Run with tandem .venv."""
from __future__ import annotations

import asyncio
import os
import statistics as st
import time

from tandem import actions as act
from tandem import capture as cap
from tandem.config import GuardianConfig
from tandem.contracts import ReviewDecision, SessionState
from tandem.control import Control
from tandem.executor import Executor, ExecutorSettings
from tandem.guardian import Guardian
from tandem.inputs import DryRunDriver
from tandem.inspect import UiaInspector


def stats(xs):
    xs = sorted(xs)
    return st.median(xs), xs[min(len(xs) - 1, int(len(xs) * 0.9))]


def timeit(fn, n=20):
    fn()
    out = []
    for _ in range(n):
        t = time.perf_counter(); fn(); out.append((time.perf_counter() - t) * 1000)
    m, p = stats(out)
    return m, p


ins = UiaInspector()
fg = ins.foreground()
hwnd = ins.foreground_hwnd()
b = fg.bounds or (0, 0, 2560, 1600)
c = ((b[0] + b[2]) // 2, (b[1] + b[3]) // 2)
print("fg bounds size", b[2] - b[0], b[3] - b[1])
for name, fn in (("foreground()", ins.foreground), ("foreground_hwnd()", ins.foreground_hwnd),
                 ("focused()", ins.focused), ("target_at(fg center)", lambda: ins.target_at(c))):
    m, p = timeit(fn)
    print(f"UIA {name:24s} med {m:7.1f} ms p90 {p:7.1f} ms")
outs = []
for _ in range(8):
    t = time.perf_counter()
    o = ins.outline(max_nodes=150, to_frame=lambda p: p)
    outs.append((time.perf_counter() - t) * 1000)
print(f"UIA outline(150)           med {stats(outs)[0]:7.1f} ms p90 {stats(outs)[1]:7.1f} ms  ({len(o.splitlines())} lines)")


class Rev:
    async def ask(self, review, step, *, countdown_s):
        return ReviewDecision.PROCEED


class Surf:
    def set_state(self, *a, **k): pass
    def narrate(self, *a, **k): pass
    def show_step(self, *a, **k): pass
    def pulse(self, *a, **k): pass
    def annotate(self, *a, **k): pass
    def clear_annotations(self): pass
    def protected_rects(self): return []
    def step_aside(self, p): pass


class Watch:
    last_physical_input = 0.0
    def arm(self, *, moves=True): pass
    def disarm(self): pass


scr = cap.MssScreen()
frame = scr.capture()
W, H = frame.width, frame.height
steps_raw = [
    {"action": "left_click", "coordinate": [W // 2, H // 2]},
    {"action": "left_click", "coordinate": [W // 4, H // 4]},
    {"action": "double_click", "coordinate": [W // 3, H // 2]},
    {"action": "left_click", "coordinate": [W // 2, H // 3]},
    {"action": "type", "text": "hello"},
    {"action": "key", "text": "Return"},
]
steps = act.parse_actions(steps_raw)
gcfg = GuardianConfig()


async def main():
    per_step, per_batch, fence_ms = [], [], []
    ctx_ms, review_ms = [], []
    for rep in range(12):
        ex = Executor(driver=DryRunDriver(), inspector=ins, guardian=Guardian(gcfg, os.getpid()),
                      reviewer=Rev(), surface=Surf(), watch=Watch(), control=Control(),
                      settings=ExecutorSettings(move_s=0.12))
        # time the pieces: _context (UIA) and review_step
        orig_ctx, orig_rev = ex._context, ex.guardian.review_step
        c_t, r_t = [], []
        async def ctx(step, pt, orig=orig_ctx):
            t = time.perf_counter(); r = await orig(step, pt); c_t.append((time.perf_counter() - t) * 1000); return r
        def rev(*a, orig=orig_rev):
            t = time.perf_counter(); r = orig(*a); r_t.append((time.perf_counter() - t) * 1000); return r
        ex._context = ctx
        ex.guardian.review_step = rev
        t = time.perf_counter()
        ft = time.perf_counter()
        stale = await ex.check_fence(frame, hwnd)
        fence_ms.append((time.perf_counter() - ft) * 1000)
        out = await ex.run(frame, steps, fg_hwnd_at_frame=hwnd)
        dt = (time.perf_counter() - t) * 1000
        if rep == 0:
            print("outcome:", out.status, out.message[:80])
            continue
        per_batch.append(dt); per_step.append(dt / len(steps))
        ctx_ms.append(sum(c_t)); review_ms.append(sum(r_t))
    mb = st.median(per_batch)
    print(f"executor 6-step batch (DryRun)  med {mb:7.1f} ms  p90 {stats(per_batch)[1]:7.1f}  per step {st.median(per_step):6.1f} ms")
    print(f"  of which UIA _context (target+fg) med {st.median(ctx_ms):7.1f} ms ({st.median(ctx_ms)/mb*100:.0f}%)")
    print(f"  guardian.review_step total   med {st.median(review_ms):7.2f} ms")
    print(f"  fence check (fg hwnd) med {st.median(fence_ms):6.1f} ms")


asyncio.run(main())
ins.close()
