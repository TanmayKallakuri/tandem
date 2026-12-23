"""Screen capture: mss grabs, downscaled JPEG frames, change detection, settle-waiting, zoom.

Blocking and thread-agnostic: methods are meant to be called through ``asyncio.to_thread``
from arbitrary worker threads. mss is not thread-safe, so each thread lazily gets its own
``mss.MSS()`` instance (``threading.local``). The default backend is dxcam (Desktop
Duplication) when importable; its camera objects are process-wide singletons and not
thread-safe, so every dxcam call is serialised behind one lock. Any dxcam error at runtime
drops the process to mss permanently.
"""

from __future__ import annotations

import contextlib
import ctypes
import io
import logging
import math
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageChops

from tandem.contracts import Frame, MonitorInfo, Rect

log = logging.getLogger(__name__)

# Change-detection map. 320x200 = one cell per 8x8 screen pixels at 2560x1600: fine enough
# that a few typed characters register (a 64x40 map averaged them away, so the settle check
# declared the screen still while Notepad was mid-render and Claude retyped its text),
# coarse enough that a blinking caret (2-3 cells) does not.
SIG_SIZE = (320, 200)
SIG_LEN = SIG_SIZE[0] * SIG_SIZE[1]
_PIXEL_DELTA = 24  # per-cell grayscale delta that counts as "changed"
# More than this many changed cells between polls counts as activity: a caret blink or a
# spinner glyph stays under it, a typed word or a repaint does not.
_SETTLE_CELLS = 12
_SETTLE_CHANGE = _SETTLE_CELLS / (SIG_SIZE[0] * SIG_SIZE[1])
_POLL_S = 0.07  # mss: a grab is ~100 ms, polling faster only queues work
_POLL_S_DXCAM = 0.04  # dxcam grabs take ~10 ms (or return None when nothing changed)
# dxcam returns None for both "unchanged" and "access lost / recovering"; reuse of the cached
# frame is only trusted for this long after the last real dxcam frame.
_DX_STALE_S = 1.0
# Access-denied / access-lost HRESULTs: the desktop switched (UAC, lock screen) or Desktop
# Duplication was invalidated. They clear on their own, so dxcam is retried after a pause.
_DX_TRANSIENT_HRESULTS = frozenset({0x80070005, 0x887A0026, 0x887A002B})
_DX_TRANSIENT_WORDS = ("access is denied", "access_denied", "access_lost", "e_accessdenied")
_DX_COOLDOWN_S = 2.0
_DX_MAX_FAILURES = 5
_ZOOM_QUALITY = 85
_THUMB_QUALITY = 60
_MAX_ZOOM = 4.0

# BILINEAR after an integer box-reduce: reduce(2) + resize is ~4x faster than a straight
# resize from 2560 wide and stays legible at 1280px.
_DOWNSCALE_RESAMPLE = Image.Resampling.BILINEAR
_SIG_REDUCE_CAP = 16


# --------------------------------------------------------------------------- pure helpers


