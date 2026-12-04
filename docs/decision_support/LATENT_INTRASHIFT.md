# MAIN-H4-12 · Apprendre pendant la garde et décider sous incertitude

**Verdict du 4 décembre 2026 · Deux évolutions implémentées hors ligne. Quatre repères sur sept atteints. G2 NO-GO.**

À H8 avec retards, le graphe mis à jour en cours de garde et pondéré sur sept hypothèses réduit le regret moyen de **16,6 %** face au filtre précédent. Son avantage sur le réglage figé reste incertain. Le mélange améliore l’estimation des effets locaux dans les douze sites. Les ruptures restent lentes à identifier et les intervalles à 80 % ne couvrent que 68,1 % des résultats de contrôle.

Dans ce panel synthétique, le meilleur regret moyen revient au simulateur physique à H4 et au mélange linéaire à H8. Je recommande de retenir ces deux références pour la prochaine expérience. Le cockpit reste inchangé.

## Protocole de développement du 4 décembre 2026

L’[expérience précédente](LATENT_REGIME_ADAPTATION.md) a montré des réactivations tardives. Nous testons deux modifications à poids neuronaux gelés. La première utilise chaque demi-heure dès que ses observations et celles qui la précèdent sont disponibles. La seconde garde les sept intensités possibles de la correction des admissions. Pour chacune, le moteur simule des trajectoires complètes. Le classement et le risque local utilisent la distribution pondérée de ces trajectoires.

### Comparaison définie avant examen des scores

Le plan principal croise deux délais de disponibilité et deux façons de décider. Les quatre bras utilisent exactement le même filtre à pas de 30 minutes. Cela isole l’effet de la disponibilité des observations de celui du vieillissement entre les pas.

| Disponibilité des demi-heures | Intensité unique | Mélange des sept intensités |
|---|---|---|
| Après réception de toute la garde | Référence du plan factoriel | Mélange seul |
| Dès réception du préfixe complet | Actualisation seule | Deux évolutions ensemble |

Les autres témoins sont le simulateur physique, le graphe réglé une fois sur six gardes, le filtre historique de MAIN-H4-11 qui agrège la vraisemblance par garde, sa variante avec mélange et les deux variantes en demi-heures avec correcteur linéaire. Le simulateur reste l’une des sept hypothèses du mélange. Le seuil de 60 % du filtre précédent s’applique uniquement au choix d’une intensité unique.

Le critère principal est le regret moyen à H8 sur les deux séquences avec rupture et transmission retardée. Il mesure l’attente supplémentaire du plan classé premier face au meilleur plan moyen de contrôle, en patients·minutes par comparaison. Les horizons se chevauchent. Additionner ces regrets comme des minutes réellement perdues pendant la garde serait incorrect. Chaque site pèse autant. Les intervalles descriptifs à 95 % rééchantillonnent les sites par paires 10 000 fois avec la graine 512.

Nous proposons les repères suivants pour poursuivre le développement. Ils ne valent aucune autorisation de déploiement.

- Les deux évolutions ensemble doivent réduire le regret moyen d’au moins 10 % face au filtre historique et face au réglage figé, avec une borne supérieure négative pour les deux différences de regret.
- Le surcroît d’attente moyen de l’unité la plus pénalisée doit rester au plus cinq patients·minutes au-dessus du réglage figé.
- Le filtre en demi-heures doit atteindre le bon état pendant deux décisions consécutives dans les quatre heures suivant la rupture pour au moins 75 % des sites dans chaque sens. Le premier état compté est celui de la première demi-heure terminée après la rupture. Nous publierons aussi le délai à partir de la première observation exploitable.
- Quand la propagation est stable, le filtre doit retenir le bon état au moins 90 % du temps dans chaque famille, sur les seize décisions après le début de la garde. Ces indicateurs décrivent la version à intensité unique. Le mélange n’a pas de bascule binaire.
- L’évaluation secondaire couvre H4, la transmission immédiate, le score de Brier des pertes locales, la couverture et la largeur de l’intervalle central de 80 % sur l’attente totale, la stabilité du meilleur plan et les alertes. Aucun réglage sur les résultats.

