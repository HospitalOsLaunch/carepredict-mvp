# HospitalOS · Première dynamique latente à actions continues

Le [pré-entraînement intégré MAIN-H4-08](LATENT_INTEGRATED_PRETRAINING.md) permet de construire et comparer un candidat synthétique hors ligne.
Le [graphe à ressources partagées MAIN-H4-09](LATENT_RESOURCE_GRAPH.md) teste hors ligne ce que les files et les engagements apportent aux décisions à H4 et H8.

La [correction des admissions MAIN-H4-10](LATENT_ADMISSION_RESIDUAL.md) évalue les erreurs du simulateur et le risque de déplacer l’attente vers une autre unité. Elle reste expérimentale.

L’[adaptation locale MAIN-H4-11](LATENT_REGIME_ADAPTATION.md) teste l’arrêt et la reprise de cette correction après un changement de fonctionnement. Avec des retours tardifs, le filtre manque son objectif de réactivation et ne justifie aucune activation dans le cockpit.

Le [rejeu en cours de garde MAIN-H4-12](LATENT_INTRASHIFT.md) actualise la correction par demi-heure et compare les plans en pondérant sept hypothèses. Cette expérience reste hors ligne.

La [sélection adaptative et la calibration des risques MAIN-H4-13](LATENT_ADAPTIVE_SELECTION.md) comparent trois experts et leurs mélanges sur des sites distincts. Le classement et le filtre de revue ne franchissent pas les critères proposés. Aucune activation.

La [détection des ruptures et la recherche de combinaisons MAIN-H4-14](LATENT_REGIME_COMBINATIONS.md) distinguent une dérive des admissions et un retard des observations. Le rejeu compare des priorités conjointes de transport et de bionettoyage avec les réaffectations infirmières proposées. Il conserve le maintien et toutes les alertes.

La [planification robuste et la révision à 30 minutes MAIN-H4-15](LATENT_ROBUST_REPLANNING.md) comparent quatre politiques dans trois régimes. Les révisions préservent les engagements. Le gain dans le régime le moins favorable reste à démontrer. Le rejeu demeure hors ligne.

La [reprise sur observations et la recalibration MAIN-H4-16](LATENT_FLEXIBLE_REPLANNING.md) permettent de comparer des renforts de durée et d’intensité variables et de réviser les risques à chaque échéance. Le catalogue élargi augmente les choix admissibles à H4 sur trois sites. La politique recalibrée échoue aux critères proposés et reste hors ligne.

Un prototype de recherche raccordé à l’API et à l’onglet « Dynamique apprise » du cockpit local. Quatre heures de prévision, trois grandeurs par unité : file de patients, lits occupés, minutes de soins infirmiers en attente. Les valeurs sont des espérances, une occupation fractionnaire est donc possible. Les poids initiaux et les résultats proviennent entièrement de données synthétiques.

Le [rejeu des délais restants](LATENT_RESIDUAL_DELAYS.md) ajoute en option des durées apprises pour le transport, l’aval SMR et le bionettoyage.
La [comparaison des ressources partagées](LATENT_SHARED_RESOURCES.md) permet de mesurer les délais déplacés entre unités par une priorité de sortie.

## Préparer le graphe sur la machine locale

Depuis la racine, avec les dépendances CPU installées, exécuter une fois :

```bash
PYTHONPATH=src:. python -m scripts.evaluate_latent_world --prepare-cockpit
```

Cette commande entraîne le graphe sur le générateur synthétique du dépôt et écrit les poids, les bandes de calibration et les exemples synthétiques de rappel ainsi que les coefficients des prévisions d’affluence et de séjour dans deux fichiers locaux ignorés par Git. Elle est aussi exécutée avant les tests du moteur en intégration continue.

## De l’observation à la prévision

Six observations successives espacées de trente minutes alimentent un GRU qui encode chaque unité dans un état latent à 20 dimensions. L’entrée comprend le dernier recensement, le travail en attente, les arrivées observées, la dotation et les mouvements passés. Des messages appris entre voisins du graphe entrent avec les caractéristiques de l’unité et l’allocation effective d’IDE dans un champ de vecteurs neuronal partagé. La transition est entraînée par rétropropagation sur les huit échéances consécutives. En prévision, elle déroule le futur à partir de l’origine, sans observations futures et sans appeler le simulateur de main.

L’intensité d’un prêt est une fraction d’ETP. Un prêt de 0,5 ETP correspond à 30 minutes d’IDE par heure sur sa période. Le début et la fin acceptent des minutes décimales. L’intégration d’Euler utilise un pas maximal de quinze minutes et découpe aux changements d’exposition ; la résolution numérique reste une approximation. Les prêts hérités, horodatés et identifiés, entrent dans tous les scénarios. Le champ reçoit la somme des expositions en cours ; le même prêt fraîchement confirmé ou proposé donne le même mouvement physique. Les montants prêtés sont conservés entre unités. Le décodeur garde les stocks prédits dans leur domaine, sans traçage des patients individuels. La topologie est donnée, les messages et la dynamique sont appris. Il n’y a qu’une famille d’actions entraînée, le prêt de temps infirmier. Les latents du premier modèle sont déterministes. Les bandes marginales proviennent des résidus de validation synthétiques.

