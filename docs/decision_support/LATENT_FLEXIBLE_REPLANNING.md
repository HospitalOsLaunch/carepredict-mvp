# MAIN-H4-16 · Interventions flexibles, reprise sur observations et recalibration

> **Version historique.** Les mesures et l’exemple ci-dessous concernent f21f0e8. Consulter le [rejeu corrigé du 5 décembre](SHIFT16_REVISION.md) pour les résultats de la version actuelle.

**HospitalOS · 4 décembre 2026 · Recherche synthétique hors ligne · G2 NO-GO**

Les trois mécanismes fonctionnent en rejeu. La politique complète échoue aux critères proposés à H4 et H8. Le catalogue élargi offre davantage de choix à quelques établissements. La resimulation change certaines décisions. La recalibration réduit fortement les interventions à H8 sans améliorer conjointement les deux prévisions de risque.

**Décision.** Conserver ces mécanismes en recherche. Aucune activation dans le cockpit ou dans l’API servie. G1 reste à figer. Aucun accès au jeu réservé, aucune donnée patient, aucun réentraînement neuronal et aucune dépense GPU.

## 1. Ce qui change réellement

| Capacité | Implémentation | Limite actuelle |
|---|---|---|
| Générer des interventions | 80 options au départ, maintien compris. Transport, bionettoyage et renfort de 0,5 ou 1 ETP pendant une ou trois heures. Réexamen toutes les 30 minutes. Deux prêts successifs possibles. | Le sens du transfert est celui de la proposition autorisée. Les priorités initiales et les engagements restent fixes. |
| Repartir des observations | Chaque nouvelle comparaison simule 16 trajectoires dans chacune des trois hypothèses depuis le dernier état reçu. Le moteur reconstruit aussi la mémoire des interactions entre unités. | Les stocks agrégés sont exacts dans le rejeu. Certaines identités, disponibilités et durées résiduelles sont estimées. |
| Réviser les risques | Une première correction filtre l’action examinée. Une seconde estime ce qui advient si la politique continue ensuite de réviser la garde. | Sans données de calibration suffisantes après une première intervention, le moteur conserve le plan en cours. |

Le [protocole principal](SHIFT16_PROTOCOL.md) distingue 16 établissements de calibration et 24 établissements d’évaluation ultérieurs. Les 40 identités sont distinctes. Les horloges de janvier 2027 sont fictives. Chaque site part du premier recensement admissible de trois unités avec une proposition de prêt réalisable. Six sites de calibration et sept sites de test ont déjà des engagements infirmiers.

L’évaluation principale croise six tirages par site, trois régimes, deux horizons et quatre stratégies. Elle produit **3 456 évaluations de politique et 41 472 échéances de décision**. Les mêmes aléas sont partagés entre stratégies concurrentes. L’unité de réplication reste l’établissement. Les tirages d’un même site partagent leur recensement initial.

## 2. Comparaison principale

Le tableau présente le plus faible des trois gains moyens par régime. Un gain positif indique une réduction de l’attente face au maintien initial, en patients·minutes par garde, abstentions comprises. On calcule d’abord les trois moyennes puis leur minimum. Le régime le moins favorable peut changer selon la stratégie.

| Stratégie | H4 | H8 |
|---|---:|---:|
| Référence par proximité, catalogue initial | 7,19 | 14,06 |
| Resimulation, catalogue initial | 7,19 | 14,06 |
| Resimulation, catalogue flexible | 4,48 | 14,69 |
| Catalogue flexible et recalibration | **1,46** | **0,00** |

| Différence sur ce minimum, intervalle descriptif à 95 % | H4 | H8 |
|---|---:|---:|
| Resimulation moins proximité | 0 [0 à +0,21] | 0 [0 à +2,50] |
| Catalogue flexible moins initial avec resimulation | −2,71 [−8,13 à 0] | +0,63 [−3,75 à +6,67] |
| Recalibration moins catalogue flexible brut | −3,02 [−8,02 à 0] | −14,69 [−29,06 à −0,42] |
| Politique complète moins référence par proximité | −5,73 [−14,38 à 0] | −14,06 [−28,13 à 0] |

