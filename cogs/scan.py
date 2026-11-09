"""
cogs/scan.py

/scan — toggle a Roblox username on the lobby watch list.

While the bot is running and utils/aba-scan.luau is connected, every watched
name is checked in Inactive/Lobbies about every 8 seconds. The Discord user
who added the name is saved, and they are DMed when that player is found.
"""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
import discord
from discord.ext import commands

import config
from utils.helpers import NO_DESCRIPTION, build_embed
from utils.scan_gateway import ScanOffline, get_gateway
from utils.scans import store

logger = logging.getLogger("aba_bot.scan")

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


def _others(hit: dict) -> list[str]:
    raw = hit.get("others")
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    if not isinstance(raw, list):
        return []
    return [str(name).strip() for name in raw if str(name).strip()]


def _signature(hit: dict | None) -> tuple | None:
    """Comparable lobby identity. None means not in a party."""
    if not hit or not hit.get("found"):
        return None
    return (
        str(hit.get("leader") or ""),
        str(hit.get("type") or ""),
        str(hit.get("party") or ""),
        str(hit.get("parent") or ""),
        tuple(_others(hit)),
    )


def _hit_line(hit: dict) -> str:
    leader = hit.get("leader") or "unknown"
    party = hit.get("party") or "?"
    kind = hit.get("type") or ""
    parent = hit.get("parent") or ""
    extra = " · ".join(part for part in (kind, parent) if part)
    party_line = f"party: `{party}`" + (f" · {extra}" if extra else "")
    others = ", ".join(_others(hit)) or "none"
    return f"leader: **{leader}**\n{party_line}\nother players: {others}"


