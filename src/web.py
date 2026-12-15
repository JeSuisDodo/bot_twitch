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
from typing import TYPE_CHECKING, Any

from aiohttp import web
from twitchio import Scopes
from twitchio.web import AiohttpAdapter

from src.utils.logger import get_logger

if TYPE_CHECKING:
    from src.bot import ModBot

logger = get_logger(__name__)

# Le streamer accorde, en un seul clic :
#  - channel:bot : le bot lit et écrit dans son chat avec son propre compte ;
#  - channel:manage:moderators : utilisé UNE fois pour nommer le bot modérateur, puis le jeton est oublié ;
#  - channel:read:redemptions : le bot est prévenu des récompenses de points de chaîne (demandes de musique).
# Les sanctions passent ensuite par le jeton du bot, devenu modérateur de la chaîne.
STREAMER_SCOPES = ("channel:bot", "channel:manage:moderators", "channel:read:redemptions")

# Page /music : le streamer récupère le lien de son lecteur OBS (et active les points de chaîne s'il s'était
# connecté avant cette fonctionnalité).
MUSIC_SCOPES = ("channel:read:redemptions",)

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
STATE_ROLES = ("channel", "bot", "music")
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


_PLAYER_PAGE = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="referrer" content="strict-origin">
<meta name="robots" content="noindex">
<title>Lecteur musique</title>
<style>
  html, body { margin: 0; height: 100%; background: transparent; overflow: hidden; font-family: system-ui, sans-serif; }
  #player { position: absolute; inset: 0; width: 100%; height: 100%; }
  body.idle #player { visibility: hidden; }
  #bar { position: absolute; left: 0; right: 0; bottom: 0; padding: .6rem 1rem; color: #fff; font-size: 26px;
         background: linear-gradient(transparent, rgba(0,0,0,.8)); text-shadow: 0 1px 3px #000; }
  #bar small { display: block; font-size: .7em; opacity: .85; }
  body.idle #bar, body.nobar #bar { display: none; }
  /* Mode titre seul (&mode=audio) : la vidéo est invisible, seul le bandeau titre s'affiche. */
  body.audio #player { opacity: 0; pointer-events: none; }
  body.audio #bar { display: block; left: 1rem; right: auto; bottom: 1rem; max-width: calc(100% - 2rem);
                    padding: .7rem 1.2rem; border-radius: .8rem; background: rgba(0,0,0,.7); }
  body.audio.idle #bar { display: none; }
  /* Mode compact (&mode=compact) : petite vidéo (minimum autorisé par YouTube) et titre à côté. */
  body.compact #player { left: 1rem; bottom: 1rem; top: auto; width: 356px; height: 200px;
                         border-radius: .8rem 0 0 .8rem; }
  body.compact #bar { display: flex; flex-direction: column; justify-content: center; left: calc(1rem + 356px);
                      right: auto; bottom: 1rem; height: 200px; box-sizing: border-box; width: min(32rem, calc(100% - 356px - 2rem));
                      padding: 0 1.4rem; border-radius: 0 .8rem .8rem 0; background: rgba(0,0,0,.75); }
  body.compact #title { display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
  body.compact.idle #bar { display: none; }
  #notice { position: absolute; inset: 0; display: none; align-items: center; justify-content: center;
            text-align: center; padding: 1rem; background: rgba(0,0,0,.75); color: #fff; font-size: 24px; }
  #notice.show { display: flex; }
  #notice.click { cursor: pointer; }
</style>
</head>
<body class="idle">
<div id="player"></div>
<div id="bar"><span id="title"></span><small id="by"></small></div>
<div id="notice"></div>
<script>
"use strict";
const params = new URLSearchParams(location.search);
const KEY = params.get("key") || "";
const BASE = location.pathname.replace(/\/$/, "");
if (params.get("overlay") === "0") document.body.classList.add("nobar");
if (["audio", "titre", "title"].includes(params.get("mode"))) document.body.classList.add("audio");
if (params.get("mode") === "compact") document.body.classList.add("compact");
let player = null, currentId = null, ending = false, timer = null, stopped = false;
const notice = document.getElementById("notice");

function showNotice(text, clickable) {
  notice.textContent = text;
  notice.className = text ? "show" + (clickable ? " click" : "") : "";
}
notice.addEventListener("click", () => { if (player) player.playVideo(); showNotice(""); });

function schedule(delay) { clearTimeout(timer); if (!stopped) timer = setTimeout(poll, delay); }

