# MAIN-H4-10 · Apprentissage des erreurs résiduelles du simulateur

**Verdict du 4 décembre 2026 · Conserver le moteur actuel du cockpit · G2 NO-GO**

Dans les gardes où le générateur impose une transmission de surcharge entre deux unités, le graphe corrigé réduit de 41,6 % l’erreur de prévision des effets à H8 face au simulateur gelé. Une correction linéaire obtient des résultats proches. La pénalisation locale augmente et une rupture de régime peut rendre le réglage antérieur dangereux pour la qualité des décisions. Toutes les mesures ci-dessous sont synthétiques.

## Protocole de développement

La question principale est de savoir si une correction apprise sur des établissements distincts de ceux du simulateur améliore l’effet prévu des actions **et** le choix de plan. Le candidat principal est la graine 510 avec adaptation locale. La référence principale est la lecture physique `no_latent` réajustée de MAIN-H4-09, gelée avant cette expérience. Les graines 511 et 512 mesurent la sensibilité. Les comparaisons secondaires comprennent une constante locale, un modèle linéaire avec mémoire, un réseau privé des messages voisins et le candidat sans modulation locale.

Avant d’examiner les résultats des 20 sites de diagnostic, nous proposons les repères exploratoires suivants pour H8. Ils ne constituent pas des seuils de validation approuvés.

- Dans le monde témoin, correction moyenne absolue de la probabilité d’admission inférieure à deux points, augmentation de l’erreur d’effet et du regret inférieure à un patient·minute chacun.
- Dans le monde couplé, réduction d’au moins 5 % de l’erreur d’effet et du regret face au simulateur gelé. Examiner les intervalles appariés, les trois initialisations et le témoin linéaire avant d’attribuer un gain au réseau.
- Dans chaque monde, vérifier que la variation moyenne d’attente de l’unité la plus pénalisée par garde ne se dégrade pas de plus de cinq patients·minutes. Examiner aussi les extrêmes et les choix limités aux plans sans alerte locale.
- Vérifier la conservation des stocks, la stabilité du préfixe H4, la séparation des établissements et l’invariance de l’allocation physique pour un même plan. Mesurer séparément le coût de calcul.

Le protocole reste en développement. G1 reste à figer et G2 reste NO-GO.

## Ce que corrige GraphWorld

Le [graphe à ressources partagées](LATENT_RESOURCE_GRAPH.md) pouvait déplacer fortement une prévision d’attente même lorsque le calendrier physique suffisait à l’expliquer. Nous isolons ici une seule source d’erreur possible, la vitesse à laquelle une unité admet les personnes en attente lorsqu’un lit est prêt.

À chaque demi-heure et pour chaque futur simulé, le moteur calcule d’abord les sorties, les arrivées et les lits encore indisponibles. Soient \(n\) le minimum de la file et des lits prêts, et \(\ell_0\) le logit d’admission estimé par le simulateur à partir de l’effectif et de la charge précédente. Le nombre d’admissions suit la loi

\[
 A\sim\operatorname{Binomiale}\left(n,\sigma\left(\ell_0+
 \operatorname{clip}(s\,d_\theta,-2,2)\right)\right).
\]

La correction démarre exactement à zéro. L’encodeur initial gelé de GraphWorld résume les six derniers relevés de chaque unité. Un nouvel état récurrent de dimension 12 évolue séparément pour chaque unité, tirage et plan. Il reçoit l’effectif, la file, l’occupation, la charge précédente, les arrivées, les sorties, les lits bloqués et les lits libres, rapportés à la capacité. Les messages voisins ne peuvent transmettre que les données du dernier intervalle terminé. La revue a conduit à imposer ce décalage d’un pas et à refuser les anciens poids dont les dimensions étaient pourtant compatibles.

