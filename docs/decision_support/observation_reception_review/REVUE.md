# HospitalOS · Revue du traitement des observations tardives

**29 novembre 2026.** Revue avant modification du moteur latent qui alimente l’onglet expérimental « Dynamique apprise ». Révision auditée : `ef56b5c00c99dd0448697d58e49174628fe26ca5`. La revue couvre le contrat d’entrée, le graphe, les trajectoires et les plans, l’API locale, la conservation des résultats, l’apprentissage, le rejeu factuel et l’écran. Les exemples utilisent des gardes synthétiques. Aucun déploiement ni entraînement en établissement.

**Verdict.** Le modèle peut tourner à 10 h 07 quand les six mesures sont espacées de trente minutes et que la dernière a effectivement été mesurée et reçue à 10 h 07. Il échoue quand la dernière mesure a été *prise* à 10 h et *reçue* à 10 h 07. Une seconde difficulté est plus grave pour la décision : une requête exécutée tard peut simuler une nouvelle action dans le passé, et le score de rejeu peut créditer cette reconstruction comme une alerte précoce.

## Constats par ordre de priorité

| Priorité | Constat et reproduction | Localisation dans la révision auditée |
|---|---|---|
| Haute | **Un plan peut agir avant son émission.** À 10 h 35, sur un état de 10 h déjà disponible, la route renvoie le même résultat qu’à 10 h. Un prêt candidat commençant à H+0 modifie de 0,33 patient l’attente moyenne simulée d’une unité à 10 h 30. Le calcul est valable pour la question historique « si on avait agi à 10 h ». Une recommandation nouvelle à 10 h 35 exige une autre origine d’action. | `services/api/latent_routes.py:43`, `src/hospitalos/latent_world/contract.py:171`, `src/hospitalos/latent_world/scenarios.py:257` et `:321` |
| Haute | **Un résultat tardif peut gagner artificiellement de l’avance dans le score.** Sur un cas de contrôle, le premier relevé positif date de 10 h 30 et l’émission simulée de 10 h 35. Le score compte une alerte vraie et indique 30 min d’avance. Le relevé positif précède l’émission de 5 min. Le prédicteur de rejeu ne sérialise pas l’heure d’émission distinctement, et le score ignore cette heure même si on la fournit. | `scripts/replay_latent_shifts.py:115`, `:162` et `:181` |
| Haute | **La dernière mesure exige implicitement un délai nul.** Le validateur impose à la fois que la dernière date de mesure égale l’origine et que sa réception soit au plus tard à l’origine. Les sept décalages testés, de 1 à 241 min, sont rejetés aussi bien avec l’origine à la mesure qu’avec l’origine déplacée à la réception. Une correction d’une mesure antérieure reçue à temps pour une dernière mesure synchrone est, elle, acceptée et peut changer la distribution prévue des arrivées. | `src/hospitalos/latent_world/contract.py:108` et `:111`, `src/hospitalos/latent_world/scenario_contract.py:91` et `:95` |
| Haute pour le rejeu | **La prévision affichée par le cockpit n’est pas archivée par sa route.** La route `forecast` conserve le résultat et son heure d’émission. La route `scenarios` renvoie des trajectoires sans identifiant de prévision ni heure d’émission distincte. Après une mise à jour effective faisant passer le modèle local de la version 0 à 1, la première route restitue exactement la réponse initiale. La seconde répond 422 à la requête historique, la version actuelle des poids étant plus récente que l’origine. | `src/hospitalos/latent_world/learning.py:143` et `:161`, `services/api/latent_routes.py:47`, `src/hospitalos/latent_world/scenarios.py:353` |
| Moyenne | **Déplacer l’origine décale aussi les engagements relatifs.** Un même engagement documenté jusqu’à 11 h devient actif jusqu’à 11 h 07 lorsqu’on recopie à l’identique ses offsets sur une photographie sept minutes plus récente. Le tenseur d’action est identique dans les deux cas. L’adaptateur doit conserver les dates physiques de validité et recalculer les offsets. Cette expérience teste le risque d’une copie naïve. | `src/hospitalos/latent_world/contract.py:39` et `:171`, `src/hospitalos/latent_world/scenarios.py:110`. Le registre opérationnel possède déjà des révisions datées dans `src/hospitalos/operational/commitments.py:203`. |
| Moyenne | **L’écran et le rejeu ne constituent pas une chaîne d’actualisation à réception.** L’onglet local lit une garde de démonstration, recalcule sur changement de ses commandes et construit les heures des lignes depuis la fixture. Le rejeu d’évaluation impose quatre heures au moins entre origines d’un site. Cet espacement convient au protocole de gardes disjointes, mais il ne teste pas une nouvelle émission sept minutes après la précédente. | `web/src/ui/LatentForecast.tsx:12` et `:40`, `scripts/replay_latent_shifts.py:92` |

Deux protections fonctionnent et méritent d’être conservées. Un champ reçu après la coupure est rejeté pour une prévision prétendument émise avant sa réception. La route d’apprentissage refuse de mettre à jour les poids sur la trajectoire complète lorsque sa première cible était déjà passée à l’émission. Cela évite de traiter les calculs tardifs comme huit prévisions prospectives. Un futur mécanisme de masquage pourrait récupérer les seules cibles encore prospectives. Voir `src/hospitalos/latent_world/learning.py:220`.

## Ce que les 144 gardes permettent de quantifier

J’ai reproduit les **59 localisations unité–ressource–demi-heure exactes sur 144** avec les poids et les graines du test précédent. J’ai gardé les prévisions et les trajectoires factuelles identiques, puis décalé uniquement l’instant hypothétique d’émission. Il s’agit d’un diagnostic de chronologie. Aucune correction tardive n’a servi à produire de meilleures prévisions.

