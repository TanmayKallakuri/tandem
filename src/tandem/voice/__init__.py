"""Conversational voice for tandem: always-listening mic, local Whisper, system speech, barge-in.

Public surface: ``VoiceConfig``, ``VoiceSession``, ``classify`` / ``Intent`` / ``IntentKind``.
Heavy modules (faster_whisper, sounddevice, comtypes) are imported lazily inside the classes
that need them, and ``VoiceSession`` (numpy) when somebody asks for it, so importing this
package is cheap.
"""

from typing import TYPE_CHECKING, Any

from tandem.voice.config import VoiceConfig
from tandem.voice.intents import Intent, IntentKind, classify

if TYPE_CHECKING:
    from tandem.voice.session import VoiceSession

__all__ = ["Intent", "IntentKind", "VoiceConfig", "VoiceSession", "classify"]


def __getattr__(name: str) -> Any:
    if name == "VoiceSession":
        from tandem.voice.session import VoiceSession

        return VoiceSession
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
