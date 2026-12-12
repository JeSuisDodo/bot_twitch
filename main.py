"""Point d'entrée du bot de modération Twitch."""

from __future__ import annotations

import asyncio
import os
import sys

import twitchio
from dotenv import load_dotenv

from src.bot import ConfigError, ModBot, Settings
from src.utils.logger import get_logger, setup_logging


async def run() -> None:
    settings = Settings.from_env()
    bot = ModBot(settings)
    async with bot:
        await bot.start(with_adapter=settings.oauth_adapter)


def main() -> int:
    load_dotenv()
    setup_logging(os.getenv("LOG_LEVEL", "INFO"), os.getenv("LOG_DIR", "logs"))
    logger = get_logger("main")

    try:
        asyncio.run(run())
    except ConfigError as exc:
        logger.critical("Configuration invalide : %s", exc)
        return 1
    except twitchio.HTTPException as exc:
        logger.critical(
            "Échec de connexion à l'API Twitch (vérifiez TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET "
            "et les jetons) : %s",
            exc,
        )
        return 1
    except KeyboardInterrupt:
        logger.info("Arrêt demandé, au revoir.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