Les intervalles proviennent de 10 000 rééchantillonnages appariés des sites. Ils sont exploratoires, sans ajustement pour comparaisons multiples. La référence reprend le principe de [MAIN-H4-15](LATENT_ROBUST_REPLANNING.md) avec huit voisins parmi seize, sur de nouveaux sites et avec un filtre marginal commun. Les valeurs absolues des deux rapports ne sont donc pas directement comparables.

À H8, la resimulation avec catalogue initial ajoute six interventions tardives sur 432 gardes simulées. Elle peut changer le choix sans améliorer le minimum des trois moyennes. Elle exploite aussi plus de mesures, davantage de trajectoires par comparaison et de nouveaux aléas que la méthode de proximité. Le contraste ne sépare pas ces effets.

### Le compromis à H8

Chaque régime représente 144 gardes simulées. Une intervention réussit si elle réduit strictement l’attente totale sans forte perte locale. Une forte perte signifie plus de 60 patients·minutes supplémentaires dans au moins une unité. Les taux de succès et de perte sont conditionnels à une intervention.

| Régime | Interventions flexibles brutes | Succès | Forte perte | Interventions après recalibration | Gain moyen après recalibration |
|---|---:|---:|---:|---:|---:|
| Stable | 27 | 59,3 % | 25,9 % | 1 | +0,63 |
| Neutre | 25 | 48,0 % | 28,0 % | 1 | 0 |
| Inversé | 26 | 57,7 % | 23,1 % | 1 | +1,25 |

Sans correction, les trois taux de forte perte dépassent le plafond de 20 %. Avec correction, le moteur intervient dans seulement **3 gardes sur 432**. Aucune forte perte n’y est observée. Trois cas ne suffisent pas à qualifier la sûreté. Deux de ces cas partagent le même site et le même tirage. À H4, le moteur corrigé intervient dans 36 gardes sur 432, sur deux sites, avec 25 à 41,7 % de succès selon le régime. L’objectif est de 65 % dans chaque régime.

## 3. Les probabilités deviennent-elles plus fiables ?

Le score de Brier est la moyenne de l’erreur quadratique entre une prévision de probabilité et l’événement binaire observé. Un score inférieur est préférable. Comparaison sur les **mêmes propositions avec correction disponible**, retenues ou refusées. Chaque occurrence compte, y compris les revues successives d’une même garde.

| Horizon | Propositions couvertes | Succès brut → corrigé | Forte perte brute → corrigée |
|---|---:|---:|---:|
| H4 | 3 204 / 3 456 | 0,12324 → 0,12929 | 0,04486 → 0,04504 |
| H8 | 6 887 / 6 897 | 0,13500 → 0,13562 | 0,06055 → 0,06038 |

La correction dégrade la prévision de succès aux deux horizons. À H8, elle améliore très légèrement le score de forte perte. Les valeurs comparées sont des enveloppes prudentes sur trois hypothèses. Leur score face aux réalisations mélangées évalue leur utilité prédictive dans ce panel. Il ne prouve pas qu’une borne de risque soit statistiquement garantie.

**Le taux global de couverture masque un manque de données après intervention.** Après une première décision active, aucune des 252 propositions à H4 ni des 10 à H8 ne bénéficie d’une correction. La calibration exige au moins six sites par régime et par strate. Après une première intervention, les données disponibles ne dépassent pas deux sites à H4 ou trois à H8. Aucun des quatre bras du test principal ne prend deux décisions actives successives.

### Pronostic de la suite de la garde

Cette seconde estimation prend comme référence la poursuite du plan juste avant la revue. Elle inclut la décision actuelle et les ajouts futurs de la politique. Elle est calculée après le choix et ne sert pas à le modifier. Les issues sont observables en simulation grâce aux branches appariées.

| Horizon, hors cas où la poursuite est imposée | Revues couvertes | Brier du succès brut → corrigé | Brier de la forte perte brut → corrigé |
|---|---:|---:|---:|
| H4 | 2 808 / 3 024 | 0,00479 → 0,00374 | 0,00130 → 0,00144 |
| H8 | 6 458 / 6 476 | 0,00243 → 0,00288 | 0 → 0,00014 |

Les petits scores reflètent surtout la rareté des changements. Lorsque la décision est de poursuivre et qu’aucun ajout futur n’est réalisable, l’écart est exactement nul. Le rapport interactif permet d’inclure ou d’exclure ces 868 cas déterministes. Le pronostic ultérieur reste indisponible si la strate manque de support, sauf dans ces cas déterministes.

