# HospitalOS · Prévoir où la tension apparaît et comparer les actions

**Version expérimentale du cockpit local, 29 novembre 2026.** À partir d’une même garde, HospitalOS prévoit les arrivées, les sorties et les tensions par unité, puis simule l’effet de prêts infirmiers sur les quatre heures suivantes. La localisation exacte du premier incident est son principal point faible. Tous les résultats ci-dessous portent sur des établissements synthétiques.

## Ce que voit le cadre

Dans l’onglet **Dynamique apprise**, le cadre peut modifier la durée et l’intensité d’un prêt infirmier ou réviser le bulletin d’activité. Le cockpit recalcule la distribution des futurs pour chaque plan. Il affiche l’attente, l’occupation, la charge infirmière, les arrivées, les séjours et les risques de franchissement des seuils locaux. Il permet de passer de la trajectoire moyenne à trois exemples de gardes possibles. Une observation plus récente peut être transmise à l’API avec un nouveau recensement et le bulletin disponible à cet instant. L’interface de démonstration utilise une garde préchargée.

**Exemple à 10 h, heure de Paris.** Dans la garde du 20 mai, le prochain franchissement le plus probable sous maintien concerne la file de l’unité U0 dans la demi-heure se terminant à 10 h 30. Ce franchissement arrive en premier dans environ 48 % des futurs simulés. Le risque que cette file soit au-dessus du seuil à 10 h 30 atteint 90 %. Ces probabilités répondent à deux questions distinctes. En considérant l’attente de toutes les unités sur quatre heures, le modèle choisit parmi dix plans un prêt d’un équivalent temps plein de U1 vers U2 pendant trois heures. Il estime le gain à 48,1 patients·minutes. C’est un gain anticipé sur cet exemple.

## Résultats hors entraînement

| Question | Test | Résultat |
|---|---|---|
| Dans quelle unité apparaît la première nouvelle tension ? | 144 gardes, 12 sites, 4 unités par site | Bonne unité dans 109 gardes (75,7 %). Bonne demi-heure dans 78 gardes. Unité, ressource **et** demi-heure exactes dans 59 gardes (41,0 %). |
| Le risque annoncé est-il informatif ? | Score de Brier par unité et créneau. Un score faible est meilleur. | File 0,075, occupation 0,116, charge IDE 0,050. En prolongeant l’état présent, les scores sont respectivement 0,319, 0,321 et 0,200. |
| Le moteur alerte-t-il pendant les gardes calmes ? | Essai complémentaire de 48 gardes sur 6 autres sites, seuil d’alerte fixé à 50 % | Une fausse alerte parmi 42 gardes réellement sans tension. Aucune garde du test primaire n’était calme. |
| Le contexte améliore-t-il l’affluence ? | Erreur absolue moyenne en arrivées par unité et par demi-heure | **1,16** avec contexte complet, **1,46** avec les seules entrées internes, **1,50** avec le taux habituel. Écart apparié du modèle complet face aux entrées internes −0,30 [−0,34 à −0,26]. |
| Peut-on prévoir la durée à l’admission ? | 1 200 séjours indépendants, erreur absolue moyenne de la médiane prévue | **15,09 h** contre **18,78 h** pour un modèle de survie commun à tous les séjours. |
| Que reste-t-il à un patient déjà présent ? | 4 985 séjours en cours, suivi synthétique jusqu’à la sortie | Erreur moyenne **15,94 h** contre **17,15 h**. Score de Brier pour la sortie dans les 24 h **0,194** contre **0,214**. |
| Le plan généré réduit-il l’attente ? | 48 nouvelles gardes sur 6 autres sites, futurs réalisés appariés | **10,31 patients·min** gagnées en moyenne par garde face au maintien [2,50 à 20,94]. Changement proposé dans 29 gardes. Trois gardes aggravées. Une séquence en deux interventions a été choisie dans trois gardes. |

Les intervalles entre crochets sont des intervalles bootstrap à 95 % calculés par établissement. Pour les durées, les estimations d’erreur sont moyennées par site. Sur le test primaire distinct à quatre plans fixés à l’avance, la sélection économise 26,88 patients·minutes par garde [17,40 à 36,35] et aggrave l’attente dans 26 gardes sur 144. Le regret moyen, mesuré face au meilleur plan disponible une fois le futur connu, descend de 51,04 à 24,17 patients·minutes. Pour les plans générés, il descend de 32,19 à 21,88. La garantie d’optimalité se limite au minimum du coût moyen estimé parmi les plans comparés.

## Comment la prévision est construite

