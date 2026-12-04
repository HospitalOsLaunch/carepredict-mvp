# MAIN-H4-11 · Adaptation continue aux changements de fonctionnement

**Décision du 4 décembre 2026 · Conserver le réglage figé de MAIN-H4-10 comme référence de recherche. G2 NO-GO.**

Avec des retours tardifs, le filtre se réactive en quatre décisions dans **3 transitions sur 24**. Son regret cumulé à H8 atteint **382,46 patients·minutes** contre **374,30** pour le réglage figé, soit **+2,2 %**. L’intervalle apparié reste compatible avec un gain ou une perte. Les trois critères manqués sont la réduction du regret, la rapidité de réactivation et le maintien de la correction lorsque la propagation reste présente.

Le prototype fonctionne hors ligne. Il ajuste, par établissement, la force de la [correction des admissions](LATENT_ADMISSION_RESIDUAL.md) et présente les compromis entre unités. Les poids neuronaux restent fixes. Le cockpit, son API et le modèle servi restent inchangés. Tous les résultats ci-dessous sont synthétiques.

## Protocole de développement du 4 décembre 2026

Nous voulons savoir si une correction locale peut s’éteindre quand la transmission de surcharge entre unités disparaît et se réactiver lorsqu’elle revient. Le modèle ignore les dates de rupture et la famille de chaque garde. Le socle, les réseaux et le simulateur physique de MAIN-H4-10 restent gelés. Seule l’intensité de la correction évolue.

Avant l’examen des résultats, nous retenons comme comparaison principale le regret cumulé à H8 du filtre adaptatif face à la correction figée, sur les deux séquences avec rupture et avec retards de transmission. L’unité statistique est l’établissement. Chaque site pèse autant et ses deux séquences sont appariées. La comparaison au simulateur seul, aux fenêtres glissantes de deux et six observations et au modèle linéaire sert à identifier ce qui apporte un gain.

Repères exploratoires proposés, sans valeur d’autorisation clinique ou expérimentale

- Réduire le regret cumulé moyen d’au moins 10 % face au réglage figé sur les séquences avec rupture.
- Après chaque bascule, atteindre le bon état, actif ou inactif, pendant deux décisions consécutives dans les quatre premières décisions, sur au moins 75 % des transitions de chaque sens.
- Dans les régimes stables, rester dans le bon état pendant au moins 90 % des décisions de chaque famille.
- Limiter à cinq patients·minutes l’augmentation moyenne de la variation d’attente la moins favorable par garde face au réglage figé.
- Vérifier la séparation des sites, l’ordre temporel, le retour exact au simulateur quand la correction vaut zéro et la conservation physique.

Ces critères sont examinés ensemble. Le bon état désigne ici le mécanisme artificiellement imposé. Il ne garantit pas qu’une correction améliore chaque garde. G1 reste à figer et G2 reste NO-GO.

## Ce qui est appris et ce qui reste imposé

Le simulateur conserve les files, les contraintes de lits, le personnel, les engagements, les transports et le bionettoyage. Le correcteur modifie la probabilité d’admettre une personne quand une admission est physiquement possible. Les prévisions individuelles de sortie et les allocations de ressources restent celles du plan rejoué.

Pour chaque garde, le moteur reconstruit les possibilités d’admission et les admissions réalisées à chaque pas de 30 minutes. Il score le seul plan exécuté. Le journal SQLite conserve les rapports de vraisemblance logarithmiques binomiaux par rapport au simulateur, pour le graphe et le modèle linéaire. Il enregistre aussi le site, l’empreinte du modèle, les dates de début, fin, publication et réception, le nombre de possibilités et une empreinte de la source. Il ne conserve pas la trajectoire brute.

