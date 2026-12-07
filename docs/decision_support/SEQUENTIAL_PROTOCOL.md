# MAIN-H4-19/20 · Décisions successives et données interventionnelles

## Mandat et portée

Protocole de développement du 7 décembre 2026, écrit avant les nouveaux résultats.
Le mandat utilisateur couvre l'implémentation, les contrôles et les expériences
synthétiques locales sur CPU. Il ne promeut aucun poids dans le service, ne lance
aucune intervention hospitalière et ne consomme aucun service de calcul payant.
La qualification hospitalière et le holdout réservé restent hors de ce programme.

Objectif : distinguer support du calibrateur, erreur de dynamique après action,
conservatisme de la sélection et apport du latent. Un résultat négatif ou
indéterminé est une issue valide. G1 historique et G2 ne changent pas par une
exécution de ce banc.

## Hypothèses et comparaisons

H19-CAL : à graphe et procédure de nomination fixes, une calibration comportant
des origines après intervention améliore la couverture de ces nominations.
H20-DATA : à architecture, initialisation et budget comparables, ces origines
améliorent la prévision des effets et les décisions au-delà de données naturelles
supplémentaires. H20-LOSS : une perte de composition avec réencodage apporte une
amélioration supplémentaire à la supervision multihorizon déjà existante.

La première expérience conserve les entrées de GraphWorld : prêts infirmiers,
stocks observés, historique et engagements. Les effets transport, SMR et nettoyage
restent portés par le moteur physique et leurs contrôles existants. Cette ablation
du graphe ne qualifie pas à elle seule une politique de tous les leviers.

1. Référence actuelle reconstruite à partir de la recette publique de `main`.
2. Même initialisation, données naturelles, budget déclaré.
3. Même initialisation et budget, origines issues de décisions successives.
4. Même corpus que 3, avec perte de composition supplémentaire.
5. Référence physique/statistique sans contribution du graphe.

Les numéros d'établissements du nouveau développement sont séparés : 30000 pour
l'apprentissage, 30100 pour la sélection, 30200 pour la calibration, 30300 pour
l'évaluation de développement et 30400 pour le stress. Les plages complètes et
effectifs exacts sont enregistrés dans le manifeste de chaque exécution. Le
mode réduit sert à vérifier le mécanisme ; il ne remplace pas la proposition de
120 établissements ni une analyse de puissance. Aucune partition historique
réservée n'est ouverte. Les branches d'un parent restent dans sa partition.

## Environnement et information

L'environnement avance réellement de 30 minutes sous les actions exécutées.
Il conserve stocks, historique de six observations et engagements datés. Une
absence de nouvelle action conserve les interventions héritées. Les actions
admissibles respectent les ressources de la source et de la destination.
Les innovations exogènes sont indexées par site, épisode, flux et instant, sans
consommation dépendante de l'action. Les branches partagent un passé exact.

Le prédicteur reçoit uniquement l'origine et l'action proposée. Le générateur,
ses paramètres cachés et ses innovations futures restent dans l'évaluateur.
L'exposition réalisée après la décision n'est pas une entrée de cette décision.
Le journal distingue décision, acceptation, réalisation, observation et moment
de disponibilité. Un résultat n'est éligible à l'adaptation qu'après disponibilité.

Les cibles appariées H4 poursuivent les engagements après la nouvelle action,
sans décision supplémentaire. Les résultats d'une garde H8 portent au contraire
sur la politique complète, réévaluée à chaque demi-heure. Ces deux estimands
sont enregistrés séparément. Une continuation sans nouvel ajout observe le coût
après H8 ; le bilan ne peut pas cacher une file ou un engagement au-delà de H8.

La dynamique physique de développement est distincte du réseau. Une variation
de mécanisme mesure une sensibilité synthétique, pas une indépendance causale
vis-à-vis du monde hospitalier. Niveau de pression et signe/force d'effet sont
des axes différents.

## Calibration et contrôle des fuites

Les trajectoires de collecte explorent des actions admissibles, dont des actions
inefficaces. La politique de qualification choisit librement. Le support compte
les sites distincts, épisodes parents, décisions antérieures et échéances,
avant tout filtrage des nominations. Le nombre de branches n'est pas l'effectif
indépendant.

Le diagnostic hors échantillon sépare les établissements de calibration en
groupes. Un groupe ne produit pas ses trajectoires avec une politique ajustée sur
ses propres résultats. Les scores sur un panel commun sont distincts des scores
sur les seules actions exécutées. Les résultats de qualification ne réajustent
ni modèle, ni seuil, ni hyperparamètre.