Les liens dirigés proviennent du graphe initial et des ressources compatibles communes à deux demandes. L’allocateur conserve l’identité de chaque demande et de ses deux ressources. Le correcteur agrège ces liens par unité. Avec deux unités connectées ici, chaque unité n’a qu’une voisine après normalisation. Ce test mesure l’intérêt du signal voisin. Il ne permet pas de conclure sur une topologie complexe, sur des nœuds latents par demande ou sur un réseau territorial.

Les actions n’entrent jamais par leur nom. Deux priorités qui produisent les mêmes événements et mobilisent le même effectif reçoivent ainsi les mêmes corrections à aléas identiques. Les admissions modifient ensuite l’occupation et la charge, ce qui peut influer sur les pas suivants. Le correcteur ne peut ni attribuer un transport, ni réserver une place, ni faire admettre plus de personnes que de lits prêts. Les prévisions individuelles des séjours déjà présents restent dans le moteur de sortie physique.

### Apprentissage et adaptation

La référence physique a été ajustée sur les sites 9100 à 9123 du protocole précédent. Tous les sites du présent apprentissage sont donc extérieurs à son ajustement. Les deux familles de gardes alimentent un même entraînement. Le réseau ignore la famille, l’identifiant du site et le résultat futur de chaque plan.

| Usage | Sites synthétiques | Gardes évaluées par site | Futurs par plan et par famille |
|---|---:|---:|---:|
| Apprentissage du correcteur | 32 | 2 | 6 |
| Sélection de l’itération | 8 | 1 | 16 |
| Diagnostic de développement | 20 | 1 | 128 |

Les cibles d’apprentissage sont les admissions effectivement simulées par le générateur indépendant. Les stocks antérieurs sont décalés d’un pas. La fonction de perte est la log-vraisemblance binomiale négative par possibilité d’admission, avec le logit physique gelé comme point de départ. Une cellule sans lit prêt ou sans personne en attente ne fournit aucune observation d’admission. AdamW effectue 360 mises à jour par lots de 96 trajectoires. Le choix se fait tous les 30 pas sur la perte de sélection. La graine principale retient le pas 240. Les deux autres retiennent le pas 270.

Pendant l’apprentissage, les états intermédiaires sont ceux des trajectoires de contrôle. Lors du rejeu, le modèle réinjecte uniquement ses propres réalisations. Les scores conditionnels à un pas sont calculés **après** les prévisions libres. Une amélioration de ces scores peut coexister avec une dégradation des décisions à huit heures.

Pour chaque nouveau site, six gardes antérieures de huit heures, distinctes et sans nouvelle intervention, déterminent le multiplicateur local \(s\). Le moteur essaie les valeurs de 0 à 3 par pas de 0,5. Une correction non nulle doit améliorer la log-vraisemblance totale de plus de deux unités pour être retenue. En cas d’égalité avec zéro, le simulateur garde son comportement initial. Le même multiplicateur s’applique à tous les plans. Il reste lié au modèle, aux coefficients physiques, à l’établissement et à la date de disponibilité de la dernière observation. L’expérience suppose une disponibilité immédiate en fin de garde. Aucun délai d’ingestion réel n’est modélisé.

Les comparateurs isolent plusieurs explications possibles.

- La constante locale est estimée sur les mêmes six gardes, entre −2 et +2 par pas de 0,1 avec la même pénalité.
- Le modèle linéaire reçoit les mêmes variables physiques, le même décalage voisin et une moyenne exponentielle des états passés, avec un poids de 0,5 pour le dernier pas. Sa sortie est bornée et modulée localement.
- Le réseau local conserve l’encodeur et la récurrence, avec les messages voisins annulés.
- Le réseau sans modulation utilise les poids de la graine 510 et un multiplicateur fixé à 1.

### Deux mécanismes et un changement de régime

Dans le monde témoin, le générateur historique détermine les admissions à partir des places possibles, de l’effectif et de la charge. Il subsiste des erreurs d’approximation entre ce générateur et le simulateur ajusté.

