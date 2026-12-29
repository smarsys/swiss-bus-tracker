# 🚌 Swiss Bus Tracker

[![CI](https://github.com/smarsys/swiss-bus-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/smarsys/swiss-bus-tracker/actions/workflows/ci.yml)

Application web de suivi en temps réel des bus et trains du transport public suisse (CarPostal, CFF, tl, etc.). Utilise l'API OJP 2.0 d'[opentransportdata.swiss](https://opentransportdata.swiss) pour afficher les prochains départs à un arrêt donné, avec heure planifiée, heure réelle, retard et indication si le véhicule est déjà passé.

## Aperçu

- Recherche d'arrêts avec autocomplétion
- Ajout de favoris avec filtre par ligne et direction
- Affichage des 5 prochains départs avec retard en temps réel
- Rafraîchissement automatique toutes les 30 secondes
- Interface mobile-first, responsive

## Prérequis

- Python 3.11+
- Clé API OJP 2.0 (gratuite) — [créer un compte et obtenir une clé](https://opentransportdata.swiss/en/dev-dashboard/)

## Installation

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Éditer .env et coller votre clé API
```

## Lancement

```bash
uvicorn app.main:app --reload --port 8000
```

Ouvrir [http://localhost:8000](http://localhost:8000) dans un navigateur.

## Utilisation

1. Tapez le nom d'un arrêt dans la barre de recherche (ex: "Oulens")
2. Sélectionnez l'arrêt dans la liste déroulante
3. Optionnellement, filtrez par numéro de ligne et/ou direction
4. Cliquez "Ajouter" pour créer un favori
5. Les prochains départs s'affichent automatiquement et se rafraîchissent toutes les 30s

## API v1 (app mobile)

L'app Swiss Bus Tracker n'appelle que ces routes. Les routes `/api/*` restent pour la PWA, inchangées.
Toutes les heures sont en ISO 8601 avec décalage (UTC côté serveur ; l'app affiche en Europe/Zurich).
Noms de champs en snake_case ; valeurs de `status` en camelCase.

### `GET /v1/stops/search?q=<texte>&limit=<n>`

- `q` : 2 à 100 caractères (espaces de bord ignorés) ; `limit` : 1 à 20, défaut 8.
- Réponse 200 : `{"stops": [{"stop_ref": "8504200", "name": "Yverdon-les-Bains", "locality": "Yverdon-les-Bains", "lat": 46.78, "lon": 6.64}]}`
- `locality` peut être `""` ; `lat`/`lon` valent `0.0` si OJP ne les donne pas. Mis en cache 5 min (`STOP_SEARCH_CACHE_TTL_SECONDS`).

### `GET /v1/departures?stop_ref=<id>&line=<ligne>&direction=<texte>&window_min=<min>&limit=<n>`

- `stop_ref` obligatoire ; `line` (égalité exacte) et `direction` (contenu dans la destination ou un arrêt suivant, sans casse) facultatifs ; `window_min` 1 à 360, défaut 60 ; `limit` 1 à 50, défaut 5.
- Réponse 200 :

```json
{
  "stop_ref": "8504200",
  "fetched_at": "2026-12-17T01:05:12.345678Z",
  "departures": [
    {
      "line": "S1",
      "destination": "Yverdon-les-Bains",
      "scheduled_time": "2026-12-17T07:12:00Z",
      "estimated_time": "2026-12-17T07:15:00Z",
      "delay_minutes": 3,
      "status": "delayed",
      "already_passed": false,
      "stop_name": "Chavornay",
      "mode": "rail",
      "onward_stops": ["Essert-Pittet", "Yverdon-les-Bains"]
    }
  ]
}
```

- `fetched_at` : moment où **le relais** a interrogé OJP (pas l'horodatage d'OJP). Les départs sont servis depuis le cache pendant `CACHE_TTL_SECONDS` (20 s) ; chaque processus a son cache, deux réponses successives peuvent donc venir de deux caches différents.
- `status` : `onTime` (≤ 1 min), `delayed`, `cancelled`, `scheduled` (pas de temps réel), `unknown`. `delay_minutes` et `already_passed` sont calculés à la réception de la réponse OJP, juste après `fetched_at` (pris avant l'appel, pour que l'âge affiché ne soit jamais trop jeune). L'app calcule l'âge à partir de `fetched_at` et ne suppose pas qu'il ne fait qu'augmenter.
- `estimated_time` vaut `null` sans temps réel.

### `POST /v1/departures`

Même réponse que `GET /v1/departures`, avec l'arrêt dans le **corps** : pour « Autour de moi », où les arrêts demandés ensemble diraient où se trouve l'utilisateur. Le journal d'accès ne contient que `POST /v1/departures`. Le cache de 20 s est commun aux deux routes ; il garde les départs d'un arrêt, sans dire qui les a demandés.

Corps JSON (tout champ inconnu → 422) : `{"stop_ref": "8504200", "window_min": 120, "limit": 50}`. `window_min` 1 à 360, défaut 60 ; `limit` 1 à 50, défaut 5. Pas de `line` ni de `direction` : l'app filtre elle-même.

### `POST /v1/stops/nearby`

Arrêts autour d'un point (OJP LocationInformationRequest, cercle), pour « Autour de moi » et « Rentrer ».
**Confidentialité** : la position est dans le **corps** (jamais dans l'URL), arrondie à 3 décimales (environ 100 m), ni journalisée ni conservée (pas de cache). L'app l'arrondit avant l'envoi ; le relais l'arrondit de nouveau, si bien qu'un point exact ne part jamais chez OJP.

Corps JSON (tout champ inconnu → 422) : `{"lat": 46.517, "lon": 6.629, "radius_m": 300}`

- `lat`, `lon` : après arrondi, entre 45.7 et 47.9 et entre 5.8 et 10.6, sinon 422 `outside_area`. `radius_m` : 100 à 1000 mètres, défaut 300.
- Réponse 200 : `{"stops": [{"stop_ref": "8501120", "name": "Lausanne", "distance_m": 24, "modes": ["train"]}]}`, du plus proche au plus loin, 20 au plus.
- `distance_m` : à vol d'oiseau depuis le point **arrondi**, donc à environ 70 m près.
- `modes` : parmi `train`, `metro`, `tram`, `bus`, `other` ; `[]` si OJP ne les donne pas.
- `stops: []` : OJP n'a trouvé aucun arrêt dans le cercle. Une erreur d'OJP, ou des lieux tous inutilisables ou loin du cercle, donne 502 : jamais « aucun arrêt » par défaut.
- Les arrêts d'une même gare ne sont pas regroupés.

### `POST /v1/trips`

Itinéraires entre deux arrêts (OJP TripRequest), pour les habitudes Pro de l'app.
**Confidentialité** : l'origine et la destination sont dans le **corps** (jamais dans l'URL), ni journalisées ni conservées (pas de cache). Le journal d'accès ne contient que `POST /v1/trips`.

Corps JSON (tout champ inconnu → 422) :

```json
{"origin": "8570187", "destination": "8504200", "datetime": "2026-12-22T07:00:00+01:00", "arrive_by": false, "limit": 4}
```

- `origin`, `destination` : `stop_ref` de `/v1/stops/search` (1 à 100 caractères `A-Z a-z 0-9 : . _ -`), différents.
- `datetime` : ISO 8601 **avec décalage obligatoire** (une heure sans décalage → 422 : le relais ne devine pas le fuseau). Heure de départ souhaitée, ou d'arrivée si `arrive_by` vaut `true`.
- `datetime` doit tomber entre maintenant − 1 jour et maintenant + 400 jours, sinon 422 `date_out_of_range`.
- `limit` : 1 à 6, défaut 4. Le relais demande `limit + 2` trajets à OJP, car OJP peut proposer un trajet avant l'heure de départ (ou après l'heure d'arrivée) demandée : ceux-là sont retirés, puis la liste est coupée à `limit`. Limite connue : si OJP ne renvoyait que des trajets hors de la fenêtre, la réponse serait `trips: []` comme « aucun trajet » (cas jamais observé, non distingué).
- Réponse 200 :

```json
{
  "fetched_at": "2026-12-22T05:58:01.123456Z",
  "trips": [
    {
      "start_time": "2026-12-22T06:23:00Z",
      "end_time": "2026-12-22T07:20:00Z",
      "duration_minutes": 57,
      "transfers": 1,
      "cancelled": false,
      "infeasible": false,
      "legs": [
        {
          "kind": "timed", "mode": "bus", "line": "425", "destination": "Echallens gare",
          "board": {"stop_ref": "ch:1:sloid:70187:0:40469", "name": "Oulens-sous-Echallens, collège",
                    "scheduled_time": "2026-12-22T06:23:00Z", "estimated_time": "2026-12-22T06:26:00Z",
                    "quay": "A", "not_serviced": false},
          "alight": {"stop_ref": "ch:1:sloid:70238:0:971355", "name": "Echallens, gare",
                     "scheduled_time": "2026-12-22T06:33:00Z", "estimated_time": null,
                     "quay": "", "not_serviced": false},
          "cancelled": false,
          "watch_ref": {"journey_ref": "ojp:96240:_x0020_:R:j26:14", "operating_day": "2026-12-22",
                        "board_stop_ref": "ch:1:sloid:70187:0:40469"},
          "from_name": "", "from_stop_ref": "", "to_name": "", "to_stop_ref": "", "duration_minutes": null
        },
        {
          "kind": "transfer", "mode": "walk", "board": null, "alight": null, "watch_ref": null,
          "from_name": "Echallens, gare", "from_stop_ref": "ch:1:sloid:70238:0:971355",
          "to_name": "Echallens, gare", "to_stop_ref": "ch:1:sloid:70238:0:2", "duration_minutes": 4
        }
      ]
    }
  ]
}
```

- `kind` : `timed` (transport public : `board`, `alight`, `line`, `mode`, `destination`), `transfer` (correspondance à pied entre deux arrêts) ou `continuous` (trajet individuel, `mode` = `foot`…). Pour `transfer` et `continuous` : `from_*`, `to_*`, `duration_minutes` (arrondi au-dessus ; `null` si OJP ne le donne pas).
- `stop_ref` d'un tronçon : souvent un identifiant de quai (`ch:1:sloid:…`), pas l'identifiant d'arrêt de la recherche.
- `watch_ref` : identifiant stable pour surveiller un tronçon (course OJP + jour d'exploitation + arrêt de montée). `null` quand OJP ne donne pas de jour d'exploitation daté (ex. `Unknown`) : ce tronçon ne peut pas être surveillé.
- Temps réel en mode `explanatory` : un trajet ou un tronçon **annulé reste dans la réponse** avec `cancelled: true` (le mode par défaut d'OJP le retirerait sans rien dire). `infeasible` : correspondance impossible selon le temps réel.
- Aucun trajet trouvé (`TRIP_NOTRIPFOUND`) : `200` avec `trips: []`. Une réponse OJP sans trajet et sans ce code (autre erreur, statut `false`) donne 502 : jamais « aucun trajet » par défaut.

### `PUT /v1/habits`

Habitudes Pro à surveiller pour un appareil. Le corps **remplace tout** ce que le relais connaissait de cet appareil : ajouter, modifier ou supprimer une habitude, c'est renvoyer la liste à jour. Une liste vide efface le jeton et tout ce qui s'y rattache.
**Confidentialité** : le jeton et les tronçons sont dans le corps, jamais dans l'URL ni dans un journal. Tout champ inconnu → 422, sans écho de la valeur reçue.

```json
{
  "platform": "ios",
  "token": "<jeton APNs en hexadécimal, ou jeton FCM>",
  "previous_token": null,
  "habits": [
    {"id": "12", "days": 31, "threshold_min": 3,
     "legs": [{"line": "425", "board_stop_ref": "ch:1:sloid:70187:0:40469",
               "journey_ref": "ojp:96240:_x0020_:R:j26:14", "depart_minutes": 443}]}
  ]
}
```

- `previous_token` (facultatif) : ancien jeton du même appareil, quand le système l'a renouvelé ; il est effacé.
- `habits` : 50 au plus, 10 tronçons au plus par habitude. `id` : numéro choisi par l'app, renvoyé dans l'alerte pour ouvrir le bon écran.
- `days` : lundi = 1, mardi = 2, mercredi = 4… dimanche = 64, additionnés. `threshold_min` : retard minimum à signaler (1 à 120), `null` = annulation seulement.
- `line`, `board_stop_ref`, `journey_ref` : ceux du tronçon dans la réponse de `/v1/trips` (`watch_ref`).
- `depart_minutes` : heure prévue de départ, en minutes depuis minuit, heure suisse, au jour de l'habitude ; 1440 et plus = après minuit, le lendemain.
- Réponse 200 : `{"habits": 1, "push_available": true, "retention_days": 90}`. `push_available: false` : le relais n'a pas de clé pour cette plateforme, ou sa surveillance ne tourne plus (aucun passage depuis 10 minutes) : aucune alerte ne partira et l'app doit le dire. Une clé révoquée par Apple ou Google n'est pas détectée ici, seulement dans le journal.
- 503 `habits_unavailable` : la surveillance n'est pas configurée sur ce serveur, ou sa base est illisible.

**Ce que fait le relais.** Chaque minute (toutes les 3 minutes entre 30 et 15 minutes avant le départ), un seul processus interroge OJP pour les tronçons qui partent dans les 30 minutes, jusqu'à leur départ réel (au plus 60 minutes après l'heure prévue). Une seule requête par arrêt et par créneau de 5 minutes, quel que soit le nombre d'appareils. Une alerte part :

- à l'annulation du départ, ou si l'arrêt n'est plus desservi ;
- quand le retard atteint le seuil, puis seulement s'il augmente encore d'au moins 3 minutes (ou du seuil, s'il est plus grand), ou repasse au-dessus du seuil ;
- quand une alerte déjà envoyée n'est plus vraie : retard réduit d'au moins 2 minutes, départ rétabli (seulement si le temps réel le confirme).

Chaque alerte nomme la catégorie `habit_alert` (`aps.category` sur iOS, `data.categoryId` sur Android), qui porte le bouton « Prochaines options » de l'app. Sur Android, le message FCM n'a **pas** de bloc `notification` : avec ce bloc, Firebase dessine l'alerte lui-même quand l'app est fermée, sans bouton. C'est donc l'app qui l'affiche, à partir de `data` : expo-notifications quand elle est fermée ou en arrière-plan, son propre code quand elle est ouverte. **Un build de l'app antérieur à swiss-bus-tracker-app#35 n'affiche rien s'il est ouvert à l'écran** : mettre l'app à jour avant de déployer cette version.

Sans temps réel, rien n'est affirmé. Un départ introuvable chez OJP n'envoie rien ; seul leur nombre est journalisé.

**Ce qui est gardé** (SQLite) : jeton, plateforme, date du dernier contact, tronçons, dernière alerte envoyée par jour (3 jours). Tout est effacé à la demande de l'app, quand Apple ou Google déclare le jeton mort, ou après **90 jours sans contact**. Le texte de l'alerte (ligne, arrêt, heures) et le numéro de l'habitude passent par Apple ou Google.

### Erreurs

| Code | Corps | Sens |
|---|---|---|
| 422 | `{"detail": …}` | Paramètre invalide (longueur, caractère de contrôle). Sur `/v1/trips`, `/v1/habits`, `/v1/stops/nearby` et `POST /v1/departures`, chaque erreur ne donne que `loc`, `type` et `msg` : jamais la valeur reçue. |
| 422 | `{"detail": "same_stop"}`, `"unknown_stop"`, `"date_out_of_range"` | `/v1/trips` : origine = destination, arrêt inconnu d'OJP, date hors de l'horaire. |
| 422 | `{"detail": "outside_area"}` | `/v1/stops/nearby` : point hors de la Suisse et de ses abords. |
| 429 | `{"detail": "rate_limited"}` + en-tête `Retry-After` (s) | Trop de requêtes pour ce client. |
| 503 | `{"detail": "habits_unavailable"}` | `/v1/habits` : surveillance non configurée ou base illisible. |
| 502 | `{"detail": "upstream_unavailable"}` | OJP injoignable, en erreur ou réponse illisible. |

## Exploitation

| Variable | Défaut | Rôle |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Niveau des journaux. Le XML OJP n'est plus jamais journalisé. |
| `ENABLE_DEBUG_ENDPOINTS` | vide | `1` réactive `/api/debug/now` (hors production uniquement). |
| `RATE_LIMIT_PER_MINUTE` | `120` | Requêtes par minute et par client sur `/api/*` et `/v1/*`, **par processus** (2 workers ⇒ jusqu'au double). `0` désactive. |
| `RATE_LIMIT_PROXY_HOPS` | `1` | Nombre de proxys de confiance devant l'app. Le client est identifié par l'entrée de `X-Forwarded-For` écrite par le proxy le plus extérieur (la `n`-ième en partant de la droite). |
| `HABITS_DB_PATH` | vide | Fichier SQLite des habitudes, **sur un volume persistant** (ex. `/data/habits.db`). Vide : surveillance éteinte, `/v1/habits` répond 503. |
| `APNS_PRIVATE_KEY`, `APNS_KEY_ID`, `APNS_TEAM_ID` | vide | Clé APNs (`.p8`), son identifiant et celui de l'équipe Apple. |
| `APNS_TOPIC` | `com.smarsys.swissbustracker` | Identifiant de l'app iOS. |
| `FCM_SERVICE_ACCOUNT_JSON` | vide | Compte de service Firebase (JSON). |
| `WATCH_OJP_PER_MINUTE`, `WATCH_OJP_PER_DAY` | `25`, `12000` | Part du quota OJP (50 par minute, 20 000 par jour) laissée à la surveillance. |

Les secrets (`APNS_PRIVATE_KEY`, `FCM_SERVICE_ACCOUNT_JSON`) s'écrivent tels quels ou en base64 (`base64 -i AuthKey_XXXX.p8`), jamais dans ce dépôt. Une clé absente ou invalide n'éteint que sa plateforme. Au démarrage, le journal indique `habit watch: on, ios=True android=True`, puis `habit watch: running in this process` dans un seul des processus (verrou `<HABITS_DB_PATH>.lock`). Mise en place pas à pas : [DEPLOYMENT.md](DEPLOYMENT.md#alertes-des-habitudes).

Journaux : l'adresse du client dans le journal d'accès d'uvicorn est tronquée (IPv4 /24, IPv6 /48). Le chemin et la requête (`q=`, `stop_ref=`) des GET restent journalisés ; `POST /v1/trips`, `POST /v1/stops/nearby` et `POST /v1/departures` ne laissent que leur chemin (le corps n'est jamais journalisé, ni par uvicorn ni par le relais). Les journaux du proxy Jelastic ne sont pas concernés.

Au premier appel de chaque processus, le journal indique `rate limit: first request has N X-Forwarded-For entries` : `N` doit valoir `RATE_LIMIT_PROXY_HOPS`. Sinon, corriger la variable. Trop basse : la clé devient l'adresse d'un de nos proxys, et **tous les clients partagent un seul compteur** (le service entier peut recevoir des 429). Trop haute : la clé devient une entrée écrite par le client, qui peut contourner la limite. Tant que la topologie n'est pas vérifiée, `RATE_LIMIT_PER_MINUTE=0` désactive la limite sans rien changer d'autre.

## Tests

```bash
pytest
```

## Déploiement

Le projet est prêt pour un déploiement sur Jelastic/Infomaniak ou tout hébergeur supportant Python. Lancez avec :

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Assurez-vous que la variable d'environnement `OJP_API_KEY` est configurée sur le serveur.

## Licence

MIT — Copyright (c) 2026 Cristobal
