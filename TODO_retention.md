# TODO — Politique de rétention du cache (purge) + mesure de son coût

> ⚠️ **ENCORE À DISCUTER / ANALYSER — rien n'est décidé ni implémenté.**
> Analyse de conception à reprendre. Points flous signalés : le fonctionnement de l'index
> (création, maintenance, coûts en lecture/écriture S3). Le format du cache peut être retravaillé :
> pas encore en prod, un breaking change est acceptable.

## Besoin (décisions déjà prises)

- La rétention est **indépendante** pour les documents et pour les images. Exemple de policy :
  - purger tout traitement (content.md…) sans requête depuis **30 j** ;
  - purger toute image sans requête depuis **60 j**.
  - Exemple : image vue il y a 30 j, son seul doc il y a 35 j → le doc et son md sont purgés, l'image reste.
  - Une requête doc compte comme une requête de ses images (leur compteur repart).
- **Une image référencée par un traitement encore en cache n'est jamais supprimée**, quelle que soit la policy.
- `failed_requests/` est purgé **par âge**.
- Déclenchement :
  - **in-app obligatoire** (un seul run même avec plusieurs instances) ;
  - plus une **CLI** et une **route admin** ;
  - **dry-run** partout.
- **Mesurer le coût des purges**, pour comparer avec « pas de purge » :
  - le gain : N traitements purgés, X Go libérés ;
  - le coût : les re-traitements de documents purgés puis redemandés, en Σ temps backend (CPU/GPU) et en Σ latence client.

## Principe clé : « on stocke des dates d'accès, jamais des échéances »

- On garde `last_access` par traitement et par image. La policy (`now - last_access > N jours`) ne s'applique qu'au moment de la purge.
- Changer la policy ne demande donc aucun recalcul.
- Le « timer `max(policy_doc, timer)` » devient simplement : un hit doc met à jour l'accès de ses images.

## Pourquoi un index, et pourquoi pas dans Redis

- **Sans index** : il faut lister tout `documents/`, images comprises (≈ 25 clés par doc), et faire un GET de chaque `_metadata.json`. C'est O(taille totale du cache) à chaque run.
- **Index dans Redis** (ZSET `last_hit`) : non retenu, pour trois raisons.
  - AGENTS.md réserve Redis aux locks.
  - Redis n'est pas persistant : il faudrait de toute façon savoir le reconstruire depuis S3, donc deux chemins de code.
  - Aucun gain sur le chemin chaud : l'accès est enregistré en tâche de fond après la réponse, et seule la purge lit l'index, tous les N jours.
- **Un fichier manifeste unique dans S3** : non retenu. Il deviendrait un objet chaud, réécrit en entier à chaque hit, sous un lock global qui sérialiserait toutes les instances.
- **Retenu : l'index, ce sont des clés S3 dédiées**, une par élément suivi. Il reste stateless et compatible multi-instance. L'index n'est qu'un **indice pour trouver les candidats**.
  - Avant toute suppression, on revérifie l'objet sous le lock Redis du traitement.
  - Un index faux peut donc retarder une purge, mais ne peut jamais faire supprimer à tort.

## Format de cache proposé (breaking change)

```
documents/{hash}/
  source.{ext}
  _aliases.json
  p/{sig_enc}/                      # sig_enc = quote(signature, safe="") → un seul segment
    content.md  metadata.json  _images_names.txt
    images/...                      # seulement pour les backends non content-addressed
  img/{backend}/{name}              # images partagées (content-addressed : foil, docling)
access/                             # ← L'INDEX
  docs/{hash}/{sig_enc}.json        # ex-_metadata.json : version, created_at, hit_count,
                                    #   last_filename_used, images_root, upstream_ms, stored_bytes
  img/{hash}/{backend}/{name}       # objet vide
_retention/
  state.json                        # last_run_at
  runs/{ts}.json                    # rapport de chaque run (dry ou réel)
  tombstones/{hash}/{sig_enc}.json  # traitement purgé : purged_at, last_hit, stored_bytes, upstream_ms
  regrets/{YYYY-MM}/{ts}_{hash12}.json   # re-traitement d'un traitement purgé
```