Dans le monde couplé, la pression d’une unité modifie le logit d’admission de sa voisine au pas suivant. Pour une unité \(j\) de capacité \(B\), avec effectif \(F\), lits bloqués \(D\), arrivées \(I\) et sorties \(E\), le générateur introduit volontairement le mécanisme

\[
 P_{j,t}=\tanh\left(2(1-4F/B)+6D/B+3(I+E)/B-0{,}5\right),
 \qquad d^*_{i,t+1}=0{,}65d^*_{i,t}-0{,}7P_{j,t},\quad d^*_{i,0}=0.
\]

Cette loi est une hypothèse de simulation construite pour tester la récupération d’une dépendance observable. Le correcteur n’a accès ni à la formule ni à sa valeur. Les deux familles partagent les demandes, les calendriers et les innovations exogènes. Les admissions, les stocks et les sorties ultérieures des nouvelles cohortes peuvent diverger.

Un diagnostic complémentaire échange les historiques entre les deux familles à site et requête identiques. Le modèle garde alors un réglage appris avant l’apparition ou la disparition de la dépendance. Cela teste une rupture brutale de régime. Les gardes sont synthétiques et séparées, sans continuité des séjours d’une garde à la suivante.

## Comment lire les résultats

Le diagnostic comprend 134 plans sur 20 sites, soit 17 152 trajectoires de contrôle par famille. Les mêmes 128 futurs servent à comparer chaque plan aux autres par site. H4 réutilise les quatre premières heures de H8. Le moteur prévoit avec 64 tirages par plan. Un contrôle complémentaire passe à 256 avec une autre graine de prévision, en conservant les mêmes futurs de contrôle.

L’attente est l’intégrale trapézoïdale de la file, en patients·minutes. L’erreur d’effet compare la variation prévue et la variation moyenne de contrôle face au maintien, par action et par unité. Le regret mesure l’excès d’attente totale du premier plan du classement face au meilleur coût moyen empirique du site. Il est sensible au bruit qui affecte le choix du meilleur plan. Le rapport contient aussi une comparaison qui choisit la référence sur 64 futurs et l’évalue sur les 64 autres, puis inverse les rôles.

Les moyennes donnent le même poids à chaque site. Les intervalles à 95 % proviennent de 10 000 rééchantillonnages appariés des 20 sites. Ils sont exploratoires, sans correction de multiplicité. Ils ne couvrent ni l’incertitude de conception du générateur, ni la diversité des hôpitaux réels. Un coût moyen plus faible peut cacher un transfert d’attente vers une autre unité. Un second classement écarte les plans signalés par les seuils locaux du moteur, tout en conservant le maintien. Son regret utilise le même meilleur coût sans restriction.

## Résultats du 4 décembre 2026

Le correcteur récupère une partie importante de la dépendance introduite dans le générateur. Le modèle linéaire en récupère presque autant. La dégradation locale dépasse notre repère exploratoire et un réglage devenu obsolète peut entraîner de mauvaises décisions. Aucun gain hospitalier réel n’est établi.

### Comparaison à huit heures

Les quatre colonnes sont en patients·minutes. Une valeur plus basse est préférable. La référence physique est le témoin le plus direct pour attribuer l’effet de la correction. Les recettes historiques changent aussi le modèle de lecture.

| Variante, 64 tirages | Erreur témoin | Regret témoin | Erreur couplée | Regret couplé |
|---|---:|---:|---:|---:|
| Recette de main reconstruite | 13,39 | 4,80 | 41,50 | 39,25 |
| Graphe de ressources MAIN-H4-09 | 12,90 | 5,75 | 40,24 | 44,29 |
| Simulateur physique gelé | 12,79 | 4,80 | 39,99 | 39,25 |
| Constante locale | 12,93 | 4,80 | 41,38 | 38,56 |
| Correction linéaire avec mémoire | 13,72 | 4,80 | 23,78 | 5,94 |
| Réseau sans messages voisins | 12,85 | 4,80 | 52,35 | 45,79 |
| Graphe sans modulation locale | 23,81 | 24,47 | 27,14 | 26,93 |
| Graphe corrigé, graine 510 | 13,63 | 4,80 | 23,34 | 5,19 |
| Graphe corrigé, graine 511 | 13,67 | 4,80 | 27,11 | 6,96 |
| Graphe corrigé, graine 512 | 13,85 | 4,80 | 24,33 | 4,62 |