## 4. Le catalogue contient-il de meilleurs compromis ?

Diagnostic rétrospectif sur les mêmes 24 sites, avec 32 autres tirages par régime (1000 à 1031). Chaque ligne compte les couples établissement–option immédiate, hors maintien. La sélection et la mesure utilisent ici les mêmes futurs. Il s’agit d’une estimation optimiste des possibilités du catalogue. Elle n’entre dans aucune décision.

| Horizon et menu | Options | Gain positif dans les trois régimes | Respectent aussi le plafond de perte | Respectent aussi le seuil de succès | Sites avec une option admissible |
|---|---:|---:|---:|---:|---:|
| H4 initial | 744 | 211 | 80 | 9 | 3 |
| H4 élargi | 1 896 | 578 | 224 | **22** | **3** |
| H8 initial | 744 | 220 | 41 | 0 | 0 |
| H8 élargi | 1 896 | 576 | 103 | **0** | **0** |

À H4, les 13 choix supplémentaires concernent les trois mêmes sites. À H8, parmi les options de gain positif respectant le plafond de perte dans tous les régimes, le meilleur taux minimal de succès atteint 59,4 % pour les deux catalogues. Le seuil de 65 % reste inchangé. Ce constat ne porte que sur les actions immédiates et les tirages examinés.

## 5. Peut-on apprendre une deuxième décision ?

Le [contrôle complémentaire](SHIFT16_SECOND.md) répond au manque de situations après une première intervention. À 10 h, chaque garde commence avec un prêt imposé de 0,5 ETP pendant une heure. Un des deux tirages par site comporte aussi une priorité de nettoyage. Nous réapprenons les corrections sur les 16 sites de calibration soumis à ce même départ, puis évaluons sur les 24 autres sites. Ces corrections sont séparées de la politique principale.

Toutes les 864 propositions à H4 et les 2 005 propositions à H8 du bras corrigé ont maintenant une correction disponible. À H4, aucune deuxième intervention n’est retenue. À H8, les résultats sont mesurés par rapport à la poursuite du premier plan imposé.

| H8, 48 gardes par régime | Ajouts bruts | Ajouts corrigés | Gain moyen brut → corrigé |
|---|---:|---:|---:|
| Stable | 1 | 1 | +2,81 → +1,88 |
| Neutre | 2 | 1 | +4,06 → +2,81 |
| Inversé | 1 | 0 | +0,31 → 0 |

Les deux ajouts retenus après correction réussissent dans les futurs correspondants. L’effectif est trop faible pour généraliser. Sur toutes les propositions à H8, les scores de Brier se dégradent pour le succès (0,14123 → 0,15011) et la forte perte (0,04861 → 0,05121). Ils se dégradent aussi à H4. Ce test vérifie que la deuxième décision peut être recalibrée et simulée lorsque les données existent. Il ne justifie pas l’application de ces corrections à une première action librement choisie.

## 6. Exemple reproductible à 12 h 30

Site fictif 16201, tirage 1, horizon H8. Ce cas est choisi après examen pour illustrer une révision. À 12 h, le renfort proposé est refusé avec un succès corrigé de 34,0 %. À 12 h 30, après réception des nouvelles mesures et resimulation, le moteur examine un transfert de 1 ETP de U1 vers U2 jusqu’à 15 h 30.

- Succès de cet ajout seul, brut puis corrigé, 75,0 % puis 68,2 %.
- Forte perte locale, brute puis corrigée, 0 % puis 3,6 %.
- Gain prévisionnel moyen minimal de 57,2 patients·minutes.
- Après sélection, pronostic corrigé incluant les révisions ultérieures, 72,8 % de succès et 2,1 % de forte perte.

Le même ajout est retenu en régime neutre et inversé pour ce tirage. Il ne change pas l’attente totale dans le premier futur et évite 180 patients·minutes dans le second. Le journal fourni reproduit ce dernier cas avec les seules observations reçues et les paramètres de calibration. Aucun résultat futur ne figure dans la requête.

## 7. Décision et prochaine expérience

