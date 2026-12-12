"""Serveur web public : page d'accueil, connexion OAuth des chaînes et du compte bot.

S'appuie sur l'adaptateur aiohttp de twitchio, auquel on ajoute :

* une page d'accueil avec un bouton « Connecter ma chaîne » ;
* un paramètre ``state`` anti-CSRF à usage unique (absent du flux par défaut) ;
* des pages de résultat lisibles et une page de confidentialité.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import secrets
import time
from typing import TYPE_CHECKING

from aiohttp import web
from twitchio import Scopes
from twitchio.web import AiohttpAdapter

from src.utils.logger import get_logger

if TYPE_CHECKING:
    from src.bot import ModBot

logger = get_logger(__name__)

# Le streamer accorde, en un seul clic :
#  - channel:bot : le bot lit et écrit dans son chat avec son propre compte ;
#  - channel:manage:moderators : utilisé UNE fois pour nommer le bot modérateur, puis le jeton est oublié.
# Les sanctions passent ensuite par le jeton du bot, devenu modérateur de la chaîne.
STREAMER_SCOPES = ("channel:bot", "channel:manage:moderators")

BOT_SCOPES = (
    "user:read:chat",
    "user:write:chat",
    "user:bot",
    "moderator:manage:banned_users",
    "moderator:manage:chat_messages",
    "moderator:manage:chat_settings",
    "moderator:manage:warnings",
)

STATE_TTL = 600  # secondes
STATE_ROLES = ("channel", "bot")
STATE_COOKIE = "oauth_state"

_PAGE = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: system-ui, sans-serif; max-width: 40rem; margin: 4rem auto; padding: 0 1.25rem; line-height: 1.6; }}
  h1 {{ font-size: 1.6rem; }}
  .btn {{ display: inline-block; background: #9146ff; color: #fff; padding: .75rem 1.25rem; border-radius: .5rem;
          text-decoration: none; font-weight: 600; }}
  .btn:hover {{ background: #772ce8; }}
  code {{ background: rgba(127,127,127,.15); padding: .1rem .35rem; border-radius: .25rem; }}
  small, footer {{ color: GrayText; }}
  footer {{ margin-top: 3rem; font-size: .9rem; }}
</style>
</head>
<body>
{body}
<footer><a href="/">Accueil</a> · <a href="/privacy">Confidentialité</a></footer>
</body>
</html>
"""


def render(title: str, body: str, status: int = 200) -> web.Response:
    return web.Response(
        text=_PAGE.format(title=html.escape(title), body=body),
        content_type="text/html",
        status=status,
    )


