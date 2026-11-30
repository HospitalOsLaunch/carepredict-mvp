# Évaluation factuelle du risque à quatre heures

L’essai mesure la fiabilité des probabilités de tension que le cockpit émet avec les poids de la branche. Les identités du graphe, des coefficients de flux et de l’état de calibration sont scellées à l’émission. Le compteur de version local indique combien de mises à jour du graphe l’établissement a enregistrées. Un retour de bionettoyage peut modifier la calibration seule.

## Protocole

- Deux configurations de la même révision reçoivent les mêmes gardes. Le témoin conserve son état initial. La configuration adaptative reçoit les suivis arrivés avant chaque nouvelle décision par la route normale du cockpit.
- La cohorte de développement comprend les sites synthétiques 6100 à 6115 et leurs huit gardes consécutives de deux unités. Chaque décision porte sur huit demi-heures, avec 64 tirages prévisionnels. L’API reçoit le relevé à l’origine et livre la prévision une seconde plus tard. Les deux émissions sont relues depuis leurs archives avant la génération des observations.
- Le protocole fixe l’exposition indépendamment du classement des plans. Les troisième et sixième gardes donnent priorité au bionettoyage en U0 entre les minutes 30 et 150. Les six autres conservent les engagements existants. Un simulateur d’évaluation distinct fournit la même réalisation physique aux deux configurations avec la graine `14000000 + 8 × site + indice de garde`. Chaque observation devient disponible deux minutes après sa mesure.
- Le score principal utilise des fenêtres disjointes choisies avant lecture des résultats. Le mode `--strict-live` requiert une émission live, son `forecast_id`, son `bundle_id` et son `executed_plan_id`. Les suivis non identifiables sont dénombrés séparément. Un identifiant d’archive inconnu ou une empreinte contradictoire invalide l’entrée. Une réémission plus tardive disposant d’un suivi ne remplace pas rétroactivement une émission préselectionnée.
- Le scoreur conserve pour chaque archive et chaque unité le nombre d’échéances futures, la probabilité moyenne annoncée, la fréquence observée et le score de Brier pour la file, les lits occupés et la charge infirmière. La comparaison appariée rééchantillonne les établissements entiers 3 000 fois. Une différence de Brier négative favorise la configuration adaptative. Les mesures portent sur les niveaux futurs qui franchissent chaque seuil. L’instant du premier incident est un autre événement.
- Les fichiers d’entrée de chaque configuration, le registre des comparaisons et leurs empreintes permettent de reproduire les scores. Les archives historiques conservent leurs résultats. Celles qui précèdent l’empreinte de calibration restent consultables en mode historique. Une qualification statistique du modèle complet et une décision G2 demandent un protocole de validation distinct.

## Reproduction

Depuis la racine du dépôt, avec les poids synthétiques du cockpit préparés, choisir un nouveau répertoire de sortie.

```sh
PYTHONPATH=src:. python -m scripts.evaluate_latent_live_risk /tmp/hospitalos-live-risk
PYTHONPATH=src:. python -m scripts.replay_latent_shifts score \
  /tmp/hospitalos-live-risk/adaptive-archives.jsonl \
  /tmp/hospitalos-live-risk/adaptive-outcomes.jsonl \
  /tmp/hospitalos-live-risk/adaptive-score.json --strict-live
```

Le fichier `ledger.jsonl` relie les deux versions émises, l’action et les résultats par unité. `summary.json` contient la comparaison appariée et les empreintes des fichiers produits.