async function poll() {
  try {
    const r = await fetch(BASE + "/state?key=" + encodeURIComponent(KEY), { cache: "no-store" });
    if (r.status === 403) { stopped = true; showNotice("Lien du lecteur invalide ou régénéré."); return; }
    if (r.ok) apply(await r.json());
  } catch (e) { /* réseau ou serveur en veille : on réessaie */ }
  schedule(3000);
}

function apply(state) {
  if (typeof state.volume === "number") player.setVolume(state.volume);
  const c = state.current;
  if (!c) {
    if (currentId) { player.stopVideo(); currentId = null; }
    document.body.classList.add("idle");
    return;
  }
  document.body.classList.remove("idle");
  if (c.id !== currentId) {
    currentId = c.id; ending = false;
    document.getElementById("title").textContent = "♪ " + c.title;
    document.getElementById("by").textContent = "demandé par " + c.requested_by;
    player.loadVideoById(c.video_id);
    setTimeout(() => {  // lecture automatique bloquée (navigateur classique, pas OBS)
      if (currentId === c.id && player.getPlayerState() !== YT.PlayerState.PLAYING) {
        showNotice("Cliquez pour lancer la musique", true);
      }
    }, 4000);
  }
}

async function ended(error) {
  if (!currentId || ending) return;
  ending = true;
  const id = currentId;
  try {
    await fetch(BASE + "/ended?key=" + encodeURIComponent(KEY), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item: id, error: error }),
    });
  } catch (e) { /* le serveur passera la musique au prochain appel */ }
  schedule(300);
}

