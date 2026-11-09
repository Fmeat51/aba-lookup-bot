"""
cogs/aba.py

Commands
────────
/aba-lookup — look up an aba player's data through the websocket gateway
              fed by utils/aba-lookup.luau (run it in your roblox client).
/aba-export — download that same data as raw json, all of it or one section.

Types
─────
general       — level, prestige, gold, last played, afk timers, ...
transactions  — gold/transaction log
purchases     — crates, characters, emotes, ...
match_logs    — ranked + casual match history
characters    — per-character stats + favorite skins
skins         — unlocked skins vs the full catalog (utils/aba-skins.json)
elo           — elo history vs opponents
quests        — riddle / daily quest progress
other         — esper war team/kills, skin pity, halloween riddle, plus
                everything else (dynamic scan of remaining keys)
"""

from __future__ import annotations

import asyncio
import calendar
import io
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import discord
from discord.ext import commands

import config
from utils import logger as log
from utils.aba_gateway import GatewayOffline, get_gateway
from utils.helpers import NO_DESCRIPTION, build_embed, safe_http_get
log.setup()
logger = log.get("discord_app.aba")

_DM_CONTEXTS = {
    discord.InteractionContextType.guild,
    discord.InteractionContextType.bot_dm,
    discord.InteractionContextType.private_channel,
}
_INSTALLS = {
    discord.IntegrationType.guild_install,
    discord.IntegrationType.user_install,
}

_USERS_API = "https://users.roblox.com/v1"
_THUMBS_API = "https://thumbnails.roblox.com/v1"

_SKINS_FILE = Path(__file__).resolve().parent.parent / "utils" / "aba-skins.json"


def _load_skins_catalog() -> dict[str, list]:
    """Character → every possible skin name (Color1, ColorGold, ...)."""
    try:
        with open(_SKINS_FILE, encoding="utf-8") as f:
            catalog = json.load(f)
        return catalog if isinstance(catalog, dict) else {}
    except (OSError, ValueError):
        logger.warning("aba skins catalog missing or invalid: %s", _SKINS_FILE)
        return {}


_SKINS_CATALOG = _load_skins_catalog()

_LOOKUP_TIMEOUT = 75     # seconds to wait for the roblox client (client gives up at 60s)
_LINES_PER_PAGE = 8      # match log lines per page
_MAX_PAGE_CHARS = 3500

_LOOKUP_TYPES = [
    discord.OptionChoice("general", "general"),
    discord.OptionChoice("transactions", "transactions"),
    discord.OptionChoice("purchases", "purchases"),
    discord.OptionChoice("match logs", "match_logs"),
    discord.OptionChoice("characters", "characters"),
    discord.OptionChoice("skins", "skins"),
    discord.OptionChoice("elo", "elo"),
    discord.OptionChoice("quests", "quests"),
    discord.OptionChoice("other", "other"),
]

_TYPE_DISPLAY = {choice.value: choice.name for choice in _LOOKUP_TYPES}

# ──────────────────────────────────────────────────────────────────────────────
#  lookup cache — reuse recent results instead of re-asking the roblox client
# ──────────────────────────────────────────────────────────────────────────────

_CACHE_TTL = 90       # seconds a lookup result stays fresh
# in-memory only: wiped when the bot process stops. a fresh search clears it,
# so at most the most recent lookup is kept.
_LOOKUP_CACHE: dict[str, tuple[float, dict]] = {}


def _cache_get(key: str) -> tuple[float, dict] | None:
    """Return (age_seconds, data) for a fresh cache entry, else None."""
    entry = _LOOKUP_CACHE.get(key)
    if entry is None:
        return None
    fetched, data = entry
    age = time.monotonic() - fetched
    if age > _CACHE_TTL:
        _LOOKUP_CACHE.pop(key, None)
        return None
    return age, data


def _cache_put(key: str, data: dict) -> None:
    # a fresh search replaces the old cache instead of accumulating entries
    _LOOKUP_CACHE.clear()
    _LOOKUP_CACHE[key] = (time.monotonic(), data)


def _fmt_age(seconds: float) -> str:
    if seconds < 60:
        return "just now"
    return f"{int(seconds // 60)}m ago"


# ──────────────────────────────────────────────────────────────────────────────
#  small formatting helpers
# ──────────────────────────────────────────────────────────────────────────────


def _maybe_json(value: Any) -> Any:
    """The game ships sub-tables as json strings — decode them lazily."""
    if isinstance(value, str) and value[:1] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# the game occasionally answers with a tiny payload full of empty defaults
# instead of real stats. prestige and matchmaking level have non-zero defaults,
# so only level / exp / gold can prove an actual profile was returned.
def _is_blank_lookup(data: dict) -> bool:
    """True when the client sent a payload with no real profile in it."""
    return (
        _num(data.get("Level")) <= 0
        and _num(data.get("EXP")) <= 0
        and _num(data.get("Gold")) <= 0
    )


def _fmt_int(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value) if value not in (None, "") else "—"


def _fmt_duration(value: Any) -> str:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return "—"
    if seconds < 0:
        return "—"
    days, rest = divmod(seconds, 86_400)
    hours, rest = divmod(rest, 3_600)
    minutes = rest // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes and not days:
        parts.append(f"{minutes}m")
    return " ".join(parts) or f"{seconds}s"


def _chunk_pages(lines: list[str], per_page: int) -> list[str]:
    pages, current, size = [], [], 0
    for line in lines:
        current.append(line)
        size += len(line) + 1
        if len(current) >= per_page or size >= _MAX_PAGE_CHARS:
            pages.append("\n".join(current))
            current, size = [], 0
    if current:
        pages.append("\n".join(current))
    return pages or ["nothing recorded."]


def _progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "—"
    filled = max(0, min(width, round(width * done / total)))
    return "█" * filled + "░" * (width - filled)


# ──────────────────────────────────────────────────────────────────────────────
#  roblox user resolution (avatar + created date, best-effort)
# ──────────────────────────────────────────────────────────────────────────────


