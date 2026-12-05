# MAIN-H4-15 · Protocole de développement synthétique

Fixé avant lecture des résultats des 24 sites. Aucun accès au jeu réservé. Recherche hors ligne uniquement, G1 non figé, G2 NO-GO. Les seuils ci-dessous sont des repères exploratoires.

## Comparaisons

Sur chacun des 24 nouveaux sites 15100 à 15123, comparer quatre politiques à horizon terminal fixe H4 et H8 séparément. Le site 15099 sert uniquement à vérifier le programme. Partir du premier recensement admissible de trois unités avec une proposition de renfort. Simuler 32 tirages de contrôle par site, appariés entre plans, politiques et trois régimes. Chaque régime conserve, annule ou inverse l'effet retardé de la pression des autres unités sur les admissions. Les états initiaux sont identiques. Le générateur indépendant des prévisions porte les décisions dans les flux ultérieurs de la même garde.

- Nominale fixe. Utiliser le signe positif de la correction linéaire gelée.
- Robuste fixe. Évaluer les trois signes et maximiser le gain minimal moyen.
- Révision sans observations. Même départ robuste. Toutes les 30 minutes, examiner les renforts encore possibles avec les tirages initiaux.
- Révision adaptative. Même calendrier et mêmes contraintes. Dans chaque régime, garder les 16 trajectoires sur 32 les plus proches du préfixe effectivement observé du plan poursuivi. Distance quadratique sur files, occupations, retards infirmiers et lits bloqués, standardisée par cellule (écart type simulé, plancher une unité). Conserver tous les régimes. Départ identique avant toute observation. Les préfixes complets sont disponibles à chaque échéance dans le test principal.

Le menu initial de MAIN-H4-14 combine transport, nettoyage et renfort. Les priorités et engagements sont irrévocables dans cette expérience. Une seule nouvelle réaffectation au plus par garde, immédiate ou ajoutée à une échéance ultérieure si réalisable. Limiter sa fin à H8. Une décision H4 peut engager des ressources au-delà de H4. Aucune annulation, aucun redémarrage de file, aucune connaissance du régime réel. Vérifier exactement les préfixes avant tout changement de branche. Une suspension signalée ou un préfixe manquant interdit un nouvel engagement. Le test suppose des remontées complètes sans suspension externe.

## Critères

Comparer les attentes cumulées par unité par intégration trapézoïdale en patients·minutes. Pour chaque régime considéré et face au maintien initial ainsi qu'à la poursuite du plan courant, exiger un gain moyen strictement positif, au moins 65 % de baisses strictes du total sans forte perte locale et au plus 20 % de fortes pertes (hausse strictement supérieure à 60 dans au moins une unité). Maximiser le gain moyen le plus faible sur ces comparaisons, à égalité préférer moins d'actions puis l'ordre du menu. Sinon poursuivre. Conserver les alertes locales pour examen. Fréquences brutes sur trajectoires, sans réutiliser la calibration de menus et politiques différents. Aucun feu vert opérationnel.

Évaluer sur les contrôles face au maintien. Mesure principale par horizon, minimum des trois gains moyens par régime, abstentions incluses. Comparer robuste à nominale puis adaptative à robuste. Isoler aussi l'apport des observations face à la révision sans observations. Intervalles descriptifs à 95 % par 10 000 rééchantillonnages appariés des sites (graine 1515), minimum recalculé à chaque tirage. Pour retenir une amélioration exiger une borne basse strictement positive et, dans chaque régime, au moins 5 % de décisions actives, au moins 65 % de succès et au plus 20 % de fortes pertes parmi les décisions actives. Sans action, les deux derniers taux sont indéfinis et le critère échoue. Ne pas modifier les seuils après lecture. Les décisions simulées ne sont jamais envoyées au cockpit.
