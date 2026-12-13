# Jumeau numérique dynamique et apprentissage contrefactuel hybride RL + SDPO

Statut : `PROTOTYPE_UNVALIDATED` · recherche hors ligne · **aucune donnée réelle n'a été traitée dans
ce dépôt**. Les résultats ci-dessous viennent d'un export synthétique « de substitution »
(`demo_export.py`) qui imite la forme d'une extraction partenaire de niveau B. Le module n'émet
aucune commande et ne prend aucune décision clinique.

Code : `src/hospitalos/twin/` · tests : `tests/twin/` · CI : `.github/workflows/digital-twin.yml`.

## Objectif

Entraîner une politique d'aide à la décision (lits, aval, hébergement) à raisonner en
**contrefactuel** : « que se serait-il passé si, à cette heure, on avait fait *a* plutôt que
rien ? ». Le raisonnement repose sur un jumeau numérique ancré dans des séjours réels pseudonymisés,
puis augmentés. La politique distillée n'a plus besoin du jumeau au moment de la décision.

## Chaîne

```
export séjours (enclave partenaire, niveau B de la note E2)
  └─ contract.py       contrat fermé : colonnes minimales, fuseau obligatoire, rejets comptés par motif
  └─ pseudonymize.py   HMAC-SHA256 à clé secrète, arrondi à l'heure, décalage secret en semaines entières,
                       fusion des destinations < k, retrait des unités < k
  └─ calibrate.py      abduction : terme exogène de chaque séjour ; calibration agrégée (cellules ≥ k)
  └─ augment.py        rejeu exact · bootstrap par semaines observées · génération depuis les agrégats
                       + perturbations explicites (épidémie, crise d'aval, fermeture de lits, bruit de durée)
  └─ env.py            jumeau horaire structurel, nombres aléatoires communs, branches clonées
  └─ sdpo.py           hybride RL + SDPO : indices privilégiés → professeur → distillation dans l'élève
  └─ evaluate.py       fidélité, comparaison appariée, alignement contrefactuel, oracle du jumeau
  └─ pipeline.py       découpage temporel, entraînement des variantes, rapport
```

```bash
# Démonstration complète sur l'export de substitution (clé jetable)
PYTHONPATH=src python -m hospitalos.twin demo --workdir runs/twin-demo

# Sur un export réel, dans l'enclave
PYTHONPATH=src python -m hospitalos.twin pseudonymize --stays sejours.csv --capacity capacite.csv \
    --key-file /chemin/enclave/cle.bin --site-label <site> --output pseudo/
PYTHONPATH=src python -m hospitalos.twin train --input pseudo/ --output resultats/
PYTHONPATH=src python -m hospitalos.twin calibrate --input pseudo/ --output calibration.json
```

`train` refuse un export dont les identifiants ne sont pas des pseudonymes à clé (`S-…`, `U-…`).

## Contrat d'entrée (niveau B, mouvements au séjour)

`sejours.csv` : `sejour_id, uf_demandee, uf_accueil, provenance {urgences, programme, transfert},
heure_arrivee, heure_admission, heure_sortie, destination {domicile, smr, had, ehpad, autre_etab,
deces, autre}`, et en option `heure_decision_sortie`. `capacite.csv` : `uf, lits_armes`.
Horodatages ISO 8601 avec fuseau. Toute autre colonne est refusée (minimisation), de même que les
noms évoquant une identité ou du texte libre (`forbidden_column`, partagé avec le contrat hybride).
Une ligne invalide est rejetée et comptée par motif fixe ; sa valeur n'est jamais recopiée.

## Pseudonymisation : garanties et limites

| Mesure | Effet |
|---|---|
| Jetons HMAC-SHA256 (clé ≥ 32 octets, jamais écrite) | Séjours et unités non reliables sans la clé ; même clé ⇒ mêmes jetons |
| Arrondi à l'heure | Supprime les minutes, souvent discriminantes |
| Décalage secret de ±26 semaines entières par site | Dates calendaires masquées ; jour de semaine et heure conservés |
| Destinations < k (5) fusionnées en `autre` ; unités < k retirées | Limite les modalités rares |
| Calibration : taux et quantiles tronqués (2,5–97,5 %) sur cellules ≥ k, sinon mise en commun | Seul fichier destiné à pouvoir sortir de l'enclave, sous la règle des petits effectifs du partenaire |

