# Cockpit H4 · observations retardées et début du pilote

Les travaux suivants ajoutent la disponibilité des lits après bionettoyage, comparent les sorties neuronales utilisées pour les décisions et étendent le rejeu à huit heures. [Résultats sur deux cohortes synthétiques et mode d’emploi](LATENT_BED_TURNOVER_REVIEW.md)

Le cockpit accepte une photographie datée de 10 h reçue à 10 h 07. Il conserve la photographie, estime l’évolution entre mesure et décision, puis calcule huit échéances futures, de 10 h 37 à 14 h 07. L’estimation de 10 h 07 et les événements supposés s’être produits entre les deux horloges conservent leur statut d’estimations.

## Préparer le graphe sur la machine locale

Depuis la racine, avec les dépendances CPU installées, exécuter une fois :

```bash
PYTHONPATH=src:. python -m scripts.evaluate_latent_world --prepare-cockpit
```

Cette commande entraîne le graphe sur le générateur synthétique du dépôt et écrit les poids, les bandes de calibration et les exemples synthétiques de rappel ainsi que les coefficients des prévisions d’affluence et de séjour dans deux fichiers locaux ignorés par Git. Elle est aussi exécutée avant les tests du moteur en intégration continue.

## Calcul et relecture

- Pour une émission en direct, envoyer le paquet à `POST /hybrid/latent/scenarios`. Le serveur fixe l’heure de réception. Des réceptions successives constituent des décisions distinctes. Pour réessayer la même transmission, fournir un `Idempotency-Key` stable, propre à l’établissement et à la révision. La réutilisation de la clé avec un contenu différent renvoie 409.
- Pour un rejeu, utiliser `POST /hybrid/latent/scenarios/replay`. L’heure de décision est celle du dossier et le graphe utilise son jeu de poids initial. La démonstration synthétique du cockpit utilise cette route.
- Le résultat donne l’heure de la dernière mesure, le temps de décision, le temps d’émission et les échéances. En direct, `issued_at` indique la disponibilité côté serveur. La consultation par un cadre peut intervenir plus tard. Dans le rejeu, `issued_at` est simulé et `recorded_at` permet de distinguer le calcul rétrospectif.
- L’archive locale conserve le paquet, la requête effective, la réponse émise et les poids du graphe et des têtes de prévision. `GET /hybrid/latent/scenarios/{forecast_id}` restitue la réponse d’origine après correction des données ou apprentissage ultérieur. Le cockpit ouvre la même émission via `#/latent/{forecast_id}`. Les calculs antérieurs à l’introduction de l’archive ne sont pas récupérables par cette route.

## Comparaison des actions

Les candidats partagent le même état estimé à la décision, les tirages prospectifs et les engagements hérités. Le plan `no_op` laisse évoluer ces engagements. Une proposition datée fixe `reference_at` et conserve l’horaire absolu de tous ses mouvements. Une proposition dont le début est déjà échu à réception figure dans `elapsed_candidate_ids`. Les propositions interactives sans référence explicite expriment leurs délais depuis la décision.

Le moteur peut évaluer un début immédiat et un début à la prochaine demi-heure pour les plans automatiques. Il simule chaque variante avec sa durée effective et vérifie les deux unités. Au moment de la mise à disposition, un plan dont le début est dépassé est exclu du classement opérationnel. Sa trajectoire reste consultable pour analyse s’il avait été évalué à la décision.

Pour chaque plan, `executable_at_issue` indique la faisabilité horaire. `available_to_recommend` exige aussi le respect des tolérances d’attente de toutes les unités. `selected_plan` identifie le plan applicable à l’émission. Quand `recommendation_status` vaut `review_required`, `review_plan_id` identifie une alternative plus favorable au total qui nécessite un arbitrage. Le plan applicable peut lui-même être une action. Après la fin de l’horizon, `elapsed_horizon` signale que toute recommandation a expiré. [Règle de classement et évaluation des décisions livrées](LATENT_ISSUED_PLANS.md)

## Ce qui a été mesuré

Le [benchmark apparié](LATENT_RECEPTION_BENCHMARK.json) compare l’état estimé à la réception avec la conservation de la dernière mesure. Les 144 origines synthétiques proviennent de 12 sites de quatre unités. Les intervalles à 95 % sont obtenus par rééchantillonnage des sites. À 30 minutes, l’attente s’améliore, tandis que l’occupation et la charge ont une erreur moyenne légèrement supérieure. À 120 minutes, les trois erreurs diminuent. La grille du générateur ne fournit aucune vérité terrain à sept minutes. Le contexte externe passé entre le relevé et la décision est supposé ordinaire en l’absence d’un bulletin historique. Au-delà de la couverture future d’un bulletin transmis en retard, les indices reviennent à leur valeur neutre.

Le score de rejeu sépare un premier franchissement entièrement passé, un franchissement dont l’intervalle chevauche l’émission, et un franchissement entièrement futur. Une prévision émise après le début de l’incident ne reçoit aucun crédit pour son anticipation. Une émission archivée en direct conserve son heure réelle de disponibilité dans ce score.

## Exécution du pilote

Suivre le [protocole pour le DIM et les cadres](LATENT_PILOT_READINESS.md). Le [reçu de qualification](LATENT_PILOT_READINESS_RESULTS.json) indique les gardes réellement exploitables, les exclusions et la provenance. Le prêt est un candidat simulé. L’appréciation de son effet réel nécessite de connaître son exécution et d’évaluer les résultats dans les deux unités. L’API et ses archives individuelles sont destinées au prototype local dans l’environnement du site.

Pour reproduire la comparaison synthétique depuis la racine avec les dépendances du projet installées :

```bash
PYTHONPATH=src:. python -m scripts.latent_reception_benchmark /tmp/latent-reception.json
```
