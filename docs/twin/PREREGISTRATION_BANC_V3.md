# Préenregistrement : banc v3 du jumeau numérique (rédigé avant toute exécution)

Rédigé le 2026-12-16 sur le commit `46a5d11`, **avant** toute implémentation ou exécution du
banc v3. C'est le commit qui introduit ce fichier qui fait foi.

- Tout écart ultérieur est déclaré dans le rapport de campagne, avec sa raison.
- Les résultats du plan ci-dessous sont publiés quels qu'ils soient.
- Données : exports synthétiques de substitution uniquement ; statut `PROTOTYPE_UNVALIDATED`.

## Ce qui a été vu avant d'écrire ce plan (divulgation)

Ce plan n'est pas aveugle : il a été écrit après les deux exécutions de la campagne v2 et après une
exécution exploratoire à 168 h, sur les mêmes 9 grappes (profils A, B, C × graines 0, 1, 2). Les
résultats sont dans [`BANC_V2.md`](BANC_V2.md) et
[`CAMPAGNE_BANC_V2_EXPLORATOIRE_168H.md`](CAMPAGNE_BANC_V2_EXPLORATOIRE_168H.md). En particulier :

- **Horizon et queue de 168 h** : choisis après l'exécution exploratoire. Avec ces valeurs, Δ vaut
  −6,2 [−32,4 ; +20,1] contre −10,4 [−20,7 ; −0,05] à 72 h.
- **Graines 0 à 2** : elles ont informé toutes les décisions de ce plan. Elles sont donc **exclues**
  de l'analyse confirmatoire v3 (voir *Données*).

## Question

Le banc garde la même question qu'en v2. Le levier `demander_aval` a un effet différé, qu'il faut
anticiper sous incertitude. Une politique apprise par l'hybride RL + SDPO bat-elle la **meilleure
règle simple réglée**, cette fois avec un horizon contrefactuel et une queue d'évaluation qui
**voient** l'effet de ce levier ?

Motivation (revue R1, M1 ; exécution exploratoire) :

- À 72 h, la part des lits-heures libérés par les demandes de l'hybride que l'horizon voit est de
  9 %. La part vue par l'épisode évalué est de 47 %.
- À 168 h, ces parts montent à 46 % et 72 %.

Un banc qui ne voit pas l'effet du levier ne peut pas départager les méthodes sur ce levier.

## Changements par rapport à la v2 (et seulement ceux-là)