async def _resolve_roblox_user(query: str) -> dict | None:
    """Resolve a roblox username or user id. Returns None on any failure."""
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            if query.isdigit():
                async with session.get(f"{_USERS_API}/users/{query}") as resp:
                    info = await resp.json(content_type=None) if resp.status == 200 else None
            else:
                async with session.post(
                    f"{_USERS_API}/usernames/users",
                    json={"usernames": [query], "excludeBannedUsers": False},
                ) as resp:
                    body = await resp.json(content_type=None) if resp.status == 200 else None
                    info = ((body or {}).get("data") or [None])[0]

            if not isinstance(info, dict) or not info.get("id"):
                return None
            return {
                "id": int(info["id"]),
                "name": info.get("name") or query,
                "display": info.get("displayName") or info.get("name") or query,
                "created": info.get("created") or "",
            }
    except Exception:
        return None


async def _fetch_avatar(user_id: int | None) -> str:
    if not user_id:
        return ""
    try:
        data = await safe_http_get(
            f"{_THUMBS_API}/users/avatar-headshot",
            params={
                "userIds": str(user_id),
                "size": "150x150",
                "format": "Png",
                "isCircular": "false",
            },
            timeout=8,
        )
        entry = (data.get("data") or [{}])[0]
        return entry.get("imageUrl") or ""
    except Exception:
        return ""


# ──────────────────────────────────────────────────────────────────────────────
#  view builders — each returns (title, pages, footer)
# ──────────────────────────────────────────────────────────────────────────────


def _embed_general(data: dict, roblox: dict | None, target_name: str,
                   avatar: str) -> discord.Embed:
    last_played = "—"
    daily_log = _maybe_json(data.get("DailyLog"))
    if isinstance(daily_log, dict) and daily_log:
        def _day(key: str):
            month, day, year = str(key).split("|")
            return datetime(int(year), int(month), int(day), tzinfo=timezone.utc)
        try:
            newest = max(daily_log, key=_day)
            stamp = _day(newest)
            last_played = (
                f"{discord.utils.format_dt(stamp, style='D')}"
                f" ({discord.utils.format_dt(stamp, style='R')})"
            )
        except (ValueError, TypeError):
            last_played = "—"

    emotes = _maybe_json(data.get("Emotes"))
    emote_str = "—"
    if isinstance(emotes, dict) and emotes:
        try:
            slots = sorted(emotes.items(), key=lambda kv: int(kv[0]))
        except (TypeError, ValueError):
            slots = list(emotes.items())
        emote_str = " · ".join(f"slot {slot}: {name}" for slot, name in slots)

    description = ""
    if roblox:
        description = f"[roblox profile](https://www.roblox.com/users/{roblox['id']}/profile)"

    try:
        prestige = max(0, int(data.get("Prestige")) - 1)
    except (TypeError, ValueError):
        prestige = 0

    return build_embed(
        title=f"aba lookup — {target_name}",
        description=description,
        thumbnail=avatar,
        color=config.COLOR_INFO,
        fields=[
            ("level", _fmt_int(data.get("Level")), True),
            ("prestige", _fmt_int(prestige), True),
            ("gold", _fmt_int(data.get("Gold")), True),
            ("exp", _fmt_int(data.get("EXP")), True),
            ("character", str(data.get("Char") or "—"), True),
            ("halloween candy", _fmt_int(data.get("Candy")), True),
            ("last played", last_played, False),
            ("afk world time", _fmt_duration(data.get("AfkWorldTime")), True),
            ("global afk time", _fmt_duration(data.get("GlobalAFKTimer")), True),
            ("daily bonus", _fmt_int(data.get("DailyBonus")), True),
            ("emotes", emote_str, False),
        ],
    )


def _timestamped_lines(mapping: dict, prettify=None) -> list[str]:
    """Common layout for Transactions/Purchases: newest first, unknown times last."""
    timed, untimed = [], []
    for key, value in mapping.items():
        value = str(value)
        if prettify:
            value = prettify(value)
        try:
            timed.append((int(key), value))
        except (TypeError, ValueError):
            untimed.append(value)
    timed.sort(key=lambda entry: entry[0], reverse=True)
    lines = [f"<t:{ts}:f> — **{value}**" for ts, value in timed]
    lines.extend(f"time unknown — **{value}**" for value in untimed)
    return lines


def _pretty_purchase(value: str) -> str:
    if value.startswith("Emote_"):
        return "emote: " + value[6:].replace("_", " ")
    return value


def _view_transactions(data: dict) -> tuple[str, list[str], str]:
    transactions = _maybe_json(data.get("Transactions"))
    if not isinstance(transactions, dict) or not transactions:
        return "aba transactions", ["no transaction data recorded."], ""

    lines = _timestamped_lines(transactions)
    footer = ""
    return "aba transactions", _chunk_pages(lines, 15), footer


def _view_purchases(data: dict) -> tuple[str, list[str], str]:
    purchases = _maybe_json(data.get("Purchases"))
    if not isinstance(purchases, dict) or not purchases:
        return "aba purchases", ["no purchase data recorded."], ""

    lines = _timestamped_lines(purchases, prettify=_pretty_purchase)
    footer = ""
    return "aba purchases", _chunk_pages(lines, 15), footer


# ── match logs ────────────────────────────────────────────────────────────────

_TEAM_A = ("P1", "P2")  # in 2v2, P1+P2 are one team, P3+P4 the other


def _team_of(slot: str) -> int:
    return 0 if slot in _TEAM_A else 1


def _sides(match: dict, slot: str) -> tuple[list[str], list[str]]:
    """Split the other slots into (allies, enemies) for the target's slot."""
    players = match.get("P") or {}
    mode = str(match.get("M") or "")
    slots = sorted(players)
    if "2v2" in mode or len(slots) >= 4:
        my_team = _team_of(slot)
        allies = [s for s in slots if s != slot and _team_of(s) == my_team]
        enemies = [s for s in slots if _team_of(s) != my_team]
    else:
        # 1v1 (and anything odd): everyone else is an opponent
        allies = []
        enemies = [s for s in slots if s != slot]
    return sorted(allies), sorted(enemies)


def _find_slot(match: dict, target_name: str, target_id: int | None) -> str | None:
    if target_id is not None:
        for slot, uid in (match.get("I") or {}).items():
            try:
                if int(uid) == int(target_id):
                    return slot
            except (TypeError, ValueError):
                continue
    for slot, name in (match.get("P") or {}).items():
        if str(name).lower() == str(target_name).lower():
            return slot
    return None


