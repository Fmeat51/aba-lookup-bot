"""
utils/ranks.py

Persistent rank storage for the whitelist system.

`OWNER_IDS` always comes from `.env` — owners cannot be removed by a
command, so you can never lock yourself out. Admins, whitelisted users and
the whitelist on/off switch are stored in `data/ranks.json` (gitignored) and
seeded from `.env` the first time the bot runs.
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
        self.whitelisted: set[int] = set()
        self.whitelist_enabled: bool = config.WHITELIST_ENABLED
        self.load()

    # ── persistence ─────────────────────────────────────────────────────────
    def load(self) -> None:
        if not self.path.exists():
            self.admins = set(config.ADMIN_IDS)
            self.whitelisted = set(config.WHITELISTED_IDS)
            self.whitelist_enabled = config.WHITELIST_ENABLED
            self.save()
            return

        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("could not read %s (%s); falling back to .env seeds", self.path, exc)
            self.admins = set(config.ADMIN_IDS)
            self.whitelisted = set(config.WHITELISTED_IDS)
            self.whitelist_enabled = config.WHITELIST_ENABLED
            return

        self.admins = {int(i) for i in raw.get("admins", [])}
        self.whitelisted = {int(i) for i in raw.get("whitelisted", [])}
        self.whitelist_enabled = bool(raw.get("whitelist_enabled", config.WHITELIST_ENABLED))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "whitelist_enabled": self.whitelist_enabled,
            "admins": sorted(self.admins),
            "whitelisted": sorted(self.whitelisted),
        }
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    # ── queries ─────────────────────────────────────────────────────────────
    @property
    def owners(self) -> set[int]:
        return set(config.OWNER_IDS)

    def members(self, rank: str) -> set[int]:
        return self.admins if rank == "admin" else self.whitelisted

    def has(self, rank: str, user_id: int) -> bool:
        return user_id in self.members(rank)

    def is_owner(self, user_id: int) -> bool:
        return user_id in config.OWNER_IDS

    def is_authorized(self, user_id: int) -> bool:
        """Whitelist check used by the global command guard."""
        if not self.whitelist_enabled:
            return True
        return (
            user_id in config.OWNER_IDS
            or user_id in self.admins
            or user_id in self.whitelisted
        )

    # ── mutations ───────────────────────────────────────────────────────────
    def add(self, rank: str, user_id: int) -> bool:
        members = self.members(rank)
        if user_id in members:
            return False
        members.add(user_id)
        self.save()
        return True

    def remove(self, rank: str, user_id: int) -> bool:
        members = self.members(rank)
        if user_id not in members:
            return False
        members.discard(user_id)
        self.save()
        return True

    def set_whitelist_enabled(self, enabled: bool) -> None:
        self.whitelist_enabled = enabled
        self.save()


store = RankStore()