| # | Changement | Raison |
|---|---|---|
| C1 | `horizon_h` = 168 (horizon contrefactuel des branches) et `tail_h` = 168 (queue d'évaluation en pratique habituelle). | R1-M1, exécution exploratoire. |
| C2 | Grappes neuves : profils A, B, C × graines {3, 4, 5, 6, 7} = **15 grappes** (14 ddl). | Les graines 0 à 2 ont informé le plan ; plus de puissance. |
| C3 | Grille d'hébergement h ∈ {1, 2, 3, 4, 6} (h = 0 retiré). | R2-4 : h = 0 et h = 1 sont la même politique (54 paires sur 54). |
| C4 | Grille de demande f ∈ {0,25 ; 0,5 ; 0,75 ; 1,0 ; 1,25 ; 1,5}. | R1 : à 4 demandes par jour, le budget s'épuise chaque nuit pour presque tout f. Des f plus grands peuvent rendre l'axe discriminant. |
| C5 | 16 épisodes de réglage des règles au lieu de 8. | Sélection bruitée : une autre famille bat la règle choisie sur le test dans 3 grappes sur 9 (v2) ; règle choisie faible en C_graine0 (exploratoire). |
| C6 | Destination des séjours censurés tirée conditionnellement à l'observable, à l'apprentissage **et** dans les rejeux de test (détail ci-dessous). La destination enregistrée d'un séjour censuré n'est jamais lue. | R2-1 : 51 à 56 % de besoin d'aval vrai chez les censurés contre 25 à 28 % dans les parts tirées. |
| C7 | Apprentissage des poids d'indices β en **validation croisée** : les indices viennent d'une réplique des branches, l'objectif J(β) d'une réplique indépendante (détail ci-dessous). | R1-M2 : β croît par construction (2587 pas ≥ 0 sur 2592), donc S3 ne mesurait pas une lecture apprise des indices. |
| C8 | S4 (sensibilité au poids de l'hébergement) retiré. Ajout de diagnostics descriptifs D3 à D7. | Coût de calcul à 168 h ; S4 est déjà rapporté en v2. Les nouveaux diagnostics répondent aux constats R2-2 et à ceux de l'exécution exploratoire. |
| C9 | Le jumeau ne revendique plus l'item 3 de la v2 (« pratique habituelle plus fidèle ») ; le ratio des heures de file reste rapporté. | Item 3 non confirmé en v2 (0,923 contre 0,913). |

Tout le reste est repris de la v2 sans changement :

- le mécanisme du banc : orientation prévue exacte avec la probabilité 0,8, levier `demander_aval`,
  budget de 4 demandes par jour, offre non conservée ;
- le délai d'hébergement tiré par patient et l'a priori d'effets ;
- les poids de la récompense ;
- les hyperparamètres des méthodes apprises, hors horizon et hors C7 ;
- le critère principal, la famille de Holm et la porte de fidélité.

## Banc v3 (à implémenter tel quel)

### Mécanisme et récompense : repris de la v2

1. Orientation prévue observable, exacte avec la probabilité `orientation_accuracy` = 0,8.
2. Levier `demander_aval(u)` :
   - budget de `request_budget_per_day` = 4 demandes par jour ;
   - coût `w_request` = 0,5 ;
   - offre non conservée (`offer_held` = faux).
3. Délai avant hébergement tiré par patient dans la distribution empirique des semaines
   d'apprentissage.
4. Effets non identifiés : les méthodes apprises s'entraînent sous l'a priori déclaré en v2.
   - `expedite_success` ~ U[0,3 ; 0,9] ;
   - `expedite_hours` ~ U{12…36} ;
   - `outlier_los_factor` ~ U[1,05 ; 1,4] ;
   - `orientation_accuracy` ~ U[0,6 ; 0,95] ;
   - `offer_held` ~ Bernoulli(0,3).

   Les règles sont réglées sous la configuration de base. L'évaluation principale se fait sous la
   configuration de base.
5. Poids de la récompense, inchangés et **figés** :

   | attente | hébergement | déprogrammation | lit supplémentaire-heure | accélération d'aval | demande d'aval |
   |---|---|---|---|---|---|
   | 1 | 2 | 4 | 0,4 | 0,5 | 0,5 |

   L'usage des lits supplémentaires n'est **pas** borné davantage. Il est rapporté (D5). Le borner
   après avoir vu B_graine1 en exploratoire reviendrait à modifier la méthode au vu des résultats.

### C6 : destination des séjours censurés

Un séjour est censuré s'il est en cours à la date de coupure as-of (apprentissage) ou à
l'extraction (rejeux de test). Sa destination est tirée parmi les séjours **terminés** de la même
unité demandée, avant la coupure, qui sont compatibles avec ce qu'on observe du séjour censuré :

- **décision médicale de sortie non encore observée** : séjours terminés dont la durée clinique est
  au moins la durée déjà écoulée du séjour censuré ;
- **décision observée, patient encore présent** : séjours terminés dont le délai d'aval est au moins
  l'attente déjà écoulée depuis la décision.

Règles de repli et d'application :

- Moins de 5 séjours compatibles dans l'unité : on regroupe toutes les unités.
- Toujours moins de 5 : parts de l'unité, comme en v2.
- Aucune part : `autre`.
- Le tirage utilise un flux dédié dérivé de la graine de grappe. Il est identique pour toutes les
  politiques évaluées sur un même épisode (CRN).
- Les séjours terminés gardent leur destination enregistrée, comme en v2.

### C7 : poids d'indices β en validation croisée

Pour chaque état d'apprentissage, les actions évaluées (l'action nulle et le groupe de 6) sont
déroulées deux fois.

- **Réplique A** : configuration d'effets de l'épisode et flux aléatoire de l'épisode, comme en v2.
  Elle fournit :
  - les récompenses GRPO ;
  - les indices χ : meilleur frère réussi et retour contrefactuel de chaque tentative ;
  - la cible de distillation du professeur.
- **Réplique B** : mêmes arrivées et même état. La configuration d'effets est tirée
  **indépendamment** dans l'a priori, et le flux des effets est indépendant (succès d'accélération,
  orientation, offres). Elle ne fournit que les récompenses r_B qui servent à J(β) :

  J(β) = moyenne_s Σ_a q_β(a | s) r_B(s, a)

  avec q_β le professeur muni des indices de la réplique A.

