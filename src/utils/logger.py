"""Configuration centralisée de la journalisation (console + fichier rotatif)."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Logger dédié à la traçabilité des actions de modération.
ACTIONS_LOGGER_NAME = "bot.actions"


def setup_logging(level: str = "INFO", log_dir: str | Path = "logs") -> None:
    """Configure le logger racine : sortie console et fichier ``<log_dir>/bot.log``."""
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    # Évite les caractères accentués illisibles dans les consoles Windows (cp1252).
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    console = logging.StreamHandler()
    console.setFormatter(formatter)

    file_handler = RotatingFileHandler(
        log_path / "bot.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level.upper())
    root.addHandler(console)
    root.addHandler(file_handler)

    # Bibliothèques bavardes : on limite leur verbosité.
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Retourne un logger nommé."""
    return logging.getLogger(name)


def log_action(
    action: str,
    *,
    source: str,
    actor: str,
    channel: str | None = None,
    target: str | None = None,
    rule: str | None = None,
    duration: int | None = None,
    reason: str | None = None,
    success: bool = True,
) -> None:
    """Trace une action de modération (manuelle ou automatique) au format clé=valeur.

    L'horodatage est ajouté par le formatter.
    """
    fields = {
        "action": action,
        "source": source,
        "channel": channel,
        "actor": actor,
        "target": target,
        "rule": rule,
        "duration": duration,
        "reason": reason,
        "success": success,
    }
    message = " ".join(
        f'{key}="{value}"' if isinstance(value, str) and " " in value else f"{key}={value}"
        for key, value in fields.items()
        if value is not None
    )
    logger = logging.getLogger(ACTIONS_LOGGER_NAME)
    if success:
        logger.info(message)
    else:
        logger.warning(message)
