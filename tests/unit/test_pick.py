"""Which Claude starts, going by what people say. The sentences are what counts here: typed
ones, and spoken ones without punctuation."""

import time

import pytest

from tandem.config import TIERS
from tandem.pick import LOOK_AT, above, for_remark, for_request, named

HAIKU, SONNET, OPUS = TIERS


@pytest.mark.parametrize("text", [
    "open my downloads folder",
    "Click the blue button",
    "play some jazz on Spotify",
    "scroll to the bottom and click accept",
    "turn on dark mode",
    "open Notepad, write a haiku about Mondays and save it",
    "search for the best way to compare phones",  # only what to search for
    "google why is the sky blue",
    'type "compare these two and be careful"',
    "type take your time and think hard",
    "reply to Dana saying that is wrong, try again",  # not about tandem
    "open the plan document",
    "find Dana's last email",
    "select all the text",
    "(Opened Notepad; it is open and in front now.) write a haiku",
    "click the button that says compare",
    "don't use opus", "dont use opus", "no need to use opus", "you dont need to use opus",
    "text dad drive carefully", "message Sam be careful", "tell Dana to compare the two",
    "ask haiku about spring", "get opus one wine prices", "with opus codec export the video",
    "use sonnet form to write a poem",
    "wo ist meine letzte rechnung",  # any other language: Haiku looks and decides
    "",
])
def test_quick_jobs_go_to_the_quickest(text):
    assert for_request(text) == HAIKU


@pytest.mark.parametrize("text", [
    "compare these two laptops for me",
    "figure out why my printer isn't working",
    "Fill in this form with my address",
    "fill the whole thing out",
    "organize my desktop into folders",
    "clean up my inbox",
    "find me the cheapest flight to Lisbon in March",
    "book a table for two tomorrow",
    "rename all the photos by date",
    "why won't this page load",
    "why won\u2019t this page load",
    "for each row look up the price and put it in column C",
    "open Excel, create a sheet, add my expenses, save it and send it to Dana",
    "search for flights to Rome and compare the prices",
    "ask Sonnet to do it",
    "what type of laptop should I get, compare the two",  # nothing is typed here
    "change the file type and then reorganize all my folders",
    "tell me what it's saying, then compare it with the other page",
    "type hello, and then compare the two documents",
    "i have this meeting tomorrow with the people from the bank and i would like you to look at "
    "the notes from last time and tell me what we said about the loan because i really do not "
    "remember any of it at all and they will ask me",
])
def test_bigger_jobs_go_to_a_stronger_one(text):
    assert for_request(text) == SONNET


@pytest.mark.parametrize("text", [
    "take your time with this one and compare the offers",
    "opus please", "use opus this time", "Opus, close it", "use the opus model",
    "switch to the opus model",
    "let opus do this", "ask claude opus to look at it", "try opus", "use opus and close it",
    "use Opus for this", "switch to claude opus and look at this contract",
    "think really hard about which one is better", "be very careful, it's my tax return",
    "Read this carefully", "this one is tricky",
])
def test_asking_for_care_gets_the_strongest(text):
    assert for_request(text) == OPUS


def test_naming_one_beats_everything_else():
    assert for_request("use haiku and compare these two") == HAIKU
    assert for_request("try again with haiku", OPUS) == HAIKU


@pytest.mark.parametrize("text", [
    "no, that's wrong", "that's not what I meant", "That\u2019s not right", "it didn't work",
    "try again", "try that again please", "you clicked the wrong button",
    "you missed the second one",
    "it's not working", "this isn't working", "that's not working", "that did nothing", "wrong",
    "nope, the other one", "no the blue one", "No, no, the left one", "nothing happened",
    "that's not what I wanted", "you did that one, not what I asked", "can you try again",
    "thats not it", "thats wrong", "thats not right", "its not working", "it isnt working",
    "it doesnt work", "that didnt work", "no thats not it", "you didnt save it",
    "it didnt do anything", "thats the wrong song", "you got it wrong", "no it's the left one",
    "no, that's not right", "no i meant the other",
    "still not right", "not that one", "no the other one", "No, not there", "it's still broken",
])
def test_a_complaint_brings_in_a_stronger_one(text):
    assert for_request(text) == HAIKU  # with nothing before it there's nothing to be wrong
    assert for_request(text, HAIKU) == SONNET
    assert for_request(text, SONNET) == for_request(text, OPUS) == OPUS


@pytest.mark.parametrize("text", ["continue", "ok go on", "keep going", "finish it"])
def test_going_on_is_for_whoever_did_it(text):
    for tier in TIERS:
        assert for_request(text, tier) == tier


@pytest.mark.parametrize("text", [
    "now save it", "no thanks", "no problem, close it", "open Spotify again", "thanks",
    "no rush, open spotify", "no more ads, close that popup", "no, thank you, close it",
    "no that's fine", "no it's ok", "no, that's all", "no i'm good", "no, that's all good",
    "open the folder named try again", "click try again", "no sound, turn it up",
])
def test_an_ordinary_next_request_starts_afresh(text):
    assert for_request(text, OPUS) == HAIKU


def test_remarks_while_claude_works():
    assert for_remark("no, the blue one", HAIKU) == SONNET
    assert for_remark("no, the blue one", SONNET) == SONNET  # a detail, not worth the strongest
    assert for_remark("also attach the invoice", HAIKU) == HAIKU
    assert for_remark("be careful with that", HAIKU) == OPUS
    assert for_remark("also save it", OPUS) == OPUS  # never down in the middle of a job ...
    assert for_remark("use haiku", OPUS) == HAIKU  # ... unless they say so


def test_asking_for_one_by_name():
    assert named("use haiku for this") == HAIKU and named("switch to Claude Opus") == OPUS
    assert named("don't use opus, use haiku") == HAIKU
    assert named("get haiku poems from the web") is named("open it and get sonnet files") is None
    assert named("take your time") is None and named('type "use opus"') is None


def test_a_huge_paste_takes_no_time_and_what_was_asked_still_counts():
    paste = "get " * 50_000
    started = time.perf_counter()
    assert for_request(f"use opus for this: {paste}") == OPUS
    assert for_request(f"{paste} and be careful with it") == OPUS
    assert for_request(paste) == SONNET  # there is a lot to it
    assert time.perf_counter() - started < 0.5
    assert len(paste) > LOOK_AT


def test_above():
    assert [above(t) for t in TIERS] == [SONNET, OPUS, OPUS]
