"""Commandes de modération manuelles (réservées aux modérateurs et au broadcaster)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import twitchio
from twitchio.ext import commands

from src.utils.checks import (
    SLOW_MAX,
    SLOW_MIN,
    ArgumentParseError,
    clean_reason,
    is_privileged,
    is_protected_target,
    parse_duration,
    parse_login,
    split_duration_and_reason,
)
from src.utils.logger import get_logger, log_action

if TYPE_CHECKING:
    from src.bot import ModBot

logger = get_logger(__name__)

DEFAULT_TIMEOUT = 600
DEFAULT_SLOW = 30


class Moderation(commands.Component):
    """Commandes !timeout, !ban, !unban, !clear, !slow, !emoteonly, !subscribers."""

    def __init__(self, bot: ModBot) -> None:
        self.bot = bot

    # ------------------------------------------------------------------ #
    # Garde commune : modérateur ou broadcaster uniquement
    # ------------------------------------------------------------------ #
    @commands.Component.guard()
    def moderators_only(self, ctx: commands.Context) -> bool:
        return is_privileged(ctx.chatter)

    # ------------------------------------------------------------------ #
    # Utilitaires
    # ------------------------------------------------------------------ #
    async def _resolve_target(self, ctx: commands.Context, raw: str | None) -> twitchio.User:
        """Résout un login en utilisateur Twitch et refuse les cibles protégées."""
        login = parse_login(raw)
        users = await self.bot.fetch_users(logins=[login])
        if not users:
            raise ArgumentParseError(f"utilisateur « {login} » introuvable.")
        user = users[0]
        if is_protected_target(user, owner_id=str(ctx.broadcaster.id), bot_id=self.bot.settings.bot_id):
            raise ArgumentParseError("impossible de cibler le broadcaster ou le bot.")
        return user

    @staticmethod
    def _actor(ctx: commands.Context) -> str:
        return ctx.chatter.name or str(ctx.chatter.id)

    @staticmethod
    def _channel(ctx: commands.Context) -> str:
        return ctx.broadcaster.name or str(ctx.broadcaster.id)

    async def _fetch_settings(self, ctx: commands.Context) -> twitchio.ChatSettings:
        return await ctx.broadcaster.fetch_chat_settings()

    async def _update_settings(
        self, ctx: commands.Context, action: str, *, duration: int | None = None, **kwargs: object
    ) -> None:
        try:
            await ctx.broadcaster.update_chat_settings(moderator=self.bot.bot_id, **kwargs)
        except twitchio.HTTPException:
            log_action(action, source="manual", actor=self._actor(ctx), channel=self._channel(ctx), duration=duration, success=False)
            raise
        log_action(action, source="manual", actor=self._actor(ctx), channel=self._channel(ctx), duration=duration)

    # ------------------------------------------------------------------ #
    # Sanctions
    # ------------------------------------------------------------------ #
    @commands.command(
        name="timeout",
        aliases=["to", "tm"],
        extras={"usage": "!timeout <utilisateur> [durée: 600 | 10m | 1h] [raison]"},
    )
    async def timeout(self, ctx: commands.Context, target: str | None = None, *, rest: str = "") -> None:
        """Applique un timeout temporaire (600 s par défaut)."""
        duration, reason = split_duration_and_reason(rest, DEFAULT_TIMEOUT)
        user = await self._resolve_target(ctx, target)
        try:
            await ctx.broadcaster.timeout_user(
                moderator=self.bot.bot_id, user=user.id, duration=duration, reason=reason
            )
        except twitchio.HTTPException:
            log_action("timeout", source="manual", actor=self._actor(ctx), channel=self._channel(ctx), target=user.name,
                       duration=duration, reason=reason, success=False)
            raise
        log_action("timeout", source="manual", actor=self._actor(ctx), channel=self._channel(ctx), target=user.name,
                   duration=duration, reason=reason)
        await ctx.reply(f"{user.display_name} a reçu un timeout de {duration}s.")

    @commands.command(
        name="ban",
        aliases=["b"],
        extras={"usage": "!ban <utilisateur> [raison]"},
    )
    async def ban(self, ctx: commands.Context, target: str | None = None, *, rest: str = "") -> None:
        """Bannit définitivement un utilisateur."""
        reason = clean_reason(rest)
        user = await self._resolve_target(ctx, target)
        try:
            await ctx.broadcaster.ban_user(moderator=self.bot.bot_id, user=user.id, reason=reason)
        except twitchio.HTTPException:
            log_action("ban", source="manual", actor=self._actor(ctx), channel=self._channel(ctx), target=user.name,
                       reason=reason, success=False)
            raise
        log_action("ban", source="manual", actor=self._actor(ctx), channel=self._channel(ctx), target=user.name, reason=reason)
        await ctx.reply(f"{user.display_name} a été banni.")

    @commands.command(
        name="unban",
        aliases=["pardon", "untimeout"],
        extras={"usage": "!unban <utilisateur>"},
    )
    async def unban(self, ctx: commands.Context, target: str | None = None) -> None:
        """Lève le ban (ou le timeout) d'un utilisateur."""
        user = await self._resolve_target(ctx, target)
        try:
            await ctx.broadcaster.unban_user(moderator=self.bot.bot_id, user_id=user.id)
        except twitchio.HTTPException:
            log_action("unban", source="manual", actor=self._actor(ctx), channel=self._channel(ctx), target=user.name, success=False)
            raise
        log_action("unban", source="manual", actor=self._actor(ctx), channel=self._channel(ctx), target=user.name)
        await ctx.reply(f"{user.display_name} n'est plus banni.")

    # ------------------------------------------------------------------ #
    # Gestion du chat
    # ------------------------------------------------------------------ #
    @commands.command(
        name="clear",
        aliases=["clearchat"],
        extras={"usage": "!clear"},
    )
    async def clear(self, ctx: commands.Context) -> None:
        """Efface tout l'historique du chat."""
        try:
            await ctx.broadcaster.delete_chat_messages(moderator=self.bot.bot_id)
        except twitchio.HTTPException:
            log_action("clear", source="manual", actor=self._actor(ctx), channel=self._channel(ctx), success=False)
            raise
        log_action("clear", source="manual", actor=self._actor(ctx), channel=self._channel(ctx))

    @commands.command(
        name="slow",
        aliases=["slowmode"],
        extras={"usage": f"!slow [secondes {SLOW_MIN}-{SLOW_MAX} | 0 pour désactiver]"},
    )
    async def slow(self, ctx: commands.Context, seconds: str | None = None) -> None:
        """Sans argument : bascule le mode lent. ``0`` : désactive. ``N`` : active avec N secondes."""
        if seconds is None:
            current = await self._fetch_settings(ctx)
            enable, wait = not current.slow_mode, DEFAULT_SLOW
        else:
            parsed = parse_duration(seconds)
            if parsed is None:
                raise ArgumentParseError(f"durée invalide : « {seconds} ».")
            enable, wait = parsed > 0, parsed
            if enable and not SLOW_MIN <= wait <= SLOW_MAX:
                raise ArgumentParseError(f"le mode lent doit être entre {SLOW_MIN} et {SLOW_MAX} secondes.")

        if enable:
            await self._update_settings(ctx, "slow_on", duration=wait, slow_mode=True, slow_mode_wait_time=wait)
            await ctx.reply(f"mode lent activé ({wait}s).")
        else:
            await self._update_settings(ctx, "slow_off", slow_mode=False)
            await ctx.reply("mode lent désactivé.")

    @commands.command(
        name="emoteonly",
        aliases=["emoteonlyon", "emotes"],
        extras={"usage": "!emoteonly"},
    )
    async def emoteonly(self, ctx: commands.Context) -> None:
        """Bascule le mode emotes uniquement."""
        enable = not (await self._fetch_settings(ctx)).emote_mode
        await self._update_settings(ctx, f"emoteonly_{'on' if enable else 'off'}", emote_mode=enable)
        await ctx.reply(f"mode emotes uniquement {'activé' if enable else 'désactivé'}.")

    @commands.command(
        name="subscribers",
        aliases=["subonly", "subs"],
        extras={"usage": "!subscribers"},
    )
    async def subscribers(self, ctx: commands.Context) -> None:
        """Bascule le mode abonnés uniquement."""
        enable = not (await self._fetch_settings(ctx)).subscriber_mode
        await self._update_settings(ctx, f"subonly_{'on' if enable else 'off'}", subscriber_mode=enable)
        await ctx.reply(f"mode abonnés uniquement {'activé' if enable else 'désactivé'}.")

    # ------------------------------------------------------------------ #
    # Retrait du bot
    # ------------------------------------------------------------------ #
    @commands.command(
        name="leave",
        aliases=["quitter"],
        extras={"usage": "!leave (broadcaster uniquement)"},
    )
    async def leave(self, ctx: commands.Context) -> None:
        """Retire le bot de la chaîne et efface ses données (broadcaster uniquement)."""
        if not ctx.chatter.broadcaster:
            await ctx.reply("seul le broadcaster peut retirer le bot de sa chaîne.")
            return
        await ctx.reply("au revoir ! Le bot quitte la chaîne et ses données sont effacées.")
        await self.bot.leave_channel(str(ctx.broadcaster.id), reason=f"!leave par {self._actor(ctx)}")


async def setup(bot: ModBot) -> None:
    await bot.add_component(Moderation(bot))


async def teardown(bot: ModBot) -> None:
    logger.info("Module de modération déchargé.")