**Conserver la resimulation et le catalogue flexible en recherche. Ne pas activer la politique recalibrée.** À H8, son minimum de gain baisse surtout parce qu’elle s’abstient presque toujours. Le bras brut déplace encore trop souvent la charge. Aucun des deux ne satisfait les critères complets.

Pour MAIN-H4-17, prioriser la qualification du risque après sélection. Constituer des gardes synthétiques qui couvrent systématiquement les états suivant plusieurs actions réalisables. Conserver une cohorte séparée où le moteur choisit librement. Comparer la probabilité prédictive d’un événement, l’incertitude sur le régime et la règle de prudence qui décide de l’abstention. Mesurer leur effet sur le gain, les pertes par unité et la couverture à seuils constants. L’écart entre les deux contrôles de cette étude motive cette proposition.

## 8. Méthode et limites de la reprise

L’horloge reste celle de la garde. Les horizons se terminent à 14 h ou 18 h. Un renfort retenu avant 14 h peut se poursuivre après le bilan H4. Chaque ajout est comparé à la poursuite des engagements sans ajout ultérieur. Le bilan terminal compare toutes les décisions au maintien initial. Cette distinction évite de créditer un renfort d’un bénéfice déjà acquis. Elle n’impose pas un second filtre cumulé à chaque revue.

Le journal fournit huit mesures par unité et par demi-heure achevée. Il contient la file, l’occupation, le retard de soins infirmiers, les arrivées, les admissions, les sorties, les lits bloqués et les lits prêts. Les vérifications portent sur la chronologie de réception, la conservation des patients et des lits et la faisabilité des prêts. Un intervalle manquant ou une suspension externe empêche un ajout. Une réception tardive peut rétablir le préfixe sans réécrire les choix antérieurs. Le panel principal suppose des remontées complètes. La suspension est fournie par le journal, sans appel automatique au détecteur de MAIN-H4-14.

Lorsqu’un ajout est envisageable, le moteur repart du dernier état mesuré, rejoue les entrées passées de la correction des admissions et tire de nouveaux futurs communs aux options à cette échéance. Il conserve les engagements déjà pris. Si aucun ajout n’est réalisable, il poursuit le plan. La politique de proximité conserve les trajectoires initiales pour comparer les branches et utilise quatre stocks pour retrouver les voisins.

Les réservations et cohortes survivantes sont reconstruites à partir des sorties agrégées. Le moteur impute d’abord les sorties aux réservations temporellement admissibles, puis au recensement sans réservation et enfin aux cohortes admises. Il conditionne les durées restantes sur l’ancienneté. Une réservation déjà réalisée peut encore consommer de la capacité simulée à titre conservatoire. Les débuts du nettoyage sont estimés à partir des files et des lits bloqués. Une tâche encore active au-delà de sa fin estimée reçoit au moins une minute résiduelle. Un registre observé des affectations et fins de service permettrait de remplacer ces approximations.

Les hypothèses de prévision conservent, annulent ou inversent toute la correction linéaire gelée de MAIN-H4-10. Dans les contrôles, seule l’influence retardée des unités voisines change. Les régimes sont fixes pendant chaque futur. Le test utilise la lecture physique sans état latent neuronal. Il n’établit aucune amélioration de l’encodeur GraphWorld.

Les deux recalibrations utilisent des régressions logistiques monotones régularisées par horizon, échéance, présence d’une décision antérieure et régime de contrôle. Le poids total est identique pour chaque site présent dans une strate. À l’application, le régime réel est inconnu. Le moteur retient le succès le plus faible et le risque de perte le plus élevé. Il ajuste le succès si nécessaire pour que la somme reste inférieure ou égale à un. Les seuils exploratoires sont un gain attendu strictement positif, un succès d’au moins 65 % et une forte perte d’au plus 20 %.

La première correction est apprise sur l’option nominée, y compris si elle est refusée. Elle peut changer son admissibilité. Le classement préalable reste fondé sur les prévisions brutes. La seconde prend comme point de départ la prévision brute de l’ajout retenu, ou zéro en cas de poursuite, puis apprend ce que les révisions ultérieures changent. Les décisions de calibration utilisent leurs propres ajustements pour produire les préfixes suivants. Seuls les établissements ultérieurs servent à juger les performances. Les paramètres sont figés pendant le test. Il s’agit d’une actualisation du risque à chaque décision, sans réentraînement sur les résultats futurs de la garde.

