# Boucle factuelle, arbitrage et sorties à huit heures

Protocole arrêté le 30 novembre 2026, avant le calcul des résultats. Référence de code b8664db. Toutes les gardes et les exécutions ci-dessous sont synthétiques.

1. Tester via HTTP la réception d'une décision live archivée, les actions effectivement exécutées, la disponibilité de chaque mesure, les doubles reçus et le refus des rejeux. Mesurer de façon prospective les couvertures par cible, la largeur des bandes et l'erreur hors régime sur le protocole historique de huit sites. Vérifier sur huit sites supplémentaires une alternance de régimes, avec le même modèle gelé comme témoin. Une couverture inférieure à 85 % sur une cible interdit de déclarer les bandes à 90 % validées.
2. Comparer à menu et garde historiques une politique qui peut essayer des interventions plus courtes et vérifie le risque par unité avec des tirages supplémentaires indépendants. Comparaison appariée sur les sites neufs 3100 à 3115, huit gardes par site, déclaration des mêmes plafonds stricts, émission après une seconde, quatre réalisations indépendantes communes aux deux décisions. Compter les actions actives et les gardes avec au moins une unité perdante en moyenne. Rapporter le gain moyen contre maintien et un intervalle bootstrap par site. La promotion du nouveau menu exige une autonomie supérieure, un taux de gardes défavorables parmi les actions au plus égal au témoin et un gain moyen positif. Un résultat incertain reste expérimental.
3. Vérifier les horloges et la sélection disjointe d'archives mixtes H4/H8. Sur les sites 3300 à 3315, comparer les actions de transport et d'aval SMR intervenant après H4 au maintien, sur quatre futurs indépendants. Publier séparément H0–H4 et H4–H8, les gains et les cas sans effet. Les créneaux sont des engagements dédiés à un séjour et déjà offerts. Sans observation hospitalière appariée, aucune indication de déploiement ne découle de ce test.

## Deuxième évaluation réservée

Sur 3100–3115, 43 actions sur 128 contre 20 pour le témoin, mais 26 des 43 ont un gain net nul sur les réalisations et cinq présentent une perte dans une unité. Sur 3500–3507, en alternance, la couverture conditionnelle des périodes de hausse est de 84,8 % pour la file et 83,5 % pour la charge. Ces cohortes sont désormais des résultats de développement.

Avant le calcul suivant, deux modifications sont fixées. Sur un deuxième ensemble de tirages, l'action doit présenter un gain moyen total dont la borne inférieure unilatérale approximative à 95 % est positive, en plus des plafonds inchangés de chaque unité. Les sites réservés sont 3120–3135, avec le même témoin, huit gardes et quatre réalisations appariées. La fréquence des actions à gain net nul et l'intervalle bootstrap de la différence de risque parmi les actions sont rapportés. Une hausse du nombre brut de gardes défavorables ou une borne d'incertitude compatible avec une dégradation interdit de conclure à une sécurité supérieure.

Pour la calibration, utiliser les résultats d'origines comparables par la file, la charge et les arrivées déjà relevées au moment de la décision. Les sites réservés pour une nouvelle alternance sont 3550–3557, séquences de six origines. Publier la couverture dans chaque régime, la largeur et la rétention, en plus de l'agrégat. Le seuil de 85 % par cible et par régime reste celui défini ci-dessus.

## Résultats de confirmation sur le code livré

Les trois calculs ont été répétés après les tests d’intégration. Les listes de décisions, les métriques et les intervalles obtenus sont identiques. Les données et les identifiants des décisions sont dans `LATENT_FACTUAL_RESULTS.json`.

### 3. Rattacher un résultat à la décision qui a été émise

Avant correction, l’API renvoyait HTTP 422 pour un suivi H4 valide portant l’identifiant d’une archive live. L’API et le cockpit acceptent maintenant un suivi horodaté de huit ou seize demi-heures. Il faut identifier le plan effectivement exécuté ou déclarer les actions réellement délivrées. Un prêt raccourci peut mettre à jour la transition. Les erreurs de calibration sont calculées uniquement face à une trajectoire émise correspondant à cette exposition. Les réalisations de bionettoyage et de sortie alimentent le registre et la calibration locale. Les paramètres spécifiques de ces mécanismes restent fixes.

Les retransmissions renvoient le reçu initial, y compris après redémarrage. Un suivi H8 prolongeant un suivi H4 doit présenter la même origine, les mêmes observations et la même exposition sur les quatre premières heures. Seule la partie nouvelle contribue à l’apprentissage et aux résidus. Une mesure future, un rejeu, un autre établissement ou une réalisation contradictoire sont rejetés. Le cockpit restitue l’archive originale séparément de son reçu de suivi.

Sur les huit sites du protocole historique, chaque modèle prévoit 26 gardes avant réception des observations. Les trois cibles du tableau sont la file, les lits occupés et les minutes de soins en attente.

| Mesure | Version adaptative précédente | Version corrigée |
|---|---:|---:|
| Couverture en hausse d’activité, file / lits / charge | 57,1 % / 91,3 % / 53,1 % | 90,0 % / 92,1 % / 89,2 % |
| Erreur de file au retour au régime initial | 1,89 patient | 1,10 patient |
| Erreur de charge au retour au régime initial | 24,15 min | 13,47 min |
| Erreur de charge en hausse d’activité | 36,88 min | 43,71 min |

Le modèle gelé obtient 12,62 minutes d’erreur sur la charge au retour au régime initial et 52,39 en hausse. La protection du régime initial réduit l’oubli et atténue le bénéfice de l’ajustement pendant la hausse.

