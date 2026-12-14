<!-- Exécution EXPLORATOIRE du banc v2 (hors critère préenregistré), code dd9a384 : horizon contrefactuel et queue de 168 h, S4 omis ; écarts déclarés ci-dessous. Agrégation recalculée sans réentraînement avec le code final (repool). Les choix déclarés qui citent des chiffres (−10,4, −9,6, −8,3) se rapportent à l'exécution 2. Commande : python -m hospitalos.twin campaign --workdir DOSSIER --jobs 4 --horizon 168 --tail 168 --outlier-weights "" -->

# Campagne préenregistrée du banc v2 : hybride RL + SDPO contre la meilleure règle

Statut : `PROTOTYPE_UNVALIDATED` · exports synthétiques de substitution uniquement · préenregistrement : `docs/twin/PREREGISTRATION_BANC_V2.md`. Ces chiffres ne décrivent aucun hôpital.

## Critère principal (texte préenregistré)

> Δ = récompense(hybride RL + SDPO) − récompense(meilleure règle), apparié par semaine de test
> (fenêtre plus queue de 72 h), poids de base, configuration de base.
>
> - Unité statistique : la moyenne de Δ par grappe ; estimation = moyenne sur les grappes.
> - Intervalle : IC 95 % de Student sur les grappes (8 ddl si les 9 grappes sont retenues).
> - **Succès si la borne basse est > 0.** Sinon : « pas de preuve que l'hybride bat la meilleure
>   règle ».
> - Exclusion : une grappe dont la porte de fidélité échoue (recensement ≤ 15 %, heures de file dans
>   [0,67 ; 1,5]) est exclue et déclarée.

## Verdict : ÉCHEC : pas de preuve que l'hybride bat la meilleure règle

Δ moyen (hybride RL + SDPO − meilleure règle) : -6.2 [-32.4 ; +20.1] patient-heures équivalentes par semaine de test, sur 9 grappes retenues (8 ddl).

## Grappes

| Grappe | Profil | Graine | Erreur rel. recensement | Ratio file jumeau/observé | Ratio file v1 | Retenue | Meilleure règle | Ex aequo | Δ hybride − meilleure règle | Semaines de test | Durée (s) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A_graine0 | A | 0 | 1.9% | 0.85 | 0.84 | oui | regle_hebergement_aval (threshold_h = 1) | 1 | +1.9 | 11 | 276 |
| A_graine1 | A | 1 | 1.8% | 0.97 | 0.91 | oui | regle_hebergement_aval (threshold_h = 1) | 1 | +2.7 | 11 | 281 |
| A_graine2 | A | 2 | 1.5% | 0.95 | 1.04 | oui | regle_hebergement_aval (threshold_h = 2) | 0 | +2.6 | 11 | 286 |
| B_graine0 | B | 0 | 2.4% | 0.93 | 0.90 | oui | regle_combinee (threshold_h = 1, fraction = 0.25) | 1 | -9.8 | 11 | 226 |
| B_graine1 | B | 1 | 3.5% | 1.07 | 1.02 | oui | regle_combinee (threshold_h = 1, fraction = 0.25) | 1 | -86.1 | 11 | 232 |
| B_graine2 | B | 2 | 2.3% | 0.95 | 1.02 | oui | regle_combinee (threshold_h = 2, fraction = 0.75) | 0 | -2.1 | 11 | 205 |
| C_graine0 | C | 0 | 1.5% | 0.86 | 0.83 | oui | regle_hebergement_aval (threshold_h = 4) | 0 | +45.5 | 11 | 348 |
| C_graine1 | C | 1 | 1.8% | 0.81 | 0.80 | oui | regle_combinee (threshold_h = 1, fraction = 0.75) | 5 | -8.5 | 11 | 376 |
| C_graine2 | C | 2 | 1.8% | 0.85 | 0.82 | oui | regle_hebergement_aval (threshold_h = 1) | 1 | -2.0 | 11 | 344 |

Ex aequo : autres points de grille de même récompense de réglage que la meilleure règle (la valeur retenue vient alors du départage). La plupart sont structurels : h = 0 et h = 1 donnent la même politique, car tout patient encore en file à la décision a attendu au moins 1 h ; les autres viennent d'un axe non contraignant (f, budget de demandes saturé). Ratio file v1 : même rejeu avec la pratique habituelle du banc v1 (délai médian).