| Émission après l’origine physique | Premiers franchissements dont le créneau est déjà terminé | Dont le créneau contient l’émission | Dont le créneau commence à l’émission ou après | Répartition des 59 succès exacts dans ces trois groupes |
|---|---:|---:|---:|---|
| À l’origine | 0 | 0 | 144 | 0 / 0 / 59 |
| +7 min | 0 | 58 | 86 | 0 / 41 / 18 |
| +35 min | 58 | 43 | 43 | 41 / 11 / 7 |
| +65 min | 101 | 21 | 22 | 52 / 4 / 3 |

La vérité de ce test est disponible à la demi-heure. Quand l’émission tombe entre le dernier relevé négatif et le premier positif, l’instant précis du franchissement est inconnu. Ainsi, à +7 min, on ne peut pas dire combien des 58 franchissements du premier créneau avaient déjà eu lieu. À +35 min, les 58 franchissements de ce créneau étaient survenus au plus tard cinq minutes avant l’émission. Ils restent pertinents pour estimer la situation courante. Les compter comme anticipés donnerait une interprétation erronée du score.

Le contrôle horaire québécois du tour précédent a sa propre logique. Il construit son issue à partir d’une publication réellement disponible et mesure les franchissements sur les quatre heures suivantes. La présente revue ne remet pas en cause ses 216 débordements observés. Ce contrôle reste distinct du rejeu latent demi-horaire. Voir `scripts/replay_quebec_overflow.py:177` et `:182`.

## Comportement attendu à la réception

À 10 h 07, un relevé de 10 h qui confirme une file de quatre patients doit mettre à jour le fait observé de 10 h. L’état entre 10 h et 10 h 07 peut encore être estimé. Si le relevé confirme déjà qu’un seuil a été franchi, l’écran peut indiquer « tension constatée à 10 h, information reçue à 10 h 07 ». La prévision porte ensuite sur la persistance de cette tension, son aggravation ou sa résorption. Un patient entré puis sorti entre deux relevés ne peut pas être identifié avec certitude à partir des deux stocks seuls.

Trois dates portent des responsabilités différentes : `observed_at` situe le fait dans le monde, `available_at` détermine quand HospitalOS peut l’utiliser, `issued_at` indique quand une estimation est émise. En rejeu, il faut en plus distinguer l’heure simulée d’émission de l’heure technique d’exécution du script. L’estimation d’un événement passé encore non documenté, la confirmation d’un événement et l’anticipation d’un événement futur appellent trois libellés et des scores séparés.

Le graphe possède déjà une transition prenant une durée continue. L’encodeur récurrent reçoit six observations sur une grille régulière, sans masque d’absence ni ancienneté par unité. Lever le validateur sans faire évoluer l’état entre la dernière observation et l’émission reviendrait à attribuer à 10 h 07 un état qui décrit 10 h. Les stocks, les effets des engagements, les délais de séjour et la fenêtre de validité des bulletins doivent garder la même référence physique dans ce calcul. Voir `src/hospitalos/latent_world/model.py:24` et `:32`, `src/hospitalos/latent_world/scenarios.py:76` et `:147`.

## Vérifications qui trancheront la correction

1. Rejouer un lot à délais nuls et retrouver les prévisions initiales. À 10 h 07, accepter un relevé de 10 h en conservant les deux horodatages. Vérifier la réception en désordre et la répétition d’un même message.
2. Introduire un renfort nouveau à 10 h 07. À tirages identiques, les scénarios doivent être identiques jusqu’à 10 h 07. Un renfort déjà engagé conserve sa fin absolue même si l’état est réactualisé plusieurs fois.
3. Distinguer un événement confirmé en retard de l’état passé encore inconnu. Pour le délai d’alerte, compter les minutes depuis l’émission effective. Publier séparément les créneaux terminés, ceux qui chevauchent l’émission et ceux entièrement prospectifs.
4. Figer la réponse de scénarios et ses versions de données et de poids. Une correction puis un apprentissage ultérieurs doivent laisser consultable le résultat initial. Une nouvelle émission doit pouvoir coexister avec celui-ci.
5. Mesurer l’utilité de la propagation de l’état contre deux références simples : conserver le dernier état reçu et recalculer au prochain relevé complet. Comparer précision par unité, calibration, couverture des origines et délai d’alerte par tranche de retard. Le jeu actuel permet le contrôle aux frontières de demi-heures. Pour qualifier les sept minutes elles-mêmes, il faut des événements plus finement horodatés.

**Vérifications exécutées sur la révision auditée.** 326 tests du moteur hybride et 77 tests web réussis. TypeScript, typage strict des neuf fichiers Python contrôlés, formatage et lint Python réussis. Les nouveaux diagnostics reproduisent les résultats avec des bases SQLite temporaires. Le moteur, ses poids et le cockpit audités n’ont pas été modifiés.

## Reproduction

Les scripts du dossier sont des sondes pour la révision auditée. Depuis la racine du dépôt avec l’environnement Python HospitalOS installé :

```bash
PYTHONPATH=src:. python docs/decision_support/observation_reception_review/review.py /tmp/reception-http.json
PYTHONPATH=src:. python docs/decision_support/observation_reception_review/extra.py /tmp/reception-holdout.json
PYTHONPATH=src:. python -m pytest -q tests/hybrid
(cd web && npm test && npm run typecheck)
```

`evidence.json` contient les réponses d’API synthétisées, le cas de score et les comptes par retard. `extra-evidence.json` contient la décomposition des 59 succès, le cas d’engagement à échéance décalée et le contrôle d’une tension déjà observée.
