"""Keeps pictures of your screen from staying on disk in Claude Code's folder.

With ``backend = "cli"``, tandem talks to Claude through Claude Code. That saves the first
picture of each request under ~/.claude/projects and removes it when the session ends in an
orderly way: hours later if tandem stays open, and never if it crashes. So tandem deletes those
pictures itself, as soon as they appear, and clears out what a crash left behind when it starts.

Only the folder that belongs to tandem's own working directory is ever touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path

log = logging.getLogger(__name__)

SWEEP_S = 0.2
_NAME_MAX = 200  # Claude Code shortens longer folder names and adds a hash


def _folders(workdir: Path) -> list[Path]:
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    names = {re.sub(r"[^a-zA-Z0-9]", "-", str(p)) for p in (workdir, workdir.resolve())}
    short = {n for n in names if len(n) <= _NAME_MAX}
    out = [root / n for n in short if (root / n).is_dir()]
    for n in names - short:
        out += [d for d in root.glob(n[:_NAME_MAX] + "-*") if d.is_dir()]
    return out


def sweep(workdir: Path, *, tidy: bool = True) -> int:
    """Delete saved pictures from tandem's sessions. Returns how many went. ``tidy`` removes
    empty folders too; not during a request, when Claude Code may be about to use one."""
    gone = 0
    for folder in _folders(workdir):
        for picture in folder.glob("*/tool-results/image-*"):
            try:
                picture.unlink()
                gone += 1
            except FileNotFoundError:
                pass
            except OSError as exc:  # still being written: the next sweep gets it
                log.debug("could not delete a saved picture yet: %s", exc.strerror)
        if not tidy:
            continue
        for sub in (*folder.glob("*/tool-results"), *folder.glob("*")):
            with contextlib.suppress(OSError):
                sub.rmdir()  # only if empty
    return gone


@contextlib.asynccontextmanager
async def swept(workdir: Path) -> AsyncIterator[None]:
    """Sweeps for as long as the block runs, and once more at its end."""
    async def loop() -> None:
        while True:
            await asyncio.to_thread(sweep, workdir, tidy=False)
            await asyncio.sleep(SWEEP_S)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        sweep(workdir)
