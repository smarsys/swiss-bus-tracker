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

### Erreurs

| Code | Corps | Sens |
|---|---|---|
| 422 | `{"detail": …}` | Paramètre invalide (longueur, caractère de contrôle). Sur `/v1/trips`, chaque erreur ne donne que `loc`, `type` et `msg` : jamais la valeur reçue. |
| 422 | `{"detail": "same_stop"}`, `"unknown_stop"`, `"date_out_of_range"` | `/v1/trips` : origine = destination, arrêt inconnu d'OJP, date hors de l'horaire. |
| 429 | `{"detail": "rate_limited"}` + en-tête `Retry-After` (s) | Trop de requêtes pour ce client. |
| 502 | `{"detail": "upstream_unavailable"}` | OJP injoignable, en erreur ou réponse illisible. |

## Exploitation

| Variable | Défaut | Rôle |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Niveau des journaux. Le XML OJP n'est plus jamais journalisé. |
| `ENABLE_DEBUG_ENDPOINTS` | vide | `1` réactive `/api/debug/now` (hors production uniquement). |
| `RATE_LIMIT_PER_MINUTE` | `120` | Requêtes par minute et par client sur `/api/*` et `/v1/*`, **par processus** (2 workers ⇒ jusqu'au double). `0` désactive. |
| `RATE_LIMIT_PROXY_HOPS` | `1` | Nombre de proxys de confiance devant l'app. Le client est identifié par l'entrée de `X-Forwarded-For` écrite par le proxy le plus extérieur (la `n`-ième en partant de la droite). |

Journaux : l'adresse du client dans le journal d'accès d'uvicorn est tronquée (IPv4 /24, IPv6 /48). Le chemin et la requête (`q=`, `stop_ref=`) restent journalisés ; `POST /v1/trips` ne laisse que son chemin (le corps n'est jamais journalisé, ni par uvicorn ni par le relais). Les journaux du proxy Jelastic ne sont pas concernés.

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