**Limites** : des données pseudonymisées restent des données personnelles de santé (RGPD). Le
traitement se fait dans l'enclave du partenaire, sous MR-004 ou autorisation, avec analyse d'impact
(note de cadrage E2). La saisonnalité annuelle est décalée d'au plus six mois. Un séjour très long ou
une combinaison rare (unité, provenance, durée) reste un quasi-identifiant : la pseudonymisation
réduit l'exposition, elle n'anonymise pas.

## Modèle causal du jumeau

Modèle structurel horaire :

- **exogène U** (fixé avant toute simulation) : arrivées avec provenance et unité demandée, durée
  clinique (admission → décision médicale de sortie), destination, délai d'aval observé en pratique
  habituelle, un tirage uniforme par patient pour l'effet incertain d'une action, capacité par unité
  et par heure ;
- **endogène V** : file d'attente, recensement, unité d'accueil, sorties, hébergements,
  déprogrammations ;
- **pratique habituelle intégrée** : placement FIFO dans l'unité demandée, hébergement dans l'unité
  la plus libre après `outlier_after_h` heures (ajusté sur la médiane observée des hébergements),
  admission programmée annulée faute de lit.

Les trois étapes de Pearl : **abduction** — pour un séjour observé, les termes exogènes sont lus
dans les données (rejeu exact) ; **action** — on modifie la décision à l'heure *t* sur un état
cloné ; **prédiction** — on déroule le jumeau avec les mêmes tirages. Les écarts entre branches sont
donc des contrefactuels du jumeau sans bruit d'échantillonnage.

