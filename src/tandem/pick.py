"""Which Claude takes a request, going by what the person says.

On Auto every request starts with the quickest Claude unless the words already say it's a bigger
job, or the person asks for more care. This is only the first guess, made in no time and without
a request to anyone: the quickest Claude can still hand a job over once it has seen the screen
(`hand_over` in `tandem.api_brain`), and tandem moves it up when things go wrong.

A wrong guess is cheap either way: too low and the job is handed over a second later, too high
and it takes a little longer. So the rules stay few and plain. They know English; in any other
language the quickest Claude starts and decides for itself.
"""

from __future__ import annotations

import re

from .config import TIERS, Tier

MANY_WORDS = 40  # a request this long has more to it, whatever the words are
MANY_STEPS = 4  # as many things to do, one after the other
LOOK_AT = 2000  # characters of a request that are looked at


def _any(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in patterns))


# All of these are for words without apostrophes (see `_plain`): speech and hurried typing leave
# them out anyway.

# What they want typed or searched for isn't about how hard the job is.
_QUOTED = re.compile(r"\"[^\"]*\"|(?<!\w)'[^']*'(?!\w)")
_DICTATED = re.compile(
    r"(?:(?:^|[,.;:!?] |\b(?:and|then|to|please|just|now|you) )type\b"
    r"|(?:^|[,.;:!?] |\b(?:and|then|please|just|now) )(?:text|message|tell) "
    r"(?!(?:me|us|claude|opus|sonnet|haiku)\b)\w+\b"
    r"|\b(?:reply|message|text|email|mail|letter|note|comment|post|write|answer|respond|review|one|"
    r"button|link|tab)\b[^,.;]*?\b(?:saying|that says?)\b"
    r"|\band say\b).*?(?=,? (?:and )?then\b|$)")
_SEARCHED = re.compile(r"\b(?:search for|google|look up)\b.*?(?=\s(?:and|then)\b|[,.;]|$)")
_DONE_ALREADY = re.compile(r"^\([^)]*\)\s*")  # "(Opened Notepad; it is open and in front now.)"

# A Claude by its name, and not a poem or a sound format: "use opus for this", "opus please".
_NOT_THAT_ONE = re.compile(
    r"\b(?:dont|do not|not|never|no need|avoid|without)\b(?: (?:need|want|have|to|use|using|with|"
    r"ask|try|get|switch|go|the|claude))* (?:opus|sonnet|haiku)\b")
_CALLED = (r"(?:^|\b(?:use|with|ask|get|try|let|tell|switch to|go to) )(?:the )?(?:claude )?{}"
           r"(?= model\b|[,.;:!?]|$| (?:please|for|to|and|then|now|here|instead|again|do|does|"
           r"handle|take|this time|(?:on|with) (?:this|that|it))\b)")
_NAMED: tuple[tuple[Tier, re.Pattern[str]], ...] = (
    ("careful", re.compile(_CALLED.format("opus"))),
    ("default", re.compile(_CALLED.format("sonnet"))),
    ("fastest", re.compile(_CALLED.format("haiku"))),
)
_CARE = _any(
    r"\bthink (?:\w+ )?(?:hard|harder|carefully|deeply)\b",
    r"\bthink (?:it|this|that) through\b", r"\btake your time\b", r"\bbe (?:\w+ )?careful\b",
    r"\bcarefully\b", r"\bthis (?:one )?is (?:\w+ )?(?:tricky|hard|difficult|complicated)\b",
)

_BIGGER = _any(
    r"\bcompare\b", r"\bresearch\b", r"\binvestigate\b", r"\btroubleshoot\b", r"\bdebug\b",
    r"\bdiagnose\b", r"\banaly[sz]e\b", r"\bfigure (?:\w+ )?out\b", r"\bwork out\b",
    r"\bfind out (?:why|how|which|if|whether)\b", r"\bsort (?:\w+ ){0,3}out\b",
    r"\b(?:re)?organi[sz]e\b", r"\b(?:clean|tidy) (?:\w+ ){0,3}up\b",
    r"\bfill (?:\w+ ){0,3}(?:in|out)\b",
    r"\bplan (?:a|an|my|our|out)\b", r"\bbook (?:a|an|me|us)\b", r"\b(?:install|configure)\b",
    r"\bwhy (?:is|are|does|do|did|wont|isnt|arent|doesnt|dont|cant)\b", r"\bstep by step\b",
    r"\b(?:find|pick|choose|buy|get)\b.*\b(?:cheapest|best)\b",
    r"\b(?:rename|sort|move|copy|reply to|answer|go through|update|check|download|delete)"
    r" (?:all|every|each)\b",
    r"\bfor (?:each|every)\b",
)
_STEP = re.compile(
    r"\b(?:open|go to|click|select|copy|paste|save|send|download|upload|create|make|add|find|"
    r"search|move|rename|reply|attach|export|import|insert|change|set|write|delete|remove|share|"
    r"print|check|put|turn|format)\b")

