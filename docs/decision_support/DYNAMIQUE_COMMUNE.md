# HospitalOS · État commun et prévision des tensions

**Qualification synthétique du 28 novembre 2026.** Base du dépôt `77154b9e`. Le nouveau calcul s’exécute sur demande via `POST /hybrid/dynamics/shadow`. Il appelle le moteur lits et flux de `hospitalos.hybrid`, le moteur de soins H24 de `hospitalos.decision_support` et une évaluation de réaffectation commune aux unités. Le cockpit continue d’utiliser ses routes habituelles pour afficher ses recommandations.

## Entrées et résultat

| Entrée du POST | Convention |
|---|---|
| `hybrid`, `wards[]` | Même établissement, unités, lits, occupants, origine et file actuelle. Les projections peuvent enrichir une observation commune. Une contradiction sur un fait physique partagé nécessite de corriger l’entrée. La comparaison native fonctionne sur une grille d’heures entières, jusqu’à H24. |
| `commitments[]` | Chaque révision publique porte les identités de demande, d’effet et de ressource, la source, la version, l’instant de réception, les dates d’exécution et de validité. Le registre distingue demande, confirmation, réalisation et fin d’effet. Le rejeu déduplique et exclut toute révision reçue après l’origine. |
| `history[]`, `queries[]` | Pour les quantités horaires, fournir les créneaux observés, y compris les vrais zéros. Pour une durée, documenter le début, la fin du suivi, la censure et la réception. La requête de délai identifie l’effet actif. Transport compte depuis la demande, bionettoyage depuis le début effectif. |
| `staffing` | Référence physique initiale, roulements, mobiles nommés, compétences, unités accessibles, seuils d’effectif, temps de déplacement et plans possibles. Une personne est affectée à un seul service à un instant donné. |

Une demande future nominative présente seulement côté H24 entraîne une abstention du moteur lits si elle peut intervenir dans l’horizon. Une arrivée dont l’incertitude empêche de reconstruire la file à l’origine est refusée.

La réponse fournit l’empreinte de l’origine commune, le registre rejoué, les limites de chaque projection, les deux références sans nouvelle intervention et les distributions demandées. La référence H24 applique la pratique habituelle avec le planning nominal. La distribution de présence du mobile intervient dans le calcul du réseau. Chaque sortie indisponible expose son motif.

Pour un bionettoyage en cours, H24 consomme la durée restante déjà connue ou estimée à l’origine. Si elle manque, une distribution apprise entièrement identifiable peut être injectée dans le travail en cours. Le temps est arrondi à l’heure supérieure pour la simulation H24. La distribution en minutes reste consultable. Une queue censurée non identifiée empêche ce raccord. Le composant lits et flux à la minute signale encore son incapacité à reprendre ce même travail. Un créneau de transport déjà réservé et la fermeture aux admissions d’un lit occupé ont aussi des limites spécifiques à chaque moteur. Le pont préserve ces limites dans ses résultats.

Le cas déterministe de capacité compare deux échéances à stock identique. Sur 48 trajectoires à H+4, l’erreur absolue moyenne est de 0 lit pour la référence qui applique l’échéance et de 0,50 lit pour la persistance du stock. Ce test vérifie une transition programmée.

## Comparaison des prévisions

Le modèle apprend des distributions empiriques spécifiques au site et à l’unité. L’heure civile stratifie les observations lorsqu’il y a suffisamment de données. Après une ancienneté $a$, la probabilité d’attendre plus de $u$ minutes supplémentaires est estimée par $\widehat{S}(a+u)/\widehat{S}(a)$. Cette estimation suppose une censure indépendante à l’intérieur de la strate observée. Les présences étiquetées correspondent à un créneau entier. Une présence partielle ne vaut pas un créneau complet.

L’essai utilise 24 établissements synthétiques de test, huit jours d’historique local puis trois jours futurs avec des tirages distincts. Avant de recevoir des données locales, le modèle s’abstient sur les établissements inconnus. Le tableau donne le score de Brier du modèle moins celui de l’historique de la même unité regroupé sur toutes les heures. Pour les deux durées, les deux méthodes bénéficient de l’ancienneté de 45 minutes, et prédisent une fin dans les 30 minutes suivantes. Une différence négative indique une amélioration. Les intervalles à 95 % proviennent d’un bootstrap apparié par établissement, sans ajustement pour six comparaisons.

| Événement évalué | Observations évaluées | Différence de Brier [IC 95 %] |
|---|---:|---:|
| Plus de trois arrivées dans l’heure | 216 | −0,073 [−0,102 à −0,041] |
| Bionettoyage restant | 118 | −0,055 [−0,097 à −0,013] |
| Transport restant | 149 | −0,039 [−0,069 à −0,006] |
| Au moins une place d’aval | 216 | −0,063 [−0,087 à −0,040] |
| Présence du renfort | 216 | −0,022 [−0,052 à +0,006] |
| Charge horaire supérieure à 120 minutes | 216 | −0,161 [−0,182 à −0,133] |

