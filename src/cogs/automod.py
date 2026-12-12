"""Auto-modération : liens non autorisés, mots interdits, spam et escalade des sanctions.

Le module est organisé en deux parties :

* une logique pure (configuration, normalisation, détecteurs, suivi des infractions),
  sans dépendance réseau, donc testable isolément ;
* le composant twitchio ``AutoMod`` qui écoute les messages du chat et applique
  les sanctions via l'API Helix.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import defaultdict, deque
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, Any

import twitchio
from twitchio.ext import commands

from src.utils.checks import (
    ArgumentParseError,
    is_privileged,
    is_protected_target,
    is_vip,
    parse_duration,
    parse_login,
)
from src.utils.logger import get_logger, log_action

if TYPE_CHECKING:
    from src.bot import ModBot

logger = get_logger(__name__)

SEVERITIES = ("low", "medium", "high")


# ====================================================================== #
# Configuration
# ====================================================================== #
@dataclass(slots=True)
class BannedWord:
    pattern: str
    severity: str = "medium"
    regex: re.Pattern[str] = field(init=False, repr=False)
    compact: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"Gravité inconnue pour « {self.pattern} » : {self.severity}")
        normalized = normalize(self.pattern)
        # Correspondance sur mots entiers dans le texte normalisé.
        self.regex = re.compile(rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])")
        # Version sans séparateurs, pour détecter « m.o.t » ou « m o t ».
        self.compact = compact(normalized)


@dataclass(slots=True)
class EscalationStep:
    action: str  # "warn" | "delete" | "timeout" | "ban"
    duration: int | None = None

    def __post_init__(self) -> None:
        if self.action not in {"warn", "delete", "timeout", "ban"}:
            raise ValueError(f"Action d'escalade inconnue : {self.action}")
        if self.action == "timeout" and not self.duration:
            raise ValueError("Une étape 'timeout' doit définir 'duration'.")


@dataclass(slots=True)
class AutoModConfig:
    enabled: bool = True
    exempt_vips: bool = False
    exempt_users: set[str] = field(default_factory=set)

    # Annonce au lancement du live
    announce_on_live: bool = True
    live_message: str = "Le bot de modération est actif. Bon live à tous !"

    # Liens
    links_enabled: bool = True
    allowed_domains: set[str] = field(default_factory=set)
    allow_twitch_clips: bool = True
    permit_duration: int = 60
    links_severity: str = "low"
    links_message: str = "@{user}, les liens ne sont pas autorisés ici."

    # Mots interdits
    words_enabled: bool = True
    match_obfuscated: bool = True
    banned_words: list[BannedWord] = field(default_factory=list)
    words_message: str = "@{user}, ce vocabulaire n'est pas autorisé ici."

    # Spam
    spam_enabled: bool = True
    duplicate_count: int = 3
    duplicate_window: float = 10.0
    similarity_threshold: float = 0.85
    rate_limit_count: int = 5
    rate_limit_window: float = 5.0
    caps_min_length: int = 12
    caps_max_ratio: float = 0.7
    repeated_chars_max: int = 10
    spam_severity: str = "low"
    spam_message: str = "@{user}, merci de ne pas spammer le chat."

    # Escalade
    offense_ttl: float = 3600.0
    delete_message: bool = True
    use_twitch_warn: bool = False
    steps: list[EscalationStep] = field(
        default_factory=lambda: [
            EscalationStep("warn"),
            EscalationStep("timeout", 60),
            EscalationStep("timeout", 600),
            EscalationStep("ban"),
        ]
    )
    severity_min_step: dict[str, int] = field(
        default_factory=lambda: {"low": 0, "medium": 1, "high": 3}
    )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutoModConfig:
        links = data.get("links", {})
        words = data.get("banned_words", {})
        spam = data.get("spam", {})
        esc = data.get("escalation", {})
        default = cls()

        banned = []
        for entry in words.get("words", []):
            if isinstance(entry, str):
                banned.append(BannedWord(entry))
            else:
                banned.append(BannedWord(entry["pattern"], entry.get("severity", "medium")))

        steps = [EscalationStep(s["action"], s.get("duration")) for s in esc.get("steps", [])]

        config = cls(
            enabled=data.get("enabled", True),
            exempt_vips=data.get("exempt_vips", False),
            exempt_users={u.lower().lstrip("@") for u in data.get("exempt_users", [])},
            announce_on_live=data.get("announce_on_live", default.announce_on_live),
            live_message=str(data.get("live_message", default.live_message))[:500],
            links_enabled=links.get("enabled", True),
            allowed_domains={_clean_domain(d) for d in links.get("allowed_domains", [])},
            allow_twitch_clips=links.get("allow_twitch_clips", True),
            permit_duration=int(links.get("permit_duration", default.permit_duration)),
            links_severity=links.get("severity", default.links_severity),
            links_message=links.get("warning_message", default.links_message),
            words_enabled=words.get("enabled", True),
            match_obfuscated=words.get("match_obfuscated", True),
            banned_words=banned,
            words_message=words.get("warning_message", default.words_message),
            spam_enabled=spam.get("enabled", True),
            duplicate_count=int(spam.get("duplicate_count", default.duplicate_count)),
            duplicate_window=float(spam.get("duplicate_window", default.duplicate_window)),
            similarity_threshold=float(spam.get("similarity_threshold", default.similarity_threshold)),
            rate_limit_count=int(spam.get("rate_limit_count", default.rate_limit_count)),
            rate_limit_window=float(spam.get("rate_limit_window", default.rate_limit_window)),
            caps_min_length=int(spam.get("caps_min_length", default.caps_min_length)),
            caps_max_ratio=float(spam.get("caps_max_ratio", default.caps_max_ratio)),
            repeated_chars_max=int(spam.get("repeated_chars_max", default.repeated_chars_max)),
            spam_severity=spam.get("severity", default.spam_severity),
            spam_message=spam.get("warning_message", default.spam_message),
            offense_ttl=float(esc.get("offense_ttl", default.offense_ttl)),
            delete_message=esc.get("delete_message", True),
            use_twitch_warn=esc.get("use_twitch_warn", False),
            steps=steps or default.steps,
            severity_min_step={**default.severity_min_step, **esc.get("severity_min_step", {})},
        )
        for severity in (config.links_severity, config.spam_severity):
            if severity not in SEVERITIES:
                raise ValueError(f"Gravité inconnue : {severity}")
        return config

def load_template(path: Path) -> dict[str, Any]:
    """Configuration par défaut appliquée aux nouvelles chaînes.

    Lit ``path`` ; à défaut ``automod.example.json`` dans le même dossier ; à défaut ``{}`` (valeurs du code).
    """
    for candidate in (path, path.with_name("automod.example.json")):
        if candidate.is_file():
            with candidate.open(encoding="utf-8") as fh:
                data = json.load(fh)
            AutoModConfig.from_dict(data)  # validation
            if candidate != path:
                logger.warning("%s introuvable, modèle %s utilisé.", path, candidate)
            logger.info("Modèle de configuration automod chargé depuis %s.", candidate)
            return data
    logger.warning("Aucun modèle de configuration automod trouvé, valeurs par défaut du code utilisées.")
    return {}



# ====================================================================== #
# Normalisation du texte
# ====================================================================== #
_LEET_TABLE = str.maketrans(
    {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b", "@": "a", "$": "s", "!": "i", "|": "i"}
)
_SEPARATORS_RE = re.compile(r"[^a-z0-9]+")
_REPEAT_RE = re.compile(r"(.)\1{2,}")


def normalize(text: str) -> str:
    """Minuscules, suppression des accents, leetspeak simple, lettres répétées réduites."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.translate(_LEET_TABLE)
    text = _REPEAT_RE.sub(r"\1\1", text)  # « nuuuul » -> « nuul »
    return _SEPARATORS_RE.sub(" ", text).strip()


