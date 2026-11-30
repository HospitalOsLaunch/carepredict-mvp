# HospitalOS · Comparatif H-JEPA sur le prêt infirmier à quatre heures

**Décision du 29 novembre 2026.** Le moteur actuel reste la référence du cockpit. La première
variante H-JEPA obtient exactement le même gain moyen d’attente quand les deux moteurs
choisissent selon la même règle. Le critère de passage fixé avant l’essai échoue pour les trois
initialisations. Les résultats portent sur **192 gardes synthétiques et 16 sites réservés au test**.

[Protocole fixé avant le test](H4_JEPA_LOAN_PROTOCOL.md) · [Résultats et mesures par site](H4_JEPA_LOAN_RESULTS.json)

L’essai suivant compare deux règles de prêt sur le moteur du cockpit, en suivant aussi la file de patients du donneur. [Résultats sur 768 nouvelles gardes et cas pour la revue métier](H4_TWO_WARD_RULE_REVIEW.md)

## Ce qui a été mis en œuvre

La variante prédit une représentation de chaque unité toutes les 30 minutes et une
représentation de l’ensemble des unités chaque heure. Les deux niveaux échangent pendant
les quatre heures. Les cibles d’entraînement viennent d’encodeurs à moyenne mobile.
À l’inférence, seuls l’historique disponible, le graphe, les engagements et le plan candidat
entrent dans la dynamique. Le simulateur de scénarios existant porte l’incertitude sur les flux.
Cette réalisation couvre la première brique à quatre heures de la RFC.

Les deux moteurs ont été entraînés sur les mêmes trajectoires factuelles de quatre unités.
Ils ont ensuite utilisé la chaîne de prévision du cockpit, avec ses têtes de flux ajustées
pour chacun selon la même procédure. Chaque scénario part du même état. Il peut maintenir les engagements, prêter 1 ETP immédiatement pendant deux heures, ou prêter
1 ETP pour la même durée dès la prochaine demi-heure. Les projections utilisent 48 futurs
appariés par garde. Un compteur physique distinct rejoue chaque option avec les mêmes
aléas et une graine indépendante de celle des projections. Un test automatisé vérifie que
le choix natif et les coûts du banc correspondent au calcul de la fonction utilisée par le
cockpit.

## Qui bénéficie du prêt ?

Chaque variation compare le plan effectivement choisi par la méthode au maintien, sur les
**192 gardes**, y compris celles où aucun prêt n’est faisable. Les nombres d’attente sont
des moyennes en minutes-patients par garde. Un signe positif représente davantage d’attente.

| Moteur et règle de décision | Prêts immédiats / différés | Variation de l’attente du receveur | Variation de l’attente du donneur | Variation totale des deux files | Prêts avec aggravation du pic de soins en attente chez le donneur¹ |
|---|---:|---:|---:|---:|---:|
| Maintien des affectations | 0 / 0 | 0 | 0 | 0 | 0 prêt |
| Règle de marge d’effectif | 34 / 3 | −3,13 | +8,20 | +5,08 | 2 sur 37 |
| Moteur actuel, objectif natif d’attente totale | 14 / 18 | −6,09 | +3,75 | −2,34 | 0 sur 32 |
| Moteur actuel, priorité au receveur et plafond de risque donneur | 62 / 56 | −14,14 | +26,64 | +12,50 | 2 sur 118 |
| H-JEPA, même priorité et même plafond | 63 / 55 | −14,14 | +26,64 | +12,50 | 2 sur 118 |

¹ Aggravation définie avant le test comme une hausse de **plus de 15 minutes** du pic de
soins infirmiers en attente, par rapport au maintien dans la même garde simulée. Le cap
de sélection de 20 % porte sur la probabilité prévue de cet événement. Le plancher
expérimental de 2 ETP est contrôlé séparément sur les intervalles exacts de chaque prêt.
Les 155 options écartées sur 384 rendent compte des contraintes d’effectif. Il reste 118
gardes avec au moins un prêt faisable. 84 gardes ont un engagement déjà confirmé.
Aucun des plans choisis n’aggrave un franchissement du plancher.

**Comparaison principale.** Sous la même règle, H-JEPA change l’horaire choisi dans une
seule garde sur 192. Ce changement donne le même résultat d’attente dans le monde simulé
réalisé. Le gain additionnel est de **0,00 minute-patient** face au moteur actuel
(IC 95 % apparié de 0 à 0 sur ces sites) et de **11,02** face à la règle de marge
(IC de 5,15 à 17,73). La condition de supériorité sur les deux références échoue.
La fréquence d’aggravation du pic de soins est de 2/192, soit 1,04 % des gardes
(IC de 0 à 2,60 %), ou 1,69 % des prêts. Elle passe le seuil expérimental fixé à 5 %
des gardes. Les seuils restent à définir avec les cadres pour un usage réel.