## Risque local et politique complète

Trois objets sont distincts : probabilité prédictive dans une distribution
cible, enveloppe prudente entre mécanismes et borne Monte-Carlo. Le Brier porte
sur la première. Une enveloppe de minimum/maximum n'est pas une borne de confiance.

La nomination est figée avant sa vérification finale. Une série indépendante
vérifie seulement le plan nommé contre la poursuite des engagements. Chaque
comparaison par unité/référence/événement garde sa part du budget. Le budget
d'erreur de couverture de 5 % est réparti sur au plus 16 échéances. Il est
différent du seuil de risque opérationnel. L'effectif de vérification est fixé
avant ses résultats ; ni sélection répétée sur le même lot ni arrêt au premier
succès. Une relecture identique ne dépense aucun budget supplémentaire.

L'identité du bulletin, du plan, de l'état, du modèle, du générateur et des
échantillons est conservée. Les vérifications sont explicites, hors des routes
GET du comparateur. Les diagnostics locaux n'affirment pas qualifier le risque
cumulé d'une garde. Celui-ci est mesuré sur la politique gelée et des épisodes
complets distincts de l'ajustement.

## Mesures et décision scientifique

- Erreur factuelle et de contraste par nombre d'interventions antérieures.
- Couverture avant filtrage, motifs d'abstention et taux de gardes actives.
- Attente par unité et totale sur toutes les gardes, abstentions comprises.
- Forte perte locale : plus de 60 patients-minutes supplémentaires dans une unité
  face à la poursuite, et événement séparé sur la garde face au maintien initial.
- Stocks, continuité temporelle, engagements dupliqués et séparation des sites.
- Coût après la garde, effectifs engagés et temps d'exécution par composant.
- Coût de vérification incluant ses nouveaux tirages ; aucune extrapolation du
  microbenchmark de résumés H4-18 à toute la boucle.

Les gains et intervalles sont calculés par établissements appariés. La meilleure
action connue rétrospectivement est uniquement une référence descriptive. Les
seuils proposés de 80 %, -15 % et -10 % restent exploratoires ; le mode réduit
rend un diagnostic, jamais une autorisation de promotion. Un effet non détecté
avec un intervalle large est indéterminé.

## Reproductibilité et arrêt

Chaque campagne conserve configuration, identités des partitions, empreintes
du code et des modèles, graine, versions des dépendances, nombre de transitions
utilisées, mises à jour et temps. Les sorties sont isolées ; le programme refuse
d'écraser une campagne existante. Les budgets CPU et effectifs sont déclarés dans
la ligne de commande et le manifeste. En cas d'invariant violé ou de limite de
calcul atteinte, l'exécution s'arrête explicitement sans produire un succès.

Les résultats sont ajoutés dans un document distinct après exécution. Toute
correction qui change un estimand ou une règle de décision est datée avant le
rejeu ; une analyse après inspection reste exploratoire.

## Instanciation CPU de développement — avant exécution du banc

**7 décembre 2026.** Cette section décrit l'instanciation de
`scripts/benchmark_sequential_policy.py` avant sa première campagne complète.
Elle complète le protocole ci-dessus sans remplacer le protocole historique ni
ses gates. Les résultats du pré-entraînement GraphWorld sont déjà connus à cette
date ; le présent gel concerne le nouveau banc de politiques. Le manifeste
conserve l'empreinte de ce document, des sources et des artefacts effectivement
utilisés. Aucun résultat de la campagne complète n'a servi à choisir les seuils
ci-dessous.

### Périmètre, cohortes et horizons

Le banc commande des **prêts infirmiers uniquement**, sur quatre unités. Le
catalogue contient au plus neuf choix, dont la poursuite sans nouvel ajout, avec
des prêts de 0,25 ou 0,5 ETP pendant 60 ou 120 minutes, dans les limites des liens,
effectifs et engagements observés. Il ne reproduit ni le catalogue complet ni
les expériences corrigées de MAIN-H4-16.

La configuration de développement retenue comporte :

- **Calibration : huit sites, 30200 à 30207.** Pour chaque site et mécanisme,
  deux corpus de même budget sont constitués : deux épisodes naturels pour le
  premier ; un épisode naturel commun et un épisode exploratoire pour le second.
  Le deuxième épisode a la même identité parent et les mêmes innovations de
  départ dans les deux corpus. Les actions exploratoires admissibles sont
  tirées sans consulter les futurs résultats ni un calibrateur ajusté sur eux.