def compact(text: str) -> str:
    """Supprime tous les séparateurs : « m o t » / « m.o.t » -> « mot »."""
    return text.replace(" ", "")


# ====================================================================== #
# Détecteurs
# ====================================================================== #
_TLDS = (
    "com|net|org|io|gg|tv|fr|be|ch|ca|de|uk|us|eu|co|me|ru|xyz|info|biz|ly|live|app|dev|"
    "link|site|online|shop|store|club|top|gl|to|cc|sh|ai"
)
_URL_RE = re.compile(
    rf"""(?ix)
    (?:https?://|www\.)[^\s/$.?#][^\s]*            # schéma explicite ou www.
    |
    \b(?:[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?\.)+(?:{_TLDS})\b(?:/[^\s]*)?   # domaine nu
    """
)


def _clean_domain(domain: str) -> str:
    domain = domain.strip().lower()
    domain = re.sub(r"^[a-z]+://", "", domain)
    return domain.split("/")[0].removeprefix("www.")


def extract_links(text: str) -> list[tuple[str, str]]:
    """Retourne la liste des ``(domaine, chemin)`` trouvés dans le message."""
    links = []
    for match in _URL_RE.finditer(text):
        url = re.sub(r"^[a-z]+://", "", match.group(0).lower()).rstrip(".,!?;:)")
        host, _, path = url.partition("/")
        host = host.split(":")[0].removeprefix("www.")
        if "." in host:
            links.append((host, "/" + path))
    return links


