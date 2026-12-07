# MAIN-H4-18 · Comparer les plans de garde et lire le risque simulé

Dans **Plan de garde**, ouvrir un bulletin du site ou la garde fictive. On peut aussi partir du résultat d’une simulation ou d’une archive dans **Dynamique apprise**. Le lien d’une archive reste lisible sans nouvel entraînement.

La portée est visible dès l'ouverture : **Comparaison à cet instant**. La politique suivie sur toute la garde reste à qualifier. La réponse ajoute `qualification_scope` (`comparison: single_bulletin`, `policy: not_qualified`) sans modifier les effets calculés, les seuils, le plan choisi ni les engagements. Les archives sans ce champ conservent le même avertissement dans le cockpit. Le suivi ou la relecture d'un bulletin ne consomme aucun budget statistique et ne crée aucune décision. Les travaux H4-19/H4-20 sont décrits dans le [protocole séquentiel](decision_support/SEQUENTIAL_PROTOCOL.md) ; leurs résultats de développement ne qualifient pas la politique du produit.

La valeur principale est la variation moyenne d’attente cumulée sur quatre ou huit heures. Dix patients qui gagnent chacun six minutes représentent soixante minutes évitées. Les barres indiquent où cette attente se déplace. Le filtre par unité conserve les options sans hausse **moyenne** dans le service choisi. Une dégradation reste possible sur certains tirages. Le filtre **Risque par rapport au maintien** vérifie séparément la moyenne observée, la fréquence de dépassement et la précision statistique de cette fréquence dans chaque unité. Cette référence reste fixe quand on change celle du graphique.

## Lire une comparaison

Avec zéro dépassement en huit futurs, la fréquence observée vaut 0 %. Pour une comparaison isolée, la borne supérieure unilatérale à 95 % atteint pourtant 31,23 %. Avec dix comparaisons elle monte à 48,43 %. Une tolérance de 5 % reste donc insuffisamment documentée dans les deux cas.

Le maintien a un écart nul face à lui-même par construction. Les filtres suivants portent sur les autres options, dans cet ordre de priorité.

| Filtre | Lecture |
|---|---|
| Limite dépassée en simulation | La moyenne ou la fréquence observée dépasse sa limite dans au moins une unité. Une fréquence excessive reste une observation. |
| Borne indisponible | Il manque une borne, par exemple pour une ancienne réponse ou si les mêmes tirages ont servi à sélectionner le plan. |
| Précision insuffisante | Même sans dépassement des critères empiriques, au moins une borne dépasse la tolérance de son unité. |
| Borne et moyenne dans les limites | Toutes les bornes respectent les tolérances et toutes les moyennes observées respectent les limites. La précision des moyennes reste inconnue. |

Ces diagnostics n’autorisent aucune intervention. Le choix publié et les alertes historiques restent inchangés.

## Calcul par bulletin

Pour une unité, un plan et une référence, compter sur les mêmes futurs les **k** écarts d’attente strictement supérieurs à la limite locale, parmi **n** tirages fixés à l’avance. Chaque futur donne un seul indicateur pour cette comparaison, même si la trajectoire contient seize demi-heures.

Le menu est figé avant la série de vérification. Avec **P** options distinctes, **U** unités et **R** références distinctes (maintien et choix du moteur, parfois identiques), la famille contient **m = (P − 1) × U × R** comparaisons orientées. Chaque référence est comparée à toutes les autres options. Les identités sont exactes et exclues du décompte. Si le menu se réduit au maintien, m vaut zéro et aucun test n’est nécessaire. Changer de filtre, masquer des options ou consulter la démo abrégée conserve la famille initiale.

Pour m positif, répartir l’erreur de 5 % par Bonferroni, soit **a = 0,05 / m**. La borne de Clopper–Pearson vaut le quantile 1 − a de la loi bêta de paramètres k + 1 et n − k. Elle vaut 1 si k = n, et 1 − a^(1/n) si k = 0. Le calcul utilise les valeurs non arrondies. Une tolérance nulle, valeur par défaut, ne peut être établie par ces seuls tirages pour deux options distinctes.