**Le réglage local protège le monde témoin.** Il désactive la correction sur 19 sites sur 20. La probabilité conditionnelle d’admission change en moyenne de 0,34 point, pondérée par les possibilités d’admission à l’intérieur de chaque site. Les 20 choix restent identiques au simulateur. L’erreur augmente néanmoins de 0,84 [0,00 à 2,52], entièrement à cause du site 10301. Le repère de développement est respecté en moyenne et la non-dégradation reste incertaine.

**Les informations voisines sont utiles dans le monde couplé.** Le candidat principal réduit l’erreur de 41,6 %, avec un écart de −16,65 [−30,17 à −4,64]. Il réduit le regret moyen de 86,8 %, soit −34,07 [−85,56 à −0,39]. Douze classements changent. Huit améliorent l’attente totale de contrôle et quatre la dégradent. Le score de Brier conditionnel des admissions passe de 0,232 à 0,190 et l’erreur sur les lits prêts de 0,856 à 0,771 lit. L’erreur de charge infirmière reste proche de 26 minutes. Le témoin sans messages voisins se dégrade nettement.

**Le gain décisionnel est concentré.** Le site 10301 représente à lui seul 64,6 % du gain net de regret. Le correcteur et le modèle linéaire y privilégient le nettoyage de U0. Dans les futurs de contrôle, les deux unités gagnent respectivement 307,85 et 211,76 patients·minutes face au maintien. Le simulateur privilégie un renfort combiné au nettoyage de U1. L’écart total entre les plans atteint 440,27 patients·minutes. Si l’on retire après inspection les trois sites les plus favorables au graphe, son avantage moyen s’inverse de 0,61 patient·minute sur les 17 autres sites. Cette analyse de sensibilité conserve le résultat principal intact.

À H4, dans le monde couplé, l’erreur passe de 20,05 à 11,47 et le regret de 8,37 à 3,29. L’intervalle de l’écart de regret [−13,65 à +1,38] inclut zéro. Dans le monde témoin, l’erreur passe de 7,07 à 7,47 et le regret reste à 5,78.

### Le réseau fait-il mieux qu’une correction linéaire ?

À H8 dans le monde couplé, l’écart d’erreur face au modèle linéaire est de −0,44 [−4,20 à +3,78]. Les deux approches choisissent le même plan sur 18 sites sur 20. Le meilleur plan de contrôle change sur quatre sites entre les deux moitiés de 64 futurs. La comparaison avec une autre graine et 256 tirages de prévision donne les résultats suivants.

| Variante à H8 | Erreur couplée | Regret couplé | Variation de l’unité la plus pénalisée, moyenne |
|---|---:|---:|---:|
| Physique | 38,96 | 39,97 | +59,85 |
| Linéaire | 21,08 | 7,67 | +70,38 |
| Graphe corrigé | 19,73 | 11,16 | +67,28 |

L’erreur d’effet baisse encore de 49,4 % face au simulateur. L’intervalle sur l’écart de regret [−78,93 à +1,17] inclut cette fois zéro. Le modèle linéaire obtient un meilleur regret moyen que le graphe. La valeur ajoutée propre à la complexité neuronale reste indéterminée.

### Une meilleure moyenne peut déplacer l’attente

À H8 dans le monde couplé et avec 64 tirages, la variation moyenne de l’unité la plus pénalisée passe de +65,31 à +86,80 patients·minutes. L’écart de +21,49 [−23,78 à +60,86] dépasse le repère proposé de +5 en estimation ponctuelle. Avec 256 tirages, l’écart atteint encore +7,44. Il faut donc conserver le contrôle local malgré l’amélioration du coût total.