def is_domain_allowed(host: str, path: str, config: AutoModConfig) -> bool:
    if any(host == d or host.endswith("." + d) for d in config.allowed_domains):
        return True
    if config.allow_twitch_clips:
        if host == "clips.twitch.tv":
            return True
        if (host == "twitch.tv" or host.endswith(".twitch.tv")) and "/clip/" in path:
            return True
    return False


@dataclass(slots=True)
class Violation:
    rule: str
    severity: str
    detail: str
    message: str  # avertissement envoyé dans le chat


def check_links(text: str, config: AutoModConfig) -> Violation | None:
    for host, path in extract_links(text):
        if not is_domain_allowed(host, path, config):
            return Violation("link", config.links_severity, f"domaine non autorisé : {host}",
                             config.links_message)
    return None


def check_banned_words(text: str, config: AutoModConfig) -> Violation | None:
    normalized = normalize(text)
    squashed = compact(normalized)
    worst: BannedWord | None = None
    for word in config.banned_words:
        hit = bool(word.regex.search(normalized))
        # La recherche « compacte » n'est appliquée qu'aux motifs assez longs (faux positifs).
        if not hit and config.match_obfuscated and len(word.compact) >= 4:
            hit = word.compact in squashed
        if hit and (worst is None or SEVERITIES.index(word.severity) > SEVERITIES.index(worst.severity)):
            worst = word
    if worst:
        return Violation("banned_word", worst.severity, f"mot interdit : {worst.pattern}",
                         config.words_message)
    return None


def check_caps_and_repeats(text: str, config: AutoModConfig) -> Violation | None:
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= config.caps_min_length:
        ratio = sum(c.isupper() for c in letters) / len(letters)
        if ratio > config.caps_max_ratio:
            return Violation("spam_caps", config.spam_severity, f"majuscules : {ratio:.0%}",
                             config.spam_message)
    if config.repeated_chars_max > 0 and re.search(rf"(.)\1{{{config.repeated_chars_max},}}", text):
        return Violation("spam_repeat", config.spam_severity, "caractères répétés", config.spam_message)
    return None


