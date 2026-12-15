"""Demandes de musique : une récompense de points de chaîne ajoute un titre YouTube à une file d'attente,
jouée par un lecteur ajouté comme « source navigateur » dans OBS (page /player/<chaîne>).

Rien n'avance quand le lecteur est fermé : la musique suivante est lancée (et annoncée) uniquement
quand le lecteur OBS la réclame.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import twitchio
from twitchio.ext import commands

from src.utils.checks import ArgumentParseError, is_privileged, parse_duration
from src.utils.logger import get_logger, log_action
from src.youtube import Video, YouTubeClient, YouTubeError, format_duration

if TYPE_CHECKING:
    from src.bot import ModBot

logger = get_logger(__name__)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "reward": "Choisir la musique",  # titre de la récompense de points de chaîne à écouter
    "max_duration": 480,  # secondes
    "max_queue": 25,
    "per_user": 1,  # demandes en attente maximum par spectateur
    "announce": True,  # annonce « ♪ Lecture : … » dans le chat
    "volume": 50,
}
DURATION_BOUNDS = (30, 1200)
QUEUE_BOUNDS = (1, 100)
PER_USER_BOUNDS = (1, 10)
PLAYER_ONLINE_DELAY = 20  # s sans appel du lecteur avant de le considérer fermé
LIST_COOLDOWN = 5  # s entre deux réponses à !queue / !song sur une chaîne
MAX_REPLY = 450


class MusicError(Exception):
    """Demande refusée ; le message est affiché au spectateur."""


def _normalize_title(text: str) -> str:
    """« 🎵 Choisir la musique ! » -> « choisir la musique » (ignore emojis, ponctuation, casse)."""
    return re.sub(r"[\W_]+", " ", text).casefold().strip()


def _bounded(raw: Any, name: str, bounds: tuple[int, int]) -> int:
    value = int(raw)
    if not bounds[0] <= value <= bounds[1]:
        raise ValueError(f"{name} doit être entre {bounds[0]} et {bounds[1]}")
    return value


@dataclass(frozen=True, slots=True)
class MusicConfig:
    enabled: bool
    reward: str
    max_duration: int
    max_queue: int
    per_user: int
    announce: bool
    volume: int
    player_key: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MusicConfig:
        reward = str(data.get("reward", DEFAULTS["reward"])).strip()
        if not _normalize_title(reward):
            raise ValueError("titre de récompense vide")
        key = str(data.get("player_key", ""))
        if len(key) < 20:
            raise ValueError("clé du lecteur absente")
        return cls(
            enabled=bool(data.get("enabled", DEFAULTS["enabled"])),
            reward=reward[:45],
            max_duration=_bounded(data.get("max_duration", DEFAULTS["max_duration"]), "la durée", DURATION_BOUNDS),
            max_queue=_bounded(data.get("max_queue", DEFAULTS["max_queue"]), "la taille de file", QUEUE_BOUNDS),
            per_user=_bounded(data.get("per_user", DEFAULTS["per_user"]), "le nombre par personne",
                              PER_USER_BOUNDS),
            announce=bool(data.get("announce", DEFAULTS["announce"])),
            volume=_bounded(data.get("volume", DEFAULTS["volume"]), "le volume", (0, 100)),
            player_key=key,
        )

    def matches(self, reward_title: str) -> bool:
        return _normalize_title(reward_title) == _normalize_title(self.reward)


@dataclass(slots=True)
class QueueItem:
    id: str
    broadcaster_id: str
    position: int
    video_id: str
    title: str
    channel_title: str
    duration: int
    requested_by: str
    requested_by_id: str
    status: str  # "queued" ou "playing"

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> QueueItem:
        return cls(**{field: row[field] for field in cls.__slots__})  # type: ignore[attr-defined]

    def as_row(self) -> dict[str, Any]:
        return {field: getattr(self, field) for field in self.__slots__}  # type: ignore[attr-defined]

    def label(self) -> str:
        return f"« {self.title} » ({format_duration(self.duration)})"


class Music(commands.Component):
    """Récompense « Choisir la musique » + commandes !song, !queue, !skip, !sr, !volume, !music."""

    def __init__(self, bot: ModBot) -> None:
        self.bot = bot
        settings = bot.settings
        self.youtube = YouTubeClient(settings.youtube_api_key, settings.youtube_region) \
            if settings.youtube_api_key else None
        self._raw: dict[str, dict[str, Any]] = {}
        self._configs: dict[str, MusicConfig] = {}
        self._queues: dict[str, list[QueueItem]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_poll: dict[str, float] = {}
        self._throttle: dict[str, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    async def component_teardown(self) -> None:
        if self.youtube is not None:
            await self.youtube.close()

    # ------------------------------------------------------------------ #
    # Configuration et file par chaîne
    # ------------------------------------------------------------------ #
    def _lock(self, broadcaster_id: str) -> asyncio.Lock:
        return self._locks.setdefault(broadcaster_id, asyncio.Lock())

    async def get_config(self, broadcaster_id: str) -> MusicConfig:
        if broadcaster_id not in self._configs:
            raw = await self.bot.db.get_music_config(broadcaster_id)
            created = raw is None
            raw = {**DEFAULTS, **(raw or {})}
            if not raw.get("player_key"):
                raw["player_key"] = secrets.token_urlsafe(24)
                created = True
            try:
                config = MusicConfig.from_dict(raw)
            except (ValueError, TypeError) as exc:
                logger.error("Réglages musique invalides pour %s (%s), valeurs par défaut.", broadcaster_id, exc)
                raw = {**DEFAULTS, "player_key": raw.get("player_key") or secrets.token_urlsafe(24)}
                config, created = MusicConfig.from_dict(raw), True
            if created:
                await self.bot.db.save_music_config(broadcaster_id, raw)
            self._raw[broadcaster_id] = raw
            self._configs[broadcaster_id] = config
        return self._configs[broadcaster_id]

    async def _update_config(self, broadcaster_id: str, **changes: Any) -> MusicConfig:
        await self.get_config(broadcaster_id)
        raw = {**self._raw[broadcaster_id], **changes}
        try:
            config = MusicConfig.from_dict(raw)
        except (ValueError, TypeError) as exc:
            raise ArgumentParseError(f"réglage refusé : {exc}.") from exc
        await self.bot.db.save_music_config(broadcaster_id, raw)
        self._raw[broadcaster_id] = raw
        self._configs[broadcaster_id] = config
        return config

    async def _queue(self, broadcaster_id: str) -> list[QueueItem]:
        if broadcaster_id not in self._queues:
            rows = await self.bot.db.list_music_queue(broadcaster_id)
            self._queues[broadcaster_id] = [QueueItem.from_row(row) for row in rows]
        return self._queues[broadcaster_id]

    def forget_channel(self, broadcaster_id: str) -> None:
        for store in (self._raw, self._configs, self._queues, self._locks, self._last_poll):
            store.pop(broadcaster_id, None)  # type: ignore[attr-defined]

    async def player_url(self, broadcaster_id: str) -> str:
        config = await self.get_config(broadcaster_id)
        return f"{self.bot.settings.base_url}/player/{broadcaster_id}?key={config.player_key}"

    def player_online(self, broadcaster_id: str) -> bool:
        return time.monotonic() - self._last_poll.get(broadcaster_id, -1e9) < PLAYER_ONLINE_DELAY

    def _announce(self, broadcaster_id: str, text: str) -> None:
        """Envoie un message sans retarder la réponse au lecteur."""
        task = asyncio.create_task(self.bot.send_to(broadcaster_id, text[:MAX_REPLY]))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ #
    # Ajout d'une demande
    # ------------------------------------------------------------------ #
    async def _check_words(self, broadcaster_id: str, *texts: str) -> bool:
        """``True`` si l'un des textes contient un mot interdit de l'automod de la chaîne."""
        automod = self.bot.get_component("AutoMod")
        if automod is None:
            return False
        from src.cogs.automod import check_banned_words

        config = await automod.get_config(broadcaster_id)  # type: ignore[attr-defined]
        return any(check_banned_words(text, config) for text in texts)

    async def request(
        self, broadcaster_id: str, user_login: str, user_id: str, query: str, *, privileged: bool = False
    ) -> tuple[QueueItem, int]:
        """Cherche et ajoute un titre. Retourne l'élément et sa position (1 = joué ensuite)."""
        config = await self.get_config(broadcaster_id)
        if not config.enabled:
            raise MusicError("les demandes de musique sont désactivées.")
        if self.youtube is None:
            raise MusicError("la recherche YouTube n'est pas configurée sur ce bot.")
        query = " ".join(query.split())
        if not query:
            raise MusicError("indique le titre et l'artiste.")

        queue = await self._queue(broadcaster_id)
        waiting = [item for item in queue if item.status == "queued"]
        if len(waiting) >= config.max_queue:
            raise MusicError(f"la file est pleine ({config.max_queue} titres).")
        if not privileged and sum(item.requested_by_id == user_id for item in waiting) >= config.per_user:
            raise MusicError("tu as déjà une demande en attente.")
        if await self._check_words(broadcaster_id, query):
            raise MusicError("ta demande contient un mot interdit.")

        try:
            video: Video = await self.youtube.find(query, config.max_duration)
        except YouTubeError as exc:
            raise MusicError(str(exc)) from exc
        if await self._check_words(broadcaster_id, video.title, video.channel):
            raise MusicError("le titre trouvé contient un mot interdit.")

        async with self._lock(broadcaster_id):
            queue = await self._queue(broadcaster_id)
            if any(item.video_id == video.id for item in queue):
                raise MusicError(f"« {video.title} » est déjà dans la file.")
            item = QueueItem(
                id=secrets.token_hex(8),
                broadcaster_id=broadcaster_id,
                position=max((i.position for i in queue), default=0) + 1,
                video_id=video.id,
                title=video.title[:200],
                channel_title=video.channel[:100],
                duration=video.duration,
                requested_by=user_login,
                requested_by_id=user_id,
                status="queued",
            )
            await self.bot.db.add_music_item(item.as_row())
            queue.append(item)
            position = sum(i.status == "queued" for i in queue)
        return item, position

    async def _handle_request(self, broadcaster_id: str, channel: str, login: str, user_id: str,
                              query: str, *, source: str, privileged: bool = False) -> str:
        """Traite une demande et retourne le message à afficher dans le chat."""
        try:
            item, position = await self.request(broadcaster_id, login, user_id, query, privileged=privileged)
        except MusicError as exc:
            log_action("music_refused", source=source, actor=login, channel=channel, reason=str(exc),
                       success=False)
            return f"@{login} demande refusée : {exc}"
        log_action("music_request", source=source, actor=login, channel=channel, reason=item.title)
        where = "c'est la prochaine" if position == 1 else f"position {position}"
        offline = "" if self.player_online(broadcaster_id) else " (le lecteur OBS est fermé pour l'instant)"
        return f"@{login} ♪ {item.label()} ajouté à la file, {where}.{offline}"

    # ------------------------------------------------------------------ #
    # Points de chaîne
    # ------------------------------------------------------------------ #
    @commands.Component.listener()
    async def event_custom_redemption_add(self, payload: twitchio.ChannelPointsRedemptionAdd) -> None:
        broadcaster_id = str(payload.broadcaster.id)
        if await self.bot.db.get_channel(broadcaster_id) is None:
            return
        config = await self.get_config(broadcaster_id)
        if not config.matches(payload.reward.title):
            return
        login = payload.user.name or str(payload.user.id)
        channel = payload.broadcaster.name or broadcaster_id
        if not config.enabled:
            log_action("music_refused", source="points", actor=login, channel=channel,
                       reason="musique désactivée", success=False)
            await self.bot.send_to(
                broadcaster_id,
                f"@{login} la musique est désactivée pour le moment, ta demande n'a pas été prise en compte. "
                f"Un modérateur va te rembourser tes points.",
            )
            return
        message = await self._handle_request(
            broadcaster_id, channel, login, str(payload.user.id), payload.user_input or "", source="points"
        )
        if "demande refusée" in message:
            message += " Un modérateur peut te rembourser tes points."
        await self.bot.send_to(broadcaster_id, message[:MAX_REPLY])

    # ------------------------------------------------------------------ #
    # Lecteur OBS (appelé par les routes web)
    # ------------------------------------------------------------------ #
    async def authorize_player(self, broadcaster_id: str, key: str | None) -> bool:
        if not key or not broadcaster_id.isdigit() or await self.bot.db.get_channel(broadcaster_id) is None:
            return False
        config = await self.get_config(broadcaster_id)
        return secrets.compare_digest(key, config.player_key)

    async def player_state(self, broadcaster_id: str) -> dict[str, Any]:
        """État courant pour le lecteur ; lance la musique suivante si aucune n'est en cours."""
        self._last_poll[broadcaster_id] = time.monotonic()
        config = await self.get_config(broadcaster_id)
        async with self._lock(broadcaster_id):
            queue = await self._queue(broadcaster_id)
            current = next((item for item in queue if item.status == "playing"), None)
            if current is None:
                current = next((item for item in queue if item.status == "queued"), None)
                if current is not None:
                    current.status = "playing"
                    await self.bot.db.set_music_item_status(current.id, "playing")
                    if config.announce:
                        self._announce(broadcaster_id, f"♪ Lecture : {current.label()} — demandé par "
                                                       f"{current.requested_by}")
        return {
            "current": None if current is None else {
                "id": current.id, "video_id": current.video_id, "title": current.title,
                "channel": current.channel_title, "requested_by": current.requested_by,
            },
            "volume": config.volume,
            "queued": sum(item.status == "queued" for item in queue),
        }

    async def player_ended(self, broadcaster_id: str, item_id: str, error: str | None = None) -> None:
        """Le lecteur signale la fin (ou l'échec) d'une musique : elle est retirée de la file."""
        async with self._lock(broadcaster_id):
            queue = await self._queue(broadcaster_id)
            item = next((i for i in queue if i.id == item_id and i.status == "playing"), None)
            if item is None:
                return
            queue.remove(item)
            await self.bot.db.delete_music_item(item.id)
        if error:
            logger.warning("Lecture impossible de %s sur %s (code %s).", item.video_id, broadcaster_id, error)
            self._announce(broadcaster_id, f"⚠ {item.label()} ne peut pas être lue ici, musique suivante.")

    # ------------------------------------------------------------------ #
    # Commandes
    # ------------------------------------------------------------------ #
    def _throttled(self, ctx: commands.Context, name: str) -> bool:
        """Limite !song / !queue à une réponse toutes les quelques secondes par chaîne (sauf modérateurs)."""
        if is_privileged(ctx.chatter):
            return False
        key = f"{ctx.broadcaster.id}:{name}"
        now = time.monotonic()
        if now - self._throttle.get(key, -1e9) < LIST_COOLDOWN:
            return True
        self._throttle[key] = now
        return False

    @commands.command(name="song", aliases=["musique", "np"], extras={"usage": "!song"})
    async def song(self, ctx: commands.Context) -> None:
        """Affiche la musique en cours."""
        if self._throttled(ctx, "song"):
            return
        queue = await self._queue(str(ctx.broadcaster.id))
        current = next((item for item in queue if item.status == "playing"), None)
        if current is None:
            await ctx.reply("aucune musique en cours.")
            return
        await ctx.reply(f"♪ {current.label()} — demandé par {current.requested_by} · "
                        f"https://youtu.be/{current.video_id}")

    @commands.command(name="queue", aliases=["file", "playlist"], extras={"usage": "!queue"})
    async def queue(self, ctx: commands.Context) -> None:
        """Affiche les prochaines musiques."""
        if self._throttled(ctx, "queue"):
            return
        waiting = [item for item in await self._queue(str(ctx.broadcaster.id)) if item.status == "queued"]
        if not waiting:
            await ctx.reply("la file d'attente est vide.")
            return
        total = format_duration(sum(item.duration for item in waiting))
        parts = [f"{n}. {item.title[:60]} ({item.requested_by})" for n, item in enumerate(waiting[:5], start=1)]
        more = f" … +{len(waiting) - 5}" if len(waiting) > 5 else ""
        await ctx.reply(f"{len(waiting)} titre(s), {total} : " + " · ".join(parts) + more)

    @commands.command(name="wrongsong", aliases=["retirer", "oops"], extras={"usage": "!wrongsong"})
    async def wrongsong(self, ctx: commands.Context) -> None:
        """Retire ta dernière demande encore en attente."""
        broadcaster_id = str(ctx.broadcaster.id)
        async with self._lock(broadcaster_id):
            queue = await self._queue(broadcaster_id)
            mine = [i for i in queue if i.status == "queued" and i.requested_by_id == str(ctx.chatter.id)]
            if not mine:
                await ctx.reply("tu n'as aucune demande en attente.")
                return
            item = mine[-1]
            queue.remove(item)
            await self.bot.db.delete_music_item(item.id)
        log_action("music_remove", source="manual", actor=ctx.chatter.name, channel=ctx.broadcaster.name,
                   reason=item.title)
        await ctx.reply(f"{item.label()} retiré de la file.")

    @commands.command(name="sr", aliases=["ajouter"], extras={"usage": "!sr <titre et artiste | lien YouTube>"})
    @commands.guard(lambda ctx: is_privileged(ctx.chatter))
    async def sr(self, ctx: commands.Context, *, query: str) -> None:
        """Ajoute une musique sans points de chaîne (modérateurs)."""
        message = await self._handle_request(
            str(ctx.broadcaster.id), ctx.broadcaster.name or "", ctx.chatter.name or "", str(ctx.chatter.id),
            query, source="manual", privileged=True,
        )
        await ctx.send(message[:MAX_REPLY])

    @commands.command(name="skip", aliases=["suivant", "next"], extras={"usage": "!skip"})
    @commands.guard(lambda ctx: is_privileged(ctx.chatter))
    async def skip(self, ctx: commands.Context) -> None:
        """Passe la musique en cours (modérateurs)."""
        broadcaster_id = str(ctx.broadcaster.id)
        async with self._lock(broadcaster_id):
            queue = await self._queue(broadcaster_id)
            current = next((item for item in queue if item.status == "playing"), None)
            if current is None:
                await ctx.reply("aucune musique en cours.")
                return
            queue.remove(current)
            await self.bot.db.delete_music_item(current.id)
        log_action("music_skip", source="manual", actor=ctx.chatter.name, channel=ctx.broadcaster.name,
                   reason=current.title)
        await ctx.reply(f"{current.label()} passée.")

    @commands.command(name="volume", aliases=["vol"], extras={"usage": "!volume <0-100>"})
    @commands.guard(lambda ctx: is_privileged(ctx.chatter))
    async def volume(self, ctx: commands.Context, value: str | None = None) -> None:
        """Affiche ou règle le volume du lecteur (modérateurs)."""
        broadcaster_id = str(ctx.broadcaster.id)
        if value is None:
            config = await self.get_config(broadcaster_id)
            await ctx.reply(f"volume du lecteur : {config.volume}%.")
            return
        if not value.rstrip("%").isdigit():
            raise ArgumentParseError("volume invalide (exemple : !volume 40).")
        config = await self._update_config(broadcaster_id, volume=int(value.rstrip("%")))
        await ctx.reply(f"volume du lecteur réglé à {config.volume}%.")

    async def _set_enabled(self, ctx: commands.Context, enabled: bool) -> None:
        broadcaster_id = str(ctx.broadcaster.id)
        await self._update_config(broadcaster_id, enabled=enabled)
        log_action(f"music_{'on' if enabled else 'off'}", source="manual", actor=ctx.chatter.name,
                   channel=ctx.broadcaster.name)
        if enabled:
            await ctx.send("♪ Les demandes de musique sont activées : utilisez vos points de chaîne pour choisir "
                           "la prochaine musique !")
        else:
            waiting = sum(i.status == "queued" for i in await self._queue(broadcaster_id))
            rest = f" Les {waiting} titre(s) déjà dans la file seront quand même joués." if waiting else ""
            await ctx.send("♪ Les demandes de musique sont désactivées : n'utilisez pas vos points pour la "
                           "musique pour le moment." + rest)

    @commands.command(name="activer", aliases=["musicon"], extras={"usage": "!activer"})
    @commands.guard(lambda ctx: is_privileged(ctx.chatter))
    async def activer(self, ctx: commands.Context) -> None:
        """Autorise les demandes de musique par points de chaîne (modérateurs)."""
        await self._set_enabled(ctx, True)

    @commands.command(name="desactiver", aliases=["désactiver", "musicoff"], extras={"usage": "!desactiver"})
    @commands.guard(lambda ctx: is_privileged(ctx.chatter))
    async def desactiver(self, ctx: commands.Context) -> None:
        """Refuse les demandes de musique par points de chaîne (modérateurs)."""
        await self._set_enabled(ctx, False)

    @commands.command(
        name="music",
        aliases=["musiques"],
        extras={"usage": "!music [status | on | off | reward <titre> | duree <durée> | max <n> | parpersonne <n> | "
                         "announce on|off | clear | lien | newlink]"},
    )
    @commands.guard(lambda ctx: is_privileged(ctx.chatter))
    async def music(self, ctx: commands.Context, action: str = "status", *, rest: str = "") -> None:
        """Consulte ou modifie les demandes de musique de la chaîne (modérateurs)."""
        broadcaster_id = str(ctx.broadcaster.id)
        action = action.lower()
        rest = rest.strip()
        log = {"source": "manual", "actor": ctx.chatter.name, "channel": ctx.broadcaster.name}

        if action == "status":
            cfg = await self.get_config(broadcaster_id)
            waiting = sum(i.status == "queued" for i in await self._queue(broadcaster_id))
            youtube = "" if self.youtube else " ⚠ YouTube non configuré (YOUTUBE_API_KEY)."
            await ctx.reply(
                f"demandes de musique {'activées' if cfg.enabled else 'désactivées'} — récompense « {cfg.reward} » "
                f"— max {format_duration(cfg.max_duration)} par titre, {cfg.per_user} par personne, "
                f"file {waiting}/{cfg.max_queue} — lecteur OBS {'connecté' if self.player_online(broadcaster_id) else 'fermé'}."
                + youtube
            )

        elif action in {"on", "off"}:
            await self._set_enabled(ctx, action == "on")

        elif action in {"reward", "recompense", "récompense"}:
            if not rest:
                raise ArgumentParseError("précisez le titre exact de la récompense : !music reward Choisir la musique")
            cfg = await self._update_config(broadcaster_id, reward=rest)
            log_action("music_reward", reason=cfg.reward, **log)
            await ctx.reply(f"récompense écoutée : « {cfg.reward} ». Pensez à exiger la saisie d'un texte.")

        elif action in {"duree", "durée", "duration"}:
            seconds = parse_duration(rest) if rest else None
            if not seconds:
                raise ArgumentParseError("durée invalide (exemple : !music duree 8m).")
            cfg = await self._update_config(broadcaster_id, max_duration=seconds)
            await ctx.reply(f"durée maximale par titre : {format_duration(cfg.max_duration)}.")

        elif action in {"max", "parpersonne", "peruser"}:
            if not rest.isdigit():
                raise ArgumentParseError(f"nombre invalide (exemple : !music {action} 5).")
            field = "max_queue" if action == "max" else "per_user"
            cfg = await self._update_config(broadcaster_id, **{field: int(rest)})
            await ctx.reply(f"file limitée à {cfg.max_queue} titres." if field == "max_queue"
                            else f"{cfg.per_user} demande(s) en attente maximum par personne.")

        elif action == "announce":
            if rest.lower() not in {"on", "off"}:
                raise ArgumentParseError("précisez on ou off : !music announce on|off")
            await self._update_config(broadcaster_id, announce=rest.lower() == "on")
            await ctx.reply(f"annonce des musiques {'activée' if rest.lower() == 'on' else 'désactivée'}.")

        elif action in {"clear", "vider"}:
            async with self._lock(broadcaster_id):
                queue = await self._queue(broadcaster_id)
                waiting = [i for i in queue if i.status == "queued"]
                for item in waiting:
                    queue.remove(item)
                    await self.bot.db.delete_music_item(item.id)
            log_action("music_clear", reason=f"{len(waiting)} titre(s)", **log)
            await ctx.reply(f"file vidée ({len(waiting)} titre(s) retiré(s)).")

        elif action in {"lien", "link", "obs"}:
            # La clé du lecteur n'est jamais écrite dans le chat (public) : le streamer la récupère sur le site.
            await ctx.reply(f"lien du lecteur OBS : le streamer l'obtient sur {self.bot.settings.base_url}/music "
                            "(connexion avec le compte de la chaîne).")

        elif action in {"newlink", "nouveaulien"}:
            if not getattr(ctx.chatter, "broadcaster", False):
                raise ArgumentParseError("seul le streamer peut régénérer le lien du lecteur.")
            await self._update_config(broadcaster_id, player_key=secrets.token_urlsafe(24))
            log_action("music_newlink", **log)
            await ctx.reply(f"nouveau lien généré : l'ancien ne fonctionne plus. Récupérez-le sur "
                            f"{self.bot.settings.base_url}/music")

        else:
            raise ArgumentParseError("action inconnue.")


async def setup(bot: ModBot) -> None:
    await bot.add_component(Music(bot))
    if not bot.settings.youtube_api_key:
        logger.warning("YOUTUBE_API_KEY absente : les demandes de musique sont désactivées.")


async def teardown(bot: ModBot) -> None:
    logger.info("Module musique déchargé.")