Les douze sites fictifs 12100 à 12111 ont trois unités chacun. Après six gardes de huit heures, la dernière garde conserve son régime ou change après deux heures, dans les deux sens. Le modèle ignore ce mécanisme et son horaire. Nous calculons son état toutes les 30 minutes et comparons les plans après 2 h, 2 h 30, 3 h, 4 h, 6 h et 8 h. À 2 h, aucune observation postérieure au changement n’existe encore.

Le relevé agrégé des stocks et de l’historique des unités est disponible au moment de décider. Les événements détaillés nécessaires à l’apprentissage peuvent être publiés plus tard, livrés dans le désordre ou bloqués par une interruption. Les comparaisons repartent de l’état agrégé observé. Les dossiers individuels et une partie des ressources sont reconstruits synthétiquement pour ces comparaisons. Les futurs de contrôle supposent que le mécanisme en vigueur à la décision persiste sur l’horizon. Les actions comparées ne sont jamais exécutées dans le flux factuel. L’expérience ne mesure donc pas les effets cumulés d’une politique déployée.

G1 reste à figer. G2 reste NO-GO. Aucun jeu réservé, donnée patient, entraînement payant ou déploiement.

## Fonctionnement du prototype

### Une demi-heure utilisable une seule fois

Le journal SQLite identifie l’établissement, les poids, la version du calcul, la garde et le plan effectivement exécuté. Chaque ligne porte l’indice du pas, la date de publication et la date de réception. La ligne contient, dans l’ordre des unités, la file, l’occupation, la charge infirmière en attente, les arrivées, les admissions, les sorties, les lits bloqués et les lits disponibles. Le moteur vérifie les huit champs. Les bilans des flux et des lits sont contrôlés.

Une livraison identique est sans effet. Un conflit, une tentative d’antidater une livraison déjà inscrite ou deux gardes qui se chevauchent pour le même site et les mêmes poids sont refusés. Si le troisième pas arrive avant le deuxième, il reste en attente. Le réseau récurrent a besoin de l’historique complet depuis le début de la garde. Après réception du deuxième pas, les deux contributions deviennent utilisables à leur date effective de réception. Le modèle conserve l’âge physique de chaque observation. Un rejeu antérieur à cette date ne les voit pas.

Le calcul peut reconstruire l’état récurrent sur les lignes déjà connues. Seules les contributions nouvelles entrent dans le journal. À la clôture, l’agrégation historique reste disponible séparément. Elle ne s’ajoute jamais aux contributions par demi-heure. Un établissement ne modifie ni les paramètres d’un autre site ni le socle neuronal commun.

Le journal suppose des horodatages fiables fournis par le rejeu. Il conserve les agrégats bruts et les scores. La séparation logique par site et version sert à l’expérience. Une exploitation réelle demanderait notamment un contrôle des accès, une politique de conservation et la gestion des corrections de données.

### Sept futurs possibles pour la correction des admissions

Les intensités sont 0, 0,5, 1, 1,5, 2, 2,5 et 3. Zéro restitue la référence physique. À chaque pas reçu, la vraisemblance des admissions réalisées parmi les possibilités physiques actualise les poids. Entre observations, sur une durée de Δ jours, le filtre conserve une part 0,82^Δ de sa distribution et réintroduit la distribution initiale pour le reste. Celle-ci donne 65 % au simulateur et répartit les 35 % restants également.

Sans aucune possibilité d’admission déjà observée, les deux variantes reviennent exactement au simulateur. Ensuite, la variante ponctuelle choisit zéro si le poids cumulé des corrections positives est inférieur à 60 %. Sinon, elle prend la médiane conditionnelle des intensités positives. Le mélange conserve toute la distribution. En cas de silence prolongé, son poids revient progressivement vers la distribution initiale. Un « arrêt » du filtre ponctuel peut donc coexister avec une correction dans le mélange.

Pour un plan donné, le moteur calcule 32 trajectoires pour chaque intensité de poids positif. Il conserve une même intensité pendant toute la trajectoire et réutilise les mêmes aléas physiques entre les plans et les intensités. Pour chaque quantité d’intérêt, il combine les distributions simulées avec les poids locaux.

