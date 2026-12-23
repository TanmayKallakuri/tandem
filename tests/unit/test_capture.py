from __future__ import annotations

import io
import threading

import pytest
from PIL import Image, ImageDraw

from tandem.capture import MssScreen, difference, signature_of
from tandem.contracts import MonitorInfo

from .marks import windows_only

PRIMARY = MonitorInfo(1, 0, 0, 2560, 1600, True)
NEG = MonitorInfo(2, -2560, -200, 2560, 1600, False)


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


def solid(mon: MonitorInfo, colour: tuple[int, int, int] = (40, 40, 40)) -> Image.Image:
    return Image.new("RGB", (mon.width, mon.height), colour)


def make(mon: MonitorInfo = PRIMARY, **kw):  # type: ignore[no-untyped-def]
    t = kw.pop("t", None) or FakeTime()
    grab = kw.pop("grab", None) or (lambda m: solid(m))
    scr = MssScreen(
        grab=grab,
        monitors=lambda: [mon],
        foreground_rect=lambda: None,
        clock=t.clock,
        sleep=t.sleep,
        **kw,
    )
    return scr, t


@pytest.mark.parametrize(
    ("mon", "expected"),
    [
        (MonitorInfo(1, 0, 0, 2560, 1600, True), (1280, 800)),
        (MonitorInfo(1, 0, 0, 1080, 1920, True), (720, 1280)),
        (MonitorInfo(1, 0, 0, 1024, 768, True), (1024, 768)),  # never upscale
        (MonitorInfo(1, 0, 0, 1280, 720, True), (1280, 720)),
    ],
)
def test_downscale_dims(mon: MonitorInfo, expected: tuple[int, int]) -> None:
    scr, _ = make(mon)
    f = scr.capture()
    assert (f.width, f.height) == expected
    assert Image.open(io.BytesIO(f.jpeg)).size == expected
    assert f.monitor == mon
    assert f.full_rgb is not None
    assert len(f.full_rgb) == mon.width * mon.height * 3


def test_ids_start_at_one_and_latest() -> None:
    scr, _ = make()
    assert scr.latest is None
    a, b = scr.capture(), scr.capture()
    assert (a.id, b.id) == (1, 2)
    assert scr.latest is b


def test_ids_unique_under_threads() -> None:
    scr, _ = make(MonitorInfo(1, 0, 0, 320, 200, True))
    ids: list[int] = []
    lock = threading.Lock()

    def work() -> None:
        for _ in range(20):
            f = scr.capture()
            with lock:
                ids.append(f.id)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(ids) == list(range(1, 161))


def test_frame_roundtrip_negative_origin() -> None:
    scr, _ = make(NEG)
    f = scr.capture()
    assert (f.width, f.height) == (1280, 800)
    for p in [(0, 0), (1, 1), (640, 400), (1279, 799), (37, 512)]:
        assert f.to_frame(f.to_screen(p)) == p
    sx, sy = f.to_screen((0, 0))
    assert NEG.left <= sx < NEG.left + 4
    assert NEG.top <= sy < NEG.top + 4


def test_difference_basics() -> None:
    a = bytes([10] * 2560)
    assert difference(a, a) == 0.0
    assert difference(a, bytes([200] * 2560)) == 1.0
    assert difference(a, bytes([34] * 2560)) == 0.0  # delta of exactly 24 is not a change
    assert difference(a, bytes([35] * 2560)) == 1.0
    half = bytes([10] * 1280 + [200] * 1280)
    assert difference(a, half) == 0.5
    assert difference(a, a[:100]) == 1.0
    scr, _ = make()
    assert scr.difference(a, half) == 0.5


def test_signature_of() -> None:
    img = Image.new("RGB", (640, 400), (255, 255, 255))
    sig = signature_of(img)
    assert len(sig) == 320 * 200
    assert set(sig) == {255}


def test_select_monitor() -> None:
    mons = [PRIMARY, MonitorInfo(2, 2560, 0, 1920, 1080, False)]
    fg: list[tuple[int, int, int, int] | None] = [None]
    scr = MssScreen(
        grab=lambda m: solid(m), monitors=lambda: mons, foreground_rect=lambda: fg[0]
    )
    assert scr.select_monitor(2).index == 2
    assert scr.capture().monitor.index == 2
    with pytest.raises(ValueError):
        scr.select_monitor(5)
    assert scr.select_monitor(0).index == 1  # no foreground window: primary
    fg[0] = (2700, 100, 3300, 600)
    assert scr.select_monitor(0).index == 2
    fg[0] = (100, 100, 700, 600)
    assert scr.select_monitor(0).index == 1
    assert scr.capture().monitor.index == 1


