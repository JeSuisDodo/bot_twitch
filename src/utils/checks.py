"""Vérifications de permissions et fonctions de parsing des arguments de commandes."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import twitchio

# Limites imposées par l'API Helix.
TIMEOUT_MIN = 1
TIMEOUT_MAX = 1_209_600  # 2 semaines
SLOW_MIN = 3
SLOW_MAX = 120
REASON_MAX_LENGTH = 500

_LOGIN_RE = re.compile(r"^[a-zA-Z0-9_]{1,25}$")
_DURATION_RE = re.compile(r"^(\d+)([smhdj]?)$", re.IGNORECASE)
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "j": 86400}


class ArgumentParseError(ValueError):
    """Argument utilisateur invalide ; le message est destiné au chat."""


def is_privileged(chatter: Any) -> bool:
    """``True`` si le chatter est modérateur ou broadcaster.

    Dans twitchio 3, ``Chatter.moderator`` vaut aussi ``True`` pour le broadcaster ;
    on vérifie quand même les deux attributs explicitement.
    """
    return bool(getattr(chatter, "broadcaster", False) or getattr(chatter, "moderator", False))


def is_vip(chatter: Any) -> bool:
    """``True`` si le chatter est VIP."""
    return bool(getattr(chatter, "vip", False))


def parse_login(raw: str | None) -> str:
    """Nettoie un nom d'utilisateur saisi (``@Pseudo`` -> ``pseudo``) et le valide."""
    if not raw:
        raise ArgumentParseError("utilisateur manquant.")
    login = raw.strip().lstrip("@").lower()
    if not _LOGIN_RE.match(login):
        raise ArgumentParseError(f"nom d'utilisateur invalide : « {raw} ».")
    return login


def parse_duration(raw: str) -> int | None:
    """Convertit ``600``, ``10m``, ``2h``, ``1d`` en secondes. ``None`` si non reconnu."""
    match = _DURATION_RE.match(raw.strip())
    if not match:
        return None
    value, unit = match.groups()
    return int(value) * _DURATION_UNITS[unit.lower()]


def validate_timeout_duration(seconds: int) -> int:
    """Vérifie qu'une durée de timeout respecte les bornes Twitch."""
    if not TIMEOUT_MIN <= seconds <= TIMEOUT_MAX:
        raise ArgumentParseError(
            f"la durée doit être comprise entre {TIMEOUT_MIN}s et {TIMEOUT_MAX}s (14 jours)."
        )
    return seconds


def split_duration_and_reason(rest: str, default_duration: int) -> tuple[int, str | None]:
    """Sépare ``"[durée] [raison...]"`` : si le premier mot n'est pas une durée, tout est la raison."""
    rest = rest.strip()
    if not rest:
        return default_duration, None

    first, _, remainder = rest.partition(" ")
    duration = parse_duration(first)
    if duration is None:
        return default_duration, clean_reason(rest)
    return validate_timeout_duration(duration), clean_reason(remainder)


def clean_reason(reason: str | None) -> str | None:
    """Normalise une raison (``None`` si vide) et la tronque à la limite Helix."""
    if reason is None:
        return None
    reason = reason.strip()
    return reason[:REASON_MAX_LENGTH] or None


def is_protected_target(user: twitchio.PartialUser | Any, *, owner_id: str, bot_id: str) -> bool:
    """``True`` si la cible est le broadcaster ou le bot lui-même (à ne jamais sanctionner)."""
    return str(getattr(user, "id", user)) in {str(owner_id), str(bot_id)}
