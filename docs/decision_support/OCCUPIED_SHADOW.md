# HospitalOS · Du bionettoyage au prêt de personnel

**Décision du 28 novembre 2026.** Le mode observation du cockpit est prêt pour une collecte synthétique locale. La qualification sur unités occupées justifie de conserver les recommandations de réaffectation en observation. Une hausse modérée de la charge du donneur suffit à inverser le bénéfice moyen du prêt dans l’un des essais.

## Calcul exécuté

Le nouveau mode `staffing.workload_mode="h24_plus_background"` de `POST /hybrid/dynamics/shadow` réutilise les trajectoires horaires H24. Les patients présents et les demandes d’admission identifiables à l’origine constituent la cohorte connue. Son activité de soins, les actes d’admission et les soins dus pendant l’attente restent identifiables. Le moteur ajoute les minutes de charge de fond déclarées séparément dans l’historique. Une mesure de charge totale ne peut servir de fond. Un même tirage de dates d’admission, de charge de fond et de présence est utilisé pour tous les plans.

L’entrée d’un patient compatible après le nettoyage modifie la charge du service receveur. Les contrôles de chaque trajectoire vérifient notamment lits dotés en personnel, fermetures, réservations, priorité de la file et capacité de l’équipe pour un nouveau travail de nettoyage. Un occupant garde son lit jusqu’à sa sortie applicable. Pour une sortie faisant intervenir une ressource logistique dont le calendrier reste inconnu, le calcul restitue un motif d’abstention. Le mode de charge totale existant reste accessible.

L’essai couvre une demande d’admission connue à la fois et un mobile. Le lit est occupé au premier créneau compatible qui suit le nettoyage. Le délai de 0 ou 1 h porte sur le soignant. Un délai supplémentaire d’acheminement du patient, les arrivées imprévues en concurrence pour ce lit et la dépendance entre les aléas patients et les aléas de fond restent à qualifier. Les quatre graines natives H24 ne couvrent pas nécessairement les réalisations rares.

## Essai sur 144 gardes

Douze établissements synthétiques, trois unités et douze gardes de quatre heures par établissement. Le dernier résultat historique utilisé précède le début du premier test de 44 heures. Les échéances annoncées sont accessibles à l’origine. L’heure réalisée de fin du nettoyage, les charges et la présence de la garde sont révélées après le choix des plans. Les trois méthodes sont comparées sur les mêmes gardes. Chaque abstention conserve le planning dans le calcul du gain. Les intervalles exploratoires à 95 % sont appariés par établissement.

| Mesure | Essai principal |
|---|---:|
| Gardes avec classement / total | 120 / 144 |
| Maintien appliqué faute de données | 24 gardes |
| Gain réseau face au maintien, par garde | +13,90 personnes-minutes [11,26 à 16,41] |
| Gain face à la stratégie du seul bénéficiaire | 0,00 minute |
| Déficit supplémentaire du donneur | +24,13 personnes-minutes [20,50 à 27,44] |
| Gardes où le mobile était réellement absent | 36, toutes à gain nul |
| Heures supplémentaires de violation du minimum du donneur | 0 ; 32 heures de déficit existaient sous maintien |

Avancer uniquement l’ETA du nettoyage de H+4 à H+1 change la décision dans 12 sites sur 12 avec une demande compatible en file. Dans le contrôle sans patient en file, aucun des 12 sites ne change de décision. Les choix centrés sur le bénéficiaire sont identiques aux choix du réseau dans le protocole principal. Les deux y obtiennent un regret réalisé nul parmi les trois plans recevables prévus par le banc.

Les sensibilités ont été ajoutées après lecture du résultat principal. Avec **15 minutes supplémentaires de soins IDE par heure chez le donneur**, le gain du réseau face au maintien devient **−0,98 minute [−2,02 à −0,03]**. Avec 30 minutes supplémentaires, le réseau maintient le planning sur toutes les gardes. Masquer l’ensemble de l’historique de présence entraîne la perte des 13,90 minutes de bénéfice moyen. Ces résultats bornent l’interprétation du score primaire et soulignent l’importance du contrôle des données manquantes dans la collecte.

## Observation dans le cockpit

