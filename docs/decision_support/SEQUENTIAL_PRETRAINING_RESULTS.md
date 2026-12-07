# MAIN-H4-20 — Résultats du pré-entraînement séquentiel

**7 décembre 2026 · graine 9019 · développement synthétique sur CPU**

Les rapports scientifiques n° 26 et 27 documentaient une inspection et une
proposition expérimentale. Le présent document consigne un entraînement et une
évaluation CPU effectivement exécutés dans le nouveau mandat utilisateur. Il
porte sur la composante GraphWorld et les prêts infirmiers. Aucune validation
hospitalière ni promotion automatique de poids n'en découle.

## Sources et configuration vérifiées

Sources : [résultats complets](evidence/sequential_pretraining_results.json),
[manifeste](evidence/sequential_pretraining_manifest.json),
[intervalles par sites](evidence/sequential_pretraining_site_intervals.json).
Le SHA-256 des résultats correspond à celui du manifeste.

| Partition | Sites | Transitions |
|---|---:|---:|
| Apprentissage B, origines naturelles avec actions isolées | 8 | 128 |
| Apprentissage C/D, origines après interventions | 8 | 128 |
| Sélection commune | 4 | 64 |
| Évaluation commune | 8 | 128 |

Chaque site fournit une garde de seize décisions à trente minutes. Les branches
H4 et les origines successives sont dépendantes. Les 128 transitions ne sont pas
128 observations indépendantes. Les graphes B/C/D partent du même checkpoint de
développement reconstruit avec la recette publique de main, conservent son
architecture et reçoivent chacun **200 mises à jour**, par lots de 16 couples de
décisions, soit **6 400 présentations de transitions appariées**. Le temps total
est **25,03 s**, dont environ cinq secondes d'optimisation par bras. Le budget de
300 s n'a pas été atteint.

Le meilleur checkpoint selon l'objectif H4 commun, sur les quatre sites de
sélection, est retenu à l'étape **60 pour B**, **160 pour C et D**. Cela ne change
pas le budget d'optimisation consommé. A désigne le checkpoint initial fourni ;
la version effectivement déployée n'est pas vérifiée par cette expérience.

## Bras et mesures

- **A** : checkpoint initial gelé.
- **B** : origines avancées naturellement, avec branches locales action/contrôle
  supervisées (`mode="paired"`). Les actions restent donc présentes à l'apprentissage.
- **C** : même budget, mais actions appliquées dans l'environnement pour produire
  les origines suivantes ; objectif H4 factuel et de contraste inchangé.
- **D** : même corpus que C, plus une perte composée à deux décisions.
- **Persistance** : état courant prolongé et effet d'action nul, contrôle simple.

Les erreurs sont calculées sur le même panel, indépendamment de la sélection
ultérieure des actions, puis moyennées avec un poids égal par établissement.
Le contraste compare l'effet action/maintien prédit à son effet synthétique
apparié. Aucun Brier n'est déduit des moyennes d'état de GraphWorld.

## Après au moins deux interventions

Cette strate contient **111 transitions réparties sur les huit sites**.

### Erreurs factuelles H4

| Modèle | Attente, patients | Occupation, lits | Charge infirmière restante, minutes |
|---|---:|---:|---:|
| A | 1,51221 | 1,70996 | 17,36972 |
| B | 1,81071 | 1,55606 | 22,20502 |
| C | 1,46333 | 1,65605 | 20,42579 |
| D | 1,45846 | 1,66031 | 20,24065 |
| Persistance | 1,59935 | 1,70898 | 21,10578 |

### Erreurs des contrastes H4

| Modèle | Attente, patients | Occupation, lits | Charge, minutes |
|---|---:|---:|---:|
| A | 0,12171 | 0,17175 | 1,30791 |
| B | 0,11748 | 0,15222 | 1,23078 |
| C | 0,08643 | 0,14851 | 0,95551 |
| D | 0,08680 | 0,14883 | 0,95582 |
| Persistance, effet nul | 0,07087 | 0,12620 | 1,20425 |

**C contre B :** l'erreur factuelle d'attente baisse de **19,18 %** et celle de
charge de **8,01 %**, mais l'erreur d'occupation augmente de **6,43 %**. Les erreurs
de contraste baissent de **26,43 % / 2,44 % / 22,37 %**, respectivement pour
l'attente, l'occupation et la charge.