class SpamTracker:
    """Historique récent des messages par utilisateur (débit + doublons)."""

    def __init__(self) -> None:
        self._history: dict[str, deque[tuple[float, str]]] = defaultdict(deque)

    def check(self, user_id: str, text: str, config: AutoModConfig, now: float | None = None) -> Violation | None:
        now = time.monotonic() if now is None else now
        history = self._history[user_id]
        horizon = max(config.duplicate_window, config.rate_limit_window)
        while history and now - history[0][0] > horizon:
            history.popleft()

        normalized = normalize(text)
        history.append((now, normalized))

        recent_rate = [t for t, _ in history if now - t <= config.rate_limit_window]
        if len(recent_rate) >= config.rate_limit_count:
            return Violation("spam_rate", config.spam_severity,
                             f"{len(recent_rate)} messages en {config.rate_limit_window:g}s",
                             config.spam_message)

        similar = sum(
            1
            for t, previous in history
            if now - t <= config.duplicate_window
            and (previous == normalized
                 or SequenceMatcher(None, previous, normalized).ratio() >= config.similarity_threshold)
        )
        if similar >= config.duplicate_count:
            return Violation("spam_duplicate", config.spam_severity,
                             f"{similar} messages similaires en {config.duplicate_window:g}s",
                             config.spam_message)
        return None

    def reset(self, user_id: str) -> None:
        self._history.pop(user_id, None)

    def prune(self, max_age: float, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for user_id in [u for u, h in self._history.items() if not h or now - h[-1][0] > max_age]:
            del self._history[user_id]


class OffenseTracker:
    """Compteur d'infractions par utilisateur, avec expiration (``offense_ttl``)."""

    def __init__(self) -> None:
        self._offenses: dict[str, list[float]] = defaultdict(list)

    def _active(self, user_id: str, ttl: float, now: float) -> list[float]:
        active = [t for t in self._offenses.get(user_id, []) if now - t <= ttl]
        if active:
            self._offenses[user_id] = active
        else:
            self._offenses.pop(user_id, None)
        return active

    def record(self, user_id: str, severity: str, config: AutoModConfig, now: float | None = None) -> EscalationStep:
        """Enregistre une infraction et retourne l'étape de sanction à appliquer."""
        now = time.monotonic() if now is None else now
        count = len(self._active(user_id, config.offense_ttl, now))
        self._offenses[user_id].append(now)
        index = max(count, config.severity_min_step.get(severity, 0))
        return config.steps[min(index, len(config.steps) - 1)]

    def count(self, user_id: str, ttl: float, now: float | None = None) -> int:
        return len(self._active(user_id, ttl, time.monotonic() if now is None else now))

    def reset(self, user_id: str) -> None:
        self._offenses.pop(user_id, None)

    def prune(self, ttl: float, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for user_id in list(self._offenses):
            self._active(user_id, ttl, now)


# ====================================================================== #
# Composant twitchio
# ====================================================================== #
def _key(broadcaster_id: str, user_id: str) -> str:
    return f"{broadcaster_id}:{user_id}"


class AutoMod(commands.Component):
    """Écoute le chat de toutes les chaînes et applique leurs règles d'auto-modération."""

    PRUNE_EVERY = 500  # messages
    NOTICE_COOLDOWN = 3600  # s entre deux rappels « le bot doit être modérateur »

    def __init__(self, bot: ModBot) -> None:
        self.bot = bot
        self.template = load_template(bot.settings.automod_template_path)
        self._raw: dict[str, dict[str, Any]] = {}
        self._configs: dict[str, AutoModConfig] = {}
        self.spam = SpamTracker()
        self.offenses = OffenseTracker()
        self.permits: dict[str, float] = {}
        self._notices: dict[str, float] = {}
        self._message_count = 0

    # ------------------------------------------------------------------ #
    # Configuration par chaîne
    # ------------------------------------------------------------------ #
    async def get_config(self, broadcaster_id: str) -> AutoModConfig:
        if broadcaster_id not in self._configs:
            raw = await self.bot.db.get_automod_config(broadcaster_id)
            if raw is None:
                raw = json.loads(json.dumps(self.template))  # copie profonde du modèle
            try:
                config = AutoModConfig.from_dict(raw)
            except (ValueError, KeyError, TypeError) as exc:
                logger.error("Configuration automod invalide pour %s (%s), modèle utilisé.", broadcaster_id, exc)
                raw = json.loads(json.dumps(self.template))
                config = AutoModConfig.from_dict(raw)
            self._raw[broadcaster_id] = raw
            self._configs[broadcaster_id] = config
        return self._configs[broadcaster_id]

    async def _update_config(self, broadcaster_id: str, mutate: Any) -> AutoModConfig:
        """Applique ``mutate(raw)`` sur une copie, valide, enregistre puis active la nouvelle configuration."""
        await self.get_config(broadcaster_id)
        raw = json.loads(json.dumps(self._raw[broadcaster_id]))
        mutate(raw)
        try:
            config = AutoModConfig.from_dict(raw)
        except (ValueError, KeyError, TypeError) as exc:
            raise ArgumentParseError(f"configuration refusée : {exc}") from exc
        await self.bot.db.save_automod_config(broadcaster_id, raw)
        self._raw[broadcaster_id] = raw
        self._configs[broadcaster_id] = config
        return config

    def forget_channel(self, broadcaster_id: str) -> None:
        """Oublie l'état en mémoire d'une chaîne (appelé quand le bot la quitte)."""
        self._raw.pop(broadcaster_id, None)
        self._configs.pop(broadcaster_id, None)
        prefix = f"{broadcaster_id}:"
        self.permits = {k: v for k, v in self.permits.items() if not k.startswith(prefix)}

    # ------------------------------------------------------------------ #
    # Écouteur
    # ------------------------------------------------------------------ #
    @commands.Component.listener()
    async def event_message(self, message: twitchio.ChatMessage) -> None:
        if message.source_broadcaster is not None:
            return  # message relayé d'une autre chaîne (Shared Chat)

        broadcaster_id = str(message.broadcaster.id)
        chatter = message.chatter
        config = await self.get_config(broadcaster_id)
        if not config.enabled or self._is_exempt(chatter, broadcaster_id, config):
            return

        violation = self._evaluate(broadcaster_id, str(chatter.id), message.text or "", config)
        self._maybe_prune()
        if violation:
            await self._sanction(message, violation, config)

    def _is_exempt(self, chatter: twitchio.Chatter, broadcaster_id: str, config: AutoModConfig) -> bool:
        if is_protected_target(chatter, owner_id=broadcaster_id, bot_id=self.bot.settings.bot_id):
            return True
        if is_privileged(chatter):
            return True
        if config.exempt_vips and is_vip(chatter):
            return True
        return (chatter.name or "").lower() in config.exempt_users

    def _evaluate(self, broadcaster_id: str, user_id: str, text: str, cfg: AutoModConfig) -> Violation | None:
        key = _key(broadcaster_id, user_id)
        if cfg.words_enabled and (v := check_banned_words(text, cfg)):
            return v
        if cfg.links_enabled and not self._has_permit(key) and (v := check_links(text, cfg)):
            return v
        if cfg.spam_enabled:
            if v := self.spam.check(key, text, cfg):
                return v
            if v := check_caps_and_repeats(text, cfg):
                return v
        return None

    def _has_permit(self, key: str) -> bool:
        expires = self.permits.get(key)
        if expires is None:
            return False
        if time.monotonic() > expires:
            del self.permits[key]
            return False
        return True

    def _maybe_prune(self) -> None:
        self._message_count += 1
        if self._message_count % self.PRUNE_EVERY:
            return
        windows = [max(c.duplicate_window, c.rate_limit_window) for c in self._configs.values()] or [10.0]
        ttls = [c.offense_ttl for c in self._configs.values()] or [3600.0]
        self.spam.prune(max(windows))
        self.offenses.prune(max(ttls))
        now = time.monotonic()
        self.permits = {k: t for k, t in self.permits.items() if t > now}

    # ------------------------------------------------------------------ #
    # Sanctions
    # ------------------------------------------------------------------ #
    async def _sanction(self, message: twitchio.ChatMessage, violation: Violation, config: AutoModConfig) -> None:
        channel = message.broadcaster
        broadcaster_id = str(channel.id)
        chatter = message.chatter
        user_id = str(chatter.id)
        key = _key(broadcaster_id, user_id)
        login = chatter.name or user_id
        step = self.offenses.record(key, violation.severity, config)
        reason = f"[AutoMod] {violation.rule} : {violation.detail}"[:500]
        moderator = self.bot.bot_id
        log = {"source": "automod", "actor": "automod", "channel": channel.name or broadcaster_id,
               "target": login, "rule": violation.rule, "duration": step.duration}

        if violation.rule.startswith("spam"):
            self.spam.reset(key)  # évite de recompter immédiatement les mêmes messages

        try:
            if config.delete_message or step.action == "delete":
                await channel.delete_chat_messages(moderator=moderator, message_id=message.id)
            if step.action == "warn":
                await self.bot.send_to(broadcaster_id, violation.message.format(user=chatter.display_name or login))
                if config.use_twitch_warn:
                    await channel.warn_user(moderator=moderator, user_id=user_id, reason=reason)
            elif step.action == "timeout":
                await channel.timeout_user(moderator=moderator, user=user_id, duration=step.duration, reason=reason)
            elif step.action == "ban":
                await channel.ban_user(moderator=moderator, user=user_id, reason=reason)
        except twitchio.HTTPException as exc:
            log_action(step.action, reason=f"{reason} | erreur: {exc}", success=False, **log)
            if getattr(exc, "status", None) == 403:
                await self._notify_not_moderator(broadcaster_id)
            return

        log_action(step.action, reason=reason, **log)

    async def _notify_not_moderator(self, broadcaster_id: str) -> None:
        now = time.monotonic()
        if now - self._notices.get(broadcaster_id, -self.NOTICE_COOLDOWN) < self.NOTICE_COOLDOWN:
            return
        self._notices[broadcaster_id] = now
        await self.bot.send_to(
            broadcaster_id,
            f"Je ne peux pas modérer : tapez /mod {self.bot.bot_login} pour me donner les droits.",
        )

    # ------------------------------------------------------------------ #
    # Commandes de gestion (modérateurs uniquement)
    # ------------------------------------------------------------------ #
    @commands.Component.guard()
    def moderators_only(self, ctx: commands.Context) -> bool:
        return is_privileged(ctx.chatter)

    async def _fetch_user(self, raw: str | None) -> twitchio.User:
        login = parse_login(raw)
        users = await self.bot.fetch_users(logins=[login])
        if not users:
            raise ArgumentParseError(f"utilisateur « {login} » introuvable.")
        return users[0]

    @commands.command(
        name="permit",
        aliases=["autoriser"],
        extras={"usage": "!permit <utilisateur> [secondes]"},
    )
    async def permit(self, ctx: commands.Context, target: str | None = None, seconds: str | None = None) -> None:
        """Autorise temporairement un utilisateur à poster des liens."""
        broadcaster_id = str(ctx.broadcaster.id)
        config = await self.get_config(broadcaster_id)
        duration = config.permit_duration
        if seconds is not None:
            duration = parse_duration(seconds) or 0
            if not duration:
                raise ArgumentParseError(f"durée invalide : « {seconds} ».")
        user = await self._fetch_user(target)
        self.permits[_key(broadcaster_id, str(user.id))] = time.monotonic() + duration
        log_action("permit", source="manual", actor=ctx.chatter.name, channel=ctx.broadcaster.name,
                   target=user.name, duration=duration)
        await ctx.reply(f"{user.display_name} peut poster un lien pendant {duration}s.")

    @commands.command(
        name="automod",
        extras={
            "usage": "!automod [status | on | off | links|words|spam|announce on|off | allow|disallow <domaine> | "
                     "addword <expression> [low|medium|high] | delword <expression> | reset <utilisateur> | default]"
        },
    )
    async def automod(self, ctx: commands.Context, action: str = "status", *, rest: str = "") -> None:
        """Consulte ou modifie l'auto-modération de la chaîne courante."""
        broadcaster_id = str(ctx.broadcaster.id)
        action = action.lower()
        rest = rest.strip()
        log = {"source": "manual", "actor": ctx.chatter.name, "channel": ctx.broadcaster.name}

        if action == "status":
            cfg = await self.get_config(broadcaster_id)
            rules = ", ".join(
                name for name, on in (("liens", cfg.links_enabled), ("mots", cfg.words_enabled),
                                      ("spam", cfg.spam_enabled)) if on
            ) or "aucune"
            await ctx.reply(
                f"auto-modération {'activée' if cfg.enabled else 'désactivée'} — règles : {rules} — "
                f"{len(cfg.banned_words)} mot(s) interdit(s), {len(cfg.allowed_domains)} domaine(s) autorisé(s)."
            )

        elif action in {"on", "off"}:
            await self._update_config(broadcaster_id, lambda raw: raw.__setitem__("enabled", action == "on"))
            log_action(f"automod_{action}", **log)
            await ctx.reply(f"auto-modération {'activée' if action == 'on' else 'désactivée'}.")

        elif action in {"links", "words", "spam", "announce"}:
            if rest.lower() not in {"on", "off"}:
                raise ArgumentParseError(f"précisez on ou off : !automod {action} on|off")
            enabled = rest.lower() == "on"
            if action == "announce":
                await self._update_config(broadcaster_id, lambda raw: raw.__setitem__("announce_on_live", enabled))
            else:
                section = {"links": "links", "words": "banned_words", "spam": "spam"}[action]
                await self._update_config(
                    broadcaster_id, lambda raw: raw.setdefault(section, {}).__setitem__("enabled", enabled)
                )
            log_action(f"automod_{action}_{rest.lower()}", **log)
            await ctx.reply(f"règle « {action} » {'activée' if enabled else 'désactivée'}.")

        elif action in {"allow", "disallow"}:
            domain = _clean_domain(rest)
            if not domain or "." not in domain or " " in domain:
                raise ArgumentParseError("domaine invalide (exemple : !automod allow youtube.com).")

            def mutate(raw: dict[str, Any]) -> None:
                domains = raw.setdefault("links", {}).setdefault("allowed_domains", [])
                cleaned = [d for d in domains if _clean_domain(d) != domain]
                raw["links"]["allowed_domains"] = cleaned + ([domain] if action == "allow" else [])

            await self._update_config(broadcaster_id, mutate)
            log_action(f"automod_{action}", reason=domain, **log)
            await ctx.reply(f"domaine {domain} {'autorisé' if action == 'allow' else 'retiré de la liste blanche'}.")

        elif action == "addword":
            words = rest.split()
            severity = "medium"
            if words and words[-1].lower() in SEVERITIES:
                severity = words.pop().lower()
            pattern = " ".join(words)
            if not normalize(pattern):
                raise ArgumentParseError("expression manquante.")

            def mutate(raw: dict[str, Any]) -> None:
                entries = raw.setdefault("banned_words", {}).setdefault("words", [])
                entries[:] = [e for e in entries if normalize(e if isinstance(e, str) else e["pattern"])
                              != normalize(pattern)]
                entries.append({"pattern": pattern, "severity": severity})

            await self._update_config(broadcaster_id, mutate)
            log_action("automod_addword", reason=f"gravité {severity}", **log)  # le mot n'est pas journalisé
            await ctx.reply(f"expression ajoutée (gravité {severity}).")

        elif action == "delword":
            target = normalize(rest)
            if not target:
                raise ArgumentParseError("expression manquante.")
            removed = False

            def mutate(raw: dict[str, Any]) -> None:
                nonlocal removed
                entries = raw.setdefault("banned_words", {}).setdefault("words", [])
                kept = [e for e in entries if normalize(e if isinstance(e, str) else e["pattern"]) != target]
                removed = len(kept) != len(entries)
                entries[:] = kept

            await self._update_config(broadcaster_id, mutate)
            log_action("automod_delword", **log)
            await ctx.reply("expression retirée." if removed else "expression introuvable dans la liste.")

        elif action == "reset":
            user = await self._fetch_user(rest)
            key = _key(broadcaster_id, str(user.id))
            self.offenses.reset(key)
            self.spam.reset(key)
            log_action("automod_reset", target=user.name, **log)
            await ctx.reply(f"compteur d'infractions de {user.display_name} remis à zéro.")

        elif action == "default":
            await self.bot.db.delete_automod_config(broadcaster_id)
            self.forget_channel(broadcaster_id)
            await self.get_config(broadcaster_id)
            log_action("automod_default", **log)
            await ctx.reply("configuration réinitialisée avec les valeurs par défaut.")

        else:
            raise ArgumentParseError("action inconnue.")


async def setup(bot: ModBot) -> None:
    await bot.add_component(AutoMod(bot))


async def teardown(bot: ModBot) -> None:
    logger.info("Module d'auto-modération déchargé.")
