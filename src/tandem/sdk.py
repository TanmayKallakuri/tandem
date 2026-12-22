"""Anthropic's library, loaded once tandem is on screen.

It is made of thousands of small modules, which takes seconds, and much longer on the first
start after installing, when Windows checks every new file. So nothing imports it at the top of
a module. ``preload`` fetches it on a thread of its own, async code awaits ``load`` before it
first uses it, and after that ``import anthropic`` inside a function costs nothing.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import threading

log = logging.getLogger(__name__)

_loaded = threading.Event()


class LoadError(RuntimeError):
    """The library is there but can't be loaded: a file is missing, or something blocks one."""


def _load() -> None:
    importlib.import_module("anthropic")  # waits if another thread is at it already
    _loaded.set()


def preload() -> None:
    """Start loading it, so that it is there when Claude is first needed."""
    def run() -> None:
        try:
            _load()
        except Exception:  # whoever awaits load() gets to hear about it
            log.exception("loading Anthropic's library failed")

    if not _loaded.is_set():
        # A daemon: quitting doesn't wait for it.
        threading.Thread(target=run, name="tandem-load-sdk", daemon=True).start()


async def load() -> None:
    """Return once ``import anthropic`` no longer holds anything up, or raise LoadError."""
    if not _loaded.is_set():
        try:
            await asyncio.to_thread(_load)
        except Exception as exc:
            raise LoadError(f"{type(exc).__name__}: {exc}") from exc