Ce que corrige le nouveau format :
- **Le piège des signatures foil disparaît.**
  - Aujourd'hui, `cache_key()` vaut `"foil"` ou `"foil/k=v,…"`, et les images partagées sont dans `documents/{hash}/foil/`.
  - Le dossier d'un traitement contient donc les images partagées et les autres signatures. Une suppression par préfixe effacerait tout le document.
  - Avec `p/{sig_enc}/` (signature encodée en un seul segment) et `img/{backend}/`, supprimer le préfixe d'un traitement devient sûr.
- **La date de dernier accès est la `LastModified` de l'objet d'index.**
  - Un `ListObjectsV2` renvoie `Key + Size + LastModified` par lots de 1000 clés, sans GET.
  - Lister `access/docs/` donne donc tous les traitements et leur dernier accès en un seul parcours.

## Comment l'index est créé et maintenu (option A, recommandée)

**Création** : au premier traitement, `update_s3_processed` écrit `content.md` en dernier.
Ensuite, la tâche de fond écrit `access/docs/...json`, et chaque image reçoit son marqueur
`access/img/...`. Il n'y a pas de migration : on vide le cache dev, puisque le changement est cassant.

**Maintenance (chemin chaud)** :

| Événement | Opérations S3 en plus par rapport à aujourd'hui |
|---|---|
| Hit doc, déjà vu aujourd'hui | **0** : `access/docs/*.json` est réécrit, mais il remplace l'écriture actuelle de `_metadata.json` (GET + PUT existants) |
| Premier hit doc du jour | + K PUT vides (un par image du traitement, en parallèle, en tâche de fond). La liste des noms est dans le JSON d'accès, donc pas de GET en plus. |
| Cache miss | + 1 HEAD (y a-t-il un tombstone ?) ; à l'écriture, + K PUT vides pour les images |
| Re-traitement d'un doc purgé | + 1 PUT (regret) + 1 DELETE (tombstone) |
| `POST /images` (M noms trouvés) | + M PUT vides, au plus une fois par jour et par image, en fire-and-forget |

**Lecture pendant la purge** (un run, ici quotidien) :
- `ceil(N_traitements / 1000)` + `ceil(N_images / 1000)` LIST, filtrés sur `LastModified < now - N jours`.
- Pour chaque traitement supprimé : 1 HEAD (revérification sous lock), 1 LIST du préfixe, 1 DeleteObjects, 1 PUT du tombstone, 1 DELETE de l'index.
- Pour chaque lot d'images supprimées : 1 DeleteObjects (jusqu'à 1000 clés).

**Ordre de grandeur** pour 100k traitements avec 20 images en moyenne (2M marqueurs images) :
- environ 2 100 LIST par run, soit quelques minutes en tâche de fond sur Garage local ;
- 0 coût en plus sur un hit répété dans la journée.

**Inconvénient** : ce coût de lecture est O(nombre total d'objets d'index), et non O(candidats).
Les marqueurs d'images doublent aussi le nombre d'objets S3.

### Alternatives à discuter

- **Option A' : accès images par dossier** (`access/img/{hash}/{backend}`, un seul objet), au lieu d'un objet par image.
  - Environ 20 fois moins d'objets et de LIST.
  - Mais les images propres à une signature purgée restent tant que le dossier est accédé : une fuite bornée.
- **Option B : marqueurs rangés par date** (`idx/{YYYY-MM-DD}/{hash}/{sig}`). Le listing s'arrête à la date limite, donc la purge est en O(candidats).
  - Mais chaque changement de jour d'accès coûte 1 PUT + 1 DELETE (on déplace le marqueur).
  - Il faut aussi « recaser » les marqueurs périmés.
  - Plus complexe. À envisager seulement au-delà d'environ 10M objets. L'index est interne, donc passer de A à B n'est pas cassant pour les clients.

