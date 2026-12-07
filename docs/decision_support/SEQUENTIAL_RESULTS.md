# MAIN-H4-19/20 — Première exécution en boucle fermée

**7 décembre 2026 — Développement synthétique sur CPU**

**Verdict : `DEV_IMPLEMENTED — OPERATIONAL_BENEFIT_NOT_ESTABLISHED — NO_WEIGHT_PROMOTION`.**

Le contrat, le corpus interventionnel, les ablations de GraphWorld et le banc
séquentiel sont implémentés. Deux campagnes de développement ont réellement été
exécutées. L'enrichissement des origines améliore certains contrastes prédictifs,
mais aucune amélioration de l'utilité opérationnelle n'est démontrée. Les
politiques utilisant les graphes B/C/D n'exécutent aucune action sous les seuils
de ce protocole. Ce résultat ne justifie ni leur promotion, ni le lancement
immédiat du corpus de 120 établissements.

## 1. Périmètre et preuves

La référence est reconstruite par `scripts.evaluate_latent_world --prepare-cockpit`
depuis le code public de `main`, commit
`7a4fd141754cb165c4369170d5b3c93092225130`. Ce n'est pas une lecture des poids privés
ni une vérification de la version déployée. Le présent développement fait suite à
l'accord utilisateur pour mettre en œuvre les recommandations ; les rapports
n° 26 et 27 demeurent des rapports documentaires antérieurs à ces nouvelles exécutions.

Le [protocole](SEQUENTIAL_PROTOCOL.md) et son instanciation CPU ont été écrits
avant leurs campagnes respectives. Les
[résultats GraphWorld](SEQUENTIAL_PRETRAINING_RESULTS.md) exposent l'entraînement.
Le présent bilan utilise les preuves suivantes, copiées à l'identique des sorties :

- [Manifeste du banc](evidence/sequential_policy_manifest.json) : configuration,
  empreintes des sources et artefacts, versions, temps, statut.
- [264 épisodes de politiques](evidence/sequential_policy_episodes.json).
- [Synthèse et comparaisons appariées](evidence/sequential_policy_summary.json).
- [Registres des vérifications](evidence/sequential_policy_risk_ledgers.json).
- [Diagnostic compact de calibration](evidence/sequential_calibration_diagnostics.json).

Les journaux complets, tirages et artefacts de calcul sont générés dans le
répertoire isolé `runs/h4_19_20/`. Le manifeste en conserve les empreintes. Les
checkpoints `.pt` ne sont pas ajoutés au registre du produit ; leur reconstruction
est explicitée plus bas. Les preuves synthétiques compactes sont versionnées avec
ce rapport. Aucune donnée patient ni partition historique réservée n'a été utilisée.

## 2. Ce que le code apporte

| Composant | Comportement vérifiable |
|---|---|
| `sequential_contract.py` | Chronologie à trente minutes, préfixes inchangés, actions proposées/acceptées/réalisées, engagements hérités et réservations datées, append idempotent |
| `sequential_risk.py` | Nomination figée, famille complète par unité/référence/événement, budget de couverture sur seize échéances, vérification à effectif fixé et tirages distincts |
| `sequential_data.py` | Origines réellement produites par les interventions, stocks conservés, branches appariées et mécanismes réservés à l'évaluateur |
| `interventional_coverage.py` | Support par sites distincts et nombre d'actions antérieures, avec nominations comptées avant filtrage |
| `sequential_calibration.py` | Ajustement par strate et mécanisme, exclusion de sites entiers en cross-fitting, probabilité de mélange séparée de l'enveloppe prudente |
| `sequential_pretraining.py` | B/C/D à architecture, initialisation, exemples et mises à jour comparables ; perte composée avec réencodage pour D |
| `sequential_forecast.py` | Adaptation de l'origine publique vers `ScenarioRequest`, `common_tape` et `simulate` de main, readouts réajustés pour chaque nouveau graphe |
| `benchmark_sequential_policy.py` | Décisions libres, environnement avancé par les actions réalisées, journal et continuation passive après la garde |
| `sequential_metrics.py` | Comparaisons appariées, rééchantillonnage des sites entiers, dommages de garde séparés des contrastes H4 |
| Comparateur API et cockpit | Portée explicite : comparaison d'un bulletin ; politique de garde encore non qualifiée |

Les GET du comparateur restent des lectures. Aucun appel de consultation ne crée
un engagement, une décision ou un nouveau test statistique. Les anciennes règles
de sélection et les calculs historiques H4-18 restent inchangés.

