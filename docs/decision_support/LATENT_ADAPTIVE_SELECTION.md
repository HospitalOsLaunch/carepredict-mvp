# MAIN-H4-13 · Sélection adaptative du modèle et calibration des risques

**Décision du 4 décembre 2026 · Conserver les références de recherche. G2 NO-GO.** Le nouveau sélecteur est opérationnel en rejeu synthétique. Sa supériorité reste indémontrée aux deux horizons. La calibration améliore la couverture à huit heures, mais sous changement de régime elle dégrade la prévision du risque local. Les quatre propositions retenues sur 144 comparaisons du test principal portent toutes une alerte. Le cockpit reste inchangé.

[Résultats](#résultats-du-test-principal) · [Sensibilité](#contrôles-complémentaires) · [Reproduction](#reproduire-et-examiner-une-décision)

## Protocole du 4 décembre 2026, défini avant examen des résultats

L’[expérience précédente](LATENT_INTRASHIFT.md) a placé le simulateur physique en tête à H4 et la correction linéaire à H8. Leurs rôles de références sont fixés avant le nouveau test. Nous voulons savoir si la situation observée et l’historique local permettent d’améliorer ces choix et si les risques annoncés sont assez fiables pour présenter un plan à un responsable.

### Séparation des données synthétiques

| Usage | Sites | Ce qui peut changer |
|---|---:|---|
| Apprentissage | 24 | Poids de combinaison par horizon, fixes ou conditionnels |
| Calibration | 24 autres | Intervalles et probabilités de risque, à classement gelé |
| Évaluation principale | 24 autres | Aucun paramètre partagé |
| Épreuve de changement de distribution | 12 autres | Aucun paramètre partagé |

Il s’agit de nouveaux sites de développement. Le jeu réservé reste fermé. Les données des phases antérieures doivent être disponibles avant la phase suivante. Les deux groupes d’évaluation restent séparés. Dans chaque établissement, seules les observations factuelles disponibles à l’instant considéré actualisent le filtre local en demi-heures. Aucune trajectoire de contrôle locale ne rejoint ce filtre.

Les trois experts partagent les mêmes contraintes et les mêmes tirages physiques. Les deux correcteurs, linéaire et neuronal, conservent chacun la distribution locale des sept intensités. Les paramètres propres à ces deux correcteurs restent gelés. Le sélecteur apprend, séparément à H4 et H8, une distribution sur les trois experts. Il utilise des caractéristiques observables et les informations locales disponibles, sans identifiant de site ou de mécanisme. Tous les plans d’une même décision utilisent les mêmes poids.

Nous comparons les trois experts seuls, une moyenne uniforme, un mélange appris fixe par horizon, le mélange adaptatif et le choix exclusif de l’expert de plus grand poids. Les cibles d’apprentissage comprennent les effets contrefactuels du générateur synthétique. Leur disponibilité en établissement réel n’est pas supposée.

### Repères exploratoires proposés

Les comparaisons principales portent sur le mélange adaptatif face au simulateur physique à H4 et face au mélange linéaire à H8. Chaque site pèse autant. Nous calculons les différences appariées et leurs intervalles descriptifs à 95 % par 10 000 rééchantillonnages des établissements, graine 513. Les conditions suivantes sont examinées à chaque horizon.

- Réduire d’au moins 5 % le regret moyen du premier plan, avec une borne supérieure de différence strictement négative. Le regret est l’attente supplémentaire face au meilleur plan moyen des contrôles, en patients·minutes par comparaison.
- Pour le premier plan, atteindre entre 75 et 90 % de couverture de l’intervalle central annoncé à 80 % sur l’attente totale, sans dégrader le score d’intervalle moyen. Ce score pénalise la largeur et les dépassements. Le contrôle principal regroupe les trois instants et les tirages, en conservant l’établissement comme unité statistique.
- Ne pas dégrader le score de Brier du risque d’augmenter l’attente d’une unité après calibration, sur les actions autres que le maintien. Vérifier aussi la calibration du succès conjoint et la couverture du gain face au maintien.
- Transmettre pour examen au moins 10 % des situations, avec au moins 65 % de succès conjoint et au plus 20 % de pertes locales supérieures à 60 patients·minutes dans les contrôles des plans retenus. Sans plan retenu, le repère échoue.

Le succès conjoint signifie que l’attente totale baisse strictement face au maintien et qu’aucune unité ne perd plus de 60 patients·minutes. À titre illustratif, le filtre transmet le premier plan si ce plan diffère du maintien, si sa probabilité calibrée de succès atteint 65 % et si le risque calibré d’une perte locale supérieure à 60 ne dépasse pas 20 %. Dans les autres cas, il s’abstient. Le seuil de 60 est une hypothèse de recherche. Toutes les alertes d’origine restent visibles. La transmission est simulée, le maintien reste sélectionné et aucune action n’est exécutée.

Les intervalles concernent le plan classé premier avant tout filtrage. Les résultats sur le sous-ensemble retenu et sur les mécanismes inédits sont des diagnostics distincts. Ces repères ne constituent pas une autorisation expérimentale ou hospitalière. G1 reste à figer et G2 reste NO-GO.

## Mise en œuvre

L’expérience porte sur 84 sites synthétiques à trois unités. Les gardes étudiées commencent le 2 novembre simulé pour l’apprentissage, le 16 pour la calibration et le 30 pour le test et l’épreuve de rupture. Les quatre jours précédents fournissent l’historique local. Chaque garde est observée à 10 h, 12 h 30 et 15 h 30 UTC. Les données de chaque phase d’apprentissage sont datées avant le début de l’historique de la phase suivante. L’évaluation conserve les observations retardées et manquantes.

Pour chaque situation, le moteur compare le maintien, des priorités de transport et de bionettoyage et, si réalisable, un déplacement infirmier. Une unité vide au premier instant du site 13306 reste dans l’évaluation avec un menu de transport réduit. Les 252 situations donnent 1 938 couples situation-plan. Les 32 futurs par couple représentent 62 016 trajectoires de contrôle. Les deux horizons utilisent la même trajectoire, tronquée à quatre heures pour H4. Un tirage par situation a été comparé au moteur scalaire pour chaque plan. Les bilans physiques et l’identité des arrivées entre plans sont contrôlés.

### Comment le sélecteur choisit

Les poids proviennent d’une régression softmax régularisée par horizon. Onze variables décrivent les observations locales, sa fraîcheur, les observations en attente, la pression dans les unités et le désaccord entre les experts sur les effets des actions. Le centrage et les échelles sont appris sur le seul groupe d’apprentissage. La fonction de coût combine le classement souple des plans et l’erreur sur les effets par unité, à une échelle de 30 patients·minutes. Il n’y a aucun réentraînement neuronal dans cette étape.

Le moteur mélange des distributions de trajectoires. Un poids identique s’applique à toutes les actions d’une décision et à toutes leurs unités. Les deux correcteurs peuvent eux-mêmes donner du poids au simulateur physique. Treize composantes distinctes suffisent. Le rejeu expose les poids, leurs contributions aux scores du sélecteur et l’incertitude entre composantes. À froid, il impose le simulateur physique, conserve les alertes, masque la calibration apprise avec historique et s’abstient.

### Comment les risques sont corrigés

Chaque méthode et chaque horizon ont leur propre calibration. Une régression logistique monotone régularisée corrige quatre probabilités sur les plans alternatifs, avec le même poids par site, par instant et par plan au sein du menu. Elle estime la dégradation par unité, la perte de plus de 60 dans au moins une unité, le gain total et le succès conjoint. Des bornes de cohérence relient ces événements. Le classement reste figé. Les alertes physiques restent séparées de ce calcul.

Pour les intervalles, on part des quantiles 10 et 90 du premier plan. On mesure le dépassement relatif à leur largeur, avec un dénominateur minimal de 1 patient·minute. La correction peut élargir l’intervalle. Elle utilise le 20ᵉ score ordonné sur 24 sites, avec un instant assigné indépendamment des résultats et le premier tirage de chaque site. Une deuxième correction prend le maximum sur les trois instants pour une couverture simultanée par grandeur. Attente totale et gain sont traités séparément. Le maintien a un gain identiquement nul.

La justification statistique de la calibration conforme suppose des scores échangeables entre établissements. Les dates, les profils générés et les ruptures peuvent invalider cette hypothèse. Même sous cette hypothèse, la couverture marginale ne garantit ni la couverture d’un établissement particulier, ni celle des plans filtrés, ni celle de plusieurs grandeurs à la fois.

## Résultats du test principal

### Quel modèle classe le mieux les plans ?

Le tableau donne le regret moyen en patients·minutes sur 72 décisions par horizon. Une valeur plus faible est préférable. Le meilleur plan de référence est estimé à partir des contrôles et dépend donc aussi de leurs tirages.

| Méthode | H4 | H8 |
|---|---:|---:|
| Simulateur physique | 11,86 | 35,23 |
| Correction linéaire locale | 8,43 | 26,89 |
| Correction par graphe locale | 12,08 | 31,15 |
| Poids égaux | 9,41 | **25,63** |
| Poids fixes appris par horizon | **8,41** | 32,06 |
| Poids adaptatifs | 8,74 | 29,70 |
| Expert de poids maximal | 13,83 | 28,06 |

À H4, l’écart adaptatif moins physique vaut −3,12, soit −26,3 %, avec un intervalle descriptif à 95 % de [−9,92 à +1,38]. Le premier plan change dans 6 cas, dont 5 favorables. Dix-neuf sites sur 24 ont le même regret. À H8, l’écart face au linéaire atteint +2,81, soit +10,5 %, avec un intervalle de [−8,92 à +15,12]. Huit premiers plans changent, dont trois favorables. Aucun horizon ne satisfait le critère de classement.

Le graphe reçoit le poids le plus élevé dans 45 décisions à H4 et 46 à H8. Cela illustre pourquoi un poids élevé ne suffit pas pour sélectionner un expert seul. Les meilleurs résultats ponctuels du tableau restent exploratoires.

### Peut-on se fier aux risques annoncés ?

| Mesure sur le mélange adaptatif | H4, brut → calibré | H8, brut → calibré |
|---|---:|---:|
| Couverture de l’attente totale, cible 80 % | 69,1 → 71,0 % | 70,1 → 77,5 % |
| Largeur moyenne, patients·minutes | 2 229 → 2 344 | 6 480 → 7 661 |
| Score d’intervalle, plus bas préférable | 4 097 → 4 045 | 11 801 → 11 465 |
| Couverture du gain face au maintien | 76,7 → 76,7 % | 75,0 → 77,9 % |
| Brier de dégradation par unité | 0,06733 → 0,06709 | 0,09378 → 0,09340 |
| Brier de perte locale supérieure à 60 | 0,09037 → 0,08941 | 0,12660 → 0,12616 |
| Brier de succès conjoint | 0,10515 → 0,10452 | 0,12340 → 0,12185 |

Seul H8 satisfait le critère d’intervalle. Le Brier local moyen s’améliore légèrement aux deux horizons, mais douze sites sur vingt-quatre se dégradent dans chaque cas et les intervalles des différences incluent zéro. Sur le seul instant assigné et le premier tirage, l’intervalle calibré d’attente couvre 19 sites sur 24 à H4 et 20 à H8. Avec les intervalles simultanés, les trois instants sont couverts pour 18 et 20 sites respectivement. Ces petits dénominateurs expliquent la nécessité du contrôle de sensibilité.

### Que recevrait une personne chargée de la revue ?

| Résultat | H4 | H8 |
|---|---:|---:|
| Propositions retenues | 3 sur 72 | 1 sur 72 |
| Succès conjoint annoncé sur ces propositions | 75,0 % | 72,3 % |
| Fréquence dans les futurs témoins | 68,8 % | 78,1 % |
| Risque annoncé de perte locale supérieure à 60 | 8,4 % | 19,4 % |
| Fréquence dans les futurs témoins | 18,8 % | 12,5 % |
| Propositions portant une alerte d’origine | 3 sur 3 | 1 sur 1 |

Le taux de revue manque le minimum proposé de 10 % aux deux horizons. Si l’on remplace mécaniquement chaque abstention par le maintien et chaque transmission par son premier plan, le regret simulé passe de 8,74 à 59,17 à H4 et de 29,70 à 133,69 à H8. Ce calcul mesure le coût potentiel de l’abstention dans ce générateur. Il ne prédit pas la réponse d’une équipe humaine.

**Exemple du site 13300 à 12 h 30 UTC.** À H4, donner la priorité de bionettoyage à U2 réduirait son attente moyenne de 612 patients·minutes, avec environ 164 de plus en U0 et 189 de plus en U1. Le modèle attribue 96,7 % de probabilité à une baisse globale, mais 95,8 % à une perte locale supérieure à 60. Le succès conjoint tombe à 2,8 %. Le plan est premier et le filtre s’abstient. Toutes ces valeurs sont des prévisions synthétiques.

### Rupture de fonctionnement sur douze autres sites

Le mécanisme d’influence entre unités change de signe, les interruptions de remontée durent plus longtemps et davantage d’observations détaillées manquent. Ces perturbations sont combinées, ce qui empêche d’isoler leurs effets. À H4, le regret adaptatif passe à 14,56 contre 9,75 pour le physique. À H8, il vaut 25,18 contre 34,53 pour le linéaire. Les intervalles des deux différences incluent zéro.

Le signal le plus défavorable concerne la calibration. Elle dégrade le Brier local dans 11 sites sur 12 aux deux horizons. La différence moyenne vaut +0,00216 à H4 et +0,00213 à H8. Les deux intervalles descriptifs restent strictement positifs. La couverture calibrée de l’attente atteint 74,2 % et 81,6 %. Une seule proposition sur 36 passe le filtre à chaque horizon.

## Contrôles complémentaires

Ces analyses exploratoires interviennent après le gel du protocole principal. Elles conservent les classements et les seuils initiaux. Aucune variante n’est sélectionnée à partir du test.

**Sensibilité au bruit de simulation.** Sur le test principal, le meilleur plan témoin change entre les deux moitiés des 32 tirages dans 40,3 % des cas à H4 et 41,7 % à H8. Un changement de rang peut porter sur deux plans très proches. Nous avons donc rejoué les 108 situations de test et de rupture sur 64 nouveaux futurs par plan, numérotés de 33 à 96, soit 53 312 trajectoires supplémentaires. Les deux horizons partagent toujours les mêmes tirages. Les sites sont identiques.

| Test principal avec les nouveaux futurs | H4 | H8 |
|---|---:|---:|
| Regret adaptatif | 8,08 | 27,77 |
| Regret de la référence prévue | 9,81 | 26,80 |
| Intervalle à 95 % de la différence | [−6,27 à +1,74] | [−7,76 à +10,00] |
| Couverture calibrée de l’attente | 70,2 % | 76,0 % |
| Succès conjoint des propositions retenues | 65,6 % | 79,7 % |
| Perte locale supérieure à 60 sur ces propositions | **23,4 %** | 15,6 % |

Le verdict des quatre critères reste identique aux deux horizons. À H4, la fréquence de perte franchit en outre le plafond de 20 %. Les tirages supplémentaires ne compensent pas le très petit nombre de situations retenues. Sous rupture, la calibration dégrade encore le Brier local aux deux horizons.

**Le filtre écarte-t-il des alternatives acceptables ?** Examiner tous les plans avec les mêmes probabilités et les mêmes seuils n’ajoute aucune décision à revoir. En appliquant les seuils aux fréquences observées sur les 64 nouveaux futurs, au moins un plan les atteint dans 4 situations sur 72 à H4 et 6 à H8. Parmi les propositions du filtre, seulement 1 sur 3 à H4 et 1 sur 1 à H8 les atteignent individuellement. Ces fréquences empiriques sont bruitées et indisponibles lors du choix. Ce diagnostic expose à la fois la rareté des compromis dans le menu et les limites des probabilités prédites.

**Sensibilité au choix des observations de calibration.** Pour mesurer la stabilité de l’intervalle d’attente, nous avons répété 500 fois le choix aléatoire d’un instant et d’un futur parmi les 32 par site de calibration, graine 1313. Les 5ᵉ et 95ᵉ centiles de couverture sur le même test vont de 69,1 à 90,7 % à H4 et de 70,1 à 93,1 % à H8. La couverture tombe dans la bande proposée dans environ deux tiers des répétitions. Ce sont des quantiles de sensibilité au choix des observations. Ils ne mesurent pas l’incertitude sur une nouvelle population de sites.

## Limites et décision scientifique

- Les scénarios reprennent les stocks agrégés, la pression passée, les lits bloqués et les engagements infirmiers datés. À chaque instant, ils reconstruisent les séjours individuels et les détails des tâches et ressources. Ils ne démontrent donc pas la continuité d’une trajectoire patient à travers les trois décisions.
- L’historique factuel suit le maintien. Les actions comparées ne sont jamais réinjectées dans la garde suivante. Dans ce monde fermé, certains flux peuvent aussi se déduire des stocks alors que le filtre local attend les observations détaillées validées. Une panne complète de l’observation hospitalière reste à étudier.
- Les unités constituent une petite topologie synthétique. Les mêmes familles de générateurs servent au développement et au test principal. Les différences entre sites et les intervalles par rééchantillonnage sont descriptifs. Les augmentations d’attente modélisées ne mesurent aucun dommage clinique.
- Aucune donnée patient, aucun jeu réservé, aucun entraînement payant, aucun déploiement. Le simulateur et les modèles de comparaison restent hors ligne. G1 reste à figer. **G2 NO-GO.**

**Prochaine expérience proposée.** Garder le simulateur à H4 et le correcteur linéaire à H8 comme références de recherche. Tester sur de nouveaux établissements une calibration qui tient compte des ruptures et de l’ancienneté des observations, avec un retour explicite à une estimation non qualifiée quand les données sortent du domaine étudié. Ajouter des plans combinés susceptibles de compenser la perte de l’unité cédante. Séparer les deux changements dans le protocole pour mesurer ce que chaque amélioration apporte. Évaluer la fiabilité sur les plans effectivement retenus et la fréquence des fortes pertes locales avant tout changement de seuil.

## Reproduire et examiner une décision

L’archive contient les poids synthétiques gelés de MAIN-H4-10, les entrées de contrôle, les prévisions des experts, les paramètres appris, les décisions émises, les scores et une garde à rejouer. Les fichiers de résultats JSON portent une empreinte SHA-256 du contenu `data`. Elle permet de détecter une divergence. La vérification de provenance repose sur la copie de référence du code et des entrées.

Les commandes suivantes s’exécutent à la racine du dépôt avec le correctif appliqué. La variable `run` désigne le chemin absolu de l’archive décompressée. Utiliser les dépendances CPU du dépôt. L’environnement de référence utilise Python 3.11, NumPy 2.4.6, SciPy 1.17.1, PyTorch 2.15.0 CPU et Pydantic 2.14.4. Les empreintes exactes peuvent dépendre des versions et de la plateforme.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
out=$(mktemp -d)
python -m scripts.evaluate_selection --models "$run/models" --data "$run/data" \
  --pools "$run/pools" --output "$out/results"
python -m scripts.summarize_selection --scores "$out/results/scores.json" \
  --output "$out/results/summary.json"
python -m scripts.check_selection --models "$run/models" --data "$run/data" \
  --pools "$run/pools" --results "$out/results" --output "$out/results/sensitivity.json"
python -m scripts.report_selection --scores "$out/results/scores.json" \
  --summary "$out/results/summary.json" --sensitivity "$out/results/sensitivity.json" --output "$out/viewer.html"
pytest -q tests/hybrid/test_selection*.py
```

La première commande d’évaluation apprend les poids sur les sites prévus, fige la calibration puis écrit toutes les prévisions et décisions avant de charger les contrôles d’évaluation. Les étapes peuvent aussi être séparées avec `--stage train`, `--stage calibrate` et `--stage evaluate`. Pour régénérer les entrées depuis les graines, exécuter les deux commandes suivantes et utiliser ces répertoires dans une nouvelle exécution.

```sh
python -m scripts.selection_data --output "$out/data"
python -m scripts.selection_snapshots --models "$run/models" --output "$out/pools"
```

### Rejeu local

Le cas fourni est le premier site du test au deuxième instant, choisi par sa position. Avant le premier envoi, la même commande de comparaison à H8 produit `cold-H8.json`. Après réception des observations, les deux horizons peuvent diverger. Les valeurs de `weights` suivent l’ordre physique, linéaire, graphe. La distribution locale des intensités est intégrée à chacun des deux derniers experts. Le poids du graphe ne mesure donc ni la probabilité qu’il soit correct ni sa contribution effective hors simulateur.

```sh
for i in 0 1 2 3 4; do
  python -m scripts.adaptive_replay --models "$run/models" --ledger "$out/site.db" \
    --request "$run/example/shift-$i.json" --observe "$run/example/observed-$i.json"
done
for h in H4 H8; do
  python -m scripts.adaptive_replay --models "$run/models" --ledger "$out/site.db" \
    --request "$run/example/decision.json" --selector "$run/results/selector.json" \
    --horizon "$h" > "$out/$h.json"
  cmp "$out/$h.json" "$run/example/expected-$h.json"
done
```

`scripts.demo_selection` régénère cet exemple avec `--models`, `--results` et `--output`. Il vérifie le démarrage sans historique, la réception répétée des mêmes observations et l’identité des prévisions avec les décisions archivées. Le journal est local. Ce parcours ne modifie ni l’API ni le cockpit.