## Concurrence et pièges

- **Aucun lock global.** La purge prend le lock existant `lock:processing:{hash}:{sig}` en non bloquant : si le lock est occupé, le traitement est en usage, on le saute. Un lock de job `lock:retention:run` garantit un seul run à la fois.
- **Course entre une image partagée et une écriture concurrente.**
  - Scénario : la GC calcule les références, puis un nouveau traitement voit l'image existante (`skip_existing`) et ne la réécrit pas, puis la GC la supprime. Le nouveau traitement est cassé.
  - Il faut un lock court `lock:images:{hash}:{backend}`, pris par l'écriture des images et du names file, et par la GC.
  - Ordre des locks fixé : source → processing → images.
- **Ordre de suppression** : `content.md` d'abord (c'est lui qui fait le hit), l'objet d'index en dernier.
  - Un crash donne au pire un cache miss plus des restes.
  - Le run suivant reprend le travail : la purge est idempotente.
- **`_metadata` orphelin** : si un hit est servi, puis la purge passe, puis la tâche de fond s'exécute, celle-ci recrée l'objet d'accès sans `content.md`.
  - Correction : ne créer l'objet d'accès que si `content.md` existe (1 HEAD, seulement à la création).
  - Le hit perdu dans cette fenêtre de quelques ms est accepté : il coûte au pire un re-traitement.
- **Redis qui redémarre pendant une purge** : les locks sont perdus, mais c'est déjà le cas aujourd'hui pour les traitements. La revérification sous lock et l'ordre « content.md d'abord » limitent le pire cas à un re-traitement.
- **Lifecycle rules S3** : elles expirent selon la date de création, pas selon l'accès. Elles conviennent donc pour `failed_requests/` au mieux. On reste dans MarkGate pour ne pas dépendre du backend S3.

## Algorithme d'un run

Le run tourne sous `lock:retention:run`, avec une concurrence bornée. Il est idempotent : chaque candidat est traité seul, et une erreur est loguée puis on passe au suivant.

1. **Documents** : on liste `access/docs/`, on filtre par `LastModified`.
   - Pour chaque candidat : try-lock, puis HEAD pour revérifier.
   - Ensuite, dans l'ordre : `content.md`, le reste du préfixe `p/{sig_enc}/`, le tombstone, et en dernier l'objet d'accès.
2. **Source et alias** : pour un hash qui n'a plus aucun traitement.
   - On relâche les locks processing, puis on prend le lock source en try-lock.
   - On revérifie par LIST, puis on supprime.
3. **Images** : on liste `access/img/`, on filtre par `LastModified`.
   - Sous le lock images, on supprime celles qui sont **non référencées** par un `_images_names.txt` encore présent pour ce hash.
4. **`failed_requests/`** : les clés sont déjà préfixées par un horodatage. Un listing trié jusqu'à la date limite suffit, puis suppression en lots.
5. **Tombstones** de plus de `retention_tombstone_days` (365 j) : supprimés.
6. **Rapport** : écriture de `runs/{ts}.json` (compteurs, octets libérés par catégorie, éléments occupés sautés, erreurs, dry_run), puis de `state.json`.

Garde-fous :
- `retention_enabled=false` par défaut ;
- `dry_run` : seul le rapport est écrit, rien d'autre ;
- `retention_max_deletions_per_run` : un coupe-circuit contre une horloge ou une config erronée.

## Mesure du coût et du gain

- **Le tombstone** d'un traitement purgé garde :
  - `stored_bytes` et `upstream_ms` d'origine ;
  - la date du dernier hit avant la purge.
- **Un cache miss sur une clé avec tombstone** (et sans `force_reprocess`) enregistre un **regret** :
  - `upstream_ms` (occupation du backend) ;
  - `wall_ms` (latence client, attente du lock comprise) ;
  - l'écart entre le dernier hit et la nouvelle demande.
