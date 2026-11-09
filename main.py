"""
main.py — entry point for the standalone ABA lookup bot.

Commands
────────
/aba-lookup   — look up a player's ABA data through the Roblox gateway
/aba-export   — download a player's raw ABA data as json
/ask          — fetch one specific field from a player's data
/scan         — toggle a username on the lobby watch list
/rank         — add/remove an admin (owner only)
/whitelist    — toggle the whitelist requirement (owner only)
/get-ranks    — show owners, admins and the whitelist state
"""

from __future__ import annotations

import importlib.util
import sys

import discord
from discord.ext import commands

import config
from utils import logger as log
from utils.helpers import build_embed
from utils.ranks import store

log.setup()
logger = log.get("aba_bot")

# ──────────────────────────────────────────────
#  Bot instance
# ──────────────────────────────────────────────
intents = discord.Intents.default()

bot = discord.Bot(
    intents=intents,
    owner_ids=set(config.OWNER_IDS),
    debug_guilds=config.DEBUG_GUILDS,   # None → global commands
    allowed_mentions=discord.AllowedMentions().none(),
)


# ──────────────────────────────────────────────
#  Global check — logging + whitelist
# ──────────────────────────────────────────────
async def global_check(ctx: discord.ApplicationContext) -> bool:
    options = {
        opt["name"]: opt["value"]
        for opt in (ctx.selected_options or [])
    }
    logger.info(
        "command=/%s  user=%s (id=%s)  args=%s",
        getattr(ctx.command, "name", "unknown"),
        ctx.user,
        ctx.user.id,
        options or "none",
    )

    if store.is_authorized(ctx.user.id):
        return True
    raise commands.NotOwner()


bot.add_check(global_check)


# ──────────────────────────────────────────────
#  Cog registry
# ──────────────────────────────────────────────
COGS = [
    "cogs.aba",
    "cogs.scan",
    "cogs.ranks",
]


# ──────────────────────────────────────────────
#  Lifecycle
# ──────────────────────────────────────────────
@bot.event
async def on_ready() -> None:
    logger.info("-" * 60)
    logger.info("  bot online  :  %s  (id %s)", bot.user, bot.user.id)
    logger.info("  guilds      :  %s", len(bot.guilds))
    logger.info("  debug guilds:  %s", config.DEBUG_GUILDS or "global")
    logger.info("  whitelist   :  %s", "on" if store.whitelist_enabled else "off")
    logger.info("-" * 60)

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="ABA lookups",
        )
    )


@bot.event
async def on_application_command_error(
    ctx: discord.ApplicationContext,
    error: discord.DiscordException,
) -> None:
    """Global error handler for all application commands."""
    if isinstance(error, commands.CommandInvokeError):
        error = error.original

    if isinstance(error, commands.CommandOnCooldown):
        embed = build_embed(
            title="slow down",
            description=f"try again in {error.retry_after:.1f}s.",
            color=config.COLOR_WARNING,
        )
    elif isinstance(error, commands.NotOwner):
        embed = build_embed(
            title="access denied",
            description="fuck you",
            color=config.COLOR_ERROR,
        )
    elif isinstance(error, commands.MissingPermissions):
        embed = build_embed(
            title="missing permissions",
            description=f"`{', '.join(error.missing_permissions)}`",
            color=config.COLOR_ERROR,
        )
    elif isinstance(error, discord.HTTPException) and error.code == 50007:
        embed = build_embed(
            title="can't reach you",
            description="i can't dm you. open your dms and try again.",
            color=config.COLOR_ERROR,
        )
    else:
        logger.error(
            "Unhandled error in command '%s': %s",
            getattr(ctx.command, "name", "unknown"),
            error,
            exc_info=True,
        )
        embed = build_embed(
            title="something went wrong",
            description=f"`{error}`",
            color=config.COLOR_ERROR,
        )

    try:
        await ctx.respond(embed=embed)
    except discord.InteractionResponded:
        await ctx.followup.send(embed=embed)


# ──────────────────────────────────────────────
#  Load cogs
# ──────────────────────────────────────────────
def load_cogs() -> None:
    for cog in COGS:
        if importlib.util.find_spec(cog) is None:
            logger.warning("  [skip]  skipping %s (module not found)", cog)
            continue
        try:
            bot.load_extension(cog)
            logger.info("  [ok]  loaded  %s", cog)
        except Exception as exc:
            logger.error("  [fail]  failed to load %s: %s", cog, exc)


# ──────────────────────────────────────────────
#  Entry point
# ──────────────────────────────────────────────
if __name__ == "__main__":
    token = config.DISCORD_TOKEN
    if not token:
        logger.critical("DISCORD_TOKEN is not set in .env — aborting.")
        sys.exit(1)

    load_cogs()

    try:
        bot.run(token, reconnect=True)
    except discord.LoginFailure:
        logger.critical("invalid token supplied — aborting.")
        sys.exit(1)
    except KeyboardInterrupt:
        logger.info("shutting down.")
