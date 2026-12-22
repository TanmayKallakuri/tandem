"""Conversational voice for tandem: always-listening mic, local Whisper, SAPI speech, barge-in.

Public surface: ``VoiceConfig``, ``VoiceSession``, ``classify`` / ``Intent`` / ``IntentKind``.
Heavy modules (faster_whisper, sounddevice, comtypes) are imported lazily inside the classes
that need them, so importing this package is cheap.
"""

from tandem.voice.config import VoiceConfig
from tandem.voice.intents import Intent, IntentKind, classify
from tandem.voice.session import VoiceSession

__all__ = ["Intent", "IntentKind", "VoiceConfig", "VoiceSession", "classify"]
