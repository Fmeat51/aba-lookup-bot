"""
utils/scans.py

Watch list for /scan. Persisted so a restart doesn't forget who to watch.
The actual polling only happens while the bot process is running.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import config

logger = logging.getLogger("aba_bot.scans")


class ScanStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config.SCANS_FILE
        # lowercase name -> {name, added_by, added_name, channel_id}
        self.watches: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self.watches = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("could not read %s (%s); starting with an empty list", self.path, exc)
            self.watches = {}
            return

        watches = {}
        for item in raw.get("watches", []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            try:
                added_by = int(item.get("added_by"))
                channel_id = int(item.get("channel_id"))
            except (TypeError, ValueError):
                continue
            watches[name.lower()] = {
                "name": name,
                "added_by": added_by,
                "added_name": str(item.get("added_name") or ""),
                "channel_id": channel_id,
            }
        self.watches = watches

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "watches": [
                self.watches[key]
                for key in sorted(self.watches)
            ],
        }
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def names(self) -> list[str]:
        return [self.watches[key]["name"] for key in sorted(self.watches)]

    def get(self, name: str) -> dict | None:
        return self.watches.get(name.strip().lower())

    def toggle(self, name: str, *, added_by: int, added_name: str, channel_id: int) -> bool:
        """Add the name, or remove it if it is already watched.

        Returns True when the name was added, False when it was removed.
        Matching is case-insensitive. ``added_by`` is the Discord user who
        turned the watch on; that user gets the DM when the player is found.
        """
        key = name.strip().lower()
        if not key:
            raise ValueError("empty username")
        if key in self.watches:
            del self.watches[key]
            self.save()
            return False
        self.watches[key] = {
            "name": name.strip(),
            "added_by": int(added_by),
            "added_name": added_name,
            "channel_id": int(channel_id),
        }
        self.save()
        return True


store = ScanStore()