## Test hors entraînement

Entraînement sur 2 048 trajectoires factuelles de 32 établissements synthétiques, validation pour le choix d’itération sur 8 autres, calibration sur 12 autres. Test sur 512 origines de 16 nouveaux établissements. Pour chaque origine, cinq expositions de 0 à 1 ETP utilisent la même paire d’unités, la même fenêtre de prêt et les mêmes innovations futures. Toutes les structures du premier essai sont des réseaux de quatre unités. Une seule initialisation de poids a été testée. Les intervalles à 95 % rééchantillonnent les sites, 3 000 fois. Ils ne quantifient ni la sensibilité à l’initialisation ni la diversité des hôpitaux réels.

| Méthode | Erreur file, patients | Erreur occupation, lits | Erreur charge, min IDE | Regret du choix de dose, patients·min |
|---|---:|---:|---:|---:|
| Persistance | 0,775 | 2,422 | 11,34 | 131,22 |
| Transition réentraînée sans nouvelle action | 0,774 | 1,721 | 9,61 | 131,22 |
| Transition réentraînée sans messages du graphe | 0,830 | 1,670 | 10,99 | 78,90 |
| Modèle complet | 0,742 | 1,724 | 9,16 | 79,78 |

Les trois erreurs sont des MAE sans nouvelle action sur toutes les échéances et toutes les unités. Face à la persistance, l’amélioration sur l’occupation et la charge est établie dans cet essai ; la différence sur la file est de −0,033 patient, IC −0,128 à +0,037. Le regret est l’excédent d’attente sur les quatre heures par rapport à la meilleure des cinq doses, connu seulement du compteur synthétique. L’action réduit le regret de 51,45 patients·min par rapport à l’ablation sans action (IC 28,18 à 76,32). Face à l’ablation sans graphe, le contraste de regret est de +0,88 (IC −2,31 à +4,19). Le graphe améliore certaines cibles et dégrade légèrement la prévision d’occupation.

Un second contraste porte sur le calcul véritable de maintien de main, sur 70 origines compatibles et 16 établissements, sans prêt hérité. MAE de l’attente cumulée du réseau : 2 929 patients·min pour main et 406 pour le modèle latent. Les entrées et horloges diffèrent : main reçoit un inventaire instantané, une loi d’arrivées et aucune autorisation individuelle de sortie ; le modèle latent exploite les observations passées et prédit statistiquement la libération des lits. Le compteur évalue l’attente par intégration trapézoïdale sur la grille de trente minutes. Ce contraste décrit deux systèmes sous cette projection et ne permet pas d’isoler le gain d’architecture. Le générateur d’épisodes est distinct des deux architectures, mais le modèle latent est entraîné et testé sur la même famille synthétique.

## Apprentissage pendant l’exploitation locale

Le service horodate et conserve la prévision émise et la version utilisée. À réception des huit observations dues et de l’exposition effectivement délivrée, il ajuste l’encodeur, les messages, la transition et le décodeur. Les mises à jour sont locales à l’établissement. L’optimiseur, un échantillon fixe du passé d’entraînement, les 32 trajectoires récentes au maximum et les poids sont persistés ensemble dans SQLite. La transaction assure qu’une retransmission concurrente ne déclenche pas deux apprentissages ; deux plans pour une même origine ne peuvent pas fournir deux vérités. Une mise à jour numérique invalide est annulée. La prévision émise reste consultable après apprentissage. Les résultats des alternatives non exécutées ne sont pas utilisés. L’interface HTTP prend des agrégats complets ; le branchement sur les logiciels d’un établissement et le traitement de reçus partiels restent à réaliser.

Huit autres établissements, 26 trajectoires par site avec hausse des arrivées et de la demande de soins. Chaque prévision est enregistrée avant son observation. La version locale reçoit une mise à jour après chaque trajectoire, puis prévoit la suivante. Un modèle gelé reçoit exactement les mêmes origines.

| Régime | Erreur | Poids gelés | Mise à jour locale |
|---|---|---:|---:|
| Activité en hausse | File, patients | 3,75 | 3,45 |
| Activité en hausse | Occupation, lits | 2,02 | 1,66 |
| Activité en hausse | Charge, min IDE | 52,39 | 36,88 |
| Retour au régime initial, 64 gardes des mêmes sites | File, patients | 0,98 | 1,89 |
| Retour au régime initial | Occupation, lits | 1,86 | 1,99 |
| Retour au régime initial | Charge, min IDE | 12,62 | 24,15 |