La revue croisée a notamment conduit à refuser les engagements réécrits ou
dupliqués, les journaux modifiés via des dictionnaires imbriqués, les résultats
statistiques forgés, les poids mutés après gel et les tirages réutilisés sous une
autre identité enregistrée. Elle a corrigé une fuite indirecte : les identifiants
de mécanisme de l'évaluateur ne participent plus à la graine de vérification.
À politique et artefacts identiques, deux préfixes publics identiques obtiennent
ainsi les mêmes décisions jusqu'à
leur divergence observable.

## 3. Signal prédictif : encourageant mais incomplet

Le pré-entraînement comprend huit sites d'apprentissage, quatre de sélection et
huit d'évaluation. Chaque bras consomme 200 mises à jour ; la campagne dure
25,03 secondes. Les trois recettes conservent les dimensions et interfaces de
GraphWorld. Les résultats détaillés et intervalles sont dans le
[rapport GraphWorld](SEQUENTIAL_PRETRAINING_RESULTS.md).

Après au moins deux interventions, C face à B réduit la MAE d'attente de **19,18 %**
et l'erreur de contraste d'attente de **26,43 %**. En revanche, la MAE d'occupation
augmente de **6,43 %**. Face au graphe initial A, la MAE de charge infirmière de C
augmente de **17,59 %**, principalement à cause d'un site conservé dans l'analyse.
La référence à effet d'action nul reste meilleure que C sur les contrastes
d'attente et d'occupation. D apporte peu de gain supplémentaire face à C.

Le bootstrap descriptif par sites donne pour C moins B une différence de MAE
d'attente de −0,347 patient, avec intervalle [−0,993 ; +0,003]. La taille du panel,
l'unique graine et les comparaisons exploratoires interdisent d'en faire une
preuve confirmatoire de supériorité générale.

## 4. Support de calibration et politique libre

Deux corpus de **768 nominations chacun**, sur huit sites et trois mécanismes,
comparent deux épisodes naturels à un épisode naturel plus un épisode
exploratoire interventionnel. Les quatre folds réservent chacun deux sites et
ajustent sur les six autres. Aucun groupe ne fait avancer ses trajectoires avec
un calibrateur ajusté sur ses propres résultats.

Le corpus naturel n'a aucune nomination après action. Le corpus enrichi en a
**360**, toutes suffisamment couvertes au sens du seuil de six sites distincts
par mécanisme/échéance/première ou nouvelle décision dans cette procédure OOF.
Ce support est celui d'une strate ; il ne démontre pas une couverture locale
de tous les états et actions.

Appliquer le modèle naturel figé à ces mêmes 360 nominations après action donne
**0/360 prises en charge** : la strate de décision n'existait pas dans sa collecte.
Ce contraste isole un défaut de support du calibrateur, sans réentraîner le graphe.

Sur ces 360 nominations après action, le Brier du succès passe du score brut
**0,127984** au prédicteur recalibré **0,080384** ; celui de la perte passe de
**0,102669** à **0,097117**. Cette comparaison porte sur les mêmes nominations.
Elle concerne des trajectoires exploratoires, pas la politique libre.

Sur les **408 cas exactement communs** aux deux corpus, le calibrateur enrichi
n'améliore pas le calibrateur naturel : le Brier succès passe de 0,130329 à
0,131202 et le Brier perte de 0,161800 à 0,162877. Comparer directement les scores
globaux des deux corpus aurait mélangé des distributions de situations différentes.

Pendant les gardes libres, les politiques calibrées disposent d'un support sur
384 nominations mais **n'exécutent aucune action**. Elles ne produisent donc
aucune nomination après intervention libre. Leur couverture de cette dernière
distribution reste non évaluée ; le résultat 360/360 ne doit pas lui être transféré.

Le diagnostic des gates précise la cause immédiate de cette abstention : sur
384 nominations, 372 ont un gain moyen prévu positif, mais aucune probabilité de
succès recalibrée n'atteint 0,65. Le maximum vaut **0,493921** pour le calibrateur
naturel, **0,472015** pour le mélange interventionnel et **0,291018** pour son
enveloppe prudente. Le seuil de succès suffit donc à bloquer toutes les actions,
même avant d'appliquer le seuil de perte.

Cette interaction mérite une révision du protocole suivant, pas une retouche
des résultats présents. Dans le mécanisme neutre, une intervention ne peut pas
produire un gain strict : le succès vrai vaut zéro. Un mélange égal des trois
mécanismes a donc un plafond théorique de 2/3 pour cet événement, tandis que son
minimum robuste idéal vaut zéro. Exiger 0,65 du mélange est particulièrement
contraignant. Le support de calibration et la règle de décision sont deux
problèmes distincts.

