"""Persistance : jeton du bot (chiffré), chaînes connectées et configuration automod par chaîne.

Deux moteurs sont pris en charge, avec le même schéma et les mêmes requêtes :

* **SQLite** (``aiosqlite``) : par défaut, pratique en local ;
* **PostgreSQL** (``asyncpg``) : quand ``DATABASE_URL`` est défini, par exemple une base Neon gratuite,
  indispensable sur les hébergeurs dont le disque est effacé à chaque redémarrage (Render…).
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from cryptography.fernet import Fernet, InvalidToken

from src.utils.logger import get_logger

logger = get_logger(__name__)

# Schéma commun. « {blob} » vaut BLOB (SQLite) ou BYTEA (PostgreSQL).
SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS tokens (
        user_id        TEXT PRIMARY KEY,
        login          TEXT,
        access_token   {blob} NOT NULL,
        refresh_token  {blob} NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS channels (
        broadcaster_id TEXT PRIMARY KEY,
        login          TEXT NOT NULL,
        active         INTEGER NOT NULL DEFAULT 1,
        joined_at      TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS automod_settings (
        broadcaster_id TEXT PRIMARY KEY REFERENCES channels(broadcaster_id) ON DELETE CASCADE,
        config_json    TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS music_settings (
        broadcaster_id TEXT PRIMARY KEY REFERENCES channels(broadcaster_id) ON DELETE CASCADE,
        config_json    TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS music_queue (
        id              TEXT PRIMARY KEY,
        broadcaster_id  TEXT NOT NULL REFERENCES channels(broadcaster_id) ON DELETE CASCADE,
        position        BIGINT NOT NULL,
        video_id        TEXT NOT NULL,
        title           TEXT NOT NULL,
        channel_title   TEXT NOT NULL,
        duration        INTEGER NOT NULL,
        requested_by    TEXT NOT NULL,
        requested_by_id TEXT NOT NULL,
        status          TEXT NOT NULL,
        created_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS music_queue_channel ON music_queue (broadcaster_id, position)",
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ====================================================================== #
# Chiffrement
# ====================================================================== #
class TokenCipher:
    """Chiffrement symétrique des jetons au repos (clé hors base, dans l'environnement)."""

    def __init__(self, key: str) -> None:
        try:
            self._fernet = Fernet(key.encode())
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY invalide. Générez-en une avec : python main.py --generate-key"
            ) from exc

    def encrypt(self, value: str) -> bytes:
        return self._fernet.encrypt(value.encode())

    def decrypt(self, value: bytes) -> str:
        return self._fernet.decrypt(bytes(value)).decode()


# ====================================================================== #
# Moteurs
# ====================================================================== #
class Backend(ABC):
    """Interface minimale commune. Les requêtes utilisent des paramètres ``?``."""

    name: str
    blob_type: str

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def execute(self, sql: str, *args: Any) -> None: ...

    @abstractmethod
    async def fetch(self, sql: str, *args: Any) -> list[Mapping[str, Any]]: ...

    async def fetchone(self, sql: str, *args: Any) -> Mapping[str, Any] | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def create_schema(self) -> None:
        for statement in SCHEMA:
            await self.execute(statement.format(blob=self.blob_type))


class SQLiteBackend(Backend):
    name = "SQLite"
    blob_type = "BLOB"

    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: Any = None

    async def connect(self) -> None:
        import aiosqlite

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA journal_mode = WAL")

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def execute(self, sql: str, *args: Any) -> None:
        await self._conn.execute(sql, args)
        await self._conn.commit()

    async def fetch(self, sql: str, *args: Any) -> list[Mapping[str, Any]]:
        async with self._conn.execute(sql, args) as cursor:
            return list(await cursor.fetchall())


_PLACEHOLDER_RE = re.compile(r"\?")
# Paramètres de connexion que libpq comprend mais pas asyncpg (Neon ajoute channel_binding).
_UNSUPPORTED_DSN_PARAMS = {"channel_binding"}


def _clean_dsn(dsn: str) -> str:
    parts = urlsplit(dsn)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in _UNSUPPORTED_DSN_PARAMS]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _to_postgres(sql: str) -> str:
    """Convertit les paramètres ``?`` en ``$1, $2…``."""
    counter = iter(range(1, 1000))
    return _PLACEHOLDER_RE.sub(lambda _: f"${next(counter)}", sql)


