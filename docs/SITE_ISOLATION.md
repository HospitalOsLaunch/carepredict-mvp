# Isolation des établissements dans le cockpit

## Périmètre

Le mode par établissement est explicite. Chaque établissement utilise sa propre instance
FastAPI, sa propre origine web (hôte ou port distinct) et un répertoire dédié. Le serveur
prend l’identifiant dans la politique du LiveStore. Aucun sélecteur côté navigateur ne change
l’établissement du serveur. Une origine web distincte sépare aussi les préférences et les
archives locales du navigateur. Ne jamais réaffecter une origine existante à un autre site.

| Données | Stockage par établissement |
|---|---|
| Décisions, révisions, annulations | decisions.sqlite |
| Épisodes et observations | observations.sqlite |
| Prévisions, résultats, mises à jour du modèle | world.sqlite |
| Exercices Computer Use et mémoire | exercise-ledger.sqlite |
| Simulations de l’atelier | exercise-world.sqlite |

Le répertoire est nommé par le SHA-256 de l’identifiant exact. Ce nom sert à obtenir un chemin
stable. Le modèle synthétique initial reste commun en lecture. Les corrections apprises restent
locales. Une requête contenant un hospital_id différent, même dans une observation imbriquée,
est refusée avant traitement. Une erreur de site ne doit jamais être corrigée en renommant
artificiellement les données d’entrée.

## Reproduire avec deux unités fictives

Depuis la racine, préparer les poids avec
`PYTHONPATH=src:. python -m scripts.evaluate_latent_world --prepare-cockpit` et installer les
dépendances web avec `npm ci --prefix web`. Choisir un répertoire de test neuf commun aux
deux instances. Lancer les quatre commandes dans des terminaux distincts.

```sh
PYTHONPATH=src:. python web/dev/serve_demo_api.py --synthetic-site-demo --site demo-a --site-root /tmp/hospitalos-test --port 8001
PYTHONPATH=src:. python web/dev/serve_demo_api.py --synthetic-site-demo --site demo-b --site-root /tmp/hospitalos-test --port 8002
(cd web && HOSPITALOS_SITE_PORT=8001 npm run dev -- --port 5173 --strictPort)
(cd web && HOSPITALOS_SITE_PORT=8002 npm run dev -- --port 5174 --strictPort)
```

Avec Playwright et Chromium, lancer `python web/dev/check_site_isolation.py`.
Le test utilise un même navigateur, le même identifiant patient et deux journaux initialement
vides. Il valide la proposition dans A puis recharge les deux journaux. B doit rester en attente.
La variable CHROMIUM_PATH permet de sélectionner le navigateur.

Pour intégrer une autre source, construire le LiveStore du site et appeler
`create_app(live=store, site_root=directory)` dans services/api/hybrid_app.py.
Le mode exige un [compte du site](SITE_ACCESS.md) et des chemins dérivés du site. L’import par dossier partagé est désactivé.
Les instances historiques sans site_root conservent leur comportement. Le lancement par
défaut sans LiveStore et la release Nantes actuelle ne sélectionnent pas ce mode.

## Atelier Computer Use

Lancer un atelier synthétique et un worker par site, chacun avec les mêmes valeurs
HOSPITALOS_SITE_ROOT et HOSPITALOS_SITE_ID. Utiliser
`services.api.hybrid_app:create_computer_use_app` avec l’option uvicorn --factory.
Donner au worker l’origine locale de cet atelier via HOSPITALOS_CU_BASE_URL.
Il vérifie le rattachement avant de traiter un épisode. Les identifiants internes des
exercices restent fictifs. Ne pas partager le port, le répertoire ou le profil de l’atelier
avec un autre établissement. Le moteur de planification à 24 h reste indépendant.
Le proxy de développement dédié ne relaie pas les requêtes vers un moteur 24 h commun.

## Ancienne API de recommandations

Les nouvelles références rec_ incluent dans leur calcul l’établissement, l’instant UTC de
prévision, le service, le levier, le pic et l’horizon. Une origine doit préciser son fuseau.
Une collision sur une autre identité annule la transaction PostgreSQL. Les anciennes références
restent inchangées. Les anciens statuts ne sont pas recopiés automatiquement. Avant bascule,
rapprocher manuellement les décisions en cours et conserver une copie des historiques.
Une ancienne attribution écrasée ne peut pas être reconstituée sans trace indépendante.

Le test PostgreSQL exige une base jetable initialisée avec infrastructure/timescaledb/init/04_actions.sql.
Définir HOSPITALOS_TEST_POSTGRES puis exécuter
`PYTHONPATH=src:. pytest -m integration services/api/recommend/tests/test_site_postgres.py`.

## Limites avant pilote

Cette isolation porte sur les écritures et les espaces de données du prototype. Les comptes locaux sont propres à chaque site. Prévoir une intégration au fournisseur d’identité hospitalier, des volumes et des
comptes de service dédiés, une politique de sauvegarde et des essais de restauration.
L’ancienne API conserve des routes par identifiant seul et doit rester séparée par établissement.
Aucun transfert automatique des bases historiques, aucune qualification sur données réelles.
