"""The Anthropic API key, kept in Windows Credential Manager (never in a file or argv).

`tandem set-api-key` stores it; the app reads it. ANTHROPIC_API_KEY is only a fallback when
the user explicitly chose ``backend = "api"``: a stray environment variable, perhaps their
employer's, must never be billed for tandem without them saying so.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

TARGET = "tandem/anthropic-api-key"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_adv = ctypes.WinDLL("advapi32", use_last_error=True)
_adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
_adv.CredReadW.restype = wintypes.BOOL
_adv.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
_adv.CredWriteW.restype = wintypes.BOOL
_adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
_adv.CredDeleteW.restype = wintypes.BOOL
_adv.CredFree.argtypes = [ctypes.c_void_p]
_adv.CredFree.restype = None


def read_stored_key() -> str | None:
    ptr = ctypes.POINTER(_CREDENTIALW)()
    if not _adv.CredReadW(TARGET, CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        return None
    try:
        cred = ptr.contents
        raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        return raw.decode("utf-16-le", errors="ignore").strip() or None
    finally:
        _adv.CredFree(ptr)


def store_key(key: str) -> bool:
    blob = key.strip().encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIALW()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = TARGET
    cred.Comment = "Anthropic API key used by tandem"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = "tandem"
    return bool(_adv.CredWriteW(ctypes.byref(cred), 0))


def delete_key() -> bool:
    return bool(_adv.CredDeleteW(TARGET, CRED_TYPE_GENERIC, 0))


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