Le filtre répartit son poids entre sept intensités, de 0 à 3 par pas de 0,5. Au départ, 65 % du poids va au simulateur et 35 % se répartissent également entre les six corrections. Entre deux fins de garde espacées de Δ jours, le filtre conserve une fraction 0,82^Δ de sa distribution et redonne le reste à la distribution initiale. Après chaque actualisation par la vraisemblance, il applique aussi ce vieillissement jusqu’à la décision. Sous 60 % de masse totale sur les corrections, le simulateur reprend exactement la main. Au-dessus ou au seuil, le moteur utilise la médiane conditionnelle des intensités positives. Ce poids dépend des hypothèses du filtre. Sa calibration comme probabilité de rupture reste inconnue.

À chaque décision, seules les observations déjà reçues sont rejouées dans l’ordre des gardes. Une livraison tardive conserve l’âge de l’événement. Le journal ignore une répétition identique, rejette les conflits et les chevauchements par site et version. L’adaptation est valable pour la date et le site considérés. Les propositions datées sont réalignées sur la décision et une action expirée est refusée. Les offres individuelles de départ comme action exécutée restent hors de ce contrat.

Les horodatages sont fournis par le banc synthétique. Une utilisation en service nécessiterait notamment une horloge de réception fiable, une politique de rectification des résultats et une isolation des accès. La séparation par clé dans ce journal de recherche ne fournit pas à elle seule ces garanties.

## Expérience appariée

Douze nouveaux sites fictifs, numérotés de 11100 à 11111, ont chacun trois unités. Leur topologie reste fixe. Les situations initiales et les séjours changent chaque jour. Les décisions ont lieu à 8 h UTC du 2 novembre au 1er décembre 2026, six gardes initiales incluses.

Deux générateurs partagent les mêmes conditions initiales et les mêmes aléas. Dans le témoin, les ressources physiques restent partagées. Dans l’autre, la pression des unités voisines modifie aussi les admissions futures, avec un pas de retard et une mémoire décroissante. Cette dépendance supplémentaire définit l’état « actif ». Le modèle ignore l’état et la date des ruptures.

- Deux séquences alternent les états sur trois blocs de huit décisions. L’une commence sans propagation supplémentaire, l’autre avec. Deux autres séquences gardent un état constant. Les six gardes initiales suivent le premier état.
- Une horloge rend les observations accessibles dès la fin de garde. L’autre ajoute un délai de publication de 0 à 96 heures, un délai de réception de 0, 3 ou 18 heures et une interruption de cinq jours décalée selon le site. Les six premières gardes sont disponibles à l’initialisation.
- Une trajectoire de maintien par garde sert à l’adaptation. Les prévisions de tous les bras sont fixées avant lecture des 32 tirages de contrôle indépendants, appariés entre plans. Les mêmes situations sont réutilisées entre séquences et horloges. Les 2 304 décisions, chacune évaluée à H4 et H8, ne sont donc pas indépendantes.
- Les plans comprennent le maintien, trois priorités de transport, trois priorités de bionettoyage et, si possible, une réaffectation infirmière. Les décisions restent des comparaisons théoriques. Leur exécution ne modifie pas le lendemain et n’alimente pas le journal dans cette expérience.
- Le réglage figé choisit une intensité sur les six premières observations. Les deux fenêtres glissantes refont ce choix sur les deux ou six dernières gardes disponibles, avec la même pénalité de deux unités de log-vraisemblance pour une correction active. Le modèle linéaire utilise le même filtre temporel que le graphe.

L’attente est l’intégrale trapézoïdale de la file sur H4 ou H8, en patients·minutes. Le classement principal minimise l’attente totale prévue. Son regret mesure l’écart, dans les contrôles, entre le plan classé premier et le meilleur plan moyen du même menu. Le regret est additionné sur 24 gardes. La comparaison utilise la moyenne des deux séquences par site et un bootstrap apparié de 10 000 rééchantillonnages des 12 sites, graine 511. Les intervalles sont descriptifs, sans correction pour comparaisons multiples.

## Résultats sur les séquences avec rupture

Chaque colonne donne le regret cumulé moyen. Une valeur basse est préférable.

