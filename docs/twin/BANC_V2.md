# Banc v2 du jumeau numérique : un levier à effet différé, une campagne préenregistrée

Statut : `PROTOTYPE_UNVALIDATED` · exports synthétiques de substitution uniquement · **ces chiffres
ne décrivent aucun hôpital**. Préenregistrement : [`PREREGISTRATION_BANC_V2.md`](PREREGISTRATION_BANC_V2.md),
poussé (commit `08c6583`) avant toute ligne de code du banc v2.

## Verdict

**ÉCHEC du critère principal, deux fois.** Sur 9 grappes (3 profils de site × 3 graines,
11 semaines de test chacune), l'hybride RL + SDPO fait **moins bien** que la meilleure règle simple
réglée :

| Exécution | Code | Δ hybride − meilleure règle (patient-heures équivalentes / semaine) |
|---|---|---|
| 1 | `886d5a3` | −12,0 [−21,4 ; −2,7] |
| 2 (après revue R1) | `dd9a384` | **−10,4 [−20,7 ; −0,05]** |

L'exécution 2 est le résultat de référence : elle corrige deux défauts d'implémentation trouvés en
revue (une fuite de destination, des flux aléatoires partagés) et relance toute la campagne, comme
le préenregistrement l'exige. Aucun écart au plan n'est détecté. Le rapport complet est dans
[`CAMPAGNE_BANC_V2.md`](CAMPAGNE_BANC_V2.md). L'exécution 1 est conservée dans
[`CAMPAGNE_BANC_V2_EXECUTION_1.md`](CAMPAGNE_BANC_V2_EXECUTION_1.md).

Ce verdict a une portée limitée : avec l'horizon et la queue de 72 h préenregistrés, l'évaluation et
les cibles apprises ne voient qu'une petite partie de l'effet du levier différé. La comparaison est
donc biaisée contre les méthodes apprises sur ce levier (voir *Limites*, et l'exécution
exploratoire de 168 h).

## Pourquoi un banc v2

Sur le banc v1, une règle à un paramètre (« héberger la tête de file après 1 h ») captait tout le
gain (`README.md`). Un banc où une règle myope suffit ne départage pas les méthodes. Le banc v2
ajoute, **sans toucher aux poids de la récompense**, un levier qu'il faut anticiper sous
incertitude :

- **orientation prévue observable** : chaque patient a un besoin d'aval vrai, caché (SMR, EHPAD,
  HAD, autre établissement). L'équipe voit une orientation prévue, exacte 8 fois sur 10 (hypothèse,
  non identifiée par les données) ;
- **`demander_aval(u)`** : demande anticipée pour le patient de l'unité *u* au plus long séjour
  écoulé parmi ceux orientés « aval », pas encore sortants et pas encore demandés. Budget de 4 par
  jour, coût 0,5. Si l'offre arrive après la décision médicale de sortie *d*, l'attente d'aval
  restante devient *t_r* + *D* − *d* : on gagne *d* − *t_r* heures. Si elle arrive avant, elle est
  perdue (sauf si `offer_held`) et la demande repart à *d*. Une mauvaise orientation coûte la
  demande, sans effet ;
- **pratique habituelle plus fidèle** : délai avant hébergement tiré par patient dans la
  distribution observée à l'apprentissage, au lieu de la médiane ;
- **effets non identifiés** : les méthodes apprises s'entraînent sous un a priori déclaré sur les
  effets (succès et durée de l'accélération d'aval, allongement des hébergés, fiabilité de
  l'orientation, offre conservée). Les règles sont réglées, et tout est évalué, sous la
  configuration de base.

Méthodes, toutes au même budget : quatre familles de règles réglées sur 8 épisodes d'apprentissage
(hébergement, hébergement + aval, demande d'aval à *f* × la médiane de durée de l'unité, et leur
produit). Méthodes apprises : hybride RL + SDPO (λ = 0,5), GRPO, SDPO pur, SC-SDPO et
`professeur_fige` (β fixé à l'a priori), avec 12 itérations × 4 épisodes, des groupes de 6 et un
horizon contrefactuel de 72 h. Les branches contrefactuelles sont prolongées par la **meilleure
règle** : les cibles sont des Q de la règle, et l'apprentissage vise à améliorer la règle (au sens
du déroulement de Bertsekas), puis à distiller cette amélioration dans une politique sans jumeau.

## Boucle d'agents

Demande : « corrige ces défauts avec des agents loop ». Règle préenregistrée : correcteurs en
parallèle, puis relecteur hostile ; au plus 3 tours ; arrêt dès qu'un tour ne trouve ni défaut
critique ni défaut majeur. Un défaut d'implémentation peut être corrigé s'il est déclaré et si la
campagne complète est relancée.

| Étape | Agent | Résultat |
|---|---|---|
| Préenregistrement | — | `PREREGISTRATION_BANC_V2.md` poussé avant le code |
| W1 banc | correcteur | levier `demander_aval`, orientation, délais d'hébergement par patient, a priori sur les effets, 18 tests |
| W2 méthode | correcteur | continuation par une règle fournie, β par type d'action, `professeur_fige`, a priori à l'entraînement |
| W3 attribution | expérimentateur | voir ci-dessous |
| W4 protocole | correcteur | profils de site A/B/C, registre des règles, oracle par déroulement, campagne à 9 grappes, Holm |
| Intégration | orchestrateur | câblage, queue de 72 h des épisodes d'apprentissage (déclarée), exécution 1 |
| Revue R1 | relecteur hostile | 0 critique, 2 majeurs, 9 mineurs (ci-dessous) |
| Corrections R1 | orchestrateur | `dd9a384`, 11 tests, exécution 2, exécution exploratoire |
| Revue R2 | relecteur hostile | voir *Revue R2* |

**Attribution (W3)** de l'avantage d'alignement que les variantes distillées affichaient avant la
première revue. Sur l'ancien protocole, retirer seulement la fuite des durées cachées supprime
environ 80 % de l'écart de Spearman distillé − GRPO (+0,157 → +0,033, trois graines sur trois). Sur
le nouveau protocole, remettre la fuite ne restaure que 14 à 24 % de l'écart (+0,027 contre +0,006,
dans le bruit). La fuite gonflait donc l'alignement, pas les résultats. Le reste vient des autres
correctifs pris ensemble, non isolés.