Pour la charge, la médiane prévue présente une erreur absolue moyenne de 13,24 minutes, contre 29,92 pour l’historique regroupé. Le rapport JSON comprend aussi le CRPS pour les quantités horaires et les diagnostics de calibration. Les profils horaires du générateur synthétique favorisent une méthode sensible à l’heure. Les distributions d’arrivées, de transport et d’aval restent des sorties de prévision distinctes dans cette version. Les lois de charge et de présence alimentent ensemble le classement du réseau.

## De la prévision à la réaffectation

Les scénarios utilisent les blocs historiques complets où les observations de charge et de présence coïncident pour toutes les unités et toutes les heures évaluées. L’état public à l’origine conditionne la sélection des blocs. Le calcul compare les plans sur exactement les mêmes scénarios. Il additionne les minutes de soins non couvertes sur tous les services, maintient fixes les références par lit et par effectif et conserve le coût pour le donneur. Des engagements de prêt contradictoires, une contrainte physique non représentée ou un historique conditionnel insuffisant peuvent écarter un plan ou empêcher le classement. Cette approche requiert que les blocs exploitables soient représentatifs des futures gardes.

Le pilote HTTP utilise six établissements synthétiques de trois unités, douze jours d’historique par site et huit nouvelles gardes de deux heures. Chaque site reprend la même origine opérationnelle sur ces huit réalisations. Trois décisions sont comparées, maintien, prêt à B ou prêt à C. Les lits sont vides à l’origine et le trajet du mobile dure zéro heure. L’oracle de regret connaît la réalisation de la garde et choisit le meilleur des trois plans.

| Politique | Gain moyen face au maintien | Regret moyen face à l’oracle |
|---|---:|---:|
| Maintien du planning | 0,00 min | 36,38 min |
| Choix à partir du seul bénéficiaire | 14,42 min | 21,96 min |
| Choix à partir du réseau | 20,23 min | 16,15 min |

Le déficit moyen du réseau passe de 275,02 à 254,79 personnes-minutes de soins. Le déficit du donneur augmente de 24,98 minutes en moyenne. L’intervalle exploratoire du gain face au maintien est [3,96 à 44,40] minutes. L’avantage face à la stratégie du seul bénéficiaire est de 5,81 minutes [0,00 à 16,02]. Sur les 16 gardes où le mobile est absent, le gain est nul. Six établissements indépendants bornent la précision de ces estimations.

Un essai distinct évalue le scoreur sur 144 décisions et six profils futurs connus du simulateur. Son regret *en espérance* atteint 0,81 minute, contre 4,75 pour le bénéficiaire seul et 16,68 pour le maintien. L’oracle et le périmètre diffèrent de ceux du pilote HTTP. Les 48 vérifications de changement d’échelle portent sur la cohérence des unités de mesure. Le transfert statistique à un établissement sans historique reste à démontrer.

## Reproduction

Depuis la racine du dépôt avec les dépendances de développement installées, les commandes suivantes exécutent les suites concernées et les deux essais. Le test HTTP contient une requête complète à deux unités.

```sh
PYTHONPATH=src:. python -m pytest -q -rs tests/hybrid tests/operational tests/decision_support
PYTHONPATH=src:. python scripts/evaluate_operational_dynamics.py --out /tmp/dynamics.json
PYTHONPATH=src:. python scripts/evaluate_shadow_staffing.py --out /tmp/staffing.json
```

La revue indépendante a retrouvé les probabilités de 152 prévisions conditionnelles de durée et les coûts de 600 plans de réaffectation. La vérification contre la version de base a reproduit les trajectoires et les coûts de 26 plans H24 ainsi que la réponse de référence de la route historique `/hybrid/plan`. Le code source du moteur étant inclus dans son empreinte de provenance, celle-ci évolue avec les annotations de type.

La vérification locale compte 489 tests réussis, un contrôle de restauration ignoré faute d’archive d’audit restaurée, et un typage strict réussi sur 63 fichiers. Les deux expériences reproduisent les résultats JSON versionnés à l’octet près. Exécution locale sous Python 3.12.14, NumPy 2.3.5 et Pydantic 2.13.4. La CI du dépôt prévoit une exécution distincte en Python 3.11 avec ses dépendances verrouillées.

Les essais mesurent la cohérence logicielle et la prévision sur simulation. La comparaison sur des origines à unités occupées, des transports contraints et des présences observées en établissement reste le test suivant pour évaluer l’usage opérationnel.