La simulation rend observables les conséquences des options refusées. Dans un établissement, ces contrefactuels ne sont généralement pas observables. Un apprentissage sur des gardes réelles demanderait une méthode d’évaluation adaptée au mécanisme de sélection, ainsi qu’une validation des données et des règles locales. Les patients·minutes mesurent l’attente et ne renseignent pas directement sur le bénéfice clinique.

## 9. Vérifications techniques

- 811 tests de la suite hybride réussis, dont 58 dédiés à MAIN-H4-16. Un avertissement de dépréciation du client Starlette. Ruff et typage strict vérifiés sur 235 fichiers.
- 20 400 trajectoires historiques de MAIN-H4-15 comparées après extraction du simulateur commun. Identité exacte sur le contrôle réalisé.
- La première calibration s’est arrêtée sur une difficulté numérique. Le contrôle du gradient projeté et un second solveur ont permis de terminer l’ajustement sur le même objectif. Les 288 ajustements principaux et les 120 ajustements complémentaires ont été vérifiés.
- Une seconde implémentation du calcul a vérifié les résultats des 3 456 évaluations, les 41 472 échéances, les cibles de 39 740 nominations et les comparaisons statistiques. Elle réutilise le simulateur physique et le générateur de menus. Elle a recalculé les scores sur un sous-ensemble incluant tous les choix acceptés.
- Une correction a rétabli 1 467 indicateurs de poursuite imposée dans les deux bras étroits. La première version examinait à tort les possibilités du catalogue élargi pour ce seul indicateur auxiliaire. La reprise dans une copie propre a reproduit tous les autres champs, les paramètres, les décisions et les agrégats. Les analyses complémentaires ont également été reproduites.
- Rapport interactif vérifié hors ligne à 390 et 1 240 pixels. Rejeu de l’exemple à partir du journal seul et des artefacts figés. Ces contrôles logiciels ne constituent pas une validation hospitalière indépendante.

## 10. Reproduire

Appliquer l’un des deux correctifs comme indiqué dans le README. Depuis la racine du dépôt, définir `run` comme chemin absolu de l’archive décompressée. Versions de référence Python 3.11.18, NumPy 2.4.6, SciPy 1.17.1, PyTorch 2.15.0 CPU et Pydantic 2.14.4. Les comparaisons binaires supposent une plateforme compatible. Utiliser un nouveau dossier pour chaque calcul.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
out=$(mktemp -d)
python -m scripts.shift16_experiment --stage train --models "$run/models" --output "$out/results"
python -m scripts.shift16_experiment --stage test --models "$run/models" --output "$out/results"
python -m scripts.shift16_feasibility --output "$out/feasibility.json"
python -m scripts.shift16_second --models "$run/models" --output "$out/second"
python -m scripts.shift16_report --input "$out/results" --feasibility "$out/feasibility.json" \
  --second "$out/second" --output "$out/viewer.html"
diff -qr "$run/results" "$out/results"
diff -qr "$run/second" "$out/second"
cmp "$run/feasibility.json" "$out/feasibility.json"
cmp "$run/viewer.html" "$out/viewer.html"
pytest -q tests/hybrid/test_shift16*.py
```

Pour rejouer directement la garde d’exemple sans recalculer le panel, utiliser les fichiers fournis. La commande vérifie les paramètres par rapport aux seules gardes de calibration. Elle ne lit aucun futur du site évalué. Tronquer la liste `reviews` à une échéance donnée permet de s’arrêter à cet instant.

```sh
python -m scripts.shift16_replay --models "$run/models" --maps "$run/results/maps.json" \
  --journal "$run/example/journal.json" > "$out/replay.json"
cmp "$out/replay.json" "$run/example/expected.json"
python -m scripts.shift16_example --models "$run/models" --maps "$run/results/maps.json" \
  --site 16201 --draw 1 --regime reversed --end 16 --output "$out/example"
diff -qr "$run/example" "$out/example"
```

Le fichier `example/control.json` contient les résultats rétrospectifs séparés des entrées. Le programme accepte uniquement les sites synthétiques de ce protocole. Il ne transmet aucune action.
