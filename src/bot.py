"""Classe principale du bot multi-chaînes : configuration, jetons, abonnements EventSub et événements."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import twitchio
from twitchio import eventsub
from twitchio.ext import commands

from src.database import Database
from src.utils.checks import ArgumentParseError
from src.utils.logger import get_logger, log_action
from src.web import BotWebAdapter

logger = get_logger(__name__)

COGS: tuple[str, ...] = (
    "src.cogs.moderation",
    "src.cogs.automod",
    "src.cogs.music",
)

REDEMPTION_SUB = "channel.channel_points_custom_reward_redemption.add"


class AllRewardsRedeemSubscription(eventsub.ChannelPointsRedeemAddSubscription):
    """Toutes les récompenses de la chaîne : la condition omet ``reward_id`` au lieu de l'envoyer vide."""

    @property
    def condition(self) -> dict[str, str]:  # type: ignore[override]
        return {"broadcaster_user_id": self.broadcaster_user_id}

# Raisons de révocation qui signifient que le streamer a retiré l'accès au bot.
REVOKED_REASONS = {"authorization_revoked", "user_removed"}


class ConfigError(RuntimeError):
    """Configuration (variables d'environnement) invalide ou incomplète."""


@dataclass(frozen=True, slots=True)
class AuthResult:
    """Résultat d'une autorisation reçue depuis la page web."""

    error: str | None = None
    moderator: bool = True
    player_url: str | None = None  # lien privé du lecteur de musique OBS