- **`POST /images` avec des noms purgés** enregistre un regret de type images.
- **Les stats** agrègent `runs/` et `regrets/` :
  - Go libérés, face à Σ backend et Σ latence ;
  - les percentiles de l'écart, qui indiquent directement quel nombre de jours aurait évité X % des re-traitements.
- **Limite** : les autres clients qui attendaient sur le lock pendant un re-traitement ne sont comptés qu'en approximation (`count_waiters()`).

## Déclenchement

- **In-app** : une tâche démarrée dans `lifespan`, avec un tick horaire.
  - Si `state.last_run_at + run_every_days` est dépassé, elle tente le lock de job.
  - Elle relit `state.json` sous le lock (double vérification, pour le multi-instance), puis lance le run.
- **CLI** : `python -m retention run [--dry-run] | stats [--since] | fsck`. Elle réutilise `storage.lifespan` pour les clients.
- **Admin** : protégé par `CLIENT_API_KEY_ADMIN`, refus par défaut si la clé n'est pas définie, sur le modèle de `verify_api_key_images`.
  - `POST /admin/retention/run?dry_run=` : répond 202 avec un `run_id`, ou 409 si un run est déjà en cours ;
  - `GET /admin/retention/runs/{id}` ;
  - `GET /admin/retention/stats`.

## Réglages envisagés

- `retention_enabled`, `retention_dry_run` ;
- `retention_doc_days=30`, `retention_image_days=60`, `retention_failed_days=30`, `retention_tombstone_days=365` ;
- `retention_run_every_days=1`, `retention_check_interval_s=3600` ;
- `retention_max_deletions_per_run`, `retention_concurrency` ;
- `client_api_key_admin`.

## Code impacté (indicatif)

- **Nouveau** : package `src/markgate/retention/` (models, index/tracking, purge, stats, scheduler, `__main__`) et `admin_routes.py`.
- **`services.py`** : `build_s3_keys`/`images_root` (nouveau format), `update_s3_processed` (lock images, marqueurs), `background_update_s3` (objet d'accès), `_resolve_document` (tombstone et regret).
- **`storage.py`** : `s3_list` (paginator), `s3_head`, `s3_delete_keys` (DeleteObjects par lots de 1000, à vérifier sur Garage).
- **`locking.py`** : `try_lock` non bloquant, qui réutilise `_keep_alive`.
- **Autres** : `api.py` (`POST /images`), `schemas.py`, `settings.py` et les deux `server_config.toml`, README, `tests/conftest.py` (FakeS3 : list, delete_objects, LastModified).

## Questions ouvertes

1. Option A (simple, un LIST complet de l'index par run), A' (images par dossier) ou B (marqueurs par date) ? Quel volume viser à 1–2 ans ?
2. Images : un accès par image (précis, ×2 objets) ou un accès par dossier (léger, fuite bornée) ?
3. Faut-il une rétention différente par backend ou par version (VLM coûteux gardé plus longtemps) ? Hors périmètre v1 ?
4. Le `fsck` (reconstruction de l'index par scan complet) est-il utile en v1, sachant qu'il n'y a pas de migration à faire ?
5. Faut-il des tests e2e sur `docker/compose.dev.yaml` (Garage + Valkey), en antidatant via un `now` injectable ?

## Vérification (le moment venu)

- `ruff`, `ty` et `pytest` doivent passer.
- Tests unitaires avec FakeS3 et `now` injecté :
  - ton scénario 30/60 j ;
  - une image référencée n'est jamais supprimée ;
  - signature `"foil"` contre `"foil/…"` ;
  - lock occupé : le candidat est sauté ;
  - le dry-run n'écrit que le rapport ;
  - le coupe-circuit fonctionne ;
  - tombstone puis miss : un regret est enregistré ;
  - deux schedulers en parallèle : un seul run.