## Revue R1 et corrections

| # | Gravité | Constat | Suite donnée |
|---|---|---|---|
| M1 | majeur | L'horizon contrefactuel (72 h) et la queue (72 h) ne voient qu'une petite partie de l'effet de `demander_aval`. Mesuré : 4 à 13 % des lits-heures libérés tombent dans les 72 h suivant la demande, et 39 à 52 % dans l'épisode évalué. Les cibles apprises sont presque aveugles au levier, alors que les règles sont réglées sur un retour qui en voit environ la moitié. | Paramètres préenregistrés, donc non modifiés. Limite déclarée ; diagnostic `request_timing` dans chaque rapport ; exécution exploratoire déclarée à 168 h. |
| M2 | majeur | « Apprendre β » est une rampe par construction. Le gradient sur l'indice « solution » vaut q_w (r_w − V) ≥ 0, et la somme sur l'indice « retour » vaut Var_q(r) ≥ 0. S3 ne peut donc pas mesurer ce qu'annonce son intitulé. | S3 renommé ; texte déclaré corrigé ; décompte automatique des pas de β ≥ 0 (2587 sur 2592 à l'exécution 2). Méthode inchangée, car elle est figée. |
| m1 | mineur | L'item 3 du préenregistrement (corriger la sous-estimation de l'attente) n'était pas vérifié. | Fidélité v1 rapportée à côté de la v2. Résultat : **non atteint** (voir *Limites*). |
| m2 | mineur | La grille `regle_demande_aval(f)` est dégénérée : le budget est saturé. | Les ex aequo de réglage sont signalés ; *f* est déclaré non contraignant. |
| m3 | mineur | Flux aléatoires partagés entre profils et décalés entre graines. | **Corrigé** : flux dérivés par `SeedSequence` (usage, graine, profil, semaine). |
| m4 | mineur | Les destinations postérieures à la coupure fuyaient dans l'apprentissage. | **Corrigé** : destination inconnue pour un séjour en cours, exclue des parts calibrées et tirée des séjours terminés de l'unité. |
| m5 | mineur | Les contrôles d'écart ne pouvaient pas se déclencher. | Protocole relu dans les résultats d'entraînement ; comparaison à un instantané figé de toutes les configurations. |
| m6–m9 | mineur | Changements de méthode depuis la v1 non déclarés ; oracle clairvoyant non signalé ; texte obsolète ; calibration des profils. | Déclarés ou signalés ; oracle marqué clairvoyant. |

## Résultats (exécution 2, référence)

**Fidélité** : la porte passe sur les 9 grappes. L'erreur relative du recensement va de 1,3 à
3,1 % ; le ratio des heures de file jumeau / observées, de 0,82 à 1,13.

**Gain contre la pratique habituelle** (moyenne sur les grappes, patient-heures équivalentes par
semaine de test) : meilleure règle +88,5 ; hybride +78,1 ; GRPO +77,5 ; `regle_demande_aval`
seule +4,2. L'hybride réduit davantage l'attente avant lit que la meilleure règle, par exemple
−120 contre −100 patient-heures sur A_graine0. Il le paie en hébergements, ce qui fait baisser la
récompense.

**Critères secondaires** (Holm sur S1–S3) : aucun rejet.