def _env(name: str, default: str = "") -> str:
    """Lit une variable d'environnement en corrigeant les erreurs de copier-coller courantes.

    Retire les espaces, un préfixe ``NOM=`` collé par erreur et les guillemets qui entourent la valeur
    (ex. ligne copiée telle quelle depuis un fichier .env).
    """
    value = os.getenv(name, default).strip()
    if value.upper().startswith(f"{name}="):
        value = value[len(name) + 1:].strip()
    while len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    return value


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class Settings:
    """Paramètres du bot lus depuis les variables d'environnement."""

    client_id: str
    client_secret: str
    bot_id: str
    owner_id: str | None
    prefix: str
    database_path: Path
    database_url: str | None
    encryption_key: str
    public_url: str | None
    web_host: str
    web_port: int
    automod_template_path: Path
    youtube_api_key: str = ""
    youtube_region: str = "FR"

    @classmethod
    def from_env(cls) -> Settings:
        required = ("TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "TWITCH_BOT_ID", "TOKEN_ENCRYPTION_KEY")
        missing = [name for name in required if not _env(name)]
        if missing:
            raise ConfigError(f"Variables d'environnement manquantes : {', '.join(missing)}")

        bot_id = _env("TWITCH_BOT_ID")
        owner_id = _env("TWITCH_OWNER_ID") or None
        for name, value in (("TWITCH_BOT_ID", bot_id), ("TWITCH_OWNER_ID", owner_id)):
            if value is not None and not value.isdigit():
                raise ConfigError(f"{name} doit être un identifiant numérique Twitch.")

        # Render (et la plupart des PaaS) imposent le port via PORT et fournissent l'URL publique.
        on_paas = bool(os.getenv("PORT"))
        try:
            web_port = int(os.getenv("PORT") or os.getenv("WEB_PORT") or "4343")
        except ValueError as exc:
            raise ConfigError("PORT / WEB_PORT doit être un nombre.") from exc
        public_url = _env("PUBLIC_URL") or _env("RENDER_EXTERNAL_URL")
        default_host = "0.0.0.0" if on_paas else "localhost"

        return cls(
            client_id=_env("TWITCH_CLIENT_ID"),
            client_secret=_env("TWITCH_CLIENT_SECRET"),
            bot_id=bot_id,
            owner_id=owner_id,
            prefix=os.getenv("BOT_PREFIX", "!").strip() or "!",
            database_path=Path(os.getenv("DATABASE_PATH", "data/bot.db")),
            database_url=_env("DATABASE_URL") or None,
            encryption_key=_env("TOKEN_ENCRYPTION_KEY"),
            public_url=public_url.rstrip("/") or None,
            web_host=os.getenv("WEB_HOST", "").strip() or default_host,
            web_port=web_port,
            automod_template_path=Path(os.getenv("AUTOMOD_CONFIG_PATH", "config/automod.json")),
            youtube_api_key=_env("YOUTUBE_API_KEY"),
            youtube_region=(_env("YOUTUBE_REGION") or "FR")[:2].upper(),
        )

    @property
    def base_url(self) -> str:
        return self.public_url or f"http://localhost:{self.web_port}"


class ModBot(commands.AutoBot):
    """Bot de modération multi-chaînes (twitchio 3 / Conduits EventSub / API Helix)."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.bot_login: str | None = None
        adapter = BotWebAdapter(
            host=settings.web_host,
            port=settings.web_port,
            domain=settings.public_url,
        )
        super().__init__(
            client_id=settings.client_id,
            client_secret=settings.client_secret,
            bot_id=settings.bot_id,
            owner_id=settings.owner_id,
            prefix=settings.prefix,
            adapter=adapter,
        )

    # ------------------------------------------------------------------ #
    # Jetons : seul le jeton du compte bot est conservé (chiffré en base)
    # ------------------------------------------------------------------ #
    async def load_tokens(self, path: str | None = None, /) -> None:
        for stored in await self.db.get_tokens():
            try:
                await self.add_token(stored.access_token, stored.refresh_token)
            except (twitchio.HTTPException, twitchio.InvalidTokenException) as exc:
                logger.error("Jeton de %s invalide ou révoqué, supprimé : %s", stored.user_id, exc)
                await self.db.delete_token(stored.user_id)

    async def save_tokens(self, path: str | None = None, /) -> None:
        data = self.tokens.get(self.settings.bot_id)
        if data:
            await self.db.save_token(self.settings.bot_id, data["token"], data["refresh"])

    async def add_token(self, token: str, refresh: str) -> twitchio.authentication.ValidateTokenPayload:
        validated = await super().add_token(token, refresh)
        # Seul le jeton du bot est persisté. twitchio peut l'avoir rafraîchi pendant l'ajout :
        # on enregistre la version qu'il gère.
        current = self.tokens.get(validated.user_id)
        if current and validated.user_id == self.settings.bot_id:
            await self.db.save_token(validated.user_id, current["token"], current["refresh"], validated.login)
        return validated

    async def event_token_refreshed(self, payload: twitchio.TokenRefreshedPayload) -> None:
        if payload.user_id == self.settings.bot_id:
            await self.db.save_token(payload.user_id, payload.token, payload.refresh_token)
            logger.debug("Jeton du bot rafraîchi et enregistré.")

    async def event_oauth_authorized(self, payload: twitchio.authentication.UserTokenPayload) -> None:
        """Neutralisé : les autorisations sont traitées par :meth:`handle_authorization` (avec contrôle du state)."""

    @property
    def has_bot_token(self) -> bool:
        return self.settings.bot_id in self.tokens

    # ------------------------------------------------------------------ #
    # Autorisations reçues depuis la page web
    # ------------------------------------------------------------------ #
    async def handle_authorization(
        self, payload: twitchio.authentication.UserTokenPayload, role: str
    ) -> AuthResult:
        """Traite une autorisation OAuth reçue depuis la page web."""
        user_id = payload.user_id
        login = payload.user_login or user_id
        scopes = set(payload.scope.split() if isinstance(payload.scope, str) else payload.scope)
        if not user_id:
            return AuthResult("Identité Twitch introuvable.")

        if role == "bot":
            if user_id != self.settings.bot_id:
                logger.warning("Autorisation « bot » refusée pour %s (ce n'est pas TWITCH_BOT_ID).", login)
                return AuthResult("Ce compte n'est pas le compte du bot configuré (TWITCH_BOT_ID).")
            await self.add_token(payload.access_token, payload.refresh_token)
            logger.info("Jeton du compte bot %s enregistré.", login)
            await self.subscribe_all()
            return AuthResult()

        if role == "music":
            return await self._authorize_music(user_id, login, scopes)

        if "channel:bot" not in scopes:
            return AuthResult("L'autorisation « channel:bot » est nécessaire.")
        if user_id == self.settings.bot_id:
            return AuthResult("Connectez-vous avec le compte de la chaîne, pas avec celui du bot.")

        if not self.has_bot_token:
            logger.warning("Connexion de %s refusée : le compte bot n'est pas encore autorisé (/connect/bot).", login)
            return AuthResult(
                "Le bot n'est pas encore prêt : son administrateur doit d'abord autoriser le compte du bot "
                "(page /connect/bot). Réessayez ensuite."
            )

        await self.db.upsert_channel(user_id, login, active=True)
        if not await self.subscribe_channel(user_id):
            return AuthResult("Impossible de rejoindre le chat pour le moment. Réessayez dans quelques minutes.")

        moderator = False
        if "channel:manage:moderators" in scopes:
            moderator = await self._make_bot_moderator(user_id, payload.access_token, payload.refresh_token)

        log_action("join", source="web", actor=login, channel=login,
                   reason="bot modérateur" if moderator else "bot non modérateur")
        player_url = await self._player_url(user_id) if "channel:read:redemptions" in scopes else None
        if moderator:
            await self.send_to(user_id, "Bonjour ! Le bot de modération est connecté et actif sur cette chaîne. "
                                        "Tapez !automod pour voir sa configuration.")
        else:
            await self.send_to(user_id, f"Bonjour ! Le bot de modération est connecté. "
                                        f"Tapez /mod {self.bot_login} pour lui permettre de sanctionner.")
        return AuthResult(moderator=moderator, player_url=player_url)

    async def _player_url(self, broadcaster_id: str) -> str | None:
        music = self.get_component("Music")
        return await music.player_url(broadcaster_id) if music is not None else None  # type: ignore[attr-defined]

    async def _authorize_music(self, user_id: str, login: str, scopes: set[str]) -> AuthResult:
        """Page /music : active les points de chaîne d'une chaîne déjà connectée et donne le lien du lecteur."""
        if "channel:read:redemptions" not in scopes:
            return AuthResult("L'autorisation « channel:read:redemptions » est nécessaire.")
        channel = await self.db.get_channel(user_id)
        if channel is None or not channel.active:
            return AuthResult("Ajoutez d'abord le bot à votre chaîne avec la page /connect.")
        await self._subscribe([user_id])  # (ré)abonne aux récompenses maintenant que le scope est accordé
        logger.info("Lien du lecteur de musique consulté par %s.", login)
        return AuthResult(player_url=await self._player_url(user_id))

    async def _make_bot_moderator(self, broadcaster_id: str, token: str, refresh: str) -> bool:
        """Nomme le bot modérateur avec le jeton du streamer, utilisé une seule fois puis oublié."""
        try:
            await self.add_token(token, refresh)  # en mémoire uniquement (non persisté)
            await self.create_partialuser(broadcaster_id).add_moderator(self.settings.bot_id)
            logger.info("Bot nommé modérateur de %s.", broadcaster_id)
            return True
        except twitchio.HTTPException as exc:
            # 400 si le bot est déjà modérateur ; 422 s'il est VIP (Twitch refuse alors la promotion).
            if getattr(exc, "status", None) == 400 and "already" in str(exc).lower():
                return True
            logger.warning("Impossible de nommer le bot modérateur de %s : %s", broadcaster_id, exc)
            return False
        finally:
            await self.remove_token(broadcaster_id)

    # ------------------------------------------------------------------ #
    # Abonnements EventSub (Conduit)
    # ------------------------------------------------------------------ #
    def _subscriptions(self, broadcaster_id: str) -> list[eventsub.SubscriptionPayload]:
        return [
            eventsub.ChatMessageSubscription(broadcaster_user_id=broadcaster_id, user_id=self.settings.bot_id),
            eventsub.StreamOnlineSubscription(broadcaster_user_id=broadcaster_id),
            # Points de chaîne (demandes de musique) : facultatif, refusé si le streamer n'a pas accordé
            # channel:read:redemptions (connexion antérieure à cette fonctionnalité) -> page /music.
            AllRewardsRedeemSubscription(broadcaster_user_id=broadcaster_id),
        ]

    async def _subscribe(self, broadcaster_ids: list[str]) -> set[str]:
        """Abonne le bot au chat et au lancement du live des chaînes données. Retourne les IDs en échec."""
        if not broadcaster_ids:
            return set()
        result = await self.multi_subscribe([sub for b in broadcaster_ids for sub in self._subscriptions(b)])
        failed: set[str] = set()
        for error in result.errors:
            broadcaster_id = error.subscription.condition.get("broadcaster_user_id", "?")
            if getattr(error.error, "status", None) == 409:  # déjà abonné : la conduit persiste
                continue
            if error.subscription.type == REDEMPTION_SUB:
                logger.info("Points de chaîne non autorisés pour %s (le streamer peut les activer via /music).",
                            broadcaster_id)
                continue
            failed.add(broadcaster_id)
            logger.error("Abonnement au chat de %s impossible : %s", broadcaster_id, error.error)
        return failed

    async def subscribe_channel(self, broadcaster_id: str) -> bool:
        return not await self._subscribe([broadcaster_id])

    async def subscribe_all(self) -> None:
        channels = await self.db.list_channels()
        failed = await self._subscribe([c.broadcaster_id for c in channels])
        logger.info("Chat suivi sur %d chaîne(s).", len(channels) - len(failed))

    async def unsubscribe_channel(self, broadcaster_id: str) -> None:
        subs = await self.fetch_eventsub_subscriptions(user_id=broadcaster_id)
        async for sub in subs.subscriptions:
            if sub.condition.get("broadcaster_user_id") == broadcaster_id:
                await self.delete_eventsub_subscription(sub.id)

    async def leave_channel(self, broadcaster_id: str, *, reason: str) -> None:
        """Retire le bot d'une chaîne et efface ses données."""
        try:
            await self.unsubscribe_channel(broadcaster_id)
        except twitchio.HTTPException as exc:
            logger.warning("Désabonnement de %s incomplet : %s", broadcaster_id, exc)
        await self.db.delete_channel(broadcaster_id)
        automod = self.get_component("AutoMod")
        if automod is not None:
            automod.forget_channel(broadcaster_id)  # type: ignore[attr-defined]
        music = self.get_component("Music")
        if music is not None:
            music.forget_channel(broadcaster_id)  # type: ignore[attr-defined]
        log_action("leave", source="system", actor="bot", target=broadcaster_id, reason=reason)

    async def send_to(self, broadcaster_id: str, text: str) -> None:
        try:
            await self.create_partialuser(broadcaster_id).send_message(text, sender=self.settings.bot_id)
        except twitchio.HTTPException as exc:
            logger.warning("Message impossible dans le chat de %s : %s", broadcaster_id, exc)

    # ------------------------------------------------------------------ #
    # Démarrage
    # ------------------------------------------------------------------ #
    async def setup_hook(self) -> None:
        users = await self.fetch_users(ids=[self.settings.bot_id])
        if not users:
            raise ConfigError(f"Aucun utilisateur Twitch avec l'ID {self.settings.bot_id} (TWITCH_BOT_ID).")
        self.bot_login = users[0].name

        for cog in COGS:
            await self.load_module(cog)
            logger.info("Module chargé : %s", cog)

        base = self.settings.base_url
        if not self.has_bot_token:
            logger.warning(
                "Aucun jeton pour le compte bot. Connecté à Twitch en tant que %s, ouvrez : %s/connect/bot",
                self.bot_login, base,
            )
            return
        await self.subscribe_all()
        logger.info("Page de connexion des chaînes : %s/", base)

    # ------------------------------------------------------------------ #
    # Événements
    # ------------------------------------------------------------------ #
    async def event_ready(self) -> None:
        logger.info("Bot %s (id=%s) prêt.", self.bot_login, self.bot_id)

    async def event_stream_online(self, payload: twitchio.StreamOnline) -> None:
        broadcaster_id = str(payload.broadcaster.id)
        logger.info("Live lancé sur %s.", payload.broadcaster.name or broadcaster_id)
        automod = self.get_component("AutoMod")
        if automod is None:
            return
        config = await automod.get_config(broadcaster_id)  # type: ignore[attr-defined]
        if config.announce_on_live and config.live_message:
            await self.send_to(broadcaster_id, config.live_message)

    async def event_subscription_revoked(self, payload: twitchio.SubscriptionRevoked) -> None:
        condition = payload.raw.get("condition", {})
        broadcaster_id = condition.get("broadcaster_user_id")
        reason = str(getattr(payload.reason, "value", payload.reason))
        logger.warning("Abonnement %s révoqué (%s) pour %s.", payload.type, reason, broadcaster_id)
        if payload.type == "channel.chat.message" and broadcaster_id and reason in REVOKED_REASONS:
            await self.leave_channel(broadcaster_id, reason=f"révocation Twitch : {reason}")

    async def event_command_error(self, payload: commands.CommandErrorPayload) -> None:
        ctx = payload.context
        error = payload.exception
        command = ctx.command
        usage = command.extras.get("usage") if command else None

        if isinstance(error, commands.CommandNotFound):
            return

        if isinstance(error, commands.GuardFailure):
            logger.info("Commande refusée : %s a tenté %s sans les droits.", ctx.chatter.name, ctx.content)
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
            if getattr(original, "status", None) == 403:
                await ctx.reply(f"accès refusé par Twitch. Le bot est-il modérateur ? (/mod {self.bot_login})")
            else:
                await ctx.reply(f"erreur de l'API Twitch : {original}")
            return

        logger.error("Erreur inattendue dans la commande %s", command, exc_info=error)
        await ctx.reply("une erreur interne est survenue, consultez les logs.")