**Déplacement de l’attente.** La règle donnant priorité au receveur économise 14,14
minutes-patients chez lui et en ajoute 26,64 chez le donneur. L’augmentation globale est
de **12,50 minutes-patients par garde** (IC de +0,08 à +27,58). La règle native du cockpit
réduit en moyenne l’attente globale de 2,34 minutes-patients dans ce test, avec un
intervalle compatible avec un effet nul (de −0,47 à +5,78 minutes-patients économisées).
Le pic de charge infirmière et la file des patients du donneur sont deux mesures distinctes.

## Que prévoit le modèle ?

Erreurs absolues moyennes sur les huit échéances des scénarios de maintien. Les sorties
directes de la dynamique ont été examinées **après** la comparaison principale, sur les
mêmes sites, pour comprendre la quasi-égalité en sortie du cockpit.

| Prévision | File du receveur, patients | Stock de soins en attente du donneur, minutes |
|---|---:|---:|
| Dernière observation connue | 5,545 | 36,676 |
| Dynamique actuelle, sortie directe | 5,717 | 40,533 |
| H-JEPA, sortie directe | 5,581 | 38,647 |
| Chaîne complète du cockpit, dynamique actuelle | 1,965 | 14,245 |
| Chaîne complète du cockpit, H-JEPA | 1,964 | 14,261 |

En sortie directe, la variante réduit l’erreur de 0,137 patient (IC de 0,043 à 0,290)
et de 1,89 minute de soins (IC de 1,12 à 2,66) face à la dynamique actuelle. La persistance
obtient aussi des erreurs légèrement inférieures aux deux modèles bruts sur ce test de
transfert. En sortie complète, la variation de l’erreur par rapport au cockpit est
de −0,00015 patient (IC de −0,00045 à +0,00011) et de +0,017 minute de soins
(IC de +0,007 à +0,027). Pour l’effet du prêt sur l’attente du receveur, l’erreur du
contraste estimé atteint 25,35 minutes-patients pour H-JEPA et 25,34 pour le moteur actuel.
La variante a un score de Brier de 0,02066 sur le risque d’aggravation du pic de soins
du donneur contre 0,02069 pour le moteur actuel, sur les options de prêt admissibles.

Le code du cockpit transmet la charge infirmière prévue aux têtes d’admission et de charge.
C’est la seule des trois sorties de la dynamique latente que ces têtes utilisent. Les arrivées, le recensement,
les sorties des séjours et la disponibilité du personnel alimentent aussi le calcul.
Cela offre une explication à la faible différence observée après assemblage. Les deux
initialisations supplémentaires et les variantes retirant les messages inter-unités ou les
engagements de la transition latente obtiennent le même gain moyen d’attente sous la règle
commune. Les règles physiques continuent de voir les engagements dans tous les essais.

[Calcul des scénarios du cockpit](../../src/hospitalos/latent_world/scenarios.py) · [Variante H-JEPA](../../src/hospitalos/latent_world/jepa.py)

## Conséquence pour l’architecture

Le test donne un NO-GO pour promouvoir cette variante dans le cockpit ou la passer en
observation hospitalière sur la foi de ces résultats. Pour réexaminer la brique, il faudra
mesurer sa contribution à une sortie réellement utilisée pour choisir le prêt, puis vérifier
sur de nouveaux sites l’attente des deux unités et le risque de charge du donneur. La
planification à plusieurs jours reste une hypothèse de la RFC.

Cette étude porte sur des relevés disponibles à la décision, un seul type de ressource,
une paire d’unités et un résultat simulé par plan et par garde. Le simulateur d’entraînement
neuronal et le compteur de test diffèrent. Les têtes de flux partagent cependant la famille
de simulation du test. Les intervalles rééchantillonnent les sites, avec 3 000 tirages.
Ils décrivent la variabilité de cette cohorte synthétique. Aucune garde hospitalière réelle
n’est entrée dans cet essai.

## Reproduction

Exécution sur CPU avec Python 3.12.14, PyTorch 2.15.0+cpu, NumPy 2.3.5 et SciPy 1.17.0.
Les commandes suivantes se lancent à la racine du dépôt dans son environnement Python.

```bash
export PYTHONPATH=src:.
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
python -m scripts.evaluate_latent_world --prepare-cockpit
python -m scripts.latent_jepa_training --output-dir /tmp/h4-jepa-models --workers 3
python -m scripts.latent_jepa_loan --models-dir /tmp/h4-jepa-models --workers 4 --output /tmp/h4-jepa-results.json
python -m pytest -q tests/hybrid/test_latent_jepa_loan.py
```

Les poids expérimentaux sont reconstruits localement. Le calcul du cockpit continue à charger
ses poids habituels. Le rapport JSON conserve les métriques appariées, les décisions, les
variantes et les moyennes par site.