\[
P(Y_a\le y\mid\mathcal I_t)=
\sum_{s}p_t(s)\frac{1}{32}\sum_{d=1}^{32}\mathbf{1}\{Y_{a,s,d}\le y\}.
\]

Cette méthode préserve les non-linéarités des admissions et des files. Pour mesurer une perte locale, elle compare chaque trajectoire au maintien avec la même intensité et le même tirage. Les intervalles à 80 % utilisent les quantiles pondérés à 10 et 90 %. La variance totale distingue la dispersion des futurs à intensité fixée et le désaccord entre intensités. Les 224 trajectoires éventuelles par plan réutilisent 32 jeux d’aléas. Elles ne constituent donc pas 224 observations indépendantes.

Le premier du classement minimise l’attente totale moyenne. La probabilité de finir premier partage les égalités entre plans et peut désigner un autre favori. La vue conserve les alertes et les compromis de Pareto entre attente totale et variation la moins favorable par unité. Le rejeu renvoie toujours le maintien comme plan sélectionné, avec un statut de comparaison seule.

### Informations disponibles au moment de décider

Les six gardes initiales sont complètes. Pendant la septième, le scénario immédiat publie et reçoit chaque ligne à la fin du pas. Le scénario retardé ajoute zéro à deux demi-heures de publication, parfois une demi-heure de réception, et une interruption de 90 minutes décalée selon le site. Les arrivées peuvent se désordonner. Chaque classement est calculé pour tous les bras et les deux horloges avant ouverture des futurs de contrôle correspondants.

L’état courant contient l’historique agrégé des unités. Les files, l’occupation, le travail en attente, les nombres de lits bloqués et les engagements infirmiers datés sont repris à la décision. Les identités et attributs des séjours, les demandes de sortie, l’état détaillé des ressources et les covariables futures sont générés à partir de graines communes par site et instant. La mémoire de pression du générateur de contrôle repart à zéro à chaque comparaison. Ces hypothèses limitent l’interprétation des classements successifs comme trajectoire continue d’un hôpital.

Dans ce système fermé, les admissions sont égales à la file précédente plus les arrivées moins la file courante. Les sorties se déduisent ensuite de la variation de l’occupation. Les deux horloges comparent donc deux règles de disponibilité des observations détaillées. Elles ne démontrent aucune nécessité d’attendre une validation tardive quand des bilans fiables sont déjà disponibles. Les transferts internes, corrections de saisie et événements manquants pourraient invalider ces identités en pratique.

## Résultats sur les changements de fonctionnement

Les valeurs suivantes sont des regrets moyens par comparaison. Plus la valeur est basse, moins le choix proposé ajoute d’attente par rapport au meilleur plan estimé sur les 32 futurs de contrôle. Chaque colonne combine 144 décisions, soit douze par site. La transmission retardée à H8 est la comparaison principale.

| Méthode | H8 retardée | H8 immédiate | H4 retardée | H4 immédiate |
|---|---:|---:|---:|---:|
| Simulateur physique | 28,53 | 28,53 | **9,86** | **9,86** |
| Graphe réglé une fois | 37,37 | 37,37 | 14,15 | 14,15 |
| Filtre historique par garde, intensité unique | 37,46 | 37,27 | 13,28 | 13,42 |
| Filtre historique par garde, mélange | 32,12 | 32,15 | 12,47 | 13,15 |
| Demi-heures retenues jusqu’à clôture, intensité unique | 37,46 | 37,03 | 13,28 | 13,08 |
| Demi-heures retenues jusqu’à clôture, mélange | 32,12 | 32,14 | 11,80 | 12,48 |
| Demi-heures disponibles, intensité unique | 33,46 | 31,93 | 13,85 | 13,38 |
| **Demi-heures disponibles, mélange du graphe** | **31,26** | **31,32** | **12,59** | **12,52** |
| Demi-heures disponibles, linéaire à intensité unique | 33,25 | 31,80 | 12,75 | 12,49 |
| Demi-heures disponibles, mélange linéaire | **25,73** | **25,76** | 11,39 | 10,26 |

