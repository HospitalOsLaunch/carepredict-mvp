# HospitalOS · Revue et essais H4 sur le prêt d’IDE et l’installation du patient

## Décision

Sur ces gardes synthétiques, prendre en compte le donneur améliore le prêt d’une IDE par rapport à un choix fondé sur le seul receveur. Une règle simple de marge chez le donneur reste compétitive. Modéliser le temps d’installation améliore la prévision du créneau horaire du patient. En valorisant les soins à la minute d’installation physique, le bénéfice du nouveau modèle pour décider d’un prêt reste incertain.

Les deux essais utilisent `POST /hybrid/dynamics/shadow` sur la branche de travail issue de `main` (`77154b9`), avec `e043f6d` comme état de départ de cette revue. Le protocole est enregistré dans `5253f6c`. Il s’agit du chemin de recherche raccordé au cockpit local. Aucune mesure de garde hospitalière ni modification d’un service déployé n’entre dans ces résultats.

## 1. Maintenir l’IDE ou la prêter

Douze établissements synthétiques tenus à part, seize gardes H4 par établissement, trois unités et une IDE mobile. Les quatre sites de développement et six sites de validation sont distincts. Les 192 gardes de test comprennent 24 replis vers le maintien. Le gain est la baisse du total réseau des minutes de soins IDE et AS non couvertes face au maintien. Les scénarios de comparaison partagent les mêmes événements futurs, qui sont révélés après le choix.

| Politique | Gain par garde | Prêts aggravant le déficit total | Déficit local supplémentaire du donneur par garde |
|---|---:|---:|---:|
| Maintien | 0 min | aucun prêt | 0 min |
| Receveur seul | 44,78 min | 42 sur 168 | 62,75 min |
| Règle de marge du donneur | 52,62 min | 2 sur 88 | 5,00 min |
| Calcul réseau | 55,17 min | 10 sur 120 | 25,40 min |
| Calcul réseau avec seuil de 25 % sur le risque prévu de perte réseau | 54,45 min | 6 sur 107 | 17,42 min |

Le gain apparié du calcul réseau est de **10,40 minutes** face au receveur seul (IC 95 % de 7,19 à 13,52) et de **2,55 minutes** face à la règle de marge (−0,53 à 5,41). Dans 42 de ses 120 prêts, le calcul réseau augmente le déficit local chez le donneur. Dix de ces 120 prêts aggravent le bilan total. Le protocole compare des politiques de décision complètes. Pour quantifier la contribution propre de la dispersion de charge, il faudrait désactiver ce signal en gardant la même politique et les mêmes autres entrées.

La revue a trouvé une erreur d’une IDE dans la capacité post-prêt du comparateur simple. Le calcul retire désormais la personne prêtée par son identifiant. La correction a précédé le premier essai complet. Le diagnostic d’historique manquant distingue désormais l’absence de charge de l’absence d’assiduité du mobile. Le rejeu donne les mêmes coûts et décisions. Un calcul indépendant a reproduit les 1 728 coûts par plan et unité, les 960 décisions et les 336 probabilités de perte.

## 2. Du lit disponible au patient installé

Dix autres établissements synthétiques, 120 gardes H4, 160 patients connus à l’origine et 35 arrivées surprises. Chaque site dispose de 72 cycles historiques simulés antérieurs pour calibrer sa loi. Les deux bras utilisent les mêmes informations publiques, la même règle d’affectation et la même distribution d’arrivées. L’un attribue un délai nul une fois le transfert possible, l’autre échantillonne un délai ajusté sur le passé local.

Sur les 720 reçus historiques synthétiques, la moyenne du délai tronqué à quatre heures vaut 120,5 minutes entre lit prêt et installation et 69,7 minutes entre le dernier prérequis et l’installation. Le dernier prérequis est le plus tardif entre lit prêt, demande prête et affectation. Ces valeurs caractérisent le générateur employé dans l’essai. Le réajustement sur des observations réelles exige un reçu daté par cycle, des identifiants stables, la date de disponibilité et un suivi des patients encore en attente. L’estimateur Kaplan–Meier traite la censure à droite et suppose qu’elle est non informative dans la cohorte des affectations étudiées.