def reduce_factor(size: tuple[int, int], target: tuple[int, int], cap: int | None = None) -> int:
    """Largest integer k so that ``Image.reduce(k)`` is still at least ``target`` in both axes."""
    w, h = size
    k = 1
    while cap is None or k < cap:
        n = k + 1
        if -(-w // n) < target[0] or -(-h // n) < target[1]:
            break
        k = n
    return k


def downscale(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Shrink to ``size``: box-reduce by the largest integer factor, then BILINEAR resize."""
    k = reduce_factor(img.size, size)
    if k > 1:
        img = img.reduce(k)
    if img.size == size:
        return img
    return img.resize(size, _DOWNSCALE_RESAMPLE)


def signature_of(img: Image.Image) -> bytes:
    """64x40 grayscale thumbnail bytes, used for cheap change detection."""
    k = reduce_factor(img.size, SIG_SIZE, _SIG_REDUCE_CAP)
    if k > 1:
        img = img.reduce(k)
    return img.convert("L").resize(SIG_SIZE, Image.Resampling.BILINEAR).tobytes()


def difference(a: bytes, b: bytes) -> float:
    """Fraction of signature positions whose absolute difference exceeds _PIXEL_DELTA."""
    if len(a) != len(b) or not a:
        return 1.0
    if len(a) == SIG_SIZE[0] * SIG_SIZE[1]:
        # 64k cells per poll: let PIL do it in C
        delta = ImageChops.difference(Image.frombytes("L", SIG_SIZE, a),
                                      Image.frombytes("L", SIG_SIZE, b))
        changed = sum(delta.histogram()[_PIXEL_DELTA + 1:])
    else:
        changed = sum(1 for x, y in zip(a, b, strict=True) if abs(x - y) > _PIXEL_DELTA)
    return changed / len(a)


# --------------------------------------------------------------------------- Win32

_user32: ctypes.WinDLL | None = None


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _u32() -> ctypes.WinDLL:
    """A private user32 handle, so our argtypes don't leak into other modules' ctypes use."""
    global _user32
    if _user32 is None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetForegroundWindow.argtypes = []
        u.GetWindowRect.restype = wintypes.BOOL
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.MonitorFromPoint.restype = wintypes.HANDLE
        u.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        u.GetMonitorInfoW.restype = wintypes.BOOL
        u.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
        _user32 = u
    return _user32


def _primary_rect() -> Rect | None:
    """Rect of the primary monitor per Win32, or None if it can't be determined."""
    try:
        u = _u32()
        hmon = u.MonitorFromPoint(wintypes.POINT(0, 0), 1)  # MONITOR_DEFAULTTOPRIMARY
        if not hmon:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not u.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return None
        r = info.rcMonitor
        return (r.left, r.top, r.right, r.bottom)
    except (OSError, AttributeError):
        return None


def _foreground_rect() -> Rect | None:
    try:
        u = _u32()
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return None
        r = wintypes.RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        return (r.left, r.top, r.right, r.bottom)
    except (OSError, AttributeError):
        return None


# --------------------------------------------------------------------------- MssScreen


@dataclass
class _Grab:
    """One grab result. ``changed`` is False when dxcam reported no new frame."""

    img: Image.Image
    changed: bool = True
    rgb: bytes | None = None  # raw RGB bytes if already known, else None
    sig: bytes | None = None
    arr: Any = None  # dxcam numpy array; full_rgb bytes are built from it lazily

    def rgb_bytes(self) -> bytes:
        if self.rgb is not None:
            return self.rgb
        return self.arr.tobytes() if self.arr is not None else self.img.tobytes()


def _looks_black(img: Image.Image) -> bool:
    """Nearly every pixel near-black (cheap: a 32x20 thumbnail)."""
    thumb = img.convert("L").resize((32, 20), Image.Resampling.BILINEAR)
    return sum(thumb.histogram()[3:]) == 0  # a failed DXGI frame is all 0


def is_transient_dx_error(exc: BaseException | None) -> bool:
    """True if ``exc`` (or its cause chain) is an access-denied / access-lost failure."""
    seen = 0
    while exc is not None and seen < 5:
        seen += 1
        codes: list[object] = [getattr(exc, "hresult", None), getattr(exc, "winerror", None)]
        if exc.args:
            codes.append(exc.args[0])
        for c in codes:
            if isinstance(c, int) and (c & 0xFFFFFFFF) in _DX_TRANSIENT_HRESULTS:
                return True
        text = str(exc).lower()
        if any(w in text for w in _DX_TRANSIENT_WORDS) or any(
            f"{h:08x}" in text for h in _DX_TRANSIENT_HRESULTS
        ):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _dxcam_available() -> bool:
    try:
        import dxcam  # noqa: F401
    except Exception:
        return False
    return True


class MssScreen:
    """``ScreenSource`` backed by dxcam (default when importable) or mss."""

    def __init__(
        self,
        *,
        max_edge: int = 1280,
        jpeg_quality: int = 70,
        backend: str = "auto",
        grab: Callable[[MonitorInfo], Image.Image] | None = None,
        monitors: Callable[[], list[MonitorInfo]] | None = None,
        foreground_rect: Callable[[], Rect | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._max_edge = max_edge
        self._jpeg_quality = jpeg_quality
        if backend not in ("auto", "dxcam", "mss"):
            raise ValueError(f"unknown capture backend {backend!r}")
        self._grab = grab if grab is not None else self._mss_grab
        # An injected grab (tests) bypasses both backends.
        want_dxcam = grab is None and backend in ("auto", "dxcam")
        if want_dxcam and not _dxcam_available():
            if backend == "dxcam":
                log.warning("dxcam backend requested but not importable; using mss")
            want_dxcam = False
        self._backend = "dxcam" if want_dxcam else "mss"
        self._dx_lock = threading.Lock()
        self._dx_cams: dict[int, Any] = {}
        self._dx_last: dict[int, _Grab] = {}
        self._dx_real_t: dict[int, float] = {}  # clock time of last real dxcam/mss-seed frame
        self._dx_outputs: list[tuple[int, int, Rect]] | None = None
        self._dx_failures = 0  # consecutive transient failures
        self._dx_retry_at = -math.inf  # clock time before which dxcam is not tried
        self._monitors = monitors if monitors is not None else self._mss_monitors
        self._foreground_rect = foreground_rect if foreground_rect is not None else _foreground_rect
        self._clock = clock
        self._sleep = sleep
        self._local = threading.local()
        self._id_lock = threading.Lock()
        self._next_id = 1
        self._state_lock = threading.Lock()
        self._selected: MonitorInfo | None = None
        self._latest: Frame | None = None

    # ---- mss plumbing

    def _sct(self):  # type: ignore[no-untyped-def]
        sct = getattr(self._local, "sct", None)
        if sct is None:
            import mss

            sct = mss.MSS()
            self._local.sct = sct
        return sct

    def _mss_monitors(self) -> list[MonitorInfo]:
        mons = self._sct().monitors[1:]
        primary = _primary_rect()
        infos: list[MonitorInfo] = []
        for i, m in enumerate(mons, start=1):
            rect = (m["left"], m["top"], m["left"] + m["width"], m["top"] + m["height"])
            if primary is not None:
                is_primary = rect == primary
            else:
                is_primary = m["left"] == 0 and m["top"] == 0
            infos.append(MonitorInfo(i, m["left"], m["top"], m["width"], m["height"], is_primary))
        if infos and not any(m.is_primary for m in infos):
            # Win32 rect didn't match any mss rect: fall back to the monitor at (0, 0).
            at_origin = next((m for m in infos if m.left == 0 and m.top == 0), infos[0])
            infos = [
                MonitorInfo(m.index, m.left, m.top, m.width, m.height, m is at_origin)
                for m in infos
            ]
        return infos

    def _mss_grab(self, mon: MonitorInfo) -> Image.Image:
        raw = self._sct().grab(
            {"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height}
        )
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    # ---- dxcam plumbing (all calls under self._dx_lock)

    @property
    def backend(self) -> str:
        """The backend grabs currently use: ``"dxcam"``, or ``"mss"`` (also for injected grabs)."""
        return self._backend

    def _dx_find_output(self, mon: MonitorInfo) -> tuple[int, int]:
        import dxcam

        if self._dx_outputs is None:
            fac = getattr(dxcam, "__factory", None) or dxcam.DXFactory()
            found: list[tuple[int, int, Rect]] = []
            for d, outs in enumerate(fac.outputs):
                for o, out in enumerate(outs):
                    out.update_desc()
                    c = out.desc.DesktopCoordinates
                    found.append((d, o, (c.left, c.top, c.right, c.bottom)))
            self._dx_outputs = found
        rect = (mon.left, mon.top, mon.left + mon.width, mon.top + mon.height)
        for d, o, r in self._dx_outputs:
            if r == rect:
                return d, o
        raise RuntimeError(f"no dxcam output matches monitor rect {rect}")

    def _dx_grab(self, mon: MonitorInfo) -> _Grab | None:
        """A dxcam grab, or None if dxcam was dropped while this thread waited for the lock."""
        import dxcam

        with self._dx_lock:
            if self._backend != "dxcam":
                return None
            cam = self._dx_cams.get(mon.index)
            if cam is None:
                d, o = self._dx_find_output(mon)
                cam = dxcam.create(
                    device_idx=d, output_idx=o, output_color="RGB", processor_backend="numpy"
                )
                self._dx_cams[mon.index] = cam
            arr = cam.grab()
            now = self._clock()
            if arr is None:
                last = self._dx_last.get(mon.index)
                fresh = now - self._dx_real_t.get(mon.index, -math.inf) <= _DX_STALE_S
                if last is not None and fresh:
                    return _Grab(last.img, False, last.rgb, last.sig, last.arr)
                # Nothing cached, or the cache is too old to trust (None may mean access
                # lost): one-off mss grab, which also reseeds the cache.
                img = self._grab(mon)
                g = _Grab(img if img.mode == "RGB" else img.convert("RGB"))
                self._dx_last[mon.index] = g
                self._dx_real_t[mon.index] = now
                return g
            h, w = arr.shape[:2]
            if (w, h) != (mon.width, mon.height):
                raise RuntimeError(f"dxcam frame {w}x{h} does not match monitor {mon}")
            img = Image.frombuffer("RGB", (w, h), arr, "raw", "RGB", 0, 1)
            g = _Grab(img, True, arr=arr)
            self._dx_last[mon.index] = g
            self._dx_real_t[mon.index] = now
            return g

    def _drop_dxcam(self, exc: BaseException) -> None:
        log.warning("dxcam capture failed (%r); falling back to mss for this process", exc)
        self._backend = "mss"
        with self._dx_lock:
            self._dx_last.clear()
            self._dx_real_t.clear()
            for cam in self._dx_cams.values():
                with contextlib.suppress(Exception):
                    cam.release()
            self._dx_cams.clear()

    def _reset_dxcam(self) -> None:
        """Release the cameras (Desktop Duplication must be recreated after access loss)."""
        with self._dx_lock:
            self._dx_last.clear()
            self._dx_real_t.clear()
            for cam in self._dx_cams.values():
                with contextlib.suppress(Exception):
                    cam.release()
            self._dx_cams.clear()

    def _grab_ex(self, mon: MonitorInfo) -> _Grab:
        if self._backend == "dxcam" and self._clock() >= self._dx_retry_at:
            try:
                g = self._dx_grab(mon)
                if g is not None and g.changed and _looks_black(g.img):
                    # A fresh DXGI duplication can hand back an all-black first frame (a
                    # live run showed Claude "the screen is black"). Trust it only if GDI
                    # agrees.
                    try:
                        check = self._grab(mon)
                    except Exception:  # GDI refused too (locked screen): keep dxcam's
                        check = g.img
                    if not _looks_black(check):
                        log.info("dxcam returned a black frame; used mss for this grab")
                        good = _Grab(check if check.mode == "RGB" else check.convert("RGB"))
                        # don't let "no new frame" grabs keep serving the black one
                        with self._dx_lock:
                            self._dx_last.pop(mon.index, None)
                        return good
                if g is not None:
                    self._dx_failures = 0
                    return g
            except Exception as exc:
                if is_transient_dx_error(exc):
                    self._dx_failures += 1
                    if self._dx_failures >= _DX_MAX_FAILURES:
                        self._drop_dxcam(exc)
                    else:
                        log.info("dxcam access denied/lost (%r); using mss for %.0f s",
                                 exc, _DX_COOLDOWN_S)
                        self._dx_retry_at = self._clock() + _DX_COOLDOWN_S
                        self._reset_dxcam()
                else:
                    self._drop_dxcam(exc)
        img = self._grab(mon)
        return _Grab(img if img.mode == "RGB" else img.convert("RGB"))

    # ---- ScreenSource

    def monitors(self) -> list[MonitorInfo]:
        return self._monitors()

    def _primary(self) -> MonitorInfo:
        mons = self._monitors()
        if not mons:
            raise RuntimeError("no monitors found")
        return next((m for m in mons if m.is_primary), mons[0])

    def select_monitor(self, index: int) -> MonitorInfo:
        if index == 0:
            chosen = self._primary()
            rect = self._foreground_rect()
            if rect is not None:
                cx = (rect[0] + rect[2]) // 2
                cy = (rect[1] + rect[3]) // 2
                for m in self._monitors():
                    if m.left <= cx < m.left + m.width and m.top <= cy < m.top + m.height:
                        chosen = m
                        break
        else:
            found = next((m for m in self._monitors() if m.index == index), None)
            if found is None:
                raise ValueError(f"no monitor with index {index}")
            chosen = found
        with self._state_lock:
            self._selected = chosen
        return chosen

    def thumbnail(self, monitor_index: int, *, max_edge: int = 384) -> bytes:
        """JPEG (q60) of one whole monitor, aspect kept, long edge at most ``max_edge``.

        A side look: it never changes the selected monitor, ``latest`` or frame ids, and
        works with either backend (a dxcam "no new frame" reuses the cached image).
        """
        mon = next((m for m in self._monitors() if m.index == monitor_index), None)
        if mon is None:
            raise ValueError(f"no monitor with index {monitor_index}")
        img = self._grab_ex(mon).img
        w, h = img.size
        k = min(1.0, max(1, max_edge) / max(w, h))
        small = downscale(img, (max(1, round(w * k)), max(1, round(h * k)))) if k < 1.0 else img
        if small.mode != "RGB":
            small = small.convert("RGB")
        buf = io.BytesIO()
        small.save(buf, "JPEG", quality=_THUMB_QUALITY, optimize=False)
        return buf.getvalue()

    def _current_monitor(self) -> MonitorInfo:
        with self._state_lock:
            sel = self._selected
        return sel if sel is not None else self.select_monitor_primary()

    def select_monitor_primary(self) -> MonitorInfo:
        chosen = self._primary()
        with self._state_lock:
            if self._selected is None:
                self._selected = chosen
            return self._selected

    @property
    def latest(self) -> Frame | None:
        with self._state_lock:
            return self._latest

    def _grab_rgb(self, mon: MonitorInfo) -> Image.Image:
        return self._grab_ex(mon).img

    def _build_frame(self, g: _Grab, mon: MonitorInfo) -> Frame:
        img = g.img
        w, h = img.size
        long_edge = max(w, h)
        if long_edge > self._max_edge:
            k = self._max_edge / long_edge
            size = (max(1, round(w * k)), max(1, round(h * k)))
            small = downscale(img, size)
        else:
            small = img
        buf = io.BytesIO()
        small.save(buf, "JPEG", quality=self._jpeg_quality, optimize=False)
        with self._id_lock:
            frame_id = self._next_id
            self._next_id += 1
        frame = Frame(
            id=frame_id,
            jpeg=buf.getvalue(),
            width=small.width,
            height=small.height,
            monitor=mon,
            captured_at=self._clock(),
            signature=g.sig if g.sig is not None else signature_of(img),
            full_rgb=g.rgb_bytes(),
            full_size=None if (w, h) == (mon.width, mon.height) else (w, h),
        )
        with self._state_lock:
            self._latest = frame
        return frame

    def capture(self) -> Frame:
        mon = self._current_monitor()
        return self._build_frame(self._grab_ex(mon), mon)

    def wait_settled(self, *, quiet_s: float, timeout_s: float) -> tuple[Frame, bool]:
        mon = self._current_monitor()
        start = self._clock()
        g = self._grab_ex(mon)
        g.sig = g.sig if g.sig is not None else signature_of(g.img)
        last_change = start
        grabs = 1
        while True:
            self._sleep(_POLL_S_DXCAM if self._backend == "dxcam" else _POLL_S)
            new = self._grab_ex(mon)
            grabs += 1
            now = self._clock()
            if new.changed or new.sig is None:
                new.sig = signature_of(new.img)
                if difference(g.sig, new.sig) > _SETTLE_CHANGE:
                    last_change = now
            # else: dxcam reported no new frame: free "no change", reuse the cached signature
            g = new
            with self._dx_lock:
                cached = self._dx_last.get(mon.index)
                if cached is not None and cached.img is g.img:
                    cached.sig = g.sig
            if grabs >= 2 and now - last_change >= quiet_s:
                return self._build_frame(g, mon), True
            if now - start >= timeout_s:
                return self._build_frame(g, mon), False

    def signature_now(self) -> bytes:
        """Just the change-detection signature of the selected monitor, right now: no JPEG,
        no full-resolution copy, no frame id. Cheap enough to poll at ~20 Hz."""
        g = self._grab_ex(self._selected or self._primary())
        return g.sig if g.sig is not None else signature_of(g.img)

    def difference(self, a: bytes, b: bytes) -> float:
        return difference(a, b)

    def zoom(self, frame: Frame, region: Rect, *, max_edge: int) -> bytes:
        if frame.full_rgb is None:
            raise ValueError("frame has no full-resolution capture to zoom into")
        x0 = max(0, min(region[0], frame.width))
        y0 = max(0, min(region[1], frame.height))
        x1 = max(0, min(region[2], frame.width))
        y1 = max(0, min(region[3], frame.height))
        if x1 <= x0 or y1 <= y0:
            raise ValueError(f"empty or inverted region {region} for {frame.width}x{frame.height}")
        mw, mh = frame.full_size or (frame.monitor.width, frame.monitor.height)
        if len(frame.full_rgb) != mw * mh * 3:
            raise ValueError("frame.full_rgb does not match the monitor size")
        scale_x, scale_y = mw / frame.width, mh / frame.height
        px0 = max(0, min(math.floor(x0 * scale_x), mw - 1))
        py0 = max(0, min(math.floor(y0 * scale_y), mh - 1))
        px1 = max(px0 + 1, min(math.ceil(x1 * scale_x), mw))
        py1 = max(py0 + 1, min(math.ceil(y1 * scale_y), mh))
        cw, ch = px1 - px0, py1 - py0
        raw = frame.full_rgb
        stride = mw * 3
        rows = [raw[y * stride + px0 * 3 : y * stride + px1 * 3] for y in range(py0, py1)]
        crop = Image.frombytes("RGB", (cw, ch), b"".join(rows))
        k = min(max_edge / cw, max_edge / ch, _MAX_ZOOM)
        size = (max(1, round(cw * k)), max(1, round(ch * k)))
        if size != crop.size:
            crop = crop.resize(size, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, "JPEG", quality=_ZOOM_QUALITY, optimize=False)
        return buf.getvalue()


# --------------------------------------------------------------------------- benchmark


def benchmark(runs: int = 10, backend: str = "auto") -> None:
    """Print per-stage timings on the real primary monitor."""
    scr = MssScreen(backend=backend)
    mon = scr.select_monitor_primary()
    print(f"backend: {scr.backend}")
    print(f"monitor {mon.index}: {mon.width}x{mon.height} at ({mon.left},{mon.top})")

    def avg_ms(fn: Callable[[], object]) -> float:
        fn()  # warm-up
        t = time.perf_counter()
        for _ in range(runs):
            fn()
        return (time.perf_counter() - t) / runs * 1000

    img = scr._grab_rgb(mon)
    print(f"grab (backend)      :  {avg_ms(lambda: scr._grab_rgb(mon)):7.1f} ms")
    k = scr._max_edge / max(img.size)
    size = (round(img.width * k), round(img.height * k))
    print(f"downscale reduce+resize: {avg_ms(lambda: downscale(img, size)):7.1f} ms")
    small = downscale(img, size)

    def enc() -> bytes:
        b = io.BytesIO()
        small.save(b, "JPEG", quality=scr._jpeg_quality, optimize=False)
        return b.getvalue()

    print(f"jpeg encode q={scr._jpeg_quality}:       {avg_ms(enc):7.1f} ms ({len(enc())} bytes)")
    print(f"signature_of:            {avg_ms(lambda: signature_of(img)):7.1f} ms")
    print(f"full_rgb tobytes:        {avg_ms(img.tobytes):7.1f} ms")
    print(f"capture() total:         {avg_ms(scr.capture):7.1f} ms")


if __name__ == "__main__":
    import sys

    benchmark(backend=sys.argv[1] if len(sys.argv) > 1 else "auto")