Sur la garde 10319, la priorité de transport donnée à U0 produit le compromis suivant face au maintien.

| Unité | Prévision corrigée | Moyenne des futurs de contrôle |
|---|---:|---:|
| U0 | −315,94 | −335,86 |
| U1 | +263,91 | +303,28 |
| Total | −52,03 | −32,58 |

Les seuils du scénario exigent une revue dès que l’attente augmente dans un tirage d’une unité. Dans le monde couplé à H8, les 20 premiers choix du graphe déclenchent une revue. Si l’on écarte mécaniquement tous les plans signalés, 18 sites gardent le maintien. Le regret passe de 5,19 à 136,97 et la variation locale la moins favorable retombe en moyenne à +0,07. Un site conserve pourtant une hausse dans les futurs de contrôle. Une revue humaine ne se réduit donc pas à ce filtre.

### Que se passe-t-il si le fonctionnement change ?

| Mécanisme futur à H8 | Historique utilisé | Erreur du graphe | Regret du graphe |
|---|---|---:|---:|
| Couplé | Couplé | 23,34 | 5,19 |
| Couplé | Témoin | 38,98 | 39,25 |
| Témoin | Témoin | 13,63 | 4,80 |
| Témoin | Couplé | 44,50 | 53,84 |

La disparition de la dépendance est particulièrement coûteuse si le correcteur continue à l’appliquer. Cette épreuve artificielle démontre une fragilité au changement de régime. Elle ne mesure pas la fréquence de tels changements dans un établissement.

## Vérification et portée

- Le corpus contient 452 origines appariées et 41 632 trajectoires, historiques inclus. Les stocks de patients et de lits se conservent. Les arrivées sont identiques entre plans et familles. Le premier pas de contrôle est identique entre familles. Les gardes d’un site sont datées, séparées et utilisent des identifiants de séjour distincts.
- Les 2 144 comparaisons plan–variante–famille retrouvent à H4 le préfixe de H8 pour les moyennes, les exemples exposés et les indicateurs de ressources. Les affectations et les prévisions individuelles restent identiques entre variantes pour chaque plan. Une correction nulle restitue les plans du simulateur à l’identique.
- Un contrôle supplémentaire sur les 104 704 trajectoires effectivement calculées pour la sensibilité à 256 tirages vérifie la conservation des stocks à chaque pas. Les variantes de correction nulle réutilisent la référence dans cette analyse.
- La revue indépendante a vérifié l’accord entre les entrées reconstruites à l’apprentissage et celles du rejeu sur la garde 10300. Les cinq modèles ont retrouvé des tenseurs identiques lors de deux ajustements avec messages décalés. Les poids de la première version à messages contemporains sont refusés.
- Les 11 926 trajectoires historiques du générateur MAIN-H4-09 et les indicateurs de ressources sont inchangés après vectorisation. Un contrôle complémentaire retrouve les mêmes réponses sur 408 plans du moteur standard.

La suite hybride compte 599 tests réussis. Le rapport principal a été reproduit à l’octet près avec les mêmes poids et le même corpus dans une copie propre des sources. La vue interactive a été testée à 390 et 1 240 pixels de largeur.

Sur la garde 10300 du monde couplé, à H4 avec 64 tirages, un second chronométrage après les autres calculs donne une médiane de 298 ms pour le simulateur, 327 ms pour la correction linéaire et 330 ms pour le graphe. Les P95 respectifs sont de 429, 438 et 400 ms. Chaque variante a été mesurée 30 fois en alternant l’ordre après trois passages de chauffe. Le premier chronométrage sous charge figure aussi dans les diagnostics. Un seul cas et la variabilité des queues de distribution empêchent de conclure à un gain de latence. Ces mesures excluent l’adaptation initiale, HTTP, l’archivage et l’interface.

