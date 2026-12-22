"""When to tell someone, once, that Claude has other speeds than the one they start with."""

from __future__ import annotations

import json
import logging

from .config import config_dir

log = logging.getLogger(__name__)

FILE = "tips.json"
TELL_AFTER = 5  # commands: enough to know what the fastest speed is like


class SpeedTip:
    """Counts finished commands. Only the number is kept, never what was asked."""

    def __init__(self) -> None:
        self.commands, self.told = 0, False
        try:
            data = json.loads((config_dir() / FILE).read_text("utf-8"))
            self.commands, self.told = int(data["commands"]), bool(data["speeds_told"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("%s can't be read; counting from the start", FILE)

    @property
    def due(self) -> bool:
        return not self.told and self.commands >= TELL_AFTER

    def count(self) -> None:
        if not self.told:
            self.commands += 1
            self._save()

    def done(self) -> None:
        """They have been told, or found the speeds on their own."""
        if not self.told:
            self.told = True
            self._save()

    def _save(self) -> None:
        path = config_dir() / FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"commands": self.commands, "speeds_told": self.told})
                            + "\n", encoding="utf-8")
        except OSError:  # it still holds until tandem quits
            log.warning("couldn't save %s", FILE, exc_info=True)
