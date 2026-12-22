"""Does the setup window's text fit, in the real Windows fonts? Nothing is shown and no
microphone is opened. Opt in with TANDEM_DESKTOP=1."""

from __future__ import annotations

import os

import pytest

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1",
                       reason="needs the real Windows fonts; set TANDEM_DESKTOP=1"),
]

TWO_LINES = ("Something that takes two lines to explain, because it names the file, the setting "
             "in it and what to do about it.")


async def test_the_fullest_pages_fit():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from tandem.onboarding import Hearing, PlanState, PlanStatus
    from tandem.ui import setup_window as sw

    app = QApplication.instance() or QApplication([])  # before the unit tests ask for offscreen
    from tests.unit.test_setup_window import PC, idle

    if app.platformName() != "windows":
        pytest.skip("another test chose Qt's offscreen platform; run this file on its own")
    pc = PC(plan=PlanStatus(PlanState.SIGNED_OUT, login_command="claude auth login"))
    pc.mic_opens = False
    w = await pc.open(sw.VOICE)
    w.talk.setChecked(True)
    await idle(w)
    for page in range(len(sw.STOPS)):
        w._show_page(page)
        w._say_problem(TWO_LINES if page == sw.VOICE else "")
        for kind in Hearing:
            w._hearing = kind
            w._sync_voice_notes()
            w.pages.currentWidget().layout().activate()
            assert w.layout().minimumSize().height() <= sw.HEIGHT, (sw.STOPS[page], kind)
    w.close()