_IT = r"\b(?:(?:that|this|it)(?: is| was)?|thats|its)"
_NOPE = r"^(?:(?:no|nope|nah)[,.! ]+)*(?:no|nope|nah)"
_FINE = (r"(?!(?:thanks|thank|problem|need|worries|rush|hurry|matter|more|fine|ok|okay|good|great|"
         r"perfect|done|all good)\b"
         r"|(?:thats|that is|its|it is|this is|im|i am|were|youre) (?:(?!not\b)\w+ )?"
         r"(?:fine|ok|okay|all|good|great|perfect|done|enough|alright|right|correct)\b)")
_WRONG = _any(
    _IT + r" (?:still )?(?:the )?"
    r"(?:wrong|incorrect|broken|not (?:right|correct|working|it|what|the|good|there))\b",
    r"\b(?:that|this|it) (?:isnt|wasnt|did not|didnt|does not|doesnt) "
    r"(?:right|correct|work(?:ing)?|it|what|help(?:ing)?|do anything)\b",
    r"\b(?:that|this|it) (?:did nothing|failed)\b", r"\bnothing happened\b", r"\bnot what i\b",
    r"\byou (?:missed|forgot|skipped|didnt|did not|misunderstood)\b",
    r"\byou (?:\w+ ){1,4}wrong\b", r"^wrong\b",
    r"\bwrong (?:one|window|button|file|folder|place|app|tab|page|person|name|date)\b",
    r"(?:^|[,.;!?] |\b(?:please|and|then|just|now|so|you|lets|no|ok|okay|wrong|work) )"
    r"try (?:it |that |this )?again\b(?! later)",
    r"\bstill (?:not|wrong|broken|isnt|doesnt|didnt)\b",
    r"^(?:no[,.! ]+)?not (?:that|this|there|what)\b",
    # "No, the blue one" and, as speech has no commas, "no the blue one", but not "no rush"
    _NOPE + r"[,.!]+ ?" + _FINE + r"[a-z]",
    _NOPE + " " + _FINE + r"(?:the|that|thats|not|i|im|it|its|you|this|these|those|wrong|other|on|"
    r"in|to|left|right|click)\b",
)
_GO_ON = re.compile(
    r"^(?:(?:ok|okay|yes|now|please|and)[,. ]+)*(?:go on|go ahead|continue|resume|carry on|"
    r"keep going|finish (?:it|that|this|up))\b")


def _plain(text: str) -> str:
    if len(text) > LOOK_AT:  # what they ask for comes first or last; the rest is something pasted
        text = f"{text[:LOOK_AT * 3 // 4]} {text[-LOOK_AT // 4:]}"
    t = text.lower().replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    t = _DONE_ALREADY.sub("", " ".join(t.split()))
    for rule in (_QUOTED, _DICTATED, _SEARCHED):
        t = rule.sub(" ", t)
    return " ".join(t.replace("'", "").split())


def _by_name(plain: str) -> Tier | None:
    plain = " ".join(_NOT_THAT_ONE.sub(" ", plain).split())
    return next((tier for tier, rule in _NAMED if rule.search(plain)), None)


def named(text: str) -> Tier | None:
    """The Claude they ask for by its name, if they do. Then it's not for tandem to choose."""
    return _by_name(_plain(text))


def above(tier: Tier) -> Tier:
    """The next stronger Claude, or the strongest there is."""
    return TIERS[min(TIERS.index(tier) + 1, len(TIERS) - 1)]


def for_request(text: str, last: Tier | None = None) -> Tier:
    """Who starts on a new request. ``last``: who did the previous one in this conversation."""
    plain = _plain(text)
    asked = _by_name(plain)
    if asked is not None:
        return asked
    if _CARE.search(plain):
        return TIERS[-1]
    if last is not None:
        if _WRONG.search(plain):
            return above(last)  # that one had its try
        if _GO_ON.search(plain):
            return last
    if (_BIGGER.search(plain) or len(plain.split()) > MANY_WORDS
            or len(_STEP.findall(plain)) >= MANY_STEPS):
        return "default"
    return "fastest"


def for_remark(text: str, now: Tier) -> Tier:
    """Who goes on after something they say while ``now`` is at work. Only by name a weaker one:
    it would have to find its way into the job first."""
    plain = _plain(text)
    asked = _by_name(plain)
    if asked is not None:
        return asked
    if _CARE.search(plain):
        return TIERS[-1]
    # "No, the blue one" is a detail, not a reason for the strongest.
    return "default" if now == "fastest" and _WRONG.search(plain) else now