Le témoin linéaire exploite aussi les relations entre unités et les décalages temporels. Son résultat interroge l’apport de la correction neuronale récurrente sur ces données. Il ne permet pas de conclure que les interdépendances sont inutiles.

### Que rapporte chacune des deux évolutions ?

À H8 avec retards, voici les différences appariées de regret du graphe, en patients·minutes. Une différence négative est favorable. Les deux premières lignes prennent comme référence le filtre par demi-heure qui attend la clôture et retient une seule intensité.

| Modification | Écart moyen | Intervalle descriptif à 95 % |
|---|---:|---:|
| Recevoir les demi-heures plus tôt, intensité unique | −4,00 | −10,15 à +0,35 |
| Mélanger les intensités, garde complète | −5,35 | −13,38 à +0,27 |
| Les deux évolutions ensemble | −6,20 | −14,26 à −0,013 |
| Ajouter le mélange quand les demi-heures sont déjà utilisées | −2,20 | −6,13 à +0,41 |
| Utiliser les demi-heures plus tôt quand le mélange existe déjà | −0,86 | −2,39 à +0,72 |

L’amélioration conjointe est inférieure à la somme des deux améliorations prises isolément. L’interaction estimée vaut +3,14, avec un intervalle de −0,56 à +8,71. Les contributions propres de chaque évolution au classement restent incertaines.

Face au filtre historique, le regret moyen baisse de **16,6 %**. La borne supérieure de l’intervalle est très proche de zéro. Le premier plan change dans 22 décisions sur 144, avec 13 améliorations, 8 dégradations et une égalité. Cinq sites progressent, trois se dégradent et quatre restent à égalité. Deux sites, 12103 et 12107, concentrent l’essentiel du gain moyen. Le repère de développement face au filtre historique est atteint.

Face au réglage figé, la baisse ponctuelle est de **16,4 %**, avec un écart de −6,11 et un intervalle de −14,95 à +0,92. Le repère exigeait aussi une borne supérieure négative. Il est manqué. Face au mélange linéaire, le graphe ajoute 5,53 patients·minutes, de +0,40 à +12,30. Face au simulateur physique, il ajoute 2,73, de −9,67 à +14,19.

### Le résultat le plus régulier concerne les effets locaux

Quand les demi-heures sont déjà utilisées, passer d’une intensité unique au mélange réduit l’erreur absolue moyenne sur l’effet des actions de **36,85 à 33,53** patients·minutes par unité. Le score de Brier du risque d’augmenter l’attente locale passe de **0,1179 à 0,1130**. Ces deux erreurs diminuent dans **les 12 sites**. Les intervalles des différences sont respectivement de −4,27 à −2,42 et de −0,0067 à −0,0032. Pourtant le classement ne change que 17 fois, avec autant d’améliorations que de dégradations et une égalité.

Le score de Brier compare la probabilité annoncée de dégradation à chaque réalisation de contrôle, hors maintien. L’erreur d’effet compare la variation moyenne prévue face au maintien à sa contrepartie dans les contrôles. Le calcul donne le même poids aux comparaisons, puis aux sites. Les deux scores résument des questions différentes.

La couverture de l’intervalle annoncé à 80 % sur l’attente totale passe de 66,0 % à **68,1 %**. Sa largeur moyenne passe de 6 629 à 6 863 patients·minutes. Même avec le mélange, l’incertitude reste sous-estimée sur ce critère. Le score d’intervalle, qui pénalise aussi les dépassements, est fourni dans les résultats.

### Le gain total masque des pertes entre unités

Le premier plan du mélange du graphe réduit en moyenne l’attente totale de 117,18 patients·minutes par rapport au maintien. Dans la même comparaison, l’unité la plus pénalisée par décision subit en moyenne **+141,23** patients·minutes. Le maximum atteint +659,06. Face au réglage figé, la différence locale moyenne vaut +0,40, de −5,55 à +5,63. Le repère de cinq sur la moyenne est atteint, avec une incertitude qui dépasse cette limite.