**C contre A :** les erreurs factuelles d'attente et d'occupation baissent de
**3,23 % et 3,15 %**, mais celle de charge augmente de **17,59 %**. Les contrastes
s'améliorent de **28,99 % / 13,53 % / 26,94 %**.

**D contre C :** l'attente factuelle baisse de **0,33 %**, la charge de **0,91 %**,
et l'occupation se dégrade de **0,26 %**. Les trois erreurs de contraste augmentent
légèrement : **0,43 % / 0,22 % / 0,03 %**.

Le contrôle à effet nul conserve une erreur de contraste inférieure à C et D
pour l'attente et l'occupation. Améliorer le réseau initial ne suffit donc pas à
établir que les effets appris dépassent cette référence simple sur ce panel.

## Passage à la deuxième décision

La perte composée remplace les trois canaux physiques du dernier frame suivant
par la première prédiction, réencode cet historique, puis prédit les branches de
la deuxième décision. Le gradient traverse cette frontière. Les arrivées et le
staffing observés à cette deuxième décision restent disponibles : ce score ne
prétend pas les prédire depuis le premier instant.

Après au moins deux actions antérieures, les erreurs de ce rollout sont :

| Modèle | MAE attente | MAE occupation | MAE charge | Contraste attente | Contraste occupation | Contraste charge |
|---|---:|---:|---:|---:|---:|---:|
| A | 1,73150 | 1,85257 | 20,60105 | 0,12659 | 0,17518 | 1,33332 |
| B | 2,14619 | 1,61102 | 26,24001 | 0,11670 | 0,15389 | 1,18039 |
| C | 1,70034 | 1,70011 | 23,10694 | 0,09205 | 0,14852 | 0,98870 |
| D | 1,67671 | 1,70430 | 22,76001 | 0,09187 | 0,14905 | 0,98407 |

D réduit l'erreur d'attente de **1,39 %** et celle de charge de **1,50 %** face à C.
Son erreur de charge reste **10,48 % supérieure à A**. Ce rollout conditionnel à
deux décisions ne mesure pas l'utilité d'une politique complète sur huit heures.

## Hétérogénéité et intervalles descriptifs

Le site **30307** porte une forte dégradation de charge : **100,45 minutes pour A
contre 129,96 pour C**, soit **+29,51 minutes**. C améliore les sept autres sites
sur cette métrique, sans compenser cette dégradation dans la moyenne. Ce site
est conservé dans tous les résultats.

Bootstrap apparié par établissement : **1 000 réplications, graine 20261207**,
intervalles percentile à 95 %, calculés après inspection. Une différence
négative signifie moins d'erreur pour C.

| Comparaison, strate ≥2 | Différence moyenne | Intervalle descriptif à 95 % |
|---|---:|---:|
| C − B, MAE attente | −0,34738 patient | [−0,99331 ; +0,00341] |
| C − B, erreur de contraste attente | −0,03105 patient | [−0,07747 ; −0,00456] |
| C − A, MAE charge | +3,05606 minutes | [−0,85616 ; +10,65855] |

Ces intervalles ne disposent ni d'une puissance confirmatoire établie, ni d'une
correction des comparaisons multiples. Ils ne bornent aucun risque de politique.
Ils restent conditionnels à une graine d'entraînement et à ce petit panel.

## Reproduction

Avec les dépendances du manifeste et le même checkpoint initial :

```bash
PYTHONPATH=src:. python -m scripts.sequential_pretraining \
  --output runs/h4_19_20/pretraining_seed9019_reproduction \
  --initial-checkpoint src/hospitalos/latent_world/synthetic_initial.pt \
  --train-sites 30000,30001,30002,30003,30004,30005,30006,30007 \
  --select-sites 30100,30101,30102,30103 \
  --evaluate-sites 30300,30301,30302,30303,30304,30305,30306,30307 \
  --episodes-per-site 1 --decisions 16 --updates 200 --batch-size 16 \
  --seed 9019 --sequence-weight 0.5 --max-seconds 300
```

Les valeurs implicites sont `contrast=1`, `learning_rate=0.001` et `threads=1`.
Les readouts dépendants ne sont pas réajustés dans ce run GraphWorld. Leur
réajustement et l'évaluation des politiques relèvent du banc séparé. Les
[résultats de politiques](SEQUENTIAL_RESULTS.md) sont désormais disponibles ; les
erreurs prédictives ci-dessus ne sont pas des patients-minutes d'attente évitées en exploitation.