- **Évaluation : huit sites, 30300 à 30307**, avec un épisode par site et mécanisme
  pour chacun des onze bras. Ces sites ont déjà servi au diagnostic du
  pré-entraînement ; leur nouvelle graine ne constitue pas un holdout final
  encore aveugle. L'ensemble reste un panel de développement.
- **Trois mécanismes d'effet des prêts :** `standard`, `neutral`, `reversed`,
  appliqués à chaque site. Les graphes B/C/D ont été entraînés sur le mécanisme
  standard ; les deux autres mesurent leur sensibilité synthétique. En revanche,
  les nouveaux calibrateurs sont ajustés sur les trois mécanismes : ce ne sont
  pas des mécanismes tenus hors de leur calibration.
- **Trois profils de pression :** `normal`, `surge`, `recovery`, affectés par
  `PRESSURES[site % 3]`. Chaque site conserve un seul profil. Pression et site ne
  sont donc pas croisés ; les résultats par pression ne permettent pas d'isoler
  son effet de celui des établissements.
- **Seize décisions à trente minutes, soit H8**, suivies de **quatre heures sans
  nouvelle intervention**. Les engagements hérités continuent pendant cette
  prolongation. Les coûts H8, de la prolongation et H12 sont rapportés séparément.
  Les branches diagnostiques locales prédisent H4 depuis chaque décision et
  poursuivent ensuite les seuls engagements de cette branche.

Cela représente 24 gardes appariées par bras et 264 gardes de politique au total,
avec huit groupes indépendants au niveau établissement. Chaque corpus de
calibration prévoit 48 épisodes et jusqu'à 768 nominations. Le nombre exact de
nominations admissibles est enregistré ; une absence de nomination n'est pas
une réussite. Les branches, mécanismes et horizons d'un même site ne sont pas
comptés comme autant d'établissements indépendants.

### Onze bras effectivement exécutés

| Identifiant du bras | Comportement et référence utilisée |
|---|---|
| `maintain` | Aucun nouvel ajout ; poursuite des engagements et dynamique naturelle. |
| `fixed_initial` | Une nomination au début, appliquée si elle passe le filtre brut ; aucun nouvel ajout ensuite. Ce bras ne préprogramme pas une séquence de seize actions. |
| `replan_raw` | Réévaluation toutes les trente minutes avec le graphe initial et ses readouts ; filtre probabiliste brut. |
| `natural_calibration` | Mêmes graphe et procédure de nomination ; calibration issue des deux épisodes naturels. |
| `interventional_calibration` | Mêmes graphe et procédure de nomination ; calibration issue d'un épisode naturel et d'un épisode exploratoire. |
| `robust_interventional_calibration` | Même calibration enrichie, avec minimum du succès et maximum de la perte entre mécanismes, au lieu de leur moyenne prédictive. |
| `sequential_verification` | `replan_raw` suivi d'une vérification finale indépendante à budget statistique réparti sur la garde. Aucun calibrateur enrichi n'est ajouté dans ce bras. |
| `no_latent_physical` | Moteur conservatif et readout statistique `no_latent`, avec les mêmes nominations et seuils ; aucune trajectoire GraphWorld n'entre dans ce readout. |
| `B_natural_origins` | Graphe B du pré-entraînement, issu d'origines naturelles avec contrastes d'actions isolées, et readouts réajustés pour ce graphe ; filtre brut. |
| `C_interventional` | Graphe C entraîné sur les origines après intervention, avec readouts réajustés ; filtre brut. |
| `D_interventional_sequence` | Même corpus que C et perte composée supplémentaire, avec readouts réajustés ; filtre brut. |

La comparaison `sequential_verification` contre `replan_raw` isole l'ajout du
contrôle statistique final. Elle ne modifie simultanément ni le corpus de
calibration ni le graphe. Les comparaisons entre B/C/D et la référence portent
sur des couples graphe/readouts cohérents, dont les empreintes sont conservées.

### Information accessible et procédure de nomination

L'adaptateur `sequential_forecast.py` appelle le simulateur conservatif de main.
Il reçoit uniquement l'`Origin` public et les actions admissibles. L'environnement
de développement ne suit pas des séjours individuels ; chaque census est donc
converti en séjours synthétiques avec un **âge proxy fixe de quatre à huit
heures**. Ce proxy est réinstancié au bulletin suivant. Il ne constitue pas un
suivi longitudinal réel des séjours et peut créer un écart structurel de durée
de séjour entre prédicteur et environnement. Aucun âge futur ni paramètre caché
du générateur n'est transmis au modèle.