Ces résultats portent sur deux unités, un mécanisme couplé volontairement observable, une seule garde de diagnostic par site et six gardes d’adaptation dans un régime habituellement stable. Les sites de diagnostic font désormais partie du développement. Aucun jeu réservé, aucune donnée patient, aucun entraînement payant, aucune modification du modèle servi et aucun déploiement.

## Prochaine expérience proposée · MAIN-H4-11

Tester une adaptation qui sait revenir au simulateur quand les observations récentes contredisent la correction. Comparer sur de nouvelles séquences chronologiques le simulateur, la correction linéaire et le graphe. Inclure des ruptures dans les deux sens, des retards d’observation et au moins trois unités. N’actualiser les modèles qu’après disponibilité des résultats. Mesurer le délai de retour au comportement de référence, les fausses désactivations, le regret cumulé et les pertes par unité. Présenter au responsable les plans qui offrent des compromis distincts entre attente totale et attente locale. Les limites opérationnelles doivent être définies avec les établissements avant toute qualification.

## Reproduction hors ligne

Le correcteur est optionnel dans le rejeu Python. Il exige un inventaire partagé, un état synchronisé, le bionettoyage, la lecture physique `no_latent` et le couple de poids associé. Les classements servent exclusivement au diagnostic. Le moteur renvoie toujours le maintien, sans recommandation. L’API, le cockpit et l’apprentissage continu des établissements conservent leur comportement habituel.

Depuis la racine du dépôt, installer les dépendances CPU habituelles. L’expérience utilise Python 3.11.18, PyTorch 2.15.0 CPU, NumPy 2.4.6, SciPy 1.17.1 et Pydantic 2.14.4. Faire pointer `run` vers le répertoire décompressé contenant `data`, `models`, `parent` et `reference`. Les commandes de comparaison exigent des fichiers de sortie neufs.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
python -m scripts.evaluate_latent_residual --data "$run/data" --models "$run/models" \
  --output "$run/replay.json"
python -m scripts.check_admission_precision --data "$run/data" --models "$run/models" \
  --output "$run/replay-256.json"
python -m scripts.diagnose_admission_replay --data "$run/data" --models "$run/models" \
  --report "$run/replay.json" --parent "$run/parent" --reference "$run/reference" \
  --output "$run/replay-diagnostics.json"
python -m scripts.report_admission_replay --report "$run/replay.json" \
  --precision "$run/replay-256.json" --output "$run/replay.html"
```

Pour reconstruire les poids à partir du simulateur physique gelé, générer un nouveau répertoire de travail puis exécuter les deux commandes suivantes. Le répertoire `parent` correspond au répertoire `models` du [protocole MAIN-H4-09](LATENT_RESOURCE_GRAPH.md). La référence est la recette de `main` au commit `aa1a877` reconstruite en synthétique. Si l’on repart du code seul, suivre d’abord les commandes de ce protocole. Les empreintes des sources du générateur ayant changé, régénérer les anciens caches H4-09 sur cette branche.

```sh
fresh=$(mktemp -d)
python -m scripts.latent_residual_data --output "$fresh/data"
python -m scripts.latent_residual_fit --data "$fresh/data" \
  --parent "$run/parent" --output "$fresh/models"
```

Exemple de rejeu sur une seule garde, avec la même variable `run` que pour la comparaison

```sh
python - "$run" <<'PY'
import sys
from pathlib import Path
from scripts.latent_residual_data import records
from scripts.latent_residual_fit import adapt, load

root = Path(sys.argv[1])
site, world = 10300, "coupled"
data = root / "data"
past = list(records(data, site, world, history=True))
policy = adapt(load(root / "models"), past)["graph-510"]
req, _ = next(records(data, site, world))
result = policy.replay(req)
print(result["experimental_admission_correction"])
for plan in result["plans"]:
    print(plan["id"], round(plan["expected_wait_patient_minutes"], 2),
          plan["requires_unit_review"])
PY
```
