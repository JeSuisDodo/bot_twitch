"""Classe principale du bot : configuration, chargement des cogs et gestion des événements."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import twitchio
from twitchio import eventsub
from twitchio.ext import commands

from src.utils.checks import ArgumentParseError
from src.utils.logger import get_logger

logger = get_logger(__name__)

COGS: tuple[str, ...] = (
    "src.cogs.moderation",
    "src.cogs.automod",
)


class ConfigError(RuntimeError):
    """Configuration (variables d'environnement) invalide ou incomplète."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Paramètres du bot lus depuis les variables d'environnement."""

    client_id: str
    client_secret: str
    bot_id: str
    owner_id: str
    channel: str
    token: str | None
    refresh_token: str | None
    prefix: str
    automod_config_path: Path
    oauth_adapter: bool

    @classmethod
    def from_env(cls) -> Settings:
        required = (
            "TWITCH_CLIENT_ID",
            "TWITCH_CLIENT_SECRET",
            "TWITCH_BOT_ID",
            "TWITCH_OWNER_ID",
            "TWITCH_CHANNEL",
        )
        missing = [name for name in required if not os.getenv(name, "").strip()]
        if missing:
            raise ConfigError(f"Variables d'environnement manquantes : {', '.join(missing)}")

        for name in ("TWITCH_BOT_ID", "TWITCH_OWNER_ID"):
            if not os.environ[name].strip().isdigit():
                raise ConfigError(f"{name} doit être un identifiant numérique Twitch.")

        token = os.getenv("TWITCH_TOKEN", "").strip().removeprefix("oauth:") or None
        refresh = os.getenv("TWITCH_REFRESH_TOKEN", "").strip() or None
        if bool(token) != bool(refresh):
            raise ConfigError("TWITCH_TOKEN et TWITCH_REFRESH_TOKEN doivent être fournis ensemble.")

        return cls(
            client_id=os.environ["TWITCH_CLIENT_ID"].strip(),
            client_secret=os.environ["TWITCH_CLIENT_SECRET"].strip(),
            bot_id=os.environ["TWITCH_BOT_ID"].strip(),
            owner_id=os.environ["TWITCH_OWNER_ID"].strip(),
            channel=os.environ["TWITCH_CHANNEL"].strip().lstrip("#").lower(),
            token=token,
            refresh_token=refresh,
            prefix=os.getenv("BOT_PREFIX", "!").strip() or "!",
            automod_config_path=Path(os.getenv("AUTOMOD_CONFIG_PATH", "config/automod.json")),
            oauth_adapter=os.getenv("TWITCH_OAUTH_ADAPTER", "true").strip().lower()
            in {"1", "true", "yes", "on"},
        )


class ModBot(commands.Bot):
    """Bot de modération Twitch (twitchio 3 / EventSub WebSocket / API Helix)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        super().__init__(
            client_id=settings.client_id,
            client_secret=settings.client_secret,
            bot_id=settings.bot_id,
            owner_id=settings.owner_id,
            prefix=settings.prefix,
        )

    # ------------------------------------------------------------------ #
    # Démarrage
    # ------------------------------------------------------------------ #
    @property
    def channel(self) -> twitchio.PartialUser:
        """La chaîne modérée (le broadcaster)."""
        return self.create_partialuser(self.settings.owner_id, self.settings.channel)

    async def setup_hook(self) -> None:
        if self.settings.token and self.settings.refresh_token:
            await self.add_token(self.settings.token, self.settings.refresh_token)
            logger.info("Jeton utilisateur du bot chargé depuis l'environnement.")

        await self._check_channel()

        for cog in COGS:
            await self.load_module(cog)
            logger.info("Module chargé : %s", cog)

        await self._subscribe_chat()

    async def _check_channel(self) -> None:
        """Vérifie que TWITCH_OWNER_ID correspond bien à TWITCH_CHANNEL."""
        users = await self.fetch_users(ids=[self.settings.owner_id])
        if not users:
            raise ConfigError(f"Aucun utilisateur Twitch avec l'ID {self.settings.owner_id}.")
        login = users[0].name
        if login and login.lower() != self.settings.channel:
            logger.warning(
                "TWITCH_CHANNEL (%s) ne correspond pas au login de TWITCH_OWNER_ID (%s).",
                self.settings.channel,
                login,
            )

    async def _subscribe_chat(self) -> None:
        """Abonnement EventSub aux messages du chat de la chaîne, lus en tant que bot."""
        payload = eventsub.ChatMessageSubscription(
            broadcaster_user_id=self.settings.owner_id,
            user_id=self.settings.bot_id,
        )
        try:
            await self.subscribe_websocket(payload=payload)
        except twitchio.HTTPException as exc:
            logger.error(
                "Abonnement au chat impossible (%s). Le compte bot a-t-il autorisé les scopes "
                "user:read:chat / user:bot via OAuth ? Voir le README.",
                exc,
            )
            return
        logger.info("Abonné au chat de #%s.", self.settings.channel)

    # ------------------------------------------------------------------ #
    # Événements
    # ------------------------------------------------------------------ #
    async def event_ready(self) -> None:
        logger.info("Bot connecté (bot_id=%s) sur #%s.", self.bot_id, self.settings.channel)

    async def event_oauth_authorized(self, payload: twitchio.authentication.UserTokenPayload) -> None:
        """Appelé lorsqu'un utilisateur autorise l'application via l'adaptateur OAuth local."""
        validated = await self.add_token(payload.access_token, payload.refresh_token)
        logger.info("Nouveau jeton OAuth enregistré pour l'utilisateur %s.", validated.user_id)
        if validated.user_id == self.bot_id:
            await self._subscribe_chat()

    async def event_command_error(self, payload: commands.CommandErrorPayload) -> None:
        ctx = payload.context
        error = payload.exception
        command = ctx.command
        usage = command.extras.get("usage") if command else None

        if isinstance(error, commands.CommandNotFound):
            return

        if isinstance(error, commands.GuardFailure):
            logger.info(
                "Commande refusée : %s a tenté %s sans les droits.", ctx.chatter.name, ctx.content
            )
            await ctx.reply("cette commande est réservée aux modérateurs et au broadcaster.")
            return

        if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
            await ctx.reply(f"syntaxe invalide. Usage : {usage}" if usage else "syntaxe invalide.")
            return

        original = getattr(error, "original", error)
        if isinstance(original, ArgumentParseError):
            hint = f" Usage : {usage}" if usage else ""
            await ctx.reply(f"{original}{hint}")
            return

        if isinstance(original, twitchio.HTTPException):
            logger.error("Erreur API Twitch dans %s : %s", command, original)
            await ctx.reply(f"erreur de l'API Twitch : {original}")
            return

        logger.error("Erreur inattendue dans la commande %s", command, exc_info=error)
        await ctx.reply("une erreur interne est survenue, consultez les logs.")
