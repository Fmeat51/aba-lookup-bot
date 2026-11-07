"""
cogs/ranks.py

Owner-only whitelist management.

Commands
────────
/rank        — add or remove an admin (owner only)
/whitelist   — turn the global whitelist check on or off (owner only)
/get-ranks   — show owners, admins and the whitelist state (admin or owner)
"""

import discord
from discord import option
from discord.ext import commands

import config
from utils import logger as log
from utils.helpers import build_embed
from utils.ranks import store

logger = log.get("aba_bot.ranks")

_DM_CONTEXTS = {
    discord.InteractionContextType.guild,
    discord.InteractionContextType.bot_dm,
    discord.InteractionContextType.private_channel,
}
_INSTALLS = {
    discord.IntegrationType.guild_install,
    discord.IntegrationType.user_install,
}


class Ranks(commands.Cog):
    """rank / whitelist management."""

    def __init__(self, bot: discord.Bot) -> None:
        self.bot = bot

    # ── guard ───────────────────────────────────────────────────────────────
    @staticmethod
    def _denied() -> discord.Embed:
        return build_embed(
            title="access denied",
            description="fuck you",
            color=config.COLOR_ERROR,
        )

    # ── /rank ───────────────────────────────────────────────────────────────
    @discord.slash_command(
        name="rank",
        description="add or remove an admin (owner only).",
        dm_permission=True,
        contexts=_DM_CONTEXTS,
        integration_types=_INSTALLS,
    )
    @option(
        "action",
        str,
        description="action to perform.",
        required=True,
        choices=["add", "remove"],
    )
    @option(
        "user",
        discord.User,
        description="the user to manage.",
        required=True,
    )
    async def rank(
        self,
        ctx: discord.ApplicationContext,
        action: str,
        user: discord.User,
    ) -> None:
        if not store.is_owner(ctx.user.id):
            await ctx.respond(embed=self._denied())
            return

        if action == "add":
            changed = store.add_admin(user.id)
            if not changed:
                await ctx.respond(embed=build_embed(
                    title="already an admin",
                    description=f"{user.mention} is already an admin.",
                    color=config.COLOR_INFO,
                ))
                return
        else:
            changed = store.remove_admin(user.id)
            if not changed:
                await ctx.respond(embed=build_embed(
                    title="not an admin",
                    description=f"{user.mention} is not an admin.",
                    color=config.COLOR_ERROR,
                ))
                return

        verb = "added as" if action == "add" else "removed as"
        color = config.COLOR_INFO if action == "add" else config.COLOR_ERROR
        logger.info("admin %s: %s (id=%s) by %s", action, user, user.id, ctx.user)
        await ctx.respond(embed=build_embed(
            title="rank updated",
            description=f"{user.mention} has been **{verb}** an admin.",
            color=color,
        ))

    # ── /whitelist ──────────────────────────────────────────────────────────
    @discord.slash_command(
        name="whitelist",
        description="toggle the global whitelist requirement (owner only).",
        dm_permission=True,
        contexts=_DM_CONTEXTS,
        integration_types=_INSTALLS,
    )
    @option(
        "state",
        str,
        description="whether the whitelist should be on or off.",
        required=True,
        choices=["on", "off"],
    )
    async def whitelist_toggle(
        self,
        ctx: discord.ApplicationContext,
        state: str,
    ) -> None:
        if not store.is_owner(ctx.user.id):
            await ctx.respond(embed=self._denied())
            return

        enabled = state == "on"
        store.set_whitelist_enabled(enabled)

        color = config.COLOR_OK if enabled else config.COLOR_WARNING
        logger.info("whitelist %s by %s", state, ctx.user)
        await ctx.respond(embed=build_embed(
            title="whitelist toggled",
            description=f"the whitelist check has been turned **{state}**.",
            color=color,
        ))

    # ── /get-ranks ──────────────────────────────────────────────────────────
    @discord.slash_command(
        name="get-ranks",
        description="show owners, admins and the whitelist state.",
        dm_permission=True,
        contexts=_DM_CONTEXTS,
        integration_types=_INSTALLS,
    )
    async def getranks(self, ctx: discord.ApplicationContext) -> None:
        # explicit check: even with the global whitelist turned off, only real
        # owners/admins may see the rank list
        if not (store.is_owner(ctx.user.id) or store.is_admin(ctx.user.id)):
            await ctx.respond(embed=self._denied())
            return

        def lines_for(ids: set[int]) -> str:
            if not ids:
                return "• *(empty)*"
            lines = []
            for uid in sorted(ids):
                user = ctx.bot.get_user(uid)
                if user:
                    lines.append(f"• {user.mention} ({user.name}) (`{uid}`)")
                else:
                    lines.append(f"• <@{uid}> `{uid}`")
            return "\n".join(lines)

        state = "on" if store.whitelist_enabled else "off"
        await ctx.respond(embed=build_embed(
            title="bot ranks",
            description=f"whitelist is **{state}**",
            fields=[
                (f"owners ({len(store.owners)})", lines_for(store.owners), False),
                (f"admins ({len(store.admins)})", lines_for(store.admins), False),
            ],
            color=config.COLOR_INFO,
        ))


def setup(bot: discord.Bot) -> None:
    bot.add_cog(Ranks(bot))