| Comparaison | Exécution 1 | Exécution 2 |
|---|---|---|
| S1 hybride − GRPO | +0,8 [−8,2 ; +9,8] | +0,6 [−3,7 ; +4,9] |
| S2 SDPO pur − règle | −11,3 (p Holm 0,13) | −8,0 (p Holm 0,74) |
| S2 SC-SDPO − règle | −9,9 (p Holm 0,13) | −9,3 (p Holm 0,30) |
| S2 GRPO − règle | −12,9 [−21,5 ; −4,3], **rejet** (p Holm 0,049) | −11,0 [−22,0 ; −0,0] (p Holm 0,30) |
| S2 professeur figé − règle | −13,5, **rejet** (p Holm 0,049) | −10,9 [−22,1 ; +0,3] (p Holm 0,30) |
| S3 β croissant − β figé | +1,5 [−2,6 ; +5,6] | +0,5 [−5,6 ; +6,7] |

Les deux rejets de l'exécution 1 ne survivent pas aux corrections. Ils étaient à la limite du
seuil : il ne faut pas les lire comme des résultats.

**Descriptifs** (exécution 2) :

- **S4, poids de l'hébergement** : à w = 6, hybride −21,2 et GRPO −22,7 contre la meilleure règle
  re-réglée ; à w = 12, hybride −22,2 et GRPO −40,0. Plus l'hébergement coûte, plus l'écart se
  creuse.
- **S5, hypothèses alternatives** : les politiques apprises restent sous la meilleure règle dans
  les 6 hypothèses, de −5,6 à −14,4.
- **S6, alignement contrefactuel** (Spearman) : de 0,64 à 0,70 pour toutes les variantes ;
  « ne rien faire » a un regret de 3,76.
- **Levier différé** (horizon 72 h) : seuls 10 à 13 % des lits-heures libérés par une demande
  efficace tombent dans l'horizon, 45 à 50 % dans l'épisode évalué. Pour 59 à 70 % des demandes,
  la nouvelle sortie tombe après l'horizon ; le délai médian demande → sortie est de 90 à 99 h.
  `regle_combinee` et l'hybride laissent, par grappe, 33 et 27 demandes sur besoin vrai en
  attente à la fin de l'épisode : leur coût est compté, pas leur bénéfice.
- **Oracle de déroulement sur la meilleure règle** (clairvoyant, 2 semaines par grappe) :
  +26,2 [+15,0 ; +37,5] contre la meilleure règle, quand l'hybride fait −10,9 sur le même
  sous-ensemble.

## Lecture

1. Sous le protocole préenregistré, rien ne montre que l'hybride RL + SDPO, ni aucune variante
   apprise, bat une règle simple réglée. L'écart est même négatif.
2. La distillation (S1) et l'apprentissage des β (S3) n'apportent rien de mesurable. S3, de toute
   façon, ne mesure pas une lecture des indices apprise des données (M2).
3. Une anticipation parfaite fait mieux que la règle (+26), mais l'oracle voit le futur réalisé de
   la semaine. Ce +26 est un plafond de ce que vaut la planification, pas une politique atteignable.
   La politique linéaire distillée n'en capte rien.
4. Le levier différé est presque invisible pour l'apprentissage à 72 h (M1). Une conclusion du
   type « l'anticipation ne paie pas » serait donc abusive. L'exécution exploratoire répond à la
   question « et avec 168 h ? ».

## Limites

- **Horizon** (M1) : voir ci-dessus. Paramètre préenregistré, non modifié dans la campagne de
  référence.
- **Item 3 non atteint** : le délai d'hébergement tiré par patient ne corrige pas la
  sous-estimation de l'attente. Le ratio moyen des heures de file vaut 0,923 contre 0,913 au
  banc v1 ; il est plus proche de 1 dans 5 grappes sur 9, et l'erreur de recensement est plus
  faible dans 4 grappes sur 9. Le jumeau sous-estime encore l'attente d'environ 8 %.
- **Règle de demande dégénérée** : avec 4 demandes par jour, le budget s'épuise chaque nuit pour
  presque tout *f* ; la meilleure règle a un ex aequo de réglage dans 7 grappes sur 9.
- **β croissant par construction** (M2) ; la méthode de la v2 diffère de la v1 (β 4 × 2, pas de
  0,25), ce qui est déclaré mais non préenregistré.
- **Sélection bruitée de la meilleure règle** : elle est choisie sur 8 épisodes de réglage. Sur le
  test, une autre famille réglée la bat dans 3 grappes sur 9. Le comparateur principal est donc
  lui-même bruité, ce qui ne change pas le sens du résultat.
- **Données synthétiques** : profils B et C dérivés du profil A ; aucun export réel.

## Exécution exploratoire : horizon et queue de 168 h (hors critère)

*En cours.*

## Revue R2

*En cours.*

## Reproduire

```bash
# campagne de référence (≈ 10 min sur 4 CPU)
PYTHONPATH=src python -m hospitalos.twin campaign --workdir runs/campagne_v2 --jobs 4
# exploratoire, déclarée comme écart au plan
PYTHONPATH=src python -m hospitalos.twin campaign --workdir runs/campagne_v2_168h --jobs 4 \
    --horizon 168 --tail 168 --outlier-weights ""
```