Le gradient sur la coordonnée « retour » devient une covariance entre les indices de la réplique A
et les récompenses de la réplique B. Il peut donc être négatif : β apprend à quel point les indices
d'une configuration plausible prédisent le contrefactuel d'une autre, ce qui mesure leur fiabilité
sous effets non identifiés.

Pourquoi pas une moitié du groupe, comme l'envisageait `README.md` ? Sous CRN, une branche est
déterministe pour un état, une action et une configuration donnés. Une même action donne donc la
même récompense dans les deux moitiés, et une action absente d'une moitié n'y a pas d'indice. Seule
une réplique dont les effets sont tirés indépendamment casse l'identité « indice = récompense ».

Le pas de β, normalisé à 0,25, et l'EMA du professeur sont inchangés. Le `professeur_fige` ne
déroule pas la réplique B : ses β restent fixés à l'a priori. Le surcoût de calcul de la réplique B
est rapporté.

**Contrôle de manipulation préenregistré.** Si au moins 95 % des pas de β restent ≥ 0 avec la
validation croisée, S3 est déclaré **non informatif** dans le rapport, quel que soit son p.

## Méthodes comparées (même budget pour toutes)

### Règles

Les règles sont réglées sur **16 épisodes d'apprentissage**, jamais sur le test.

| Famille | Grille |
|---|---|
| `regle_hebergement(h)` | h ∈ {1, 2, 3, 4, 6} |
| `regle_hebergement_aval(h)` | h ∈ {1, 2, 3, 4, 6} |
| `regle_demande_aval(f)` | f ∈ {0,25 ; 0,5 ; 0,75 ; 1,0 ; 1,25 ; 1,5} |
| `regle_combinee(h, f)` | produit des deux grilles (30 points) |

- La **meilleure règle** est celle de meilleure récompense moyenne sur les épisodes de réglage.
- Départage, comme en v2 : la famille enregistrée la première, puis le dernier point de la grille.
  Les ex aequo restants sont rapportés.

### Méthodes apprises

Toutes les méthodes apprises partagent les mêmes réglages :

| Itérations | Épisodes par itération | Groupe | Horizon contrefactuel | Retour toutes les | Longueur d'épisode d'apprentissage |
|---|---|---|---|---|---|
| 12 | 4 | 6 | **168 h** | 6 h | 168 h |

Variantes :

| Méthode | Réglage | β |
|---|---|---|
| hybride RL + SDPO | λ = 0,5 | appris en validation croisée (C7) |
| GRPO | λ = 1 | — |
| SDPO pur | λ = 0 | appris en validation croisée (C7) |
| SC-SDPO | α = 0,5 | appris en validation croisée (C7) |
| `professeur_fige` | λ = 0,5 | fixé à l'a priori |

### Continuation et oracle

- **Continuation des branches** : la meilleure règle réglée, pour toutes les méthodes apprises,
  pour l'oracle et pour le planificateur D6.
- **Oracle clairvoyant** : déroulement à un pas sur la meilleure règle, à horizon 168 h, sur
  2 épisodes de test par grappe. Il voit le futur réalisé de la semaine. C'est un plafond, pas une
  politique atteignable, et il n'entre dans aucun critère.

## Données

Profils A, B, C × graines **{3, 4, 5, 6, 7}** = **15 grappes**. Ces graines n'ont jamais été
utilisées dans une campagne.