def _fmt_side(slots: list[str], players: dict, chars: dict, bold: str | None = None) -> str:
    parts = []
    for slot in slots:
        text = f"{players.get(slot, '?')} ({chars.get(slot, '?')})"
        if slot == bold:
            text = f"**{text}**"
        parts.append(text)
    return " & ".join(parts) or "—"


def _view_matches(data: dict, target_name: str, target_id: int | None) -> tuple[str, list[str], str]:
    matches = []
    for label, key in (("ranked", "MatchHistory_Ranked"), ("casual", "MatchHistory_Casual")):
        history = _maybe_json(data.get(key))
        if not isinstance(history, dict):
            continue
        for ts_key, match in history.items():
            if not isinstance(match, dict):
                continue
            try:
                ts = int(ts_key)
            except (TypeError, ValueError):
                ts = 0
            matches.append((ts, label, match))

    if not matches:
        return "aba match logs", ["no matches recorded."], ""

    matches.sort(key=lambda entry: entry[0], reverse=True)

    lines = []
    wins = losses = 0
    for ts, label, match in matches:
        players = match.get("P") or {}
        chars = match.get("C") or {}
        mode = str(match.get("M") or "?")
        result = match.get("R")
        slot = _find_slot(match, target_name, target_id)

        emoji = "✅" if result == 1 else ("❌" if result == -1 else "➖")
        if slot is not None:
            if result == 1:
                wins += 1
            elif result == -1:
                losses += 1

        delta = (match.get("S") or {}).get(slot) if slot is not None else None
        delta_str = ""
        if isinstance(delta, (int, float)) and not isinstance(delta, bool):
            delta_str = f" · {delta:+g}"

        leaver_str = ""
        leavers = match.get("L") or []
        if leavers:
            names = ", ".join(str(players.get(s, s)) for s in leavers)
            leaver_str = f" · left: {names}"

        if slot is not None:
            allies, enemies = _sides(match, slot)
            me = _fmt_side([slot], players, chars, bold=slot)
            ally_str = f" & {_fmt_side(allies, players, chars)}" if allies else ""
            enemy_str = _fmt_side(enemies, players, chars)
            line = f"<t:{ts}:R> {emoji} **{mode}** {me}{ally_str} vs {enemy_str}{delta_str}{leaver_str} · {label}"
        else:
            everyone = _fmt_side(sorted(players), players, chars)
            line = f"<t:{ts}:R> {emoji} **{mode}** {everyone}{delta_str}{leaver_str} · {label}"
        lines.append(line)

    footer = ""
    return "aba match logs", _chunk_pages(lines, _LINES_PER_PAGE), footer


# ── characters ────────────────────────────────────────────────────────────────


def _view_characters(data: dict) -> tuple[str, list[str], str]:
    stats = _maybe_json(data.get("CharStats"))
    if not isinstance(stats, dict) or not stats:
        return "aba characters", ["no character stats recorded."], ""

    favorites = _maybe_json(data.get("Favorites"))
    unlocked = _maybe_json(data.get("Unlocked"))
    fav_map = favorites if isinstance(favorites, dict) else {}
    unlocked_map = unlocked if isinstance(unlocked, dict) else {}
    total_skins = sum(len(v) for v in unlocked_map.values() if isinstance(v, dict))

    rows = []
    tot_kills = tot_deaths = tot_wins = tot_losses = tot_time = 0
    for char, s in stats.items():
        if not isinstance(s, dict):
            continue
        kills = int(_num(s.get("Kills")))
        deaths = int(_num(s.get("Deaths")))
        wins = int(_num(s.get("Wins1")))
        losses = int(_num(s.get("Lose1")))
        time_s = int(_num(s.get("Time")))
        tot_kills += kills
        tot_deaths += deaths
        tot_wins += wins
        tot_losses += losses
        tot_time += time_s

        parts = []
        if wins or losses:
            parts.append(f"1v1 {wins}W/{losses}L")
        parts.append(f"{kills}K/{deaths}D")
        wins2 = int(_num(s.get("Wins2")))
        losses2 = int(_num(s.get("Lose2")))
        if wins2 or losses2:
            parts.append(f"2v2 {wins2}W/{losses2}L")
        wins3 = int(_num(s.get("Wins3")))
        losses3 = int(_num(s.get("Lose3")))
        if wins3 or losses3:
            parts.append(f"3v3 {wins3}W/{losses3}L")
        if time_s:
            parts.append(f"{time_s} TIME")
        skin = fav_map.get(char)
        if skin:
            parts.append(f"skin {skin}")

        rows.append((time_s, char.lower(), f"**{char}** · " + " · ".join(parts)))

    if not rows:
        return "aba characters", ["no character stats recorded."], ""

    rows.sort(key=lambda row: (-row[0], row[1]))

    header = (
        f"**{len(rows)} characters played** · {total_skins} skins unlocked\n"
        f"total: {tot_wins:,}W/{tot_losses:,}L · {tot_kills:,}K/{tot_deaths:,}D"
        f" · {tot_time} TIME"
    )
    lines = [header, ""] + [row[2] for row in rows]

    footer = ""
    return "aba characters", _chunk_pages(lines, 12), footer


# ── elo ───────────────────────────────────────────────────────────────────────


def _view_elo(data: dict) -> tuple[str, list[str], str]:
    elo = _maybe_json(data.get("EloHistory"))
    if not isinstance(elo, dict) or not elo:
        return "aba elo", ["no elo history recorded."], ""

    month_raw = str(elo.get("Month") or "")
    month = month_raw
    match = re.search(r"Y(\d+)M(\d+)", month_raw)
    if match:
        try:
            month = f"{calendar.month_name[int(match.group(2))]} {match.group(1)}"
        except IndexError:
            pass

    lines = [f"**{month}**"]
    found = False
    for section, deltas in elo.items():
        if not isinstance(deltas, dict):
            continue
        found = True
        entries = sorted(deltas.items(), key=lambda kv: _num(kv[1]), reverse=True)
        total = round(sum(_num(v) for v in deltas.values()), 2)
        ups = sum(1 for v in deltas.values() if _num(v) > 0)
        downs = sum(1 for v in deltas.values() if _num(v) < 0)
        lines.append("")
        lines.append(f"net {total:+g} · {ups} up / {downs} down ({section.lower()})")
        for name, value in entries:
            v = round(_num(value), 2)
            arrow = "▲" if v >= 0 else "▼"
            lines.append(f"{arrow} {v:+g} — {name}")

    if not found:
        return "aba elo", ["no elo history recorded."], ""

    footer = ""
    return "aba elo", _chunk_pages(lines, 25), footer


