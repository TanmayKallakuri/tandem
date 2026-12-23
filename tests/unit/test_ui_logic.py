"""Pure logic behind the on-screen UI: DPI mapping, the review countdown and decisions,
state -> words, and the geometry of Claude's marks. Headless; where Qt objects are
needed they run on the offscreen platform."""

from __future__ import annotations

import asyncio
import itertools
import math
import os
import random
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF

from tandem.contracts import Review, ReviewDecision, SessionState, Verdict
from tandem.ui import ink, wording
from tandem.ui.dpi import (
    QtScreenInfo,
    ScreenMap,
    contains_point,
    map_for_point,
    map_for_rect,
    match_screens,
)
from tandem.ui.native import NativeMonitor
from tandem.ui.paint import capsule_outline
from tandem.ui.reviewer import HEAR_OUT_S, Countdown, QtReviewer, auto_decision, decision_for

# ----------------------------------------------------------------------------- dpi

# A common layout: a 2560x1600 panel at 150% and a 4K monitor at 150% to its
# right, which Qt names by its EDID friendly name rather than \\.\DISPLAY2.
LAPTOP = NativeMonitor("\\\\.\\DISPLAY1", (0, 0, 2560, 1600), (0, 0, 2560, 1528), True)
DELL = NativeMonitor("\\\\.\\DISPLAY2", (2560, 0, 6400, 2160), (2560, 0, 6400, 2088), False)
Q_LAPTOP = QtScreenInfo("\\\\.\\DISPLAY1", (0, 0, 1707, 1067), (0, 0, 1707, 1019), 1.5)
Q_DELL = QtScreenInfo("DELL U2720Q", (2560, 0, 2560, 1440), (2560, 0, 2560, 1392), 1.5)


def test_match_by_device_name_then_origin_fallback() -> None:
    maps = match_screens([Q_LAPTOP, Q_DELL], [DELL, LAPTOP])
    assert [m.device for m in maps] == [LAPTOP.device, DELL.device]
    assert maps[0].is_primary and not maps[1].is_primary
    assert maps[1].name == "DELL U2720Q"
    assert maps[1].phys == DELL.rect


def test_match_by_unique_size_when_origins_differ() -> None:
    odd = QtScreenInfo("Some TV", (9999, 50, 2560, 1440), (9999, 50, 2560, 1400), 1.5)
    maps = match_screens([odd], [DELL])
    assert maps[0].device == DELL.device


def test_unmatched_screen_is_inferred_not_dropped() -> None:
    maps = match_screens([QtScreenInfo("offscreen", (0, 0, 800, 600), (0, 0, 800, 560), 1.0)],
                         [])
    assert maps[0].device == ""
    assert maps[0].phys == (0, 0, 800, 600)
    assert maps[0].work == (0, 0, 800, 560)


def test_point_round_trip_on_a_scaled_monitor_right_of_primary() -> None:
    dell = match_screens([Q_LAPTOP, Q_DELL], [LAPTOP, DELL])[1]
    p = (2560 + 1500, 900)
    lx, ly = dell.to_logical(p)
    assert (lx, ly) == (2560 + 1000.0, 600.0)
    assert dell.to_local(p) == (1000.0, 600.0)
    assert dell.from_logical((lx, ly)) == p
    for x, y in [(2560, 0), (6399, 2159), (4321, 1234)]:
        assert dell.from_local(dell.to_local((x, y))) == (x, y)


def test_negative_origin_monitor() -> None:
    left = ScreenMap("L", "\\\\.\\DISPLAY3", (-1920, -200, 0, 880), (-1920, -200, 0, 840),
                     (-1920.0, -200.0), 1.25)
    assert left.to_local((-1920, -200)) == (0.0, 0.0)
    assert left.to_local((-1, 879)) == pytest.approx((1535.2, 863.2))
    assert left.to_logical((-1920 + 125, -200 + 250)) == (-1820.0, 0.0)
    assert left.from_logical((-1820.0, 0.0)) == (-1795, 50)
    assert left.logical_size == (1536.0, 864.0)


def test_logical_rect_to_physical_covers_fractional_edges() -> None:
    m = ScreenMap("A", "A", (100, 0, 2020, 1080), (100, 0, 2020, 1040), (100.0, 0.0), 1.25)
    r = m.logical_rect_to_physical((110.3, 10.3, 20.2, 5.1))
    assert r[0] <= 100 + 10.3 * 1.25 and r[2] >= 100 + 30.5 * 1.25
    assert r[1] <= 10.3 * 1.25 and r[3] >= 15.4 * 1.25
    assert (r[2] - r[0]) <= math.ceil(20.2 * 1.25) + 1


def test_map_lookup_contains_then_nearest() -> None:
    maps = match_screens([Q_LAPTOP, Q_DELL], [LAPTOP, DELL])
    assert map_for_point(maps, (10, 10)) is maps[0]
    assert map_for_point(maps, (2560, 10)) is maps[1]  # x1 of the laptop is exclusive
    assert map_for_point(maps, (7000, 100)) is maps[1]  # off every screen: nearest
    assert map_for_point(maps, (100, 1700)) is maps[0]
    assert map_for_rect(maps, (2000, 0, 3000, 100)) is maps[0]  # 560 px vs 440 px overlap
    assert map_for_point([], (0, 0)) is None


def test_contains_point_slack() -> None:
    assert contains_point((0, 0, 10, 10), (9, 9))
    assert not contains_point((0, 0, 10, 10), (10, 5))
    assert contains_point((0, 0, 10, 10), (11, 5), slack=2)


# ----------------------------------------------------------------------------- countdown


def test_countdown_runs_down_and_expires() -> None:
    c = Countdown(4.0, started_at=100.0)
    assert c.remaining(100.0) == 4.0 and c.fraction(100.0) == 1.0
    assert c.fraction(101.0) == pytest.approx(0.75)
    assert not c.expired(103.99)
    assert c.expired(104.0) and c.fraction(105.0) == 0.0


def test_countdown_hold_freezes_and_release_leaves_time_to_react() -> None:
    c = Countdown(4.0, started_at=0.0)
    c.hold(3.5)
    assert c.held
    assert c.remaining(60.0) == pytest.approx(0.5)  # frozen while you read
    assert not c.expired(60.0)
    c.release(60.0)
    assert not c.held
    assert c.remaining(60.0) == pytest.approx(1.5)  # never fires the instant you look away
    assert not c.expired(61.4)
    assert c.expired(61.5)