def test_capture_selects_primary_lazily() -> None:
    mons = [MonitorInfo(1, 1920, 0, 1920, 1080, False), MonitorInfo(2, 0, 0, 1920, 1080, True)]
    scr = MssScreen(grab=lambda m: solid(m), monitors=lambda: mons, foreground_rect=lambda: None)
    assert scr.capture().monitor.index == 2


class Scripted:
    """grab() returns frames whose brightness follows a schedule keyed on grab number."""

    def __init__(self, changes_until: int) -> None:
        self.n = 0
        self.changes_until = changes_until

    def __call__(self, mon: MonitorInfo) -> Image.Image:
        self.n += 1
        if self.n <= self.changes_until:
            return solid(mon, (0, 0, 0) if self.n % 2 else (255, 255, 255))
        return solid(mon, (90, 90, 90))


SMALL = MonitorInfo(1, 0, 0, 200, 100, True)


def test_wait_settled_after_quiet() -> None:
    g = Scripted(changes_until=5)
    scr, t = make(SMALL, grab=g)
    f, settled = scr.wait_settled(quiet_s=0.3, timeout_s=10)
    assert settled
    # last change seen on grab 5 (n=5 differs from n=4); need >= 0.3s of quiet after it.
    assert g.n >= 5 + 4
    assert f.id == 1
    assert scr.latest is f
    assert len(t.sleeps) == g.n - 1


def test_wait_settled_timeout() -> None:
    g = Scripted(changes_until=10**9)
    scr, _ = make(SMALL, grab=g)
    f, settled = scr.wait_settled(quiet_s=0.3, timeout_s=1.0)
    assert not settled
    assert f.id == 1
    assert g.n >= 2


def test_wait_settled_minimum_two_grabs() -> None:
    g = Scripted(changes_until=0)
    scr, _ = make(SMALL, grab=g)
    _, settled = scr.wait_settled(quiet_s=0.0, timeout_s=5)
    assert settled
    assert g.n == 2


def test_wait_settled_timeout_zero_still_two_grabs() -> None:
    g = Scripted(changes_until=0)
    scr, _ = make(SMALL, grab=g)
    _, settled = scr.wait_settled(quiet_s=5.0, timeout_s=0.0)
    assert not settled
    assert g.n == 2


def test_wait_settled_uses_last_grab_without_regrabbing() -> None:
    seen: list[Image.Image] = []

    def grab(mon: MonitorInfo) -> Image.Image:
        img = solid(mon, (10, 50, 50) if not seen else (200, 50, 50))
        seen.append(img)
        return img

    scr, _ = make(SMALL, grab=grab)
    f, settled = scr.wait_settled(quiet_s=0.2, timeout_s=5)
    assert settled
    assert f.full_rgb == seen[-1].tobytes()
    assert f.signature == signature_of(seen[-1])
    assert len(seen) >= 2
    assert scr.latest is f


def paint_frame() -> tuple[MssScreen, MonitorInfo]:
    mon = MonitorInfo(1, 0, 0, 2560, 1600, True)
    img = Image.new("RGB", (2560, 1600), (255, 255, 255))
    ImageDraw.Draw(img).rectangle((1000, 600, 1199, 799), fill=(255, 0, 0))  # 200x200 red
    scr, _ = make(mon, grab=lambda m: img.copy())
    return scr, mon


def test_zoom_crop_pixels() -> None:
    scr, _ = paint_frame()
    f = scr.capture()  # frame space is half of the screen: red square at (500,300)-(600,400)
    out = Image.open(io.BytesIO(scr.zoom(f, (500, 300, 600, 400), max_edge=800)))
    assert out.size == (800, 800)  # 200px source, k = min(800/200, 4.0) = 4
    assert out.getpixel((400, 400))[0] > 240 and out.getpixel((400, 400))[1] < 20
    assert out.getpixel((5, 5))[0] > 240 and out.getpixel((5, 5))[1] < 20
    # a window bigger than the square shows white margins
    out2 = Image.open(io.BytesIO(scr.zoom(f, (450, 250, 650, 450), max_edge=400)))
    assert out2.size == (400, 400)
    assert out2.getpixel((5, 5))[1] > 235
    assert out2.getpixel((200, 200))[1] < 20