# ── skins ─────────────────────────────────────────────────────────────────────


def _map_skin_key(key: str) -> tuple[str, str | None]:
    """Map an Unlocked skin key to its aba-skins.json catalog name.

    "13" → ("Color13", None) · "Gold" → ("ColorGold", None)
    "10xBrainBlast" → ("Color10", "BrainBlast")
    "Legendary1xMenacing" → ("ColorLegendary1", "Menacing")
    """
    key = str(key).strip()  # the game ships quirks like "5 " with a space
    if "x" in key:
        base, particle = key.rsplit("x", 1)
        return f"Color{base}", particle
    return f"Color{key}", None


def _skin_sort(name: str):
    """Color2 before Color10; named skins (ColorGold, ...) after, alphabetically."""
    match = re.fullmatch(r"Color(\d+)", name)
    if match:
        return (0, int(match.group(1)), "")
    return (1, 0, name.lower())


def _view_skins(data: dict) -> tuple[str, list[str], str]:
    unlocked = _maybe_json(data.get("Unlocked"))
    if not isinstance(unlocked, dict) or not unlocked:
        return "aba skins", ["no skin data recorded."], ""

    characters = []
    tot_owned = tot_total = tot_particles = 0
    for char, skins in unlocked.items():
        if not isinstance(skins, dict) or not skins:
            continue

        owned_names: set[str] = set()
        owned_particles: dict[str, list[str]] = {}
        for key in skins:
            if str(key).strip() == "1":
                continue  # "1" only marks the character itself as unlocked
            name, particle = _map_skin_key(key)
            if particle:
                # particle variants are listed but never counted as skins
                owned_particles.setdefault(name, []).append(particle)
            else:
                owned_names.add(name)

        catalog_set = set(_SKINS_CATALOG.get(char) or [])
        catalog_set.discard("Color1")  # the default color isn't a skin
        extras = owned_names - catalog_set
        listing = sorted(catalog_set | extras, key=_skin_sort)

        if not listing and not owned_particles:
            continue  # character unlocked, but no skins exist for it

        owned = len(owned_names)
        total = len(catalog_set)
        particles = sum(len(p) for p in owned_particles.values())
        if total > 0:
            tot_owned += owned
            tot_total += total
            tot_particles += particles

        block = []
        if total > 0:
            block.append(f"**{char} ({owned}/{total})** {_progress_bar(owned, total)}")
        else:
            block.append(f"**{char}**")
        for name in listing:
            block.append(f"- {'✅' if name in owned_names else '❌'} {name}")
        for name in sorted(owned_particles, key=_skin_sort):
            for particle in sorted(owned_particles[name], key=str.lower):
                block.append(f"- ✨ {name} · {particle}")
        characters.append((char.lower(), block))

    if not characters:
        return "aba skins", ["no skin data recorded."], ""

    characters.sort(key=lambda entry: entry[0])

    lines = [
        f"**{len(characters)} characters** · {tot_owned:,}/{tot_total:,} skins owned",
        f"{tot_particles} particle variants listed (not counted)",
        "",
    ]
    for _, block in characters:
        lines.extend(block)
        lines.append("")

    footer = ""
    return "aba skins", _chunk_pages(lines, 50), footer


# ── other ─────────────────────────────────────────────────────────────────────

# keys rendered by dedicated sections — everything else lands in type:other
# also the sections /aba-export can pull out of the raw payload
_EXPORT_KEYS = {
    "general": (
        "Level", "Prestige", "Gold", "EXP", "Char",
        "DaysPlayed", "Candy", "DailyLog", "Emotes",
        "AfkWorldTime", "GlobalAFKTimer", "DailyBonus",
    ),
    "transactions": ("Transactions",),
    "purchases": ("Purchases",),
    "match_logs": ("MatchHistory_Ranked", "MatchHistory_Casual"),
    "characters": ("CharStats",),
    "skins": ("Unlocked",),
    "elo": ("EloHistory",),
    "quests": ("Riddle", "DailyQuest"),
}
_OTHER_EXPORT_KEYS = frozenset({"TM_Team", "TM_Kills", "SkinPity", "Riddle"})

_EXPORT_SECTIONS = [
    discord.OptionChoice("all", "all"),
    discord.OptionChoice("character stats", "characters"),
    discord.OptionChoice("general", "general"),
    discord.OptionChoice("transactions", "transactions"),
    discord.OptionChoice("purchases", "purchases"),
    discord.OptionChoice("match logs", "match_logs"),
    discord.OptionChoice("skins", "skins"),
    discord.OptionChoice("elo", "elo"),
    discord.OptionChoice("quests", "quests"),
    discord.OptionChoice("other", "other"),
]
_EXPORT_LABELS = {choice.value: choice.name for choice in _EXPORT_SECTIONS}

_CLAIMED_KEYS = frozenset({
    # rendered explicitly in type:other
    "TM_Team", "TM_Kills", "SkinPity", "Riddle",
    # general
    "Level", "Prestige", "Gold", "EXP", "Char",
    "DaysPlayed", "Candy", "DailyLog", "Emotes",
    "AfkWorldTime", "GlobalAFKTimer", "DailyBonus",
    # dedicated sections
    "Transactions", "Purchases", "MatchHistory_Ranked", "MatchHistory_Casual",
    "CharStats", "Favorites", "Unlocked", "EloHistory",
    "DailyQuest",
})


