"""
utils/ranks.py

Persistent rank storage for the command whitelist.

Access model
────────────
owner  — IDs from OWNER_IDS in `.env`. Can use every command and manage admins.
admin  — stored in `data/ranks.json`. Can use every command.
When the whitelist is on, anyone else is denied.

Owners always come from `.env`, so you can never lock yourself out.
Admins and the whitelist on/off switch persist in `data/ranks.json`
(seeded from `.env` the first time the bot runs).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import config

logger = logging.getLogger("aba_bot.ranks")


class RankStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config.RANKS_FILE
        self.admins: set[int] = set()
        self.whitelist_enabled: bool = config.WHITELIST_ENABLED
        self.load()

    # ── persistence ─────────────────────────────────────────────────────────
    def load(self) -> None:
        if not self.path.exists():
            self.admins = set(config.ADMIN_IDS)
            self.whitelist_enabled = config.WHITELIST_ENABLED
            self.save()
            return

        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("could not read %s (%s); falling back to .env seeds", self.path, exc)
            self.admins = set(config.ADMIN_IDS)
            self.whitelist_enabled = config.WHITELIST_ENABLED
            return

        self.admins = {int(i) for i in raw.get("admins", [])}
        self.whitelist_enabled = bool(raw.get("whitelist_enabled", config.WHITELIST_ENABLED))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "whitelist_enabled": self.whitelist_enabled,
            "admins": sorted(self.admins),
        }
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    # ── queries ─────────────────────────────────────────────────────────────
    @property
    def owners(self) -> set[int]:
        return set(config.OWNER_IDS)

    def is_owner(self, user_id: int) -> bool:
        return user_id in config.OWNER_IDS

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admins

    def is_authorized(self, user_id: int) -> bool:
        """Whitelist check used by the global command guard."""
        if not self.whitelist_enabled:
            return True
        return self.is_owner(user_id) or self.is_admin(user_id)

    # ── mutations (owners only, enforced by the cog) ────────────────────────
    def add_admin(self, user_id: int) -> bool:
        if user_id in self.admins:
            return False
        self.admins.add(user_id)
        self.save()
        return True

    def remove_admin(self, user_id: int) -> bool:
        if user_id not in self.admins:
            return False
        self.admins.discard(user_id)
        self.save()
        return True

    def set_whitelist_enabled(self, enabled: bool) -> None:
        self.whitelist_enabled = enabled
        self.save()


store = RankStore()