Les seuils synthétiques signalent toute hausse dans une unité, même sur un seul futur de poids positif. Le premier choix du mélange déclenche donc une alerte dans les 144 prévisions et 143 contrôles sur 144. Exclure tous les plans signalés conduit au maintien dans 139 cas et porte le regret moyen à 148,42. Ces seuils ne représentent pas une politique validée avec un établissement.

### Le filtre reste lent quand le fonctionnement change

| Indicateur du filtre ponctuel par demi-heure | Retards | Immédiat | Repère |
|---|---:|---:|---:|
| Activation confirmée en quatre heures | 4/12 | 5/12 | ≥ 9/12 |
| Arrêt confirmé en quatre heures | 4/12 | 6/12 | ≥ 9/12 |
| Correct si la propagation reste absente | 192/192 | 192/192 | ≥ 90 % |
| Correct si la propagation reste présente | 184/192 | 185/192 | ≥ 90 % |

Avec retards, à la fin de la garde, le filtre est dans le bon état sur sept sites après apparition et six après disparition. Un arrêt confirmé précède le premier retour postérieur au changement. Si le chronomètre commence à la première observation postérieure effectivement utilisée, six confirmations sur douze surviennent en quatre heures dans chaque sens. Deux sites par sens ne disposent pas des quatre heures complètes de suivi à partir de ce retour. Ils restent au dénominateur. Une confirmation mesure deux états consécutifs et peut être suivie d’une nouvelle erreur.

Ces indicateurs concernent l’intensité unique. Le mélange continue à pondérer les hypothèses. Il ne prend pas une décision binaire d’arrêt.

## Analyses complémentaires après examen des résultats

### Distinguer la date du changement et le premier signal observable

À chaque séquence avec rupture, nous associons sa jumelle sans rupture, avec les mêmes tirages et le même état initial. Tant que les observations reçues sont identiques, les deux filtres doivent donner les mêmes poids. Cette égalité est vérifiée. Seul l’évaluateur peut connaître la première divergence avec cette jumelle.

| Délai médian depuis la rupture | Apparition | Disparition |
|---|---:|---:|
| Première demi-heure dont le résultat diffère de la jumelle | 1 h 45 | 1 h 15 |
| Première utilisation de cette différence avec retards | 2 h 45 | 2 h 15 |

Avec retards, seuls huit sites à l’apparition et neuf à la disparition disposent de deux décisions possibles après réception de la première différence, en comptant celle qui la reçoit, avant la limite de quatre heures. Même une différence observée ne suffit pas nécessairement à identifier la rupture. Une confirmation d’arrêt précède toute différence exploitable.

Avec le mélange du graphe, l’écart de regret entre transmission retardée et immédiate à H8 est de −0,06, de −1,40 à +1,18. Avec le choix ponctuel il est de +1,54, de +0,43 à +2,82. L’information plus rapide modifie donc surtout les résultats de la variante ponctuelle dans ce panel.

### Rejouer les désaccords sur 128 nouveaux futurs

Le meilleur plan empirique change dans 31,9 % des comparaisons principales lorsque les 32 tirages de contrôle sont séparés en deux moitiés. Pour tester la sensibilité à cet aléa, nous avons conservé les classements initiaux et tiré 128 nouveaux futurs appariés. Parmi huit méthodes comparées, 48 des 144 situations ont au moins deux premiers choix distincts. Nous avons simulé seulement ces choix, soit 14 080 trajectoires supplémentaires. Si les plans sont identiques, leur différence de regret est exactement nulle. Les 144 situations restent dans la moyenne.

| Mélange du graphe en cours de garde face à… | Écart de regret à H8 | Intervalle descriptif à 95 % |
|---|---:|---:|
| Filtre historique | −4,56 | −10,03 à −0,32 |
| Réglage figé | −5,00 | −11,30 à −0,14 |
| Mélange linéaire en cours de garde | +5,14 | +1,31 à +9,98 |
| Simulateur physique | +4,62 | −4,16 à +12,73 |

Ce contrôle renforce l’intérêt du mélange linéaire à H8. Il reste conditionné aux choix initialement calculés sur 32 tirages de prévision et aux mêmes douze établissements. Il ne remplace pas le critère principal et ne fournit pas de nouveaux regrets absolus, puisque le meilleur plan commun s’élimine dans la différence.

