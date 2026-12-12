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

    @classmethod
    def load(cls, path: Path) -> AutoModConfig:
        """Charge la configuration ; à défaut, utilise ``automod.example.json`` puis les valeurs par défaut."""
        candidates = [path, path.with_name("automod.example.json")]
        for candidate in candidates:
            if candidate.is_file():
                with candidate.open(encoding="utf-8") as fh:
                    config = cls.from_dict(json.load(fh))
                if candidate != path:
                    logger.warning("%s introuvable, utilisation de %s.", path, candidate)
                logger.info(
                    "Configuration automod chargée depuis %s (%d mots interdits, %d domaines autorisés).",
                    candidate, len(config.banned_words), len(config.allowed_domains),
                )
                return config
        logger.warning("Aucune configuration automod trouvée, valeurs par défaut utilisées.")
        return cls()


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
class AutoMod(commands.Component):
    """Écoute le chat et applique automatiquement les règles d'auto-modération."""

    PRUNE_EVERY = 500  # messages

    def __init__(self, bot: ModBot) -> None:
        self.bot = bot
        self.config_path = bot.settings.automod_config_path
        self.config = AutoModConfig.load(self.config_path)
        self.spam = SpamTracker()
        self.offenses = OffenseTracker()
        self.permits: dict[str, float] = {}
        self._message_count = 0

    # ------------------------------------------------------------------ #
    # Écouteur
    # ------------------------------------------------------------------ #
    @commands.Component.listener()
    async def event_message(self, message: twitchio.ChatMessage) -> None:
        if not self.config.enabled or message.source_broadcaster is not None:
            return
        if str(message.broadcaster.id) != self.bot.settings.owner_id:
            return

        chatter = message.chatter
        if self._is_exempt(chatter):
            return

        text = message.text or ""
        # Les commandes ne sont pas exemptées : seuls mods/broadcaster peuvent les exécuter.
        violation = self._evaluate(str(chatter.id), text)
        self._maybe_prune()
        if violation:
            await self._sanction(message, violation)

    def _is_exempt(self, chatter: twitchio.Chatter) -> bool:
        settings = self.bot.settings
        if is_protected_target(chatter, owner_id=settings.owner_id, bot_id=settings.bot_id):
            return True
        if is_privileged(chatter):
            return True
        if self.config.exempt_vips and is_vip(chatter):
            return True
        return (chatter.name or "").lower() in self.config.exempt_users

    def _evaluate(self, user_id: str, text: str) -> Violation | None:
        cfg = self.config
        if cfg.words_enabled and (v := check_banned_words(text, cfg)):
            return v
        if cfg.links_enabled and not self._has_permit(user_id) and (v := check_links(text, cfg)):
            return v
        if cfg.spam_enabled:
            if v := self.spam.check(user_id, text, cfg):
                return v
            if v := check_caps_and_repeats(text, cfg):
                return v
        return None

    def _has_permit(self, user_id: str) -> bool:
        expires = self.permits.get(user_id)
        if expires is None:
            return False
        if time.monotonic() > expires:
            del self.permits[user_id]
            return False
        return True

    def _maybe_prune(self) -> None:
        self._message_count += 1
        if self._message_count % self.PRUNE_EVERY == 0:
            cfg = self.config
            self.spam.prune(max(cfg.duplicate_window, cfg.rate_limit_window))
            self.offenses.prune(cfg.offense_ttl)
            now = time.monotonic()
            self.permits = {u: t for u, t in self.permits.items() if t > now}

    # ------------------------------------------------------------------ #
    # Sanctions
    # ------------------------------------------------------------------ #
    async def _sanction(self, message: twitchio.ChatMessage, violation: Violation) -> None:
        chatter = message.chatter
        user_id = str(chatter.id)
        login = chatter.name or user_id
        step = self.offenses.record(user_id, violation.severity, self.config)
        reason = f"[AutoMod] {violation.rule} : {violation.detail}"
        channel = self.bot.channel
        moderator = self.bot.bot_id

        # Un message de spam ne doit pas recompter immédiatement après la sanction.
        if violation.rule.startswith("spam"):
            self.spam.reset(user_id)

        try:
            if self.config.delete_message or step.action == "delete":
                await channel.delete_chat_messages(moderator=moderator, message_id=message.id)

            if step.action == "warn":
                await self._send(violation.message.format(user=chatter.display_name or login))
                if self.config.use_twitch_warn:
                    await channel.warn_user(moderator=moderator, user_id=user_id, reason=reason[:500])
            elif step.action == "timeout":
                await channel.timeout_user(moderator=moderator, user=user_id,
                                           duration=step.duration, reason=reason[:500])
            elif step.action == "ban":
                await channel.ban_user(moderator=moderator, user=user_id, reason=reason[:500])
        except twitchio.HTTPException as exc:
            log_action(step.action, source="automod", actor="automod", target=login,
                       rule=violation.rule, duration=step.duration, reason=f"{reason} | erreur: {exc}",
                       success=False)
            return

        log_action(step.action, source="automod", actor="automod", target=login,
                   rule=violation.rule, duration=step.duration, reason=reason)

    async def _send(self, text: str) -> None:
        try:
            await self.bot.channel.send_message(text, sender=self.bot.bot_id)
        except twitchio.HTTPException as exc:
            logger.warning("Impossible d'envoyer un message dans le chat : %s", exc)

    # ------------------------------------------------------------------ #
    # Commandes de gestion (modérateurs uniquement)
    # ------------------------------------------------------------------ #
    @commands.Component.guard()
    def moderators_only(self, ctx: commands.Context) -> bool:
        return is_privileged(ctx.chatter)

    @commands.command(
        name="permit",
        aliases=["autoriser"],
        extras={"usage": "!permit <utilisateur> [secondes]"},
    )
    async def permit(self, ctx: commands.Context, target: str | None = None, seconds: str | None = None) -> None:
        """Autorise temporairement un utilisateur à poster des liens."""
        login = parse_login(target)
        duration = self.config.permit_duration
        if seconds is not None:
            parsed = parse_duration(seconds)
            if not parsed:
                raise ArgumentParseError(f"durée invalide : « {seconds} ».")
            duration = parsed
        users = await self.bot.fetch_users(logins=[login])
        if not users:
            raise ArgumentParseError(f"utilisateur « {login} » introuvable.")
        self.permits[str(users[0].id)] = time.monotonic() + duration
        log_action("permit", source="manual", actor=ctx.chatter.name, target=login, duration=duration)
        await ctx.reply(f"{users[0].display_name} peut poster un lien pendant {duration}s.")

    @commands.command(
        name="automod",
        extras={"usage": "!automod [status | on | off | reload | reset <utilisateur>]"},
    )
    async def automod(self, ctx: commands.Context, action: str = "status", target: str | None = None) -> None:
        """Gère l'auto-modération à chaud."""
        action = action.lower()
        actor = ctx.chatter.name
        if action == "status":
            cfg = self.config
            state = "activée" if cfg.enabled else "désactivée"
            rules = ", ".join(
                name for name, on in (("liens", cfg.links_enabled), ("mots", cfg.words_enabled),
                                      ("spam", cfg.spam_enabled)) if on
            ) or "aucune"
            await ctx.reply(f"auto-modération {state} — règles actives : {rules}.")
        elif action in {"on", "off"}:
            self.config.enabled = action == "on"
            log_action(f"automod_{action}", source="manual", actor=actor)
            await ctx.reply(f"auto-modération {'activée' if self.config.enabled else 'désactivée'}.")
        elif action == "reload":
            try:
                new_config = AutoModConfig.load(self.config_path)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.error("Rechargement de la configuration automod impossible : %s", exc)
                await ctx.reply(f"configuration invalide, ancienne configuration conservée ({exc}).")
                return
            self.config = new_config
            log_action("automod_reload", source="manual", actor=actor)
            await ctx.reply("configuration d'auto-modération rechargée.")
        elif action == "reset":
            login = parse_login(target)
            users = await self.bot.fetch_users(logins=[login])
            if not users:
                raise ArgumentParseError(f"utilisateur « {login} » introuvable.")
            self.offenses.reset(str(users[0].id))
            self.spam.reset(str(users[0].id))
            log_action("automod_reset", source="manual", actor=actor, target=login)
            await ctx.reply(f"compteur d'infractions de {users[0].display_name} remis à zéro.")
        else:
            raise ArgumentParseError("action inconnue.")


async def setup(bot: ModBot) -> None:
    await bot.add_component(AutoMod(bot))


async def teardown(bot: ModBot) -> None:
    logger.info("Module d'auto-modération déchargé.")
