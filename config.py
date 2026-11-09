"""
Central configuration for the ABA lookup bot.

Everything environment-specific lives in `.env` (never commit it).
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _ids(name: str) -> list[int]:
    """Parse a comma/semicolon separated list of discord ids."""
    raw = os.getenv(name, "")
    ids: list[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return ids


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip())
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


# ──────────────────────────────────────────────
#  Discord
# ──────────────────────────────────────────────
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
OWNER_IDS = _ids("OWNER_IDS")               # always have full access
DEBUG_GUILDS = _ids("DEBUG_GUILDS") or None  # None -> global commands

# Seeds for data/ranks.json — only used the first time that file is created.
ADMIN_IDS = _ids("ADMIN_IDS")
WHITELIST_ENABLED = _bool("WHITELIST_ENABLED", True)

# ──────────────────────────────────────────────
#  ABA websocket gateway
# ──────────────────────────────────────────────
ABA_WS_HOST = os.getenv("ABA_WS_HOST", "0.0.0.0").strip() or "0.0.0.0"
ABA_WS_PORT = _int("ABA_WS_PORT", 8765)
ABA_WS_TOKEN = os.getenv("ABA_WS_TOKEN", "").strip()

# Separate from the lookup gateway so both Roblox scripts can stay connected.
SCAN_WS_HOST = os.getenv("SCAN_WS_HOST", "127.0.0.1").strip() or "127.0.0.1"
SCAN_WS_PORT = _int("SCAN_WS_PORT", 8766)
SCAN_WS_TOKEN = os.getenv("SCAN_WS_TOKEN", "").strip()
SCAN_INTERVAL = max(1, _int("SCAN_INTERVAL", 8))
# DM again while the player is still in a lobby, even if nothing changed.
SCAN_REALERT = max(1, _int("SCAN_REALERT", 8))

# ──────────────────────────────────────────────
#  AI (Gemini) — used by /ask
# ──────────────────────────────────────────────
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = (
    os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite-preview").strip()
    or "gemini-3.1-flash-lite-preview"
)

# ──────────────────────────────────────────────
#  Runtime files
# ──────────────────────────────────────────────
DATA_DIR = BASE_DIR / "data"
RANKS_FILE = DATA_DIR / "ranks.json"
SCANS_FILE = DATA_DIR / "scans.json"
SKINS_FILE = BASE_DIR / "utils" / "aba-skins.json"

# ──────────────────────────────────────────────
#  Cooldowns & limits
# ──────────────────────────────────────────────
COOLDOWN_API: int = 5       # seconds between /aba-lookup calls per user

# ──────────────────────────────────────────────
#  Embed colors
# ──────────────────────────────────────────────
COLOR_OK = 0x57F287
COLOR_ERROR = 0xED4245
COLOR_WARNING = 0xFEE75C
COLOR_INFO = 0x8F8C8C