## Vérifications et décision

- Les 288 comparaisons couvrent 2 172 couples plan et situation. Les 69 504 trajectoires de contrôle respectent les bilans physiques. Les 2 172 trajectoires vérifiées séparément avec le générateur scalaire concordent exactement.
- Les 2 304 bilans par unité de la dernière garde permettent de retrouver les admissions et sorties. Le contrôle temporel reconstruit les 3 264 distributions des deux filtres en demi-heures sans le journal. L’écart absolu maximal est inférieur à 2 × 10⁻¹⁵.
- Une seconde lecture indépendante sur un site retrouve les intensités et vérifie le mélange par réplication pondérée des tirages à H4 et H8. Ces contrôles techniques restent internes.
- La suite hybride passe 636 tests avec un avertissement de dépréciation de Starlette. Ruff et le typage strict passent sur les 158 fichiers contrôlés. Les réponses historiques restent identiques sur 408 plans.
- Une copie propre des sources reproduit à l’octet près le site 12102. Les vues mobile et ordinateur ont été vérifiées hors ligne à 390 et 1 240 pixels de largeur.

**Quatre repères sur sept sont atteints.** Le bénéfice face au filtre historique, la limite locale en moyenne et les deux états stables passent. Le bénéfice face au réglage figé reste incertain dans la comparaison principale, et les deux sens de rupture manquent le délai cible. Les intervalles sont descriptifs sur douze sites, sans ajustement pour comparaisons multiples. Cette cohorte appartient désormais au développement.

Le code reste expérimental. Aucun point d’entrée du cockpit, poids servi ou mécanisme de recommandation en production n’a changé. Aucun accès au jeu réservé, à des dossiers patients ou à des poids privés. Aucun nouvel entraînement neuronal. Aucune validation hospitalière réelle. G1 reste à figer et G2 reste NO-GO.

## MAIN-H4-13 proposé · Choisir le modèle et calibrer le risque par horizon

Conserver le mélange et le journal en demi-heures pour la recherche. À H4, prendre le simulateur physique comme référence à battre. À H8, ajouter le mélange linéaire comme référence forte. Garder le graphe comme candidat.

Sur de nouveaux sites, comparer ces choix fixes à une pondération apprise uniquement sur les observations passées. Mesurer le bénéfice supplémentaire d’une pondération par site et par horizon. Séparer l’apprentissage des poids, la calibration des intervalles et l’évaluation. Éprouver la méthode sur des ruptures progressives, des transferts internes et des données incomplètes. Préserver les engagements individuels et les ressources en cours dans un rejeu continu avant de mesurer les effets cumulés d’une politique.

Une politique de classement utilisable devra aussi fixer avec les établissements les pertes locales tolérables et les circonstances qui exigent une revue humaine. La calibration des intervalles et la capacité à s’abstenir devront être évaluées séparément du regret moyen.

## Exemple reproductible de changement de priorité

Le site fictif 12102 illustre une décision qui change. Cet exemple a été choisi après observation des classements. Dans la séquence où la propagation disparaît, à 14 h UTC, le filtre dispose de onze demi-heures de la garde et des six gardes initiales. Il attribue 41,87 % de poids au simulateur et 58,13 % aux corrections. Juste sous le seuil de 60 %, la méthode ponctuelle revient entièrement au simulateur.

| Effet prévu avec le mélange face au maintien, en patients·minutes | U0 | U1 | U2 | Total |
|---|---:|---:|---:|---:|
| Priorité de transport pour U0 | −126,7 | +33,3 | +77,6 | −15,8 |
| Priorité de bionettoyage pour U0 | −189,0 | +80,2 | +27,5 | −81,3 |

La méthode ponctuelle classe le transport en tête. Le mélange classe le bionettoyage en tête. Le second choix déplace davantage d’attente vers U1. Les deux plans déclenchent une alerte. Si l’on écarte les plans signalés, les deux méthodes conservent le maintien. Le fichier `example/continuous.json` donne un classement à chaque demi-heure pour cette garde. Seuls les six instants du protocole ont des contrôles indépendants.

## Reproduction hors ligne

