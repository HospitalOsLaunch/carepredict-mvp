# Préenregistrement : banc v2 du jumeau numérique (rédigé avant toute exécution)

Rédigé le 2026-12-13, sur le commit `098e940`, **avant** toute implémentation ou exécution du banc
v2. Le commit qui introduit ce fichier fait foi. Tout écart ultérieur doit être déclaré dans le
rapport de campagne, avec sa raison ; les résultats du plan ci-dessous sont publiés quels qu'ils
soient. Données : exports synthétiques de substitution uniquement.

## Question

Sur un banc où un levier a un **effet différé** qu'il faut **anticiper sous incertitude**, une
politique apprise par hybride RL + SDPO bat-elle la **meilleure règle simple réglée** ?

Motivation : sur le banc v1, une règle à un paramètre (héberger après 1 h) capte tout le gain
(`docs/twin/README.md`). Un banc où une règle myope suffit ne peut pas départager les méthodes.
Le banc v2 ajoute un mécanisme réaliste, la demande d'aval anticipée, **sans modifier les poids de
la récompense**.

## Banc v2 (à implémenter tel quel)

1. **Orientation prévue observable.** Chaque patient a un besoin d'aval vrai (destination dans
   {smr, ehpad, had, autre_etab}), exogène et caché. L'équipe observe une orientation prévue,
   exacte avec la probabilité `orientation_accuracy` = 0,8 (tirage exogène par patient). C'est une
   hypothèse, non identifiée par les données.
2. **Levier `demander_aval(u)`.** Il vise le patient de l'unité *u* non encore médicalement
   sortant, non encore demandé, dont l'orientation prévue est « aval » et dont la durée de séjour
   écoulée est la plus longue. La décision ne lit que l'observable. Budget de
   `request_budget_per_day` = 4 demandes par jour. Coût `w_request` = 0,5.
   - Pratique habituelle : la demande part à la décision médicale de sortie *d*. Le délai d'aval
     observé *D* court à partir de *d*.
   - Demande anticipée à *t_r* < *d*, besoin d'aval vrai : l'offre arrive à *t_r* + *D*.
     - Si elle arrive après *d* : l'attente d'aval restante est *t_r* + *D* − *d* (gain de
       *d* − *t_r* heures).
     - Si elle arrive avant *d* : l'offre n'est pas conservée (`offer_held` = faux). Elle est
       perdue et une nouvelle demande part à *d*, sans gain.
   - Besoin d'aval faux (orientation erronée) : aucun effet, coût payé.
3. **Pratique habituelle plus fidèle.** Le délai avant hébergement est tiré par patient dans la
   distribution empirique des semaines d'apprentissage, au lieu de la médiane. Cela corrige la
   sous-estimation de l'attente, de 0 à 20 % sur le banc v1.
4. **Effets non identifiés.** Les méthodes apprises s'entraînent sous un a priori déclaré sur les
   effets : `expedite_success` ~ U[0,3 ; 0,9], `expedite_hours` ~ U{12…36},
   `outlier_los_factor` ~ U[1,05 ; 1,4], `orientation_accuracy` ~ U[0,6 ; 0,95],
   `offer_held` ~ Bernoulli(0,3). Les règles sont réglées sous la configuration de base.
   L'évaluation principale se fait sous la configuration de base.
5. **Poids de la récompense inchangés** : attente 1, hébergement 2, déprogrammation 4, lit
   supplémentaire-heure 0,4, accélération d'aval 0,5, demande d'aval 0,5.

## Méthodes comparées (même budget pour toutes)

- **Règles réglées sur épisodes d'apprentissage** (8 épisodes, jamais le test) :
  - `regle_hebergement(h)` et `regle_hebergement_aval(h)`, h ∈ {0, 1, 2, 3, 4, 6} ;
  - `regle_demande_aval(f)` : demander quand la durée écoulée atteint f × la médiane de durée
    clinique de l'unité (apprentissage) et que l'orientation prévue est « aval »,
    f ∈ {0,25 ; 0,5 ; 0,75 ; 1,0} ;
  - `regle_combinee(h, f)` : produit des deux grilles.
- **Meilleure règle** : celle de meilleure récompense moyenne sur les épisodes de réglage.
- **Méthodes apprises**, mêmes itérations (12), épisodes (4), groupe (6) et horizon contrefactuel
  (72 h, retour toutes les 6 h) :
  - hybride RL + SDPO (λ = 0,5), GRPO (λ = 1), SDPO pur (λ = 0), SC-SDPO ;
  - `professeur_fige` : hybride avec poids d'indices β fixés à l'a priori.
- **Continuation des branches contrefactuelles** : la meilleure règle réglée, pour toutes les
  méthodes apprises et pour l'oracle. Les cibles sont donc des Q de la règle, et l'apprentissage
  vise une amélioration de la règle (déroulement à la Bertsekas), distillée dans une politique qui
  n'a pas besoin du jumeau.
- **Oracle de référence** : déroulement à un pas sur la meilleure règle, même horizon, sur un
  sous-ensemble. Il n'entre pas dans le critère principal.

## Données

3 profils de site synthétiques × graines {0, 1, 2} = **9 grappes**. 30 semaines par export :
2 de préchauffage, 16 d'apprentissage, 11 de test, 1 de queue (72 h utilisées).

- A : profil actuel ;
- B : plus petit, aval plus long ;
- C : plus grand, plus de programmé.

## Critère principal

Δ = récompense(hybride RL + SDPO) − récompense(meilleure règle), apparié par semaine de test
(fenêtre plus queue de 72 h), poids de base, configuration de base.

- Unité statistique : la moyenne de Δ par grappe ; estimation = moyenne sur les grappes.
- Intervalle : IC 95 % de Student sur les grappes (8 ddl si les 9 grappes sont retenues).
- **Succès si la borne basse est > 0.** Sinon : « pas de preuve que l'hybride bat la meilleure
  règle ».
- Exclusion : une grappe dont la porte de fidélité échoue (recensement ≤ 15 %, heures de file dans
  [0,67 ; 1,5]) est exclue et déclarée.

## Critères secondaires (correction de Holm sur la famille S1–S3)

- S1 : hybride − GRPO (apport propre de la distillation) ;
- S2 : SDPO pur, SC-SDPO, GRPO, `professeur_fige` − meilleure règle ;
- S3 : hybride − `professeur_fige` (apport de l'apprentissage des β).

Descriptifs, sans test :

- S4 : sensibilité au poids de l'hébergement, w ∈ {2, 6, 12}, avec règles re-réglées et hybride
  et GRPO ré-entraînés pour chaque poids ;
- S5 : robustesse des politiques figées aux hypothèses alternatives (`orientation_accuracy` = 0,6,
  `offer_held` = vrai, aval peu ou très efficace, hébergement coûteux) ;
- S6 : alignement contrefactuel (diagnostic, circulaire pour les variantes distillées).

## Figé après lecture des résultats

Mécanisme et paramètres du banc v2, poids, critères, grilles des règles, hyperparamètres des
méthodes apprises, nombre de grappes et de semaines.

- **Toléré** : un défaut d'implémentation trouvé en revue peut être corrigé, à condition d'être
  déclaré et que la campagne complète soit relancée.
- **Interdit** : ajuster quoi que ce soit au vu des semaines de test.

## Boucle d'agents

- Correcteurs en parallèle (banc, méthode, protocole, attribution), puis relecteur hostile.
- Au plus 3 tours.
- Arrêt dès qu'un tour de revue ne trouve aucun défaut critique ni majeur.
