# MAIN-H4-14 · Détecter une rupture et rechercher des plans combinés

**Décision du 4 décembre 2026 · Recherche hors ligne · G2 NO-GO.** Le moteur sait suspendre une comparaison lorsque les observations deviennent anciennes ou atypiques. Il peut chercher quel renfort compenserait une tension créée par une priorité. Le détecteur manque encore la majorité des prévisions fragiles. Les combinaisons n’augmentent pas le nombre de situations admissibles dans le test principal. Aucune activation dans le cockpit.

[Détection](#quand-suspendre-une-prévision) · [Combinaisons](#que-gagne-t-on-à-combiner-les-actions) · [Cas détaillé](#une-même-décision-deux-futurs-possibles) · [Protocole](#protocole-fixé-avant-examen-des-résultats) · [Reproduction](#reproduire)

## Résultats en bref

Le test principal comprend 24 sites de calibration et 24 autres sites de développement évalués dans quatre conditions. Une analyse complémentaire de détection porte sur 48 nouveaux sites. L’ensemble totalise 96 sites synthétiques distincts, dont seulement 24 pour l’évaluation comparative des plans.

Les 62 976 trajectoires de calibration, 124 928 trajectoires du test et 249 856 trajectoires de sensibilité représentent **437 760 futurs de contrôle**. Ces nombres excluent les doubles comptes liés aux remontées retardées et aux deux horizons. Les conclusions statistiques reposent sur les établissements. Les tirages supplémentaires réduisent seulement une partie du bruit de simulation.

## Quand suspendre une prévision ?

### Le détecteur principal reconnaît le retard, mais manque la rupture

À 12 h 30, il signale l’ancienneté des données dans les 24 sites soumis à l’interruption prévue. À 15 h 30, 21 restent concernés. Cette épreuve vérifie le traitement d’un retard construit. Le détecteur de rupture statistique, lui, signale un seul site sur 24 après inversion. Il signale exactement le même site en régime stable, aux mêmes instants. Le faible taux de fausses alertes ne suffit donc pas à le qualifier.

Le critère le plus utile pour l’utilisateur est la capacité à repérer les prévisions fragiles. Sur 96 comparaisons par horizon avec remontées ordinaires après 10 h, la politique initiale en suspend quatre. À H4, trois de ces quatre sont effectivement fragiles selon le critère prévu, mais 31 autres lui échappent. À H8, deux sont fragiles et 30 autres lui échappent. Un contrôle fondé sur la seule ancienneté n’en aurait suspendu aucune dans ces conditions.

### Un second détecteur améliore la détection d’une inversion

Après ce constat, nous avons construit un test spécialisé. Il évalue si les admissions récentes sont mieux expliquées lorsque l’on inverse le sens de la correction apprise. Les deux experts fournissent les vraisemblances sous chaque signe. Le moteur examine tous les suffixes du préfixe utilisable et retient le plus fort avantage du signe opposé. Il ignore l’instant et l’amplitude du changement réel. Le seuil de 1,6362 est appris sur les sites de calibration stables. Les décisions du test initial sont restées figées.

| Signal de rupture observé au moins une fois après 10 h | Ruptures repérées, 24 sites initiaux | Ruptures repérées, 48 nouveaux sites | Fausses alertes, 48 nouveaux sites stables |
|---|---:|---:|---:|
| Détecteur principal | 1 | 5 | 1 |
| Inversion de signe seule | 13 | **26** | 1 |
| Au moins un des deux signaux | 13 | **26** | 2 |
| Témoin connaissant la loi du générateur, l’instant et l’amplitude | 20 | 34 | 2 |

Sur les 48 nouveaux sites, le détecteur spécialisé retrouve 54,2 % des ruptures. Ce résultat reste inférieur au repère de 60 %. Le témoin privilégié utilise des informations indisponibles en pratique. Il illustre la difficulté du problème sans constituer une borne universelle. À 12 h 30, sept des 48 sites ont exactement le même préfixe détaillé utilisable dans les deux mondes. À 15 h 30, c’est encore le cas de trois sites.

La variante de rejeu facultative ajoute ce signal aux motifs de suspension existants. Elle ne peut lever aucune suspension d’origine. Le tableau suivant mesure son effet **exploratoire** sur la fiabilité dans le panel initial. Les 48 sites supplémentaires n’ont servi qu’à évaluer la détection de rupture.

| Mesure sur le panel initial | H4 | H8 |
|---|---:|---:|
| Prévisions fragiles repérées par la règle initiale | 3/34 · 8,8 % | 2/32 · 6,3 % |
| Prévisions fragiles repérées avec le signal supplémentaire | 11/34 · 32,4 % | 7/32 · 21,9 % |
| Spécificité initiale | 98,4 % | 96,9 % |
| Spécificité avec le signal supplémentaire | 83,9 % | 78,1 % |
| Sensibilité avec ce signal sur les 64 nouveaux futurs | 33,3 % | 26,9 % |

Le gain de sensibilité coûte des suspensions injustifiées. Même avec le signal supplémentaire, la sensibilité reste sous 50 %. Une absence d’alerte ne garantit donc pas que les probabilités soient fiables. Une inversion n’est qu’une forme de changement.

## Que gagne-t-on à combiner les actions ?

Le moteur simule jusqu’à 32 options, maintien compris. Sur les 72 situations stables, il ajoute 1 398 combinaisons au menu simple. Parmi elles, 324 à H4 et 14 à H8 reproduisent exactement les attentes simulées d’une option simple sur les composantes de poids positif. Les contrôles conservent leurs propres trajectoires pour ces options.

| Mesure en régime stable, avant suspension | H4 | H8 |
|---|---:|---:|
| Propositions avec le menu simple | 3/72 | 4/72 |
| Propositions avec le menu étendu | 3/72 | 4/72 |
| Combinaisons parmi ces propositions principales | 0 | 1 |
| Gain moyen du menu simple, patients·minutes par décision | 4,21 | 7,15 |
| Gain moyen du menu étendu | 4,21 | 7,27 |
| Gain supplémentaire et intervalle descriptif à 95 % | 0 [0 à 0] | +0,12 [0 à +0,35] |
| Succès conjoint sur les propositions du menu étendu | 79,2 % | 67,2 % |
| Forte perte locale sur ces propositions | 4,2 % | 16,4 % |
| Propositions restantes après suspension initiale | 2/72 | 3/72 |

Toutes les propositions principales retenues portent au moins une alerte locale d’origine. Les moyennes de succès et de perte satisfont les seuils en régime stable sur un très petit nombre de propositions. Le taux de revue et le supplément de gain échouent aux deux horizons. Les 64 nouveaux futurs confirment les mêmes verdicts. Le gain supplémentaire reste nul à H4 et atteint +0,15 à H8, avec une borne inférieure nulle.

**Sous rupture**, la fréquence de forte perte locale à H8 atteint 37,5 % sur les propositions qui subsistent après suspension initiale. Elle reste à 35,9 % avec les nouveaux tirages. Le dépassement du plafond de 20 % est un motif supplémentaire de prudence.

**Calibration commune.** Appliquer à tous les plans la calibration des options simples change deux choix sur 72 par horizon. À H4, ce témoin transmet quatre cas, dont deux combinaisons, et atteint un gain moyen de 6,09. À H8, il transmet quatre cas et atteint 6,99. Le faible effectif empêche de sélectionner une méthode de calibration sur cette base.

**Potentiel du menu.** Si l’on pouvait connaître les coûts moyens des contrôles avant la décision et ignorer les seuils, élargir le menu réduirait encore l’attente de 10,32 patients·minutes à H4 et de 38,04 à H8. Ces écarts dépendent du bruit de sélection du meilleur plan témoin. Ils ne sont pas des gains obtenus par HospitalOS.

**Recherche explicite de compensation.** Le moteur identifie au moins une combinaison susceptible de réduire le surcroît maximal d’attente locale tout en conservant un gain total dans 41 situations à H4 et 59 à H8. Après application des seuils, une seule alternative ciblée subsiste à H4 et aucune à H8. Cette recherche est distincte du classement principal.

## Une même décision, deux futurs possibles

Au site synthétique 14212 à 10 h, le premier plan simple donne la priorité au bionettoyage de U2. L’alternative ajoute un renfort d’un équivalent temps plein de U2 vers U1 pendant trois heures. Le moteur prévoit que ce renfort ramènerait le surcroît maximal moyen de 25,8 à 17,3 patients·minutes. Il estime le risque de forte perte à 14,2 % pour la combinaison. Les trois unités portent une alerte d’origine. Le classement principal conserve l’action simple et le maintien reste sélectionné.

Le tableau présente les **64 nouveaux futurs de contrôle à H4**, par rapport au maintien. Les nombres négatifs indiquent une baisse d’attente. Les écarts sont en patients·minutes, arrondis séparément.

| Situation et plan | U0 | U1 | U2 | Total | Forte perte locale |
|---|---:|---:|---:|---:|---:|
| Stable, bionettoyage | −24 | +8 | −145 | −161 | 3,1 % |
| Stable, bionettoyage et renfort | −180 | −27 | −126 | **−332** | 1,6 % |
| Rupture, bionettoyage | +27 | +40 | −244 | **−177** | 20,3 % |
| Rupture, bionettoyage et renfort | +60 | +36 | −206 | −109 | 34,4 % |

L’inversion intervient juste après l’instant de décision. Les deux mondes ont donc le même historique au moment du choix. La compensation se confirme en régime stable dans les deux séries de tirages. Elle échoue après rupture dans les deux séries. Cet exemple a été sélectionné pour illustrer la seule alternative ciblée admissible. Il ne permet aucune généralisation hospitalière.

## Vérification technique

Les 705 tests exécutés passent. Un avertissement de dépréciation concerne le client de test Starlette. Ruff et le contrôle strict des types passent sur les 193 fichiers examinés. Les 408 plans historiques vérifiés conservent les mêmes résultats.

L’audit recalcule les choix et les risques sur 288 situations à deux horizons, soit 576 décisions et 15 616 comparaisons de plans à un horizon donné. Le rejeu dans une copie propre reproduit les paramètres, les décisions, les deux séries de contrôles, l’analyse complémentaire et les deux historiques d’exemple. Ces vérifications portent sur le fonctionnement du code et la reproductibilité de l’expérience synthétique.

## Décision scientifique

**Conserver le rejeu en recherche.** Le signal d’inversion mérite une évaluation indépendante de la fiabilité des probabilités. La génération de combinaisons est fonctionnelle, mais son gain décisionnel moyen reste à démontrer. Aucun changement des seuils, du modèle servi ou du cockpit. Aucune donnée patient, aucune ouverture du jeu réservé, aucun entraînement payant.

**Suite proposée.** Tester la robustesse d’un plan dès la décision, quand plusieurs régimes restent plausibles. Évaluer chaque plan sous maintien, atténuation et inversion de la relation entre unités. Afficher le risque local dans le régime le plus défavorable et mesurer le coût de l’abstention. Comparer ensuite cette stratégie à une réévaluation après la première demi-heure observable. Le cas 14212 montre pourquoi la seule détection rétrospective arrive parfois trop tard.

## Protocole fixé avant examen des résultats

Le [test précédent](LATENT_ADAPTIVE_SELECTION.md) a montré que la calibration pouvait se dégrader lorsque les relations entre unités changeaient. Même en examinant tous les plans simples, très peu de propositions satisfaisaient les deux seuils de risque. Nous testons séparément la détection, la recherche de combinaisons et leur interaction.

**Périmètre.** Développement synthétique hors ligne. Le maintien reste le seul plan sélectionné. Une proposition pour revue est une mesure de recherche. Aucune action, transmission, donnée patient, utilisation du jeu réservé ou activation dans le cockpit. G1 reste à figer et G2 reste NO-GO.

### Comparaisons appariées

Nous gardons les références de recherche précédentes, le simulateur physique à H4 et la correction linéaire locale à H8, avec les sept intensités pondérées par les observations. Le détecteur utilise aussi le correcteur de graphe. Les poids neuronaux sont gelés. L’expérience porte sur 24 nouveaux sites de calibration stable et 24 autres sites de test. Les dates du 7 et du 21 décembre 2026 sont des horloges fictives. Chaque site fournit quatre gardes antérieures et trois décisions à 10 h, 12 h 30 et 15 h 30 UTC, pour trois unités.

Chaque site de test est son propre témoin dans quatre conditions.

| Condition | Relation entre unités | Remontée des observations détaillées |
|---|---|---|
| Stable | Inchangée | Retards ordinaires |
| Rupture | Inversion après 10 h | Retards ordinaires |
| Retard | Inchangée | Interruption prolongée et pertes possibles |
| Cumul | Inversion après 10 h | Même perturbation des remontées |

À 10 h les informations sont identiques. Toute différence de décision à cet instant invalide le test. La rupture affecte déjà les futurs possibles. Elle ne peut être déduite d’un historique identique. Les mesures de détection après rupture portent sur les deux instants suivants. Les conditions de retard isolent la qualité des remontées détaillées, les stocks agrégés restant observables.

### Détection et fiabilité

À chaque demi-heure utilisable, les correcteurs linéaire et graphe fournissent un avantage de log-vraisemblance des admissions par rapport au simulateur. Pour chaque expert, le détecteur cherche un écart dans les deux directions sur les deux à huit dernières demi-heures contiguës. La référence locale utilise les sept derniers jours en excluant les huit dernières heures. Le seuil commun est le 23ᵉ des 24 maxima par site de calibration, tous instants et experts confondus. Le rang de la statistique renseigne sur son caractère inhabituel parmi ces témoins stables. Il ne donne aucune probabilité de sûreté.

Le détecteur distingue une rupture, des données âgées de plus de 90 minutes et un historique ou une exposition insuffisants. Chaque motif suspend l’affichage des probabilités et bloque la proposition. Une nouvelle réception permet une réévaluation sans effacer les engagements ni les alertes. Le rapport rétrospectif conserve les prévisions masquées pour mesurer ce que le filtre laisse passer.

Une situation est classée comme insuffisamment fiable pour l’évaluation si l’intervalle brut à 80 % de l’attente totale sous maintien couvre moins de 60 % des futurs, ou si l’erreur absolue moyenne du risque calibré de forte perte locale atteint 15 points sur les actions simples. Ce critère associe une prévision de trajectoire à une prévision de risque sur un menu commun. Il reste bruité. Les futurs de contrôle ne sont jamais des variables du détecteur.

Repères exploratoires proposés avant mesure

- Détecter la rupture à l’un des deux instants suivants dans au moins 60 % des sites avec rupture seule. Déclencher à tort dans au plus 10 % des sites stables à ces mêmes instants.
- Détecter le manque de fraîcheur à 12 h 30 dans au moins 80 % des sites avec retard seul.
- À chaque horizon, identifier au moins 50 % des situations insuffisamment fiables et laisser passer au moins 75 % des autres, sur les conditions stable et rupture seule après 10 h. Comparer aussi au simple contrôle d’ancienneté.

### Combinaisons, compensation et abstention

Le générateur énumère les paires et triplets réalisables parmi les priorités de transport, les priorités de bionettoyage et les réaffectations infirmières proposées. Il choisit au plus une action de chaque famille. Les réservations et les contraintes du moteur sont conservées. Chaque combinaison est simulée conjointement sur les mêmes tirages que ses composantes. Le menu étendu contient toujours les options simples et le maintien.

Les probabilités des plans simples et des combinaisons sont recalibrées séparément par horizon sur les mêmes 24 sites stables, avec la régression monotone de MAIN-H4-13. Les valeurs des actions simples restent identiques dans les deux menus. Pour chaque menu, le filtre examine tous les plans. Il retient pour revue le gain moyen positif le plus élevé parmi ceux dont le succès conjoint estimé atteint 65 % et le risque de forte perte locale ne dépasse pas 20 %. Une forte perte signifie plus de 60 patients·minutes d’attente supplémentaire dans au moins une unité face au maintien. Le succès exige une baisse stricte de l’attente totale sans cette perte. En cas d’égalité de gain, les actions les moins nombreuses puis l’ordre initial prévalent. Toutes les alertes d’origine restent visibles. Sans proposition admissible, le comparateur conserve le maintien.

Le test principal des plans porte sur les trois instants stables avant suspension. Nous demandons une hausse du taux de revue d’au moins cinq points, une borne inférieure strictement positive à 95 % sur le supplément de gain moyen, au moins 65 % de succès et au plus 20 % de fortes pertes parmi les propositions du menu étendu. Le calcul du gain inclut un gain nul en cas d’abstention. Nous mesurons aussi les deux menus avec suspension et dans les conditions dégradées. Une compensation est constatée si la combinaison conserve un gain global strictement positif et réduit la plus forte hausse moyenne positive parmi les unités face au premier plan simple classé par attente totale prévue, maintien inclus. Une compensation peut laisser une perte résiduelle.

Les contrôles utilisent 32 futurs appariés par plan et une seconde série de 64 nouveaux futurs avec décisions figées. Les deux horizons partagent la même trajectoire. Les écarts sont rééchantillonnés par site. Les conditions, les instants et les tirages ne constituent pas des établissements supplémentaires.

### Précision méthodologique avant le test

La revue du premier site de calibration a révélé que certaines combinaisons reproduisent exactement les attentes d’une action simple. Deux corrections de probabilité différentes auraient pu modifier artificiellement leur admissibilité. Pour toute égalité exacte des attentes par unité, tirage et intensité de poids positif, la combinaison hérite donc des probabilités de l’action simple équivalente. À gain identique, le plan le plus court reste prioritaire. Cette équivalence concerne les attentes simulées sur les tirages disponibles. Elle ne prouve pas que les actions soient interchangeables dans tous les futurs.

Un témoin complémentaire applique la même calibration, celle des actions simples, à tout le menu. Il permet de séparer l’effet de l’élargissement du menu de celui d’une calibration spécifique aux combinaisons.

Une seconde recherche explicite les possibilités de compensation. Elle conserve les combinaisons qui prévoient à la fois un gain global strictement positif face au maintien et une baisse de la plus forte hausse locale positive face à l’action simple la mieux classée. Elle trie par dommage local prévu croissant, puis par attente totale et nombre d’actions. Sa première alternative admissible respecte les mêmes seuils de risque et la même suspension. Nous mesurons combien de compensations se confirment sur les futurs témoins. Cette analyse complémentaire laisse le classement et les critères principaux inchangés.

## Fonctionnement du rejeu

Le journal local conserve l’heure de l’événement, sa disponibilité et sa réception. Un intervalle détaillé manquant empêche d’utiliser la suite de la même garde tant que le préfixe reste incomplet. Une réception tardive peut restaurer cette continuité. La fraîcheur est mesurée sur le dernier événement utilisable. La date de réception d’un ancien lot ne suffit donc pas à rétablir la confiance.

La règle de rupture compare, pour chaque expert à intensité unitaire, la vraisemblance des admissions à celle du simulateur physique. Si les observations de référence représentent $N$ possibilités d’admission et un avantage moyen $\mu$ par possibilité, le score d’une fenêtre récente contenant $n$ possibilités et un avantage cumulé $L$ vaut

$$
S=\frac{|L-n\mu|}{\sqrt{v n(1+n/N)}}.
$$

La variance empirique par possibilité $v$ a un plancher de 0,01. Le détecteur prend le maximum sur les deux experts et les fenêtres contiguës de deux à huit demi-heures. Il exige au moins 16 intervalles et 16 possibilités dans la référence, ainsi que deux possibilités dans la fenêtre récente. Le seuil fixé sur les maxima stables est de 5,9394. L’objectif nominal de 10 % concerne les trois instants prévus, sous hypothèse d’échangeabilité des sites. Il ne s’étend pas à une surveillance continue ni aux suspensions dues à la qualité des données.

Le rejeu expose les variations d’attente par unité contre le maintien et contre le meilleur plan simple prévu. Il indique aussi l’écart entre l’effet conjoint simulé et la somme des effets simulés séparément. Les trajectoires moyennes restent disponibles comme diagnostics lorsque le détecteur suspend la comparaison. Les probabilités et les deux propositions pour revue sont alors masquées. Les alertes initiales restent visibles. Une levée de suspension indique seulement que le motif n’est plus détecté.

### Limites

- Les situations conservent les stocks, l’historique agrégé, les lits bloqués et les engagements infirmiers datés. Les détails de séjour et des ressources sont reconstruits. Les propositions ne sont pas réinjectées dans les observations ultérieures. Il s’agit de comparaisons conditionnelles sur une garde fictive.
- Les plans concurrents partagent les mêmes tirages dans une situation. Les deux conditions qui ne diffèrent que par les remontées partagent aussi leurs futurs physiques. Une fois les stocks divergents entre régimes, les séjours reconstruits peuvent changer le nombre de tirages consommés. L’appariement entre régimes est alors au niveau du site.
- À 12 h 30, la suspension pour ancienneté est attendue par construction pendant l’interruption. Elle vérifie une règle de fraîcheur. Une alerte statistique fondée sur un préfixe ancien peut encore décrire la période antérieure. La panne ne coupe pas les stocks agrégés. Certaines admissions pourraient se déduire de ces stocks dans ce générateur fermé.
- Le changement testé inverse un coefficient d’admission. Il ne couvre pas tout changement hospitalier. La détection ne voit pas directement les résultats contrefactuels ni la justesse des probabilités de chaque plan. Elle peut manquer une rupture ou se déclencher sur une fluctuation ordinaire.
- Le menu comprend les combinaisons des actions proposées au même instant. Il n’optimise ni tous les horaires ni tous les effectifs. Une réduction de la perte moyenne maximale peut laisser une unité en difficulté. Les alertes d’origine utilisent leurs propres seuils. Les patients·minutes ne mesurent aucun bénéfice ou dommage clinique.
- Les intervalles descriptifs à 95 % reposent sur 10 000 rééchantillonnages par établissement, graine 513. Les rapports conditionnels indiquent combien de rééchantillonnages ont un dénominateur non nul. La seconde série change les tirages de contrôle, en conservant exactement les sites, les états et les décisions. Il ne s’agit pas d’une validation indépendante en établissement.

## Reproduire

À la racine du dépôt après application du correctif, définir `run` comme le chemin absolu de l’archive décompressée. Utiliser les dépendances CPU du dépôt. Versions de référence Python 3.11.18, NumPy 2.4.6, SciPy 1.17.1, PyTorch 2.15.0 CPU et Pydantic 2.14.4. Les fichiers JSON de recherche portent une empreinte SHA-256 du champ `data`. Les comparaisons exactes supposent une plateforme compatible.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
out=$(mktemp -d)
python -m scripts.shift14_experiment --models "$run/models" --cache "$run/cache" --output "$out/results"
python -m scripts.shift14_audit --models "$run/models" --cache "$run/cache" \
  --results "$out/results" --output "$out/audit.json"
python -m scripts.shift14_report --scores "$out/results/scores.json" \
  --summary "$out/results/summary.json" --sensitivity "$out/results/sensitivity.json" \
  --direction "$run/direction" --output "$out/viewer.html"
pytest -q tests/hybrid/test_shift14*.py
```

Le programme calibre, fige les décisions, puis évalue la série principale et la seconde série. Les étapes peuvent s’exécuter séparément avec `--stage fit`, `--stage seal`, `--stage evaluate` et `--stage sensitivity`. Le rapport interactif contient des données d’audit rétrospectives, y compris les probabilités suspendues. Le rejeu de décision les masque.

Pour tout régénérer, construire un nouveau répertoire avec la commande suivante, puis remplacer `$run/cache` par `$out/cache` dans les commandes précédentes et utiliser un nouveau répertoire de résultats. Les contrôles du test sont générés par les étapes d’évaluation. Le cache conserve les coûts par unité et les prévisions des composantes. Les graines permettent de reconstruire les trajectoires physiques.

```sh
python -m scripts.shift14_cache --models "$run/models" --cache "$out/cache" --cal-controls
```

### Exemple de bout en bout

Le premier site de test, 14200, est choisi par sa position. Deux journaux distincts représentent ses histoires alternatives. Pour reproduire le démarrage sans historique, exécuter la commande de comparaison à l’instant 4 avec un journal vide. La boucle suivante rejoue les remontées puis compare les sorties aux fichiers attendus.

```sh
for c in stable both; do
  example="$run/example/$c"
  for t in 4 9 15; do
    for i in 0 1 2 3 4; do
      f="$example/received-$t-$i.json"
      if test -f "$f"; then
        python -m scripts.shift14_decision --models "$run/models" --ledger "$out/$c.db" \
          --request "$example/shift-$i.json" --observe "$f"
      fi
    done
    python -m scripts.shift14_decision --models "$run/models" --ledger "$out/$c.db" \
      --request "$example/decision-$t.json" --calibration "$run/results/calibration.json" \
      > "$out/$c-$t.json"
    cmp "$out/$c-$t.json" "$example/expected-$t.json"
  done
done
```

Pour régénérer l’exemple, lancer `python -m scripts.shift14_demo --models "$run/models" --cache "$run/cache" --results "$run/results" --output "$out/example"`. Cette commande vérifie aussi la réception répétée, la réouverture du journal et le rejeu d’une décision ancienne après des remontées plus récentes.

### Signal supplémentaire d’inversion

La variante s’exécute séparément du protocole initial. Les commandes suivantes régénèrent ses seuils, les deux panels et l’analyse de fiabilité sur les comparaisons initiales. Le témoin privilégié reste isolé de la décision.

```sh
python -m scripts.shift14_direction --models "$run/models" --results "$out/results" \
  --output "$out/direction"
python -m scripts.shift14_followup --models "$run/models" --results "$out/results" \
  --cache "$run/cache" --direction "$out/direction"
```

L’exemple supplémentaire illustre une suspension pour inversion. Il a été choisi après examen des signaux sur le site 14200 à 15 h 30. La variante lit le préfixe détaillé reçu et vérifié du maintien, vérifie son rattachement à la garde d’origine et ajoute le motif de suspension si le seuil est dépassé. Elle conserve toutes les suspensions et alertes préexistantes.

```sh
d="$run/direction/example"
for i in 0 1 2 3 4; do
  python -m scripts.shift14_decision --models "$run/models" --ledger "$out/shift.db" \
    --request "$d/shift-$i.json" --observe "$d/received-$i.json"
done
python -m scripts.shift14_watch --models "$run/models" --ledger "$out/shift.db" \
  --origin "$d/shift-4.json" --request "$d/decision.json" \
  --calibration "$run/results/calibration.json" --thresholds "$run/direction/thresholds.json" \
  > "$out/with-extra-hold.json"
cmp "$out/with-extra-hold.json" "$d/expected.json"
```
