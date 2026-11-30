# Évaluation factuelle du risque à quatre heures

L’essai mesure la fiabilité des probabilités de tension que le cockpit émet avec les poids de la branche. Les identités du graphe, des coefficients de flux et de l’état de calibration sont scellées à l’émission. Le compteur de version local indique combien de mises à jour du graphe l’établissement a enregistrées. Un retour de bionettoyage peut modifier la calibration seule.

## Protocole

- Deux configurations de la même révision reçoivent les mêmes gardes. Le témoin conserve son état initial. La configuration adaptative reçoit les suivis arrivés avant chaque nouvelle décision par la route normale du cockpit.
- La cohorte de développement comprend les sites synthétiques 6100 à 6115 et leurs huit gardes consécutives de deux unités. Chaque décision porte sur huit demi-heures, avec 64 tirages prévisionnels. L’API reçoit le relevé à l’origine et livre la prévision une seconde plus tard. Les deux émissions sont relues depuis leurs archives avant la génération des observations.
- Le protocole fixe l’exposition indépendamment du classement des plans. Les troisième et sixième gardes donnent priorité au bionettoyage en U0 entre les minutes 30 et 150. Les six autres conservent les engagements existants. Un simulateur d’évaluation distinct fournit la même réalisation physique aux deux configurations avec la graine `14000000 + 8 × site + indice de garde`. Chaque observation devient disponible deux minutes après sa mesure.
- Le score principal utilise des fenêtres disjointes choisies avant lecture des résultats. Le mode `--strict-live` requiert une émission live, son `forecast_id`, son `bundle_id` et son `executed_plan_id`. Les suivis non identifiables sont dénombrés séparément. Un identifiant d’archive inconnu ou une empreinte contradictoire invalide l’entrée. Une réémission plus tardive disposant d’un suivi ne remplace pas rétroactivement une émission présélectionnée.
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

## Résultat sur les 16 sites synthétiques de développement

Révision évaluée `c18954f0333b306a4683f54056063f4582101feb`. Les deux configurations ont chacune émis 128 prévisions H4. Les 256 émissions ont un suivi rattaché à leur archive, au plan et aux composants effectivement utilisés. Les 96 maintiens et 32 priorités de bionettoyage sont identiques dans chaque configuration. Les résultats couvrent 2 048 mesures unité × demi-heure par configuration et par cible.

| Franchissement du seuil | Brier gelé | Brier adaptatif | Écart adaptatif moins gelé | IC 95 % de l’écart, par site |
|---|---:|---:|---:|---|
| File d’attente | 0,073018 | 0,072973 | −0,000044 | [−0,0001265 ; 0,0000000] |
| Occupation | 0,133521 | 0,133452 | −0,000068 | [−0,0001651 ; +0,0000157] |
| Charge infirmière | 0,038666 | 0,038631 | −0,000035 | [−0,0001828 ; +0,0001007] |

Les trois intervalles incluent zéro. Ce test de développement ne montre donc pas de gain statistique de l’adaptation sur ces probabilités. La configuration adaptative a utilisé 113 combinaisons distinctes de composants. La version du graphe servie allait de 0 à 5 sur chaque site.

| Occupation, configuration adaptative | Probabilité moyenne annoncée | Fréquence observée | Nombre de mesures |
|---|---:|---:|---:|
| U0 | 16,26 % | 23,24 % | 1 024 |
| U1 | 16,94 % | 27,93 % | 1 024 |

Les deux configurations sous-estiment les épisodes de forte occupation dans ces gardes synthétiques. Cet écart concerne les seuils d’occupation. Il ne mesure pas un effet causal du bionettoyage ou de l’adaptation. Les conclusions portent sur le scénario H4 et la politique d’exposition définis ci-dessus. Les horizons H4/H8 superposés, la décision optimale et les résultats hospitaliers nécessitent des évaluations distinctes.

Deux exécutions indépendantes de la commande ont reproduit octet pour octet les quatre fichiers d’entrée du scoreur, le registre et la synthèse. Les données scellées pour refaire le calcul sont dans [evidence.zip](LATENT_LIVE_RISK_RESULTS/evidence.zip). Les empreintes et la précision complète sont dans [summary.json](LATENT_LIVE_RISK_RESULTS/summary.json).

Pour recalculer les scores directement à partir des archives publiées, extraire le ZIP puis utiliser la commande de score ci-dessus avec le répertoire extrait.

## Réception des suivis H4 et H8

Le journal distingue les mesures reçues, les demi-heures effectivement apprises par le graphe et celles utilisées pour calibrer chaque canal de prévision. Un suivi H8 peut fournir au graphe ses quatre premières heures lorsqu’un bionettoyage ou une offre de sortie commence après H4. Une trajectoire H8 intégralement admissible fournit deux lots H4 dans leur ordre physique. Le compteur local augmente à chaque lot appris. Les renvois du même suivi restent idempotents.

Pour une même origine et un même canal, la calibration utilise une seule série de résidus par échéance. La série appariée la plus longue disponible à la décision fait référence. La lecture conserve les anciens suivis dont seule l’extension H4–H8 a été enregistrée. Les tests comparent les deux ordres de réception au moyen de l’empreinte de l’ensemble émis, des risques et des intervalles de la prévision suivante.

Deux services du même hôpital peuvent transmettre au même instant si leurs ensembles d’unités sont disjoints. Un chevauchement partiel est signalé avant l’apprentissage pour éviter de compter deux fois les mesures communes. Les anciennes bases sont reconnues à partir des identifiants d’unité inscrits dans leurs reçus.

La comparaison suivante évalue la promotion avec retour arrière et le réajustement des coefficients sur 16 établissements synthétiques supplémentaires. [Résultats des quatre configurations H4](LATENT_H4_JOINT_RESULTS.md)
