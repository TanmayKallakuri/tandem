from __future__ import annotations

import io
import os

import pytest
from PIL import Image

from tandem.capture import SIG_LEN, MssScreen

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1", reason="set TANDEM_DESKTOP=1"),
]


def test_real_primary_capture() -> None:
    scr = MssScreen()
    mons = scr.monitors()
    assert mons
    primary = next(m for m in mons if m.is_primary)
    assert scr.select_monitor(primary.index) == primary
    f = scr.capture()
    assert f.id == 1
    assert max(f.width, f.height) <= 1280
    assert Image.open(io.BytesIO(f.jpeg)).size == (f.width, f.height)
    assert f.full_rgb is not None
    assert len(f.full_rgb) == primary.width * primary.height * 3
    assert len(f.signature) == SIG_LEN
    assert len(set(f.full_rgb[:: 997])) > 1  # not a blank buffer
    assert scr.difference(f.signature, scr.capture().signature) < 0.5
    assert scr.zoom(f, (0, 0, 100, 100), max_edge=300)[:2] == b"\xff\xd8"


@pytest.mark.parametrize("backend", ["dxcam", "mss"])
def test_real_capture_each_backend(backend: str) -> None:
    scr = MssScreen(backend=backend)
    primary = scr.select_monitor_primary()
    f = scr.capture()
    f2, _ = scr.wait_settled(quiet_s=0.1, timeout_s=2.0)
    for fr in (f, f2):
        assert max(fr.width, fr.height) <= 1280
        assert Image.open(io.BytesIO(fr.jpeg)).size == (fr.width, fr.height)
        assert fr.full_rgb is not None
        assert len(fr.full_rgb) == primary.width * primary.height * 3
        assert len(set(fr.full_rgb[:: 997])) > 1
        assert len(fr.signature) == SIG_LEN
    if backend == "dxcam" and scr.backend == "mss":  # allowed, but it isn't dxcam that passed
        pytest.skip("capture works, but dxcam fell back to mss on this desktop")