def _other_value(value: Any) -> str:
    decoded = _maybe_json(value)
    if isinstance(decoded, bool):
        return "yes" if decoded else "no"
    if decoded is None or decoded == "":
        return "—"
    if isinstance(decoded, int):
        return f"{decoded:,}"
    if isinstance(decoded, float):
        return str(decoded)
    if isinstance(decoded, dict):
        if not decoded:
            return "empty"
        if len(decoded) > 6:
            return f"{len(decoded)} entries"
        return " · ".join(f"{k}: {_other_value(v)}" for k, v in decoded.items())
    if isinstance(decoded, list):
        if not decoded:
            return "empty"
        if len(decoded) > 6:
            return f"{len(decoded)} entries"
        return ", ".join(str(v) for v in decoded)
    return str(decoded)


def _view_other(data: dict, roblox: dict | None) -> tuple[str, list[str], str]:
    lines = []
    created = ""
    if roblox and roblox.get("created"):
        try:
            dt = datetime.fromisoformat(str(roblox["created"]).replace("Z", "+00:00"))
            created = (
                f"{discord.utils.format_dt(dt, style='D')}"
                f" ({discord.utils.format_dt(dt, style='R')})"
            )
        except (ValueError, TypeError):
            created = ""
    if created:
        lines.append("**roblox**")
        lines.append(f"**account created** — {created}")
        lines.append("")

    riddle = _maybe_json(data.get("Riddle"))
    riddle_str = "—"
    if isinstance(riddle, dict):
        complete = riddle.get("Complete") or {}
        done = sum(1 for v in complete.values() if v)
        total = len(complete)
        riddle_str = f"{done}/{total} complete — {riddle.get('Title') or '—'}"

    lines.append("**esper war / halloween**")
    lines.append(f"**esper war team** — {data.get('TM_Team') or 'none'}")
    lines.append(f"**esper war kills** — {_fmt_int(data.get('TM_Kills'))}")
    lines.append(f"**skin pity** — {_fmt_int(data.get('SkinPity'))}")
    lines.append(f"**halloween riddle** — {riddle_str}")
    lines.append("")

    keys = sorted((k for k in data if k not in _CLAIMED_KEYS), key=str.lower)
    for key in keys:
        lines.append(f"**{key}** — {_other_value(data[key])}")

    if not lines:
        return "aba other", ["nothing to show."], ""

    footer = ""
    return "aba other", _chunk_pages(lines, 20), footer


# ── quests ────────────────────────────────────────────────────────────────────


def _view_quests(data: dict) -> tuple[str, list[str], str]:
    lines = []
    riddle = _maybe_json(data.get("Riddle"))
    if isinstance(riddle, dict):
        complete = riddle.get("Complete") or {}
        done = sum(1 for v in complete.values() if v)
        total = len(complete)
        lines.append(f"**{riddle.get('Title') or 'riddle'}**")
        lines.append(f"goal: {riddle.get('Description') or '—'}")
        lines.append(f"progress: {done}/{total} {_progress_bar(done, total)}")
        if complete:
            names = ", ".join(name for name, v in complete.items() if v)
            lines.append("")
            lines.append(f"completed: {names[:900]}" + ("…" if len(names) > 900 else ""))

    daily = _maybe_json(data.get("DailyQuest"))
    if isinstance(daily, list) and daily:
        lines.append("")
        lines.append(f"daily quest: {', '.join(str(d) for d in daily)}")

    if not lines:
        lines = ["no quest data."]
    return "aba quests", _chunk_pages(lines, 25), ""


# ──────────────────────────────────────────────────────────────────────────────
#  paginator
# ──────────────────────────────────────────────────────────────────────────────


def _build_type_pages(lookup_type: str, data: dict, target_name: str,
                      target_id: int | None, roblox: dict | None) -> tuple[str, list[str], str]:
    """Build (title, pages, footer) for a non-general lookup type."""
    if lookup_type == "transactions":
        return _view_transactions(data)
    if lookup_type == "purchases":
        return _view_purchases(data)
    if lookup_type == "match_logs":
        return _view_matches(data, target_name, target_id)
    if lookup_type == "characters":
        return _view_characters(data)
    if lookup_type == "skins":
        return _view_skins(data)
    if lookup_type == "elo":
        return _view_elo(data)
    if lookup_type == "other":
        return _view_other(data, roblox)
    return _view_quests(data)


