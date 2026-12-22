import pytest

from tandem.voice.intents import IntentKind, classify

S, P, R, A, D, M, T = (
    IntentKind.STOP, IntentKind.PAUSE, IntentKind.RESUME, IntentKind.APPROVE,
    IntentKind.DECLINE, IntentKind.MUTE, IntentKind.TASK,
)  # fmt: skip

CASES = [
    ("stop", S), ("Stop.", S), ("stop it", S), ("STOP IT!", S), ("cancel that", S),
    ("Cancel that.", S), ("abort", S), ("stop it now", S), ("please stop", S),
    ("Tandem, stop", S), ("stop everything", S),
    ("wait", P), ("Wait.", P), ("hold on", P), ("Hold on!", P), ("pause", P),
    ("hold on a second", P), ("wait a sec please", P), ("hang on", P),
    ("go on", R), ("continue", R), ("resume", R), ("carry on", R), ("Keep going.", R),
    ("yes", A), ("Yes!", A), ("go ahead", A), ("do it", A), ("send it", A),
    ("approve", A), ("okay go", A), ("OK, go.", A), ("yes please", A), ("do it now", A),
    ("no", D), ("No.", D), ("don't", D), ("Don't!", D), ("don\u2019t", D), ("cancel", D),
    ("never mind", D), ("Never mind.", D), ("nope", D), ("don't do it", D),
    ("stop listening", M), ("go to sleep", M), ("Stop listening.", M),
    # tasks that merely contain trigger words
    ("go to the settings page", T), ("stop the timer in Clock", T), ("pause the video", T),
    ("wait for the page to load then click save", T), ("cancel the meeting at 3pm", T),
    ("continue reading the article", T), ("no results found, try again", T),
    ("yes the one on the left", T), ("don't close the browser, open a new tab", T),
    ("open the calculator and add two numbers", T), ("send it to Alex by email", T),
    ("resume the download in Chrome", T), ("hold on to the clipboard contents", T),
    ("go on Twitter", T), ("", T), ("   ", T), ("okay", T), ("abort mission control", T),
]  # fmt: skip


@pytest.mark.parametrize(("text", "kind"), CASES)
def test_classify(text, kind):
    assert classify(text).kind == kind


def test_cases_count():
    assert len(CASES) >= 40


def test_intent_keeps_original_text():
    assert classify("  Stop it!  ").text == "Stop it!"
    assert classify("open notepad").text == "open notepad"


@pytest.mark.parametrize("text", ["Okay, stop listening.", "Claude, go to sleep", "um, mute"])
def test_filler_before_mute_phrases(text):
    assert classify(text).kind is M
