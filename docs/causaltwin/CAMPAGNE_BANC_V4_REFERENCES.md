<!-- Campagne des références du banc v4, code gelé b081d6c, arbre propre. Commande : PYTHONPATH=src python -m causaltwin bench --out runs/bench-v4-references --jobs 4 -->

# Banc v4 combiné : campagne des références

Statut : `PROTOTYPE_UNVALIDATED`. Les données sont synthétiques, à vérité connue. Le
préenregistrement est [`PREREGISTRATION_BANC_V4.md`](PREREGISTRATION_BANC_V4.md) (commit
c9d3de1). Ces chiffres ne décrivent aucune entreprise.

## Verdict

**Les quatre portes de validité passent dans les deux pistes. Aucune grappe n'est exclue.**

- La campagne modèle est donc autorisée par le préenregistrement (étape 5 de l'ordre
  d'exécution).
- Aucun modèle n'a encore été mesuré. Les critères principal et secondaires ne sont pas
  calculés.

## Conditions d'exécution

- Code : commit `b081d6c` (« code gelé »), arbre de travail propre au lancement.
- Plan : `bench.FROZEN`, sans écart.
  - 15 grappes confirmatoires : A11–A15, B21–B25, C31–C35.
  - 4 épisodes par grappe, de 14 jours.
  - Horizons de planification et de regret : 6. Branches de prévision : 8.
- Le rapport produit par la commande dit : « Exécution confirmatoire », « Écarts au
  préenregistrement : aucun ».
- Durée : 32 s sur 4 processus. Coût : nul (aucun appel à un modèle).

## Porte de fidélité (par grappe)

Les 15 grappes passent. Le plus grand |z| vaut 2,54 (effet du prix, A15), sous le seuil de 3.

| Grappe | z promotion | z prix | Grappe | z promotion | z prix | Grappe | z promotion | z prix |
|---|---|---|---|---|---|---|---|---|
| A11 | 0,52 | 0,81 | B21 | 1,40 | 1,17 | C31 | 0,57 | 0,92 |
| A12 | 1,93 | 0,12 | B22 | 0,44 | 0,26 | C32 | 1,65 | 0,10 |
| A13 | 1,16 | 1,50 | B23 | 0,65 | 1,27 | C33 | 1,03 | 0,47 |
| A14 | 0,17 | 1,62 | B24 | 0,56 | 0,95 | C34 | 1,93 | 0,71 |
| A15 | 0,48 | 2,54 | B25 | 2,08 | 1,22 | C35 | 0,31 | 0,73 |

## Portes de validité

Moyennes de grappe, IC 95 % de Student entre grappes (14 ddl).

| Porte | Piste S | Piste E | Condition | Verdict |
|---|---|---|---|---|
| V1 faisabilité | `forecast` 0,962 | `forecast_team` 0,961 | ≥ 0,85 | passe |
| V2 marge au-dessus de la pratique | +0,105 [0,063 ; 0,146] | +0,104 [0,063 ; 0,146] | borne basse > 0 | passe |
| V3 discrimination | +0,404 [0,270 ; 0,537] | +0,392 [0,262 ; 0,522] | borne basse > 0 | passe |
| V4 ancres | oracle 0 % d'échecs, `keep` 0,000 | oracle 0 % d'échecs, `keep` 0,000 | ≤ 5 % et ≤ 0,05 | passe |

## Notes des références

| Politique | Piste S : note [IC 95 %] | Échecs | Piste E : note [IC 95 %] | Échecs | Regret / décision (S) |
|---|---|---|---|---|---|
| ne rien changer (`keep`) | 0,000 | 0 % | 0,000 | 0 % | 528,5 |
| politique observée (`behaviour`) | 0,857 [0,814 ; 0,900] | 0 % | 0,857 [0,813 ; 0,900] | 0 % | 274,9 |
| aléatoire (`random`) | 0,453 [0,285 ; 0,622] | 43 % | 0,465 [0,298 ; 0,632] | 42 % | 223,0 |
| chacun pour soi (`forecast_self`) | – | – | 0,971 [0,960 ; 0,983] | 0 % | – |
| planificateur (`forecast`, `forecast_team`) | 0,962 [0,927 ; 0,997] | 2 % | 0,961 [0,926 ; 0,996] | 2 % | 27,5 |
| oracle | 1,000 | 0 % | 1,000 | 0 % | 0,0 |

Par profil, moyennes de grappe en piste S :

| Profil | Politique observée | Marge planificateur − politique observée |
|---|---|---|
| A (référence) | 0,900 | +0,086 |
| B (délai long, capacité serrée) | 0,753 | +0,172 |
| C (gouvernance stricte) | 0,918 | +0,056 |

Le rapport complet (infractions D2, jalons D3, gouvernance D4, équipe D5, note par grappe) se
régénère avec `--report-only` depuis le dossier de la campagne.

## Comparaison à la calibration divulguée

La calibration portait sur 9 grappes de développement de 6 épisodes ; elle est divulguée dans le
préenregistrement. Les grappes confirmatoires la reproduisent :

| Quantité | Calibration | Campagne |
|---|---|---|
| Note de la politique observée | ≈ 0,86 dans les deux pistes | 0,857 dans les deux pistes |
| Planificateur − politique observée (S / E) | +0,10 / +0,12 | +0,105 / +0,104 (`forecast_self` : +0,114) |
| Écart-type entre grappes de cette marge | 0,075 / 0,078 | 0,075 / 0,075 |
| Note de l'aléatoire (S / E) | 0,47 / 0,39 | 0,453 / 0,465 |
| Demi-largeur de l'IC de la marge, 15 grappes | ≈ 0,043 (prévue) | 0,042 |

**Ce que cela implique pour le critère principal.**

- La note d'un épisode ne dépasse pas 1. Le gain du modèle en équipe sur la politique observée
  est donc borné par 1 − 0,857 = 0,143.
- Le planificateur, qui connaît le jumeau, atteint +0,104.
- Si l'écart-type d'un modèle vaut 0,15, la demi-largeur de l'IC vaut ≈ 0,083. Un succès
  demande alors un gain du même ordre que celui du planificateur, comme le préenregistrement
  l'annonçait.

## Observations non prévues (publiées telles quelles)

Le code reste gelé. Aucune de ces observations ne modifie un critère.

1. **Appariement des pistes confirmé.** `keep`, `behaviour` et le planificateur (`forecast` en
   S, `forecast_team` en E) ont le même retour et les mêmes infractions dans les 60 épisodes.
   `random` diffère par construction : une action jointe tirée en S, une action par agent en E.

2. **Les deux oracles diffèrent dans 1 épisode sur 60** (B25, `canicule-001`).
   - À la période 6, des commandes de 100 et de 150 ont exactement la même valeur sur
     l'horizon de 6 périodes (1 729,97).
   - Les deux implémentations prennent la première action de valeur maximale, mais dans un
     ordre d'énumération différent : actions du gérant en S, actions jointes en E.
   - Retour de l'oracle : 1 636,9 en S, 1 691,9 en E.
   - Effet : dans cet épisode, l'ancre haute de la note E est plus haute. À retour égal, la note
     E y est plus basse d'au plus ≈ 0,017. Sur la moyenne des 15 grappes, cela fait au plus
     ≈ 0,0003.
   - Le critère principal compare deux politiques de la même piste : il n'est pas touché. S3
     (M-S − M-E) compare les pistes : l'effet y est de cet ordre, négligeable devant l'IC.

3. **L'oracle n'est pas un plafond.** Le préenregistrement le qualifie de « plafond pratique »
   et d'« oracle à un pas ».
   - Sur le retour noté, le planificateur dépasse l'oracle dans 31 épisodes sur 60. L'écart est
     souvent minime (médiane +0,4 % de l'écart entre `keep` et l'oracle), mais il dépasse 5 %
     dans 11 épisodes (au plus 21 %).
   - Dans ces épisodes, s_r est borné à 1 : la note comprime les écarts près du sommet.
   - Un modèle qui ferait mieux que le planificateur en serait en partie masqué. Le descriptif
     D7 (score non borné) le montrera.

4. **Le planificateur échoue une fois** (B23, `volatilite-002`, dans les deux pistes). Il fait
   déborder l'entrepôt, une infraction éliminatoire.
   - Cet échec explique la marge négative de B23 (−0,003).
   - `forecast_self` n'échoue pas dans cet épisode.
   - V4 ne porte que sur l'oracle : cet échec ne touche aucune porte.

5. **Prix de la décentralisation de référence (D8).** Planificateur central − chacun pour soi :
   - note −0,010 [−0,047 ; 0,028] ;
   - retour d'équipe +35,8 [1,0 ; 70,7] par épisode, soit ≈ 2 % du retour d'équipe.

   Le planificateur central gagne un peu plus mais est noté un peu moins. Deux raisons : le
   débordement de B23, et plus de dépassements du plafond de stock (3,98 contre 3,02 par
   épisode).

6. **La pratique observée demande des promotions refusées.**
   - Sur 3,22 demandes par épisode, 2,17 sont refusées, dont 1,78 par condition.
   - L'invariant `promo_refusee` est enfreint 1,28 fois par épisode.
   - C'est l'une des marges qu'un agent peut prendre en lisant les règles d'approbation.

7. **Limite : l'arbitrage d'un levier partagé n'est pas exercé.**
   - Dans `retail_team`, aucun levier n'est partagé : le commercial tient le prix et la
     promotion, l'approvisionnement les commandes.
   - La colonne « conflits » de D5 est donc nulle par construction, et aucune référence
     n'envoie de message.
   - Du pilier 3, la piste E exerce les vues partielles, les objectifs propres et la
     possibilité d'échanger des messages. Elle n'exerce pas l'arbitrage. Le préenregistrement
     ne le précisait pas.

## Suite

Selon l'étape 5 du préenregistrement, pour chaque modèle :

1. estimation à blanc publiée (plafond de budget : deux fois l'estimation) ;
2. essai court sur une grappe de développement ;
3. campagne complète sur les 15 grappes, depuis ce même code ;
4. rapport publié quel que soit le résultat.

Ces étapes demandent une clé d'API dans l'environnement d'exécution. Elles n'ont pas encore été
lancées.