Sur huit établissements supplémentaires alternant les régimes, la couverture agrégée atteint 90,90 %, 93,13 % et 90,72 %. Pendant les séquences de hausse, elle atteint 87,00 %, 92,97 % et **84,96 %**. Cette dernière valeur est inférieure au minimum préétabli de 85 %. Les largeurs moyennes sur l’ensemble de l’alternance sont de 10,67 patients, 6,98 lits et 123,86 minutes, contre 3,31 patients, 6,17 lits et 37,38 minutes pour les bandes gelées. Ces mesures portent sur les prévisions directes du graphe. La couverture des intervalles spécifiques aux scénarios H8 reste à mesurer sur des gardes hospitalières.

### 4. Décider avec un risque explicite pour chaque unité

Les nouveaux choix incluent des prêts et priorités de bionettoyage plus courts. Une deuxième simulation examine les plafonds de chaque unité et une borne inférieure approximative du gain total moyen. Le calcul conserve les mêmes ressources et plafonds. Les décisions arrivées trop tard sont écartées. Le gain estimé initial et le résultat de la seconde simulation sont consultables dans le cockpit.

| 128 gardes inédites, avec quatre futurs indépendants par garde | Menu historique | Menu avec seconde vérification |
|---|---:|---:|
| Actions actives applicables parmi 128 gardes | 19 | 20 |
| Actions actives dont le gain total réalisé moyen est nul | 11 | 9 |
| Actions actives où une unité subit une hausse moyenne de l’attente | 1 / 19 | 2 / 20 |
| Gardes où une meilleure option simulée demande un arbitrage | 99 | 109 |
| Sélections tardives / violations de plafonds dans le calcul de sélection | 0 / 0 | 0 / 0 |
| Gain moyen sur le maintien, toutes gardes, en patients·min | 2,87 | 5,01 |

Gain apparié du menu vérifié de **2,14 patients·min par garde**, IC 95 % [0,44 ; 4,19]. Différence du taux d’actions actives de +0,78 point, IC 95 % [−7,03 ; +8,59]. Différence observée du risque parmi les actes de +4,74 points, IC bootstrap 95 % [−13,04 ; +25,00]. Le critère de promotion sur le risque échoue. Le mode historique reste sélectionné par défaut. Le mode comparatif est accessible dans la garde synthétique ou avec `planning_policy="verified_short_actions"`. Les plafonds des établissements n’ont pas été étalonnés sur des données réelles.

### 5. Mesurer un effet H4–H8 du transport ou de l’aval SMR

La simulation accepte un séjour présent, une aptitude à la sortie déjà constatée, deux disponibilités dédiées et, le cas échéant, une offre antérieure connue à la décision. La sortie attend que le transport **et** l’aval soient disponibles, puis que la remise effective soit terminée. Les deux scénarios partagent le même tirage de délai pour le séjour. Les créneaux doivent rester disponibles à partir de l’heure annoncée. La loi du délai de remise est une hypothèse synthétique et ne couvre pas les annulations ni les conflits d’un parc de transport partagé. La sortie libère ensuite un lit qui passe par le bionettoyage quand celui-ci est renseigné.

16 établissements réservés, deux gardes par établissement, quatre réalisations appariées par garde. Les offres sont acceptables à H4 + 15 min. Pour chaque garde, on compare au maintien l’offre portant sur chaque ressource. Le scoreur a également relu les 16 échéances des 64 comparaisons d’actions à partir de leurs archives. Le gain avant H4 est nul sur toutes les paires.

| Action testée entre H4 et H8 | Gain moyen si cette ressource retarde la sortie | Si l’autre ressource reste bloquante |
|---|---:|---:|
| Avancer le transport | 40,78 patients·min, IC 95 % [27,88 ; 53,91] | 0 sur 16 gardes |
| Avancer la disponibilité de la place SMR | 50,86 patients·min, IC 95 % [33,28 ; 66,56] | 0 sur 16 gardes |

Même lorsque le gain total moyen est positif, une unité est pénalisée dans 1 des 16 gardes où le transport est bloquant et dans 3 des 16 gardes où l’aval SMR est bloquant. Le compteur indépendant utilise la même contrainte physique de disponibilité et une autre distribution de délai. Ce test vérifie la propagation de l’hypothèse jusqu’à l’attente. Son effet causal en établissement reste à estimer.

### Reproduire et raccorder le suivi

Depuis la racine du dépôt, dans l’environnement Python du cockpit avec son checkpoint synthétique, lancer les trois commandes.

```sh
PYTHONPATH=src:. python -m scripts.evaluate_latent_factual_decisions learning /tmp/learning.json
PYTHONPATH=src:. python -m scripts.evaluate_latent_factual_decisions guard /tmp/guard.json --workers 4
PYTHONPATH=src:. python -m scripts.evaluate_latent_factual_decisions h8 /tmp/h8.json --workers 2
```

La route `POST /hybrid/latent/outcome` reçoit `forecast_id`, `hospital_id`, `executed_plan_id` (ou `executed_exposure`), `available_at` et `frames`. Chaque relevé contient `at`, `available_at` et, par identifiant d’unité dans `wards`, `waiting`, `occupied` et `nursing_backlog_minutes`. Les horaires doivent couvrir exactement la grille de l’archive. Dans le cockpit, **Suivi du plan exécuté** accepte ce même fichier JSON sur une archive live. La route `GET /hybrid/latent/scenarios/{forecast_id}/outcome` restitue le reçu. Les modes de simulation et de rejeu n’envoient aucun ordre hospitalier.
