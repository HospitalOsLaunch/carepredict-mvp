# MAIN-H4-16 · Protocole synthétique hors ligne

Fixé avant examen des résultats. G1 non figé, G2 NO-GO. Les seuils sont des repères de recherche. Aucun changement du moteur servi. Les seuls sites utilisés sont synthétiques. Le site 16099 sert aux essais techniques. Les 16 sites 16100 à 16115 servent à la calibration (4 tirages chacun). Les 24 sites 16200 à 16223, datés plus tard, servent à l’évaluation (6 tirages chacun). Trois régimes appariés par tirage, deux horizons terminaux H4 et H8. L’unité statistique reste le site. Ce petit panel de développement privilégie la vérification du mécanisme.

## Interventions et ablations

Les quatre stratégies emploient les mêmes hypothèses sur la correction linéaire gelée des admissions (+1, 0, −1), les mêmes contraintes et les mêmes futurs de contrôle que leurs concurrentes. Le générateur de contrôle varie uniquement la pression retardée des autres unités. Il est séparé des prévisions. L’horloge avance de 30 minutes. Les plans ne peuvent modifier le passé.

1. Proximité. Menu étroit de MAIN-H4-15, huit voisins sur seize par hypothèse après l’origine. Même principe de distance standardisée. Référence réimplémentée à budget réduit.
2. Resimulation. Même menu, seize nouvelles trajectoires par hypothèse repartant des stocks observés, avec reconstruction des états non observés. L’écart avec la proximité inclut le changement d’effectif et l’actualisation des aléas.
3. Menu élargi. Même resimulation. Aux priorités de transport et de nettoyage s’ajoutent des renforts de 0,5 ou 1 ETP pour une ou trois heures, dans le sens proposé, à chaque demi-heure admissible. Deux prêts successifs au plus, sans chevauchement ni annulation. Fin limitée à H8. Les priorités initiales restent fixes. Un prêt peut dépasser H4.
4. Recalibration. Même menu élargi et même nomination, puis correction du risque avant chaque nouvel engagement. En cas de support insuffisant, conserver les engagements et suspendre l’ajout.

À chaque revue comparer chaque ajout à la poursuite des engagements, sans ajout ultérieur. À l’origine la référence est le maintien. Cette référence marginale est commune aux quatre bras et diffère du double filtre de MAIN-H4-15. Mesurer séparément le résultat cumulé final face au maintien initial. Une forte perte signifie plus de 60 patients·minutes supplémentaires dans une unité. Un succès exige une baisse stricte de l’attente totale sans forte perte. Intégration trapézoïdale.

Pour nommer une option préférer celles de gain moyen strictement positif, succès ≥ 65 % et forte perte ≤ 20 % sous chaque hypothèse brute, puis le plus grand gain moyen minimal, puis le menu dans son ordre initial. Sans option admissible, conserver la meilleure des autres comme candidate à évaluer. Appliquer les trois seuils à la candidate, avec les probabilités corrigées dans le dernier bras. Son gain brut doit rester positif. Les alertes locales restent visibles. Aucune exécution réelle.

## Calibration chronologique et résultat de la politique

À chaque échéance de calibration, utiliser les préfixes résultant des décisions antérieures de cette même politique. Calibrer sur les candidates, y compris refusées, dont le résultat apparié est connu en simulation. Geler la correction de cette échéance, l’appliquer pour avancer puis traiter l’échéance suivante. Toutes ces gardes sont achevées avant le panel de test. Ce procédé hors ligne peut être optimiste sur les sites de calibration. Les paramètres restent gelés sur les nouveaux sites. Aucun réapprentissage sur leurs futurs.

Séparer horizon, échéance, absence ou présence de décision active antérieure et régime de contrôle. Ajuster des fonctions logistiques monotones régularisées à poids égal par site. Exiger six sites par régime et strate. À l’inférence ignorer le régime réel, prendre le minimum des succès et le maximum des pertes. Ces enveloppes prudentes ne sont pas des probabilités marginales garanties.

Seconde calibration descriptive après décision. Pour chaque revue comparer la trajectoire finalement suivie, ajouts ultérieurs compris, à la poursuite du plan qui précédait cette revue sans aucun ajout ultérieur. Comme prédicteur brut utiliser les fréquences de la candidate si retenue, zéro sinon (hypothèse sans nouvelle révision). Apprendre sur les gardes de calibration terminées la correction de ce pronostic en tenant compte des décisions ultérieures. La publier séparément, sans la réinjecter dans le choix qui a servi à l’apprendre. Ne pas confondre ce résultat avec le bilan de garde face au maintien initial.

## Critères exploratoires par horizon

Calculer le minimum des trois gains moyens par régime, abstentions comprises. Comparer les bras adjacents et le dernier au premier. Intervalles descriptifs à 95 % sur 10 000 rééchantillonnages appariés de sites (graine 1616). Recalculer les minima dans chaque échantillon.

Pour retenir le dernier bras, exiger une borne basse strictement positive face au premier, au moins 5 % de gardes actives par régime, au moins 65 % de succès et au plus 20 % de pertes fortes parmi celles-ci dans chaque régime. Exiger aussi au moins 80 % de nominations avec correction disponible et une baisse stricte des deux scores de Brier sur ces mêmes nominations, pondérées par occurrence. Sans dénominateur, échec du critère. Présenter séparément les résultats après décision et les effets par unité. Aucune inférence clinique.

### Précision avant évaluation

La première exécution de calibration a atteint la dernière échéance puis s’est arrêtée sur une difficulté numérique du second ajustement. La vérification emploie désormais le gradient projeté de l’objectif convexe avec un second solveur si nécessaire. L’objectif, les données et les seuils restent identiques. La revue a aussi identifié un cas déterministe pour la seconde calibration. Si aucun ajout n’est retenu maintenant et aucun ajout ne sera physiquement possible d’ici l’horizon, l’effet futur face à la poursuite est exactement nul. Fixer alors les deux probabilités à zéro et distinguer ces cas dans les résultats. Ces précisions précèdent toute lecture du panel d’évaluation.

### Révision du 5 décembre 2026 · Reprise du bionettoyage

Cette révision intervient après examen du premier panel. Le nouveau calcul est une analyse de sensibilité appariée sur les mêmes sites de développement. Une confirmation indépendante reste nécessaire. Les seuils, les tirages, les décisions possibles et le modèle restent fixes. Réajuster les deux corrections sur les seuls sites de calibration avant le rejeu. L’empreinte de ce protocole invalide les anciennes cartes.

À chaque réception, poursuivre le calendrier déterministe avec les sorties observées. Si les stocks concordent, conserver exactement les tâches, les priorités et les heures de fin. En cas d’écart, respecter les fins connues, rapprocher les achèvements observés des tâches actives puis de la file par unité et conserver les travaux en cours compatibles. Une fin estimée dépassée conserve au moins une minute résiduelle. Si une fin observée exige une équipe alors que toutes semblent encore occupées, remettre en file la dernière affectation estimée compatible. Refuser une contradiction avec les disponibilités garanties. Les débuts incertains ne reçoivent aucun crédit avant la fin de l’intervalle discordant. Cette convention peut retarder les disponibilités prévues. Les identités et les heures exactes restent partiellement inobservables.