Le gain sur la charge en dérive est de 15,50 min (IC 11,26 à 19,18). L’oubli sur cette même cible lors du retour au régime initial atteint 11,54 min (IC 3,96 à 20,93). Les bandes nominales à 90 % couvrent initialement 91,5 %, 91,1 % et 89,5 % des observations des trois cibles. Après dérive la couverture du modèle adaptatif atteint respectivement 57,1 %, 91,3 % et 53,1 %. Les bandes restent celles ajustées avant la dérive. Elles ne représentent pas une distribution jointe d’événements ni une garantie en établissement.

La priorité expérimentale est de traiter ensemble la rétention et la recalibration, sur une nouvelle série alternant plusieurs régimes, puis de vérifier l’anticipation des tensions sur des gardes réelles horodatées. Le test actuel qualifie une première brique du world model multi-unité.

## Utilisation et reproduction

Avec l’environnement du dépôt, démarrer l’API locale et le serveur web puis ouvrir la rubrique « Dynamique apprise » (route `#/latent`). Le curseur interroge réellement le modèle sur une garde synthétique identifiée. Il compare la prévision de référence à celle du prêt. Aucun ordre hospitalier n’est exécuté. Les anciens écrans de planification conservent leur moteur.

```sh
PYTHONPATH=src:. python -m uvicorn services.api.hybrid_app:app --host 127.0.0.1 --port 8000
# Dans un second terminal
cd web && npm run dev
```

Les routes locales sont `POST /hybrid/latent/forecast` et `POST /hybrid/latent/outcome`. Le chemin de la base locale est configurable avec `HOSPITALOS_LATENT_DB`. Le test HTTP vérifie la prévision, une exposition exécutée différente du plan initial, l’apprentissage, l’idempotence des réceptions concurrentes, la reprise après redémarrage et l’isolation entre sites.

```sh
PYTHONPATH=src:. python scripts/evaluate_latent_world.py --output /tmp/latent-results.json --checkpoint /tmp/initial.pt
PYTHONPATH=src:. python -m pytest -q tests/hybrid/test_latent_world.py
```

L’essai a tourné sur CPU avec PyTorch 2.5.1+cpu. Les poids initiaux et le JSON ont été reproduits à l’octet près dans cet environnement. Le fichier de verrouillage du dépôt spécifie une autre version de PyTorch ; la reproductibilité binaire entre versions reste à vérifier.

## Sorties par plan dans les scénarios H4 et H8

Dans « Dynamique apprise », choisir 8 heures puis « Le transport retarde la sortie ».
Comparer le maintien et l’offre de transport pour U0-S0. Dans U0, ouvrir « Durées de séjour ».
Avec les paramètres de démonstration, le transport passe de +435 à +300 minutes.
La place SMR reste disponible à +330 minutes. Le délai final médian vaut 15 minutes.
La sortie médiane passe donc de 7 h 30 à 5 h 45 après la décision. Avancer uniquement
le SMR laisse la médiane à 7 h 30. Ce calcul vérifie la cohérence du scénario synthétique.
Il ne mesure aucun bénéfice hospitalier.

### Lire une réponse de scénarios

Le contrat `plan-departures-v3` s’applique aux prévisions en direct et aux rejeux.

- `stays` reste le recensement de référence sous maintien des engagements. Pour le plan
  affiché, remplacer les lignes correspondantes par celles de `plans[].stay_overrides`
  en les rapprochant par `id`. Une liste vide conserve toute la référence. L’absence du
  champ identifie les anciennes réponses, dont seule la référence individuelle est connue.
- `probability_still_present` estime la présence à la décision à partir du dernier relevé.
  Les quantiles, intervalles, `exit_within_horizon` et `exit_within_24h` supposent cette
  présence. Ce sont des estimations analytiques. La loi prolonge les durées au-delà de
  H4 ou H8. La probabilité à 24 h ne constitue pas une trajectoire collective à 24 h.
- `present_draws` compte les futurs où le séjour est encore en cours à la décision.
  Pour chaque demi-heure, sommer `exit_draws_by_step` des séjours de l’unité et diviser
  par `stay_draws`, le nombre total de tirages. Ce calcul donne exactement la contribution
  du dernier recensement aux sorties moyennes. La différence avec la colonne `exited`
  provient des admissions ultérieures, y compris celles entre le relevé et la décision.
- `example_exit_steps` suit les mêmes futurs que `examples`. Chaque valeur donne le
  créneau de sortie à partir de zéro. La valeur −1 indique une sortie avant la décision
  et `null` une présence à la fin de l’horizon. Une sortie exactement sur une borne
  rejoint le créneau suivant, comme dans le moteur historique.

Les offres dédiées modifient l’ouverture du transfert. Les prêts infirmiers et priorités
de nettoyage agissent sur les flux selon les mécanismes existants. Le modèle ne leur
attribue aucun effet individuel supplémentaire sur les séjours déjà présents. Les admissions
ultérieures sont simulées par cohorte. Les capacités partagées de transport et de SMR
restent à modéliser.

Un nouveau rejeu utilise la révision du moteur dans son identifiant. Les liens vers les
anciennes émissions et les clés de retransmission en direct conservent leur résultat initial.
Les tests de rapprochement figurent dans `tests/hybrid/test_plan_departures.py`.
