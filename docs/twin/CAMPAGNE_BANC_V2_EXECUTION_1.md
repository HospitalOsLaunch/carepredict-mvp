<!-- Exécution 1 du banc v2, code 886d5a3, avant la revue R1 : conservée telle quelle (intitulé de S3 d'origine). Résultat de référence : CAMPAGNE_BANC_V2.md. -->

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

Δ moyen (hybride RL + SDPO − meilleure règle) : -12.0 [-21.4 ; -2.7] patient-heures équivalentes par semaine de test, sur 9 grappes retenues (8 ddl).

## Grappes

| Grappe | Profil | Graine | Erreur rel. recensement | Ratio file jumeau/observé | Retenue | Meilleure règle | Δ hybride − meilleure règle | Semaines de test | Durée (s) |
|---|---|---|---|---|---|---|---|---|---|
| A_graine0 | A | 0 | 1.7% | 0.84 | oui | regle_hebergement_aval (threshold_h = 2) | +4.0 | 11 | 220 |
| A_graine1 | A | 1 | 1.7% | 0.95 | oui | regle_hebergement_aval (threshold_h = 1) | -8.5 | 11 | 223 |
| A_graine2 | A | 2 | 1.4% | 0.90 | oui | regle_hebergement_aval (threshold_h = 2) | -7.9 | 11 | 224 |
| B_graine0 | B | 0 | 2.0% | 0.95 | oui | regle_combinee (threshold_h = 1, fraction = 0.5) | -31.1 | 11 | 183 |
| B_graine1 | B | 1 | 2.9% | 1.06 | oui | regle_hebergement_aval (threshold_h = 1) | +2.9 | 11 | 180 |
| B_graine2 | B | 2 | 2.0% | 0.94 | oui | regle_hebergement_aval (threshold_h = 1) | -5.8 | 11 | 165 |
| C_graine0 | C | 0 | 1.3% | 0.88 | oui | regle_combinee (threshold_h = 1, fraction = 1) | -25.3 | 11 | 294 |
| C_graine1 | C | 1 | 1.6% | 0.81 | oui | regle_combinee (threshold_h = 1, fraction = 1) | -15.4 | 11 | 301 |
| C_graine2 | C | 2 | 1.4% | 0.84 | oui | regle_hebergement (threshold_h = 1) | -21.3 | 11 | 208 |

## Exclusions

Aucune grappe exclue.

## Critères secondaires (Holm sur la famille S1–S3, α = 0,05)

| Comparaison | Description | Grappes | Δ moyen [IC 95 %] | p | p Holm | Rejet |
|---|---|---|---|---|---|---|
| S1 | hybride − GRPO (apport propre de la distillation) | 9 | +0.8 [-8.2 ; +9.8] | 0.840 | 0.853 | non |
| S2_sdpo_pur | SDPO pur − meilleure règle | 9 | -11.3 [-21.3 ; -1.2] | 0.033 | 0.132 | non |
| S2_sc_sdpo | SC-SDPO − meilleure règle | 9 | -9.9 [-19.4 ; -0.5] | 0.042 | 0.132 | non |
| S2_grpo | GRPO − meilleure règle | 9 | -12.9 [-21.5 ; -4.3] | 0.009 | 0.049 | oui |
| S2_professeur_fige | professeur figé − meilleure règle | 9 | -13.5 [-22.5 ; -4.6] | 0.008 | 0.049 | oui |
| S3 | hybride − professeur figé (apport de l'apprentissage des β) | 9 | +1.5 [-2.6 ; +5.6] | 0.426 | 0.853 | non |

## Descriptifs, sans test

### S4 : sensibilité au poids de l'hébergement (règles re-réglées, ré-entraînement)

| Poids | Politique | Δ vs meilleure règle du poids |
|---|---|---|
| 2 | hybride_rl_sdpo | -12.0 [-21.4 ; -2.7] |
| 2 | grpo | -12.9 [-21.5 ; -4.3] |
| 6 | hybride_rl_sdpo | -10.6 [-19.1 ; -2.0] |
| 6 | grpo | -22.8 [-35.3 ; -10.2] |
| 12 | hybride_rl_sdpo | -28.9 [-49.9 ; -7.9] |
| 12 | grpo | -24.6 [-39.2 ; -9.9] |

### S5 : robustesse des politiques figées aux hypothèses alternatives

| Hypothèse | Politique | Δ vs meilleure règle |
|---|---|---|
| hebergement_couteux | pratique_habituelle | -84.5 [-105.9 ; -63.1] |
| hebergement_couteux | grpo | -15.7 [-24.8 ; -6.5] |
| hebergement_couteux | hybride_rl_sdpo | -13.7 [-22.5 ; -4.8] |
| aval_peu_efficace | pratique_habituelle | -74.3 [-96.1 ; -52.4] |
| aval_peu_efficace | grpo | -11.2 [-21.9 ; -0.5] |
| aval_peu_efficace | hybride_rl_sdpo | -10.5 [-26.4 ; +5.4] |
| aval_tres_efficace | pratique_habituelle | -97.2 [-120.9 ; -73.4] |
| aval_tres_efficace | grpo | -13.6 [-19.3 ; -7.9] |
| aval_tres_efficace | hybride_rl_sdpo | -12.3 [-16.8 ; -7.7] |
| lits_supp_moins_chers | pratique_habituelle | -84.1 [-105.0 ; -63.2] |
| lits_supp_moins_chers | grpo | -12.9 [-21.5 ; -4.3] |
| lits_supp_moins_chers | hybride_rl_sdpo | -11.6 [-21.5 ; -1.8] |
| orientation_peu_fiable | pratique_habituelle | -83.2 [-103.7 ; -62.7] |
| orientation_peu_fiable | grpo | -15.2 [-24.3 ; -6.1] |
| orientation_peu_fiable | hybride_rl_sdpo | -15.7 [-25.2 ; -6.1] |
| offre_conservee | pratique_habituelle | -87.6 [-110.7 ; -64.5] |
| offre_conservee | grpo | -11.9 [-20.0 ; -3.9] |
| offre_conservee | hybride_rl_sdpo | -8.9 [-20.5 ; +2.7] |

### S6 : alignement contrefactuel (diagnostic, circulaire pour les variantes distillées)

| Politique | Grappes | Spearman | Top-1 | Regret moyen | Regret « ne rien faire » |
|---|---|---|---|---|---|
| grpo | 9 | 0.72 | 32% | 3.12 | 3.71 |
| hybride_rl_sdpo | 9 | 0.64 | 27% | 2.95 | 3.71 |
| professeur_fige | 9 | 0.67 | 27% | 3.09 | 3.71 |
| sc_sdpo | 9 | 0.65 | 21% | 3.25 | 3.71 |
| sdpo_pur | 9 | 0.64 | 28% | 3.10 | 3.71 |

### Oracle de déroulement sur la meilleure règle (hors critère)

| Politique | Δ vs meilleure règle (sous-ensemble) |
|---|---|
| oracle_deroulement | +30.3 [+13.3 ; +47.2] |
| hybride_rl_sdpo | -21.4 [-42.7 ; -0.1] |

## Écarts déclarés au préenregistrement

Aucun.

## Choix d'implémentation déclarés

- Meilleure règle : à récompense moyenne d'apprentissage égale : la famille enregistrée la première, puis, dans la famille, le dernier point de la grille (le plus proche de la pratique habituelle). La règle aval experte non réglée (`regle_aval`) reste une référence descriptive hors sélection.
- Δ par grappe : moyenne, sur les semaines de test, des écarts appariés recalculés à partir des valeurs par épisode du rapport (récompense de la fenêtre plus la queue de 72 h).
- Critères secondaires : test de Student bilatéral sur les moyennes par grappe, Holm à α = 0,05 sur les comparaisons S1–S3 disponibles ; un p indéfini (variance nulle) compte comme p = 1.
- S4 : au poids de base (2), l'exécution principale est réutilisée au lieu d'être ré-entraînée (résultat identique par construction : mêmes graines, mêmes épisodes).
- S5 : hypothèse appliquée seulement si tous ses champs existent dans `TwinConfig` ; les autres sont listées comme non applicables.
- Profils : B = 0,7 × lits, arrivées × 0,62, aval × 1,5 ; C = 1,4 × lits, urgences × 1,36, programmé × 1,5 en volume. Facteurs d'arrivée choisis pour une occupation proche de A (≈ 87 % mesurés sur 30 semaines, graines 0–2).
- Graine d'une grappe : la même graine sert à l'export de substitution, au réglage, à l'entraînement et aux tirages des rejeux.
- Une grappe en erreur d'exécution arrête la campagne : aucune exclusion hors porte de fidélité.
- Épisodes d'apprentissage : une semaine de préchauffage, une semaine de décision et une queue de 72 h en pratique habituelle (comme le test). Défaut corrigé à l'intégration, avant toute exécution : sans queue, l'horizon de 72 h empêchait tout retour contrefactuel du vendredi au dimanche.
- Banc v2 : une offre d'aval qui arrive à l'heure même de la décision médicale compte comme arrivée avant (perdue si `offer_held` est faux) ; les budgets quotidiens sont rechargés à chaque heure t ≡ 0 (mod 24), état initial compris.
- Délai d'hébergement : quantiles 2,5–97,5 % des attentes observées des patients hébergés (apprentissage, k ≥ 5), arrondis à l'heure. Médianes de durée clinique par unité demandée, calculées sur les séjours terminés avant la coupure ; un patient hébergé est comparé à la médiane de l'unité qui l'accueille.
- Méthode : l'a priori sur les effets est tiré sur un flux aléatoire séparé dérivé de la graine (mêmes effets tirés pour toutes les variantes) ; pas d'Adam pour β mais un pas normalisé de 0,25 par itération (moyenne / moyenne quadratique des gradients par état). Les poids β montent en partie par construction (l'indice contient la récompense).
