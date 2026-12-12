"""Recherche de vidéos YouTube (API Data v3) pour les demandes de musique.

Quota gratuit : 10 000 unités par jour. Une recherche coûte 100 unités, une vérification de vidéo 1 unité :
environ 100 recherches par jour, toutes chaînes confondues. Un lien YouTube direct ne coûte qu'une unité, et
les recherches identiques sont mises en cache pour économiser le quota.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp

from src.utils.logger import get_logger

logger = get_logger(__name__)

API = "https://www.googleapis.com/youtube/v3"
SEARCH_RESULTS = 8
CACHE_TTL = 24 * 3600
CACHE_MAX = 500

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


class YouTubeError(Exception):
    """Demande impossible ; le message (en français) peut être affiché dans le chat."""


@dataclass(frozen=True, slots=True)
class Video:
    id: str
    title: str
    channel: str
    duration: int  # secondes


def parse_video_id(text: str) -> str | None:
    """Extrait l'identifiant d'une vidéo depuis un lien YouTube (watch, youtu.be, shorts, music)."""
    for word in text.split():
        candidate = word.strip("<>()[]")
        if "://" not in candidate:
            candidate = "https://" + candidate
        try:
            url = urlparse(candidate)
        except ValueError:
            continue
        host = (url.hostname or "").lower()
        if host not in _YOUTUBE_HOSTS:
            continue
        if host == "youtu.be":
            video_id = url.path.strip("/").split("/")[0]
        elif url.path.startswith(("/shorts/", "/embed/", "/live/")):
            video_id = url.path.split("/")[2] if url.path.count("/") >= 2 else ""
        else:
            video_id = parse_qs(url.query).get("v", [""])[0]
        if _VIDEO_ID_RE.match(video_id):
            return video_id
    return None


def parse_duration(value: str) -> int:
    """Convertit une durée ISO 8601 (``PT3M20S``) en secondes ; 0 si inconnue (ex. live)."""
    match = _DURATION_RE.match(value or "")
    if not match:
        return 0
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def format_duration(seconds: int) -> str:
    minutes, secs = divmod(max(0, seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


class YouTubeClient:
    def __init__(self, api_key: str, region: str = "FR") -> None:
        self.api_key = api_key
        self.region = region.upper()
        self._session: aiohttp.ClientSession | None = None
        self._cache: dict[str, tuple[str, float]] = {}  # requête normalisée -> (video_id, expiration)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _get(self, endpoint: str, **params: Any) -> dict[str, Any]:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        params["key"] = self.api_key
        try:
            async with self._session.get(f"{API}/{endpoint}", params=params) as response:
                data: dict[str, Any] = await response.json(content_type=None)
                status = response.status
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            logger.warning("YouTube injoignable : %s", exc)
            raise YouTubeError("YouTube ne répond pas, réessayez dans un instant.") from exc
        if status != 200:
            reasons = {e.get("reason") for e in data.get("error", {}).get("errors", [])}
            logger.error("Erreur API YouTube %s : %s", status, data.get("error", {}).get("message", reasons))
            if reasons & {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}:
                raise YouTubeError("le quota YouTube du jour est épuisé, réessayez demain.")
            raise YouTubeError("la recherche YouTube a échoué.")
        return data

    def _rejection(self, item: dict[str, Any], max_duration: int) -> str | None:
        """Raison pour laquelle une vidéo ne peut pas être jouée, ou ``None`` si elle convient."""
        status = item.get("status", {})
        details = item.get("contentDetails", {})
        snippet = item.get("snippet", {})
        restriction = details.get("regionRestriction", {})
        duration = parse_duration(details.get("duration", ""))
        if not status.get("embeddable", False) or status.get("privacyStatus") not in {"public", "unlisted"}:
            return "cette vidéo ne peut pas être lue en dehors de YouTube"
        if snippet.get("liveBroadcastContent", "none") != "none" or duration == 0:
            return "les lives ne sont pas acceptés"
        if details.get("contentRating", {}).get("ytRating") == "ytAgeRestricted":
            return "cette vidéo est soumise à une limite d'âge"
        if self.region in restriction.get("blocked", []) or (
            "allowed" in restriction and self.region not in restriction["allowed"]
        ):
            return "cette vidéo est bloquée dans ce pays"
        if duration > max_duration:
            return f"elle dure {format_duration(duration)} (maximum {format_duration(max_duration)})"
        return None

    async def _videos(self, ids: list[str]) -> list[dict[str, Any]]:
        data = await self._get("videos", part="snippet,contentDetails,status", id=",".join(ids))
        by_id = {item["id"]: item for item in data.get("items", [])}
        return [by_id[i] for i in ids if i in by_id]  # conserve l'ordre de pertinence

    @staticmethod
    def _video(item: dict[str, Any]) -> Video:
        snippet = item["snippet"]
        return Video(
            id=item["id"],
            title=snippet.get("title", "?"),
            channel=snippet.get("channelTitle", "?"),
            duration=parse_duration(item["contentDetails"].get("duration", "")),
        )

    async def find(self, query: str, max_duration: int) -> Video:
        """Trouve la première vidéo jouable pour « titre artiste » ou un lien YouTube."""
        query = " ".join(query.split())[:200]
        if not query:
            raise YouTubeError("indiquez le titre et l'artiste.")

        video_id = parse_video_id(query)
        if video_id:
            items = await self._videos([video_id])
            if not items:
                raise YouTubeError("vidéo introuvable.")
            reason = self._rejection(items[0], max_duration)
            if reason:
                raise YouTubeError(reason + ".")
            return self._video(items[0])

        key = query.casefold()
        cached = self._cache.get(key)
        if cached and cached[1] > time.time():
            items = await self._videos([cached[0]])
            if items and self._rejection(items[0], max_duration) is None:
                return self._video(items[0])

        data = await self._get(
            "search", part="id", type="video", q=query, maxResults=SEARCH_RESULTS,
            videoEmbeddable="true", videoCategoryId="10", safeSearch="moderate", regionCode=self.region,
        )
        ids = [r["id"]["videoId"] for r in data.get("items", []) if r.get("id", {}).get("videoId")]
        if not ids:
            raise YouTubeError("aucune musique trouvée pour cette recherche.")
        first_reason = None
        for item in await self._videos(ids):
            reason = self._rejection(item, max_duration)
            if reason is None:
                self._remember(key, item["id"])
                return self._video(item)
            first_reason = first_reason or reason
        raise YouTubeError(f"aucun résultat jouable ({first_reason}).")

    def _remember(self, key: str, video_id: str) -> None:
        now = time.time()
        if len(self._cache) >= CACHE_MAX:
            self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
            while len(self._cache) >= CACHE_MAX:
                self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (video_id, now + CACHE_TTL)