def test_countdown_release_without_hold_and_hold_after_expiry_are_noops() -> None:
    c = Countdown(2.0, started_at=0.0)
    c.release(1.0)
    assert c.remaining(1.0) == 1.0
    c.hold(5.0)  # already expired: can't be resurrected by hovering
    assert not c.held and c.expired(5.0)


def test_decision_mapping() -> None:
    assert decision_for("primary") is ReviewDecision.PROCEED
    assert decision_for("secondary") is ReviewDecision.CANCEL
    assert auto_decision(Verdict.REVIEW) is ReviewDecision.PROCEED
    assert auto_decision(Verdict.APPROVE) is None
    assert auto_decision(Verdict.HANDOFF) is None


# ----------------------------------------------------------------------------- reviewer


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeHost:
    def __init__(self) -> None:
        self.shown: list[tuple[wording.ReviewCard, Countdown | None, int]] = []
        self.hidden: list[int] = []
        self.notices: list[tuple[str, str, str]] = []
        self._next = 0

    def show_review(self, card: wording.ReviewCard, countdown: Countdown | None) -> int:
        self._next += 1
        self.shown.append((card, countdown, self._next))
        return self._next

    def hide_review(self, token: int) -> None:
        self.hidden.append(token)

    def show_notice(self, title: str, text: str, *, tone: str = "danger") -> None:
        self.notices.append((title, text, tone))


def make(auto_tick: bool = False) -> tuple[QtReviewer, FakeHost, FakeClock]:
    host, clock = FakeHost(), FakeClock()
    return QtReviewer(host, clock=clock, tick_s=0.005, auto_tick=auto_tick), host, clock


async def settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_review_proceeds_when_countdown_runs_out() -> None:
    r, host, clock = make()
    task = asyncio.create_task(r.ask(Review(Verdict.REVIEW, "sends an email"), "click Send",
                                     countdown_s=4.0))
    await settle()
    card, countdown, token = host.shown[-1]
    assert card.primary == "Go now" and not card.waits and countdown is not None
    clock.t += 3.9
    assert r.tick() is None and not task.done()
    clock.t += 0.2
    assert r.tick() is ReviewDecision.PROCEED
    assert await task is ReviewDecision.PROCEED
    assert host.hidden == [token]
    assert not r.pending


async def test_review_countdown_is_driven_by_the_loop_when_auto_ticking() -> None:
    r, _host, clock = make(auto_tick=True)
    task = asyncio.create_task(r.ask(Review(Verdict.REVIEW), "click Send", countdown_s=2.0))
    await asyncio.sleep(0.03)
    assert not task.done()
    clock.t += 2.5
    assert await asyncio.wait_for(task, 1.0) is ReviewDecision.PROCEED


async def test_held_review_waits_while_you_read() -> None:
    r, host, clock = make()
    task = asyncio.create_task(r.ask(Review(Verdict.REVIEW), "click Send", countdown_s=4.0))
    await settle()
    countdown = host.shown[-1][1]
    assert countdown is not None
    clock.t += 1.0
    countdown.hold(clock.t)
    clock.t += 30.0
    assert r.tick() is None and not task.done()
    countdown.release(clock.t)
    clock.t += 2.9
    assert r.tick() is None
    clock.t += 0.2
    assert r.tick() is ReviewDecision.PROCEED
    assert await task is ReviewDecision.PROCEED


async def test_a_countdown_does_not_run_out_over_words_still_being_heard() -> None:
    """Turning "stop" into text takes a moment. The step must not run meanwhile."""
    r, _host, clock = make()
    hearing = [True]
    r.hearing = lambda: hearing[0]
    task = asyncio.create_task(r.ask(Review(Verdict.REVIEW), "click Pay", countdown_s=4.0))
    await settle()
    clock.t += 4.1
    assert r.tick() is None and not task.done()
    clock.t += 2.0
    assert r.tick() is None
    hearing[0] = False  # it wasn't a "stop"
    assert r.tick() is ReviewDecision.PROCEED
    assert await task is ReviewDecision.PROCEED


@pytest.mark.parametrize(("verdict", "gone"), [(Verdict.REVIEW, True), (Verdict.APPROVE, False)])
async def test_taking_over_only_drops_a_card_that_counts_down(verdict, gone) -> None:
    r, _host, _clock = make()
    task = asyncio.create_task(r.ask(Review(verdict), "click Pay", countdown_s=4.0))
    await settle()
    assert r.drop_countdown() is gone
    await settle()
    assert task.done() is gone
    r.cancel_pending()
    assert await task is ReviewDecision.CANCEL


def test_a_card_to_watch_says_how_to_pause_and_one_to_answer_does_not() -> None:
    for watched in (True, False):
        card = wording.review_card(Review(Verdict.REVIEW, "pays", watched=watched), "click Pay")
        assert ("mouse" in wording.countdown_caption(card, 3.2, held=False)) is watched


async def test_a_noisy_room_does_not_hold_a_countdown_for_good() -> None:
    r, _host, clock = make()
    r.hearing = lambda: True
    task = asyncio.create_task(r.ask(Review(Verdict.REVIEW), "click Pay", countdown_s=4.0))
    await settle()
    clock.t += 4.1
    assert r.tick() is None
    clock.t += HEAR_OUT_S - 0.1
    assert r.tick() is None
    clock.t += 0.2
    assert r.tick() is ReviewDecision.PROCEED
    await task


@pytest.mark.parametrize("verdict", [Verdict.APPROVE, Verdict.HANDOFF])
async def test_approve_and_handoff_never_proceed_on_their_own(verdict: Verdict) -> None:
    r, host, clock = make(auto_tick=True)
    task = asyncio.create_task(r.ask(Review(verdict, "pay $40"), "click Pay", countdown_s=1.0))
    await settle()
    card, countdown, _ = host.shown[-1]
    assert countdown is None and card.waits
    clock.t += 10_000
    assert r.tick() is None
    await asyncio.sleep(0.03)
    assert not task.done()
    r.press("primary")
    assert await task is ReviewDecision.PROCEED


async def test_secondary_button_cancels() -> None:
    r, _host, _clock = make()
    task = asyncio.create_task(r.ask(Review(Verdict.APPROVE), "click Pay", countdown_s=4.0))
    await settle()
    r.press("secondary")
    assert await task is ReviewDecision.CANCEL


async def test_cancel_pending_from_another_thread() -> None:
    r, _host, _clock = make()
    task = asyncio.create_task(r.ask(Review(Verdict.HANDOFF, "sign in"), "type password",
                                     countdown_s=4.0))
    await settle()
    results: list[bool] = []
    t = threading.Thread(target=lambda: results.append(r.cancel_pending()))
    t.start()
    t.join()
    assert results == [True]
    assert await asyncio.wait_for(task, 1.0) is ReviewDecision.CANCEL
    assert r.cancel_pending() is False