class Scan(commands.Cog):
    """lobby watch list, polled through the separate scan gateway."""

    def __init__(self, bot: discord.Bot) -> None:
        self.bot = bot
        self._seen: dict[str, tuple | None] = {}
        self._last: dict[str, dict] = {}
        self._alerted_at: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._offline_logged = False
        self._task: asyncio.Task | None = None
        self._ensure_loop()

    def _ensure_loop(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self._loop())

    def cog_unload(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        await self.bot.wait_until_ready()
        try:
            await get_gateway().start()
        except Exception as exc:
            logger.error("failed to start scan gateway: %s", exc)

        while True:
            started = time.monotonic()
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("lobby scan tick failed")
            delay = config.SCAN_INTERVAL - (time.monotonic() - started)
            if delay > 0:
                await asyncio.sleep(delay)

    async def _resolve_name(self, query: str) -> str:
        """Canonical Roblox username when the API knows it, otherwise the input."""
        query = query.strip()
        if not query:
            return query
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
            if isinstance(info, dict) and info.get("name"):
                return str(info["name"])
        except Exception as exc:
            logger.warning("could not resolve %r (%s); watching the raw name", query, exc)
        return query

    async def _notify(self, watch: dict, embed: discord.Embed) -> None:
        """DM the Discord user who added this watch. Channel is only a fallback."""
        user = self.bot.get_user(watch["added_by"])
        if user is None:
            try:
                user = await self.bot.fetch_user(watch["added_by"])
            except Exception:
                user = None
        if user is not None:
            try:
                await user.send(embed=embed)
                return
            except discord.HTTPException as exc:
                logger.warning(
                    "could not dm %s for %s (%s); falling back to the channel",
                    watch["added_by"], watch["name"], exc,
                )

        channel = self.bot.get_channel(watch["channel_id"])
        if channel is None:
            channel = await self.bot.fetch_channel(watch["channel_id"])
        await channel.send(embed=embed)

    async def _tick(self) -> None:
        names = store.names()
        if not names:
            self._seen.clear()
            self._last.clear()
            self._alerted_at.clear()
            return

        gateway = get_gateway()
        if not gateway.connected:
            if not self._offline_logged:
                logger.info("lobby scan skipped: no scan client connected")
                self._offline_logged = True
            return
        self._offline_logged = False

        async with self._lock:
            try:
                resp = await gateway.scan(names)
            except ScanOffline:
                return

            if resp.get("status") != "ok":
                logger.warning("lobby scan failed: %s", resp.get("error") or resp.get("status"))
                return

            by_name = {}
            for item in resp.get("results") or []:
                if isinstance(item, dict) and item.get("user"):
                    by_name[str(item["user"]).lower()] = item

            watched = {key: store.watches[key] for key in list(store.watches)}
            for key in list(self._seen):
                if key not in watched:
                    self._seen.pop(key, None)
                    self._last.pop(key, None)
                    self._alerted_at.pop(key, None)

            for key, watch in watched.items():
                hit = by_name.get(key)
                if hit is None:
                    continue
                signature = _signature(hit)
                previous = self._seen.get(key, None)
                first = key not in self._seen
                self._seen[key] = signature
                if signature is not None:
                    self._last[key] = hit
                else:
                    self._last.pop(key, None)

                now = time.monotonic()
                due = now - self._alerted_at.get(key, 0) >= config.SCAN_REALERT
                if signature is None:
                    if first or previous is None:
                        continue
                    self._alerted_at.pop(key, None)
                elif first or previous != signature or due:
                    self._alerted_at[key] = now
                else:
                    continue

                name = watch["name"]
                if signature is None:
                    embed = build_embed(
                        title=f"left lobby — {name}",
                        description="not in Inactive or Lobbies anymore.",
                        color=config.COLOR_WARNING,
                    )
                elif first or previous is None:
                    embed = build_embed(
                        title=f"in lobby — {name}",
                        description=_hit_line(hit),
                        color=config.COLOR_OK,
                    )
                else:
                    embed = build_embed(
                        title=f"lobby update — {name}",
                        description=_hit_line(hit),
                        color=config.COLOR_INFO,
                    )
                try:
                    await self._notify(watch, embed)
                except Exception as exc:
                    logger.warning("could not deliver lobby alert for %s: %s", name, exc)

    def _list_lines(self) -> str:
        if not store.watches:
            return "nobody is being scanned."
        lines = []
        for key in sorted(store.watches):
            watch = store.watches[key]
            hit = self._last.get(key)
            who = f"<@{watch['added_by']}>"
            if hit:
                where = hit.get("parent") or "?"
                kind = hit.get("type") or "?"
                lines.append(f"• **{watch['name']}** — {who} — in `{where}` ({kind})")
            elif key in self._seen:
                lines.append(f"• **{watch['name']}** — {who} — not in a lobby")
            else:
                lines.append(f"• **{watch['name']}** — {who} — waiting for a scan")
        return "\n".join(lines)

    @discord.slash_command(
        name="scan",
        description=NO_DESCRIPTION,
        dm_permission=True,
        contexts=_DM_CONTEXTS,
        integration_types=_INSTALLS,
    )
    @discord.option(
        "username",
        str,
        description="roblox username to add or remove. leave empty to show the list.",
        required=False,
        default=None,
    )
    async def scan(self, ctx: discord.ApplicationContext, username: str | None = None) -> None:
        await ctx.defer()

        if not username or not username.strip():
            await ctx.followup.send(embed=build_embed(
                title="lobby watch list",
                description=self._list_lines(),
                color=config.COLOR_INFO,
            ))
            return

        name = await self._resolve_name(username)
        added = store.toggle(
            name,
            added_by=ctx.user.id,
            added_name=str(ctx.user),
            channel_id=ctx.channel.id,
        )
        if not added:
            self._seen.pop(name.lower(), None)
            self._last.pop(name.lower(), None)
            self._alerted_at.pop(name.lower(), None)

        verb = "added" if added else "removed"
        color = config.COLOR_OK if added else config.COLOR_WARNING
        await ctx.followup.send(embed=build_embed(
            title=f"{verb} {name}",
            description=self._list_lines(),
            color=color,
        ))

        if added:
            asyncio.create_task(self._tick())

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self._ensure_loop()
        try:
            await get_gateway().start()
        except Exception as exc:
            logger.error("failed to start scan gateway: %s", exc)


def setup(bot: discord.Bot) -> None:
    bot.add_cog(Scan(bot))