def test_zoom_downscales_large_region_and_clamps() -> None:
    scr, _ = paint_frame()
    f = scr.capture()
    out = Image.open(io.BytesIO(scr.zoom(f, (-50, -50, 5000, 5000), max_edge=640)))
    assert max(out.size) == 640
    assert out.size == (640, 400)


def test_zoom_errors() -> None:
    scr, _ = paint_frame()
    f = scr.capture()
    with pytest.raises(ValueError):
        scr.zoom(f, (100, 100, 100, 200), max_edge=100)
    with pytest.raises(ValueError):
        scr.zoom(f, (200, 200, 100, 100), max_edge=100)
    with pytest.raises(ValueError):
        scr.zoom(f, (5000, 5000, 6000, 6000), max_edge=100)
    from dataclasses import replace

    with pytest.raises(ValueError):
        scr.zoom(replace(f, full_rgb=None), (0, 0, 10, 10), max_edge=100)


# --------------------------------------------------------------------------- reduce + backends


@pytest.mark.parametrize(
    ("size", "target", "cap", "k"),
    [
        ((2560, 1600), (1280, 800), None, 2),
        ((2560, 1600), (1024, 640), None, 2),  # 3 would give 854x534, below target
        ((2560, 1600), (64, 40), 16, 16),
        ((2560, 1600), (64, 40), None, 40),
        ((1920, 1080), (1280, 720), None, 1),
        ((200, 100), (64, 40), 16, 2),
        ((50, 50), (64, 40), 16, 1),
    ],
)
def test_reduce_factor(
    size: tuple[int, int], target: tuple[int, int], cap: int | None, k: int
) -> None:
    from tandem.capture import reduce_factor

    assert reduce_factor(size, target, cap) == k


@pytest.mark.parametrize(
    ("size", "target"),
    [((2560, 1600), (1280, 800)), ((1920, 1080), (1280, 720)), ((2561, 1601), (1280, 800)),
     ((3840, 2160), (1280, 720)), ((1500, 2000), (960, 1280))],
)
def test_downscale_exact_dims(size: tuple[int, int], target: tuple[int, int]) -> None:
    from tandem.capture import downscale

    assert downscale(Image.new("RGB", size, (9, 9, 9)), target).size == target


class _FakeCam:
    def __init__(self, frames: list) -> None:  # type: ignore[type-arg]
        self.frames = frames
        self.n = 0
        self.thread_ids: set[int] = set()

    def grab(self, **_kw):  # type: ignore[no-untyped-def]
        self.thread_ids.add(threading.get_ident())
        f = self.frames[min(self.n, len(self.frames) - 1)]
        self.n += 1
        if isinstance(f, Exception):
            raise f
        return f

    def release(self) -> None:
        pass


def _screen_with_cam(cam: _FakeCam, mon: MonitorInfo = SMALL, **kw):  # type: ignore[no-untyped-def]
    t = FakeTime()
    scr = MssScreen(
        monitors=lambda: [mon], foreground_rect=lambda: None, clock=t.clock, sleep=t.sleep, **kw
    )
    scr._backend = "dxcam"
    scr._dx_cams[mon.index] = cam
    return scr, t


def _arr(mon: MonitorInfo, v: int):  # type: ignore[no-untyped-def]
    import numpy as np

    return np.full((mon.height, mon.width, 3), v, dtype=np.uint8)


def test_backend_validation_and_injected_grab_uses_mss() -> None:
    with pytest.raises(ValueError):
        MssScreen(backend="nope")
    scr, _ = make()
    assert scr.backend == "mss"
    assert MssScreen(backend="mss").backend == "mss"


def test_backend_dxcam_unavailable_falls_to_mss(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "dxcam", None)  # makes `import dxcam` raise ImportError
    assert MssScreen(backend="auto").backend == "mss"
    assert MssScreen(backend="dxcam").backend == "mss"


