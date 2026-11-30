# Quand le lit sorti devient-il disponible ?

**Décision du 29 novembre 2026.** Dans cette branche du cockpit, utiliser un inventaire de bionettoyage daté lorsqu’il est fourni. Garder la charge de soins comme sortie neuronale par défaut pour le calcul des flux. Le couplage des trois sorties, le réseau entraîné sur les écarts entre actions et l’horizon de huit heures sont accessibles en simulation. Les deux essais ci-dessous portent sur 512 gardes de 64 sites synthétiques distincts. Le bénéfice en établissement reste à établir.

## Les lits et les décisions

L’évaluation des recommandations livrées utilise désormais les plans exécutables à l’émission, les tolérances par unité et la relecture de chaque archive. Les deux essais ci-dessous caractérisent le modèle sur un menu fixé à l’instant de décision. Le chiffre de 32,21 minutes-patients se rapporte à ce menu. [Protocole opérationnel et résultats](LATENT_ISSUED_PLANS.md)

À chaque demi-heure, chaque lit appartient à un seul stock, occupé, en attente ou en cours de bionettoyage, ou prêt à recevoir un patient. Un départ déplace le lit dans la file de nettoyage. Les équipes communes aux unités terminent leurs interventions en cours avant de choisir leur tâche suivante. Par défaut, elles prennent le lit en attente depuis le plus longtemps. Une priorité change cette sélection lorsqu’une équipe se libère. La simulation conserve les horaires de fin estimés des interventions commencées et la priorité déjà confirmée. Un plan peut modifier cette priorité pour une fenêtre précise, y compris en combinaison avec un prêt infirmier.

Le cockpit affiche les stocks observés, leurs trajectoires projetées et la probabilité par unité d’avoir simultanément une file de patients, des lits au nettoyage et aucun lit prêt. Cette probabilité décrit une coïncidence de conditions. Plusieurs causes de retard peuvent coexister. Une demande antérieure sans inventaire de bionettoyage utilise l’hypothèse historique de disponibilité immédiate.

### Premier essai · 256 gardes, 32 sites

| Mesure à quatre heures | Moteur historique | Bionettoyage avec la charge seule | Bionettoyage avec les trois sorties |
| --- | ---: | ---: | ---: |
| Erreur absolue sur les lits prêts, en lits par unité et demi-heure, sous maintien | 1,41 | **0,66** | 0,66 |
| Erreur absolue sur la file, en patients par unité et demi-heure, sous maintien | 2,31 | **2,15** | 2,15 |
| Erreur absolue sur l’effet des actions, en minutes-patients | 34,13 | **20,92** | 21,03 |
| Attente totale évitée par le plan retenu face au maintien, en minutes-patients par garde | 4,47 | **36,68** | 36,37 |

Le bionettoyage réduit l’erreur sur les lits prêts de **0,76 lit**, IC 95 % de **0,58 à 0,94**. En gardant exactement les mêmes coefficients de flux pour le comparateur à disponibilité immédiate, le gain reste de 0,75 lit, IC de 0,57 à 0,93. Avec le menu enrichi, le plan choisi économise en moyenne **32,21 minutes-patients de plus** que le plan de l’ancien moteur (IC de 21,42 à 43,40). Ce dernier résultat comprend l’accès à une nouvelle famille d’actions.

Les deux régressions d’admission et de charge peuvent maintenant recevoir la prévision de file, d’occupation et de charge du graphe. Les régressions ont été réajustées sur les mêmes trajectoires dans les trois variantes, y compris celle qui masque toutes les sorties neuronales. Ajouter directement la file et l’occupation change **17 décisions sur 256**. L’erreur sur l’effet des actions augmente de 0,11 minute-patient en moyenne face à la charge seule (IC de −0,16 à +0,43). Le critère de promotion échoue.

[Protocole du premier essai](LATENT_BED_TURNOVER_PROTOCOL.md) · [Mesures complètes et résultats par site](LATENT_BED_TURNOVER_RESULTS.json)

### Deuxième essai · 256 autres gardes, 32 autres sites

Un réseau récurrent de 12 dimensions apprend, pour chaque unité, une correction de la probabilité d’admission et de la charge de soins. Chaque trajectoire échantillonnée a son propre état récurrent. Les stocks de lits, les contraintes de capacité et les affectations continuent de s’appliquer. L’entraînement combine l’erreur d’admission, de charge, de file et l’erreur sur **la différence d’attente entre plans**. Les simulations appariées utilisées à l’entraînement ne sont accessibles qu’en recherche. Le graphe d’origine est gelé. Le réseau témoin a la même taille, les mêmes paramètres initiaux et les mêmes exemples, avec les trois sorties du graphe masquées à l’entraînement et à l’inférence.

| Mesure | Référence avec charge seule | Réseau récurrent sans sorties du graphe | Réseau récurrent avec les trois sorties |
| --- | ---: | ---: | ---: |
| Erreur d’effet des actions, en minutes-patients | 23,15 | 23,27 | **23,08** |
| Attente totale évitée face au maintien, en minutes-patients par garde | 28,55 | 28,59 | **29,21** |