class AbaView(discord.ui.View):
    """type switcher + prev/next pager for aba lookup embeds.

    Switching types reuses the data snapshot the view was built from —
    no new request is sent to the roblox client.
    """

    def __init__(self, *, lookup_type: str, target_name: str, target_id: int | None,
                 roblox: dict | None, avatar: str, data: dict, note: str, user_id: int,
                 show_type_buttons: bool = False):
        super().__init__(timeout=180)
        self.lookup_type = lookup_type
        self.target_name = target_name
        self.target_id = target_id
        self.roblox = roblox
        self.avatar = avatar
        self.data = data
        self.note = note
        self.user_id = user_id
        self.show_type_buttons = show_type_buttons

        if lookup_type == "general":
            self.pages = [""]
            self.title = ""
            self.footer = ""
        else:
            self.title, self.pages, self.footer = _build_type_pages(
                lookup_type, data, target_name, target_id, roblox,
            )
            self.title = f"{self.title} — {target_name}"
        self.index = 0
        self._apply_button_visibility()
        self._refresh_buttons()

    def _apply_button_visibility(self) -> None:
        """Hide the type switcher unless requested; keep paging when needed."""
        has_pages = self.lookup_type != "general" and len(self.pages) > 1
        type_labels = set(_TYPE_DISPLAY.values())

        for child in list(self.children):
            if not isinstance(child, discord.ui.Button):
                continue
            if child.label in type_labels:
                if not self.show_type_buttons:
                    self.remove_item(child)
            elif child.label in ("prev", "next") and not has_pages and not self.show_type_buttons:
                # a single-page embed with no switcher needs no buttons at all
                self.remove_item(child)

    def _refresh_buttons(self) -> None:
        has_pages = self.lookup_type != "general" and len(self.pages) > 1
        self.prev_button.disabled = not has_pages or self.index == 0
        self.next_button.disabled = not has_pages or self.index == len(self.pages) - 1
        current = _TYPE_DISPLAY.get(self.lookup_type, self.lookup_type)
        for child in self.children:
            if isinstance(child, discord.ui.Button) and child.label in _TYPE_DISPLAY.values():
                child.disabled = child.label == current

    def build_embed(self) -> discord.Embed:
        if self.lookup_type == "general":
            return _embed_general(self.data, self.roblox, self.target_name,
                                  self.avatar)
        footer = f"page {self.index + 1}/{len(self.pages)}" if len(self.pages) > 1 else ""
        return build_embed(
            title=self.title,
            description=self.pages[self.index],
            color=config.COLOR_INFO,
            footer=footer,
            thumbnail=self.avatar,
        )

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        """Returns True if user is authorized, otherwise sends ephemeral error."""
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(
            embed=build_embed(
                title="access denied",
                description="fuck you",
                color=config.COLOR_ERROR,
            ),
            ephemeral=True,
        )
        return False

    async def _switch(self, interaction: discord.Interaction, new_type: str) -> None:
        if not await self._check_user(interaction):
            return
        if new_type == self.lookup_type:
            await interaction.response.defer()
            return
        new_view = AbaView(
            lookup_type=new_type,
            target_name=self.target_name,
            target_id=self.target_id,
            roblox=self.roblox,
            avatar=self.avatar,
            data=self.data,
            note=self.note,
            user_id=self.user_id,
            show_type_buttons=self.show_type_buttons,
        )
        await interaction.response.edit_message(embed=new_view.build_embed(), view=new_view)

    # ── type switcher ─────────────────────────────────────────────────────
    @discord.ui.button(label="general", style=discord.ButtonStyle.gray, row=0)
    async def type_general(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "general")

    @discord.ui.button(label="transactions", style=discord.ButtonStyle.gray, row=0)
    async def type_transactions(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "transactions")

    @discord.ui.button(label="purchases", style=discord.ButtonStyle.gray, row=0)
    async def type_purchases(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "purchases")

    @discord.ui.button(label="match logs", style=discord.ButtonStyle.gray, row=0)
    async def type_match_logs(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "match_logs")

    @discord.ui.button(label="characters", style=discord.ButtonStyle.gray, row=0)
    async def type_characters(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "characters")

    @discord.ui.button(label="skins", style=discord.ButtonStyle.gray, row=1)
    async def type_skins(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "skins")

    @discord.ui.button(label="elo", style=discord.ButtonStyle.gray, row=1)
    async def type_elo(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "elo")

    @discord.ui.button(label="quests", style=discord.ButtonStyle.gray, row=1)
    async def type_quests(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "quests")

    @discord.ui.button(label="other", style=discord.ButtonStyle.gray, row=1)
    async def type_other(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._switch(interaction, "other")

    # ── pagination ────────────────────────────────────────────────────────
    @discord.ui.button(label="prev", style=discord.ButtonStyle.gray, row=2, disabled=True)
    async def prev_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        self.index = max(0, self.index - 1)
        self._refresh_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="next", style=discord.ButtonStyle.gray, row=2, disabled=True)
    async def next_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        self.index = min(len(self.pages) - 1, self.index + 1)
        self._refresh_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


# ──────────────────────────────────────────────────────────────────────────────

def _decode_tree(value: Any) -> Any:
    """Turn the game's json-string subtables into real objects, recursively."""
    value = _maybe_json(value)
    if isinstance(value, dict):
        return {str(key): _decode_tree(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_tree(item) for item in value]
    return value


def _export_section(data: dict, section: str) -> Any | None:
    """Pull one section out of a lookup payload. None when that section is empty."""
    decoded = _decode_tree(data)
    if not isinstance(decoded, dict) or not decoded:
        return None
    if section == "all":
        return decoded
    if section == "other":
        picked = {
            key: decoded[key]
            for key in decoded
            if key not in _CLAIMED_KEYS or key in _OTHER_EXPORT_KEYS
        }
        return picked or None

    present = {}
    for key in _EXPORT_KEYS[section]:
        if key not in decoded:
            continue
        value = decoded[key]
        if value in (None, "", {}, []):
            continue
        present[key] = value
    if not present:
        return None
    if len(_EXPORT_KEYS[section]) == 1:
        return present[_EXPORT_KEYS[section][0]]
    return present


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return (cleaned or "player")[:40]


def _fmt_size(nbytes: int) -> str:
    if nbytes < 1024:
        return f"{nbytes} B"
    return f"{nbytes / 1024:.1f} KB"


# ──────────────────────────────────────────────────────────────────────────────
#  /ask — fetch one field out of the raw payload
# ──────────────────────────────────────────────────────────────────────────────

# friendly names → real payload keys. applied per path segment, and only when
# the segment doesn't already match a key exactly.
_ASK_ALIASES = {
    "lvl": "Level",
    "level": "Level",
    "prestige": "Prestige",
    "gold": "Gold",
    "money": "Gold",
    "exp": "EXP",
    "xp": "EXP",
    "char": "Char",
    "character": "Char",
    "candy": "Candy",
    "days": "DaysPlayed",
    "daysplayed": "DaysPlayed",
    "afk": "AfkWorldTime",
    "afktime": "AfkWorldTime",
    "globalafk": "GlobalAFKTimer",
    "globalafktime": "GlobalAFKTimer",
    "dailybonus": "DailyBonus",
    "charstats": "CharStats",
    "characters": "CharStats",
    "skins": "Unlocked",
    "unlocked": "Unlocked",
    "elo": "EloHistory",
    "transactions": "Transactions",
    "purchases": "Purchases",
    "quests": "DailyQuest",
    "dailyquest": "DailyQuest",
    "riddle": "Riddle",
    "ranked": "MatchHistory_Ranked",
    "casual": "MatchHistory_Casual",
}


def _norm_key(text: Any) -> str:
    return re.sub(r"[\s_-]+", "", str(text)).lower()


def _find_key(mapping: dict, name: str) -> str | None:
    target = _norm_key(name)
    for key in mapping:
        if _norm_key(key) == target:
            return key
    return None


def _resolve_ask(data: dict, query: str) -> tuple[str, Any] | None:
    """Resolve ``level`` or ``CharStats.Deku.Time`` against the payload."""
    query = query.strip()
    if not query:
        return None

    node: Any = data
    path: list[str] = []
    for part in query.split("."):
        part = part.strip()
        if not part or not isinstance(node, dict):
            return None
        key = _find_key(node, part)
        if key is None:
            alias = _ASK_ALIASES.get(_norm_key(part))
            if alias:
                key = _find_key(node, alias)
        if key is None:
            return None
        node = _maybe_json(node[key])
        path.append(key)
    return ".".join(path), node


def _ask_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, indent=2, ensure_ascii=False, default=str)
        if len(text) > 3900:
            text = text[:3900] + "\n... (truncated)"
        return f"```json\n{text}\n```"
    text = str(value)
    if not text.strip():
        return "empty"
    if len(text) > 3900:
        return f"```\n{text[:3900]}\n... (truncated)\n```"
    if "\n" in text or "`" in text:
        return f"```\n{text}\n```"
    return text


