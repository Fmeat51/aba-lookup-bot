"""
utils/helpers.py

Shared utilities used across every cog:
  • build_embed()   — consistent embed factory
  • safe_http_get() — aiohttp wrapper with timeout + error propagation
  • parse_time()    — human-readable duration string → seconds
"""

from __future__ import annotations

import re
from typing import Any

import aiohttp
import discord

import config

# ──────────────────────────────────────────────
#  Embed factory
# ──────────────────────────────────────────────

# Discord rejects slash commands with an empty description and also rejects
# every invisible/blank character (zero-width, braille blank, filler, ...).
# A slash command must have visible text, so this is the smallest placeholder.
NO_DESCRIPTION = "."


def build_embed(
    title: str = "",
    description: str = "",
    color: int = config.COLOR_OK,
    *,
    footer: str = "",
    thumbnail: str = "",
    image: str = "",
    fields: list[tuple[str, str, bool]] | None = None,
) -> discord.Embed:
    """
    Create a pre-styled embed.

    Parameters
    ----------
    fields : list of (name, value, inline) tuples
    """
    embed = discord.Embed(title=title, description=description, color=color)
    if footer:
        embed.set_footer(text=footer)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    if image:
        embed.set_image(url=image)
    for name, value, inline in (fields or []):
        embed.add_field(name=name, value=value, inline=inline)
    return embed


# ──────────────────────────────────────────────
#  HTTP helper
# ──────────────────────────────────────────────

class HTTPError(Exception):
    """Raised when an external API call fails."""
    def __init__(self, status: int, url: str):
        super().__init__(f"HTTP {status} from {url}")
        self.status = status


async def safe_http_get(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 10,
) -> Any:
    """
    Perform a GET request and return the parsed JSON body.
    Raises HTTPError on non-2xx status.
    """
    async with aiohttp.ClientSession() as session:
        async with session.get(
            url,
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status != 200:
                raise HTTPError(resp.status, url)
            return await resp.json(content_type=None)


# ──────────────────────────────────────────────
#  Duration parser  e.g. "1h30m", "45s", "2d"
# ──────────────────────────────────────────────

_UNIT_SECONDS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3_600,
    "d": 86_400,
}

_TIME_RE = re.compile(
    r"(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?",
    re.IGNORECASE,
)


def parse_time(raw: str) -> int | None:
    """
    Parse a human duration string into total seconds.

    Accepts formats like "1h30m", "45s", "2d 3h", "90m".
    Returns None if the string contains no recognisable time tokens.
    """
    # Try shorthand like "1h30m"
    match = _TIME_RE.fullmatch(raw.strip())
    if match and any(match.groups()):
        days, hours, minutes, seconds = (int(v or 0) for v in match.groups())
        total = days * 86_400 + hours * 3_600 + minutes * 60 + seconds
        return total if total > 0 else None

    # Fallback: plain integer treated as seconds
    if raw.strip().isdigit():
        return int(raw.strip())

    return None