Chaque nomination utilise **16 tirages**, communs entre les options à cet état.
Le filtre brut exige simultanément un gain moyen d'attente strictement positif,
une fréquence de succès d'au moins **0,65**, et une fréquence de forte perte d'au
plus **0,20**. Une forte perte locale signifie **plus de 60 patients-minutes
supplémentaires dans au moins une unité** sur H4, face à la poursuite des
engagements. Le succès signifie un gain total strictement positif **et l'absence
de cette forte perte**, afin que succès et perte soient des événements exclusifs.

Parmi les candidats passant ce filtre brut, la nomination maximise le gain
moyen ; si aucun ne passe, le candidat de plus grand gain est tout de même nommé
pour pouvoir mesurer la calibration et les refus. La calibration s'applique à
cette nomination déjà fixée ; elle ne réoptimise pas tout le catalogue. Les
seuils 0,65/0,20/60 sont des choix exploratoires pour ce banc et ne sont pas des
seuils d'acceptabilité hospitalière.

La vérité contrefactuelle diagnostique est calculée après fixation de la
décision. Elle ne sélectionne ni le plan ni l'action exploratoire. Les graines
de nomination et de vérification dépendent d'informations publiques et de la
graine du protocole ; les labels cachés de mécanisme, le nom du bras et les
résultats futurs ne doivent pas changer une décision sur un préfixe public
identique. Les contrôles d'intégrité et de disponibilité des artefacts restent
actifs.

### Calibration, vérification finale et portée statistique

La calibration sépare l'échéance, la première décision ou les décisions
ultérieures, et le mécanisme lors de l'ajustement. Son application ne reçoit
aucun mécanisme caché. Le seuil de support est **six sites distincts par
mécanisme et strate** ; il ne mesure pas un voisinage local état/action/score.
Le diagnostic comporte **quatre plis par sites entiers**, soit six sites
d'ajustement et deux sites tenus à l'écart par pli. La collecte est exploratoire
et indépendante des coefficients ajustés ; ce cross-fitting ne prétend pas
qualifier une politique déployée.

La moyenne à poids égaux des trois cartes donne une prévision pour l'estimand
déclaré de mélange à scores fixes. L'enveloppe prudente reste un objet distinct.
Seule la première reçoit un Brier hors échantillon, sur le même support que la
prévision brute. Ce diagnostic ne démontre pas que les poids conditionnels des
mécanismes dans la population observée sont égaux, ni que le mélange est calibré.

La vérification finale fige la nomination puis emploie **64 nouveaux tirages**,
sans réutiliser les tirages de sélection et sans arrêt optionnel. Le budget de
couverture total est **alpha = 0,05**, réparti sur seize échéances, puis sur
quatre unités, une référence et un événement : `alpha_local = 0,05 / (16 × 4)`.
Le passage exige que chaque borne supérieure de Clopper–Pearson soit au plus
0,20. Un refus entraîne la poursuite des engagements, sans nouvelle tentative
sur un autre plan au même instant.

Le filtre brut utilise l'événement **union des pertes locales** ; les bornes
finales qualifient séparément les quatre probabilités locales avec une couverture
simultanée. Ces bornes ne constituent donc ni une borne de 0,20 sur l'union des
quatre pertes ni une borne de risque hospitalier sur la garde complète. Les
pertes réellement observées sur H8 et H12 sont mesurées séparément face au bras
`maintain`. La relecture du même bulletin ne dépense aucune allocation nouvelle.

### Sorties prévues et décision à l'issue de ce banc

Le rapport présentera attente H8/H12, dégradations locales, fréquence des gardes
avec intervention, nominations et abstentions, support après intervention,
succès des vérifications, conservation physique, engagements et coûts de calcul.
Les intervalles descriptifs rééchantillonnent les huit sites appariés ; ils ne
reçoivent pas de garantie simultanée sur les nombreuses comparaisons entre bras.
La fréquence de pertes diagnostiques des seules interventions ne remplace pas
le risque de la politique complète, abstentions comprises.

Les mesures de latence distinguent la nomination et la vérification avec ses
nouveaux tirages. Le cache réutilise les nominations de préfixes identiques ; ces
durées CPU ne sont pas la latence complète de l'API ou du navigateur. Les limites
de temps figurent dans la commande et le manifeste ; une campagne interrompue
reste marquée incomplète. Aucun poids n'est promu et aucun gate historique n'est
levé sur la seule base de ce panel.