_VERITY_SYSTEM = (
    "You are Verity, the cheerful helper entity from the Verity Minecraft mod. "
    "Reply with exactly ONE short, playful sentence, with no quotes or markdown. "
    'Always start the sentence with either "Oui oui oui," or "Oh moo moo moo,". '
    "Always name the player and state the exact value, using the field label provided. "
    "Never add commas to numbers. "
    'Example: "Oui oui oui, Player\'s level is 442!"'
)

_GENAI_CLIENT: Any = None


def _get_genai_client() -> Any:
    global _GENAI_CLIENT
    if _GENAI_CLIENT is None:
        from google import genai

        logging.getLogger("google_genai").setLevel(logging.ERROR)
        logging.getLogger("google_genai._api_client").setLevel(logging.ERROR)
        _GENAI_CLIENT = genai.Client(api_key=config.GEMINI_API_KEY)
    return _GENAI_CLIENT


def _ask_label(path: str) -> str:
    labels = {
        "CharStats": "character stats",
        "Unlocked": "skins",
        "EloHistory": "elo history",
        "MatchHistory_Ranked": "ranked match history",
        "MatchHistory_Casual": "casual match history",
        "AfkWorldTime": "afk time",
        "GlobalAFKTimer": "global afk time",
        "DaysPlayed": "days played",
        "DailyQuest": "daily quests",
        "DailyBonus": "daily bonus",
    }
    parts = path.split(".")
    if len(parts) == 3 and parts[0] == "CharStats":
        return f"{parts[2].replace('_', ' ').lower()} with {parts[1]}"
    if len(parts) > 1:
        return parts[-1].replace("_", " ").lower()
    return labels.get(path, path.replace("_", " ").lower())


async def _verity_line(player: str, path: str, value: Any) -> str | None:
    """Phrase a scalar /ask answer in Verity's voice. None means fall back."""
    if not config.GEMINI_API_KEY:
        return None

    prompt = f"Player: {player}\nField label: {_ask_label(path)}\nValue: {value}"
    try:
        client = _get_genai_client()
        response = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=config.GEMINI_MODEL,
                contents=prompt,
                config={
                    "system_instruction": _VERITY_SYSTEM,
                    "max_output_tokens": 80,
                    "temperature": 1.0,
                },
            ),
            timeout=10,
        )
    except Exception as exc:
        logger.warning("verity line failed: %s: %s", type(exc).__name__, exc)
        return None

    try:
        raw = (response.text or "").strip()
    except Exception:
        return None
    text = raw.splitlines()[0].strip() if raw else ""
    if not text:
        return None
    for wrapper in ('"', "'"):
        if len(text) > 1 and text.startswith(wrapper) and text.endswith(wrapper):
            text = text[1:-1].strip()
    if not text or len(text) > 400:
        return None
    if _norm_key(player) not in _norm_key(text):
        return None
    # keep the model honest about numeric answers
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        needle = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        if needle not in text.replace(",", ""):
            return None
    return text


async def _fetch_player_data(user: str) -> tuple[dict | None, str, int | None, dict, str] | discord.Embed:
    """Look up a player, reusing the in-memory cache when it is still fresh.

    Returns ``(roblox, name, id, data, note)`` or an error embed to send back.
    """
    gateway = get_gateway()
    roblox = await _resolve_roblox_user(user)
    target_name = roblox["name"] if roblox else user
    target_id = roblox["id"] if roblox else (int(user) if user.isdigit() else None)

    cache_key = str(target_id) if target_id is not None else user.strip().lower()
    cached = _cache_get(cache_key)
    if cached is not None:
        age, data = cached
        return roblox, target_name, target_id, data, f"cached {_fmt_age(age)}"

    if not gateway.connected:
        return build_embed(
            title="gateway offline",
            description=(
                "no roblox client is connected.\n"
                "run `utils/aba-lookup.luau` in your roblox client first."
            ),
            color=config.COLOR_ERROR,
        )

    _LOOKUP_CACHE.clear()
    try:
        resp = await gateway.request(target_name, timeout=_LOOKUP_TIMEOUT)
    except GatewayOffline:
        return build_embed(
            title="gateway offline",
            description="the roblox client disconnected mid-lookup. try again.",
            color=config.COLOR_ERROR,
        )
    except Exception as exc:
        logger.error("aba lookup failed for %s: %s", user, exc)
        return build_embed(
            title="lookup failed",
            description=f"`{exc}`",
            color=config.COLOR_ERROR,
        )

    status = resp.get("status")
    if status == "timeout":
        if resp.get("error"):
            description = "the roblox client didn't respond in time. it might have disconnected mid-lookup."
        else:
            description = "the in-game lookup timed out. the player might not exist."
        return build_embed(
            title="lookup timed out",
            description=description,
            color=config.COLOR_WARNING,
        )

    if status != "ok":
        error = str(resp.get("error") or "unknown error")
        return build_embed(
            title="lookup failed",
            description=f"the roblox client reported an error:\n`{error}`",
            color=config.COLOR_ERROR,
        )

    data = resp.get("data")
    if not isinstance(data, dict) or not data:
        return build_embed(
            title="lookup failed",
            description="the client returned no data.",
            color=config.COLOR_ERROR,
        )

    encoded = json.dumps(data, default=str)
    if len(encoded) < 400:
        logger.info(
            "aba lookup for %s returned a small payload (%d bytes): %s",
            user, len(encoded), encoded,
        )

    if _is_blank_lookup(data):
        logger.warning("aba lookup for %s returned a blank payload", user)
        return build_embed(
            title="failed to fetch",
            description="data error",
            color=config.COLOR_ERROR,
        )

    _cache_put(cache_key, data)
    return roblox, target_name, target_id, data, ""