class PostgresBackend(Backend):
    name = "PostgreSQL"
    blob_type = "BYTEA"

    def __init__(self, dsn: str) -> None:
        self.dsn = _clean_dsn(dsn)
        self._pool: Any = None

    async def connect(self) -> None:
        import asyncpg

        # min_size=0 + fermeture rapide des connexions inactives : la base serverless (Neon) peut
        # se mettre en veille et ne consomme pas le quota gratuit de calcul quand le bot ne l'utilise pas.
        # statement_cache_size=0 : compatible avec les poolers de connexions (PgBouncer).
        self._pool = await asyncpg.create_pool(
            self.dsn,
            min_size=0,
            max_size=5,
            max_inactive_connection_lifetime=60,
            statement_cache_size=0,
            command_timeout=30,
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def execute(self, sql: str, *args: Any) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(_to_postgres(sql), *args)

    async def fetch(self, sql: str, *args: Any) -> list[Mapping[str, Any]]:
        async with self._pool.acquire() as conn:
            return list(await conn.fetch(_to_postgres(sql), *args))


def make_backend(database_url: str | None, sqlite_path: str | Path) -> Backend:
    if database_url:
        if not database_url.startswith(("postgres://", "postgresql://")):
            start = database_url.split(":", 1)[0].split("=", 1)[0]
            hint = f" (elle commence par « {start} »)" if re.fullmatch(r"[A-Za-z_]{1,20}", start) else ""
            raise ValueError(
                f"DATABASE_URL doit commencer par postgresql://{hint}. "
                "Collez uniquement l'adresse, sans le nom de la variable ni guillemets."
            )
        return PostgresBackend(database_url)
    return SQLiteBackend(Path(sqlite_path))


# ====================================================================== #
# Modèles
# ====================================================================== #
@dataclass(frozen=True, slots=True)
class StoredToken:
    user_id: str
    login: str | None
    access_token: str
    refresh_token: str


@dataclass(frozen=True, slots=True)
class Channel:
    broadcaster_id: str
    login: str
    active: bool


def _channel(row: Mapping[str, Any]) -> Channel:
    return Channel(row["broadcaster_id"], row["login"], bool(row["active"]))


# ====================================================================== #
# Accès aux données
# ====================================================================== #
class Database:
    """Accès asynchrone aux données du bot, indépendant du moteur."""

    def __init__(self, backend: Backend, cipher: TokenCipher) -> None:
        self.backend = backend
        self.cipher = cipher

    # ------------------------------------------------------------------ #
    # Cycle de vie
    # ------------------------------------------------------------------ #
    async def connect(self) -> None:
        await self.backend.connect()
        await self.backend.create_schema()
        logger.info("Base de données %s ouverte.", self.backend.name)

    async def close(self) -> None:
        await self.backend.close()

    async def __aenter__(self) -> Database:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _execute(self, sql: str, *args: Any) -> None:
        await self.backend.execute(sql, *args)

    async def _fetch(self, sql: str, *args: Any) -> Sequence[Mapping[str, Any]]:
        return await self.backend.fetch(sql, *args)

    async def _fetchone(self, sql: str, *args: Any) -> Mapping[str, Any] | None:
        return await self.backend.fetchone(sql, *args)

    # ------------------------------------------------------------------ #
    # Jetons
    # ------------------------------------------------------------------ #
    async def save_token(self, user_id: str, access_token: str, refresh_token: str, login: str | None = None) -> None:
        await self._execute(
            """
            INSERT INTO tokens (user_id, login, access_token, refresh_token, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (user_id) DO UPDATE SET
                login = COALESCE(excluded.login, tokens.login),
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                updated_at = excluded.updated_at
            """,
            user_id, login, self.cipher.encrypt(access_token), self.cipher.encrypt(refresh_token), _now(),
        )

    async def get_tokens(self) -> list[StoredToken]:
        tokens = []
        for row in await self._fetch("SELECT user_id, login, access_token, refresh_token FROM tokens"):
            try:
                tokens.append(
                    StoredToken(
                        user_id=row["user_id"],
                        login=row["login"],
                        access_token=self.cipher.decrypt(row["access_token"]),
                        refresh_token=self.cipher.decrypt(row["refresh_token"]),
                    )
                )
            except InvalidToken:
                logger.error(
                    "Impossible de déchiffrer le jeton de %s (TOKEN_ENCRYPTION_KEY a changé ?).", row["user_id"]
                )
        return tokens

    async def delete_token(self, user_id: str) -> None:
        await self._execute("DELETE FROM tokens WHERE user_id = ?", user_id)

    # ------------------------------------------------------------------ #
    # Chaînes
    # ------------------------------------------------------------------ #
    async def upsert_channel(self, broadcaster_id: str, login: str, *, active: bool = True) -> None:
        now = _now()
        await self._execute(
            """
            INSERT INTO channels (broadcaster_id, login, active, joined_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (broadcaster_id) DO UPDATE SET
                login = excluded.login,
                active = excluded.active,
                updated_at = excluded.updated_at
            """,
            broadcaster_id, login, int(active), now, now,
        )

    async def set_channel_active(self, broadcaster_id: str, active: bool) -> None:
        await self._execute(
            "UPDATE channels SET active = ?, updated_at = ? WHERE broadcaster_id = ?",
            int(active), _now(), broadcaster_id,
        )

    async def get_channel(self, broadcaster_id: str) -> Channel | None:
        row = await self._fetchone(
            "SELECT broadcaster_id, login, active FROM channels WHERE broadcaster_id = ?", broadcaster_id
        )
        return _channel(row) if row else None

    async def list_channels(self, *, active_only: bool = True) -> list[Channel]:
        query = "SELECT broadcaster_id, login, active FROM channels"
        if active_only:
            query += " WHERE active = 1"
        return [_channel(row) for row in await self._fetch(query + " ORDER BY login")]

    async def delete_channel(self, broadcaster_id: str) -> None:
        """Supprime une chaîne et sa configuration (droit à l'effacement)."""
        for table in ("music_queue", "music_settings", "automod_settings"):
            await self._execute(f"DELETE FROM {table} WHERE broadcaster_id = ?", broadcaster_id)
        await self._execute("DELETE FROM channels WHERE broadcaster_id = ?", broadcaster_id)

    # ------------------------------------------------------------------ #
    # Configuration automod par chaîne
    # ------------------------------------------------------------------ #
    async def get_automod_config(self, broadcaster_id: str) -> dict[str, Any] | None:
        row = await self._fetchone(
            "SELECT config_json FROM automod_settings WHERE broadcaster_id = ?", broadcaster_id
        )
        return json.loads(row["config_json"]) if row else None

    async def save_automod_config(self, broadcaster_id: str, config: dict[str, Any]) -> None:
        await self._execute(
            """
            INSERT INTO automod_settings (broadcaster_id, config_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT (broadcaster_id) DO UPDATE SET
                config_json = excluded.config_json,
                updated_at = excluded.updated_at
            """,
            broadcaster_id, json.dumps(config, ensure_ascii=False), _now(),
        )

    async def delete_automod_config(self, broadcaster_id: str) -> None:
        await self._execute("DELETE FROM automod_settings WHERE broadcaster_id = ?", broadcaster_id)

    # ------------------------------------------------------------------ #
    # Demandes de musique : réglages et file d'attente par chaîne
    # ------------------------------------------------------------------ #
    async def get_music_config(self, broadcaster_id: str) -> dict[str, Any] | None:
        row = await self._fetchone(
            "SELECT config_json FROM music_settings WHERE broadcaster_id = ?", broadcaster_id
        )
        return json.loads(row["config_json"]) if row else None

    async def save_music_config(self, broadcaster_id: str, config: dict[str, Any]) -> None:
        await self._execute(
            """
            INSERT INTO music_settings (broadcaster_id, config_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT (broadcaster_id) DO UPDATE SET
                config_json = excluded.config_json,
                updated_at = excluded.updated_at
            """,
            broadcaster_id, json.dumps(config, ensure_ascii=False), _now(),
        )

    async def list_music_queue(self, broadcaster_id: str) -> list[dict[str, Any]]:
        rows = await self._fetch(
            "SELECT * FROM music_queue WHERE broadcaster_id = ? ORDER BY position", broadcaster_id
        )
        return [dict(row) for row in rows]

    async def add_music_item(self, item: dict[str, Any]) -> None:
        await self._execute(
            """
            INSERT INTO music_queue (id, broadcaster_id, position, video_id, title, channel_title, duration,
                                     requested_by, requested_by_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            item["id"], item["broadcaster_id"], item["position"], item["video_id"], item["title"],
            item["channel_title"], item["duration"], item["requested_by"], item["requested_by_id"],
            item["status"], _now(),
        )

    async def set_music_item_status(self, item_id: str, status: str) -> None:
        await self._execute("UPDATE music_queue SET status = ? WHERE id = ?", status, item_id)

    async def delete_music_item(self, item_id: str) -> None:
        await self._execute("DELETE FROM music_queue WHERE id = ?", item_id)

    async def clear_music_queue(self, broadcaster_id: str) -> None:
        await self._execute("DELETE FROM music_queue WHERE broadcaster_id = ?", broadcaster_id)