async def test_first_answer_wins() -> None:
    r, _host, clock = make()
    task = asyncio.create_task(r.ask(Review(Verdict.REVIEW), "click", countdown_s=1.0))
    await settle()
    r.press("secondary")
    clock.t += 5
    r.tick()
    r.press("primary")
    assert await task is ReviewDecision.CANCEL


async def test_allow_and_block_never_show_a_card() -> None:
    r, host, _clock = make()
    assert await r.ask(Review(Verdict.ALLOW), "click", countdown_s=4) is ReviewDecision.PROCEED
    assert await r.ask(Review(Verdict.BLOCK, "password manager"), "click",
                       countdown_s=4) is ReviewDecision.CANCEL
    assert host.shown == []
    assert host.notices == [("Blocked", "password manager", "danger")]


async def test_review_with_no_countdown_proceeds_immediately() -> None:
    r, host, _clock = make()
    assert await r.ask(Review(Verdict.REVIEW), "click", countdown_s=0) is ReviewDecision.PROCEED
    assert host.shown == []


async def test_new_question_supersedes_the_old_one() -> None:
    r, host, _clock = make()
    first = asyncio.create_task(r.ask(Review(Verdict.APPROVE), "a", countdown_s=4))
    await settle()
    second = asyncio.create_task(r.ask(Review(Verdict.APPROVE), "b", countdown_s=4))
    await settle()
    assert await first is ReviewDecision.CANCEL
    assert not second.done()
    r.press("primary")
    assert await second is ReviewDecision.PROCEED
    assert len(host.shown) == 2


async def test_cancelled_ask_hides_its_card() -> None:
    r, host, _clock = make()
    task = asyncio.create_task(r.ask(Review(Verdict.APPROVE), "a", countdown_s=4))
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert host.hidden == [host.shown[-1][2]]
    assert not r.pending


# ----------------------------------------------------------------------------- wording


def test_every_state_has_a_title_and_an_owner() -> None:
    for s in SessionState:
        assert wording.TITLES[s]
        assert wording.owner_of(s) in ("claude", "you", "nobody")
    assert wording.TITLES[SessionState.PAUSED] == "You have control"
    assert wording.owner_of(SessionState.ACTING) == "claude"
    assert wording.owner_of(SessionState.PAUSED) == "you"
    assert wording.tone_of(SessionState.ERROR) == "danger"


def test_baton_follows_control() -> None:
    assert wording.baton(SessionState.ACTING) == (1.0, 0.0)
    assert wording.baton(SessionState.PAUSED) == (0.0, 1.0)
    assert wording.baton(SessionState.REVIEWING, Verdict.APPROVE) == (0.0, 1.0)
    assert wording.baton(SessionState.REVIEWING, Verdict.REVIEW) == (1.0, 0.0)
    assert wording.baton(SessionState.DONE) == (1.0, 1.0)


def test_detail_line_rules() -> None:
    nd = wording.next_detail
    S = SessionState
    # a fresh task forgets the last task's words
    assert nd(S.DONE, S.THINKING, "", "Moved 14 files") == "Looking at your screen"
    assert nd(S.IDLE, S.ACTING, "", "old") == ""
    # between Claude's own states the narration carries over
    assert nd(S.THINKING, S.ACTING, "", "Opening Downloads") == "Opening Downloads"
    assert nd(S.ACTING, S.THINKING, "", "Opening Downloads") == "Opening Downloads"
    # handing control over says so
    assert nd(S.ACTING, S.PAUSED, "", "x") == wording.DEFAULT_DETAIL[S.PAUSED]
    # explicit text wins and only its last line shows
    text = "trace\n  Couldn't reach Claude  \n"
    assert nd(S.ACTING, S.ERROR, text, "x") == "Couldn't reach Claude"
    assert nd(S.ACTING, S.ACTING, "", "same") == "same"


def test_status_text_hides_the_step_when_not_acting() -> None:
    t = wording.status_text(SessionState.ACTING, detail="d", step="left_click at (1, 2)")
    assert (t.title, t.step, t.tone) == ("Working", "left_click at (1, 2)", "claude")
    assert wording.status_text(SessionState.PAUSED, detail="d", step="x").step == ""


def test_review_cards() -> None:
    rc = wording.review_card(Review(Verdict.REVIEW, "emails 3 people"), "click 'Send'")
    assert (rc.heading, rc.body, rc.step) == ("Before Claude continues", "emails 3 people",
                                              "Next: click 'Send'")
    assert (rc.primary, rc.secondary, rc.waits) == ("Go now", "Stop", False)
    assert wording.review_card(Review(Verdict.APPROVE, "Pay\nRefresh"), "").body == "Pay Refresh"
    heard = wording.review_card(Review(Verdict.APPROVE, ""), "x", hears=True)
    assert "Hey Claude, yes" in wording.countdown_caption(heard, None, held=False)
    ap = wording.review_card(Review(Verdict.APPROVE, ""), "click 'Pay'")
    assert ap.primary == "Approve" and ap.secondary == "Cancel" and ap.waits
    assert ap.body  # never an empty reason
    ho = wording.review_card(Review(Verdict.HANDOFF, "sign in to your bank"), "type password")
    assert ho.heading == "Your turn: sign in to your bank"
    assert ho.primary == "Done \u2014 continue" and ho.waits
    assert wording.review_card(Review(Verdict.HANDOFF), "").heading == "Your turn"


def test_countdown_caption() -> None:
    rc = wording.review_card(Review(Verdict.REVIEW), "x")
    assert wording.countdown_caption(rc, 3.2, held=False) == "Continuing in 4s"
    assert wording.countdown_caption(rc, 0.0, held=False) == "Continuing"
    assert wording.countdown_caption(rc, 2.0, held=True) == "Held while you read"
    ap = wording.review_card(Review(Verdict.APPROVE), "x")
    assert wording.countdown_caption(ap, None, held=False) == "Waits for you"
    ho = wording.review_card(Review(Verdict.HANDOFF), "x")
    assert wording.countdown_caption(ho, None, held=False) == ""


def test_last_line() -> None:
    assert wording.last_line("a\n\n  b   c \n\n") == "b c"
    assert wording.last_line("   ") == ""
    assert wording.blocked_notice("") == ("Blocked", "Claude won't do that step.")


# ----------------------------------------------------------------------------- shapes