Actions (une par heure, ou rien) : `accelerer_aval(u)` (anticiper ou accélérer la demande d'aval
d'un patient de l'unité *u*, budget quotidien), `ouvrir_lit(u)` (lit supplémentaire 24 h, plafonné),
`heberger(u)` (placer tout de suite en *u* le plus ancien patient en attente d'une autre unité).
Récompense : − (attente lit en patient-heures + 2 × hébergements + 4 × déprogrammations
+ 0,4 × lits supplémentaires-heure + 0,5 × accélération d'aval). Ces poids sont des choix de
recherche, à fixer avec les équipes.

**Ce qui n'est pas identifié par les données** : l'effet des actions (24 h gagnées sur l'aval avec
une probabilité 0,6, surcoût de durée de 15 % pour un patient hébergé…) est une **hypothèse**
déclarée dans `TwinConfig`. Des séjours observés sans trace des interventions ne permettent pas de
l'estimer. Le délai d'aval « observé » est traité comme exogène alors qu'il dépend en partie de
l'organisation. Les annulations d'admissions programmées n'apparaissent pas dans des données de
séjour : la demande programmée est sous-estimée.

## Hybride RL + SDPO

Références : Hübotter et al., *Reinforcement Learning via Self-Distillation*, arXiv:2601.20802
(SDPO, https://self-distillation.github.io/SDPO) ; Liu et al., *Restoring the Sweet Spot:
Pass-Rate Weighted Self-Distillation*, arXiv:2605.27765 (SC-SDPO).

Principe : on utilise des **informations privilégiées** (indices) pour guider le modèle vers la
bonne réponse contrefactuelle, puis on **distille cette réussite** dans la politique qui, elle, ne
voit jamais l'indice.

1. **Groupe de tentatives** : en un état visité *s*, l'élève tire *G* = 6 actions. Le jumeau évalue
   chacune contre « ne rien faire » sur des branches clonées (horizon 24 h). La récompense
   *rᵢ* est un avantage contrefactuel ; une tentative réussit si *rᵢ* ≥ 1 patient-heure évitée.
2. **Indices privilégiés** χ(a) : la meilleure tentative réussie du groupe (« solution correcte »
   de la reformulation SDPO) et le retour contrefactuel de chaque tentative évaluée (« sortie
   d'environnement »). Variante `indice_complet` : le contrefactuel de toutes les actions faisables.
3. **Auto-professeur** : le même réseau, entrée d'indices activée,
   `logit_T(a) = θ_T[k(a)]·ψ(s,a) + β_T·χ(a)`, avec θ_T, β_T moyennes mobiles exponentielles
   (professeur régularisé, SDPO §2.3). Les poids d'indices β sont appris par RL sur la politique
   « avec indices » : c'est le guidage privilégié vers la bonne réponse contrefactuelle.
4. **Élève** (sans entrée d'indices) :
   `L = λ · GRPO(rᵢ − moyenne r) + (1 − λ) · w(s) · D(π_θ(·|s) ‖ sg π_T(·|s, indice))`,
   D = KL inverse (équation 1 de SDPO, sur toute la distribution d'actions) ou Jensen-Shannon ;
   w(s) = 1, ou `[p(1−p)]^½` normalisé sur les états où 0 < p < 1 (SC-SDPO, *p* = taux de réussite
   du groupe). λ = 0,5 par défaut (hybride) ; λ = 0 donne SDPO pur, λ = 1 GRPO pur.

L'élève ne reçoit jamais χ : `SoftmaxPolicy.logits` n'a pas d'argument d'indice (test
`test_student_never_sees_the_privileged_hint`). Les gradients sont vérifiés par différences finies
pour KL inverse et JSD et pour λ ∈ {0 ; 0,5 ; 1}.

Écarts assumés par rapport à SDPO sur un LLM : la politique est un softmax linéaire sur des
caractéristiques d'état et d'action (partagées entre unités, donc transposable à un site de taille
différente) ; l'aptitude du professeur à lire un indice n'est pas pré-entraînée, elle est apprise
par le terme RL sur β ; le « top-K des logits » est sans objet (16 actions).

## Protocole d'évaluation

- **Découpage temporel** : les *n* − 4 premières semaines servent à calibrer et à augmenter ; les
  4 dernières sont rejouées à l'identique (la semaine précédente sert de préchauffage).
- **Fidélité** : recensement simulé en pratique habituelle contre recensement observé, et attente
  moyenne avant lit observée contre simulée.
- **Comparaison appariée** : chaque politique sur chaque épisode avec les mêmes tirages ; écarts
  contre la pratique habituelle, IC 95 % par bootstrap sur les épisodes. Aussi sur les semaines de
  test rejouées sous stress (crise d'aval, épidémie).
- **Alignement contrefactuel** : sur les états de test visités en pratique habituelle, corrélation
  de Spearman entre logits de la politique et contrefactuels du jumeau, accord top-1, regret.
- **Oracle du jumeau** : recherche contrefactuelle à chaque heure, sur un sous-ensemble (coûteux).
- **Ablations** : `grpo` (retour scalaire seul), `sdpo_pur`, `sc_sdpo`, `indice_complet`.

## Résultats sur l'export de substitution

Commande : `python -m hospitalos.twin demo --seed {0,1,2}` (16 semaines générées, 15 complètes,
11 d'apprentissage, 4 de test ; 12 itérations × 4 épisodes augmentés ; ≈ 1 min par graine sur un
CPU). La graine change à la fois l'export de substitution et l'entraînement. **Ces chiffres ne
décrivent aucun hôpital** : ils montrent que la chaîne fonctionne et ce qu'elle mesure.

**Fidélité** (pratique habituelle, semaines de test) : erreur relative du recensement 9 à 23 %
selon la semaine. Le jumeau **sous-estime l'attente avant lit** (≈ 0,7–1,9 h simulées contre
1–7 h observées) : l'export de substitution héberge avec des seuils aléatoires et une acceptation
partielle que la pratique habituelle du jumeau ne représente pas. Les écarts d'attente ci-dessous
sont donc à lire comme un ordre de grandeur dans le jumeau, pas comme une prévision.

**Semaines de test rejouées** — attente avant lit, écart apparié moyen contre la pratique
habituelle (patient-heures sur une semaine, IC 95 %), par graine :

| Politique | Graine 0 | Graine 1 | Graine 2 | Hébergements en plus |
|---|---|---|---|---|
| règle experte | −12 [−18 ; −4] | −9 [−23 ; +4] | −13 [−28 ; +2] | −1 à −2 |
| **hybride RL + SDPO** | −53 [−85 ; −14] | −76 [−141 ; −40] | −84 [−109 ; −39] | +5 à +9 |
| GRPO (retour scalaire) | −56 [−92 ; −15] | −77 [−146 ; −39] | −85 [−110 ; −40] | +4 à +9 |
| SDPO pur | −53 [−85 ; −14] | −85 [−148 ; −44] | −83 [−108 ; −39] | +3 à +7 |
| SC-SDPO | −54 [−87 ; −14] | −77 [−141 ; −41] | −85 [−110 ; −39] | +4 à +9 |
| indice complet | −59 [−99 ; −17] | −85 [−148 ; −44] | −82 [−106 ; −39] | +2 à +6 |
| oracle du jumeau (2 semaines) | −57 | −111 | −66 | −1,5 à +2 |

Sous stress (crise d'aval, épidémie), les politiques apprises réduisent l'attente de 108 à
167 patient-heures par semaine ; la règle experte de −18 à +1.

**Alignement contrefactuel** (≈ 110 états de test par graine) :

| Politique | Spearman logits / contrefactuel | Top-1 | Regret moyen | Heures de branches simulées |
|---|---|---|---|---|
| hybride RL + SDPO | 0,73 · 0,80 · 0,74 | 81–86 % | 0,51–0,63 | ≈ 123 000 |
| GRPO | 0,65 · 0,63 · 0,60 | 21–87 % | 0,52–1,02 | ≈ 110 000 |
| SDPO pur | 0,77 · 0,79 · 0,79 | 86–88 % | 0,25–0,62 | ≈ 110 000 |
| SC-SDPO | 0,66 · 0,67 · 0,72 | 81–88 % | 0,49–0,63 | ≈ 122 000 |
| indice complet | 0,73 · 0,81 · 0,74 | 86–89 % | 0,25–0,61 | ≈ 409 000 |

« Ne rien faire » a un regret de 1,34 à 1,43 sur ces états.

Lecture :

- Toutes les politiques apprises font nettement mieux que la pratique habituelle et que la règle
  experte dans le jumeau, et s'approchent de l'oracle qui interroge le jumeau à chaque heure, sans
  en avoir besoin au moment de décider. Le levier principal appris est **l'hébergement précoce** :
  moins d'attente contre quelques hébergements de plus. Ce compromis dépend directement des poids de
  la récompense ; il faut le fixer avec les équipes (un hébergement a un coût de qualité de soins que
  la récompense ne capture pas).
- Sur les issues, les écarts entre variantes sont **dans les intervalles de confiance** : rien ne
  permet de dire ici que l'hybride ou SDPO fait mieux que GRPO.
- Le seul signal constant sur les trois graines est l'**alignement** : les variantes distillées
  (hybride, SDPO pur, indice complet) classent les actions plus près des contrefactuels du jumeau
  que GRPO (Spearman 0,73–0,81 contre 0,60–0,65). C'est l'effet attendu de la distillation dense.
  SC-SDPO (0,66–0,72) distille moins : son poids est nul sur les états où le groupe réussit
  entièrement ou pas du tout, soit la plupart ici (taux de réussite moyen 5 à 20 %). Trois graines sur une seule source synthétique ne suffisent pas à le généraliser.
- L'indice complet coûte 3,3 fois plus de simulation sans gain net sur les issues.

## Prochaines étapes

1. Exécuter la chaîne dans l'enclave d'un partenaire sur un export réel de niveau B, après accord
   DPO et cadre MR-004 ; ne sortir que `calibration.json` et le rapport, après contrôle des petits
   effectifs.
2. Qualifier la fidélité sur données réelles avant toute lecture des écarts de politique ; si
   l'attente avant lit reste sous-estimée, enrichir la pratique habituelle (seuils d'hébergement
   aléatoires, acceptation partielle).
3. Remplacer les effets d'action supposés par des effets estimés là où des traces existent
   (demandes ViaTrajectoire horodatées, ouvertures de lits annoncées), avec analyse de sensibilité
   sur `TwinConfig`.
4. Répéter sur plusieurs graines et sites avant toute conclusion sur la supériorité d'une variante.