- A : profil actuel ;
- B : plus petit, aval plus long ;
- C : plus grand, plus de programmé.

Découpage de chaque export, en 30 semaines (as-of) :

| Préchauffage | Apprentissage | Test | Queue |
|---|---|---|---|
| 2 | 16 | 11 | 1 |

La semaine de queue fournit les 168 h de queue de la dernière semaine de test.

## Critère principal (inchangé, sauf la queue)

Δ = récompense(hybride RL + SDPO) − récompense(meilleure règle).

- Appariement par semaine de test : fenêtre de décision plus **queue de 168 h**.
- Poids de base, configuration de base.
- Unité statistique : la moyenne de Δ par grappe. L'estimation est la moyenne sur les grappes.
- Intervalle : IC 95 % de Student sur les grappes, avec 14 ddl si les 15 grappes sont retenues.
- **Succès si la borne basse est > 0.**
- Exclusion : une grappe est exclue et déclarée si sa porte de fidélité échoue, c'est-à-dire si
  l'erreur relative de recensement dépasse 15 % ou si le ratio des heures de file sort de
  [0,67 ; 1,5]. **Aucune autre exclusion**, en particulier pas pour un usage jugé pathologique d'un
  levier.

### Lecture préenregistrée

- **Borne basse > 0** : l'hybride bat la meilleure règle sur ce banc synthétique. Ce n'est pas une
  affirmation clinique.
- **IC contenant 0** : pas de preuve que l'hybride bat la meilleure règle.
- **Borne haute < 0** : la meilleure règle fait mieux que l'hybride sur ce banc.

### Puissance (indicative, à partir de la v2)

| Écart-type des Δ par grappe | Origine | Demi-largeur de l'IC à 15 grappes |
|---|---|---|
| 13,4 | exécution 2 | ≈ 7,4 |
| 34,2 | exploratoire 168 h | ≈ 18,9 |

Le plan ne détecte donc que des effets d'au moins 8 à 19 points. C'est environ 10 à 20 % du gain
de la meilleure règle sur la pratique habituelle (+88,5 en v2). Un échec n'exclut pas un effet plus
petit.

## Critères secondaires (correction de Holm sur la famille S1–S3, 6 tests)

- S1 : hybride − GRPO (apport propre de la distillation) ;
- S2 : SDPO pur, SC-SDPO, GRPO, `professeur_fige` − meilleure règle ;
- S3 : hybride − `professeur_fige` : apport de l'apprentissage des β, désormais en validation
  croisée. Soumis au contrôle de manipulation de C7.

## Descriptifs (sans test)

| # | Diagnostic | Contenu |
|---|---|---|
| D1 | Robustesse (ex-S5) | Politiques figées sous les hypothèses alternatives de la v2 : `orientation_accuracy` = 0,6, `offer_held` = vrai, aval peu ou très efficace, hébergement coûteux. |
| D2 | Alignement contrefactuel (ex-S6) | Diagnostic, circulaire pour les variantes distillées. |
| D3 | Chronologie du levier | Pour la meilleure règle, `regle_combinee` et l'hybride. Mêmes définitions et même agrégation que la v2 après R2 : parts pondérées par les lits-heures libérés, nombre de grappes porteuses. |
| D4 | Décomposition | Hybride évalué avec `demander_aval` masqué, puis avec `ouvrir_lit` masqué. Les deux Δ sont rapportés contre la meilleure règle. |
| D5 | Usage des leviers | Lits supplémentaires-heures, accélérations et demandes par semaine de test, par politique, contre la pratique habituelle. Une grappe est **signalée**, sans exclusion, si une politique dépasse la pratique habituelle de plus de 100 lits supplémentaires-heures par semaine. |
| D6 | Planificateur non clairvoyant | Déroulement à un pas sur la meilleure règle. Il est moyenné sur K = 4 futurs échantillonnés à partir des seules semaines d'apprentissage (as-of) et part de l'état observé. Même horizon (168 h), mêmes 2 épisodes que l'oracle, CRN entre actions candidates. Il sépare ce qui revient à la planification de ce qui revient à la clairvoyance. |
| D7 | Robustesse du résumé principal | Médiane des Δ par grappe, et étendue des estimations quand on retire une grappe à la fois. |
| D8 | Gains contre la pratique habituelle | Pour toutes les politiques. |
| D9 | Fidélité | Ratio des heures de file et erreur de recensement par grappe, avec la référence v1 (règle à la médiane). |
| D10 | Coût | Temps de calcul par grappe, et surcoût de la réplique B (C7). |