def test_parse_every_shape_type() -> None:
    marks, errors = ink.parse_shapes([
        {"type": "circle", "center": [10, 20], "radius": 5, "note": "  here\n now "},
        {"type": "arrow", "from": [0, 0], "to": [100, 0]},
        {"type": "box", "rect": [50, 60, 10, 20]},
        {"type": "label", "at": [1, 2], "text": "Total"},
    ])
    assert errors == []
    circle, arrow, box, label = marks
    assert isinstance(circle, ink.Circle) and circle.note == "here now"
    assert isinstance(arrow, ink.Arrow) and arrow.end == (100.0, 0.0)
    assert isinstance(box, ink.Box) and box.rect == (10.0, 20.0, 50.0, 60.0)  # normalised
    assert isinstance(label, ink.Label) and label.text == "Total"


@pytest.mark.parametrize("raw", [
    {"type": "circle", "center": [0, 0], "radius": 0},
    {"type": "circle", "center": [0, 0], "radius": True},
    {"type": "circle", "center": "0,0", "radius": 4},
    {"type": "circle", "center": [0, float("nan")], "radius": 4},
    {"type": "arrow", "from": [5, 5], "to": [5, 5]},
    {"type": "box", "rect": [0, 0, 0, 10]},
    {"type": "box", "rect": [0, 0, 10]},
    {"type": "label", "at": [0, 0], "text": "   "},
    {"type": "label", "at": [0, 0], "text": 7},
    {"type": "squiggle"},
    "circle",
])
def test_bad_shapes_are_rejected_not_raised(raw: object) -> None:
    marks, errors = ink.parse_shapes([raw, {"type": "circle", "center": [1, 1], "radius": 3}])
    assert len(marks) == 1 and len(errors) == 1


def test_shape_count_and_text_are_bounded() -> None:
    marks, errors = ink.parse_shapes(
        [{"type": "label", "at": [0, 0], "text": "x" * 500}] * (ink.MAX_SHAPES + 3))
    assert len(marks) == ink.MAX_SHAPES and len(errors) == 3
    assert isinstance(marks[0], ink.Label) and len(marks[0].text) <= ink.MAX_TEXT


def test_strokes_are_stable_per_shape() -> None:
    c = ink.Circle((300.0, 200.0), 40.0)
    assert ink.strokes_for(c) == ink.strokes_for(ink.Circle((300.0, 200.0), 40.0))
    assert ink.strokes_for(c) != ink.strokes_for(ink.Circle((301.0, 200.0), 40.0))


def test_circle_stays_near_its_radius_and_overshoots() -> None:
    (pts,) = ink.strokes_for(ink.Circle((0.0, 0.0), 50.0))
    radii = [math.hypot(x, y) for x, y in pts]
    assert min(radii) > 50 * 0.85 and max(radii) < 50 * 1.15
    swept = sum(abs(math.remainder(math.atan2(pts[i + 1][1], pts[i + 1][0])
                                   - math.atan2(pts[i][1], pts[i][0]), 2 * math.pi))
                for i in range(len(pts) - 1))
    assert swept > 2 * math.pi  # goes past where it started, like a hand does


def test_arrow_tip_lands_exactly_on_target() -> None:
    shaft, head = ink.strokes_for(ink.Arrow((10.0, 10.0), (210.0, 110.0)))
    assert shaft[0] == (10.0, 10.0)
    assert shaft[-1] == pytest.approx((210.0, 110.0))
    assert (210.0, 110.0) in [pytest.approx(p) for p in head]
    # the two barbs differ: the head has character
    first, last = head[0], head[-1]
    assert abs(math.dist(first, (210, 110)) - math.dist(last, (210, 110))) > 1


def test_box_surrounds_the_rect() -> None:
    (pts,) = ink.strokes_for(ink.Box((100.0, 100.0, 300.0, 180.0)))
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    assert min(xs) < 100 and max(xs) > 300 and min(ys) < 100 and max(ys) > 180


def test_trim() -> None:
    line = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)]
    assert ink.trim(line, 1.0) == line
    assert ink.trim(line, 0.0) == [(0.0, 0.0)]
    half = ink.trim(line, 0.5)
    assert half[-1] == pytest.approx((10.0, 0.0))
    assert ink.path_length(ink.trim(line, 0.25)) == pytest.approx(5.0)


def test_tags_stay_on_screen() -> None:
    bounds = (0.0, 0.0, 1000.0, 600.0)
    size = (180.0, 30.0)
    for mark in [ink.Label((995.0, 590.0), "x"), ink.Circle((990.0, 590.0), 40.0, "n"),
                 ink.Arrow((2.0, 2.0), (300.0, 300.0), "n"), ink.Box((5.0, 2.0, 80.0, 40.0), "n"),
                 ink.Label((-50.0, -50.0), "x")]:
        x, y = ink.tag_origin(mark, size, bounds)
        assert x >= 0 and x + size[0] <= 1000 and y >= 0 and y + size[1] <= 600, mark


def test_box_note_goes_above_unless_there_is_no_room() -> None:
    size = (100.0, 24.0)
    bounds = (0.0, 0.0, 1000.0, 600.0)
    _x, y = ink.tag_origin(ink.Box((100.0, 200.0, 300.0, 260.0), "n"), size, bounds)
    assert y + size[1] <= 200
    _x, y = ink.tag_origin(ink.Box((100.0, 10.0, 300.0, 60.0), "n"), size, bounds)
    assert y >= 60


def test_map_mark_into_overlay_space() -> None:
    m = ScreenMap("D", "D", (2560, 0, 6400, 2160), (2560, 0, 6400, 2088), (2560.0, 0.0), 1.5)
    local = ink.map_mark(ink.Circle((2560.0 + 300, 150.0), 30.0), m.to_local, 1 / m.dpr)
    assert isinstance(local, ink.Circle)
    assert local.center == (200.0, 100.0) and local.radius == 20.0


# ----------------------------------------------------------------------------- countdown ring


def test_countdown_ring_empties_toward_twelve_oclock() -> None:
    rect = QRectF(0, 0, 100, 40)
    full = capsule_outline(rect, 1.0)
    assert (full[0].x(), full[0].y()) == (50.0, 0.0)
    assert (full[-1].x(), full[-1].y()) == (50.0, 0.0)
    half = capsule_outline(rect, 0.5)
    assert (half[-1].x(), half[-1].y()) == pytest.approx((50.0, 0.0))

    def length(pts: list) -> float:  # type: ignore[type-arg]
        return sum(math.dist((a.x(), a.y()), (b.x(), b.y())) for a, b in itertools.pairwise(pts))

    assert length(half) == pytest.approx(length(full) / 2, rel=0.03)
    assert capsule_outline(rect, 0.0) == []