| Indicateur, valeurs basses préférables | Délai nul | Délai calibré | Différence et IC 95 % |
|---|---:|---:|---:|
| Score de distribution du créneau, patients connus (RPS normalisé) | 0,266 | 0,100 | −0,167 [−0,206 ; −0,134] |
| Erreur absolue de l’installation sur grille horaire, plafonnée à H4 | 1,10 h | 0,48 h | −0,62 [−0,78 ; −0,48] h |
| Erreur absolue du nombre d’admissions par créneau | 0,350 | 0,179 | −0,171 [−0,194 ; −0,150] |
| Erreur de charge IDE par heure, vérité sur grille | 25,83 min | 11,89 min | −13,94 [−17,04 ; −11,29] min |
| Regret par garde face au meilleur plan sur la grille | 17,58 min | 4,85 min | −12,73 [−17,77 ; −7,68] min |
| Erreur du temps d’installation, horloge physique, plafonnée à H4 | 48,66 min | 43,59 min | −5,06 [−17,00 ; +3,94] min |
| Erreur de charge IDE par heure, soins proratisés à la minute | 15,21 min | 17,23 min | +2,02 [−1,86 ; +5,44] min |
| Regret par garde, mêmes décisions, soins proratisés à la minute, analyse exploratoire | 10,37 min | 10,09 min | −0,28 [−5,73 ; +5,23] min |

Le générateur place 96 des 195 patients avant la fin des quatre heures. Le moteur horaire en compte 79 aux créneaux H0, H1, H2 et H3. Un patient arrivé dans son lit à 3 h 10 reçoit des soins dans les 50 dernières minutes du compteur physique alors qu’il n’apparaît à aucun de ces créneaux. Parmi les 160 patients connus, 85 attendent encore à la fin des quatre heures. Ils sont inclus dans le score. Sur 120 gardes, le délai calibré modifie 74 choix de prêt. Le protocole suppose une durée de transfert indépendante du plan de prêt.

La revue a conduit à réserver le lit dès l’affectation, à faire respecter la priorité à cet instant et à bloquer une annonce d’installation si la capacité se dégrade pendant le transfert. Le patient conserve sa charge d’attente jusqu’à son installation ou à la fin de la fenêtre. Les lots d’arrivées simulés sont exclus de la charge historique de fond déjà comptée. Le service signale les cas où la réservation, l’ancienneté du transfert ou le pool partagé ne peuvent être rejoués fidèlement. Le journal conserve les probabilités effectivement émises pour chaque demande connue.

## Portée de la vérification

Les intervalles sont appariés et obtenus par rééchantillonnage des établissements. Les prévisions natives du placement reposent sur quatre tirages. Les intervalles conditionnent sur ces tirages. Les identités synthétiques se répètent entre gardes et un même service dispose d’un passé local. Une sensibilité par intégration exhaustive des issues du placement aboutit à la même conclusion sur le score horaire et l’incertitude sur la minute physique. Les deux campagnes étudient des populations et des effets différents, leurs gains ne s’additionnent pas.

La reproduction indépendante a porté sur les 240 réponses HTTP du placement et 576 cas de trajectoires recalculés avec une horloge minute. Les suites contrôlent aussi les doublons, les corrections tardives ou changements d’unité, la censure, les patients encore en attente, les seuils de capacité, les flux futurs et le rejeu du journal. Le workflow reproduit les deux nouveaux JSON ainsi que les trois campagnes antérieures.

Vérifications finales sur les suites concernées : 534 tests Python et 76 tests web réussis. Le test historique de restauration d’une archive scellée a été ignoré faute de cette archive. Le typage Python strict et TypeScript, le lint et le format passent. Les cinq fichiers de résultats ont été reproduits, les deux nouveaux à l’octet près. Dans la campagne H4 antérieure, la seule mise à jour du résultat de référence concerne le motif de repli diagnostiqué.

Le prochain essai utile pour le cockpit est une prévision en observation sur des gardes horodatées, en comptant la charge à partir de l’installation effective. Le choix du prêt doit y être comparé à la règle de marge du donneur, avec mesure séparée des pertes locales et du total réseau.