Dans la réponse du comparateur, `risk_scope` décrit la famille du bulletin `forecast_id`. Chaque effet par unité, pour `base` et `engine`, conserve la fréquence `probability_above_limit` et l’alerte empirique `requires_review`. L’objet `risk` ajoute l’effectif, les dépassements, la borne, son statut et le contrôle séparé de la moyenne. En cas de réutilisation détectée d’une graine de vérification du moteur, les effets historiques restent lisibles, les diagnostics sont omis et `risk_unavailable` indique `reused_verification_seed`.

### Hypothèses et limites

La couverture simultanée à 95 % suppose des futurs indépendants et de même loi conditionnellement au bulletin, au menu et au modèle fixés. Les corrélations entre options ou unités d’un même futur sont permises. Dans `common_tape`, chaque indice de futur reçoit ses propres innovations d’arrivée, de séjour, d’admission et de charge. Le bionettoyage et l’affectation des ressources conservent un état par futur. Les délais appris utilisent notamment l’indice du futur pour indexer les aléas. Les tirages restent appariés entre plans. Un test perturbe les entrées d’un futur et vérifie que les autres trajectoires restent identiques. Ce contrôle local ne démontre pas l’indépendance du générateur pseudo-aléatoire.

La borne décrit la loi simulée avec cet appariement. Elle ne corrige ni un biais du modèle ni la sélection sur les gains moyens. Relire la même archive reproduit les mêmes tirages. Plusieurs bulletins peuvent aussi réutiliser une graine. Toute nouvelle émission a son propre diagnostic, sans garantie simultanée sur la succession des décisions. La vérification indépendante d’un plan choisi après consultation de ce menu exige une série supplémentaire et un budget d’erreur adapté aux révisions.

## Ce qui déclenche le calcul

- Un bulletin complet doit déjà avoir été produit par le parcours habituel. Pour une cadence de trente minutes, la source doit fournir un nouveau point complet à cette cadence, avec les engagements en cours. Aucune action testée ici ne devient un engagement.
- Une archive reste fixe à l’ouverture. En activant le suivi, le navigateur interroge le dernier bulletin toutes les minutes tant que la vue est ouverte. Un identifiant inchangé évite le calcul. Une nouvelle émission, y compris une correction, déclenche une simulation à partir de son état et de ses paramètres. Plusieurs émissions entre deux lectures peuvent être sautées. L’heure affichée est celle du relevé physique.
- Le périmètre du suivi est celui de la référence opérationnelle existante (site, unités, horizon, lecture du graphe et, le cas échéant, créneau du plan de garde). Un conflit de référence interrompt l’actualisation. Sélectionner une heure permet de relire un point fixe. Un rejeu reste isolé.
- Le calcul lit les coefficients et le graphe archivés, vérifie leurs empreintes et contrôle la reproduction de l’attente moyenne initiale pour le maintien et le choix du moteur. Les écarts sont calculés au-delà de l’instant de décision, y compris en présence d’un retard de transmission.

## Comparaison expérimentale

Lorsque la génération est permise, le moteur examine jusqu’à 40 options distinctes, comparateurs inclus. Il varie les renforts sur les liens déclarés, vérifie les minima et les engagements infirmiers, et combine les priorités de bionettoyage et les possibilités de transfert disponibles. Les nouvelles combinaisons évitent de contredire une priorité de nettoyage confirmée. Un menu fermé conserve ses options émises. Un plan de garde à deux unités reste limité à sa comparaison initiale. Les créneaux sont évalués au moment de l’émission. Le bulletin initial reste la référence pour les vérifications de retard et les règles opérationnelles.

Les options sont classées sur les tirages communs du bulletin. Les effets affichés proviennent d’une seconde série appariée, de même taille, avec une nouvelle graine déterministe. Les différences sont calculées trajectoire par trajectoire. Les fréquences et quantiles décrivent ces simulations. Changer les filtres après examen peut introduire un biais de sélection. La calibration après décisions successives et le bénéfice en garde réelle restent à établir.