## 5. Résultats de garde : aucune promotion justifiée

Huit établissements, trois mécanismes, une garde par cellule, onze bras :
**24 gardes par bras et 264 trajectoires au total**. Les mêmes initialisations et
innovations exogènes sont appariées entre bras. Chaque garde comprend seize
décisions, puis quatre heures sans nouvel ajout. Les trois niveaux de pression
sont répartis entre sites ; ils ne sont pas entièrement croisés avec chaque site.
Les 264 trajectoires ne représentent pas 264 établissements indépendants.

Un gain positif signifie une réduction d'attente face au maintien initial.
Les moyennes incluent toutes les abstentions. Les intervalles sont descriptifs,
par bootstrap des huit sites, sans correction de comparaisons multiples.

| Politique | Interventions, sur 384 échéances sauf fixe | Gain moyen H8, patients·minutes | Gain moyen H8 + prolongation H4 | Gardes avec forte perte H8 |
|---|---:|---:|---:|---:|
| Maintien des engagements | 0 | 0 | 0 | 0/24 |
| Plan fixé à l'origine | 0 sur 24 nominations initiales | 0 | 0 | 0/24 |
| Replanification brute, référence reconstruite | 4 | −21,875 | −33,125 | 1/24 |
| Calibration naturelle | 0 | 0 | 0 | 0/24 |
| Calibration interventionnelle, mélange prédictif | 0 | 0 | 0 | 0/24 |
| Calibration interventionnelle, enveloppe prudente | 0 | 0 | 0 | 0/24 |
| Replanification brute + vérification séquentielle | 3 | −21,875 | −33,125 | 1/24 |
| Physique/statistique sans latent | 0 | 0 | 0 | 0/24 |
| Graphe B, readouts réajustés | 0 | 0 | 0 | 0/24 |
| Graphe C, readouts réajustés | 0 | 0 | 0 | 0/24 |
| Graphe D, readouts réajustés | 0 | 0 | 0 | 0/24 |

Pour les deux bras actifs, l'intervalle de gain moyen H8 vaut
**[−65,625 ; 0]** ; sur douze heures, **[−99,375 ; 0]**. Le dommage unitaire maximal
observé est **915 patients·minutes à H8**, et **1 635 sur douze heures**. Il survient
au site 30303 dans le mécanisme standard. Aucun site ni événement n'est exclu.

Les bras sans action ne sont pas déclarés supérieurs : ils n'apportent aucun
bénéfice au maintien. Leurs zéros observés ne bornent pas un risque futur. Les
fractions d'événements constantes ne reçoivent pas un faux intervalle [0 ; 0].
Le gain nul face au maintien est ici une identité des trajectoires du panel.

Le succès brut maximal vaut **0,5625 pour B/C/D**, et **0,625 sans latent** : le
seuil de 0,65 explique également l'abstention de ces quatre bras. Cette politique
ne permet donc pas de départager leur qualité décisionnelle sur ce panel.

### Ce qu'a fait la vérification séquentielle

Quatre vérifications finales sont exécutées ; trois passent et une conduit à
l'abstention. Sur la vérification rejetée, cinq dépassements sur 64 donnent une
borne locale de **23,93 %**, supérieure au seuil exploratoire de 20 %. Sur le
préfixe initial commun aux trois mécanismes, une unité a un dépassement sur 64,
avec borne de **13,91 %** ; les trois décisions sont donc acceptées.

L'allocation maximale effectivement consommée par une garde est **0,00625** sur
un budget prévu de 0,05. Le budget statistique n'est pas une probabilité de
dommage. Les bornes visent chaque unité, avec couverture simultanée sur la garde,
et non la probabilité de l'union des dommages ou le dommage cumulé de la politique.
Cette couverture concerne les probabilités du simulateur de prévision, sous
indépendance conditionnelle des nouveaux tirages. Elle ne s'étend pas aux
probabilités de l'environnement évaluateur ou d'un hôpital réel.

Un dommage observé après une action acceptée ne contredit pas une borne de risque
non nulle. Ce petit panel ne permet pas de distinguer occurrence autorisée par le
risque résiduel et erreur du modèle de simulation. Il montre en revanche que le
filtre supplémentaire n'a pas amélioré l'utilité observée sur cette campagne.

