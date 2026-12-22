"""App glue: spoken reviews and utterance routing."""

from __future__ import annotations

import pytest

from tandem.contracts import Review, ReviewDecision, Verdict
from tandem.glue import SpokenReviewer, route_utterance


class Inner:
    async def ask(self, review, step, *, countdown_s):
        return ReviewDecision.PROCEED


@pytest.mark.parametrize("verdict,needle", [
    (Verdict.REVIEW, "Continuing"), (Verdict.APPROVE, "okay"), (Verdict.HANDOFF, "Your turn"),
])
async def test_spoken_reviewer_reads_the_card(verdict, needle):
    said: list[str] = []
    r = SpokenReviewer(Inner(), said.append)
    out = await r.ask(Review(verdict, "Sends the email to Dana"), "click", countdown_s=4)
    assert out is ReviewDecision.PROCEED
    assert said and needle in said[0] and "Dana" in said[0]


@pytest.mark.parametrize("text,running,paused,pending,kind", [
    ("stop", True, False, False, "stop"),
    ("stop", False, False, False, "ignore"),
    ("yes", False, False, True, "approve"),
    ("go ahead", False, True, False, "ignore"),
    ("no", False, False, True, "decline"),
    ("no", True, False, False, "stop"),
    ("hold on", True, False, False, "pause"),
    ("continue", True, True, False, "resume"),
    ("stop listening", False, False, False, "mute"),
    ("open the March invoice in Outlook", False, False, False, "task"),
    ("also attach the PDF", True, False, False, "steer"),
    ("stop the timer in Clock", False, False, False, "task"),
])
def test_route_utterance(text, running, paused, pending, kind):
    assert route_utterance(text, running=running, paused=paused,
                           review_pending=pending).kind == kind


def test_spoken_prompts_never_contain_control_words():
    import asyncio

    from tandem.voice.intents import IntentKind, classify
    said: list[str] = []
    r = SpokenReviewer(Inner(), said.append)
    for v in (Verdict.REVIEW, Verdict.APPROVE, Verdict.HANDOFF):
        asyncio.run(r.ask(Review(v, "Sends it"), "click", countdown_s=1))
    for line in said:
        for chunk in line.replace(":", ".").split("."):
            if chunk.strip():
                assert classify(chunk).kind is IntentKind.TASK, chunk


@pytest.mark.parametrize("text,woke,rest", [
    ("Hey Claude, open Notepad", True, "open Notepad"),
    ("hey claude open notepad.", True, "open notepad."),
    ("Hey, Claude. Write a haiku", True, "Write a haiku"),
    ("Hi Cloud, open Chrome", True, "open Chrome"),
    ("Claude, stop", True, "stop"),
    ("Hey Claude.", True, ""),
    ("cloud storage is full", False, "cloud storage is full"),
    ("Okay.", False, "Okay."),
    ("open notepad", False, "open notepad"),
])
def test_strip_wake(text, woke, rest):
    from tandem.glue import strip_wake
    assert strip_wake(text) == (woke, rest)


@pytest.mark.parametrize("text,running,awake,kind", [
    ("Okay.", False, False, "ignore"),            # room chatter while idle
    ("I mean, we'll see", True, False, "ignore"),  # chatter during a task
    ("Hey Claude, open Notepad", False, False, "task"),
    ("Hey Claude", False, False, "wake"),
    ("also attach the PDF", True, True, "steer"),  # follow-up window
    ("also attach the PDF", True, False, "ignore"),
    ("stop", True, False, "stop"),                 # control words need no wake word
    ("Hey Claude, stop", True, False, "stop"),
])
def test_route_with_wake_word(text, running, awake, kind):
    assert route_utterance(text, running=running, paused=False, review_pending=False,
                           awake=awake).kind == kind


@pytest.mark.parametrize("text,kind", [
    ("Thank you.", "ignore"), ("Thanks for watching.", "ignore"), ("Good morning.", "ignore"),
    ("🎵Music🎵", "ignore"), ("Hey Claude, thank you", "wake"),
])
def test_whisper_phantoms_are_not_requests(text, kind):
    assert route_utterance(text, running=False, paused=False, review_pending=False,
                           awake=True).kind == kind


@pytest.mark.parametrize("text,woke", [
    ("Claude, open Notepad", True), ("Claude.", True), ("Claude", True),
    ("Claude - open Notepad", True), ("Hey Claude open Notepad", True),
    ("Claude Code is open", False), ("Claude's answer was wrong", False),
    ("Claude-based tools", False),
    ("Claude is really good at this", False), ("Okay, cloud storage is full", False),
    ("Okay cloud, open Chrome", True), ("Okay Claude open Chrome", True),
])
def test_bare_name_needs_a_pause(text, woke):
    from tandem.glue import strip_wake
    assert strip_wake(text)[0] is woke


async def test_spoken_reviewer_records_when_the_card_went_up():
    r = SpokenReviewer(Inner(), lambda _: None, clock=lambda: 42.0)
    await r.ask(Review(Verdict.ALLOW, ""), "click", countdown_s=0)
    assert r.review_started_at is None
    await r.ask(Review(Verdict.APPROVE, "Sends it"), "click", countdown_s=0)
    assert r.review_started_at == 42.0 and r.review_verdict is Verdict.APPROVE


@pytest.mark.parametrize("text", ["yeah", "Sure.", "sounds good"])
def test_casual_yes_does_not_hand_control_back(text):
    assert route_utterance(text, running=True, paused=True, review_pending=False).kind \
        == "ignore"


@pytest.mark.parametrize("text", ["continue", "resume", "go on", "carry on", "keep going"])
def test_explicit_phrases_resume(text):
    assert route_utterance(text, running=True, paused=True, review_pending=False).kind \
        == "resume"


@pytest.mark.parametrize(("text", "kind"), [
    ("yes", "approve"), ("Go ahead.", "approve"), ("Yes, go ahead", "approve"),
    ("approve", "approve"), ("confirm", "approve"), ("yeah", "ignore"), ("sure", "ignore"),
    ("okay go", "ignore"), ("sounds good", "ignore"),
])
def test_review_card_needs_an_unmistakable_yes(text, kind):
    assert route_utterance(text, running=True, paused=False, review_pending=True).kind == kind


@pytest.mark.parametrize("text", ["Stop, stop.", "Okay, stop.", "No, stop!", "Stop, Claude.",
                                  "Hey Claude, stop.", "oh stop it"])
def test_stop_with_filler_stops(text):
    assert route_utterance(text, running=True, paused=False, review_pending=False,
                           awake=False).kind == "stop"
