# HospitalOS · Quand prêter une infirmière entre deux unités ?

**Décision du 29 novembre 2026.** La règle expérimentale réduit la fréquence des aggravations chez le donneur et laisse davantage d’attente aux patients des deux unités réunies que la règle actuelle du cockpit. Le surcroît observé est de **2,80 minutes-patients par garde**, avec un intervalle à 95 % de **1,28 à 4,35**. La borne haute dépasse la marge de 2 fixée avant l’essai. **NO-GO pour remplacer la règle actuelle.** Un cadre de chaque unité peut maintenant examiner trois décisions concrètes et préciser le compromis acceptable avant un nouvel essai.

[Protocole fixé avant l’essai](H4_TWO_WARD_RULE_PROTOCOL.md) · [Résultats, cas et totaux par site](H4_TWO_WARD_RULE_RESULTS.json) · [Essai antérieur de l’architecture H-JEPA](H4_JEPA_LOAN_REVIEW.md)

## Ce que l’on demande au cockpit

Les affectations peuvent être maintenues, ou une unité peut prêter un équivalent temps plein infirmier à l’autre pendant deux heures, immédiatement ou dans trente minutes. Les deux règles utilisent le même moteur H4 de `main`, à la révision `36c1f6abde7d29a3294e212bc403d3606ee952cf`. Toutes les options partent du même état et honorent les prêts déjà engagés et le plancher expérimental de deux ETP.

La règle actuelle minimise l’attente totale prévue sur quatre heures. La candidate exige aussi une réduction de l’attente du receveur et plafonne à 20 % le risque prévu d’aggravation chez le donneur. Une aggravation désigne plus de 30 minutes-patients supplémentaires d’attente cumulée chez le donneur ou plus de 15 minutes supplémentaires au pic de soins infirmiers en attente, par rapport au maintien dans le même futur. Un franchissement des deux seuils compte une fois. Ces valeurs sont des hypothèses de recherche à discuter avec les cadres.

## Où vont les minutes d’attente ?

La moyenne couvre les **768 gardes**. Chaque variation est mesurée par rapport au maintien des affectations. Un nombre positif indique une attente plus longue. La fréquence d’aggravation porte sur les **2 212 futurs des 553 gardes où le prêt est faisable**, y compris lorsque la règle choisit le maintien.

| Règle | Prêts immédiats / différés | Maintiens | Receveur (min-patients) | Donneur (min-patients) | Ensemble (min-patients) | Aggravation donneur |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cockpit actuel | 116 / 136 | 516 | −14,99 | +8,83 | −6,15 | 11,48 % (254 futurs) |
| Protection des deux unités | 52 / 66 | 650 | −5,55 | +2,20 | −3,35 | 2,89 % (64 futurs) |
| Priorité au receveur avec plafond sur la charge de soins | 275 / 278 | 215 | −23,27 | +28,97 | +5,71 | 35,58 % (787 futurs) |
| Marge fixe d’effectif | 142 / 3 | 623 | −5,76 | +7,27 | +1,50 | 9,18 % (203 futurs) |
| Maintien systématique | 0 / 0 | 768 | 0 | 0 | 0 | 0 % par définition |

La candidate modifie 138 décisions sur 768. Elle évite **8,59 points de pourcentage** d’aggravations par rapport au cockpit actuel sur les gardes faisables (intervalle apparié à 95 % de 6,23 à 11,22 points). Le seuil d’attente du donneur est franchi dans 245 futurs avec la règle actuelle et 60 avec la candidate. Le seuil de soins est franchi dans 12 et 4 futurs respectivement. La réduction mesurée concerne surtout la file de patients.

## Verdict selon les critères fixés

| Critère du protocole | Mesure de la candidate | Résultat |
| --- | --- | --- |
| Réduire l’attente des deux unités face au maintien | 3,35 minutes-patients gagnées par garde, IC 95 % de 1,92 à 4,99 | Atteint |
| Limiter le surcroît d’attente face au cockpit actuel à 2 minutes-patients par garde, borne haute comprise | +2,80 minutes-patients, IC 95 % de +1,28 à +4,35 | Non atteint |
| Réduire la fréquence d’aggravation du donneur sur les gardes faisables | −8,59 points, IC 95 % de −11,22 à −6,23 | Atteint |
| Réduire l’attente du receveur face au maintien et respecter le plancher | 5,55 minutes-patients gagnées, IC 95 % de 3,66 à 7,69. Aucun franchissement supplémentaire du plancher | Atteint |

## Trois gardes pour la revue métier

Chaque fiche présente les observations, les engagements en cours et les projections connues au moment du choix. Présenter les fiches aux deux cadres avant de communiquer les choix ci-dessous. Recueillir séparément la décision de chacun, l’information qui lui manque et la raison qui le ferait refuser ou différer un prêt. Convenons ensuite avec eux d’un seuil d’aggravation pertinent et du surcroît d’attente acceptable pour le limiter. Toute nouvelle règle sera à tester sur d’autres gardes.

| Fiche | Site synthétique / garde¹ | Choix du cockpit actuel | Choix de la candidate | Ce qui fait hésiter |
| --- | --- | --- | --- | --- |
| A | 1608 / 7 | Prêter maintenant | Prêter dans 30 min | Le prêt immédiat économise environ 24 minutes-patients au total. Le risque prévu chez le donneur vaut 10 futurs sur 48, contre 7 si le prêt est différé. |
| B | 1603 / 9 | Prêter maintenant | Maintenir | Les deux files sont vides au départ. Le prêt immédiat économise près de 30 minutes-patients au receveur et en coûte près de 27 au donneur. |
| C | 1600 / 4 | Prêter dans 30 min | Maintenir | Le transfert différé économise moins d’une minute-patient au total. Dix futurs sur 48 franchissent un seuil chez le donneur. |

¹ Numéros de garde à partir de 1 dans les fiches, à partir de 0 dans le JSON. Les fiches illustrent trois désaccords. Pour chaque type, le premier cas sur un site distinct a été retenu dans l’ordre du test, en choisissant d’abord le désaccord sur l’horaire. Cette sélection complémentaire utilise les choix et les prévisions disponibles au point de garde. Les résultats du simulateur d’évaluation n’entrent pas dans ce choix. Les trois cas ne permettent pas d’estimer les préférences des équipes.

## Méthode et reproduction

La cohorte réservée au test comporte 64 nouveaux sites synthétiques et 12 gardes par site. Sur 768 gardes, 299 comportent un engagement hérité. Au total, 1 094 options de prêt sont faisables. Les décisions utilisent 48 prévisions appariées. Un simulateur d’évaluation distinct rejoue ensuite les options avec quatre futurs par garde et les mêmes aléas pour les plans d’un même futur. Les intervalles à 95 % rééchantillonnent 3 000 fois les 64 sites entiers en conservant ensemble les gardes, les règles et les répétitions. Ces résultats portent uniquement sur cette famille de gardes synthétiques. Un effet en établissement reste à mesurer.

Le protocole a été fixé au commit `c0e7746` et le calcul primaire au commit `5de4cff`. Le résultat d’une seconde exécution après ajout des cas illustratifs est identique pour tous les critères et totaux du calcul primaire. Les empreintes du modèle et des têtes de flux se trouvent dans le JSON.

```bash
export PYTHONPATH=src:.
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
python -m scripts.evaluate_latent_world --prepare-cockpit
python -m scripts.latent_two_ward_rule --workers 4 --output /tmp/h4-two-ward-rule.json
python -m pytest -q tests/hybrid/test_latent_two_ward_rule.py
```
