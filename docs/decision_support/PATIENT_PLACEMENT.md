# Du lit disponible au patient installé

Le délai de placement appris sur le passé local améliore la prévision horaire des installations sur 120 gardes synthétiques. Le gain de décision dépend de la façon de compter les soins dans l’heure de l’installation. En tenant compte des minutes réellement passées dans le lit simulé, le regret moyen du choix de prêter ou de garder l’IDE passe de 10,37 à 10,09 minutes par garde. L’intervalle apparié de la différence couvre zéro.

## Population et comparaison

Dix établissements synthétiques disposent chacun de 72 mesures passées de placement et de 24 gardes d’historique de charge. Les historiques sont gelés le 26 mai 2026. Les douze gardes test par site commencent le 1er août. À chaque origine le même service HTTP reçoit l’état des lits, les patients connus, leurs priorités, un moyen de transport, la même hypothèse d’arrivées imprévues et les mêmes profils de soins dans les deux bras. Les deux décisions sont enregistrées avant le tirage de l’avenir indépendant.

Le premier bras installe immédiatement le patient une fois un lit compatible et un moyen de placement disponibles. Le second tire une durée ajustée sur les mesures rétrospectives locales. L’horloge de service commence au dernier des trois prérequis connus, entre la disponibilité du lit, celle de la demande et l’affectation. Dans les 720 observations synthétiques entièrement suivies, la durée moyenne restreinte à H4 est de 120,51 minutes depuis le lit disponible et de 69,70 minutes depuis les prérequis réunis. La date de fin du nettoyage est exacte dans ce générateur. Le prêt change la couverture en personnel et les minutes de soins non couvertes.

## Résultats appariés

Les 120 gardes et les 160 demandes initiales sont évaluables dans les deux bras. Parmi ces demandes, 85 restent en attente à H4 sur l’horloge physique. Les 35 arrivées surprises entrent dans le calcul des flux, de la charge et du coût après leur arrivée. Une admission en cours d’heure entre dans la prévision native au début du créneau suivant. Sur 195 patients, 96 sont installés physiquement avant 240 minutes et 79 au plus tard au dernier point de grille, à 180 minutes.

| Mesure | Délai nul | Délai ajusté | Différence ajusté moins nul, IC 95 % par site |
|---|---:|---:|---:|
| Score probabiliste des installations à 0, 60, 120 et 180 min, RPS moyen | 0,266 | 0,100 | −0,167 [−0,206 à −0,134] |
| Erreur absolue sur l’heure d’installation en grille, plafonnée à H4 | 1,100 h | 0,481 h | −0,619 [−0,778 à −0,484] |
| Erreur absolue sur le temps physique d’installation, plafonné à H4 | 48,66 min | 43,59 min | −5,06 [−17,00 à +3,94] |
| Erreur absolue sur les admissions par heure, grille native | 0,350 | 0,179 | −0,171 [−0,194 à −0,150] |
| Erreur absolue de charge IDE dans l’unité, grille native | 25,83 min/h | 11,89 min/h | −13,94 [−17,04 à −11,29] |
| Erreur absolue de charge IDE, au prorata des minutes en lit | 15,21 min/h | 17,23 min/h | +2,02 [−1,86 à +5,44] |
| Erreur absolue de charge AS dans l’unité, grille native | 7,60 min/h | 3,72 min/h | −3,88 [−4,99 à −2,92] |
| Regret du choix de prêt sur quatre heures, grille native | 17,58 min | 4,85 min | −12,73 [−17,77 à −7,68] |
| Regret sur les mêmes choix, avec soins au prorata des minutes en lit | 10,37 min | 10,09 min | −0,28 [−5,73 à +5,23] |

Les erreurs horaires portent sur l’unité B qui reçoit les patients. Le coût et le regret couvrent les trois unités. Le regret mesure les minutes non couvertes supplémentaires par rapport au meilleur des trois choix réalisables, évalués sur la même garde réalisée. Le calcul au prorata du regret est une sensibilité exploratoire ajoutée après le résultat principal. Il crédite les soins dès la minute d’installation et impute une seule fois la tâche d’admission. Le déficit de couverture reste agrégé par heure.

Le nombre de prêts vers B passe de 80 à 6. À 180 minutes, le premier bras surestime la probabilité d’installation de 20,0 points et le second la sous-estime de 12,8 points. Les intervalles proviennent de 4 000 rééchantillonnages appariés des dix sites. Ils conditionnent sur les quatre graines utilisées pour simuler les trajectoires dans le service. Les six régimes, les capacités fixes et les durées simulées bornent la portée des résultats. L’intérêt décisionnel sur les horloges effectives reste à établir en établissement.

Le script de reproduction est `scripts/evaluate_patient_placement.py`. Le détail par configuration et la loi ajustée pour chaque site figurent dans `docs/decision_support/PATIENT_PLACEMENT_HOLDOUT.json`.
