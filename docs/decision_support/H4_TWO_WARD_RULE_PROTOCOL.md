# Prêt infirmier H4 · Protocole de la règle protégeant les deux unités

**Question.** Une règle de sélection sur le moteur du cockpit peut-elle réduire le risque
pour le donneur en conservant un bénéfice d’attente pour la paire d’unités ? Le protocole
est fixé avant l’ouverture de cette cohorte. Le moteur reste celui de `main` à la révision
`36c1f6abde7d29a3294e212bc403d3606ee952cf`. Le test précédent de la variante H-JEPA
sert à formuler la question. Ses 192 gardes sont exclues.

## Choix faits à l’heure du point de garde

Garder les affectations, prêter un ETP de U0 à U1 dès maintenant pour deux heures,
ou prêter cet ETP à partir de la demi-heure suivante pour deux heures. Chaque option
est contrôlée avec les engagements déjà confirmés et le plancher expérimental de deux ETP,
sur les intervalles temporels exacts. Les scénarios du cockpit ont le même état initial et
les mêmes 48 tirages par garde. Le calcul utilise uniquement les informations disponibles à
la décision.

La règle candidate choisit le plan qui minimise la moyenne des minutes-patients d’attente
dans les deux unités. Pour envisager un prêt, l’attente moyenne prévue chez le receveur
doit diminuer strictement par rapport au maintien. La probabilité prévue que le donneur
subisse l’un ou l’autre des deux événements suivants doit être d’au plus 20 % :

- plus de 30 minutes-patients supplémentaires d’attente cumulée chez le donneur sur quatre heures ;
- plus de 15 minutes supplémentaires au pic de soins infirmiers en attente chez le donneur.

Chaque écart est calculé face au maintien sur **le même tirage**. Le maintien l’emporte
si aucun prêt admissible n’améliore strictement le total. Ces seuils servent à tester la
règle en simulation. La tolérance d’un établissement reste à convenir avec ses équipes.

## Cohorte et références

- 64 nouveaux sites synthétiques, IDs 1600 à 1663, 12 gardes par site, flux 1911.
  Toutes les gardes prévues entrent au dénominateur, y compris celles sans prêt faisable.
- Même moteur, mêmes poids, mêmes plans, mêmes tirages pour les quatre règles de choix :
  règle native du cockpit (minimum d’attente totale), règle donnant priorité au receveur
  avec le plafond de risque sur les soins, règle de marge d’effectif et règle candidate.
  Le maintien systématique sert également de référence absolue.
- Figer la décision avant de dérouler le compteur physique. Quatre futurs indépendants du
  moteur sont évalués par garde, avec des aléas communs aux plans comparés dans chaque
  futur. Les graines du compteur valent `30000000 + site * 1000 + garde * 10 + futur`.
  Les quatre suites d’une garde comptent ensemble pour une garde.
- L’attente en minutes-patients est intégrée sur quatre heures par trapèzes. Le pic de
  soins est un stock de minutes en attente aux huit échéances. Vérifier les franchissements
  d’effectif aggravés par les prêts aux changements exacts d’exposition.

## Décision avant toute proposition de pilote

Le passage synthétique nécessite tous les résultats suivants, avec des intervalles appariés
à 95 % par rééchantillonnage de 64 sites entiers (3 000 tirages, graine 734).

1. La borne basse du gain d’attente totale face au maintien est strictement positive.
2. La borne haute de l’attente totale supplémentaire face à la règle native est au plus
   **2 minutes-patients par garde**. Cette marge expérimentale permet de tester le compromis
   entre protection du donneur et efficacité globale.
3. Parmi les gardes où au moins un prêt est physiquement faisable, la borne haute de la
   différence de fréquence de l’événement donneur (candidate moins native) est strictement
   négative. Le taux est pondéré par les gardes faisables. Le bootstrap recalcule le quotient
   à chaque rééchantillonnage. Les taux par prêt choisi sont descriptifs, car les règles
   choisissent des gardes différentes.
4. La borne basse du gain d’attente du receveur face au maintien est strictement positive
   et aucun prêt retenu n’aggrave un franchissement du plancher d’effectif.

Rapporter les minutes-patients du receveur, du donneur et de la paire, les événements de file
et de soins séparément, le nombre de prêts et les périodes choisies. Les décisions humaines
et la performance en établissement restent à évaluer sur site. La règle n’est déployée par
aucune commande de cette étude.