| Méthode | H8 avec retards | H8 dès la fin de garde | H4 avec retards | H4 dès la fin de garde |
|---|---:|---:|---:|---:|
| Simulateur seul | 441,13 | 441,13 | 165,78 | 165,78 |
| Graphe figé après six gardes | 374,30 | 374,30 | 130,41 | 130,41 |
| Six dernières gardes | 440,25 | 370,45 | 146,72 | 135,94 |
| Deux dernières gardes | 415,10 | 382,70 | 155,88 | 142,27 |
| Linéaire adaptatif | 386,99 | 388,32 | 144,82 | 151,54 |
| Graphe adaptatif | **382,46** | **351,21** | **139,26** | **138,83** |

Avec retards à H8, le graphe adaptatif améliore sept sites et en dégrade cinq par rapport au réglage figé. L’écart moyen est de **+8,16** avec un intervalle à 95 % de **−31,09 à +48,07**. L’écart au linéaire adaptatif est de −4,53, de −22,23 à +13,30. L’erreur absolue moyenne sur l’effet des actions par unité passe de 23,24 à 23,01 face au réglage figé. Son écart de −0,22 a un intervalle de −1,06 à +0,57.

Avec réception immédiate à H8, l’écart au réglage figé passe à **−23,09**, de −93,32 à +40,59. Le gain ponctuel de 6,2 % reste sous l’objectif de 10 %. À H4 le réglage figé conserve le plus faible regret moyen dans les deux conditions.

Le meilleur plan de contrôle change dans 37,5 % des décisions quand on compare les deux moitiés de 16 tirages. Le minimum empirique est optimiste. Si l’on choisit la référence sur une moitié et l’évalue sur l’autre, en inversant ensuite les rôles, l’écart cumulé à cette référence passe à 138,71 pour le filtre et 130,55 pour le réglage figé à H8 avec retards. La différence entre méthodes reste identique puisqu’elles partagent la même référence.

### Le filtre s’arrête plus facilement qu’il ne redémarre

| Mesure du graphe adaptatif | Avec retards | Dès la fin de garde | Repère principal |
|---|---:|---:|---:|
| Activation confirmée en quatre décisions | 3/24 | 15/24 | ≥ 18/24 |
| Arrêt confirmé en quatre décisions | 19/24 | 23/24 | ≥ 18/24 |
| État correct si la propagation reste absente | 288/288 | 288/288 | ≥ 90 % |
| État correct si la propagation reste présente | 183/288 | 232/288 | ≥ 90 % |
| Activation confirmée en quatre décisions à compter du premier retour | 13/24 | 18/24 | Diagnostic |
| Arrêt confirmé en quatre décisions à compter du premier retour | 24/24 | 24/24 | Diagnostic |

L’indicateur principal compte deux décisions correctes consécutives, y compris quand le filtre était déjà dans cet état avant la rupture. Avec retards, neuf arrêts sur 24 commencent avec une correction déjà inactive. Parmi les 15 transitions où elle était active juste avant, 12 arrêts sont confirmés à temps. Sept confirmations d’arrêt précèdent même la réception du premier retour postérieur à la rupture. Le score brut surestime donc la détection effective.

Avec retards, dans chaque sens, seules 12 transitions sur 24 disposent d’un retour postérieur à la rupture à la troisième décision. Trois n’en ont toujours aucun à la quatrième. Le second chronomètre part de la première décision qui dispose d’un tel retour. Il conserve les 24 transitions au dénominateur, même quand le bloc se termine avant quatre décisions complètes, ce qui arrive une fois dans chaque sens. Sur huit gardes après apparition, seules 18 activations sont confirmées et cinq séquences finissent dans le mauvais état.

### Décomposition après examen des résultats

Dans le régime constamment actif avec retards, le filtre reste à zéro pour 105 décisions sur 288. Dans 31 cas, le vieillissement entre la dernière fin de garde disponible et la décision suffit à faire repasser le poids sous le seuil. Dans 74 cas, ce poids est déjà insuffisant après traitement de la dernière garde. Cette seconde catégorie peut elle aussi refléter des retards antérieurs. Même avec réception immédiate, 56 décisions restent à zéro.