Le réseau complet change **31 choix sur 256** face à la référence et 29 face à son jumeau masqué. Il réduit l’erreur d’effet de 0,07 minute-patient face à la référence (IC de −0,68 à +0,82, exprimé en gain) et de 0,20 face au jumeau (IC de −0,25 à +0,68). Le gain moyen sur les décisions atteint **0,66 minute-patient par garde**, IC de **−0,10 à +1,52**, face à la référence. Aucun des trois critères du protocole ne permet la promotion. Dans le compteur synthétique, les admissions dépendent déjà fortement du personnel et de la charge observés, et directement du nombre de lits prêts. Le bénéfice supplémentaire d’une représentation apprise peut donc être faible sur cette tâche.

[Protocole complémentaire](LATENT_ACTION_FLOW_PROTOCOL.md) · [Résultats sur la cohorte indépendante](LATENT_ACTION_FLOW_RESULTS.json)

### Horizon de huit heures

Avec un bulletin de seize créneaux, le cockpit peut simuler une garde de huit heures, y compris une intervention commençant après la quatrième heure. Pour un même plan, les quatre premières heures reproduisent les mêmes tirages et les mêmes trajectoires que le calcul H4, y compris lors d’une réception tardive du relevé.

Sur les 256 gardes du premier essai, entre H4 et H8 sous maintien, l’erreur du réglage de référence atteint **0,58 lit prêt** contre **1,85** en prolongeant la dernière observation. Pour la file, elle atteint **4,23 patients** contre **19,25**. Cette évaluation concerne les prévisions sous maintien. L’intérêt de choisir une intervention tardive reste à mesurer. La fenêtre H4 reste sélectionnée à l’ouverture du cockpit.

## Rejouer depuis le cockpit

Ouvrir **Dynamique apprise**. Dans la garde synthétique, activer **Tenir compte du bionettoyage**, sélectionner une unité dans **Priorité de bionettoyage à comparer**, puis choisir le plan dans **Plan affiché**. Les colonnes *Lits à nettoyer ou en cours* et *Lits prêts* montrent l’effet à chaque demi-heure. Le sélecteur de sorties neuronales permet de comparer les variantes. L’API de scénarios conserve son point d’entrée en direct et en rejeu. Les prévisions archivées conservent leur réponse d’origine.

Le champ facultatif `bed_turnover` apporte l’heure du recensement et de sa réception, le nombre d’équipes partagées, une durée de nettoyage déclarée par unité et les lits au nettoyage. Pour un lit en cours, il faut son heure de début et son heure de fin prévue. La priorité confirmée a une fenêtre absolue et une date de disponibilité. Une nouvelle priorité dans un scénario utilise `plans[].cleaning_priority`. Les autres champs facultatifs sont `horizon_hours` (4 ou 8) et `flow_readout`, avec les valeurs `work_only`, `full_state`, `no_latent`, `action_state` et `action_observed`. Les demandes existantes gardent leurs calculs historiques.

À 10 h, heure de Paris, dans la garde de démonstration à quatre unités, une seule équipe intervient. U2 dispose de neuf lits occupés, deux lits au nettoyage et deux lits prêts. En demandant explicitement une priorité en U2 de 10 h à midi, sur les 48 futurs du cockpit avec le réglage de référence, l’attente prévue diminue de 88,44 minutes-patients en U2 et augmente de 13,44 en U0 et de 4,69 en U1. L’effet prévu pour les quatre unités est un gain net de 70,31 minutes-patients face au maintien. Cette garde illustre une projection du cockpit et ne contribue à aucun des deux jeux de test.

## Conditions et reproduction

Les intervalles à 95 % rééchantillonnent 3 000 fois les sites entiers. Chaque garde utilise 32 futurs prévisionnels et quatre futurs d’évaluation indépendants du moteur. Les aléas sont appariés entre actions. Le compteur libère les lits à des instants variables à l’intérieur des créneaux et tire une durée propre à chaque tâche. Le cockpit reçoit une durée nominale par unité et inscrit les nouvelles sorties au terme du créneau observé. Les nouvelles durées de nettoyage ne sont pas apprises sur des interventions hospitalières. Le menu explore les prêts infirmiers et le bionettoyage. Transport et aval SMR ne figurent pas dans ce modèle d’action.

Les protocoles précèdent l’ouverture de chacune des deux cohortes. Une vérification de compatibilité a conduit à reprendre les tirages de la seconde moitié de H8 pour conserver le préfixe H4 à l’identique. La réexécution du premier essai a reproduit tous les choix, mesures et intervalles H4 à l’identique.

Les deux fichiers de poids générés ont été reproduits à l’octet près et la seconde cohorte a donné un JSON identique lors d’une nouvelle exécution. Sur une demande historique de démonstration, les trajectoires, les risques, les gains, les choix et les durées de séjour sont identiques à ceux de `main` pour des retards de réception de 0, 7 et 35 minutes. Le navigateur a exercé le cockpit avec l’API locale réelle, un plan de nettoyage, les deux horizons, le réseau récurrent et la relecture de l’archive.

```bash
export PYTHONPATH=src:.
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
python -m scripts.evaluate_latent_world --prepare-cockpit
python -m scripts.latent_bed_turnover_benchmark --workers 4 --output /tmp/bed-turnover.json
python -m scripts.latent_bed_turnover_benchmark --paired-training --workers 4 --output /tmp/action-flow.json
python -m pytest -q tests/hybrid/test_latent_bed_turnover.py
```
