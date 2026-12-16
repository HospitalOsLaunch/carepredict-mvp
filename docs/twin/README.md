# Jumeau numérique dynamique et apprentissage contrefactuel hybride RL + SDPO

Statut : `PROTOTYPE_UNVALIDATED` · recherche hors ligne · **aucune donnée réelle n'a été traitée dans
ce dépôt**. Les résultats ci-dessous viennent d'un export synthétique « de substitution »
(`demo_export.py`) qui imite la forme d'une extraction partenaire de niveau B. Le module n'émet
aucune commande et ne prend aucune décision clinique.

Code : `src/hospitalos/twin/` · tests : `tests/twin/` · CI : `.github/workflows/digital-twin.yml`.

**Conclusion actuelle (banc v2, campagne préenregistrée, décembre 2026)** : sur un banc qui ajoute
un levier à effet différé (demande d'aval anticipée sous orientation incertaine), l'hybride
RL + SDPO fait **moins bien que la meilleure règle simple réglée** : Δ = −10,4 [−20,7 ; −0,05]
patient-heures équivalentes par semaine de test, 9 grappes (3 profils de site × 3 graines). C'est un
**ÉCHEC** du critère préenregistré. La distillation et l'apprentissage des poids d'indices
n'apportent rien de mesurable. L'horizon contrefactuel préenregistré de 72 h ne voit qu'une petite
partie de l'effet du levier différé : ce verdict ne dit donc pas que l'anticipation est sans
valeur ; une exécution exploratoire à 168 h (hors critère) donne −6,2 [−32,4 ; +20,1], sans
conclusion possible. Deux tours de revue hostile (le second sans défaut critique ni majeur).
Détails, boucle d'agents, revues et limites : [`BANC_V2.md`](BANC_V2.md).

Les sections ci-dessous décrivent la chaîne et le **banc v1** (historique). Sur le banc v1, aucune
variante apprise ne battait la règle à un paramètre « héberger la tête de file après 1 h » ; les
résultats publiés avant la première revue étaient faussés par une fuite d'information et par un état
initial tronqué.

## Objectif

Entraîner une politique d'aide à la décision (lits, aval, hébergement) à raisonner en
**contrefactuel** : « que se serait-il passé si, à cette heure, on avait fait *a* plutôt que
rien ? ». Le raisonnement repose sur un jumeau numérique ancré dans des séjours réels pseudonymisés,
puis augmentés. La politique distillée n'a plus besoin du jumeau au moment de la décision.

## Revue critique du banc v1 (posture : chercheur ML senior hostile) et correctifs appliqués

Classement par gravité. Les correctifs de code sont couverts par `tests/twin/`, surtout
`test_review_fixes.py`.

### Critiques : invalidaient les résultats publiés

| # | Constat | Preuve | Correctif |
|---|---|---|---|
| 1 | **État initial tronqué (censure à gauche).** Un rejeu ne contenait que les patients arrivés dans la fenêtre (plus une semaine de préchauffage) : 7 à 11 patients de moins que le vrai recensement, sur environ 100 à 110 patients pour 118 lits. La métrique de fidélité comparait le jumeau à la même cohorte tronquée, ce qui masquait l'écart. | Recensement initial 102,6 contre 110,0 observés, 92,6 contre 103,5, 97,3 contre 106,8, 94,9 contre 102,4. | `augment.snapshot` reconstitue (abduction) le recensement et la file observés à l'heure de début, avec durées restantes. Deux semaines de préchauffage de l'extraction sont exclues de tout départ. La fidélité porte sur le recensement observé complet et sur les heures de file observées. |
| 2 | **Référence trop faible.** La « règle experte » (accélérer l'aval) était la seule référence. Une règle triviale, « héberger la tête de file dès qu'elle a attendu *h* heures », égalait ou battait toutes les politiques apprises. Le « levier appris » n'était que l'hébergement précoce. | Graine 1 : seuil 0–1 h → attente −85 patient-h, récompense +84, au niveau de toutes les variantes. | Deux règles réglées **sur les épisodes d'apprentissage seulement** : `regle_hebergement(h)` et `regle_hebergement_aval(h)`. Le rapport donne l'écart apparié de chaque politique contre `regle_hebergement`, avec son IC. |
| 3 | **Fuite d'information vers la politique.** Des caractéristiques (« sortants proches », « aval restant minimal ») et le ciblage de `accelerer_aval` lisaient `clinical_left` et `aval_left`. Ce sont des termes exogènes futurs, que l'hôpital ne connaît pas. | Lecture du code (`policy.features`, `env._expedite_candidate`). | Les caractéristiques n'utilisent que l'observable : décision médicale de sortie prise ou non, heure de cette décision, attente écoulée depuis. `accelerer_aval` vise le patient médicalement sortant qui attend son aval depuis le plus longtemps. La fenêtre d'« anticipation » (fondée sur la durée restante) est supprimée. Test : caractéristiques, masque et décisions invariants quand on modifie les durées restantes cachées. |
| 4 | **Fuite temporelle.** L'apprentissage utilisait des sorties et des décisions postérieures à la date de coupure. | Lecture du code. | `calibrate.as_of` donne l'export tel qu'il aurait été extrait à la coupure : séjours postérieurs absents, décisions et sorties postérieures inconnues. Test : modifier le futur ne change rien à la vue d'apprentissage. |
| 5 | **Censure à droite ignorée.** Les séjours encore en cours à l'extraction étaient écartés, ce qui biaise les dernières semaines, c'est-à-dire les semaines de test, vers les séjours courts. Le générateur de démonstration écrivait même des sorties **postérieures** à l'extraction. | 86 à 96 séjours en cours par export de substitution. | Sortie vide = séjour en cours, accepté. `extraction.json` porte la date d'extraction (décalée avec le reste à la pseudonymisation). Les horodatages postérieurs sont rejetés. Les quantiles de durée n'utilisent que les séjours terminés. |
| 6 | **Emprunt sur l'horizon fini.** Héberger allonge le séjour de 15 % au-delà de la fenêtre de décision, et ce coût n'était jamais compté. | Lecture du code. | Chaque semaine de test est suivie de 72 h en pratique habituelle (`tail_h`), comptées dans les issues de toutes les politiques. |

### Majeures : méthode et statistiques

| # | Constat | Correctif |
|---|---|---|
| 7 | IC « bootstrap » sur 4 épisodes : ce n'est pas un intervalle de confiance. | IC de Student apparié (`t_interval`) et nombre d'épisodes améliorés. |
| 8 | Normalisation par l'écart type du groupe, alors que la documentation annonçait un GRPO sans normalisation, comme la ligne de base de SDPO. | Échelle fixe : 4 patient-heures par unité de récompense. |
| 9 | 25 époques sur les mêmes échantillons, sans aucun contrôle d'écart à la politique d'échantillonnage. | Ratio PPO écrêté (ε = 0,2) contre la politique d'échantillonnage. Test : gradient nul hors de la région de confiance. |
| 10 | Retours contrefactuels tronqués en fin d'épisode (horizon incomplet comparé à des horizons complets). | Pas de retour quand l'horizon dépasse l'épisode. |
| 11 | Le professeur est en pratique un **basculement de forme fixe** : le poids de l'indice « solution réussie » reste à 2,0–2,1 sur tout l'entraînement. | Limite documentée. Le gain du professeur sur l'élève (`hint_gain`) est journalisé et rapporté. |
| 12 | Métrique d'alignement circulaire : les variantes distillées sont entraînées à imiter exactement cette cible. | Avertissement explicite dans le rapport. L'alignement ne sert plus à classer les variantes. |
| 13 | L'« oracle » du jumeau était présenté comme une borne : il est myope (un pas, puis pratique habituelle). | Présenté comme une référence forte, pas comme une borne. Il fait moins bien que la règle d'hébergement sur deux graines sur trois. |
| 14 | Aucune analyse de sensibilité aux hypothèses d'effet des actions, qui ne sont pas identifiées par les données. | Quatre hypothèses alternatives évaluées sans réentraînement (`MISSPECIFICATIONS`). |
| 15 | Aucune porte de fidélité : on lisait des écarts de politique sur un jumeau qui ne reproduisait pas l'hôpital. | Porte : erreur relative du recensement ≤ 15 % et ratio d'heures de file jumeau / observé dans [0,67 ; 1,5]. Sinon le rapport est marqué `interpretable: false`. |
| 16 | **Résultats non reproductibles à graine égale.** La clé jetable de la démonstration change l'ordre des unités (jetons) et le décalage de dates. Ce décalage déplace la grille horaire d'une heure s'il traverse un changement d'heure. | La grille horaire suit une heure d'hiver fixe (UTC+1). Les unités sont ordonnées par capacité et les enregistrements de façon canonique. Test : deux clés et deux sites donnent des enregistrements identiques. Vérifié aussi de bout en bout : même rapport avec deux clés différentes. |
| 17 | NaN dans le JSON du rapport, et Spearman faux en cas d'ex-æquo. | `sanitize` et `allow_nan=False`. Rangs moyens en cas d'ex-æquo, `None` si une série est constante. |

### Mineures : pseudonymisation

| # | Constat | Correctif |
|---|---|---|
| 18 | Un **décalage de dates unique par site** est réversible dès qu'on connaît la vraie date d'un seul séjour (le sien, un événement public). | Modèle de menace écrit dans `pseudonymize.py` et ci-dessous. Le décalage protège d'une lecture fortuite ; la vraie protection est l'enclave et le contrôle d'accès. |
| 19 | `strip()` sur la clé retirait des octets significatifs d'une clé binaire. | Seule une fin de ligne (`\r\n`) est retirée. |
| 20 | Message HMAC par concaténation, donc ambigu (`"a|b" + "c"` = `"a" + "b|c"`). | Encodage JSON de la liste des champs. Test dédié. |
| 21 | Changement d'heure non documenté. | Note ci-dessous ; la grille du jumeau est en heure d'hiver fixe. |

## Chaîne

```
export séjours (enclave partenaire, niveau B de la note E2) + extraction.json (date d'extraction)
  └─ contract.py       contrat fermé : colonnes minimales, fuseau obligatoire, séjours en cours
                       acceptés (sortie vide), rejets comptés par motif
  └─ pseudonymize.py   HMAC-SHA256 à clé secrète, arrondi à l'heure, décalage secret en semaines entières,
                       fusion des destinations < k, retrait des unités < k
  └─ calibrate.py      abduction : terme exogène de chaque séjour ; vue « à la date de coupure » (as_of) ;
                       calibration agrégée (cellules ≥ k, séjours terminés seulement pour les durées)
  └─ augment.py        état initial observé (snapshot) · rejeu exact · bootstrap par semaines observées ·
                       génération depuis les agrégats + perturbations (épidémie, crise d'aval,
                       fermeture de lits, bruit de durée)
  └─ env.py            jumeau horaire structurel, nombres aléatoires communs, branches clonées,
                       politiques limitées à l'observable
  └─ sdpo.py           hybride RL + SDPO : indices privilégiés → professeur → distillation dans l'élève
  └─ evaluate.py       fidélité, comparaison appariée (IC de Student), sensibilité aux hypothèses,
                       alignement contrefactuel, oracle du jumeau
  └─ pipeline.py       découpage temporel strict, règles réglées, entraînement des variantes, rapport
```

```bash
# Démonstration complète sur l'export de substitution (clé jetable, ≈ 35 s sur un CPU)
PYTHONPATH=src python -m hospitalos.twin demo --workdir runs/twin-demo

# Sur un export réel, dans l'enclave
PYTHONPATH=src python -m hospitalos.twin pseudonymize --stays sejours.csv --capacity capacite.csv \
    --key-file /chemin/enclave/cle.bin --site-label <site> --output pseudo/ \
    --extraction-end 2026-03-01T00:00:00+01:00
PYTHONPATH=src python -m hospitalos.twin train --input pseudo/ --output resultats/
PYTHONPATH=src python -m hospitalos.twin calibrate --input pseudo/ --output calibration.json
```

`train` refuse un export dont les identifiants ne sont pas des pseudonymes à clé (`S-…`, `U-…`).
Sans `--extraction-end` ni `extraction.json`, la date d'extraction est prise au dernier horodatage
(borne inférieure). Il faut alors la renseigner, sinon les séjours en cours sont mal censurés.

## Contrat d'entrée (niveau B, mouvements au séjour)

`sejours.csv` : `sejour_id, uf_demandee, uf_accueil, provenance {urgences, programme, transfert},
heure_arrivee, heure_admission, heure_sortie (vide si le séjour est en cours), destination
{domicile, smr, had, ehpad, autre_etab, deces, autre}`, et en option `heure_decision_sortie`.
`capacite.csv` : `uf, lits_armes`. Horodatages ISO 8601 avec fuseau, tous antérieurs à la date
d'extraction. Toute autre colonne est refusée (minimisation), de même que les noms évoquant une
identité ou du texte libre (`forbidden_column`, partagé avec le contrat hybride). Une ligne
invalide est rejetée et comptée par motif fixe ; sa valeur n'est jamais recopiée.

## Pseudonymisation : garanties et limites

| Mesure | Effet |
|---|---|
| Jetons HMAC-SHA256 (clé ≥ 32 octets, jamais écrite), message encodé sans ambiguïté | Séjours et unités non reliables sans la clé ; même clé ⇒ mêmes jetons |
| Arrondi à l'heure | Supprime les minutes, souvent discriminantes |
| Décalage secret de ±26 semaines entières par site (date d'extraction comprise) | Dates calendaires masquées ; jour de semaine et heure conservés |
| Destinations < k (5) fusionnées en `autre` ; unités < k retirées | Limite les modalités rares |
| Calibration : taux et quantiles tronqués (2,5–97,5 %) sur cellules ≥ k, sinon mise en commun | Seul fichier destiné à pouvoir sortir de l'enclave, sous la règle des petits effectifs du partenaire |

**Modèle de menace du décalage** : il est unique par site, car le jumeau a besoin de la chronologie
relative des séjours simultanés. Quiconque connaît la vraie date d'un seul séjour et le retrouve
dans les données (par une combinaison rare unité / provenance / durée) retrouve le décalage du
site entier. Le décalage protège d'une lecture fortuite ; la vraie protection est l'enclave et le
contrôle d'accès.

**Changement d'heure** : le décalage est appliqué à des instants UTC. Un séjour décalé à travers
un changement d'heure s'affiche donc une heure plus tôt ou plus tard en heure locale. Le jumeau
travaille sur une grille en heure d'hiver fixe (UTC+1) : l'été, elle a une heure de retard sur
l'heure légale, et tous les profils sont ajustés et utilisés sur cette même grille. En contrepartie,
aucun résultat ne dépend de la clé ni du décalage.

**Limites** : des données pseudonymisées restent des données personnelles de santé (RGPD). Le
traitement se fait dans l'enclave du partenaire, sous MR-004 ou autorisation, avec analyse d'impact
(note de cadrage E2). La saisonnalité annuelle est décalée d'au plus six mois. Un séjour très long ou
une combinaison rare reste un quasi-identifiant : la pseudonymisation réduit l'exposition, elle
n'anonymise pas.

## Modèle causal du jumeau

Modèle structurel horaire :

- **exogène U** (fixé avant toute simulation) : arrivées avec provenance et unité demandée, durée
  clinique (admission → décision médicale de sortie), destination, délai d'aval observé en pratique
  habituelle, un tirage uniforme par patient pour l'effet incertain d'une action, capacité par unité
  et par heure, **état initial observé** (patients présents avec leurs durées restantes, file
  d'attente avec l'attente déjà écoulée) ;
- **endogène V** : file d'attente, recensement, unité d'accueil, sorties, hébergements,
  déprogrammations ;
- **pratique habituelle intégrée** : placement FIFO dans l'unité demandée, hébergement dans l'unité
  la plus libre après `outlier_after_h` heures (ajusté sur la médiane observée des hébergements des
  semaines d'apprentissage), admission programmée annulée faute de lit.

Les trois étapes de Pearl : **abduction** (pour un séjour observé, et pour l'état de départ, les
termes exogènes sont lus dans les données) ; **action** (on modifie la décision à l'heure *t* sur un
état cloné) ; **prédiction** (on déroule le jumeau avec les mêmes tirages). Les écarts entre branches
sont donc des contrefactuels du jumeau sans bruit d'échantillonnage.

**Observabilité** : les durées restantes (clinique et aval) sont des termes exogènes que l'hôpital
ne connaît pas. Politiques, masques et ciblage des actions n'utilisent que ce qui est observable au
moment de décider : recensement, file et attentes, heure d'admission, et heure de la décision
médicale de sortie une fois prise.

Actions (une par heure, ou rien) :

- `accelerer_aval(u)` : accélérer l'aval du patient de l'unité *u* médicalement sortant qui attend
  depuis le plus longtemps (budget quotidien) ;
- `ouvrir_lit(u)` : lit supplémentaire pendant 24 h, plafonné ;
- `heberger(u)` : placer tout de suite en *u* le plus ancien patient en attente d'une autre unité.

Récompense : − (attente lit en patient-heures + 2 × hébergements + 4 × déprogrammations
+ 0,4 × lits supplémentaires-heure + 0,5 × accélération d'aval). Ces poids sont des choix de
recherche, à fixer avec les équipes. Avec ces poids, un hébergement « coûte » 2 patient-heures
d'attente : c'est ce qui rend l'hébergement précoce si rentable dans le jumeau.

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
   chacune contre « ne rien faire » sur des branches clonées (horizon 24 h, entièrement dans
   l'épisode). La récompense *rᵢ* est un avantage contrefactuel ; une tentative réussit si
   *rᵢ* ≥ 1 patient-heure évitée.
2. **Indices privilégiés** χ(a) : la meilleure tentative réussie du groupe (« solution correcte »
   de la reformulation SDPO) et le retour contrefactuel de chaque tentative évaluée (« sortie
   d'environnement »). Variante `indice_complet` : le contrefactuel de toutes les actions faisables.
3. **Auto-professeur** : le même réseau, entrée d'indices activée,
   `logit_T(a) = θ_T[k(a)]·ψ(s,a) + β_T·χ(a)`, avec θ_T, β_T moyennes mobiles exponentielles
   (professeur régularisé, SDPO §2.3). Les poids d'indices β sont appris par RL sur la politique
   « avec indices ».
4. **Élève** (sans entrée d'indices) :
   `L = λ · PPO-GRPO(rᵢ − moyenne r) + (1 − λ) · w(s) · D(π_θ(·|s) ‖ sg π_T(·|s, indice))`,
   récompenses divisées par une échelle fixe (pas de normalisation par l'écart type), ratio écrêté
   à ε = 0,2 contre la politique d'échantillonnage car chaque lot sert 25 époques ;
   D = KL inverse (équation 1 de SDPO, sur toute la distribution d'actions) ou Jensen-Shannon ;
   w(s) = 1, ou `[p(1−p)]^½` normalisé sur les états où 0 < p < 1 (SC-SDPO, *p* = taux de réussite
   du groupe). λ = 0,5 par défaut (hybride) ; λ = 0 donne SDPO pur, λ = 1 GRPO pur.

L'élève ne reçoit jamais χ : `SoftmaxPolicy.logits` n'a pas d'argument d'indice (test
`test_student_never_sees_the_privileged_hint`). Les gradients sont vérifiés par différences finies
pour KL inverse et JSD et pour λ ∈ {0 ; 0,5 ; 1}.

**Limites de l'adaptation**, à lire avant tout résultat :

- un professeur LLM lit son indice en contexte avec des capacités acquises au pré-entraînement.
  Ici l'indice entre par deux poids scalaires β. Mesuré : le poids « solution réussie » passe de 2,0
  à 2,05–2,10, le poids « retour contrefactuel » de 1,0 à 1,4–1,7. Le professeur est donc proche
  d'un basculement de forme fixe de l'élève vers les actions bien notées ;
- le gain du professeur sur l'élève (+0,32 à +0,42 unité de récompense par état, soit 1,3 à
  1,7 patient-heure sur 24 h) est **positif par construction** : l'indice contient la récompense
  elle-même. C'est un contrôle de cohérence, pas une preuve d'apprentissage ;
- la politique est un softmax linéaire sur des caractéristiques partagées entre unités (transposable
  à un site de taille différente) ; le « top-K des logits » est sans objet (16 actions).

## Protocole d'évaluation

- **Découpage temporel strict** : semaines 0–1 = préchauffage de l'extraction (recensement
  incomplet, jamais utilisées comme départ). L'apprentissage voit l'export **tel qu'extrait à la
  coupure** (`as_of`) et tire ses semaines avant la dernière semaine d'apprentissage, très censurée.
  Les 4 semaines de test sont rejouées à l'identique **depuis le recensement observé**, chacune
  suivie de 72 h en pratique habituelle. La semaine qui suit le test fournit cette queue.
- **Porte de fidélité** (pratique habituelle, semaines de test) : erreur relative du recensement
  ≤ 15 % et heures de file jumeau / observées dans [0,67 ; 1,5]. En cas d'échec, le rapport est
  marqué non interprétable.
- **Références** : pratique habituelle ; `regle_aval` (règle experte, non réglée) ;
  `regle_hebergement` et `regle_hebergement_aval`, seuil réglé dans {0, 1, 2, 3, 4, 6} h sur
  8 épisodes d'apprentissage.
- **Comparaison appariée** : chaque politique sur chaque épisode avec les mêmes tirages. Écarts
  contre la pratique habituelle **et contre `regle_hebergement`**, IC 95 % de Student apparié. Aussi
  sur les semaines de test rejouées sous stress (crise d'aval, épidémie).
- **Sensibilité** : les politiques figées sont réévaluées sous quatre hypothèses d'effet
  alternatives (hébergement qui allonge le séjour de 40 %, aval peu ou très efficace, lits
  supplémentaires moins chers).
- **Alignement contrefactuel** (diagnostic seulement, circulaire pour les variantes distillées) :
  Spearman entre logits et contrefactuels du jumeau, accord top-1, regret.
- **Oracle du jumeau** : recherche contrefactuelle à un pas à chaque heure, sur 2 semaines. C'est
  une référence forte, pas une borne.
- **Ablations** : `grpo` (retour scalaire seul), `sdpo_pur`, `sc_sdpo`, `indice_complet`.

## Résultats du banc v1 sur l'export de substitution (historique, après revue)

Commande : `python -m hospitalos.twin demo --seed {0,1,2}` (16 semaines : 2 de préchauffage,
9 d'apprentissage, 4 de test, 1 de queue ; 12 itérations × 4 épisodes augmentés ; ≈ 35 s par graine
sur un CPU). La graine change à la fois l'export de substitution et l'entraînement ; le résultat
est identique d'une clé jetable à l'autre. **Ces chiffres ne décrivent aucun hôpital.**

**Fidélité** : erreur relative du recensement 1,5–1,6 % (contre 9 à 23 % avant la revue) ; heures
de file jumeau / observées 0,88 · 0,80 · 0,99 (0,76 à 1,04 selon la semaine). La porte passe sur
les trois graines. Le jumeau sous-estime encore un peu l'attente, de 0 à 20 %.

**Semaines de test rejouées** : écart apparié de récompense (patient-heures équivalentes sur une
semaine plus 72 h de queue, 4 épisodes, IC 95 % de Student) contre la pratique habituelle, par
graine. La règle d'hébergement est réglée à 1 h sur les trois graines.

| Politique | Graine 0 | Graine 1 | Graine 2 |
|---|---|---|---|
| règle aval (non réglée) | +30 [−45 ; +105] | +28 [−45 ; +101] | +79 [−9 ; +167] |
| **règle d'hébergement (1 h)** | +120 [−1 ; +240] | +88 [+9 ; +168] | +132 [+25 ; +239] |
| règle hébergement + aval | +105 [−3 ; +213] | +81 [−43 ; +205] | +122 [−21 ; +265] |
| hybride RL + SDPO | +98 [−21 ; +217] | +92 [−51 ; +236] | +154 [−34 ; +342] |
| GRPO | +108 [−7 ; +222] | +86 [−10 ; +183] | +145 [−16 ; +305] |
| SDPO pur | +108 [−4 ; +220] | +77 [−65 ; +219] | +171 [−33 ; +376] |
| SC-SDPO | +94 [−14 ; +202] | +93 [−3 ; +189] | +140 [−11 ; +290] |
| indice complet | +110 [−14 ; +233] | +94 [−51 ; +239] | +191 [−64 ; +447] |

**Le test qui compte** : écart apparié de récompense **contre la règle d'hébergement**.

| Politique | Graine 0 | Graine 1 | Graine 2 |
|---|---|---|---|
| hybride RL + SDPO | −21 [−81 ; +38] | +4 [−63 ; +71] | +22 [−80 ; +125] |
| GRPO | −12 [−51 ; +28] | −2 [−33 ; +29] | +13 [−41 ; +67] |
| SDPO pur | −11 [−64 ; +41] | −12 [−90 ; +67] | +39 [−66 ; +145] |
| SC-SDPO | −26 [−39 ; −12] | +5 [−25 ; +35] | +8 [−37 ; +53] |
| indice complet | −10 [−34 ; +14] | +6 [−76 ; +88] | +59 [−99 ; +218] |
| règle hébergement + aval | −14 [−47 ; +18] | −7 [−57 ; +43] | −10 [−58 ; +39] |
| règle aval | −89 [−174 ; −5] | −60 [−79 ; −41] | −53 [−73 ; −33] |

Sur 15 comparaisons (5 variantes × 3 graines), aucune politique apprise ne bat la règle de façon
significative ; une seule est significativement moins bonne (SC-SDPO, graine 0). Attente avant
lit : −107 à −140 patient-heures pour la règle, −122 à −184 pour l'hybride, au prix de 3 à 8
hébergements de plus par semaine dans les deux cas. Sous stress, même constat : pour toutes
les politiques apprises, l'IC de l'écart contre la règle contient zéro (hybride : −16, +58, +150,
avec des IC de ±70 à ±400).

**Oracle du jumeau** (2 semaines, récompense contre la pratique habituelle) : règle d'hébergement
+126 · +103 · +83 ; hybride +113 · +130 · +77 ; oracle +113 · +138 · +57. La règle à un paramètre
fait mieux que la recherche contrefactuelle myope sur deux graines.

**Sensibilité aux hypothèses** (récompense contre la pratique habituelle, politiques figées) : si
l'hébergement allonge le séjour de 40 % au lieu de 15 %, la règle donne encore +109 · +70 · +96 et
l'hybride +93 · +83 · +84. Le bénéfice de l'hébergement précoce survit donc à cette hypothèse. Seules
les politiques qui accélèrent l'aval gagnent quand l'aval est supposé très efficace (règle
hébergement + aval +117 · +95 · +181 ; hybride +111 · +105 · +187). Ces quatre hypothèses restent
dans la même famille de modèles : elles ne remplacent pas une estimation des effets.

**Alignement contrefactuel** (112 états de test par graine, diagnostic) :

| Politique | Spearman | Top-1 | Regret moyen | Heures de branches simulées |
|---|---|---|---|---|
| hybride RL + SDPO | 0,65 · 0,59 · 0,59 | 24–37 % | 2,0–2,5 | ≈ 102 000 |
| GRPO | 0,62 · 0,67 · 0,53 | 24–61 % | 1,8–3,1 | ≈ 103 000 |
| SDPO pur | 0,71 · 0,59 · 0,55 | 28–46 % | 1,8–3,1 | ≈ 97 000 |
| SC-SDPO | 0,60 · 0,56 · 0,52 | 13–34 % | 2,5–2,8 | ≈ 99 000 |
| indice complet | 0,62 · 0,58 · 0,52 | 23–28 % | 2,2–2,8 | ≈ 282 000 |

« Ne rien faire » a un regret de 2,5 à 4,2. Avant la revue, les variantes distillées semblaient
mieux alignées que GRPO (Spearman 0,73–0,81 contre 0,60–0,65) : **cet avantage a disparu**. Il a
disparu en même temps que les caractéristiques qui donnaient les durées restantes cachées, alors
même que la cible de distillation dépend de ces durées. Plusieurs correctifs ont été appliqués
ensemble : nous n'avons pas isolé lequel l'explique.

Lecture :

- Dans ce jumeau, avec ces poids de récompense, le problème est dominé par un seul levier,
  l'hébergement précoce. Une règle à un paramètre le capte entièrement. Tout l'appareil RL + SDPO
  ne se justifie pas ici.
- Aucune différence entre l'hybride, GRPO, SDPO pur, SC-SDPO et l'indice complet n'est mesurable avec
  4 semaines de test par graine. Les IC de l'ordre de ±60 à ±150 sur la récompense hebdomadaire
  sont le vrai plancher de bruit de ce protocole.
- L'indice complet coûte 2,8 fois plus de simulation sans gain mesurable.
- Le résultat positif solide de cette revue est méthodologique : un jumeau qui reproduit
  l'export à 1,5 % près, un protocole sans fuite et des références qui obligent toute méthode
  apprise à battre une règle simple.

## Prochaines étapes

1. Fait (banc v2, `BANC_V2.md`) : levier à effet différé, 3 profils de site × 3 graines,
   11 semaines de test, critère préenregistré contre la meilleure règle réglée. Résultat : ÉCHEC.
   Banc v3 **préenregistré** ([`PREREGISTRATION_BANC_V3.md`](PREREGISTRATION_BANC_V3.md), pas
   encore implémenté). Il prévoit :
   - un horizon et une queue de 168 h ;
   - 15 grappes neuves (graines 3 à 7) ;
   - des grilles de règles qui ne saturent pas et 16 épisodes de réglage ;
   - des destinations censurées tirées conditionnellement à l'observable ;
   - des β appris en validation croisée sur une réplique indépendante des branches, pour que β
     puisse baisser.
2. Remplacer la politique linéaire par une politique capable d'absorber l'amélioration du
   déroulement (l'oracle clairvoyant fait +26 contre la règle, l'élève −11), ou planifier en ligne
   sur des futurs simulés plutôt que distiller.
3. Exécuter la chaîne dans l'enclave d'un partenaire sur un export réel de niveau B, après accord
   DPO et cadre MR-004 ; ne sortir que `calibration.json` et le rapport, après contrôle des petits
   effectifs. Ne lire les écarts de politique que si la porte de fidélité passe.
4. Remplacer les effets d'action supposés par des effets estimés là où des traces existent
   (demandes ViaTrajectoire horodatées, ouvertures de lits annoncées).
