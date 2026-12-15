# Bot de modération Twitch multi-chaînes

Bot de modération Twitch en Python, basé sur **[twitchio 3](https://twitchio.dev)** (`AutoBot`, Conduits EventSub, API Helix).
N'importe quel streamer peut l'ajouter à sa chaîne depuis une **page web de connexion**. Le bot fournit des commandes de
modération et un moteur d'**auto-modération configurable par chaîne** (liens, mots interdits, spam) avec escalade
progressive des sanctions. Les données sont stockées dans **SQLite** en local, ou dans **PostgreSQL** (Neon, gratuit) une fois hébergé sur Render.

## Fonctionnement : un seul lien à envoyer

Envoyez au streamer le lien **`<PUBLIC_URL>/connect`** (ex. `https://bot.example.com/connect`).

1. Le lien ouvre directement l'écran d'autorisation Twitch. Le streamer clique sur **Autoriser**.
2. Le bot rejoint son chat, **se nomme modérateur tout seul** et y envoie un message de bienvenue.
3. À chaque **lancement de live**, le bot annonce sa présence dans le chat (désactivable avec `!automod announce off`).

Le bot surveille le chat en permanence, en live comme hors live. Rien n'est à refaire par la suite, même après un
redémarrage du bot.

Autorisations demandées au streamer :
- `channel:bot` : laisser le bot lire et écrire dans son chat ;
- `channel:manage:moderators` : utilisée **une seule fois**, pour nommer le bot modérateur.

Si la promotion automatique échoue (par exemple parce que le bot est VIP de la chaîne), la page et le chat demandent
au streamer de taper `/mod <login_du_bot>`.

Choix de sécurité :
- **aucun jeton de streamer n'est conservé** : celui reçu à la connexion sert uniquement à nommer le bot modérateur,
  puis il est oublié. Le bot agit ensuite avec son propre compte ;
- seul le **jeton du compte bot** est stocké, **chiffré** (Fernet) avec une clé gardée hors de la base
  (`TOKEN_ENCRYPTION_KEY`) ;
- le flux OAuth est protégé par un paramètre `state` à usage unique, lié au navigateur par un cookie (anti-CSRF) ;
- si un streamer révoque l'application (Paramètres Twitch → Connexions) ou tape `!leave`, la chaîne et sa configuration
  sont **supprimées** de la base.

## Commandes

Toutes les commandes sont réservées aux modérateurs et au broadcaster de la chaîne où elles sont tapées.

| Commande | Alias | Description |
|---|---|---|
| `!timeout <utilisateur> [durée] [raison]` | `!to`, `!tm` | Timeout temporaire. Durée par défaut : 600 s. Accepte `600`, `10m`, `2h`, `1d`. |
| `!ban <utilisateur> [raison]` | `!b` | Ban définitif. |
| `!unban <utilisateur>` | `!pardon`, `!untimeout` | Lève un ban ou un timeout. |
| `!clear` | `!clearchat` | Efface tout l'historique du chat. |
| `!slow [secondes]` | `!slowmode` | Sans argument : bascule (30 s). `0` : désactive. `N` (3 à 120) : active avec N secondes. |
| `!emoteonly` | `!emotes`, `!emoteonlyon` | Bascule le mode emotes uniquement. |
| `!subscribers` | `!subonly`, `!subs` | Bascule le mode abonnés uniquement. |
| `!permit <utilisateur> [secondes]` | `!autoriser` | Autorise un utilisateur à poster des liens pendant un temps donné. |
| `!automod ...` | | Configure l'auto-modération de la chaîne (voir ci-dessous). |
| `!leave` | `!quitter` | **Broadcaster uniquement.** Retire le bot et efface les données de la chaîne. |

Garde-fous :
- le bot refuse de cibler le broadcaster de la chaîne ou lui-même ;
- une syntaxe invalide renvoie l'usage de la commande ;
- les erreurs de l'API Twitch sont renvoyées dans le chat et journalisées. Si le bot n'est pas modérateur, il le signale
  (au plus une fois par heure pour l'auto-modération).

### Configurer l'auto-modération depuis le chat

| Commande | Effet |
|---|---|
| `!automod` ou `!automod status` | État et règles actives |
| `!automod on` / `off` | Active ou désactive toute l'auto-modération |
| `!automod links on\|off` (ou `words`, `spam`) | Active ou désactive une règle |
| `!automod announce on\|off` | Active ou désactive l'annonce au lancement du live |
| `!automod allow <domaine>` / `disallow <domaine>` | Ajoute ou retire un domaine de la liste blanche |
| `!automod addword <expression> [low\|medium\|high]` | Ajoute un mot ou une expression interdite (gravité `medium` par défaut) |
| `!automod delword <expression>` | Retire une expression |
| `!automod reset <utilisateur>` | Remet à zéro le compteur d'infractions d'un utilisateur |
| `!automod default` | Revient à la configuration par défaut |

Chaque modification est validée puis enregistrée en base pour cette chaîne uniquement. Les expressions interdites ne sont
pas écrites dans les logs. Attention : le message `!automod addword ...` reste visible dans le chat, car Twitch
n'autorise pas le bot à supprimer le message d'un autre modérateur.

## Auto-modération

Les modérateurs, le broadcaster et le bot sont toujours exemptés. Les VIP le sont aussi si `exempt_vips` vaut `true`.

- **Liens** : URLs `http(s)://`, `www.` et domaines nus (`discord.gg/...`, `site.com`). Seuls les domaines de
  `allowed_domains` (sous-domaines compris) sont tolérés. Les clips Twitch peuvent être autorisés avec
  `allow_twitch_clips`. `!permit` accorde une exception temporaire.
- **Mots interdits** : texte normalisé (casse, accents, leetspeak simple `0→o 1→i 3→e 4→a 5→s 7→t @→a $→s`,
  lettres répétées). Avec `match_obfuscated`, les séparateurs sont aussi ignorés (`m.o.t`, `m o t`), pour les motifs
  de 4 caractères ou plus. Chaque mot a une gravité : `low`, `medium` ou `high`.
- **Spam** :
  - messages identiques ou quasi identiques (similarité ≥ `similarity_threshold`) : `duplicate_count` messages en `duplicate_window` s ;
  - débit trop élevé : `rate_limit_count` messages en `rate_limit_window` s ;
  - excès de majuscules (`caps_max_ratio`, à partir de `caps_min_length` lettres) ;
  - caractères répétés (plus de `repeated_chars_max` fois d'affilée).
- **Escalade** : chaque infraction est comptée en mémoire, par chaîne et par utilisateur, et expire après `offense_ttl`
  secondes. La n-ième infraction applique `steps[n]` (par défaut : avertissement → timeout 60 s → 10 min → 1 h → ban).
  `severity_min_step` fixe l'étape minimale selon la gravité (ex. un mot `high` mène directement au ban).
  Le message fautif est supprimé si `delete_message` vaut `true`.

### Configuration par défaut

`config/automod.json` (chemin réglable avec `AUTOMOD_CONFIG_PATH`) sert de **modèle** pour les chaînes qui n'ont encore
rien modifié. S'il est absent, `config/automod.example.json` est utilisé. Dès qu'une chaîne modifie sa configuration
avec `!automod`, une copie lui est propre et elle est enregistrée en base.

| Clé | Rôle |
|---|---|
| `enabled`, `exempt_vips`, `exempt_users` | Activation globale et exemptions |
| `announce_on_live`, `live_message` | Annonce envoyée dans le chat au lancement du live |
| `links.allowed_domains` | Domaines autorisés, sous-domaines inclus |
| `links.allow_twitch_clips` | Autorise `clips.twitch.tv` et `twitch.tv/<chaîne>/clip/...` |
| `links.permit_duration` | Durée par défaut de `!permit` (s) |
| `banned_words.words` | Liste de `{"pattern": "...", "severity": "low\|medium\|high"}`. Une chaîne simple vaut `medium`. |
| `banned_words.match_obfuscated` | Détection malgré les séparateurs (`m.o.t`) |
| `spam.*` | Seuils anti-spam (voir plus haut) |
| `escalation.steps` | Étapes : `warn`, `delete`, `timeout` (avec `duration`), `ban` |
| `escalation.severity_min_step` | Étape minimale par gravité (index dans `steps`) |
| `escalation.offense_ttl` | Durée de vie d'une infraction (s) |
| `*.warning_message` | Message d'avertissement. `{user}` est remplacé par le pseudo. |

## Demandes de musique (points de chaîne + lecteur OBS)

Un spectateur échange une récompense de points de chaîne en tapant « titre et artiste » (ou un lien YouTube) :
le bot cherche la vidéo sur YouTube, l'ajoute à une file d'attente, et un **lecteur ajouté dans OBS** la joue.

### Mise en place (administrateur du bot, une fois)
1. Sur [Google Cloud Console](https://console.cloud.google.com/apis/credentials), créez un projet, activez
   **YouTube Data API v3**, puis créez une **clé API** (restreignez-la à cette API).
2. Sur Render → **Environment**, ajoutez `YOUTUBE_API_KEY` avec cette clé.

Quota gratuit : 10 000 unités par jour, soit **environ 100 recherches par jour** pour toutes les chaînes (une recherche
coûte 100 unités ; un lien YouTube direct ou une recherche déjà faite n'en coûte qu'une).

### Pour chaque streamer
1. Ouvrir `https://<votre-service>.onrender.com/music` avec le compte de la chaîne : cela active les points de
   chaîne (autorisation `channel:read:redemptions`) et affiche le **lien privé du lecteur**. Les chaînes connectées
   après l'ajout de cette fonctionnalité reçoivent ce lien dès `/connect`.
2. Dans OBS : **Sources → + → Navigateur**, coller le lien, 1280×720, cocher **Contrôler l'audio via OBS**.
   Options à ajouter à la fin du lien :
   - `&mode=audio` : **titre seul**, la vidéo est invisible (seuls le son et le bandeau « titre / demandé par »
     restent). ⚠️ Masquer le lecteur est contraire aux conditions de l'API YouTube : Google pourrait désactiver la clé ;
   - `&mode=compact` : petite vidéo (356×200, le minimum autorisé par YouTube) en bas à gauche, avec le titre et
     « demandé par » à côté ;
   - `&overlay=0` : vidéo seule, sans bandeau.
3. Sur Twitch : créer la récompense **« Choisir la musique »** avec **Exiger une saisie de texte**. Laisser
   *Ignorer la file d'attente des demandes* décoché : une demande refusée pourra être remboursée par un modérateur
   (le bot ne garde pas le jeton du streamer et ne peut donc pas rembourser lui-même).

Le lecteur n'avance que lorsqu'il est ouvert : rien n'est « joué » quand OBS est fermé.

### Commandes

| Commande | Qui | Effet |
|---|---|---|
| `!song` (`!musique`, `!np`) | tous | Musique en cours et son lien |
| `!queue` (`!file`) | tous | Prochaines musiques |
| `!wrongsong` (`!retirer`) | tous | Retire sa dernière demande en attente |
| `!sr <titre artiste \| lien>` | modérateurs | Ajoute une musique sans points |
| `!skip` (`!suivant`) | modérateurs | Passe la musique en cours |
| `!volume [0-100]` | modérateurs | Volume du lecteur |
| `!activer` · `!desactiver` | modérateurs | Autorise ou refuse les demandes par points. Désactivée, chaque demande reçoit un message `@pseudo` (remboursement manuel par un modérateur) ; la file en cours continue de jouer |
| `!music [status \| on \| off]` | modérateurs | État, activer, désactiver |
| `!music reward <titre>` | modérateurs | Titre de la récompense écoutée (défaut « Choisir la musique ») |
| `!music duree 8m` · `max 25` · `parpersonne 1` | modérateurs | Durée max par titre, taille de file, demandes par personne |
| `!music announce on\|off` · `clear` · `lien` | modérateurs | Annonce « ♪ Lecture », vider la file, où trouver le lien |
| `!music newlink` | streamer | Régénère le lien du lecteur (l'ancien cesse de fonctionner) |

Garde-fous : mots interdits de l'automod vérifiés dans la demande et dans le titre trouvé, vidéos intégrables
uniquement, pas de live, pas de vidéo soumise à une limite d'âge ou bloquée dans `YOUTUBE_REGION`, pas de doublon.

> ⚠️ **Droits d'auteur** : diffuser de la musique commerciale en live peut entraîner des signalements DMCA
> (VOD et clips supprimés, avertissements). Privilégiez la musique libre de droits.

## Journalisation

Toutes les actions sont tracées dans la console et dans `logs/bot.log` (fichier rotatif, ignoré par Git) :

```
2026-12-12 18:30:02 | INFO     | bot.actions | action=timeout source=automod actor=automod channel=streamer target=spammer42 rule=spam_duplicate duration=60 reason="[AutoMod] spam_duplicate : 3 messages similaires en 10s" success=True
```

## Architecture

```
.
├── main.py                       # Point d'entrée (et --generate-key)
├── requirements.txt
├── render.yaml                   # Déploiement Render (Blueprint)
├── .env.example
├── config/
│   └── automod.example.json      # Modèle de configuration d'auto-modération
└── src/
    ├── bot.py                    # ModBot (AutoBot), Settings, jetons, abonnements, événements
    ├── database.py               # SQLite (aiosqlite) ou PostgreSQL (asyncpg) + chiffrement des jetons
    ├── web.py                    # Pages web, connexion OAuth avec state anti-CSRF
    ├── cogs/
    │   ├── moderation.py         # Commandes manuelles, !leave
    │   ├── automod.py            # Détecteurs, escalade, configuration par chaîne, !automod
    │   └── music.py              # Demandes de musique : points de chaîne, file, lecteur OBS
    ├── youtube.py                # Recherche YouTube Data API v3 et filtres
    └── utils/
        ├── checks.py             # Permissions et parsing des arguments
        └── logger.py             # Configuration du logging
```

Tables (identiques en SQLite et PostgreSQL) :
- `tokens` : jeton du compte bot, chiffré ;
- `channels` : chaînes connectées ;
- `automod_settings` : configuration par chaîne (JSON) ;
- `music_settings` / `music_queue` : réglages musique et file d'attente (effacée au fil de la lecture).

## Installation

Prérequis : Python 3.11 ou plus récent (testé avec Python 3.13).

```powershell
git clone https://github.com/JeSuisDodo/bot_twitch.git
cd bot_twitch
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
Copy-Item config\automod.example.json config\automod.json
python main.py --generate-key   # à coller dans TOKEN_ENCRYPTION_KEY
```

Sous Linux ou macOS : `source .venv/bin/activate` et `cp` à la place de `Copy-Item`.

## Configuration Twitch

### 1. Créer l'application

1. Ouvrez la [console développeur Twitch](https://dev.twitch.tv/console/apps), puis **Register Your Application**.
2. **OAuth Redirect URLs** : ajoutez `http://localhost:4343/oauth/callback` pour les tests en local et
   `https://<votre-domaine>/oauth/callback` pour la production.
3. **Catégorie** : *Chat Bot*. **Type de client** : *Confidential*.
4. Renseignez `TWITCH_CLIENT_ID` et `TWITCH_CLIENT_SECRET` dans `.env`.

### 2. Compte du bot

- Créez un **compte Twitch dédié** au bot et renseignez son **ID numérique** dans `TWITCH_BOT_ID`. Pour l'obtenir :
  `twitch api get users -q login=<login>` ([Twitch CLI](https://dev.twitch.tv/docs/cli/)) ou un convertisseur login → ID.
- Lancez le bot (`python main.py`). Ensuite, **connecté à Twitch avec le compte du bot**, ouvrez
  `<PUBLIC_URL>/connect/bot` (en local : `http://localhost:4343/connect/bot`). Le jeton est enregistré, chiffré, et
  rafraîchi automatiquement. Il n'est à refaire que si vous perdez la clé ou si l'accès est révoqué.

Scopes demandés au **compte bot** :

| Scope | Utilisation |
|---|---|
| `user:read:chat`, `user:bot` | Lire les chats via EventSub |
| `user:write:chat` | Envoyer des messages (réponses, avertissements) |
| `moderator:manage:banned_users` | `!ban`, `!unban`, `!timeout`, sanctions automatiques |
| `moderator:manage:chat_messages` | Suppression de messages, `!clear` |
| `moderator:manage:chat_settings` | `!slow`, `!emoteonly`, `!subscribers` |
| `moderator:manage:warnings` | Avertissements officiels Twitch (`use_twitch_warn`) |

Scopes demandés aux **streamers** : `channel:bot` et `channel:manage:moderators` (utilisé une seule fois).

### 3. Tester en local

Avec `PUBLIC_URL` vide, le lien est `http://localhost:4343/connect`. Ouvrez-le avec votre compte principal (pas celui
du bot) pour connecter votre propre chaîne. Ce lien ne fonctionne que sur votre machine : pour l'envoyer à quelqu'un,
le bot doit être déployé publiquement (section suivante).

## Déploiement gratuit : Render + Neon + cron-job.org

Pour que le lien fonctionne chez n'importe qui et que le bot soit présent dès le lancement de chaque live, il doit
tourner **en continu** en ligne. Cette combinaison est entièrement gratuite :

| Élément | Service | Rôle |
|---|---|---|
| Bot et page `/connect` | [Render](https://render.com) (Web Service *Free*) | Héberge le bot, fournit l'adresse HTTPS `https://<nom>.onrender.com` |
| Base de données | [Neon](https://neon.com) (Postgres *Free*) | Conserve le jeton du bot, les chaînes et leurs réglages |
| Maintien en éveil | [cron-job.org](https://cron-job.org) | Empêche Render de mettre le bot en veille |

Pourquoi trois services : le disque de Render est **effacé à chaque redémarrage**, donc une base SQLite locale y serait
perdue, et la base Postgres gratuite de Render expire au bout de 30 jours. Par ailleurs, Render **met en veille** un
service gratuit qui ne reçoit aucune visite pendant 15 minutes, et un bot endormi ne lit plus les chats.

### Étape 1 : créer la base Neon

1. Créez un compte sur [neon.com](https://neon.com) (sans carte bancaire), puis un projet. Choisissez une région en
   Europe (Francfort), la même que Render.
2. Dans **Connect**, copiez la chaîne de connexion (`postgresql://...neon.tech/neondb?sslmode=require...`).
   Elle servira de `DATABASE_URL`. Les tables sont créées automatiquement au premier démarrage du bot.

   En local, `neon init --project-id <id> --org-id <org> --no-config` (CLI Neon) relie le dépôt au projet et écrit
   `DATABASE_URL` dans `.env.local`, que le bot lit automatiquement avant `.env`. `.env.local` et `.neon` sont
   ignorés par Git.

### Étape 2 : déployer sur Render

1. Poussez le projet sur GitHub (dépôt public ou privé).
2. Sur [render.com](https://render.com), créez un compte avec GitHub, puis **New → Blueprint** et choisissez le
   dépôt. Render lit [render.yaml](render.yaml) et vous demande les secrets :
   - `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, `TWITCH_BOT_ID` ;
   - `TOKEN_ENCRYPTION_KEY` (générée avec `python main.py --generate-key`, à conserver aussi en lieu sûr) ;
   - `DATABASE_URL` (la chaîne Neon de l'étape 1).
3. Validez. Render installe les dépendances et démarre le bot, puis affiche son adresse, par exemple
   `https://bot-twitch.onrender.com`. `PORT` et l'URL publique sont détectés automatiquement : inutile de
   renseigner `PUBLIC_URL`, `WEB_HOST` ou `WEB_PORT`.

### Étape 3 : relier Twitch

1. Dans la [console développeur Twitch](https://dev.twitch.tv/console/apps), ajoutez la Redirect URL
   `https://<nom>.onrender.com/oauth/callback` (gardez celle de localhost pour vos tests).
2. Connecté à Twitch avec le **compte du bot**, ouvrez `https://<nom>.onrender.com/connect/bot` une seule fois.

### Étape 4 : empêcher la mise en veille

1. Créez un compte gratuit sur [cron-job.org](https://cron-job.org).
2. **Create cronjob** : URL `https://<nom>.onrender.com/health`, exécution **toutes les 10 minutes**.

Render accorde 750 heures gratuites par mois, assez pour un service allumé en permanence (31 × 24 = 744 h). Un seul
service gratuit doit donc tourner en continu sur le compte Render.

### C'est prêt

Le lien à envoyer aux streamers est **`https://<nom>.onrender.com/connect`**. Chaque `git push` sur GitHub
redéploie automatiquement le bot. Les logs sont visibles dans le tableau de bord Render (onglet **Logs**).

Avant d'ouvrir le bot au public, adaptez la page `/privacy` à votre situation, notamment avec un moyen de contact.

### Autre hébergement (VPS)

Le bot fonctionne aussi sur n'importe quel serveur Linux : SQLite suffit alors si le disque est persistant (sauvegardez
`data/bot.db`). Réglez `PUBLIC_URL=https://bot.example.com` et `WEB_HOST=0.0.0.0`, puis placez un reverse proxy HTTPS
devant le port 4343. Exemple avec Caddy :

```
bot.example.com {
    reverse_proxy localhost:4343
}
```

## Variables d'environnement

| Variable | Obligatoire | Description |
|---|---|---|
| `TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET` | oui | Identifiants de l'application |
| `TWITCH_BOT_ID` | oui | ID numérique du compte bot |
| `TOKEN_ENCRYPTION_KEY` | oui | Clé Fernet (`python main.py --generate-key`) |
| `TWITCH_OWNER_ID` | non | ID de l'administrateur du bot |
| `DATABASE_URL` | sur Render | Base PostgreSQL (`postgresql://...`, ex. Neon). Vide = SQLite local |
| `DATABASE_PATH` | non | Fichier SQLite si `DATABASE_URL` est vide (défaut `data/bot.db`) |
| `PUBLIC_URL` | non | URL publique HTTPS. Vide = `RENDER_EXTERNAL_URL` sur Render, sinon `http://localhost:WEB_PORT` |
| `WEB_HOST` / `WEB_PORT` | non | Interface et port du serveur web. `PORT` (fourni par Render) est prioritaire ; l'interface passe alors à `0.0.0.0` |
| `AUTOMOD_CONFIG_PATH` | non | Modèle de configuration automod (défaut `config/automod.json`) |
| `BOT_PREFIX` | non | Préfixe des commandes (défaut `!`) |
| `YOUTUBE_API_KEY` | non | Clé YouTube Data API v3. Vide = demandes de musique désactivées |
| `YOUTUBE_REGION` | non | Pays pour écarter les vidéos bloquées (défaut `FR`) |
| `LOG_LEVEL` / `LOG_DIR` | non | Niveau et dossier des logs (défaut `INFO`, `logs`) |

> Les avertissements `If you require the StarletteAdapter...` et `No "conduit_id" was passed...` affichés au démarrage
> sont sans conséquence : le bot utilise l'adaptateur aiohttp et crée ou reprend automatiquement sa Conduit.

## Limites connues

- Les compteurs d'infractions et l'historique anti-spam sont **en mémoire** : ils sont remis à zéro au redémarrage.
- Une seule instance du bot doit tourner à la fois (une seule Conduit).
- Sur Render gratuit, le bot redémarre lors de chaque déploiement et occasionnellement pour maintenance. Il reprend
  seul toutes les chaînes ; seuls les compteurs d'infractions en mémoire repartent de zéro.
- Les sanctions nécessitent que le bot soit **modérateur** de chaque chaîne. C'est automatique à la connexion, sauf
  si Twitch refuse la promotion (bot VIP de la chaîne, par exemple).
