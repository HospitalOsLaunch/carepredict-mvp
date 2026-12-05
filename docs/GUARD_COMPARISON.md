# MAIN-H4-17 · Comparer les plans de garde

Dans **Plan de garde**, ouvrir un bulletin du site ou la garde fictive. On peut aussi partir du résultat d’une simulation ou d’une archive dans **Dynamique apprise**. Le lien d’une archive reste lisible sans nouvel entraînement.

La valeur principale est la variation moyenne d’attente cumulée sur quatre ou huit heures. Dix patients qui gagnent chacun six minutes représentent soixante minutes évitées. Les barres indiquent où cette attente se déplace. Le filtre par unité conserve les options sans hausse **moyenne** dans le service choisi. Une dégradation reste possible sur certains tirages. Le filtre **Dans les seuils** vérifie aussi la fréquence de dépassement autorisée dans chaque unité, toujours par rapport au maintien.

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
- Après préparation du modèle synthétique local, régénérer l’exemple avec `PYTHONPATH=src:. python web/dev/build_guard_comparison.py`. Lancer `pytest tests/hybrid/test_guard_comparison.py` puis, dans `web`, `npm test`, `npm run build` et `npm run build:demo`.

Aucune écriture de décision, publication au poste de travail, modification du journal ou adaptation du modèle ne découle de cette vue.