Le modèle conserve le graphe latent temporel entraîné sur les unités et leurs échanges. De nouveaux composants apprennent les taux d’arrivée, la probabilité d’admission, la charge de soins et la distribution des durées de séjour. L’apprentissage des flux a utilisé une seule trajectoire factuelle par origine sur 144 gardes de douze sites synthétiques. Le modèle de séjour a utilisé 1 440 observations dont 300 censurées. Les douze sites du test primaire n’ont servi à entraîner ni le graphe ni ces composants. Le compteur qui réalise les futurs de test a une loi de séjour log-normale et une dynamique de demande distinctes des distributions ajustées par le modèle. Apprentissage et test partagent néanmoins le même environnement synthétique et ses hypothèses sur la demande. Le test ne mesure donc pas la valeur réelle de la météo ou des événements locaux en établissement.

- **Affluence.** Le taux tient compte de l’activité habituelle, des arrivées récentes, de l’activité programmée, d’une anomalie météo annoncée et de l’intensité des rassemblements locaux. Les bulletins ont une source, une date d’émission et huit créneaux. Les tests de comparaison utilisent une version réentraînée qui conserve les facteurs internes.
- **Séjours.** L’âge du séjour, l’admission programmée et la complexité de sortie connue à l’admission déterminent une distribution résiduelle. Pour un séjour déjà long de (a) heures, la probabilité de rester encore (r) heures vaut (S(a+r)/S(a)). La sortie simulée libère une place dans la trajectoire de son unité. Les futurs nouveaux admis partagent un profil générique. Le trajet entre services et le délai de bionettoyage ne sont pas distingués dans ce calcul d’occupation.
- **Interventions.** Le maintien conserve les prêts déjà en cours. Le planificateur génère des prêts à demi-dose ou pleine dose sur deux fenêtres et une séquence à deux interventions. Il accepte aussi des doses continues personnalisées. Il vérifie la disponibilité du donneur et le minimum explicitement renseigné. Le coût est l’attente cumulée des patients sur l’ensemble des unités. Chaque candidat reçoit les mêmes tirages exogènes. L’interface donne aussi la fréquence simulée d’une aggravation.
- **Actualisation.** Changer un bulletin, une observation ou un plan recalcule la distribution. Sur 20 appels locaux à l’API dans le dispositif de test, avec 48 futurs par candidat, la médiane mesurée était de 64 ms et le 95e centile de 94 ms. Le cœur latent peut intégrer des résultats factuels par établissement via la route d’apprentissage existante. Les coefficients d’affluence et de séjour sont ajustés hors ligne. La latence de collecte de données hospitalières et de flux externes reste à mesurer.

## Revue, calibration et décision

Le protocole primaire a été enregistré avant l’évaluation. Les premiers intervalles à 80 % de temps restant couvraient seulement 66,35 % des observations primaires. Avant le nouveau test, un protocole complémentaire a défini un étalonnage sur des séjours distincts. La marge apprise pour les patients déjà présents est de 4,44 h de chaque côté. Sur 1 200 nouveaux séjours, les intervalles corrigés couvrent **79,58 %** [77,17 % à 81,75 %], contre 65,08 % avec les bornes brutes sur ce même lot. Cette couverture est marginale sur la population synthétique. Elle reste à vérifier par unité, profil et ancienneté en établissement.

Le jeu de tests couvre notamment la cohérence du recensement et des lits, le maintien des engagements, les données disponibles à l’origine, l’appariement des futurs, le changement des plans et des bulletins, l’ordre des unités et le passage par l’API. La suite du moteur hybride compte 540 tests réussis et un ignoré, celle du cockpit 77 réussis. La compilation du frontend et son contrôle TypeScript passent. Deux exécutions indépendantes du script ont produit les mêmes poids et les mêmes mesures hors chronométrage.

**Décision.** La version permet de tester la simulation et la localisation probabiliste dans le cockpit local. Le prochain essai devra rejouer des gardes hospitalières horodatées et mesurer la localisation unité–ressource–créneau, les fausses alertes et le délai d’anticipation. La branche est expérimentale. Le raccordement à un flux hospitalier, à la fréquentation événementielle locale et à la météo réelle, ainsi que l’apprentissage continu des nouveaux composants, restent ouverts.

## Reproduire

Depuis le dépôt, avec les dépendances Python et web installées, exécuter le benchmark et les tests. Il réentraîne les composants de flux et de survie, réétalonne les intervalles, puis évalue sur les lots indépendants avec le cœur latent initial fourni.

```bash
PYTHONPATH=src:. python -m scripts.latent_flow_benchmark --weights /tmp/flow-weights.json --results /tmp/flow-results.json
PYTHONPATH=src:. python -m pytest -q tests/hybrid
(cd web && npm run typecheck && npm test && npm run build)
```

Lancer l’API et Vite dans deux terminaux, puis ouvrir la route `#/latent` du cockpit. La route de calcul est `POST /hybrid/latent/scenarios`. La base locale d’apprentissage peut être définie avec `HOSPITALOS_LATENT_DB`.

```bash
PYTHONPATH=src:. python -m uvicorn services.api.hybrid_app:app --host 127.0.0.1 --port 8000
# Dans un second terminal
(cd web && npm run dev)
```