def test_random_shapes_never_crash_the_geometry() -> None:
    rng = random.Random(7)
    for _ in range(200):
        a = (rng.uniform(-500, 3000), rng.uniform(-500, 3000))
        b = (a[0] + rng.uniform(-900, 900) or 1.0, a[1] + rng.uniform(-900, 900))
        for mark in (ink.Circle(a, rng.uniform(0.5, 800)), ink.Arrow(a, b),
                     ink.Box((min(a[0], b[0]), min(a[1], b[1]),
                              max(a[0], b[0]) + 1, max(a[1], b[1]) + 1))):
            for stroke in ink.strokes_for(mark):
                assert len(stroke) >= 2
                assert all(math.isfinite(x) and math.isfinite(y) for x, y in stroke)


# ----------------------------------------------------------------------------- pill (offscreen)


@pytest.fixture(scope="module")
def qapp():  # type: ignore[no-untyped-def]
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _pill(qapp):  # type: ignore[no-untyped-def]
    from tandem.ui.pill import Pill

    pill = Pill(exclude_from_capture=False)
    pill.set_screen(ScreenMap("s", "", (0, 0, 1920, 1080), (0, 0, 1920, 1040), (0.0, 0.0), 1.0),
                    None)
    return pill


def test_pill_buttons_follow_state(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    ids = lambda: [b.id for b in pill._buttons]  # noqa: E731
    pill.set_state(SessionState.ACTING)
    assert ids() == ["stop"]
    pill.set_state(SessionState.PAUSED)
    assert ids() == ["resume", "stop"]
    pill.set_state(SessionState.DONE)
    assert ids() == ["close"]
    pill.set_state(SessionState.IDLE)
    pill.close()


def _click(pill, button_id: str, between=lambda: None) -> None:  # type: ignore[no-untyped-def]
    """A real press and release in the middle of a button; ``between`` happens while it's held."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QMouseEvent

    rect = next(b.rect for b in pill._buttons if b.id == button_id)
    at = pill.card_rect(target=True).topLeft() + rect.center()
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    plain = Qt.KeyboardModifier.NoModifier
    pill.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, at, at, left, left, plain))
    between()
    pill.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, at, at, left, none, plain))


def test_stop_stays_put_when_reaching_for_it_pauses_the_task(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    stop = lambda: next(b.rect for b in pill._buttons if b.id == "stop")  # noqa: E731
    pill.set_state(SessionState.ACTING)
    before = stop()
    pill.set_state(SessionState.PAUSED)  # the mouse moved towards Stop: that is a takeover
    assert stop() == before
    pill.set_state(SessionState.IDLE)
    pill.close()


def test_a_click_meant_for_stop_never_says_yes(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    got: list[str] = []
    pill.decided.connect(got.append)
    pill.resume_clicked.connect(lambda: got.append("resume"))
    pill.stop_clicked.connect(lambda: got.append("stop"))
    pill.set_state(SessionState.ACTING)
    pill.show_review(wording.review_card(Review(Verdict.APPROVE, "pays $40"), "click Pay"), None)
    _click(pill, "primary")  # the card opened under a click that was already on its way
    assert got == []
    _click(pill, "secondary")  # saying no is never held up
    assert got == ["secondary"]
    pill.set_state(SessionState.IDLE)

    pill.set_state(SessionState.ACTING)
    pill.set_state(SessionState.PAUSED)
    _click(pill, "resume")
    assert got == ["secondary"]
    _click(pill, "stop")
    assert got == ["secondary", "stop"]
    pill._buttons_t0 -= 1  # a second later both answer
    _click(pill, "resume")
    assert got == ["secondary", "stop", "resume"]
    pill.set_state(SessionState.IDLE)
    pill.close()


def test_a_press_held_across_a_new_card_answers_neither(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    got: list[str] = []
    card = lambda why: wording.review_card(Review(Verdict.APPROVE, why), "click Pay")  # noqa: E731
    pill.show_review(card("pays $40"), None)
    pill._buttons_t0 -= 1
    pill.decided.connect(got.append)

    def swap() -> None:
        pill.show_review(card("pays $4,000"), None)
        got.clear()  # what the old card said on its way out isn't the question here

    _click(pill, "primary", between=swap)
    assert got == []
    pill.set_state(SessionState.IDLE)
    pill.close()


def test_a_held_stop_survives_the_pause_it_causes(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    seen: list[str] = []
    pill.stop_clicked.connect(lambda: seen.append("stop"))
    pill.set_state(SessionState.ACTING)
    _click(pill, "stop", between=lambda: pill.set_state(SessionState.PAUSED))
    assert seen == ["stop"]
    pill.set_state(SessionState.IDLE)
    pill.close()


def test_a_yes_button_waits_again_after_the_pill_moves_or_comes_back(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    seen: list[str] = []
    pill.resume_clicked.connect(lambda: seen.append("resume"))
    pill.set_state(SessionState.PAUSED)
    pill._buttons_t0 -= 1
    pill.set_screen(ScreenMap("t", "", (0, 0, 1280, 720), (0, 0, 1280, 680), (0.0, 0.0), 1.0),
                    None)
    _click(pill, "resume")
    assert seen == []
    pill._buttons_t0 -= 1
    pill.set_state(SessionState.IDLE)
    pill._finish_leave()
    pill.set_state(SessionState.PAUSED)
    _click(pill, "resume")
    assert seen == []
    pill._buttons_t0 -= 1
    _click(pill, "resume")
    assert seen == ["resume"]
    pill.set_state(SessionState.IDLE)
    pill.close()


def test_a_yes_button_works_after_a_moment_and_redraws_dont_reset_it(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    got: list[str] = []
    pill.decided.connect(got.append)
    pill.show_review(wording.review_card(Review(Verdict.APPROVE, "pays $40"), "click Pay"), None)
    pill._buttons_t0 -= 1
    pill._relayout()  # same buttons, so the wait doesn't start again
    _click(pill, "primary")
    assert got == ["primary"]
    pill.set_state(SessionState.IDLE)
    pill.close()


def test_pill_stopping_cancels_a_waiting_card(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    got: list[str] = []
    pill.decided.connect(got.append)
    pill.set_state(SessionState.REVIEWING)
    pill.show_review(wording.review_card(Review(Verdict.APPROVE, "pay"), "click Pay"), None)
    assert [b.id for b in pill._buttons] == ["secondary", "primary"]
    pill.set_state(SessionState.STOPPED)
    assert got == ["secondary"]
    pill.close()


def test_pill_handoff_done_signals_and_locks(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    got: list[str] = []
    handed: list[bool] = []
    pill.decided.connect(got.append)
    pill.handoff_done.connect(lambda: handed.append(True))
    token = pill.show_review(wording.review_card(Review(Verdict.HANDOFF, "sign in"), "type"),
                             None)
    pill.activate("primary")
    pill.activate("primary")  # a double click answers once
    pill.activate("secondary")
    assert got == ["primary"] and handed == [True]
    pill.hide_review(token)
    assert pill._card is None
    pill.close()


def test_pill_stop_and_resume_signals(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    seen: list[str] = []
    pill.stop_clicked.connect(lambda: seen.append("stop"))
    pill.resume_clicked.connect(lambda: seen.append("resume"))
    pill.set_state(SessionState.PAUSED)
    pill.activate("resume")
    pill.activate("stop")
    assert seen == ["resume", "stop"]
    pill.close()


def test_pill_narration_keeps_only_the_latest_line(qapp) -> None:  # type: ignore[no-untyped-def]
    pill = _pill(qapp)
    pill.set_state(SessionState.THINKING)
    pill.narrate("first thought\nsecond   thought\n")
    assert pill.detail == "second thought"
    pill.narrate("   ")  # blank narration doesn't wipe the line
    assert pill.detail == "second thought"
    pill.close()


# ----------------------------------------------------------------------------- review fixes


def test_composer_open_always_resets_previous_foreground(qapp, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from tandem.host import native
    from tandem.ui.composer import Composer

    monkeypatch.setattr(native, "set_foreground", lambda hwnd: True)
    c = Composer(exclude_from_capture=False)
    c._prev_fg = 0xBEEF  # a stale handle from an earlier session
    monkeypatch.setattr(native, "foreground_window", lambda: 0)
    c.open(ScreenMap("s", "", (0, 0, 1920, 1080), (0, 0, 1920, 1040), (0.0, 0.0), 1.0), None)
    assert c.previous_foreground == 0
    c.hide()
    monkeypatch.setattr(native, "foreground_window", lambda: int(c.winId()))
    c._prev_fg = 0xBEEF
    c.open(ScreenMap("s", "", (0, 0, 1920, 1080), (0, 0, 1920, 1040), (0.0, 0.0), 1.0), None)
    assert c.previous_foreground == 0  # our own window is never remembered
    c.hide()
    monkeypatch.setattr(native, "foreground_window", lambda: 0x1234)
    c.open(ScreenMap("s", "", (0, 0, 1920, 1080), (0, 0, 1920, 1040), (0.0, 0.0), 1.0), None)
    assert c.previous_foreground == 0x1234
    c.hide()


async def test_review_cleans_up_when_show_review_raises() -> None:
    r, host, _clock = make()

    def boom(card: wording.ReviewCard, countdown: Countdown | None) -> int:
        raise RuntimeError("no pill")

    host.show_review = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await r.ask(Review(Verdict.REVIEW, "x"), "click", countdown_s=4.0)
    assert not r.pending
    assert host.hidden == []  # no token was ever assigned
    assert r.cancel_pending() is False


def test_resolve_on_a_closed_loop_does_not_raise() -> None:
    from tandem.ui.reviewer import _Pending

    r, _host, _clock = make()
    loop = asyncio.new_event_loop()
    pending = _Pending(1, loop.create_future(), loop, Verdict.APPROVE, None)
    loop.close()
    r._resolve_threadsafe(pending, ReviewDecision.CANCEL)  # closed: skipped

    class RacyLoop:  # closes between is_closed() and call_soon_threadsafe()
        def is_closed(self) -> bool:
            return False

        def call_soon_threadsafe(self, *_a: object) -> None:
            raise RuntimeError("Event loop is closed")

    pending.loop = RacyLoop()  # type: ignore[assignment]
    r._resolve_threadsafe(pending, ReviewDecision.CANCEL)


def test_identically_named_screens_resolve_by_origin(qapp, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Real multi-monitor setups cannot be built offscreen, so fake the QScreen list."""
    from PySide6.QtGui import QGuiApplication

    from tandem.ui import dpi

    class FakeGeo:
        def __init__(self, x: int) -> None:
            self._x = x

        def x(self) -> int:
            return self._x

        def y(self) -> int:
            return 0

    class FakeScreen:
        def __init__(self, x: int) -> None:
            self._g = FakeGeo(x)

        def name(self) -> str:
            return "DELL U2723QE"

        def geometry(self) -> FakeGeo:
            return self._g

    left, right = FakeScreen(0), FakeScreen(2560)
    monkeypatch.setattr(QGuiApplication, "screens", staticmethod(lambda: [left, right]))
    m_left = ScreenMap("DELL U2723QE", "", (0, 0, 2560, 1440), (0, 0, 2560, 1400), (0.0, 0.0), 1.0)
    m_right = ScreenMap("DELL U2723QE", "", (2560, 0, 5120, 1440), (2560, 0, 5120, 1400),
                        (2560.0, 0.0), 1.0)
    assert dpi.qscreen_for(m_left) is left
    assert dpi.qscreen_for(m_right) is right


def test_pill_protected_slack_covers_the_shadow() -> None:
    from tandem.ui import pill

    assert pill.PROTECT_SLACK >= 18 + 7 - 5  # blur 18 + dy 7, soft falloff past the card edge


# ----------------------------------------------------------------------------- Claude's pointer

from tandem.ui import pointer as ptr  # noqa: E402


def _shown(at: tuple[float, float] = (100.0, 100.0), now: float = 0.0) -> ptr.PointerMotion:
    m = ptr.PointerMotion()
    m.show(at, now)
    return m


def test_pointer_glide_eases_out_and_lands_exactly() -> None:
    m = _shown()
    m.glide_to((300.0, 100.0), 0.2, 1.0)
    assert m.position(1.0) == (100.0, 100.0)
    halfway = m.position(1.1)[0]
    assert 200.0 < halfway < 300.0  # ease-out: most of the way at half time
    assert m.position(1.2) == (300.0, 100.0)
    assert m.position(5.0) == (300.0, 100.0)
    assert m.animating(1.1) and not m.animating(1.25)


def test_pointer_retarget_mid_glide_continues_from_where_it_is() -> None:
    m = _shown()
    m.glide_to((500.0, 100.0), 0.2, 1.0)
    here = m.position(1.05)
    m.glide_to((100.0, 400.0), 0.2, 1.05)
    assert m.position(1.05) == here  # no jump
    assert m.target == (100.0, 400.0)
    assert m.position(1.25) == (100.0, 400.0)


def test_pointer_jumps_when_motion_is_reduced_or_the_hop_is_tiny() -> None:
    m = _shown()
    m.glide_to((700.0, 50.0), 0.3, 1.0, calm=True)
    assert m.position(1.0) == (700.0, 50.0)
    m.glide_to((701.0, 50.0), 0.3, 2.0)
    assert m.position(2.0) == (701.0, 50.0)
    m.glide_to((800.0, 50.0), 0.0, 3.0)  # zero duration
    assert m.position(3.0) == (800.0, 50.0)


def test_pointer_appears_settles_and_fades() -> None:
    m = ptr.PointerMotion()
    assert m.sample(0.0) is None and not m.visible
    m.show((10.0, 20.0), 1.0)
    first = m.sample(1.0)
    assert first is not None and first.alpha == 0.0 and first.scale < 1.0
    settled = m.sample(1.0 + ptr.APPEAR_S)
    assert settled is not None and settled.alpha == 1.0 and settled.scale == 1.0
    m.show((999.0, 999.0), 2.0)  # already visible: stays put
    assert m.position(2.0) == (10.0, 20.0)
    m.hide(3.0)
    assert not m.visible
    fading = m.sample(3.0 + ptr.VANISH_S / 2)
    assert fading is not None and 0.3 < fading.alpha < 0.7
    assert m.animating(3.0 + ptr.VANISH_S / 2)
    assert m.sample(3.0 + ptr.VANISH_S) is None
    assert not m.animating(4.0)


def test_pointer_shown_again_while_fading_is_taken_back() -> None:
    m = _shown((50.0, 60.0))
    m.hide(1.0)
    m.show((400.0, 400.0), 1.05)
    assert m.visible
    s = m.sample(1.05)
    assert s is not None and s.alpha == 1.0 and s.at == (50.0, 60.0)


def test_pointer_calm_hide_is_immediate() -> None:
    m = _shown()
    m.hide(1.0, calm=True)
    assert m.sample(1.0) is None and not m.animating(1.0)


def test_pointer_press_dips_and_recovers() -> None:
    assert ptr.press_scale(0.0) == 1.0 and ptr.press_scale(1.0) == 1.0
    assert ptr.press_scale(ptr.PRESS_DOWN) == pytest.approx(1 - ptr.PRESS_DEPTH)
    assert ptr.press_scale(0.1) > ptr.press_scale(ptr.PRESS_DOWN) < ptr.press_scale(0.7)
    m = _shown(now=0.0)
    m.press(1.0)
    s = m.sample(1.0 + ptr.PRESS_S * ptr.PRESS_DOWN)
    assert s is not None and s.scale == pytest.approx(1 - ptr.PRESS_DEPTH)
    assert m.animating(1.05) and not m.animating(1.0 + ptr.PRESS_S + 0.01)
    calm = _shown()
    calm.press(1.0, calm=True)
    assert not calm.animating(1.05)
    hidden = ptr.PointerMotion()
    hidden.press(1.0)
    assert hidden.sample(1.05) is None


def test_pointer_tag_flips_to_stay_on_its_screen() -> None:
    size = (60.0, 20.0)
    screen = (0.0, 0.0, 1000.0, 800.0)
    assert ptr.flips_for((500.0, 400.0), size, screen) == (False, False)
    assert ptr.flips_for((980.0, 400.0), size, screen) == (True, False)
    assert ptr.flips_for((500.0, 790.0), size, screen) == (False, True)
    assert ptr.flips_for((990.0, 795.0), size, screen) == (True, True)
    # no room on the other side either: stay put rather than leave the screen the other way
    assert ptr.flips_for((30.0, 400.0), size, (0.0, 0.0, 70.0, 800.0)) == (False, False)
    for flip in [(False, False), (True, False), (False, True), (True, True)]:
        ox, oy = ptr.tag_offset(flip, size)
        assert (ox < 0) == flip[0] and (oy < 0) == flip[1]


class FakeHider:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.hide_ok = True

    def hide(self) -> bool:
        self.calls.append("hide")
        return self.hide_ok

    def restore(self) -> bool:
        self.calls.append("restore")
        return True


def _pump(app, seconds: float) -> None:  # type: ignore[no-untyped-def]
    import time

    end = time.monotonic() + seconds
    while True:
        app.processEvents()
        if time.monotonic() >= end:
            break
        time.sleep(0.005)


@pytest.fixture
def driving(qapp, monkeypatch):  # type: ignore[no-untyped-def]
    """A surface whose real pointer sits at (100, 100), with Claude thinking."""
    from tandem.host import native
    from tandem.ui.bridge import QtSurface

    monkeypatch.delenv("TANDEM_UI_REDUCE_MOTION", raising=False)
    monkeypatch.setattr(native, "cursor_pos", lambda: (100, 100))
    hider = FakeHider()
    surface = QtSurface(exclude_from_capture=False, cursor_hider=hider)
    surface.set_state(SessionState.THINKING)
    _pump(qapp, 0.0)
    yield surface, hider
    surface.close()


def test_cursor_to_glides_the_pointer_on_the_overlay(qapp, driving) -> None:  # type: ignore[no-untyped-def]
    surface, hider = driving
    (overlay,) = surface.overlays
    surface.cursor_to((400, 300), duration_s=0.08)
    qapp.processEvents()
    assert overlay.pointer_tip == overlay.screen_map.to_local((100, 100))  # yours, handed over
    surface.wait_real_cursor()
    assert hider.calls == ["hide"] and surface.real_cursor_hidden
    _pump(qapp, 0.25)
    assert overlay.pointer_tip == overlay.screen_map.to_local((400, 300))
    assert overlay.isVisible()


def test_pointer_follows_the_state(qapp, driving) -> None:  # type: ignore[no-untyped-def]
    surface, hider = driving
    (overlay,) = surface.overlays
    surface.cursor_to((400, 300), duration_s=0.0)
    surface.set_state(SessionState.ACTING)
    _pump(qapp, 0.05)
    surface.wait_real_cursor()
    assert hider.calls == ["hide"]
    surface.set_state(SessionState.REVIEWING)  # your pointer back for the card; Claude's stays
    _pump(qapp, 0.05)
    surface.wait_real_cursor()
    assert hider.calls == ["hide", "restore"] and surface.pointer_motion.visible
    assert overlay.pointer_tip is not None
    surface.set_state(SessionState.ACTING)
    _pump(qapp, 0.05)
    surface.wait_real_cursor()
    assert hider.calls == ["hide", "restore", "hide"]
    for state in (SessionState.PAUSED, SessionState.WAITING, SessionState.DONE,
                  SessionState.STOPPED, SessionState.ERROR, SessionState.IDLE):
        surface.set_state(SessionState.THINKING)
        surface.cursor_to((410, 310), duration_s=0.0)
        surface.set_state(state)
        _pump(qapp, ptr.VANISH_S + 0.1)
        surface.wait_real_cursor()
        assert not surface.pointer_motion.visible, state
        assert hider.calls[-1] == "restore" and not surface.real_cursor_hidden, state
        assert overlay.pointer_tip is None, state
    assert not overlay.isVisible()


def test_cursor_to_is_ignored_while_you_have_the_controls(qapp, driving) -> None:  # type: ignore[no-untyped-def]
    surface, hider = driving
    surface.set_state(SessionState.PAUSED)
    surface.cursor_to((400, 300), duration_s=0.0)  # queued before the pause landed
    _pump(qapp, 0.05)
    surface.wait_real_cursor()
    assert not surface.pointer_motion.visible
    assert "hide" not in hider.calls
    assert surface.overlays[0].pointer_tip is None


def test_failed_hide_leaves_your_pointer_and_retries(qapp, driving) -> None:  # type: ignore[no-untyped-def]
    surface, hider = driving
    hider.hide_ok = False
    surface.cursor_to((400, 300), duration_s=0.0)
    _pump(qapp, 0.02)
    surface.wait_real_cursor()
    assert not surface.real_cursor_hidden
    hider.hide_ok = True
    surface.cursor_to((410, 300), duration_s=0.0)
    _pump(qapp, 0.02)
    surface.wait_real_cursor()
    assert hider.calls == ["hide", "hide"] and surface.real_cursor_hidden


def test_a_click_at_the_pointer_presses_it(qapp, driving) -> None:  # type: ignore[no-untyped-def]
    import time

    surface, _hider = driving
    surface.cursor_to((400, 300), duration_s=0.0)
    _pump(qapp, ptr.APPEAR_S + 0.05)
    surface.pulse((700, 700), "click")  # somewhere else: no press
    _pump(qapp, 0.0)
    assert not surface.pointer_motion.animating(time.monotonic())
    surface.pulse((403, 302), "click")
    _pump(qapp, 0.0)
    now = time.monotonic()
    assert surface.pointer_motion.animating(now)
    s = surface.pointer_motion.sample(now + ptr.PRESS_S * ptr.PRESS_DOWN)
    assert s is not None and s.scale < 0.9


def test_reduced_motion_jumps_the_pointer(qapp, driving, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    surface, _hider = driving
    monkeypatch.setenv("TANDEM_UI_REDUCE_MOTION", "1")
    surface.cursor_to((400, 300), duration_s=0.5)
    qapp.processEvents()
    (overlay,) = surface.overlays
    assert overlay.pointer_tip == overlay.screen_map.to_local((400, 300))


def test_close_gives_the_real_pointer_back(qapp, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from tandem.host import native
    from tandem.ui.bridge import QtSurface

    monkeypatch.setattr(native, "cursor_pos", lambda: (100, 100))
    hider = FakeHider()
    surface = QtSurface(exclude_from_capture=False, cursor_hider=hider)
    surface.set_state(SessionState.ACTING)
    surface.cursor_to((300, 300), duration_s=0.0)
    _pump(qapp, 0.02)
    surface.wait_real_cursor()
    assert surface.real_cursor_hidden
    surface.close()  # waits for the restore: no wait_real_cursor() here on purpose
    assert hider.calls[-1] == "restore" and not surface.real_cursor_hidden
    surface.close()  # twice is harmless
    assert hider.calls.count("restore") == 1


def test_drawn_pointer_can_be_turned_off(qapp, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from tandem.ui.bridge import QtSurface

    hider = FakeHider()
    surface = QtSurface(exclude_from_capture=False, claude_cursor=False, cursor_hider=hider)
    surface.set_state(SessionState.ACTING)
    surface.cursor_to((300, 300), duration_s=0.0)
    _pump(qapp, 0.02)
    assert not surface.pointer_motion.visible and hider.calls == []
    surface.close()


def test_pointer_near_the_edge_flips_its_tag_for_every_overlay(qapp, driving) -> None:  # type: ignore[no-untyped-def]
    surface, _hider = driving
    (overlay,) = surface.overlays
    x1, y1 = overlay.screen_map.phys[2], overlay.screen_map.phys[3]
    surface.cursor_to((x1 - 3, y1 - 3), duration_s=0.0)
    _pump(qapp, 0.02)
    assert overlay._pointer is not None and overlay._pointer.flip == (True, True)


def test_pointer_straddling_two_monitors_draws_on_both(qapp) -> None:  # type: ignore[no-untyped-def]
    from tandem.ui.overlay import Overlay

    left = ScreenMap("L", "", (0, 0, 800, 600), (0, 0, 800, 560), (0.0, 0.0), 1.0)
    right = ScreenMap("R", "", (800, 0, 2000, 900), (800, 0, 2000, 860), (800.0, 0.0), 1.5)
    a, b = Overlay(left, None, exclude_from_capture=False), Overlay(right, None,
                                                                    exclude_from_capture=False)
    try:
        middle = ptr.PointerSample((400.0, 300.0), 1.0, 1.0)
        for o in (a, b):
            o.set_pointer(middle)
        assert a.pointer_tip == (400.0, 300.0) and b.pointer_tip is None
        assert a.isVisible() and not b.isVisible()
        edge = ptr.PointerSample((795.0, 300.0), 1.0, 1.0)  # tip on L, tag spills onto R
        for o in (a, b):
            o.set_pointer(edge)
        assert a.pointer_tip == (795.0, 300.0)
        assert b.pointer_tip == pytest.approx((-5 / 1.5, 200.0))
        assert b.isVisible()
        for o in (a, b):
            o.set_pointer(None)
        assert a.pointer_tip is None and not a.isVisible() and not b.isVisible()
    finally:
        a.close()
        b.close()


def test_a_long_word_stays_on_the_card(qapp):
    from PySide6.QtGui import QFontMetricsF

    from tandem.ui import pill, theme

    font = theme.font(14)
    lines = pill.wrap_lines("Remember " + "x" * 130, font, 300, 9)
    assert "".join(lines).replace(" ", "") == "Remember" + "x" * 130
    assert all(QFontMetricsF(font).horizontalAdvance(line) <= 300 for line in lines)