L’archive contient une vue autonome, les poids synthétiques de MAIN-H4-10, les futurs de contrôle, les résultats par site et un exemple de rejeu. Pointer `run` vers son répertoire décompressé. Les commandes suivantes partent de la racine du dépôt muni du correctif. Versions de référence sur CPU avec Python 3.11.18, PyTorch 2.15.0, NumPy 2.4.6, SciPy 1.17.1 et Pydantic 2.14.4.

### Rejouer la décision de 14 h UTC

Les fichiers de 0 à 5 correspondent aux gardes initiales. Le septième porte seulement les lignes de la garde en cours reçues à la date de décision. Le même journal accepte aussi une seule ligne par appel. Pour refaire une prévision, fournir un instantané H8 synchronisé et daté de la nouvelle décision. Le programme filtre l’historique disponible à cet instant. L’option `--horizon H4` restitue le préfixe de quatre heures. Les options `--cadence shift` et `--model linear` permettent de rejouer deux témoins.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
out=$(mktemp -d)
for i in 0 1 2 3 4 5 6; do
  python -m scripts.replay_intrashift --models "$run/models" --ledger "$out/site.db" \
    --request "$run/example/shift-$i.json" --observe "$run/example/observed-$i.json"
done
python -m scripts.replay_intrashift --models "$run/models" --ledger "$out/site.db" \
  --request "$run/example/decision.json" > "$out/mix.json"
python -m scripts.replay_intrashift --models "$run/models" --ledger "$out/site.db" \
  --request "$run/example/decision.json" --point > "$out/point.json"
cmp "$out/mix.json" "$run/example/expected-mix.json"
cmp "$out/point.json" "$run/example/expected-point.json"
```

Le champ `adaptation` décrit les observations et le choix ponctuel. Le vecteur `weights` donne les poids réellement utilisés. Le champ `mean` contient les trajectoires moyennes par plan, pas, unité et canal. Les risques, les quantiles, les composantes de variance et les alertes sont calculés à partir des trajectoires appariées. Les moyennes peuvent contenir des fractions de patient. Les trajectoires physiques individuelles conservent les stocks entiers.

### Refaire les expériences

Les commandes suivantes réutilisent les variables précédentes. Les fichiers de sortie doivent être neufs. Pour une vérification rapide, utiliser directement `"$run/results"` à la place de `"$out/results"` dans les commandes de synthèse et de visualisation.

```sh
python -m scripts.evaluate_intrashift --data "$run/data" --models "$run/models" \
  --output "$out/results"
python -m scripts.summarize_intrashift --results "$out/results" --output "$out/summary.json"
python -m scripts.report_intrashift --results "$out/results" --summary "$out/summary.json" \
  --output "$out/viewer.html"
python -m scripts.check_intrashift --data "$run/data" --models "$run/models" \
  --results "$out/results" --output "$out/audit.json"
python -m scripts.sensitivity_intrashift --results "$out/results" --output "$out/sensitivity"
python -m scripts.demo_intrashift --models "$run/models" --results "$out/results" \
  --output "$out/example"
cmp "$out/summary.json" "$run/summary.json"
cmp "$out/viewer.html" "$run/viewer.html"
```

Pour reconstruire les futurs de contrôle, lancer `python -m scripts.intrashift_data --output "$out/data"` et utiliser ce chemin lors de l’évaluation et du contrôle. Les empreintes dépendent des fichiers et de leur sérialisation. Les résultats de MAIN-H4-11 gardent leur propre manifeste. La prise en charge des observations partielles modifie l’empreinte du code partagé. Pour retrouver exactement les empreintes historiques, utiliser le commit de l’étape correspondante.

### Contrôle des lits au raccord des observations

Le journal `intrashift-prefix-v2` vérifie par unité que les lits à nettoyer ne dépassent jamais le stock précédent augmenté des sorties. Il faut réimporter les observations historiques dans cette version avant de réutiliser les estimations. Les anciens scores restent isolés. Si une observation en attente empêche de compléter une séquence, `append_many(..., correct_pending=True)` autorise sa correction avec une réception strictement ultérieure. Le journal garde la version antérieure et refuse de modifier une observation déjà utilisée.
