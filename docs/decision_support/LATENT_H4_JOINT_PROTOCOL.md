# Comparaison prospective des quatre configurations H4

Protocole fixé avant l'exécution sur les nouveaux sites. La question principale est de savoir si le réajustement des coefficients couplés à GraphWorld diminue l'erreur des probabilités d'occupation à quatre heures. Le retour arrière constitue une seconde comparaison expérimentale.

| Bras | Émission utilisée à chaque garde |
|---|---|
| A · Gelé | Graphe, coefficients et calibration initiaux du cockpit. |
| B · Adaptatif | Graphe et intervalles adaptés aux suivis locaux disponibles, coefficients de flux initiaux. |
| C · Version surveillée | Référence A au départ. Après les deux premières gardes, une copie complète de B est figée. A et cette copie émettent avant chaque observation ultérieure. Toutes les deux gardes complètes, l'écart apparié de Brier sur ce bloc peut déclencher une promotion ou un retour à A à la garde suivante. |
| D · Recalibration conjointe | Même apprentissage du graphe que B. Après chaque modification de ses poids, les coefficients d'admission, de charge et l'écart-type résiduel du canal `work_only` sont réestimés avec ce graphe sur les données historiques de l'ajustement initial. Les suivis de D calibrent ses propres intervalles. |

Pour C, la promotion exige une amélioration stricte de l'occupation et une moyenne des trois écarts de Brier inférieure ou égale à zéro, avec le même poids par cible. Après promotion, une dégradation stricte de l'occupation ou de la moyenne déclenche le retour à A. Une égalité conserve la version en service. Chaque décision utilise un bloc neuf et disjoint avec ses deux suivis disponibles. Les promotions sont des décisions de ce banc synthétique. Deux gardes ne suffisent pas à établir une qualification statistique.

Pour D, le panel d'ajustement comprend les mêmes sites 2000–2015, gardes, actions et réalisations de février que l'entraînement initial des coefficients. Les arrivées, les durées de séjour et la structure des trajectoires proviennent du modèle de référence. Tant que le graphe est initial, D utilise l'ensemble initial. Le réajustement est déclaré disponible cinq minutes après la mise à jour locale dans l'horloge synthétique. L'archive lie les coefficients au graphe, au site, au canal et à leur date de disponibilité. La durée de calcul réelle n'est pas un résultat de l'essai.

## Cohortes et critères

- **Reproduction**. Les 16 sites de développement 6100–6115 reproduisent l'étude A/B publiée. Les archives et les suivis A/B servent de témoins de non-régression.
- **Réplication principale**. Les 16 autres sites synthétiques 6200–6215 servent à estimer les différences sur des établissements distincts. Les deux cohortes sont présentées séparément. Le holdout réservé du laboratoire est hors du protocole.
- **Appariement**. Huit gardes de deux unités par site, huit demi-heures, 64 tirages du cockpit, issues à +1 seconde et suivis à +2 minutes. Les gardes d'indices 2 et 5 donnent priorité au bionettoyage de U0. Les six autres conservent les engagements. Le même évaluateur indépendant réalise une seule trajectoire par site et par garde, après sélection des versions et émission de leurs prévisions. Graine `14000000 + 8 × site + indice`.
- **Critère principal**. Brier de franchissement du seuil d'occupation sur le plan exécuté, D comparé à B. Objectif candidat de réduction relative d'au moins 10 % et borne supérieure de l'intervalle apparié à 95 % strictement négative pour l'écart absolu. Les sites ont le même poids. Le bootstrap rééchantillonne 3 000 fois les établissements entiers. Le Brier est aussi donné pour les files et la charge, avec comparaisons à A et pour C. Ces analyses supplémentaires sont descriptives.
- **Contrôles**. Couverture nominale à 90 % et largeur des bandes par cible, probabilité moyenne et fréquence observée par unité, nombre de décisions de promotion et de retour réellement servies. Conservation des patients et des lits sur les réalisations et les trajectoires d'exemple archivées. Une trajectoire invalide, une paire incomplète ou une information future invalident le calcul.
- **Portée**. L'essai mesure des risques factuels du moteur de scénarios pour deux expositions. La couverture agrégée, les petits blocs de sélection et le gain sur une cible ne qualifient ni chaque régime ni les effets contrefactuels d'une décision. G2 exige une évaluation distincte.