def test_backend_auto_picks_dxcam_when_importable(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    monkeypatch.setitem(sys.modules, "dxcam", types.ModuleType("dxcam"))
    assert MssScreen().backend == "dxcam"
    assert MssScreen(backend="mss").backend == "mss"


@windows_only
def test_dxcam_frame_is_rgb_and_full_rgb_matches() -> None:
    cam = _FakeCam([_arr(SMALL, 77)])
    scr, _ = _screen_with_cam(cam)
    f = scr.capture()
    assert f.full_rgb == bytes([77]) * (200 * 100 * 3)
    assert (f.width, f.height) == (200, 100)


@windows_only
def test_dxcam_error_falls_back_to_mss_permanently(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cam = _FakeCam([RuntimeError("device lost")])
    calls: list[MonitorInfo] = []

    def mss_grab(m: MonitorInfo) -> Image.Image:
        calls.append(m)
        return solid(m, (5, 6, 7))

    scr, _ = _screen_with_cam(cam)
    scr._grab = mss_grab
    with caplog.at_level("WARNING", logger="tandem.capture"):
        f1 = scr.capture()
        f2 = scr.capture()
    assert scr.backend == "mss"
    assert cam.n == 1  # never touched again
    assert len(calls) == 2
    assert f1.full_rgb == f2.full_rgb == bytes([5, 6, 7]) * (200 * 100)
    assert sum("falling back to mss" in r.message for r in caplog.records) == 1


@windows_only
def test_dxcam_none_reuses_last_frame_and_counts_as_unchanged() -> None:
    cam = _FakeCam([_arr(SMALL, 10), None, None, None, None, None, None])
    scr, t = _screen_with_cam(cam)
    first = scr.capture()
    f2 = scr.capture()  # None -> reuses the previous grab
    assert f2.full_rgb == first.full_rgb
    assert f2.signature == first.signature
    cam.n = 1
    f, settled = scr.wait_settled(quiet_s=0.1, timeout_s=5)
    assert settled
    assert f.full_rgb == first.full_rgb
    assert all(s == 0.04 for s in t.sleeps)  # dxcam poll interval
    assert cam.n >= 3  # at least two grabs inside wait_settled


@windows_only
def test_dxcam_wait_settled_detects_change_then_settles() -> None:
    cam = _FakeCam([_arr(SMALL, 0), _arr(SMALL, 255), None, None, None, None, None, None])
    scr, _ = _screen_with_cam(cam)
    f, settled = scr.wait_settled(quiet_s=0.1, timeout_s=5)
    assert settled
    assert f.full_rgb == bytes([255]) * (200 * 100 * 3)
    assert cam.n >= 4  # the change at grab 2 restarts the quiet window


def _mss_counter(scr: MssScreen, colour: tuple[int, int, int] = (5, 6, 7)) -> list[int]:
    calls: list[int] = []

    def mss_grab(m: MonitorInfo) -> Image.Image:
        calls.append(1)
        return solid(m, colour)

    scr._grab = mss_grab
    return calls


@windows_only
def test_dxcam_first_none_uses_one_off_mss_and_keeps_backend() -> None:
    cam = _FakeCam([None])
    scr, _ = _screen_with_cam(cam)
    calls = _mss_counter(scr)
    f1 = scr.capture()
    f2 = scr.capture()  # cached now: no second mss grab
    assert scr.backend == "dxcam"
    assert len(calls) == 1
    assert f1.full_rgb == f2.full_rgb == bytes([5, 6, 7]) * (200 * 100)


@windows_only
def test_dxcam_repeated_none_with_old_frame_forces_mss_grab() -> None:
    cam = _FakeCam([_arr(SMALL, 10), None, None, None])
    scr, t = _screen_with_cam(cam)
    calls = _mss_counter(scr, (200, 200, 200))
    scr.capture()
    t.now += 0.5
    f2 = scr.capture()  # None, last real frame 0.5 s old: reuse
    assert not calls and f2.full_rgb == bytes([10]) * (200 * 100 * 3)
    t.now += 0.6
    f3 = scr.capture()  # None, last real frame 1.1 s old: mss grab
    assert len(calls) == 1
    assert f3.full_rgb == bytes([200]) * (200 * 100 * 3)
    t.now += 0.5
    f4 = scr.capture()  # reseeded: reuse again
    assert len(calls) == 1 and f4.full_rgb == f3.full_rgb
    assert scr.backend == "dxcam"


def test_dxcam_dropped_while_waiting_for_lock_does_not_recreate_cameras(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types

    created: list[int] = []
    fake = types.ModuleType("dxcam")
    fake.create = lambda **kw: created.append(1)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dxcam", fake)
    scr, _ = _screen_with_cam(_FakeCam([]))
    scr._dx_cams.clear()
    calls = _mss_counter(scr)
    out: list[object] = []
    with scr._dx_lock:
        th = threading.Thread(target=lambda: out.append(scr._grab_ex(SMALL)))
        th.start()
        scr._backend = "mss"  # another thread dropped dxcam while this one waited
    th.join(5)
    assert not th.is_alive()
    assert created == [] and scr._dx_cams == {}
    assert len(calls) == 1 and len(out) == 1


def test_mss_poll_interval_unchanged() -> None:
    g = Scripted(changes_until=0)
    scr, t = make(SMALL, grab=g)
    scr.wait_settled(quiet_s=0.0, timeout_s=5)
    assert t.sleeps == [0.07]


def test_signature_small_noise_below_settle_threshold() -> None:
    from tandem.capture import _SETTLE_CHANGE

    base = Image.new("RGB", (2560, 1600), (100, 100, 100))
    caret = base.copy()
    ImageDraw.Draw(caret).rectangle((400, 300, 401, 318), fill=(255, 255, 255))  # text caret
    assert difference(signature_of(base), signature_of(caret)) <= _SETTLE_CHANGE
    typed = base.copy()  # a short typed word: ~8 glyphs of 10x18 px
    draw = ImageDraw.Draw(typed)
    for i in range(8):
        draw.rectangle((400 + 12 * i, 300, 409 + 12 * i, 317), fill=(20, 20, 20))
    assert difference(signature_of(base), signature_of(typed)) > _SETTLE_CHANGE
    inverted = Image.new("RGB", (2560, 1600), (250, 250, 250))
    assert difference(signature_of(base), signature_of(inverted)) == 1.0


# ------------------------------------------------------------------ transient dxcam errors


class _ComErr(Exception):
    def __init__(self, hresult: int) -> None:
        super().__init__(hresult, "error")
        self.hresult = hresult


@pytest.mark.parametrize(
    "exc",
    [_ComErr(0x80070005), _ComErr(-2147024891), _ComErr(0x887A0026), _ComErr(0x887A002B),
     OSError("Access is denied"), RuntimeError("DXGI_ERROR_ACCESS_LOST"),
     RuntimeError("failed 0x80070005")],
)
def test_transient_dx_errors_recognised(exc: Exception) -> None:
    from tandem.capture import is_transient_dx_error

    assert is_transient_dx_error(exc)


def test_other_dx_errors_not_transient() -> None:
    from tandem.capture import is_transient_dx_error

    assert not is_transient_dx_error(RuntimeError("device lost"))
    assert not is_transient_dx_error(_ComErr(0x887A0005))


@windows_only
def test_transient_dx_error_uses_mss_then_retries_dxcam_after_cooldown() -> None:
    cam = _FakeCam([_ComErr(0x80070005), _arr(SMALL, 50)])
    scr, t = _screen_with_cam(cam)
    scr._grab = lambda m: solid(m, (5, 6, 7))
    f1 = scr.capture()
    assert scr.backend == "dxcam"
    assert f1.full_rgb == bytes([5, 6, 7]) * (200 * 100)
    scr._dx_cams[SMALL.index] = cam  # reset released the camera; the fake stands in for a new one
    scr.capture()  # inside the cooldown: no dxcam call
    assert cam.n == 1
    t.now += 2.1
    f3 = scr.capture()
    assert cam.n == 2 and f3.full_rgb == bytes([50]) * (200 * 100 * 3)
    assert scr._dx_failures == 0


@windows_only
def test_dxcam_dropped_after_five_consecutive_transient_failures() -> None:
    cam = _FakeCam([_ComErr(0x80070005)])
    scr, t = _screen_with_cam(cam)
    scr._grab = lambda m: solid(m)
    for _ in range(5):
        assert scr.backend == "dxcam"
        scr._dx_cams[SMALL.index] = cam
        scr.capture()
        t.now += 2.1
    assert cam.n == 5
    assert scr.backend == "mss"


@windows_only
def test_success_resets_the_failure_count() -> None:
    cam = _FakeCam([_ComErr(0x80070005), _ComErr(0x80070005), _arr(SMALL, 9)])
    scr, t = _screen_with_cam(cam)
    scr._grab = lambda m: solid(m)
    for _ in range(3):
        scr._dx_cams[SMALL.index] = cam
        scr.capture()
        t.now += 2.1
    assert scr._dx_failures == 0 and scr.backend == "dxcam"


# ------------------------------------------------------------------ thumbnails / switching

BIG = MonitorInfo(2, 2560, 0, 3840, 2160, False)


def two_screens(**kw):  # type: ignore[no-untyped-def]
    t = FakeTime()
    scr = MssScreen(
        grab=kw.pop("grab", None) or (lambda m: solid(m, (10, 20, 30) if m.index == 1
                                                      else (200, 100, 50))),
        monitors=lambda: [PRIMARY, BIG],
        foreground_rect=lambda: None,
        clock=t.clock,
        sleep=t.sleep,
        **kw,
    )
    return scr, t


def test_thumbnail_size_aspect_and_jpeg() -> None:
    scr, _ = two_screens()
    jpeg = scr.thumbnail(2, max_edge=320)
    img = Image.open(io.BytesIO(jpeg))
    assert img.format == "JPEG"
    assert img.size == (320, 180)  # 3840x2160 is 16:9
    assert Image.open(io.BytesIO(scr.thumbnail(1))).size == (384, 240)  # default edge, 16:10


def test_thumbnail_never_upscales() -> None:
    scr, _ = two_screens(grab=lambda m: solid(MonitorInfo(m.index, 0, 0, 200, 100, True)))
    assert Image.open(io.BytesIO(scr.thumbnail(1, max_edge=384))).size == (200, 100)


def test_thumbnail_does_not_touch_selection_or_latest() -> None:
    scr, _ = two_screens()
    scr.select_monitor(1)
    f = scr.capture()
    scr.thumbnail(2)
    assert scr.latest is f
    g = scr.capture()
    assert g.monitor == PRIMARY and g.id == f.id + 1


def test_thumbnail_unknown_monitor() -> None:
    scr, _ = two_screens()
    with pytest.raises(ValueError, match="no monitor"):
        scr.thumbnail(9)


def test_select_monitor_switches_mid_task() -> None:
    scr, _ = two_screens()
    scr.select_monitor(1)
    a = scr.capture()
    scr.select_monitor(2)
    b = scr.capture()
    c, settled = scr.wait_settled(quiet_s=0.1, timeout_s=2)
    scr.select_monitor(1)
    d = scr.capture()
    assert (a.monitor.index, b.monitor.index, c.monitor.index, d.monitor.index) == (1, 2, 2, 1)
    assert settled
    assert (b.width, b.height) == (1280, 720)  # 3840x2160 downscaled
    assert b.monitor.width * b.monitor.height * 3 == len(b.full_rgb or b"")
    with pytest.raises(ValueError):
        scr.select_monitor(5)
    assert scr.capture().monitor.index == 1  # failed switch leaves selection alone


def test_thumbnail_dxcam_path(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np

    class Cam:
        def __init__(self, w: int, h: int) -> None:
            self.w, self.h = w, h
            self.calls = 0

        def grab(self):  # type: ignore[no-untyped-def]
            self.calls += 1
            return np.full((self.h, self.w, 3), 90, dtype=np.uint8) if self.calls == 1 else None

        def release(self) -> None:
            pass

    scr, _ = two_screens()
    scr._backend = "dxcam"
    scr._dx_outputs = [(0, 0, PRIMARY.rect), (0, 1, BIG.rect)]
    cams: dict[int, Cam] = {}

    class FakeDx:
        @staticmethod
        def create(device_idx, output_idx, **kw):  # type: ignore[no-untyped-def]
            m = BIG if output_idx == 1 else PRIMARY
            cams[m.index] = Cam(m.width, m.height)
            return cams[m.index]

    monkeypatch.setitem(__import__("sys").modules, "dxcam", FakeDx)
    scr.select_monitor(1)
    f = scr.capture()
    img = Image.open(io.BytesIO(scr.thumbnail(2, max_edge=320)))
    assert img.size == (320, 180)
    assert Image.open(io.BytesIO(scr.thumbnail(2, max_edge=320))).size == (320, 180)  # cached
    assert scr.latest is f and scr.capture().monitor == PRIMARY


def test_looks_black():
    from tandem.capture import _looks_black
    assert _looks_black(Image.new("RGB", (640, 400), (0, 0, 0)))
    assert _looks_black(Image.new("RGB", (640, 400), (1, 1, 1)))
    img = Image.new("RGB", (640, 400), (0, 0, 0))
    ImageDraw.Draw(img).rectangle((300, 180, 340, 220), fill=(200, 200, 200))
    assert not _looks_black(img)  # a dark screen with something on it is real


def test_signature_now_is_cheap_and_creates_no_frame() -> None:
    from tandem.capture import SIG_SIZE
    scr, _ = make()
    before = scr.latest
    sig = scr.signature_now()
    assert len(sig) == SIG_SIZE[0] * SIG_SIZE[1]
    assert scr.latest is before  # no frame id assigned, nothing replaced
