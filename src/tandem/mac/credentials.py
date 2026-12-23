"""The Anthropic API key, kept in the person's login Keychain (never in a file or argv).

`tandem set-api-key` stores it; the app reads it. ANTHROPIC_API_KEY is only a fallback when
the user explicitly chose ``backend = "api"``: a stray environment variable, perhaps their
employer's, must never be billed for tandem without them saying so.

The item belongs to the exact tandem that stored it, so after an update macOS asks the person
whether the new one may read it: once if they choose "Always Allow", at every start if they
choose "Allow". Reading never waits for that answer. Until there is a yes there is no key, and
one typed into Setup again belongs to the new tandem.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from Foundation import NSData
from Security import (
    SecItemAdd,
    SecItemCopyMatching,
    SecItemDelete,
    SecKeychainSetUserInteractionAllowed,
    errSecAuthFailed,
    errSecInteractionNotAllowed,
    errSecInteractionRequired,
    errSecMissingEntitlement,
    errSecNoSuchAttr,
    errSecParam,
    errSecSuccess,
    errSecUserCanceled,
    kSecAttrAccessible,
    kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
    kSecAttrAccount,
    kSecAttrLabel,
    kSecAttrModificationDate,
    kSecAttrService,
    kSecAttrSynchronizable,
    kSecClass,
    kSecClassGenericPassword,
    kSecReturnAttributes,
    kSecReturnData,
    kSecValueData,
)

log = logging.getLogger(__name__)

SERVICE = "tandem"
ACCOUNT = "anthropic-api-key"
LABEL = "tandem: Anthropic API key"  # what macOS calls it when it asks, and in Keychain Access

_ITEM = {kSecClass: kSecClassGenericPassword, kSecAttrService: SERVICE, kSecAttrAccount: ACCOUNT}
_ONLY_HERE = {kSecAttrAccessible: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
              kSecAttrSynchronizable: False}

_NEEDS_A_YES = (errSecInteractionNotAllowed, errSecInteractionRequired, errSecAuthFailed)
_REFUSED = (errSecUserCanceled, errSecAuthFailed)

_ANSWER_S = 60.0  # how long a new key waits for the person to answer macOS about the old one

_lock = threading.Condition()  # never held while the person is being asked
# When the item last changed, and the key in it or None if we weren't allowed to read it: every
# read may make macOS ask the person, so one answer has to last.
_known: tuple[Any, str | None] | None = None
# While macOS is asking: what to call once they answered.
_question: list[Callable[[], None]] | None = None


def read_stored_key() -> str | None:
    """Never waits for the person: if macOS has to ask them first, it does so in the background
    and there is no key yet (see `when_answered`)."""
    global _known
    with _lock:
        if _question is not None:
            return None
        # Without its secret macOS shows an item to anyone, unasked.
        status, about = SecItemCopyMatching({**_ITEM, kSecReturnAttributes: True}, None)
        if status != errSecSuccess or about is None:
            _known = None
            return None
        changed = about.get(kSecAttrModificationDate)
        if _known is not None and _known[0] == changed:
            return _known[1]
        SecKeychainSetUserInteractionAllowed(False)
        try:
            status, secret = _read_secret()
        finally:
            SecKeychainSetUserInteractionAllowed(True)
        if status in _NEEDS_A_YES:
            _ask(changed)
            return None
        return _learn(changed, status, secret)


def when_answered(call: Callable[[], None]) -> bool:
    """If macOS is asking the person about the key right now: ``call`` once they answered, from
    another thread. False if it isn't asking."""
    with _lock:
        if _question is None:
            return False
        _question.append(call)
        return True


def _read_secret() -> tuple[int, Any]:
    status, secret = SecItemCopyMatching({**_ITEM, kSecReturnData: True}, None)
    return status, secret


def _learn(changed: Any, status: int, secret: Any) -> str | None:
    global _known
    if status in _REFUSED:
        log.warning("macOS didn't let tandem read its API key from the Keychain (%d)", status)
        _known = (changed, None)
        return None
    if status != errSecSuccess or secret is None:
        log.warning("couldn't read the API key from the Keychain (%d)", status)
        return None
    key = bytes(secret).decode("utf-8", errors="ignore").strip() or None
    _known = (changed, key)
    return key


def _ask(changed: Any) -> None:
    """Have macOS ask the person. The answer may take minutes, or never come."""
    global _question
    mine = _question = []

    def wait() -> None:
        global _question
        status, secret = _read_secret()
        with _lock:
            _question = None
            _lock.notify_all()
            _learn(changed, status, secret)
        for call in mine:
            call()

    log.info("macOS is asking whether tandem may read its API key")
    threading.Thread(target=wait, name="tandem-keychain", daemon=True).start()


def _no_question() -> bool:
    """Wait for the answer, if macOS is asking: until then it holds up every change to the item."""
    return _lock.wait_for(lambda: _question is None, _ANSWER_S)


def store_key(key: str) -> bool:
    global _known
    raw = key.strip().encode()
    item = {**_ITEM, kSecAttrLabel: LABEL,
            kSecValueData: NSData.dataWithBytes_length_(raw, len(raw))}
    with _lock:
        if not _no_question():
            log.warning("macOS is still asking about the old API key, so no new one was stored")
            return False
        _known = None
        # Not an update: an item that an earlier tandem made would stay that one's.
        SecItemDelete(_ITEM)
        status, _ = SecItemAdd({**item, **_ONLY_HERE}, None)
        if status in (errSecParam, errSecNoSuchAttr, errSecMissingEntitlement):
            # The login keychain never leaves this Mac anyway, and may not know these.
            status, _ = SecItemAdd(item, None)
    if status != errSecSuccess:
        log.warning("couldn't store the API key in the Keychain (%d)", status)
    return bool(status == errSecSuccess)


def delete_key() -> bool:
    global _known
    with _lock:
        if not _no_question():
            return False
        _known = None
        return bool(SecItemDelete(_ITEM) == errSecSuccess)


def load_api_key(*, allow_env: bool = False) -> str | None:
    """The key stored with ``tandem set-api-key``. Only with ``allow_env`` (the user set
    ``backend = "api"`` themselves) does ANTHROPIC_API_KEY count as a fallback."""
    try:
        key = read_stored_key()
    except (OSError, ValueError):
        key = None
    if key or not allow_env:
        return key
    return os.environ.get("ANTHROPIC_API_KEY", "").strip() or None