Le signal d’écart compare la file observée à la plage à 90 % du maintien publiée avant le relevé. Il faut un point physique antérieur de trente minutes et une première échéance à cinq minutes au plus de l’observation. Deux écarts consécutifs de même sens dans la même unité déclenchent un avertissement renforcé. Une intervention effective peut aussi expliquer ces écarts. Cette règle descriptive ne diagnostique pas à elle seule un changement de régime. Elle ne modifie aucun poids ni aucune probabilité publiée. La recherche est bornée aux 32 émissions précédentes du registre, avec au plus quatre relevés proposés à la navigation. Une lacune interrompt la série.

Les modèles de recherche spécialisés et leurs paramètres de calibration synthétique restent hors du parcours de décision. Les restrictions existantes sur les ressources mutualisées et les délais appris en rejeu restent en vigueur. G2 reste fermé.

## Accès et reproduction

- `GET /hybrid/latent/comparisons` renvoie au plus cinq références courantes sans conflit du site configuré. Sans site dédié, la liste est vide. Les liens directs restent utilisables.
- `GET /hybrid/latent/comparisons/{forecast_id}` lit le point demandé. Les paramètres `follow=true&known=…` permettent le suivi. En mode par établissement, lecteurs et opérateurs ont accès aux deux lectures. Les comptes d’intégration en sont exclus.
- `#/garde/comparer` présente cinq relevés synthétiques et une sélection de plans. Les noms de services sont fictifs. Le générateur utilise uniquement un site de développement. Les stocks agrégés suivent la garde simulée. Les détails des séjours et ressources sont régénérés à chaque point. Cette démonstration ne mesure donc pas l’effet réel d’une séquence de décisions.
- Après préparation du modèle synthétique local, régénérer l’exemple avec `PYTHONPATH=src:. python web/dev/build_guard_comparison.py`. Lancer `pytest tests/hybrid/test_guard_comparison.py tests/hybrid/test_risk_bounds.py tests/hybrid/test_latent_unit_wait.py` puis, dans `web`, `npm test`, `npm run build` et `npm run build:demo`.
- Pour mesurer le coût CPU sur le site synthétique de développement 13100, lancer `PYTHONPATH=src:. OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python -m scripts.benchmark_guard_risk --samples 64 --repeats 30`. Après échauffement, le numérateur inclut tous les résumés locaux, même ceux déjà présents dans H4-17. Le dénominateur inclut seulement les deux séries physiques communes aux deux versions. Le test exclut le réseau et le navigateur. La charge des autres processus peut affecter les temps mesurés.

### Contrôles locaux du 5 décembre 2026

Sur les cinq bulletins synthétiques de la démonstration, les 75 options affichées donnent exactement les mêmes champs historiques que dans `7839465` après retrait des métadonnées et des 450 diagnostics locaux ajoutés.

Le test CPU ci-dessus à huit heures porte sur 40 options, trois unités, 64 tirages par série et 117 comparaisons distinctes. Sur 30 répétitions après échauffement, le 95e centile atteint 7,37 ms pour tous les résumés locaux et 10,08 s pour les deux séries physiques. Le 95e centile du rapport calculé répétition par répétition atteint 0,108 %, sous la cible exploratoire de 10 % dans cette configuration. La latence complète en usage hospitalier reste inconnue.

Aucune écriture de décision, publication au poste de travail, modification du journal ou adaptation du modèle ne découle de cette vue.

## Qualification séquentielle de développement

Le protocole et le banc des décisions successives sont documentés dans
[SEQUENTIAL_PROTOCOL.md](decision_support/SEQUENTIAL_PROTOCOL.md). La première
campagne CPU et ses limites figurent dans
[SEQUENTIAL_RESULTS.md](decision_support/SEQUENTIAL_RESULTS.md). Ces expériences
restent séparées de la consultation du comparateur et ne promeuvent aucun poids.