Le serveur local enregistre l’état public identifié par son empreinte, la version du moteur, les prévisions émises, les plans évalués et leur référence. Les faits ultérieurs suivent un flux distinct avec leur source, leur version, leur date de disponibilité et l’heure effective de réception. Le journal peut être reconstruit tel qu’il était connu à une date passée. L’interface **Données → Suivi des prévisions réseau** lit uniquement les états de collecte et les écarts factuels. Consulter ou recharger la page ne crée pas une origine.

En local, depuis le dépôt et avec les dépendances installées, démarrer le backend dans un répertoire de travail persistant réservé aux données synthétiques.

```sh
mkdir -p ./local-observation
HOSPITALOS_OBSERVATION_DB="$PWD/local-observation/observations.sqlite" \
HOSPITALOS_OBSERVATION_INBOX="$PWD/local-observation/feed" \
PYTHONPATH=src:. python -m uvicorn services.api.hybrid_app:create_observation_app \
  --factory --host 127.0.0.1 --port 8000
```

Démarrer le cockpit dans un second terminal avec `cd web && npm ci && npm run dev`, puis ouvrir `/#/donnees` sur le serveur Vite local. Le journal est propre à cette instance. Le lanceur normal stateless reste disponible.

| Flux | Entrée et résultat |
|---|---|
| Origine complète | POST du `DynamicsRequest` sur `/hybrid/dynamics/shadow` ou dépôt d’un fichier JSON dans `feed/origins/`. L’en-tête HTTP `X-HospitalOS-Observation-Id` ou l’acquittement du fichier fournit l’épisode. |
| Fait ultérieur | POST d’une réalisation `event`, `execution` ou `deficit` sur `/hybrid/dynamics/observations/{episode_id}/receipts`. Pour la boîte locale, déposer `{"episode_id":"…","receipt":{…}}` dans `feed/receipts/`. |
| Publication de fichier | Écrire un temporaire puis le renommer atomiquement en `<sha256 des octets>.json` dans la bonne voie. Le serveur relève les deux voies toutes les cinq secondes. L’acquittement se trouve dans `feed/status/<journal_id>/<voie>/<nom>`. Un reçu peut précéder son origine. |
| Lecture cockpit | Le moniteur affiche jusqu’aux 20 dernières origines, l’établissement, l’heure de gel et les faits reçus. Les écarts d’événement portent sur les observations appariées. Le déficit réseau porte sur l’affectation effectivement exécutée, y compris le maintien. |

Une origine gelée une seconde après H0 peut évaluer prospectivement H1–H4 sur un horizon de quatre heures. Pour cela, il faut l’attestation des affectations réellement exécutées sur toute la garde et des totaux IDE/AS sur H1–H4 dans chaque unité. Le journal ne répartit pas au prorata une mesure de déficit couvrant H0–H4. Les mesures complètes sur une fenêtre déjà passée sont étiquetées rétrospectives. Les admissions, transports, nettoyages, renforts, disponibilités d’aval et charges ont leur propre exposition temporelle. Aucun bénéfice d’un plan non exécuté n’est étiqueté comme observé.

## Reproduction

```sh
PYTHONPATH=src:. python -m pytest -q -rs tests/hybrid tests/decision_support tests/operational
PYTHONPATH=src:. python scripts/evaluate_occupied_staffing.py --out /tmp/occupied-staffing.json
cd web && npm ci && npm test && npm run build
```

Le JSON de référence est `docs/decision_support/OCCUPIED_STAFFING_HOLDOUT.json`. Une revue indépendante a recalculé les coûts de 3 888 paires plan-unité des essais principal et de surcharge. Un contrôle sur navigateur mobile a vérifié l’acquisition serveur navigateur fermé, la persistance après redémarrage et la consultation en lecture seule. Le contrôle indépendant du raccord a aussi parcouru 140 cas HTTP. Sur les 130 classements, il retrouve 260 coûts de plans et 2 080 coûts horaires par unité. Les dix autres cas s’abstiennent devant des demandes futures concurrentes de priorité inconnue. Les trois suites locales totalisent 516 tests Python réussis et un contrôle de restauration ignoré faute d’archive restaurée. Les 76 tests du cockpit passent, ainsi que le typage Python strict sur 70 fichiers, le typage TypeScript et la construction du cockpit. Exécution Python locale 3.12, distincte de la CI distante prévue en 3.11. Aucun site hospitalier n’a alimenté cette qualification.