window.onYouTubeIframeAPIReady = () => {
  player = new YT.Player("player", {
    width: "100%", height: "100%",
    playerVars: { autoplay: 1, controls: 0, rel: 0, playsinline: 1, iv_load_policy: 3, disablekb: 1 },
    events: {
      onReady: () => poll(),
      onStateChange: (e) => {
        if (e.data === YT.PlayerState.PLAYING) showNotice("");
        if (e.data === YT.PlayerState.ENDED) ended(null);
      },
      onError: (e) => ended(String(e.data)),
    },
  });
};
</script>
<script src="https://www.youtube.com/iframe_api"></script>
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
        self.router.add_route("GET", "/music", self.connect_music)
        self.router.add_route("GET", r"/player/{broadcaster_id:\d+}", self.player_page)
        self.router.add_route("GET", r"/player/{broadcaster_id:\d+}/state", self.player_state)
        self.router.add_route("POST", r"/player/{broadcaster_id:\d+}/ended", self.player_ended)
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
(<code>!timeout</code>, <code>!ban</code>, <code>!slow</code>…), auto-modération des liens, mots interdits et spam,
et demandes de musique avec les points de chaîne.</p>
<p><a class="btn" href="/connect">Ajouter le bot à ma chaîne</a></p>
<p><small>Twitch vous demandera trois autorisations : laisser le bot discuter dans votre chat
(<code>channel:bot</code>), le nommer modérateur (<code>channel:manage:moderators</code>, utilisée une seule fois)
et voir les récompenses de points de chaîne échangées (<code>channel:read:redemptions</code>).
Aucun jeton de votre compte n'est conservé.</small></p>
<p>Bot déjà ajouté ? <a href="/music">Obtenir le lien du lecteur de musique pour OBS</a></p>
<p>Lien à partager avec un streamer : <code>{invite}</code></p>
<p><small>Pour retirer le bot : tapez <code>!leave</code> dans votre chat, ou révoquez l'application dans
Paramètres Twitch → Connexions.</small></p>
""",
        )

    async def connect_channel(self, request: web.Request) -> web.Response:
        return self._authorize(request, "channel", STREAMER_SCOPES)

    async def connect_bot(self, request: web.Request) -> web.Response:
        return self._authorize(request, "bot", BOT_SCOPES)

    async def connect_music(self, request: web.Request) -> web.Response:
        return self._authorize(request, "music", MUSIC_SCOPES)

    # ------------------------------------------------------------------ #
    # Lecteur de musique pour OBS (protégé par la clé secrète de la chaîne)
    # ------------------------------------------------------------------ #
    async def _player(self, request: web.Request) -> tuple[Any, str]:
        music = self.client.get_component("Music")
        broadcaster_id = request.match_info["broadcaster_id"]
        if music is None or not await music.authorize_player(broadcaster_id, request.query.get("key")):
            raise web.HTTPForbidden(text="Lien du lecteur invalide.")
        return music, broadcaster_id

    async def player_page(self, request: web.Request) -> web.Response:
        await self._player(request)
        return web.Response(
            text=_PLAYER_PAGE,
            content_type="text/html",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "strict-origin", "X-Robots-Tag": "noindex"},
        )

    async def player_state(self, request: web.Request) -> web.Response:
        music, broadcaster_id = await self._player(request)
        return web.json_response(await music.player_state(broadcaster_id), headers={"Cache-Control": "no-store"})

    async def player_ended(self, request: web.Request) -> web.Response:
        music, broadcaster_id = await self._player(request)
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="JSON invalide.") from None
        item_id = str(data.get("item") or "")[:32] if isinstance(data, dict) else ""
        error = data.get("error") if isinstance(data, dict) else None
        if item_id:
            await music.player_ended(broadcaster_id, item_id, str(error)[:16] if error else None)
        return web.json_response({"ok": True})

    async def health(self, request: web.Request) -> web.Response:
        """Point de contrôle pour l'hébergeur et le service de ping qui empêche la mise en veille."""
        return web.Response(text="ok")

    async def privacy(self, request: web.Request) -> web.Response:
        return render(
            "Confidentialité",
            """
<h1>Confidentialité</h1>
<p>Données conservées pour chaque chaîne connectée : son identifiant Twitch, son login, la date de connexion
et ses réglages (auto-modération, demandes de musique).</p>
<p>Demandes de musique : la file d'attente conserve le titre YouTube demandé et le pseudo du spectateur,
effacés dès que la musique est jouée, passée ou retirée. Le lecteur utilise le lecteur intégré de YouTube,
soumis aux règles de confidentialité de Google.</p>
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
        player = _player_help(result.player_url) if result.player_url else ""
        if role == "music":
            body = f"<h1>Lecteur de musique de {login}</h1>{player}"
        elif role == "bot":
            body = f"<h1>Compte bot autorisé</h1><p>Le jeton de <strong>{login}</strong> est enregistré.</p>"
        elif result.moderator:
            body = (
                f"<h1>C'est fait, {login} !</h1>"
                f"<p><strong>{bot_login}</strong> est modérateur de votre chaîne et surveille déjà votre chat. "
                "Il annoncera sa présence à chaque lancement de live.</p>"
                "<p>Dans votre chat, <code>!automod</code> affiche sa configuration.</p>"
                f"{player}"
            )
        else:
            body = (
                f"<h1>Presque fini, {login} !</h1>"
                f"<p>Le bot a rejoint votre chat mais n'a pas pu être nommé modérateur automatiquement "
                f"(par exemple s'il est VIP). Tapez <code>/mod {bot_login}</code> dans votre chat.</p>"
                f"{player}"
            )
        response = render("Connexion réussie", body)
        response.del_cookie(STATE_COOKIE)
        return response


def _player_help(url: str) -> str:
    """Bloc « demandes de musique » : lien privé du lecteur et mise en place dans OBS et Twitch."""
    link = html.escape(url)
    return f"""
<h2>🎵 Demandes de musique (optionnel)</h2>
<p>Lien <strong>privé</strong> de votre lecteur, à ne pas partager ni montrer en live :</p>
<p><input readonly value="{link}" onclick="this.select()" style="width:100%;font:inherit;padding:.4rem"></p>
<ol>
<li>Dans OBS : <em>Sources → + → Navigateur</em>, collez ce lien, taille 1280×720, et cochez
<em>Contrôler l'audio via OBS</em>. Pour n'afficher que le titre (sans la vidéo), ajoutez
<code>&amp;mode=audio</code> à la fin du lien ; pour une petite vidéo avec le titre à côté,
<code>&amp;mode=compact</code>.</li>
<li>Sur Twitch : <em>Tableau de bord → Points de chaîne → Récompenses personnalisées</em>, créez la récompense
<strong>« Choisir la musique »</strong> et cochez <em>Exiger une saisie de texte</em>
(invite : « Titre et artiste »). Laissez <em>Ignorer la file d'attente des demandes</em> décoché pour pouvoir
rembourser une demande refusée.</li>
<li>Dans le chat : <code>!activer</code> / <code>!desactiver</code>, <code>!music</code> (réglages), <code>!skip</code>, <code>!volume 40</code>, <code>!queue</code>,
<code>!song</code>. Un autre titre de récompense ? <code>!music reward Mon titre</code>.</li>
</ol>
<p><small>Attention aux droits d'auteur : la musique commerciale diffusée en live peut entraîner des signalements
DMCA (VOD et clips supprimés). Privilégiez la musique libre de droits.</small></p>
<p><small>Lien perdu ? Revenez sur <code>/music</code>. Lien divulgué ? Tapez <code>!music newlink</code>.</small></p>
"""