Sur les 576 décisions des séquences avec rupture et retards, l’adaptation change le premier plan 89 fois par rapport au réglage figé. Elle améliore 43 décisions, en dégrade 45 et laisse une égalité. Pendant les phases sans propagation, elle réduit le regret cumulé de 21,11 patients·minutes par séquence. Pendant les phases avec propagation, elle en ajoute 29,28. Cette décomposition décrit le résultat observé. Aucun paramètre n’a été réajusté après lecture des scores.

### Quel coût pour les autres unités ?

Trois façons de classer les mêmes plans du graphe adaptatif à H8 avec retards illustrent le compromis. Le contrôle emploie toujours le même meilleur plan global pour le regret.

| Classement | Regret cumulé | Variation moyenne de l’unité la plus pénalisée par garde | Alerte dans les contrôles |
|---|---:|---:|---:|
| Attente totale minimale | 382,46 | +104,29 | 97,9 % |
| Attente totale et pénalité locale | 1 022,71 | +35,81 | 71,0 % |
| Exclusion des plans signalés en prévision | 3 139,67 | +0,62 | 7,1 % |

La pénalité exploratoire ajoute au total la plus grande augmentation positive d’attente prévue dans une unité, avec un poids de un. L’exclusion conserve le maintien dans 88,9 % des décisions. Les seuils synthétiques sont stricts. Une seule hausse dans un tirage d’une unité suffit à déclencher une alerte. Ces taux ne mesurent aucune fréquence clinique.

Le classement global réduit l’attente totale moyenne de 115,66 patients·minutes par garde face au maintien. La hausse locale la plus défavorable atteint néanmoins 562,03 sur une garde. Comparée au réglage figé, la dégradation locale moyenne est de +0,51, de −4,04 à +4,52. Elle respecte le repère moyen de cinq, qui ne protège aucune unité individuellement.

Le rejeu présente aussi les plans de Pareto. Un plan y figure si aucun autre ne réduit l’attente totale ou la perte locale maximale sans détériorer l’autre critère. Le maintien reste accessible et les alertes sont conservées. Le moteur ne recommande ni n’exécute une intervention.

## Décision scientifique et suite proposée

**Trois des six repères numériques sont atteints. G1 reste à figer et G2 reste NO-GO.** Les 12 sites sont désormais des données de développement. L’expérience impose des ruptures franches, des retards programmés, des observations complètes de maintien et un mécanisme voisin de celui étudié à l’étape précédente. Elle ne démontre ni l’identification causale en établissement, ni la robustesse à des observations partielles ou à une politique qui modifie les gardes suivantes. Aucun accès au jeu réservé ou à des données patient, aucun nouvel entraînement neuronal et aucun déploiement.

**MAIN-H4-12 proposé · Apprendre pendant la garde et décider sous incertitude.** Sur de nouveaux sites synthétiques, comparer séparément l’effet de deux changements.

1. Actualiser à partir de tranches de 30 minutes effectivement reçues, en comptant chaque possibilité d’admission une seule fois. Conserver des retards variables, des interruptions et des retours hors ordre. Mesurer les délais depuis la rupture et depuis le premier signal exploitable.
2. Comparer le choix d’une intensité unique au mélange de trajectoires pondérées par les sept intensités possibles. Conserver le simulateur parmi les possibilités. Examiner les pertes locales et la stabilité du classement quand les meilleurs plans sont proches.

Croiser ces deux facteurs à poids gelés et garder le réglage figé, le filtre actuel et le linéaire comme témoins. Fixer les seuils locaux avec les établissements avant toute qualification. Les nouveaux résultats devront être distingués des analyses exploratoires menées ici.

## Vérifications et reproduction

