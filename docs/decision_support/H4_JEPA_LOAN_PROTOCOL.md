# Essai H4 du prêt infirmier entre deux unités

Protocole fixé avant le test de la variante. Référence du cockpit : `main` à la révision
`36c1f6abde7d29a3294e212bc403d3606ee952cf`. Toutes les observations et interventions
sont synthétiques. La décision porte sur une expérimentation, avec arbitrage final du cadre.

## Décision et population

Chaque origine est une garde avec deux unités, une mesure disponible à l’heure de décision,
six photographies historiques et les engagements horodatés déjà confirmés. U0 donne et U1
reçoit. Les options sont de maintenir ces engagements, de prêter 1 ETP immédiatement pendant
120 minutes ou de faire le même prêt à +30 minutes pendant 120 minutes. Le plancher
expérimental est de 2 ETP par unité. Le contrôle du cockpit écarte les mouvements qui
aggraveraient un franchissement du plancher, y compris en présence d’autres engagements.
Toutes les gardes prévues restent au dénominateur. Les actions et arrivées incertaines du
futur sont inconnues lors du choix.

## Modèles et données

- Référence principale : moteurs de dynamique et de scénarios de main, avec ses poids
  synthétiques reconstruits selon la commande officielle. Rapporter son choix natif qui
  minimise l’attente du réseau et son choix avec la même protection du donneur que le candidat.
- Candidat : prédiction d’embeddings par unité à 30 minutes et d’un embedding de réseau
  par heure, encodeurs cibles à moyenne mobile. Les deux niveaux contribuent à la prévision
  physique. La stochasticité des parcours est portée par le simulateur de scénarios du
  cockpit. Cet essai couvre quatre heures.
- Même apprentissage physique initial que main : 32 sites de quatre unités, 64 trajectoires
  factuelles par site, 620 mises à jour. Même choix d’itération sur les 8 sites de validation
  (100 à 107). Les têtes de flux sont ajustées pour chaque modèle par la procédure du cockpit.
  Initialisation principale 7143, répétitions 8143 et 9143. Deux modèles réentraînés avec
  la graine principale retirent respectivement les échanges inter-unités et les engagements
  hérités de la transition latente. Les engagements restent opposables à la faisabilité
  et aux têtes de flux de tous les modèles.
- Règle métier testée : prêter au receveur si sa pression mesurée (file + charge en
  équivalents de demi-heure, par lit) excède celle du donneur et si le donneur conserve une
  marge d’au moins 0,25 ETP au-dessus de son plancher pendant tout le prêt. Essayer
  l’horaire immédiat, puis le différé, sinon maintenir. La persistance sert de référence
  prédictive.
- Test fixé à 16 nouveaux sites (700 à 715), 12 origines par site, flux 731, pour un total de
  192 gardes à deux unités. Le compteur physique du dépôt rejoue les trois options avec la
  même bande d’aléas par garde et une graine indépendante de celle des prévisions. Le modèle
  neuronal est entraîné sur un autre simulateur. Les têtes de flux sont néanmoins ajustées
  sur la même famille de compteur que le test. Le test mesure aussi le passage de quatre à
  deux unités.

## Mesures et règle de décision

Pour les modèles protégés, choisir l’option admissible qui minimise les minutes-patients
d’attente du receveur, parmi celles dont le risque prédit de majorer le pic de charge du
donneur de plus de 15 minutes est au plus 20 %. Ce risque utilise 48 futurs appariés au
maintien. Une égalité favorise le maintien. Les résultats observés utilisent un autre tirage.
L’attente est l’intégrale trapézoïdale de la file sur quatre heures. Le pic du donneur est
le maximum de son stock de minutes de soins en attente aux huit échéances. Ce stock ne
mesure pas le nombre d’actes manqués ni leur gravité.

Comparaisons principales appariées entre le candidat 7143, main protégé et la règle de
marge. Condition de passage technique : borne basse à 95 % du gain d’attente chez le receveur
strictement positive face à chacune des deux références, et borne haute à 95 % de la fréquence
d’aggravation du donneur au plus 5 % de toutes les gardes. Les quatre taux de franchissement
et de dommage (par garde et par prêt quand applicable), la fréquence de prêt, les erreurs
de prévision, les contrastes d’action et le choix natif du cockpit sont à examiner avec le
verdict. Incertitude par bootstrap apparié de sites (3 000 réplications), sensibilité aux deux
autres initialisations rapportée séparément. Les seuils sont des hypothèses de recherche et
devront être fixés avec les cadres pour une évaluation en établissement.

La qualification sur gardes réelles et la mesure de l’effet d’un prêt effectivement exécuté
constituent les étapes ultérieures. Une expérimentation synthétique n’autorise aucune action
auprès d’un établissement.