Item 3 du banc v2 (délai d'hébergement tiré par patient au lieu de la médiane) : ratio moyen des heures de file 0.915 contre 0.910 au banc v1 ; plus proche de 1 dans 6 grappes sur 9 ; erreur de recensement plus faible dans 1 grappes sur 9. Correction de la sous-estimation de l'attente : **non confirmée** ; le jumeau reste 8% sous l'attente observée (banc v1 : 9%).

## Exclusions

Aucune grappe exclue.

## Critères secondaires (Holm sur la famille S1–S3, α = 0,05)

| Comparaison | Description | Grappes | Δ moyen [IC 95 %] | p | p Holm | Rejet |
|---|---|---|---|---|---|---|
| S1 | hybride − GRPO (apport propre de la distillation) | 9 | +12.2 [-8.5 ; +32.9] | 0.210 | 1.000 | non |
| S2_sdpo_pur | SDPO pur − meilleure règle | 9 | -2.7 [-15.9 ; +10.4] | 0.647 | 1.000 | non |
| S2_sc_sdpo | SC-SDPO − meilleure règle | 9 | -1.9 [-15.2 ; +11.4] | 0.756 | 1.000 | non |
| S2_grpo | GRPO − meilleure règle | 9 | -18.4 [-36.1 ; -0.7] | 0.043 | 0.258 | non |
| S2_professeur_fige | professeur figé − meilleure règle | 9 | +6.3 [-12.9 ; +25.5] | 0.472 | 1.000 | non |
| S3 | hybride − professeur figé (β croissant par construction − β figé ; pas une lecture des indices apprise des données) | 9 | -12.5 [-49.5 ; +24.6] | 0.460 | 1.000 | non |

Pas de β ≥ 0 : 2580 sur 2592 (variantes hybride_rl_sdpo, sdpo_pur, sc_sdpo, toutes grappes et itérations) : β croît par construction (voir les choix déclarés), S3 ne mesure pas une lecture des indices apprise des données.

## Descriptifs, sans test

### S4 : sensibilité au poids de l'hébergement (règles re-réglées, ré-entraînement)

Non calculé.

### S5 : robustesse des politiques figées aux hypothèses alternatives

| Hypothèse | Politique | Δ vs meilleure règle |
|---|---|---|
| hebergement_couteux | pratique_habituelle | -84.6 [-112.7 ; -56.4] |
| hebergement_couteux | grpo | -18.1 [-32.9 ; -3.4] |
| hebergement_couteux | hybride_rl_sdpo | -4.4 [-26.0 ; +17.1] |
| aval_peu_efficace | pratique_habituelle | -80.6 [-109.6 ; -51.7] |
| aval_peu_efficace | grpo | -22.5 [-45.5 ; +0.4] |
| aval_peu_efficace | hybride_rl_sdpo | -6.8 [-36.7 ; +23.1] |
| aval_tres_efficace | pratique_habituelle | -97.9 [-126.7 ; -69.0] |
| aval_tres_efficace | grpo | -11.1 [-27.3 ; +5.0] |
| aval_tres_efficace | hybride_rl_sdpo | -3.8 [-22.8 ; +15.3] |
| lits_supp_moins_chers | pratique_habituelle | -89.5 [-117.8 ; -61.3] |
| lits_supp_moins_chers | grpo | -13.8 [-31.4 ; +3.9] |
| lits_supp_moins_chers | hybride_rl_sdpo | +2.8 [-10.1 ; +15.6] |
| orientation_peu_fiable | pratique_habituelle | -81.5 [-105.3 ; -57.7] |
| orientation_peu_fiable | grpo | -18.4 [-35.9 ; -0.9] |
| orientation_peu_fiable | hybride_rl_sdpo | -5.1 [-26.1 ; +16.0] |
| offre_conservee | pratique_habituelle | -97.7 [-132.4 ; -63.0] |
| offre_conservee | grpo | -7.1 [-33.5 ; +19.4] |
| offre_conservee | hybride_rl_sdpo | +4.5 [-28.6 ; +37.6] |

### S6 : alignement contrefactuel (diagnostic, circulaire pour les variantes distillées)

| Politique | Grappes | Spearman | Top-1 | Regret moyen | Regret « ne rien faire » |
|---|---|---|---|---|---|
| grpo | 9 | 0.47 | 15% | 7.17 | 7.89 |
| hybride_rl_sdpo | 9 | 0.51 | 19% | 6.98 | 7.89 |
| professeur_fige | 9 | 0.51 | 16% | 6.96 | 7.89 |
| sc_sdpo | 9 | 0.50 | 20% | 7.27 | 7.89 |
| sdpo_pur | 9 | 0.41 | 14% | 7.33 | 7.89 |

### Levier différé `demander_aval` : ce que voient l'évaluation et l'horizon (revue R1, M1)

Semaines de test. Demandes, efficaces et en attente : moyennes par grappe (zéros compris). Parts : lits-heures libérés par les demandes anticipées efficaces (entre la nouvelle sortie et la sortie en pratique habituelle), agrégés sur les grappes où la politique a des demandes efficaces, pondérés par ces lits-heures ; médiane : moyenne des médianes pondérée par les demandes efficaces.

| Politique | Grappes avec demandes efficaces | Demandes | Efficaces | En attente à la fin | Libérés dans l'épisode | Libérés dans l'horizon | Sortie au-delà de l'horizon | Médiane demande → sortie (h) |
|---|---|---|---|---|---|---|---|---|
| meilleure_regle | 4 / 9 | 135 | 51 | 6 | 67% | 41% | 28% | 115 |
| regle_combinee | 9 / 9 | 306 | 107 | 14 | 72% | 45% | 25% | 99 |
| hybride_rl_sdpo | 9 / 9 | 302 | 104 | 18 | 72% | 46% | 25% | 105 |

Horizon contrefactuel : 168 h.

### Oracle de déroulement sur la meilleure règle (hors critère ; clairvoyant : ses branches jouent le futur réalisé de la semaine de test)

| Politique | Δ vs meilleure règle (sous-ensemble) |
|---|---|
| oracle_deroulement | +53.9 [+32.1 ; +75.6] |
| hybride_rl_sdpo | -2.6 [-43.1 ; +37.9] |

## Écarts déclarés au préenregistrement

- Paramètre `tail_h` = 168 au lieu de 72 (préenregistré).
- Paramètre `outlier_weight_grid` = () au lieu de (2, 6, 12) (préenregistré).
- Paramètre `horizon_h` = 168 au lieu de 72 (préenregistré).

## Choix d'implémentation déclarés

- Meilleure règle : à récompense moyenne d'apprentissage égale : la famille enregistrée la première, puis, dans la famille, le dernier point de la grille (le plus proche de la pratique habituelle). La règle aval experte non réglée (`regle_aval`) reste une référence descriptive hors sélection.
- Δ par grappe : moyenne, sur les semaines de test, des écarts appariés recalculés à partir des valeurs par épisode du rapport (récompense de la fenêtre plus la queue de 72 h).
- Critères secondaires : test de Student bilatéral sur les moyennes par grappe, Holm à α = 0,05 sur les comparaisons S1–S3 disponibles ; un p indéfini (variance nulle) compte comme p = 1.
- S4 : au poids de base (2), l'exécution principale est réutilisée au lieu d'être ré-entraînée (résultat identique par construction : mêmes graines, mêmes épisodes).
- S5 : hypothèse appliquée seulement si tous ses champs existent dans `TwinConfig` ; les autres sont listées comme non applicables.
- Profils : B = 0,7 × lits, arrivées × 0,62, aval × 1,5 ; C = 1,4 × lits, urgences × 1,36, programmé × 1,5 en volume. Facteurs d'arrivée choisis pour une occupation proche de A (≈ 87 % mesurés sur les 30 semaines des graines 0–2, semaines de test comprises ; occupation seulement, aucune information de résultat).
- Graines : l'export de substitution d'une grappe utilise sa graine (0, 1 ou 2) ; les flux de réglage, de rejeu (par semaine), de stress, d'entraînement et de l'a priori sur les effets sont dérivés par `SeedSequence` de (usage, graine, profil, semaine), donc indépendants entre grappes et entre semaines. Correction de la revue R1 (mineur 3) : l'exécution 1 partageait ces flux entre les profils d'une même graine et décalait les semaines d'une graine sur la suivante.
- Destination d'un séjour en cours à la coupure (ou à l'extraction) : inconnue à cette date, donc exclue des parts calibrées et tirée des parts des séjours terminés de son unité. Correction de la revue R1 (mineur 4) : l'exécution 1 utilisait, pour une centaine de patients des épisodes d'apprentissage, la destination réalisée après la coupure.
- Une grappe en erreur d'exécution arrête la campagne : aucune exclusion hors porte de fidélité.
- Épisodes d'apprentissage : une semaine de préchauffage, une semaine de décision et une queue de 72 h en pratique habituelle (comme le test). Défaut corrigé à l'intégration, avant toute exécution : sans queue, l'horizon de 72 h empêchait tout retour contrefactuel du vendredi au dimanche.
- Banc v2 : une offre d'aval qui arrive à l'heure même de la décision médicale compte comme arrivée avant (perdue si `offer_held` est faux) ; les budgets quotidiens sont rechargés à chaque heure t ≡ 0 (mod 24), état initial compris.
- Délai d'hébergement : quantiles 2,5–97,5 % des attentes observées des patients hébergés (apprentissage, k ≥ 5), arrondis à l'heure. Médianes de durée clinique par unité demandée, calculées sur les séjours terminés avant la coupure ; un patient hébergé est comparé à la médiane de l'unité qui l'accueille.
- Méthode : l'a priori sur les effets est tiré sur un flux aléatoire séparé dérivé de la graine (mêmes effets tirés pour toutes les variantes) ; pas d'Adam pour β mais un pas normalisé par itération (moyenne / moyenne quadratique des gradients par état). Changements de méthode depuis la v1, non préenregistrés (revue R1, mineur 6) : β est une matrice 4 × 2 (un poids par type d'action et par indice) au lieu d'un vecteur de 2 partagé, et le pas vaut 0,25 au lieu de 0,5.
- β croissant par construction (revue R1, M2) : le gradient de J sur l'indice « solution » vaut q_w (r_w − V) ≥ 0, car r_w est la meilleure des récompenses évaluées, et la somme sur les types du gradient sur l'indice « retour » vaut Var_q(r) ≥ 0. S3 oppose donc un professeur qui s'affûte selon un calendrier fixe à un professeur figé ; il ne mesure pas une lecture des indices apprise des données (part des pas de β ≥ 0 rapportée ci-dessus). S2_professeur_fige compare le professeur figé à la meilleure règle. J est dérivé en (θ_T, β), la distillation utilise (θ_T, β_T). Correctif possible, hors de cette campagne : évaluer J sur une moitié du groupe et construire l'indice sur l'autre.
- Limite (revue R1, M1) : l'horizon contrefactuel de 72 h et la queue de 72 h, préenregistrés, ne voient qu'une petite partie de l'effet du levier différé `demander_aval` (diagnostic `request_timing` ci-dessus). Mesuré en revue sur l'exécution 1 (A0, B0, C0, `regle_combinee`) : 4 à 13 % des lits-heures libérés par une demande efficace tombent dans les 72 h qui suivent la demande, 39 à 52 % dans l'épisode évalué, et 30 à 35 demandes sur besoin vrai par grappe restent en attente à la fin. Les cibles apprises (Q de la règle sur 72 h) sont presque aveugles à ce levier, alors que les règles sont réglées sur un retour qui en voit environ la moitié : la comparaison principale est biaisée contre les méthodes apprises sur ce levier, et un ÉCHEC ne dit pas que l'anticipation est sans valeur. Exécution exploratoire déclarée à part (horizon et queue de 168 h).
- Grille `regle_demande_aval(f)` peu contraignante (revue R1, mineur 2) : avec 4 demandes par jour, le budget est épuisé chaque nuit pour presque tout f ; les ex aequo de réglage sont signalés, et la valeur de f retenue vient alors du départage.
- Item 3 du banc v2 : la fidélité de la pratique habituelle du banc v1 (délai médian) est rapportée à côté de celle du banc v2, sur les mêmes semaines (revue R1, mineur 1) ; la porte n'utilise que le banc v2.
- Oracle de déroulement : clairvoyant, ses branches jouent le futur réalisé de la semaine de test (revue R1, mineur 7). C'est la valeur d'une anticipation parfaite sur l'horizon, pas une politique atteignable.
- Écarts au plan : les paramètres de campagne, de `PipelineConfig`, de `SDPOConfig`, les valeurs de base de `TwinConfig` et les surcharges des variantes enregistrés dans chaque rapport sont comparés à un instantané figé ; la continuation et l'a priori sont relus dans les résultats d'entraînement (revue R1, mineur 5). Limite (revue R2, mineur 6) : toute continuation fournie est étiquetée `meilleure_regle`, et la configuration de chaque entraînement (S4 compris) n'est pas comparée au plan dans le code ; vérifiée en revue R2 : 0 écart sur 45 entraînements.
- Destination tirée aussi dans les rejeux de test (revue R2, mineur 1, non corrigé) : la règle « destination inconnue pour un séjour en cours » s'applique aux séjours en cours à l'extraction des semaines de test, qui ne sont donc plus rejouées à l'identique, et le tirage n'est pas conditionné à l'observable (besoin d'aval vrai de 51–56 % chez les séjours censurés, contre 25–28 % dans les parts tirées). Mesuré en revue R2 : 22 à 70 destinations changent par grappe ; Δ principal −9,6 avec les destinations enregistrées contre −10,4 ; verdict inchangé. Non relancé : la boucle de revue s'est arrêtée (aucun défaut critique ni majeur au tour 2), et une correction choisie après lecture des résultats, qui favoriserait l'hybride, ne remplace pas le résultat préenregistré.
- Part du levier différé dans l'écart (revue R2, mineur 2) : en masquant les demandes de l'hybride, Δ passe de −10,4 à −8,3 [−17,7 ; +1,1] ; environ 2 points viennent du levier, le reste de l'hébergement et de l'accélération d'aval. L'hybride s'en sert selon des logits proches de zéro (0 à 308 demandes par grappe) ; la meilleure règle ne demande que dans une grappe sur 9.