Les 141 968 trajectoires du corpus respectent la conservation des stocks. Les 4 414 trajectoires contrôlées avec le générateur scalaire correspondent exactement au calcul vectorisé. Le premier pas est commun aux deux mécanismes. Les arrivées restent appariées entre plans. Le moteur rapide est comparé au rejeu complet à H4 et H8, pour chaque site, sur une première occurrence de chaque architecture active et du simulateur.

Le contrôle temporel reconstruit les distributions par multiplication de matrices jour après jour, sans lire le journal. Il réutilise les mêmes scores factuels et le calendrier de réception spécifié. Il compare les 2 304 distributions de chaque filtre à une tolérance absolue de 10⁻¹², ainsi que les intensités choisies, les nouveaux retours et le nombre d’observations. Ce contrôle porte sur le calcul temporel. Il ne constitue pas une validation scientifique externe.

La suite hybride passe ses 615 tests, avec un avertissement de dépréciation de la dépendance Starlette. Le comportement du parcours historique est identique sur 408 plans. La vue hors ligne a été vérifiée à 390 et 1 240 pixels de largeur. Aucun temps de réponse en production n’a été mesuré.

### Examiner une garde

L’archive contient la vue autonome `viewer.html`, les résultats par site, les poids synthétiques de MAIN-H4-10, le corpus et un exemple de journal à reconstruire. Ouvrir la vue directement dans un navigateur. Le site 11100 à la dixième décision montre une priorité de bionettoyage pour U1. L’effet prévu pour U0 est de +61,41 patients·minutes et l’effet moyen de contrôle de −16,41. Cet écart illustre l’incertitude des effets locaux.

Pour exécuter les commandes, placer `run` sur le chemin absolu du répertoire décompressé et se placer à la racine du dépôt muni du correctif. Versions utilisées sur CPU avec Python 3.11.18, PyTorch 2.15.0, NumPy 2.4.6, SciPy 1.17.1 et Pydantic 2.14.4.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
out=$(mktemp -d)
python -m scripts.replay_site_adaptation --models "$run/models" \
  --ledger "$out/site.db" --request "$run/example/past.json" \
  --observe "$run/example/observation.json"
python -m scripts.replay_site_adaptation --models "$run/models" \
  --ledger "$out/site.db" --request "$run/example/next.json" > "$out/decision.json"
cmp "$out/decision.json" "$run/example/expected.json"
```

Une observation fournit l’identifiant du plan exécuté, sa trajectoire, sa date de publication et sa date de réception. Les dates doivent préciser le fuseau. La trajectoire est ordonnée par pas, unité puis canal. Les huit canaux sont la file, l’occupation, la charge infirmière en attente, les arrivées, les admissions, les sorties, les lits bloqués et les lits disponibles. L’exemple n’apporte pas assez d’éléments pour activer la correction. La réponse contient la justification dans `site_adaptation` et les compromis dans `unit_tradeoffs`.

### Refaire la comparaison

Les commandes suivantes réutilisent les mêmes variables. Pour recalculer uniquement la synthèse ou la vue, utiliser directement `"$run/results"` comme entrée des deux dernières commandes Python. Les fichiers de sortie doivent être neufs.

```sh
python -m scripts.evaluate_latent_regime --data "$run/data" \
  --models "$run/models" --output "$out/results"
python -m scripts.check_regime_replay --data "$run/data" \
  --models "$run/models" --results "$out/results"
python -m scripts.summarize_regime --results "$out/results" --output "$out/summary.json"
python -m scripts.report_regime --results "$out/results" --output "$out/viewer.html"
cmp "$out/summary.json" "$run/summary.json"
cmp "$out/viewer.html" "$run/viewer.html"
```

Pour reconstruire le corpus, lancer `python -m scripts.latent_regime_data --output "$out/data"` et utiliser ce nouveau chemin avec les commandes d’évaluation et de contrôle. Le manifeste enregistre les empreintes des sources, des poids et des fichiers de données. Une modification d’environnement ou de sérialisation peut modifier les empreintes. Conserver alors un répertoire de résultats distinct. La reconstruction des poids est décrite dans le protocole de MAIN-H4-10.