Le compteur `local_harm_executed` désigne la cible rétrospective **« action retenue,
puis maintien pendant H4 »**. Il ne faut pas le lire comme un dommage réellement
cumulé sous les décisions suivantes. Les coûts H8 et H8+H4 suivent, eux, toute la
politique effectivement exécutée.

## 6. Coût mesuré et validation technique

Le banc complet dure **164,03 secondes** sur CPU, y compris réajustement des
readouts, collecte, simulation, journaux et agrégation. Il réalise 1 283 calculs
de nomination non récupérés dans le cache ; leur durée P95 observée est
**46,29 ms**. Les quatre vérifications finales, nouveaux tirages et calcul des
bornes compris, ont un P95 observé de **20,38 ms** et consomment au total 74,92 ms.

Quatre appels, dont trois sur un même préfixe public, ne constituent pas une
qualification de latence. Ces P95 ne sont pas des mesures appariées du surcoût
et ne permettent pas de valider la cible de 10 %. Le réseau, l'API servie et le
navigateur sont hors de ce chronométrage. La conservation des patients présente
une erreur maximale nulle sur tous les épisodes et leurs continuations.

Validation locale : suite hybride complète, **946 tests réussis, sept ignorés**
par les conditions des tests de navigateur et de checkout ; Ruff et mypy strict
sur le périmètre CI. Les derniers tests spécifiques de durée des métriques sont
également vérifiés. Le cockpit conserve ses tests de rendu et son build TypeScript.
La CI GitHub n'a pas été lancée : la revue automatique des autorisations a bloqué
la publication de la branche et demande un accord explicite pour transmettre ces
nouveaux fichiers au dépôt cible. Les vérifications locales ci-dessus sont
terminées ; elles ne sont pas présentées comme des résultats de CI distante.

## 7. Limites et prochaine question discriminante

Ce banc V1 ne représente que les prêts infirmiers, actuellement visibles par
GraphWorld. Les engagements de transport, nettoyage et aval disposent de contrôles
de contrat et de non-régression, mais ne sont pas des actions de ce corpus.
Le moteur reçoit un recensement agrégé et un âge de séjour proxy de quatre à huit
heures, réinstancié à chaque bulletin. Ce proxy n'est pas un suivi longitudinal
de patients synthétiques. Le générateur et les readouts ont des mécanismes
distincts mais ne constituent pas une validation causale indépendante en hôpital.

Le panel de huit sites a déjà servi au diagnostic GraphWorld ; il s'agit d'un
développement exploratoire, sans holdout final aveugle. Les mécanismes neutre et
inversé sont nouveaux pour le pré-entraînement B/C/D, mais présents dans
l'ajustement des calibrateurs. Le mélange prédictif à poids égaux n'est pas une
estimation de la fréquence de ces mécanismes dans un établissement réel.

La prochaine question porte sur la capacité à proposer des actions utiles dans
des situations réellement sensibles à ces actions. Il faudra séparer qualité
du catalogue, prédiction d'effet, représentation des séjours et règle de
sélection. Les seuils de cette campagne restent inchangés après inspection ;
un nouveau protocole devra justifier l'estimand du succès et son seuil avant
tout essai suivant. Augmenter immédiatement GraphWorld ou multiplier les mêmes
trajectoires ne répondrait pas à ces ambiguïtés.

## 8. Reproduire les campagnes

Depuis un checkout isolé, avec les dépendances épinglées du dépôt :

```bash
PYTHONPATH=src:. OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
  python -m scripts.evaluate_latent_world --prepare-cockpit
```

Exécuter ensuite la commande du [rapport de pré-entraînement](SEQUENTIAL_PRETRAINING_RESULTS.md),
puis, en adaptant `--pretraining-dir` au dossier réellement créé :

```bash
PYTHONPATH=src:. OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
  python -m scripts.benchmark_sequential_policy \
  --output runs/h4_19_20/policy_reproduction \
  --reference-checkpoint src/hospitalos/latent_world/synthetic_initial.pt \
  --reference-heads src/hospitalos/latent_world/flow_stay_weights.json \
  --pretraining-dir runs/h4_19_20/pretraining_seed9019_reproduction \
  --calibration-sites 30200,30201,30202,30203,30204,30205,30206,30207 \
  --evaluate-sites 30300,30301,30302,30303,30304,30305,30306,30307 \
  --decisions 16 --selection-samples 16 --verification-samples 64 \
  --seed 19421 --max-seconds 900
```

Les programmes refusent d'écraser une campagne existante. Les temps peuvent varier
selon l'environnement. Les sources, paramètres, partitions et artefacts sont
empreintés. Un arrêt de budget produit un statut d'échec explicite, sans promotion.