Un descriptif omis pour raison de calcul est déclaré comme écart. Ni les critères principal et
secondaires ni la porte de fidélité ne peuvent l'être.

## Configuration figée (à encoder comme instantané contrôlé par le code)

Le code v3 doit enregistrer ces valeurs et signaler automatiquement tout écart, comme
`campaign_deviations` le fait en v2.

```text
campagne  : profils (A, B, C) ; graines (3, 4, 5, 6, 7) ; semaines 30
pipeline  : test_weeks 11 ; tail_h 168 ; parametric_share 0,3 ; oracle_episodes 2 ;
            tuning_episodes 16 ; thresholds (1, 2, 3, 4, 6) ;
            request_fractions (0,25 ; 0,5 ; 0,75 ; 1,0 ; 1,25 ; 1,5) ;
            outlier_weight_grid () ; fidelity_max_relative_mae 0,15 ;
            fidelity_queue_ratio (0,67 ; 1,5) ; censored_destination "conditional" (C6) ;
            censored_destination_k_min 5 ; planner_futures 4 (D6)
méthode   : iterations 12 ; episodes_per_iteration 4 ; rollout_hours 168 ;
            feedback_every_h 6 ; horizon_h 168 ; group_size 6 ; success_margin 1,0 ;
            reward_scale 4,0 ; clip_ratio 0,2 ; hint "group" ; rl_weight 0,5 ;
            divergence "reverse_kl" ; pass_rate_alpha aucun ; teacher_ema 0,3 ;
            hint_prior (2,0 ; 1,0) ; learn_hint_weights vrai ;
            hint_cross_fit vrai (C7) ; hint_learning_rate 0,25 ;
            learning_rate 0,5 ; epochs 25 ; l2 1e-3
jumeau    : valeurs de base de la v2 (FROZEN_TWIN), inchangées
variantes : grpo {rl_weight 1,0} ; sdpo_pur {rl_weight 0,0} ;
            sc_sdpo {pass_rate_alpha 0,5} ;
            professeur_fige {learn_hint_weights faux, hint_cross_fit faux}
```

## Figé après le commit de ce fichier

Mécanisme, poids, critères, grilles, hyperparamètres, graines, nombre de grappes et de semaines,
définitions de C6 et C7.

- **Toléré** : un défaut d'implémentation trouvé en revue peut être corrigé, s'il est déclaré et que
  la campagne complète est relancée. Toutes les exécutions complètes sont publiées, et la dernière
  fait référence, comme en v2.
- **Interdit** :
  - ajuster quoi que ce soit au vu des semaines de test ;
  - lancer le plan sur un sous-ensemble de grappes pour décider de la suite ;
  - réutiliser les graines 0 à 2 dans l'analyse confirmatoire.

## Ordre d'exécution

1. Commit de ce fichier (fait foi), avant tout code v3.
2. Implémentation de C1 à C9 et de l'instantané figé. Tests unitaires, en particulier :
   - C6 : la destination enregistrée d'un séjour censuré n'est jamais lue ;
   - C7 : J(β) n'utilise que la réplique B, et un gradient négatif est possible.
3. Démonstration courte en CI. Aucune exécution sur les graines 3 à 7 avant que le code soit gelé
   dans un commit.
4. Campagne complète sur les 15 grappes (`--jobs 4`). Rapport `CAMPAGNE_BANC_V3.md`.
5. Boucle de revue hostile, au plus 3 tours. Elle s'arrête dès qu'un tour ne trouve aucun défaut
   critique ni majeur.