class BotWebAdapter(AiohttpAdapter):
    """Adaptateur OAuth avec pages personnalisées et vérification du ``state``."""

    client: ModBot

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._used_states: dict[str, float] = {}  # anti-rejeu, au mieux (mémoire de l'instance)
        self.router.add_route("GET", "/", self.home)
        self.router.add_route("GET", "/connect", self.connect_channel)
        self.router.add_route("GET", "/connect/bot", self.connect_bot)
        self.router.add_route("GET", "/privacy", self.privacy)
        self.router.add_route("GET", "/health", self.health)
        self.router.add_route("HEAD", "/health", self.health)

    # ------------------------------------------------------------------ #
    # Gestion du state anti-CSRF
    # ------------------------------------------------------------------ #
    # Le state est SIGNÉ (HMAC) plutôt que gardé en mémoire : il reste valide si Render redémarre ou
    # redéploie le service entre le départ vers Twitch et le retour. Format : rôle.expiration.nonce.signature
    def _state_key(self) -> bytes:
        settings = self.client.settings
        material = f"oauth-state\0{settings.encryption_key}\0{settings.client_secret}".encode()
        return hashlib.sha256(material).digest()

    def _sign(self, payload: str) -> str:
        digest = hmac.new(self._state_key(), payload.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def _new_state(self, role: str) -> str:
        payload = f"{role}.{int(time.time()) + STATE_TTL}.{secrets.token_urlsafe(16)}"
        return f"{payload}.{self._sign(payload)}"

    def _consume_state(self, state: str | None, cookie: str | None) -> str | None:
        """Retourne le rôle si le state est authentique, non expiré, non rejoué et lié au navigateur (cookie)."""
        if not state or not cookie or not secrets.compare_digest(state, cookie):
            return None
        payload, _, signature = state.rpartition(".")
        if not payload or not hmac.compare_digest(signature, self._sign(payload)):
            return None
        try:
            role, expires_raw, _nonce = payload.split(".", 2)
            expires = int(expires_raw)
        except ValueError:
            return None
        now = time.time()
        if role not in STATE_ROLES or expires < now:
            return None
        self._used_states = {s: e for s, e in self._used_states.items() if e > now}
        if state in self._used_states:
            return None
        self._used_states[state] = expires
        return role

    def _authorize(self, request: web.Request, role: str, scopes: tuple[str, ...]) -> web.Response:
        state = self._new_state(role)
        payload = self.client._http.get_authorization_url(
            scopes=Scopes(scopes),
            state=state,
            redirect_uri=self._find_redirect(request),
            force_verify=True,
        )
        response = web.HTTPFound(payload["url"])
        response.set_cookie(
            STATE_COOKIE,
            state,
            max_age=STATE_TTL,
            httponly=True,
            secure=self._proto == "https",
            samesite="Lax",
        )
        raise response

    # ------------------------------------------------------------------ #
    # Routes
    # ------------------------------------------------------------------ #
    async def home(self, request: web.Request) -> web.Response:
        bot_login = html.escape(self.client.bot_login or "le bot")
        invite = html.escape(f"{self.client.settings.base_url}/connect")
        return render(
            "Bot de modération Twitch",
            f"""
<h1>Bot de modération Twitch</h1>
<p>Ajoutez <strong>{bot_login}</strong> à votre chaîne en un clic : commandes de modération
(<code>!timeout</code>, <code>!ban</code>, <code>!slow</code>…) et auto-modération des liens, mots interdits et spam.</p>
<p><a class="btn" href="/connect">Ajouter le bot à ma chaîne</a></p>
<p><small>Twitch vous demandera deux autorisations : laisser le bot discuter dans votre chat
(<code>channel:bot</code>) et le nommer modérateur (<code>channel:manage:moderators</code>, utilisée une seule fois).
Aucun jeton de votre compte n'est conservé.</small></p>
<p>Lien à partager avec un streamer : <code>{invite}</code></p>
<p><small>Pour retirer le bot : tapez <code>!leave</code> dans votre chat, ou révoquez l'application dans
Paramètres Twitch → Connexions.</small></p>
""",
        )

    async def connect_channel(self, request: web.Request) -> web.Response:
        return self._authorize(request, "channel", STREAMER_SCOPES)

    async def connect_bot(self, request: web.Request) -> web.Response:
        return self._authorize(request, "bot", BOT_SCOPES)

    async def health(self, request: web.Request) -> web.Response:
        """Point de contrôle pour l'hébergeur et le service de ping qui empêche la mise en veille."""
        return web.Response(text="ok")

    async def privacy(self, request: web.Request) -> web.Response:
        return render(
            "Confidentialité",
            """
<h1>Confidentialité</h1>
<p>Données conservées pour chaque chaîne connectée : son identifiant Twitch, son login, la date de connexion
et sa configuration d'auto-modération.</p>
<p>Aucun jeton d'accès des streamers n'est conservé : celui reçu à la connexion sert une seule fois à nommer le bot
modérateur, puis il est oublié. Seul le jeton du compte du bot est stocké, chiffré.</p>
<p>Les messages du chat sont analysés en mémoire pour l'auto-modération et ne sont pas enregistrés.
Les actions de modération (auteur, cible, règle, raison) sont journalisées.</p>
<p>Suppression : tapez <code>!leave</code> dans votre chat ou révoquez l'application dans Paramètres Twitch →
Connexions ; la chaîne est alors désactivée et sa configuration supprimée.</p>
""",
        )

    async def oauth_redirect(self, request: web.Request) -> web.Response:
        """Désactive la route générique ``/oauth?scopes=...`` (pas de state) au profit de ``/connect``."""
        raise web.HTTPFound("/")

    async def oauth_callback(self, request: web.Request) -> web.Response:
        if "error" in request.query:
            reason = html.escape(request.query.get("error_description", request.query["error"]))
            return render("Connexion annulée", f"<h1>Connexion annulée</h1><p>{reason}</p>", status=400)

        role = self._consume_state(request.query.get("state"), request.cookies.get(STATE_COOKIE))
        if role is None:
            logger.warning("Callback OAuth refusé : state absent, invalide ou expiré.")
            return render(
                "Lien expiré",
                '<h1>Lien expiré ou invalide</h1><p><a href="/">Recommencez depuis la page d\'accueil.</a></p>',
                status=400,
            )

        payload = await self.fetch_token(request)
        if payload.status != 20 or payload.payload is None:
            return render(
                "Erreur",
                "<h1>La connexion a échoué</h1><p>Twitch a refusé l'autorisation. Réessayez plus tard.</p>",
                status=502,
            )

        result = await self.client.handle_authorization(payload.payload, role)
        if result.error:
            return render(
                "Connexion refusée", f"<h1>Connexion refusée</h1><p>{html.escape(result.error)}</p>", status=400
            )

        login = html.escape(payload.payload.user_login or "")
        bot_login = html.escape(self.client.bot_login or "le bot")
        if role == "bot":
            body = f"<h1>Compte bot autorisé</h1><p>Le jeton de <strong>{login}</strong> est enregistré.</p>"
        elif result.moderator:
            body = (
                f"<h1>C'est fait, {login} !</h1>"
                f"<p><strong>{bot_login}</strong> est modérateur de votre chaîne et surveille déjà votre chat. "
                "Il annoncera sa présence à chaque lancement de live.</p>"
                "<p>Vous pouvez fermer cette page. Dans votre chat, <code>!automod</code> affiche sa configuration.</p>"
            )
        else:
            body = (
                f"<h1>Presque fini, {login} !</h1>"
                f"<p>Le bot a rejoint votre chat mais n'a pas pu être nommé modérateur automatiquement "
                f"(par exemple s'il est VIP). Tapez <code>/mod {bot_login}</code> dans votre chat.</p>"
            )
        response = render("Connexion réussie", body)
        response.del_cookie(STATE_COOKIE)
        return response
