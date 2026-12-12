"""Point d'entrée du bot de modération Twitch multi-chaînes.

Usage :
    python main.py                 # lance le bot et le serveur web
    python main.py --generate-key  # affiche une nouvelle TOKEN_ENCRYPTION_KEY
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import twitchio
from cryptography.fernet import Fernet
from dotenv import load_dotenv

from src.bot import ConfigError, ModBot, Settings
from src.database import Database, TokenCipher, make_backend
from src.utils.logger import get_logger, setup_logging


async def run() -> None:
    settings = Settings.from_env()
    try:
        cipher = TokenCipher(settings.encryption_key)
        backend = make_backend(settings.database_url, settings.database_path)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    async with Database(backend, cipher) as db:
        bot = ModBot(settings, db)
        async with bot:
            await bot.start()


def main() -> int:
    parser = argparse.ArgumentParser(description="Bot de modération Twitch multi-chaînes")
    parser.add_argument("--generate-key", action="store_true", help="génère une clé de chiffrement des jetons")
    args = parser.parse_args()

    if args.generate_key:
        print(Fernet.generate_key().decode())
        return 0

    # .env.local (écrit par « neon init ») est prioritaire sur .env ; aucun ne remplace l'environnement réel.
    load_dotenv(".env.local")
    load_dotenv(".env")
    setup_logging(os.getenv("LOG_LEVEL", "INFO"), os.getenv("LOG_DIR", "logs"))
    logger = get_logger("main")

    try:
        asyncio.run(run())
    except ConfigError as exc:
        logger.critical("Configuration invalide : %s", exc)
        return 1
    except twitchio.HTTPException as exc:
        logger.critical(
            "Échec de connexion à l'API Twitch (vérifiez TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET) : %s", exc
        )
        return 1
    except KeyboardInterrupt:
        logger.info("Arrêt demandé, au revoir.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