class Aba(commands.Cog):
    """aba lookup and export commands."""

    def __init__(self, bot: discord.Bot) -> None:
        self.bot = bot
        # covers reloads / late adds — on_ready below covers normal startup
        if bot.is_ready():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = asyncio.get_event_loop()
            loop.create_task(get_gateway().start())

    # ── /aba-lookup ──────────────────────────────────────────────────────────
    @discord.slash_command(
        name="aba-lookup",
        description=NO_DESCRIPTION,
        dm_permission=True,
        contexts=_DM_CONTEXTS,
        integration_types=_INSTALLS,
    )
    @discord.option(
        "user",
        str,
        description="roblox username or user id.",
        required=True,
    )
    @discord.option(
        "type",
        str,
        description="what to show.",
        required=False,
        default="general",
        choices=_LOOKUP_TYPES,
    )
    @discord.option(
        "buttons",
        bool,
        description="show buttons to switch between views.",
        required=False,
        default=False,
    )
    @commands.cooldown(1, config.COOLDOWN_API, commands.BucketType.user)
    async def aba_lookup(self, ctx: discord.ApplicationContext, user: str,
                         type: str = "general", buttons: bool = False) -> None:
        await ctx.defer()

        result = await _fetch_player_data(user)
        if isinstance(result, discord.Embed):
            await ctx.followup.send(embed=result)
            return
        roblox, target_name, target_id, data, note = result
        avatar = await _fetch_avatar(target_id)

        view = AbaView(
            lookup_type=type,
            target_name=target_name,
            target_id=target_id,
            roblox=roblox,
            avatar=avatar,
            data=data,
            note=note,
            user_id=ctx.user.id,
            show_type_buttons=buttons,
        )
        # an empty view would serialize to no components; omit it entirely
        await ctx.followup.send(embed=view.build_embed(), view=view if view.children else None)

    # ── /aba-export ──────────────────────────────────────────────────────────
    @discord.slash_command(
        name="aba-export",
        description=NO_DESCRIPTION,
        dm_permission=True,
        contexts=_DM_CONTEXTS,
        integration_types=_INSTALLS,
    )
    @discord.option(
        "user",
        str,
        description="roblox username or user id.",
        required=True,
    )
    @discord.option(
        "section",
        str,
        description="what to export. defaults to all raw data.",
        required=False,
        default="all",
        choices=_EXPORT_SECTIONS,
    )
    @commands.cooldown(1, config.COOLDOWN_API, commands.BucketType.user)
    async def aba_export(self, ctx: discord.ApplicationContext, user: str,
                         section: str = "all") -> None:
        await ctx.defer()

        result = await _fetch_player_data(user)
        if isinstance(result, discord.Embed):
            await ctx.followup.send(embed=result)
            return
        _roblox, target_name, _target_id, data, note = result

        payload = _export_section(data, section)
        label = _EXPORT_LABELS.get(section, section)
        if payload is None:
            await ctx.followup.send(embed=build_embed(
                title="nothing to export",
                description=f"no {label} recorded for **{target_name}**.",
                color=config.COLOR_WARNING,
            ))
            return

        raw = json.dumps(payload, indent=2, ensure_ascii=False, default=str)
        encoded = raw.encode("utf-8")
        filename = f"{_safe_filename(target_name)}-{section}.json"
        file = discord.File(io.BytesIO(encoded), filename=filename)

        if isinstance(payload, dict):
            count = f"{len(payload):,} entries · "
        elif isinstance(payload, list):
            count = f"{len(payload):,} items · "
        else:
            count = ""
        await ctx.followup.send(
            embed=build_embed(
                title=f"exported — {target_name}",
                description=f"{label} · {count}{_fmt_size(len(encoded))}",
                color=config.COLOR_INFO,
            ),
            file=file,
        )

    # ── /ask ─────────────────────────────────────────────────────────────────
    @discord.slash_command(
        name="ask",
        description=NO_DESCRIPTION,
        dm_permission=True,
        contexts=_DM_CONTEXTS,
        integration_types=_INSTALLS,
    )
    @discord.option(
        "user",
        str,
        description="roblox username or user id.",
        required=True,
    )
    @discord.option(
        "data",
        str,
        description="field to fetch.",
        required=True,
    )
    @commands.cooldown(1, config.COOLDOWN_API, commands.BucketType.user)
    async def ask(self, ctx: discord.ApplicationContext, user: str, data: str) -> None:
        await ctx.defer()

        result = await _fetch_player_data(user)
        if isinstance(result, discord.Embed):
            await ctx.followup.send(embed=result)
            return
        _roblox, target_name, _target_id, payload, _note = result

        found = _resolve_ask(payload, data)
        if found is None:
            parts = [part for part in data.split(".") if part.strip()]
            target = _norm_key(parts[-1] if parts else data)
            near = [key for key in payload if target and target in _norm_key(key)]
            keys = (near or list(payload))[:10]
            hint = ", ".join(f"`{key}`" for key in keys)
            await ctx.followup.send(embed=build_embed(
                title="not found",
                description=(
                    f"no field matches `{data}` for **{target_name}**."
                    + (f"\ntry {hint}" if hint else "")
                ),
                color=config.COLOR_WARNING,
            ))
            return

        path, value = found
        rendered = _ask_value(value)

        description = None
        if not isinstance(value, (dict, list)):
            line = await _verity_line(target_name, path, value)
            if line:
                description = f"{line}\n{rendered}" if "\n" in rendered else line

        if description is None:
            if "\n" in rendered:
                description = f"{target_name}'s {path}:\n{rendered}"
            else:
                description = f"{target_name}'s {path}: {rendered}"

        await ctx.followup.send(embed=build_embed(
            title="Verity:",
            description=description,
            color=config.COLOR_INFO,
        ))

    # start the gateway once the bot is ready (idempotent, survives reloads
    # via the module-level singleton in utils.aba_gateway)
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        try:
            await get_gateway().start()
        except Exception as exc:
            logger.error("failed to start aba gateway: %s", exc)


def setup(bot: discord.Bot) -> None:
    bot.add_cog(Aba(bot))
