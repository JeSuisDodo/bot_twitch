# Bot de modération Twitch

Bot de modération Twitch en Python, basé sur **[twitchio 3](https://twitchio.dev)** (EventSub WebSocket + API Helix).
Il fournit des commandes de modération manuelles et un moteur d'**auto-modération configurable**
(liens non autorisés, mots interdits, spam) avec escalade progressive des sanctions.

## Fonctionnalités

### Commandes manuelles (modérateurs et broadcaster uniquement)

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
| `!automod [status\|on\|off\|reload\|reset <utilisateur>]` | | Pilote l'auto-modération à chaud. |

Garde-fous :
- le bot refuse de cibler le broadcaster ou lui-même ;
- une syntaxe invalide renvoie l'usage de la commande ;
- les erreurs de l'API Twitch sont renvoyées dans le chat et journalisées.

### Auto-modération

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
- **Escalade** : chaque infraction est comptée en mémoire par utilisateur et expire après `offense_ttl` secondes.
  La n-ième infraction applique `steps[n]` (par défaut : avertissement → timeout 60 s → 10 min → 1 h → ban).
  `severity_min_step` fixe l'étape minimale selon la gravité (ex. un mot `high` mène directement au ban).
  Le message fautif est supprimé si `delete_message` vaut `true`.

### Journalisation

Toutes les actions sont tracées dans la console et dans `logs/bot.log` (fichier rotatif, ignoré par Git), au format :

```
2026-12-12 18:30:02 | INFO     | bot.actions | action=timeout source=automod actor=automod target=spammer42 rule=spam_duplicate duration=60 reason="[AutoMod] spam_duplicate : 3 messages similaires en 10s" success=True
```

## Architecture

```
.
├── main.py                       # Point d'entrée
├── requirements.txt
├── .env.example                  # Variables d'environnement à copier dans .env
├── config/
│   └── automod.example.json      # Configuration d'auto-modération (copier en automod.json)
└── src/
    ├── bot.py                    # Classe ModBot, Settings, chargement des cogs, événements
    ├── cogs/
    │   ├── moderation.py         # Commandes manuelles
    │   └── automod.py            # Détecteurs, suivi des infractions, écouteur du chat
    └── utils/
        ├── checks.py             # Permissions et parsing des arguments
        └── logger.py             # Configuration du logging
```

## Installation

Prérequis : Python 3.11 ou plus récent (testé avec Python 3.13).

```powershell
git clone https://github.com/<votre-compte>/<votre-depot>.git
cd <votre-depot>
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
Copy-Item config\automod.example.json config\automod.json
```

Sous Linux ou macOS : `source .venv/bin/activate` et `cp` à la place de `Copy-Item`.

## Configuration Twitch

### 1. Créer l'application

1. Ouvrez la [console développeur Twitch](https://dev.twitch.tv/console/apps), puis **Register Your Application**.
2. **OAuth Redirect URL** : `http://localhost:4343/oauth/callback`
3. **Catégorie** : *Chat Bot*. **Type de client** : *Confidential*.
4. Copiez le **Client ID** et générez un **Client Secret**, puis renseignez `TWITCH_CLIENT_ID` et `TWITCH_CLIENT_SECRET` dans `.env`.

### 2. Compte du bot et identifiants

- Il est recommandé d'utiliser un **compte Twitch dédié** au bot.
- Le compte bot doit être **modérateur** de la chaîne. Sur la chaîne, tapez `/mod <login_du_bot>`.
- Récupérez les **ID numériques** du bot (`TWITCH_BOT_ID`) et du broadcaster (`TWITCH_OWNER_ID`), par exemple avec
  `twitch api get users -q login=<login>` ([Twitch CLI](https://dev.twitch.tv/docs/cli/)) ou un convertisseur
  login → ID.

### 3. Scopes OAuth requis (jeton du compte bot)

| Scope | Utilisation |
|---|---|
| `user:read:chat` | Lire le chat via EventSub |
| `user:write:chat` | Envoyer des messages (réponses, avertissements) |
| `user:bot` | Agir en tant que bot dans le chat |
| `moderator:manage:banned_users` | `!ban`, `!unban`, `!timeout`, sanctions automatiques |
| `moderator:manage:chat_messages` | Suppression de messages, `!clear` |
| `moderator:manage:chat_settings` | `!slow`, `!emoteonly`, `!subscribers` |
| `moderator:manage:warnings` | *(optionnel)* avertissements officiels Twitch (`use_twitch_warn`) |

### 4. Obtenir le jeton

**Option A : adaptateur OAuth intégré (recommandé).** Avec `TWITCH_OAUTH_ADAPTER=true`, lancez le bot
(`python main.py`). Ensuite, **connecté à Twitch avec le compte du bot**, ouvrez :

```
http://localhost:4343/oauth?scopes=user:read:chat%20user:write:chat%20user:bot%20moderator:manage:banned_users%20moderator:manage:chat_messages%20moderator:manage:chat_settings%20moderator:manage:warnings
```

Le jeton est enregistré dans `.tio.tokens.json` (ignoré par Git), puis rafraîchi et rechargé automatiquement
aux démarrages suivants. Le bot s'abonne au chat dès l'autorisation, sans redémarrage.

**Option B : jetons existants.** Renseignez `TWITCH_TOKEN` et `TWITCH_REFRESH_TOKEN` (sans préfixe `oauth:`),
générés pour **votre** Client ID avec les scopes ci-dessus.

> L'avertissement `If you require the StarletteAdapter...` affiché au démarrage est sans conséquence :
> le bot utilise l'adaptateur aiohttp par défaut.

## Paramétrage de l'auto-modération

Éditez `config/automod.json`, dont le chemin se règle avec `AUTOMOD_CONFIG_PATH`. Ce fichier est ignoré par Git
car il peut contenir des termes sensibles. S'il est absent, `automod.example.json` est utilisé.

| Clé | Rôle |
|---|---|
| `enabled`, `exempt_vips`, `exempt_users` | Activation globale et exemptions |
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

Après modification, tapez `!automod reload` dans le chat : le rechargement se fait sans redémarrage, et
l'ancienne configuration est conservée si la nouvelle est invalide.

Conseils de réglage :
- commencez avec des seuils tolérants et surveillez `logs/bot.log` avant de durcir ;
- réservez la gravité `high` aux termes sans ambiguïté, car elle peut mener au ban dès la première occurrence ;
- `match_obfuscated` peut produire des faux positifs sur des mots courts ; il ne s'applique qu'aux motifs de 4 caractères ou plus.

## Lancement

```powershell
python main.py
```

Arrêt : `Ctrl+C`.

## Variables d'environnement

| Variable | Obligatoire | Description |
|---|---|---|
| `TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET` | oui | Identifiants de l'application |
| `TWITCH_BOT_ID` | oui | ID numérique du compte bot |
| `TWITCH_OWNER_ID` | oui | ID numérique du broadcaster |
| `TWITCH_CHANNEL` | oui | Login de la chaîne |
| `TWITCH_TOKEN` / `TWITCH_REFRESH_TOKEN` | non | Jetons du compte bot (option B) |
| `BOT_PREFIX` | non | Préfixe des commandes (défaut `!`) |
| `AUTOMOD_CONFIG_PATH` | non | Chemin de la configuration automod (défaut `config/automod.json`) |
| `TWITCH_OAUTH_ADAPTER` | non | Serveur OAuth local sur le port 4343 (défaut `true`) |
| `LOG_LEVEL` / `LOG_DIR` | non | Niveau et dossier des logs (défaut `INFO`, `logs`) |

## Limites connues

- Le compteur d'infractions et l'historique anti-spam sont **en mémoire** : ils sont remis à zéro au redémarrage.
- Le bot modère **une seule chaîne** (celle de `TWITCH_OWNER_ID`).

