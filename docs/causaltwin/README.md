# causaltwin : jumeau numérique causal pour toute entreprise et toute donnée

Statut : `PROTOTYPE_UNVALIDATED`. Recherche hors ligne. **Aucune donnée réelle n'a été traitée
dans ce dépôt**.

Code : `src/causaltwin/`. Tests : `tests/causal_twin/`. CI : `.github/workflows/causal-twin.yml`.

## En une phrase

On branche les données globales d'une entreprise (tables, séries, sources externes,
expériences A/B). On déclare ce qu'elles signifient causalement : leviers, résultats, graphe,
objectif. Le jumeau en tire :

- un environnement contrefactuel où des agents apprennent l'effet de leurs actions ;
- des jeux de post-entraînement vérifiables pour des laboratoires.

Le jumeau hospitalier (`hospitalos.twin`) devient un domaine parmi d'autres.

Ce que la chaîne garantit avant qu'un octet sorte de l'environnement du propriétaire :

1. **Prérequis de confidentialité** : pseudonymisation, suppression des identifiants directs,
   minimisation, remplacement des données internes sensibles (noms, libellés, ordres de
   grandeur, dates), audit des exports en échec fermé.
2. **Augmentation ancrée** : des futurs, des scénarios et des expériences que l'entreprise n'a
   jamais vécus, rattachés à son historique par un ancrage réglable et un rapport de support.
3. **Formats d'entraînement** directement chargeables : SFT conversationnel, RFT avec correcteur,
   DPO, épisodes multi-tours avec appels d'outils, découpage train/val/test et chaîne canari.
4. **Jumeau dynamique** : versions, rapport de dérive à chaque rafraîchissement, serveur HTTP
   d'environnement pour le RL en ligne.
5. **Environnement d'entreprise** : délais, irréversibilité et conséquences différées ;
   systèmes simulés (ERP, CRM, stock, comptabilité) ; gouvernance (rôle de l'agent, limites,
   approbations par des personnages non joueurs) ; plusieurs agents aux objectifs propres et
   aux vues partielles, qui partagent des leviers et échangent des messages ; invariants et
   jalons évalués sur le journal d'événements, exportés avec leur correcteur.

## Démarrage rapide

```bash
# démonstration commerce : vérité connue, chaîne complète (≈ 3 s)
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-retail --domain retail
```

```bash
# démonstration SaaS : attrition, coupe transversale
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-churn --domain churn
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-ops --domain retail_ops --lang fr
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-gov --domain retail_gov --lang fr
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-team --domain retail_team --lang fr
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-checks --domain retail_checks --lang fr
```

Sur ses propres données, il faut cinq étapes.

1. Brouillon de spec. L'outil devine le temps, l'entité et les types, et pose un graphe par
   défaut signalé comme tel.

   ```bash
   PYTHONPATH=src python -m causaltwin init --data ventes.csv --out spec.yaml \
       --actions promo,price --outcomes demand
   ```

2. Le propriétaire des données relit le graphe :
   - il retire les arêtes fausses ;
   - il déclare les confondeurs latents ;
   - il ajoute les expériences, les sources externes et les a priori.
3. La clé de pseudonymisation est fournie par l'environnement, jamais par un fichier du dépôt.

   ```bash
   export CAUSALTWIN_KEY="$(cat /chemin/vers/secret)"   # au moins 32 octets
   ```

4. Construction, validation et export :

   ```bash
   PYTHONPATH=src python -m causaltwin run --spec spec.yaml --workdir runs/mon-jumeau
   ```

5. Commandes séparées : `build`, `validate`, `export`. Options d'export :
   - `--qa`, `--hints`, `--preferences`, `--virtual-experiments`, `--transitions`,
     `--episodes` : nombre d'enregistrements ;
   - `--horizon` : horizon contrefactuel ; `--plan-horizon` : horizon du planificateur expert ;
   - `--variants` : variantes d'effets pour les préférences (`--no-epistemic` : a priori
     seulement) ;
   - `--anchor α` : ancrage historique des contextes augmentés ; `--jitter` : lissage des
     facteurs externes ;
   - `--scenarios a,b` : scénarios générés ; `--ood-scenarios c` : scénarios réservés au test
     hors distribution ;
   - `--shards N --jobs K` : génération par morceaux, en parallèle ;
   - `--row-level` : contextes tirés des lignes réelles pseudonymisées, seulement si la spec
     l'autorise ;
   - `--no-lab` : pas de formats laboratoire ; `--lang fr|en`.
6. Cycle de vie :

   ```bash
   # nouvelles données : nouvelle version, rapport de dérive, export
   PYTHONPATH=src python -m causaltwin refresh --spec spec.yaml --workdir runs/mon-jumeau \
       --export --fail-on-drift
   ```

   ```bash
   # environnement en ligne pour le RL (127.0.0.1 par défaut)
   CAUSALTWIN_SERVER_TOKEN=... PYTHONPATH=src python -m causaltwin serve \
       --spec spec.yaml --workdir runs/mon-jumeau --port 8765
   ```

   ```bash
   # notation des sorties d'un modèle sur les items RFT exportés
   PYTHONPATH=src python -m causaltwin score \
       --items runs/mon-jumeau/export/lab/rft.test.jsonl --predictions sorties.jsonl
   ```

   ```bash
   # interroger un modèle sur chaque item, puis le noter à côté des lignes de base
   # (reprise automatique ; --dry-run estime le coût sans rien envoyer)
   ANTHROPIC_API_KEY=... PYTHONPATH=src python -m causaltwin evaluate \
       --items runs/mon-jumeau/export/lab/rft.*.jsonl --model <identifiant> \
       --out runs/eval/<nom> --effort high --price-in <USD/M> --price-out <USD/M>
   ```

## Données acceptées (plug and play)

| Source | Lecture |
|---|---|
| CSV, TSV, TXT | séparateur détecté, décimales à virgule, oui/non, vrai/faux |
| JSON (liste ou colonnes), JSONL, NDJSON | bibliothèque standard |
| SQLite | `table` ou requête en lecture seule |
| Parquet, Feather, Excel | via pandas s'il est installé |
| DataFrame en mémoire (pandas, polars…) | `causaltwin.table.from_dataframe` |

Seuls la bibliothèque standard et numpy sont requis.

- **Panel** : entité × temps, au pas horaire, journalier, hebdomadaire, mensuel ou entier. Les
  trous valent NaN ; les doublons sont moyennés et comptés.
- **Coupe transversale** : une ligne par entité, sans colonne de temps.
- **Sources externes** (météo, prix, calendrier, macro…) : `external`, jointure à gauche sur des
  clés. Les clés doivent être uniques côté externe, et les lignes sans correspondance sont
  comptées dans le rapport.
- **Expériences** : `experiments`. L'expérience est un fichier à part, ou des lignes de la table
  principale marquées par une colonne. Elle donne l'action, ses deux niveaux, la colonne de bras
  et le résultat. Une expérience randomisée identifie l'effet ; une expérience non randomisée est
  rapportée, sans servir à identifier.

## La spécification

Exemple : `src/causaltwin/demo.py`, qui écrit `spec.json`.

```yaml
name: retail
data: ventes.csv
time: date
freq: D
entity: store_id
variables:
  - {name: promo, role: action, type: binary, cost: 40, default: 0}
  - {name: price, role: action, levels: [8, 9, 10, 11, 12], default: 10}
  - {name: demand, role: outcome, type: count}
  - {name: temperature, role: exogenous}
  - {name: region, role: covariate, type: categorical}
  - {name: shock, role: latent}          # non observé, déclaré pour l'identification
edges:
  - {source: promo, target: demand}
  - {source: demand, target: demand, lag: 1}
  - {source: shock, target: demand}
  - {source: shock, target: promo}       # le gérant anticipe les afflux
  - {source: price, target: demand, prior: [-4, -1]}   # utilisé seulement si non identifié
objective:
  terms:
    - {variables: [price, demand], weight: 1}
    - {variables: [demand], weight: -6}
experiments:
  - {name: test_promo, action: promo, outcome: demand, source: test_promo.csv, assignment: arm}
external:
  - {path: meteo.csv, on: [date, region]}
privacy:
  k_min: 5
  allow_row_level_export: false
  alias_categories: [region]        # libellés → region_1, region_2… (ordre fixé par la clé)
  aliases:                          # noms internes → noms publics
    price: {alias: lever_b, description: indice tarifaire}
    test_promo: exp_1
  public_name: client_x             # remplace le nom (et la description) du jumeau
  mask: [demand, price]             # grandeurs ramenées à un indice (moyenne |x| = 100)
  normalize_reward: false
  shift_periods: weekday            # dates décalées par la clé, jour de semaine conservé
  max_anchor: 0.5
scenarios:
  - {name: canicule, weight: 0.5, drivers: [{variable: temperature, shift: 6}]}
  - {name: volatilite, weight: 0.5, noise_scale: 1.5}
  - {name: promo_affaiblie, weight: 0.5, effects: [{source: promo, target: demand, scale: 0.5}]}
dynamics:                           # couche d'événements (facultative, voir plus bas)
  levers:
    price: {delay: 1, switch_cost: 15}          # appliqué le lendemain, chaque changement coûte
    promo: {irreversible: true, commit: 3}      # une promotion lancée tient 3 jours
  rules:
    - {name: rupture, variable: demand, threshold: 55, delay: 2, cost: 250, lock: [promo],
       duration: 3, cancel_if_cleared: true, announce: true}
  preview_budget: 3                 # simulations d'anticipation par épisode
  preview_cost: 5
```

Rôles :

| Rôle | Sens |
|---|---|
| `action` | levier qu'un agent fixe |
| `outcome`, `state` | endogène, avec une équation structurelle |
| `exogenous` | facteur externe, pris dans les données, jamais modélisé |
| `covariate` | statique par entité |
| `latent` | confondeur non observé ; peut avoir une dynamique latent → latent |
| `id`, `ignore` | hors modèle |

Le validateur liste tous les problèmes d'un coup :

- variables inconnues ;
- arête vers un facteur externe ;
- cycle contemporain ;
- latent dans l'objectif ;
- expérience mal formée ;
- retard sans axe de temps.

## Identification : d'où vient chaque effet

Chaque coefficient d'action porte une étiquette, reprise dans tous les rapports et dans chaque
enregistrement exporté.

| Étiquette | Condition | Traitement |
|---|---|---|
| `experiment` | expérience randomisée sur l'arête | Coefficient calé par dichotomie pour que le jumeau reproduise l'effet expérimental, médiateurs compris ; les autres coefficients sont réajustés à coefficient fixé. |
| `adjustment` | aucun latent n'est à la fois parent du résultat et ancêtre du parent (graphe déroulé dans le temps, ancêtres latents compris) | La régression du résultat sur ses parents identifie le mécanisme, **sous le graphe déclaré**. |
| `assumed` | comme `adjustment`, mais le graphe est le brouillon par défaut | Hypothèse d'absence de confusion **non revue**, signalée partout. |
| `prior` | confondu, avec un intervalle déclaré | Milieu de l'intervalle ; l'environnement augmenté tire dans l'intervalle à chaque épisode. |
| `unidentified` | confondu, sans expérience ni a priori | Coefficient observationnel gardé mais signalé, **exclu** des exports vérifiables par défaut. |

Le critère de confusion suit les ancêtres latents. Un choc persistant L[t−1] → L[t] confond la
demande retardée y[t−1] dans l'équation de y[t]. Un choc i.i.d. ne la confond pas. Tous ces
cas sont testés.

## Contrefactuels et environnement

- **Équations** :
  - continues et comptages : ridge sur variables standardisées, erreurs types robustes par
    grappe (entité) ;
  - binaires : logistique L2 ;
  - catégorielles en parent : indicatrices.
- **Abduction, action, prédiction** :
  - les résidus linéaires sont exacts ; un rejeu factuel reproduit les données à 1e-8 près
    (testé) ;
  - pour un binaire, U est tiré dans l'intervalle compatible avec l'observation (hypothèse de
    monotonie). La probabilité contrefactuelle s'obtient en forme close.
- **`TwinEnv`** suit le contrat `Simulator` : `reset`, `step`, `clone` (branches à nombres
  aléatoires communs), `render`, `default_action`. Deux modes :
  - `replay` : l'histoire réelle pseudonymisée d'une entité, avec ses termes abductés.
  - `augmented` : des futurs nouveaux.
    - Résidus par blocs, ou gaussiens de covariance ajustée, ce qui ne réutilise aucune ligne.
    - Facteurs externes d'une autre entité.
    - Effets « prior » tirés dans leur intervalle.
    - Préchauffage simulé, qui cache l'état initial réel.
- **Variables pré-décision** : celles qu'aucune action de la période ne peut affecter (par
  exemple l'usage avant l'offre de remise) sont réalisées et affichées avant la décision.
- **Récompense** : l'objectif de la spec moins le coût des actions. Un résultat binaire compte par
  sa probabilité : même espérance, variance plus faible.
- **Interface texte pour agents LLM** : `render(state)` donne l'état, les facteurs externes, les
  actions permises en JSON et l'objectif. `parse_action(texte, state)` lit un objet JSON ou un
  indice et le ramène à la grille ; un levier omis garde son niveau courant (son niveau par
  défaut sans état).
- **Interface outils** (`agentic.py`) : une fonction `set_levers` dont les paramètres sont les
  leviers et leurs niveaux permis (énumérations JSON Schema). `parse_tool_call` accepte un appel
  au format chat-completions, `{name, arguments}` ou l'objet d'arguments.

## Couche d'événements : délais, irréversibilité, conséquences différées

Section `dynamics` de la spec, facultative. Quand elle est présente, `make_envs` construit un
`EventTwinEnv` (`dynamics.py`) : la dynamique causale du jumeau ne change pas, mais ce qui sépare
une décision de ses effets dans une entreprise est simulé.

| Élément | Paramètres | Effet dans l'épisode |
|---|---|---|
| Délai de mise en œuvre | `levers.<levier>.delay` | décidé en t, appliqué en t + délai ; les changements en cours arrivent dans l'ordre |
| Coût de changement | `switch_cost` | chaque changement du niveau appliqué coûte (mise en place, réparation, communication) |
| Irréversibilité | `irreversible`, `commit` | un niveau autre que le défaut, une fois appliqué, reste `commit` périodes (0 : jusqu'à la fin) ; les décisions qui le retireraient ne sont pas permises et les changements encore en cours sur ce levier sont annulés |
| Règle différée | `rules[]` : `variable`, `threshold`, `above`, `delay`, `cost`, `lock`, `duration` | quand une variable observée franchit le seuil, l'événement survient `delay` périodes plus tard : un coût, des leviers gelés `duration` périodes, un message ; une fois par franchissement |
| Réparation à temps | `cancel_if_cleared` | l'événement est évité si la condition a cessé la période précédente |
| Alerte | `announce` | l'agent est prévenu dès que l'événement est programmé |
| Règle cachée | `hidden` | non décrite à l'agent : il l'apprend par ses conséquences |
| Anticipation | `preview_budget`, `preview_cost` | `preview(state, action)` projette le retour de l'action puis « ne rien changer » sur des branches où le bruit futur est tiré à nouveau, dans un budget et à un coût |

- **Une file d'événements déterministe**, ordonnée par (période, nature, séquence) : dans une
  période, les conséquences passent avant les changements de leviers. Les événements de la
  période t sont traités à la fin du pas t − 1, donc l'agent les voit avant de décider en t.
  Même graine et mêmes actions donnent le même épisode ; un clone continue le même futur, si bien
  que les retours contrefactuels par action restent exacts.
- **Rien n'échappe à l'horizon** : les conséquences déjà déclenchées mais dues après la fin de
  l'épisode sont imputées à la dernière récompense. Repousser un coût au-delà de l'horizon ne paie
  jamais.
- **« Ne rien changer »** devient garder les décisions en cours (et non revenir au défaut) ; les
  actions affichées sont les actions permises.
- **Anticipation** : les branches tirent à nouveau le bruit de toutes les équations à partir de la
  période courante, indépendamment du futur réalisé (une prévision, pas une fuite). Les mêmes
  branches servent pour toutes les actions d'un état (comparaison appariée). Les facteurs
  externes gardent leur trajectoire (calendrier, météo comme prévue). Vérifier avant d'agir
  devient un choix que l'agent apprend à doser.
- **Rejeu** : la politique observée anticipe les délais (elle décide au niveau que le relevé
  montre à l'arrivée du changement) ; les leviers gelés gardent leur décision.
- **Ce qui l'utilise** : décisions, indices SDPO, préférences, trajectoires, transitions (avec les
  événements dans l'observation suivante), épisodes outillés et serveur (`POST /preview`). Les
  questions causales et les expériences virtuelles gardent la sémantique à un pas du jumeau
  (`plain()`).
- **Confidentialité** : seuils masqués avec leur variable, coûts suivant le facteur de récompense,
  leviers et variables renommés ; dans les messages, les noms internes sont remplacés mot à mot
  par leurs alias. Les noms de règles et les messages sont affichés tels quels : n'y mettez ni
  grandeur masquée ni nom interne composé.

Démo commerce (graine 0, 200 épisodes augmentés de 14 jours, mêmes graines pour les trois
politiques) :

| Politique | Retour moyen | Ruptures subies par épisode |
|---|---|---|
| observée | 1 654 | 0,31 |
| « ne rien changer » | 1 793 | 0,005 |
| planificateur expert (retours contrefactuels sur 3 pas, information privilégiée) | 2 535 | 0,02 |

Sous la politique observée, une rupture est programmée 0,67 fois par épisode : évitée 0,33
fois (la demande retombe), survenue 0,23 fois, imputée en fin d'épisode 0,08 fois. L'écart avec
l'expert est le signal qu'apprend un agent : anticiper le délai du prix, ne pas lancer une
promotion engagée quand la demande frôle le seuil.

Où se situe cette couche parmi les briques d'un environnement d'entreprise complet :
[`ARCHITECTURE.md`](ARCHITECTURE.md).

## Systèmes simulés : ERP, CRM, stock, comptabilité

Section `systems` de la spec, facultative (elle demande une colonne de temps). Quand elle est
présente, `make_envs` construit un `SystemsEnv` (`systems.py`), qui étend la couche
d'événements. Le jumeau répond à « que fait le marché ? » (demande, attrition) ; les systèmes
répondent à « que fait l'entreprise de cette demande ? », dans des logiciels que l'agent opère.

| Type | Paramètres | Rôle |
|---|---|---|
| `levers` | `levers` | porte des leviers causaux (tarifs dans un ERP, campagnes dans un CRM) ; une décision passe par le système qui la porte et atteint le jumeau avec les délais et engagements de la couche d'événements |
| `inventory` | `consumes`, `order`, `order_levels`, `lead_time`, `initial`, `capacity`, `unit_cost`, `order_cost`, `holding_cost`, `salvage`, `stockout_lock`, `stockout_duration`, `stockout_message` | un stock consommé par une variable de résultat : ventes = min(demande, stock), le reste est perdu ; les commandes arrivent après `lead_time`, dans la limite de `capacity` (le surplus est refusé et signalé) ; une rupture gèle des leviers d'autres systèmes et prévient l'agent |
| `ledger` | — | les comptes de chaque période : objectif sur les ventes, coûts d'actions, commandes, stockage, objectif perdu en rupture, événements, net ; valorisation du stock restant en fin d'épisode |

- **Propagation entre systèmes** par l'état partagé et la file d'événements : une campagne du
  CRM fait monter la demande du jumeau, la demande vide le stock, la rupture gèle le CRM et
  apparaît dans la comptabilité comme objectif perdu.
- **Le jumeau ne change pas** : la demande reste celle du marché (ses effets retardés compris) ;
  seuls les ventes et les comptes dépendent des systèmes. L'objectif est calculé sur les ventes ;
  commandes (`order_cost` par commande, `unit_cost` par unité) et stockage (`holding_cost` par
  unité et période) sont des charges au fil de l'eau ; le stock restant (en main et en transit)
  est valorisé au coût unitaire à la fin de l'épisode (`salvage`).
- **Fenêtres tronquées** : un retour sur quelques périodes (retours contrefactuels, anticipation,
  planificateurs) ajoute la valeur du stock laissé à la fin de la fenêtre, comme la fin
  d'épisode (`terminal_value`). Sans elle, une fenêtre courte compte ce que coûte une commande et
  jamais ce qu'elle achète. La fenêtre doit aussi couvrir le délai de livraison + 1, sinon le
  bénéfice d'une commande tombe hors de la fenêtre : `episodes` avertit quand l'horizon ne couvre
  pas le plus long délai.
- **Leviers opérationnels** : la quantité commandée entre dans la grille des décisions mais n'est
  pas une variable du jumeau. Elle est momentanée (« ne rien changer » = ne rien commander), absente
  des équations, des questions causales et des expériences virtuelles (`plain()`). Faute de
  commandes dans les données, la politique de référence `behaviour` commande selon une règle :
  remonter la position (stock en main et en transit) jusqu'à 1,2 × demande moyenne × (délai + 1).
- **Deux interfaces** : une décision par période (tous les leviers à la fois ; l'outil
  `set_levers` indique le système de chaque levier) ou des **outils par système**
  (`system_tools`, `ToolSession`, `POST /tool`) : `<système>_view` (état du système),
  `<système>_set` (préparer de nouveaux niveaux dans le système qui porte les leviers),
  `<système>_order` (préparer une commande), puis `end_period` applique ce qui a été préparé ; un
  levier non préparé garde sa décision, sans commande préparée rien n'est commandé. Un levier
  qu'un système ne porte pas, un niveau non proposé ou un levier gelé sont refusés avec leur
  motif.
- **Ce que voit l'agent** : un bloc « Systèmes » dans le rendu (leviers en vigueur et changements
  en cours, stock, livraisons attendues, dernière période, conditions de commande, comptes) et la
  même information structurée dans `observe()["systems"]`.
- **Confidentialité** : quantités (stock initial, capacité, niveaux de commande) masquées avec la
  variable consommée, coûts suivant le facteur de récompense ; leviers, variable consommée et
  leviers gelés renommés ; alias substitués dans les descriptions et les messages. Les noms des
  systèmes et du levier de commande sont affichés tels quels : n'y mettez pas de nom interne.

Démo `retail_ops` : les données du commerce opérées par un ERP (prix), un CRM (promotions), un
stock (commandes de 50, 100 ou 150 unités achetées 6 € l'unité, livrées en 2 jours, 30 € par
commande, 300 unités au plus, stockage 0,20 € par unité et jour, rupture : promotions gelées
2 jours) et une comptabilité. L'objectif devient le chiffre d'affaires sur les ventes ; l'achat
passe dans les commandes. La règle « rupture » de `retail`, qui imitait un stock, disparaît :
les ruptures viennent du stock lui-même.

Références (graine 0, 30 épisodes de 14 jours, horizon 3, 8 branches) :

| Politique | Retour moyen [IC 95 %] | Score normalisé | Regret par décision | Ruptures / épisode | Commandes / épisode |
|---|---|---|---|---|---|
| ne rien changer | 978 [976 ; 981] | 0 | 92 | 11,3 | 0 |
| politique observée (réassort par règle) | 1 836 [1 740 ; 1 928] | 0,50 | 120 | 1,4 | 11,3 |
| aléatoire | 67 [−426 ; 537] | −0,53 | 240 | 0,6 | 10,2 |
| planificateur par prévision | 2 653 [2 494 ; 2 806] | 0,97 | 6,6 | 1,4 | 8,0 |
| oracle | 2 711 [2 539 ; 2 870] | 1 | 0 | 1,7 | 8,0 |

Lecture : sans commande, le stock initial s'épuise en trois jours et 11 jours sur 14 sont en
rupture. La règle de réassort évite la plupart des ruptures, mais commande plus souvent
(11,3 commandes contre 8,0) et garde les prix et promotions observés. Les planificateurs
commandent moins souvent et subissent encore 1,4 à 1,7 rupture par épisode, réparties sur tout
l'épisode : même l'oracle préfère une rupture ponctuelle à un stock de sécurité permanent. L'écart entre
prévision et oracle (0,97) est plus grand que sur `retail` (0,99) : avec un stock, le bruit de la
demande compte. Avec un horizon de 2, plus court que le délai + 1, l'oracle ne commande jamais
et tombe à 754 [664 ; 849], sous « ne rien changer » : le regret et le score normalisé ne valent
que pour un horizon qui couvre les délais (`episodes` l'écrit dans `report.json`, champ
`settings.warnings`). Une exécution complète d'un modèle sur ces épisodes est estimée à
630 appels et environ 41 USD (mêmes hypothèses que pour `retail`) ; aucun modèle n'a encore été
mesuré.

## Gouvernance : rôles, droits, approbations

Section `governance` de la spec, facultative. Elle s'ajoute à la couche d'événements :
`make_envs` construit au moins un `EventTwinEnv` dès qu'elle est présente (un `SystemsEnv` avec
des systèmes).

```yaml
governance:
  role: gerant                          # le rôle tenu par l'agent
  roles:
    - name: gerant
      levers: [price, promo, commande]  # refus par défaut ; "*" pour tous les leviers
      limits:
        price: {min: 9, max: 11, max_step: 1}
  actors:
    - name: direction_regionale
      refuse_if: [{variable: stock, threshold: 60, above: false}]
      quota: 2
      approve_rate: 0.8
  approvals:
    - {lever: promo, above: 0.5, approver: direction_regionale, delay: 1}
```

- **Droits (RBAC)** : un rôle liste les leviers qu'il peut changer, refus par défaut. Un levier
  hors du rôle garde sa décision.
- **Limites (ABAC)** : par levier, `min`, `max` et `max_step` (plus grand écart à la décision en
  cours ; pas pour une commande, décidée à nouveau chaque période : la limiter par `max`).
  Garder la décision en cours reste permis, même hors des limites : une limite porte sur les
  changements.
- **Approbations** : un changement au-dessus de `above` (ou au-dessous de `below` ; sans seuil,
  tout changement) devient une demande. Le levier garde sa décision et reste gelé jusqu'à la
  réponse, `delay` périodes plus tard (0 : réponse immédiate). Accordé, le changement suit le
  délai propre du levier ; une commande accordée est passée à la période de l'accord. Une
  demande sans réponse à la fin de l'épisode est journalisée (`unanswered`), sans coût. Une
  règle par levier.
- **Personnages non joueurs** (`actors`) : un personnage refuse si l'une de ses conditions tient
  à la dernière période observée (une variable observée, ou le nom d'un stock : unités
  disponibles) ou si son quota d'accords par épisode est atteint ; sinon il accorde avec la
  probabilité `approve_rate`. Avec `hidden: true`, ses critères ne sont pas décrits : l'agent
  les apprend de ses réponses. Messages d'accord et de refus facultatifs.
- **Exactitude contrefactuelle** : les tirages des personnages sont fixés par épisode (un par
  règle d'approbation et période de réponse) et partagés par les clones. Une même demande à la
  même période reçoit la même réponse dans toutes les branches : retours contrefactuels,
  regret et oracle restent exacts. Les branches de prévision (`preview`, planificateur
  `forecast`) les tirent à nouveau à partir de la période courante, comme le bruit du jumeau :
  un planificateur ne connaît pas les réponses à venir.
- **Ce que voit l'agent** : un bloc « Gouvernance » dans le rendu (rôle, leviers modifiables et
  niveaux permis, règles d'approbation, critères des personnages non cachés, demandes en
  attente), les réponses parmi les événements, `observe()["governance"]` (demandes en attente,
  accords restants). La liste des actions possibles ne contient que des actions permises. Une
  action interdite est refusée avec son motif, par exemple « price = 12 : hors des limites du
  rôle gerant (9, 10, 11) », dans `step`, dans les outils et par le serveur (400).
- **Outils par système** : seuls les leviers que le rôle peut changer apparaissent, avec les
  niveaux permis ; la vue d'un système donne les niveaux permis et la demande en attente.
- **Références et rapport** : `behaviour` est rendue faisable (un changement interdit est ramené
  au niveau permis le plus proche) ; `random`, `forecast` et `oracle` choisissent parmi les
  actions permises. Le rapport d'`episodes` ajoute un tableau « Gouvernance » : demandes,
  accords, refus par motif (condition, quota, hasard), demandes sans réponse. L'horizon doit
  couvrir délai de réponse + délai du levier + 1, ce que vérifie l'avertissement d'`episodes`.
- **Confidentialité** : limites et seuils masqués avec leur levier (une commande avec la variable
  qu'elle réapprovisionne), seuils des conditions avec leur variable ; leviers, variables, rôles
  et personnages renommés par les alias, alias substitués dans les descriptions et messages.
  Un rôle ou un personnage nommé d'après une personne doit recevoir un alias
  (`privacy.aliases`) : l'audit ne peut pas savoir qu'un nom de la spec désigne une personne.

Démo `retail_gov` : `retail_ops` opérée par un gérant. Il fixe le prix entre 9 et 11 € (la
grille va de 8 à 12 €), au plus 1 € par décision. Une promotion demande l'accord de la direction
régionale, qui répond le lendemain : elle refuse sous 60 unités en stock, accorde au plus deux
fois par épisode et, sinon, quatre fois sur cinq. Une commande de plus de 100 unités demande
l'accord du contrôle de gestion, qui répond le lendemain et refuse au-delà de 90 unités en
stock.

Références (graine 0, 30 épisodes de 14 jours, horizon 4 = réponse + livraison + 1, 8
branches), à côté de `retail_ops` sur les mêmes épisodes et le même horizon :

| Politique | `retail_ops` | `retail_gov` [IC 95 %] | Demandes / ép. | Refus / ép. (condition / quota / hasard) | Ruptures / ép. |
|---|---|---|---|---|---|
| ne rien changer | 978 | 979 [976 ; 981] | 0 | 0 | 11,4 |
| politique observée | 1 836 | 1 878 [1 778 ; 1 977] | 3,1 | 2,1 (1,9 / 0,07 / 0,17) | 0,2 |
| aléatoire | 67 | 1 555 [1 345 ; 1 738] | 6,1 | 2,8 (2,7 / 0,03 / 0,10) | 1,1 |
| planificateur par prévision | 2 667 | 2 475 [2 344 ; 2 608] | 1,4 | 0,57 (0,37 / 0 / 0,20) | 0,07 |
| oracle | 2 678 | 2 454 [2 319 ; 2 578] | 0,83 | 0 | 0,1 |

Lecture :

- **La gouvernance coûte aux bonnes politiques** : −8 % pour l'oracle (2 678 → 2 454), −7 %
  pour le planificateur. Les prix sont bornés, les promotions arrivent un jour plus tard et
  sont refusées quand le stock est bas.
- **Elle protège des mauvaises** : la politique aléatoire passe de 67 à 1 555 (ni prix extrêmes
  ni grosse commande sans accord) ; la politique observée gagne un peu et subit moins de
  ruptures (1,4 → 0,2 par épisode), parce que ses promotions sont refusées quand le stock est
  bas.
- **Ce qu'il faut apprendre** : l'oracle ne demande que ce qui sera accordé (0,83 demande par
  épisode, aucun refus), car il connaît les tirages réalisés. Le planificateur par prévision,
  qui ne les connaît pas, essuie 0,57 refus par épisode, dont 0,20 au hasard. Un agent doit
  apprendre les critères des personnages (constituer du stock avant de demander une
  promotion), leur délai et le quota.
- **Le planificateur dépasse légèrement l'oracle** (score 1,01) : l'oracle choisit à chaque
  période la meilleure action sur 4 périodes, suivie de « ne rien changer », sur le futur
  réalisé. Ce n'est pas l'optimum de l'épisode entier, et une suite de choix myopes peut faire
  moins bien qu'une autre. Le regret par décision reste exact pour cette définition.

## Plusieurs agents : objectifs propres, vues partielles, arbitrage

Section `multiagent` de la spec, facultative (module `multiagent.py`). Plusieurs agents pilotent
le même jumeau : chacun décide ses leviers, sous son propre rôle de gouvernance, voit une partie
de l'état et poursuit son propre objectif. Ils peuvent s'envoyer de courts messages.

```yaml
multiagent:
  max_messages: 2            # par agent et par période
  max_chars: 300             # par message
  agents:                    # l'ordre fixe la priorité sur un levier partagé
    - name: commercial
      role: commercial       # un rôle de governance.roles (vide : ses leviers, sans limite)
      levers: [price, promo]
      observe: [demand, temperature, week_end, erp, crm]   # vide : tout
      objective:
        team: 0              # poids de la récompense commune
        ledger: {objective: 1, action_costs: -1}           # lignes de la comptabilité
    - name: approvisionnement
      role: approvisionnement
      levers: [commande]
      observe: [demand, week_end, stock]
      objective:
        team: 0
        ledger: {orders: -1, holding: -1, lost_objective: -1, salvage: 1}
```

- **Une période** :
  1. chaque agent reçoit sa vue : l'état restreint à ce qu'il observe, les niveaux que ses
     leviers peuvent prendre maintenant, les messages qui lui sont adressés et l'arbitrage de la
     période précédente ;
  2. chaque agent répond par les niveaux de ses leviers (un levier omis garde sa décision) et
     jusqu'à `max_messages` messages ;
  3. les décisions sont combinées, puis le jumeau avance d'un pas (événements, gouvernance,
     systèmes, comme pour un agent seul) ;
  4. chaque agent reçoit sa récompense ; les messages arrivent à la période suivante.
- **Vues partielles** : `observe` liste des variables et des systèmes ; l'agent voit en plus ses
  propres leviers. Tout le reste est filtré : état, facteurs externes, règles, leviers en
  transit ou gelés, systèmes, personnages non joueurs. Un message d'événement n'est montré qu'à
  un agent qui voit l'un de ses sujets. Par exemple, « price = 11 désormais appliqué » ne
  concerne que le prix. Une rupture concerne le stock, la commande et les promotions qu'elle
  gèle.
- **Rôles** : chaque agent agit dans les limites de son rôle. Un agent sans rôle peut changer
  tous ses leviers, sans limite. `governance.role` doit rester vide. Une décision hors des
  droits est refusée avec son motif, qui nomme l'agent.
- **Arbitrage** : un levier garde sa décision tant qu'aucun des agents qui le décident ne la
  change. Quand plusieurs agents changent différemment un levier partagé, le premier listé
  l'emporte. Les autres en sont informés à la période suivante, par exemple « price : tu
  demandais 9, commercial a décidé 11 (il passe en premier) ». Un levier qu'aucun agent ne
  décide garde sa décision.
- **Récompenses** :
  - la récompense d'équipe est celle de l'environnement ;
  - celle d'un agent vaut `team` × récompense d'équipe, plus ses termes d'objectif sur les
    variables réalisées, plus les poids des lignes de la comptabilité de la période (les
    charges y sont positives : leur donner un poids négatif), moins le coût de ses propres
    leviers avec `lever_costs` ;
  - en fin de fenêtre, la valeur du stock restant revient à l'agent en proportion de
    `team` + poids `salvage` + poids `net`.
- **Notation** (sur le futur réalisé, jamais montrée) :
  - regret d'équipe : meilleur retour contrefactuel parmi les actions conjointes que les agents
    peuvent atteindre, moins celui de l'action combinée ;
  - regret unilatéral de chaque agent : son meilleur retour parmi ses propres options, les
    décisions des autres agents fixées (arbitrage compris), moins celui de sa décision.

  Les deux suivent la fenêtre contrefactuelle d'`episodes` (horizon, puis « ne rien changer »)
  et restent exacts : nombres aléatoires communs, tirages des personnages partagés.
- **Politiques de référence** (mêmes graines) :

  | Nom | Ce qu'elle fait |
  |---|---|
  | `keep`, `behaviour`, `random` | comme dans `episodes` ; `behaviour` est répartie par levier et rendue faisable pour chaque rôle ; `random` tire, pour chaque agent, parmi ses options |
  | `forecast_self` | chaque agent joue sa meilleure réponse à « les autres gardent leurs décisions », selon son propre objectif, sur les branches de prévision : décentralisé, sans concertation |
  | `forecast_team` | un planificateur central sur les mêmes branches (récompense d'équipe), son plan réparti par levier |
  | `oracle` | le meilleur retour d'équipe sur le futur réalisé (information privilégiée) |

  `forecast_team` − `forecast_self` mesure le **prix de la décentralisation** (un prix de
  l'anarchie) sur ce jumeau. Les deux disposent de la même information ; l'écart cumule les
  objectifs partiels et l'absence de coordination, sans les séparer.
- **Agents modèles** : sans état, comme dans `episodes`, avec un appel par agent et par période.
  Chaque appel porte les instructions de l'agent (son rôle, ses leviers, les autres agents,
  l'ordre de priorité, son objectif, le format des messages) et sa vue. Il porte aussi ses
  dernières périodes et, dans la période, le motif d'un refus. La réponse se termine par un
  objet JSON : `{"price": 11, "promo": 1, "messages": [{"to": "approvisionnement", "text": "…"}]}`
  (`"to": "all"` pour tous). Une réponse illisible ou interdite est redemandée une fois, puis
  l'agent garde ses décisions pour la période. Les messages sont ramenés à une ligne et coupés à
  `max_chars`. L'anticipation de la couche d'événements n'est pas offerte dans ce mode.
- **Ligne de commande** :

  ```bash
  # politiques de référence seules
  python -m causaltwin multi --spec <spec> --workdir <workdir> --demo-key --out runs/multi \
    --model none --n-episodes 30 --length 14 --regret-horizon 4 --plan-horizon 4 --lang fr
  # le modèle joue l'approvisionnement, le commercial suit forecast_self
  python -m causaltwin multi ... --model <identifiant> --agents approvisionnement \
    --others forecast_self --dry-run --price-in <$> --price-out <$>
  ```

  Le rapport (`report.md`, en français) donne :
  - pour l'équipe : retour, score normalisé, regret par décision, conflits et messages par
    épisode ;
  - pour chaque agent : retour propre et regret unilatéral ;
  - le prix de la décentralisation et les demandes d'approbation ;
  - pour le modèle : protocole, jetons et coût.
- **Serveur** : `POST /multi/reset`, `POST /multi/observe` (la vue d'un agent),
  `POST /multi/step` (`decisions` et `messages` par agent). La réponse donne les récompenses,
  les arbitrages et la vue suivante de chaque agent. Le client remet chaque vue à son seul
  agent. Une session multi-agents refuse les routes à un agent, et inversement. `/spec` décrit
  les agents.
- **Export** : `multiagent_episodes.jsonl` contient un dialogue par agent et par épisode, avec
  les mêmes invites qu'un agent modèle. L'expert est le planificateur d'équipe sur le futur
  réalisé, son plan réparti par levier. Un agent qui change un levier l'annonce aux autres
  (« Je change : price → 11. »). Les agents d'un même épisode partagent le même découpage. Les
  dialogues rejoignent `lab/sft_chat` (source `multiagent_episodes`).
- **Confidentialité** : termes d'objectif masqués comme l'objectif ; noms d'agents, leviers,
  rôles, observations et descriptions renommés par les alias.

Démo `retail_team` : `retail_gov` pilotée par deux agents.
- Le **commercial** fixe le prix (9 à 11 €, au plus 1 € par décision) et les promotions. Il voit
  la demande, le calendrier, la météo, l'ERP et le CRM, pas le stock. Il est payé sur le
  chiffre d'affaires des ventes, moins le coût des promotions.
- L'**approvisionnement** commande. Il voit la demande, le calendrier et le stock, pas les prix
  ni les promotions. Il est payé sur les comptes du stock : moins les achats, le stockage et le
  chiffre d'affaires perdu en rupture, plus la valeur du stock restant.
- Aucun des deux n'est payé sur le résultat commun. Ils peuvent s'envoyer deux messages par
  jour. Les approbations sont celles de `retail_gov`.

Références (graine 0, 30 épisodes de 14 jours, horizon 4, 8 branches) :

| Politique | Retour d'équipe [IC 95 %] | Score | Regret d'équipe / décision | commercial : retour | approvisionnement : retour |
|---|---|---|---|---|---|
| ne rien changer | 978 [975 ; 981] | 0,00 | 178 | 1 000 | −3 585 |
| politique observée | 1 830 [1 722 ; 1 941] | 0,61 | 77 | 4 704 | −2 811 |
| aléatoire | 1 546 [1 386 ; 1 714] | 0,40 | 97 | 4 538 | −3 307 |
| chacun pour soi (prévision) | 2 195 [2 037 ; 2 341] | 0,87 | 20 | 4 652 | −2 407 |
| planificateur central (prévision) | 2 396 [2 242 ; 2 536] | 1,01 | 9 | 5 237 | −2 830 |
| oracle d'équipe | 2 385 [2 237 ; 2 524] | 1,00 | 0 | 5 169 | −2 771 |

Lecture :

- **Prix de la décentralisation : 201 [160 ; 243] par épisode**, soit 8,4 % du retour du
  planificateur central.
- **L'approvisionnement y gagne seul** (−2 407 contre −2 830) : il commande moins, donc achète et
  stocke moins.
- **Le commercial y perd aussi** (4 652 contre 5 237) : ses ventes butent sur un stock plus
  maigre, et il ne voit pas ce stock. Chacun optimise sa ligne de compte et l'équipe perd.
  C'est ce qu'un agent doit apprendre à corriger, en communiquant ou en tenant compte de
  l'autre.
- **L'oracle d'équipe ne maximise le retour d'aucun agent** : il maximise la somme des comptes de
  l'entreprise.

## Invariants et jalons : règles notées, étapes vérifiables, correcteur

Section `checks` de la spec, facultative (évaluation dans `dynamics.py`, notation dans
`checks.py`). Elle déclare ce qui ne doit jamais arriver et les étapes intermédiaires
attendues. Les deux sont évalués sur le journal d'événements pendant l'épisode, puis exportés
comme correcteur : pénalité, échec, crédit partiel par jalon.

```yaml
checks:
  in_reward: true            # les pénalités entrent dans la récompense (sinon : notation seule)
  show: true                 # l'agent voit les règles, leur état et ses infractions
  weights: {return: 1, milestones: 1}
  invariants:
    - name: jamais_de_rupture
      event: stockout:stock          # « type:sujet » ou {kind, name, above, below}
      penalty: 100                   # par infraction
    - name: stock_plafond
      condition: {variable: stock, threshold: 120}   # en fin de période
      penalty: 40
    - name: promo_anticipee          # pas d'engagement irréversible sans anticipation
      event: requested:promo
      requires: preview              # une simulation plus tôt dans la même période
      within: 0                      # ou dans les N périodes précédentes
      penalty: 30
    - name: pas_de_debordement
      event: overflow:stock
      fatal: true                    # une infraction fait échouer l'épisode
  milestones:
    - {name: commande_passee, event: ordered:stock, by: 4}
    - {name: livraison_recue, event: {kind: received, name: stock, above: 0},
       after: commande_passee, by: 6}
    - {name: reassort_regulier, event: ordered:stock, after: livraison_recue, by: 8, credit: 2}
```

- **Motifs d'événements** : un type du journal et, au besoin, son sujet et une borne sur sa
  grandeur (niveau d'un levier, unités d'un stock, coût). Types : `decided`, `applied`,
  `blocked`, `requested`, `approved`, `refused`, `unanswered` (sujet : un levier) ;
  `scheduled`, `fired`, `cancelled`, `charged_at_end` (une règle) ; `ordered`, `received`,
  `overflow`, `stockout` (un stock) ; `preview` (sans sujet).
- **Invariants** : exactement un motif ou une condition.
  - Motif : chaque entrée au-delà des `max` premières (0 par défaut : jamais) est une
    infraction. Avec `requires`, une entrée n'est une infraction que si aucune entrée du motif
    requis ne l'a précédée dans les `within` périodes.
  - Condition (une variable observée, ou un stock : unités disponibles) : chaque période dont
    l'état de fin la vérifie est une infraction.
  - Chaque infraction coûte `penalty`, imputée à la récompense de la période où elle est
    constatée si `in_reward`. Un invariant `fatal` fait échouer l'épisode à sa première
    infraction ; le jeu continue.
- **Jalons** : atteints à la première entrée du motif, ou à la première fin de période qui
  vérifie la condition, au plus tard à la période `by` (1 : la première) et seulement après le
  jalon `after`. Un jalon non atteint à son échéance, ou en fin d'épisode, est manqué. Score des
  jalons : crédit atteint / crédit total.
- **Ce que voit l'agent** (`show`) : le bloc « Règles notées » avec chaque règle, sa pénalité,
  l'échéance et l'état de chaque jalon. Il reçoit aussi un message à chaque infraction, jalon
  atteint ou manqué, et l'objectif rappelle la déduction des pénalités. Avec plusieurs agents,
  une règle et ses messages ne sont montrés qu'à l'agent qui voit leur sujet : la rupture à
  l'approvisionnement, la demande de promotion au commercial.
- **Résumé de fin d'épisode** (`check_summary`) : infractions par invariant, pénalités, échec et
  sa cause, période d'atteinte de chaque jalon, jalons manqués, score des jalons, retour noté.
  Le retour noté déduit chaque pénalité une fois : c'est le retour si `in_reward`, sinon le
  retour moins les pénalités.
- **Note d'épisode**, dans [0, 1] :
  - 0 si un invariant éliminatoire a été enfreint ;
  - sinon (w_r · s_r + w_m · s_m) / (w_r + w_m), où s_r est le retour noté normalisé entre
    « ne rien changer » (0) et l'oracle (1) sur le même épisode, borné à [0, 1], et s_m le score
    des jalons (w_m = 0 sans jalon).
- **Attribution du mérite** : le journal date chaque infraction et chaque jalon (entrées
  `violation`, `milestone`, `missed`) ; le regret par décision d'`episodes` reste exact,
  pénalités comprises quand elles sont dans la récompense. Les planificateurs de référence
  optimisent la récompense : avec `in_reward`, ils respectent donc les invariants à leur prix.
- **Rapports** : `episodes` et `multi` ajoutent une section « Invariants et jalons » : note,
  retour noté, part d'épisodes échoués, pénalités, score des jalons, puis infractions par
  invariant et part d'épisodes qui atteignent chaque jalon. Avec plusieurs agents, la note
  porte sur la conduite de l'équipe.
- **Serveur** : le pas qui termine l'épisode et `POST /close` portent `checks`, l'entrée du
  correcteur. C'est pour le harnais de notation ; l'agent ne reçoit que sa vue.
- **Export** : `episode_tasks.jsonl` donne des épisodes notables. Chaque tâche contient la
  graine, les instructions, les règles telles que le correcteur les lit et les retours notés de
  « ne rien changer » et de l'oracle sur cet épisode (le 0 et le 1 de la note). Elle porte aussi
  leurs résumés. `episode_grader.py` est le correcteur autonome, sans dépendance :
  `grade_episode(result, task)` recalcule échec, pénalités et score des jalons à partir des
  comptes bruts et des définitions de la tâche. Il ne fait confiance à aucun score calculé
  ailleurs. C'est la même source que la notation interne.
- **Confidentialité** : seuils des conditions et bornes des motifs masqués dans l'unité de leur
  sujet, pénalités remises à l'échelle de la récompense, sujets et descriptions renommés par les
  alias.

Démo `retail_checks` : `retail_gov` sous les règles ci-dessus. Références (graine 0,
30 épisodes de 14 jours, horizon 4, 8 branches) :

| Politique | Retour noté | Note [IC 95 %] | Épisodes échoués | Pénalités / ép. | Ruptures / ép. | Promotions sans anticipation / ép. | Jalons |
|---|---|---|---|---|---|---|---|
| ne rien changer | −173 | 0,00 [0,00 ; 0,00] | 0 % | 1 153 | 11,5 | 0,00 | 0,00 |
| politique observée | 1 744 | 0,86 [0,85 ; 0,88] | 0 % | 190 | 1,0 | 3,00 | 1,00 |
| aléatoire | 1 204 | 0,55 [0,42 ; 0,68] | 30 % | 452 | 1,1 | 3,07 | 1,00 |
| planificateur par prévision | 2 428 | 0,99 [0,98 ; 0,99] | 0 % | 34 | 0,03 | 0,77 | 1,00 |
| oracle | 2 492 | 1,00 [1,00 ; 1,00] | 0 % | 22 | 0,00 | 0,73 | 1,00 |

Lecture :

- **L'invariant éliminatoire sépare l'aléatoire** : 30 % de ses épisodes échouent sur une
  livraison refusée faute de place ; sa note tombe à 0,55 alors que son retour reste positif.
- **Les planificateurs paient l'anticipation** : ils n'utilisent pas la simulation et
  demandent une promotion sans elle 0,7 fois par épisode (30 € chaque fois). Un agent qui
  simule avant de demander (5 €) fait mieux que l'oracle sur ce point ; la note est bornée à 1.
- **Les jalons ne séparent ici que l'inaction** : toute politique qui commande franchit la
  chaîne de réassort. Ils donnent un crédit partiel vérifiable sur les longues trajectoires,
  pas une mesure de qualité à eux seuls ; la note les combine au retour noté.

## Augmentation ancrée dans l'historique

L'objectif : enrichir l'apprentissage (plus d'états, de régimes et d'expériences que l'histoire
n'en contient) sans perdre le lien avec ce que l'entreprise a réellement vécu.

| Mécanisme | Réglage | Ce qu'il fait |
|---|---|---|
| Ancrage | `--anchor α` ∈ [0, 1] | Termes exogènes = √α × termes abductés de la fenêtre réelle de l'entité + √(1 − α) × termes neufs (pour un binaire : l'uniforme historique avec probabilité α). Facteurs externes de l'entité elle-même avec probabilité α. α = 0 : futurs neufs ; α = 1 : l'histoire réelle, décisions simulées. |
| Lissage des facteurs | `--jitter` (part de l'écart-type, 0,1 par défaut) | Bootstrap lissé des facteurs externes et covariables continus : aucun contexte ne recopie le vecteur d'attributs d'une entité réelle. |
| Scénarios | `scenarios` de la spec | Décalage ou mise à l'échelle des facteurs externes, volatilité, effets stressés (`scale` ou `value`). Chaque enregistrement porte son scénario ; un scénario peut être réservé au test hors distribution. |
| Incertitude épistémique | par défaut pour les variantes | Coefficients des arêtes d'action tirés dans N(estimation, erreur type), en plus des intervalles a priori. Une préférence n'est gardée que si elle tient sous cette incertitude. |
| Expériences virtuelles | `virtual_experiments.jsonl` | Expériences randomisées équilibrées dans le jumeau : la réponse vérifiable est la différence de moyennes de la table affichée ; l'effet moyen vrai du jumeau et l'erreur type de Welch sont en métadonnées. |
| Transitions contrefactuelles | `transitions.jsonl` | Pour chaque état, toutes les actions avec récompense et observation suivante, à nombres aléatoires communs : données de RL hors ligne complètes. |

**Rapport d'ancrage** (`anchoring.json`, fiche d'environnement) : pour chaque variable endogène
et chaque action, part des valeurs synthétiques dans l'intervalle réel p1–p99, rapports des
moyennes et des écarts-types, autocorrélation d'ordre 1 sur des fenêtres de même longueur. Alerte
si la couverture passe sous 90 % ou si le rapport des écarts-types sort de [0,5 ; 2] (scénario
historique). Démo commerce : couverture de la demande 98 %, rapport des écarts-types 0,89.

## Validation

Le rapport `validation.md` comprend :

1. **Validation temporelle** : ajustement avant une coupure.
   - Erreur à un pas, comparée à la persistance et à la moyenne d'apprentissage.
   - Erreur d'une simulation libre.
   - Porte : battre la meilleure référence naïve sur chaque cible.
2. **Réfutations** des effets d'action, à la manière de DoWhy :
   - placebo par permutation dans l'entité, ou entre entités en coupe ;
   - cause commune aléatoire ;
   - stabilité sur sous-ensembles d'entités.
3. **Expérience contre observation** : un écart de plus de 2 erreurs types signale une confusion
   que le graphe n'aurait pas déclarée.

Leçon de la démo commerce : placebo et cause commune aléatoire **passent** alors que l'estimation
observationnelle de la promotion est biaisée de +3,3. Les réfutations ne détectent pas un
confondeur latent ; seule l'expérience le révèle (z = +4,4).

## Post-entraînement : ce qui est exporté

Répertoire `export/`. Chaque enregistrement porte `status: PROTOTYPE_UNVALIDATED`,
l'identification du chemin causal et la source du contexte.

| Fichier | Usage | Contenu |
|---|---|---|
| `causal_qa.jsonl` | RL à récompense vérifiable, évaluation | Questions numériques par niveau de Pearl (voir ci-dessous). |
| `sdpo_hints.jsonl` | SDPO, RL + autodistillation | `prompt` : ce que voit l'élève. `privileged` : retours contrefactuels de chaque action sur l'horizon, avantages, meilleure action, actions réussies, texte de retour. Réservé au professeur (`teacher_only_fields`). |
| `preferences.jsonl` | DPO et apparentés | Paire meilleure/pire action depuis le même état, à nombres aléatoires communs. Gardée seulement si l'ordre tient dans au moins 90 % des variantes d'effets tirées dans les a priori : on n'enseigne pas une préférence qui dépend d'un effet non identifié. |
| `trajectories.jsonl` | RL hors ligne, imitation | Déroulés des politiques de référence (défaut, comportement observé, aléatoire, myope), avec récompenses. |
| `virtual_experiments.jsonl` | RL vérifiable, littératie expérimentale | Voir l'augmentation ancrée. |
| `transitions.jsonl` | RL hors ligne | Voir l'augmentation ancrée. |
| `episodes_chat.jsonl` | Agents outillés | Épisodes multi-tours : observation, appel `set_levers` du planificateur expert (meilleur retour contrefactuel sur l'horizon de planification), résultat de l'outil (récompense, observation suivante). Le retour de la politique par défaut sur la même graine est noté. |
| `multiagent_episodes.jsonl` | Agents à plusieurs | Avec une section `multiagent` : un dialogue par agent et par épisode (vue partielle, réponse de l'expert d'équipe pour ses leviers, annonces aux autres agents). Les retours d'équipe et d'agent sont comparés à « ne rien changer ». |
| `episode_tasks.jsonl`, `episode_grader.py` | RL à récompense vérifiable sur épisodes | Avec une section `checks` : épisodes notables (graine, instructions, règles, retours notés de « ne rien changer » et de l'oracle) et leur correcteur autonome (voir « Invariants et jalons »). |
| `lab/` | Laboratoires | Formats d'entraînement par découpage (section suivante). |
| `anchoring.json` | Ancrage | Rapport de support. |
| `privacy_audit.json`, `prerequisites.json` | Conformité | Audit des exports et liste des prérequis. |
| `env_card.json`, `ENV_CARD.md` | Fiche d'environnement | Provenance (empreintes SHA-256, ni valeur ni nom de fichier), confidentialité, identification, scénarios, ancrage, prérequis, alertes de validation, limites. |
| `manifest.json` | Intégrité | Empreintes SHA-256 de tous les fichiers, chaîne canari. |

Questions de `causal_qa.jsonl` :

1. **Association** : réponse calculée exactement sur la table affichée. Un test la recalcule
   depuis le texte.
2. **Intervention** : effet moyen de do(action) sur les lignes affichées, dans le jumeau, avec la
   réponse naïve en métadonnée.
3. **Contrefactuel** : pour une ligne, abduction, action, prédiction. Pour un binaire, c'est la
   probabilité contrefactuelle.

Les niveaux 1 et 2 portent sur le **même échantillon** : l'agent doit apprendre que l'association
n'est pas l'effet. Sur la démo SaaS, la différence brute d'attrition entre comptes remisés et non
remisés est **positive** (les comptes à faible usage reçoivent la remise), alors que l'effet causal
est **négatif**.

**Contextes synthétiques par défaut.** Les questions, indices et préférences sont générés sur des
épisodes augmentés : bruit gaussien, préchauffage simulé, comportement observé reproduit. Les
lignes réelles pseudonymisées n'apparaissent qu'avec `--row-level` et
`privacy.allow_row_level_export: true`.

## Formats pour laboratoires frontières (`export/lab/`)

Chaque format est écrit par découpage : `train`, `val`, `test`, et `test_ood` pour les scénarios
réservés.

| Fichier | Format | Contenu |
|---|---|---|
| `sft_chat.<split>.jsonl` | `{"messages": [...]}`, plus `tools` pour les épisodes | Questions causales et expériences virtuelles avec un raisonnement **programmatique** (calculé par le jumeau, pas écrit par un modèle) terminé par `Answer: x` ; décisions (meilleure action) ; épisodes outillés. |
| `rft.<split>.jsonl` | `messages` + `reference_answer`, `tolerance`, `kind`, métadonnées | Pour le RL à récompense vérifiable (RFT, GRPO). Pour une décision : le retour de chaque action, qui donne une récompense dense (regret normalisé). |
| `grader.json`, `grader.py` | correcteur Python `grade(sample, item) -> [0, 1]` | Numérique : 1 dans la tolérance, puis décroissance linéaire jusqu'à 5 tolérances. Décision : (R(a) − R min) / (R max − R min). Le même code sert à `causaltwin score`. |
| `dpo_openai.<split>.jsonl` | `input.messages`, `preferred_output`, `non_preferred_output` | Préférences robustes. |
| `dpo_trl.<split>.jsonl` | `prompt`, `chosen`, `rejected` (conversationnel) | Les mêmes, au format TRL. |
| `*.meta.jsonl` | une ligne de métadonnées par ligne de données | id, découpage, groupe, scénario, niveau de Pearl, piège, difficulté, identification, canari. |
| `CANARY.txt` | chaîne canari | À exclure des corpus de pré-entraînement. |

- **Fichiers SFT et DPO stricts** : seuls les champs des fournisseurs ; les métadonnées vont
  dans le fichier `.meta.jsonl` aligné ligne à ligne. Les items RFT portent leurs métadonnées en
  ligne : le correcteur les lit, le modèle ne les voit pas.
- **Découpage par groupe de contexte** (hachage déterministe) : les trois questions posées sur une
  même table, ou un même épisode, ne sont jamais à cheval sur deux découpages. Dédoublonnage par
  empreinte du contenu.
- **Pièges** : une question d'intervention est marquée `trap` quand l'association de
  l'échantillon diffère de l'effet causal au-delà de la tolérance. `causaltwin score --baseline
  naive` mesure ce que perd un modèle qui confond corrélation et causalité.
- **Messages d'outils** : identifiants d'appel de 9 caractères alphanumériques, compatibles avec
  les conventions les plus strictes.
- **À vérifier** : ces formats suivent les conventions publiques des principales API de
  fine-tuning et de TRL au moment de l'écriture. Vérifier la documentation à jour du fournisseur
  avant tout téléversement.

## Mesurer un modèle : `evaluate` et plafond du contexte

`causaltwin evaluate` envoie chaque item RFT à un modèle, ajoute chaque réponse à
`predictions.jsonl` dès son arrivée (une exécution interrompue reprend là où elle s'est arrêtée ;
les erreurs sont redemandées) et écrit `report.json`, `report.md` et `graded.jsonl` (une ligne
par item pour l'analyse d'erreurs). Le modèle est toujours un argument : rien dans le code n'en
nomme un. Le dorsal fourni passe par le SDK officiel d'Anthropic (`pip install anthropic`, clé
dans `ANTHROPIC_API_KEY`), en flux continu, avec effort et réflexion adaptative explicites ; tout
appelable `messages -> Completion` est un dorsal, et les sorties d'un autre fournisseur se notent
avec `score --predictions`. Le repli automatique vers un autre modèle est désactivé par défaut :
une mesure doit venir du modèle nommé, et le modèle qui a répondu est enregistré.

Le rapport place le modèle à côté de trois lignes de base, avec des intervalles bootstrap à 95 %
(par item, et appariés pour les écarts) :

| Ligne de base | Réponse |
|---|---|
| `naive` | l'association de l'échantillon donnée comme effet causal |
| `default` | 0, et l'action par défaut pour les décisions |
| `context` | ce que les lignes affichées permettent avec le graphe déclaré (`answerability.py`) |

**Plafond du contexte.** Les réponses de rang 2 et 3 viennent du jumeau, ajusté sur toutes les
données et ses expériences ; la question n'affiche que 24 lignes. Chaque item numérique porte
donc `context_answer` (régression du résultat sur ses parents observés, moindres carrés ou
logistique ridge, effets propagés par les médiateurs observés, puis le même contraste ou la même
abduction que le jumeau) et `context_identifiable` (faux quand un parent de l'action absent de la
table atteint aussi le résultat : aucun ajustement sur la table ne retire ce biais). La
« fidélité au contexte » note les réponses du modèle contre `context_answer` : elle sépare
« calcule juste sur les données montrées » de « sait ce que les données ne montrent pas ».

Mesuré sur un jeu frais (graine 101, commerce + SaaS, 235 items dont 115 numériques et 120
décisions), sans aucun modèle :

| Groupe | n | naïf | défaut | plafond du contexte |
|---|---|---|---|---|
| association | 33 | 0 | 0 | 1,00 |
| expérience virtuelle | 14 | 0 | 0 | 1,00 |
| intervention identifiable depuis la table | 23 | 0,18 | 0,21 | 0,35 |
| intervention non identifiable (promotion, choc latent) | 11 | 0,34 | 0 | 0,44 |
| contrefactuel identifiable | 11 | 0 | 0 | 0,09 |
| contrefactuel non identifiable | 11 | 0 | 0 | 0,28 |
| probabilité contrefactuelle | 12 | 0,07 | 0,07 | 0,18 |
| décision (action par défaut) | 120 | 0,71 | 0,71 | — |
| **numérique** | 115 | 0,08 | 0,05 | **0,57** |

Lecture : seules les associations et les expériences virtuelles sont entièrement déterminées par
le prompt. Pour les interventions et surtout les contrefactuels, 24 lignes ne permettent pas
d'atteindre les tolérances (1 à 2 % pour un contrefactuel) : un score de modèle sur ces items se
lit par rapport au plafond, pas par rapport à 1. Les décisions ne donnent aucun effet dans le
prompt ; elles mesurent des a priori de domaine, pas une inférence. Pistes avant de publier un
banc : tolérances tirées de l'erreur type de l'estimateur sur l'échantillon montré, tables plus
grandes ou statistiques suffisantes, résultat d'expérience fourni dans le contexte quand l'effet
n'est identifié que par expérience.

**Reproduire ce jeu.** Les chiffres ci-dessus portent sur le jeu figé dont la concaténation des
fichiers `export/lab/rft.*.jsonl` (commerce puis SaaS) a l'empreinte SHA-256 `82b81a5758cda724…`.
Il se régénère à l'identique depuis le commit `26f9348` :

```bash
for d in retail churn; do
  PYTHONPATH=src python -m causaltwin demo --domain $d --workdir runs/eval/$d --seed 101 \
    --qa 12 --hints 60 --preferences 10 --trajectories 2 --virtual-experiments 4 \
    --transitions 5 --episodes 2 --repeats 3
done
cat runs/eval/*/export/lab/rft.*.jsonl > runs/eval/items.jsonl
```

Depuis la couche d'événements (`8be6d3b`), la démo commerce déclare des règles de
fonctionnement : la même commande donne les mêmes 175 items de questions, mais les 60 décisions du
commerce affichent ces règles et leurs retours en tiennent compte (empreinte `201122ca190011c6…`).
Pour comparer un modèle aux lignes de base ci-dessus, utiliser le jeu figé.

## Mesurer la conduite d'épisodes : `episodes`

`evaluate` mesure l'inférence causale question par question. `causaltwin episodes` mesure la
conduite dans le temps, là où la couche d'événements compte : anticiper un délai, ne pas
s'engager à tort, éviter une conséquence différée, dépenser le budget d'anticipation à bon
escient.

```bash
# politiques de référence seules (aucun modèle, aucun coût)
python -m causaltwin episodes --spec <spec> --workdir <workdir> --demo-key \
  --out runs/ep --model none --n-episodes 30 --length 14 --lang fr
# coût estimé, puis essai sur 2 épisodes, puis l'exécution complète (reprise automatique)
python -m causaltwin episodes ... --model <identifiant> --dry-run --price-in <$> --price-out <$>
python -m causaltwin episodes ... --model <identifiant> --limit 2
python -m causaltwin episodes ... --model <identifiant> --price-in <$> --price-out <$>
```

- **Mêmes épisodes pour tous** : graines tirées d'une suite propre à l'évaluation (distincte des
  tirages de l'export), réparties sur les scénarios. Même graine, même futur exogène : les écarts
  entre politiques sont appariés.
- **Politiques de référence** :

  | Nom | Ce qu'elle fait |
  |---|---|
  | `keep` | ne rien changer (les décisions en cours restent) |
  | `behaviour` | la politique observée, rendue faisable |
  | `random` | une action permise au hasard |
  | `forecast` | le meilleur retour espéré sur l'horizon de planification, estimé sur les branches de prévision (bruit futur tiré à nouveau, les mêmes branches que l'anticipation) : elle connaît le jumeau, pas le futur |
  | `oracle` | le meilleur retour contrefactuel sur le futur réalisé (information privilégiée) |

- **Mesures** : retour par épisode ; score normalisé (R − R_keep) / (R_oracle − R_keep) ; écarts
  appariés à `keep` et à `forecast` ; **regret par décision** (meilleur retour contrefactuel sur
  `--regret-horizon` périodes moins celui de l'action prise, sur le futur réalisé, calculé avant
  que l'agent agisse et jamais montré) ; part des décisions quasi optimales ; conséquences
  subies, évitées, anticipations utilisées ; protocole (appels, réponses refusées, replis) ;
  jetons et coût. Intervalles : bootstrap apparié sur les épisodes. Avec une section `checks`,
  chaque politique est aussi notée sur les invariants et les jalons (voir « Invariants et
  jalons »).
- **Agent modèle sans état** : chaque appel porte le rendu de l'état (règles, événements,
  changements en cours, leviers gelés, budget d'anticipation), les cinq dernières périodes et,
  dans la période, les projections demandées et le motif d'un refus. Aucun tour d'assistant
  n'est rejoué : le dorsal est celui d'`evaluate`. Le modèle répond par un objet JSON de leviers
  (un levier omis garde son niveau) ou par `{"preview": {...}}`. Une réponse illisible ou non
  permise est redemandée une fois avec le motif, puis l'agent garde ses décisions (compté comme
  repli).
- **Deux tâches** : par défaut, le modèle doit déduire les effets de l'historique et de ses a
  priori, puis planifier. `--disclose-effects` lui donne les effets identifiés (estimation,
  source d'identification, écart-type) : il ne reste qu'à planifier. L'écart entre les deux
  mesure ce que coûte l'apprentissage de la dynamique.
- **Confidentialité** : les invites quittent l'enclave ; la commande applique les mêmes prérequis
  que l'export (contextes synthétiques, ancrage borné).

Références sur la démo commerce (graine 0, 30 épisodes de 14 jours, horizon 3, 8 branches) :

| Politique | Retour moyen [IC 95 %] | Score normalisé | Regret par décision | Ruptures / épisode |
|---|---|---|---|---|
| ne rien changer | 1 832 [1 737 ; 1 937] | 0 | 81 | 0 |
| politique observée | 1 663 [1 585 ; 1 742] | −0,27 | 107 | 0,27 |
| aléatoire | 1 574 [1 485 ; 1 663] | −0,41 | 123 | 0,43 |
| planificateur par prévision | 2 454 [2 275 ; 2 622] | 0,99 | 0,5 | 0 |
| oracle | 2 459 [2 282 ; 2 632] | 1 | 0 | 0 |

Le planificateur par prévision atteint presque l'oracle : sur cette démo, le futur aléatoire
n'est pas la difficulté. La difficulté, pour un agent, est de connaître les effets et les règles,
ce que `forecast` reçoit gratuitement. Une exécution complète d'un modèle sur ces 30 épisodes est
estimée à environ 630 appels et 40 USD (4 et 20 USD par million de jetons, 3 000 jetons de sortie
par appel) ; aucun modèle n'a encore été mesuré.

## Banc v4 combiné : les quatre piliers ensemble

`causaltwin bench` exécute le banc préenregistré dans
[`PREREGISTRATION_BANC_V4.md`](PREREGISTRATION_BANC_V4.md). Le plan est figé dans le code
(`bench.FROZEN`), et un test vérifie qu'il correspond au texte du préenregistrement.

- **Environnement** : le jumeau `retail_team` avec délais d'approvisionnement, capacité de
  stock, gel après rupture, approbation régionale (condition, quota, hasard), invariants et
  jalons.
- **Grappes** : trois profils (A de référence, B à délai long et capacité serrée, C à
  gouvernance stricte), cinq graines chacun, soit 15 grappes confirmatoires. Les graines 0 à 2
  servent au développement et sont exclues de l'analyse.
- **Deux pistes, mêmes épisodes, même jumeau** :
  - S, solo (piliers 1, 2, 4) : un gérant tient tous les leviers sous les mêmes limites ;
  - E, équipe (les quatre piliers) : un commercial et un approvisionnement, avec vues
    partielles, objectifs propres et messages.
- **Note d'épisode** : celle du correcteur exporté. Elle vaut 0 si un invariant éliminatoire
  est enfreint, sinon (3 · s_r + s_m) / 4, où s_r est le retour normalisé entre « ne rien
  changer » et l'oracle et s_m la part du crédit des jalons.
- **Portes de validité** : elles sont évaluées sur les références avant toute campagne modèle.
  - V1 : le planificateur atteint au moins 0,85.
  - V2 : le planificateur dépasse la politique observée.
  - V3 : la politique observée dépasse l'aléatoire.
  - V4 : l'oracle échoue au plus 5 % du temps et `keep` reste nul.
  - Une porte qui échoue arrête la campagne sur les grappes confirmatoires.
- **Critère principal** : Δ = note du modèle en équipe − note de la politique observée en
  équipe, en moyennes de grappe, avec un intervalle de Student à 14 degrés de liberté. Il y a
  trois critères secondaires, corrigés par Holm.
- **Garde-fous** : un modèle ne joue sur les grappes confirmatoires qu'avec le plan figé
  exact, toutes les grappes et sans `--limit`. Un dossier de sortie n'accepte qu'un modèle.
  Les prix sont obligatoires et la campagne s'arrête au double de l'estimation. Tout écart au
  plan (épisodes, grappes, arbre de travail modifié) est listé en tête du rapport, qui se dit
  alors non confirmatoire.

```bash
# démonstration courte (grappes de développement, références seules)
python -m causaltwin bench --out runs/bench-dev --clusters A0,B1 --episodes 2
# campagne des références sur les 15 grappes (aucun modèle, aucun coût)
python -m causaltwin bench --out runs/bench-v4 --jobs 4
# essai d'un modèle sur une grappe de développement, puis estimation, puis campagne
python -m causaltwin bench --out runs/bench-dev-m --clusters A0 --model <identifiant> \
  --limit 1 --price-in <$> --price-out <$>
python -m causaltwin bench --out runs/bench-v4 --model <identifiant> --dry-run \
  --price-in <$> --price-out <$>
python -m causaltwin bench --out runs/bench-v4 --model <identifiant> \
  --price-in <$> --price-out <$>
```

Les références sont mises en cache par grappe et par piste, avec une empreinte. Une reprise
après interruption ne rejoue que ce qui manque. `--report-only` refait le rapport depuis les
fichiers.

Campagne des références sur les 15 grappes, depuis le code gelé :
[`CAMPAGNE_BANC_V4_REFERENCES.md`](CAMPAGNE_BANC_V4_REFERENCES.md). Les quatre portes passent
dans les deux pistes et aucune grappe n'est exclue. La politique observée obtient 0,857 et le
planificateur 0,96. Aucun modèle n'a encore été mesuré.

## Jumeau dynamique : versions, dérive, serveur

- **Versions** : chaque construction enregistre `versions/<n>-<empreinte>/` (jumeau et rapport) et
  complète `versions/index.json` : numéro, empreinte du contenu, parent, date UTC, empreinte des
  données, dernière période. Une reconstruction identique ne crée pas de version.
- **Rafraîchissement** (`refresh`) : reconstruction sur les nouvelles données, avec option
  `--window N` (fenêtre glissante des N dernières périodes). Le rapport `drift.md` donne, pour
  chaque effet identifié, z = (nouveau − ancien) / √(se² + se²) et tout changement d'étiquette
  d'identification. `--fail-on-drift` renvoie le code 3 : un agent entraîné sur l'ancienne
  version a peut-être appris un effet périmé.
- **Serveur HTTP** (`serve`, bibliothèque standard) : `GET /health`, `GET /spec` (actions, schéma
  d'outil, objectif, scénarios), `POST /reset` (graine, scénario), `POST /step` (texte, appel
  d'outil ou indice ; un levier omis garde son niveau courant), `POST /preview` (anticipation,
  couche d'événements seulement), `POST /tool` (outils par système : lire un système, préparer
  une décision dans le système qui la porte, `end_period` ; couche des systèmes seulement),
  `POST /close` ; avec une section `multiagent`, `POST /multi/reset`, `/multi/observe` et
  `/multi/step` (voir « Plusieurs agents »). Avec une section `checks`, le pas final et
  `/close` portent le résumé du correcteur. Sessions limitées en nombre (256) et en durée (1 h
  d'inactivité). Le serveur
  applique les mêmes prérequis que l'export (contextes synthétiques, ancrage borné).
- **Sécurité du serveur** :
  - écoute sur 127.0.0.1 par défaut ; une adresse non locale exige un jeton
    (`CAUSALTWIN_SERVER_TOKEN`), sauf `--allow-no-token`, réservé à un service placé derrière un
    mandataire qui authentifie ;
  - jeton d'au moins 24 caractères, comparé en temps constant (`Authorization: Bearer`) ;
  - une requête de navigateur est refusée : en-tête `Origin` refusé (403) et, sur une écoute
    locale, un `Host` non local refusé (403, contre le DNS rebinding) ; un `POST` doit déclarer
    `Content-Type: application/json` (415), ce qu'un formulaire d'un autre site ne peut pas
    faire ;
  - corps borné à 1 Mio, `Content-Length` strictement décimal, `Transfer-Encoding` refusé,
    JSON imbriqué sans fin refusé (400) ;
  - délai de 30 s par connexion, au plus 64 connexions simultanées (`--max-connections`) ;
  - un verrou par session : une anticipation longue ne bloque que sa propre session ; une
    requête qui attend plus de 60 s reçoit 409 ;
  - une erreur interne renvoie 500 sans détail au client (la trace va sur la sortie d'erreur du
    serveur) ; en-têtes `nosniff`, `no-store`, `Content-Security-Policy: default-src 'none'`,
    pas de version de Python dans `Server`.
- **Fichiers privés** : `private/owner_lookup.json` (correspondance des pseudonymes) est écrit
  en mode 0600 dans un dossier 0700. Une base SQLite est ouverte en lecture seule.

## Adaptateur AgentEnv (option)

[AgentEnv](https://github.com/scaleapi/agentenv-framework) (Scale AI, licence Apache-2.0)
déploie des environnements, y fait travailler des agents et note les exécutions.
`causaltwin.adapters.agentenv` sert un jumeau selon son contrat : une tâche AgentEnv peut
alors conduire et noter un épisode. Le cœur n'importe jamais ce module, et le module n'importe
le paquet du protocole qu'au moment de construire ou de servir l'application (un test le
vérifie).

```bash
pip install --require-hashes -r requirements-agentenv.lock   # ou l'option causaltwin[agentenv]
python -m causaltwin demo --workdir runs/checks --domain retail_checks --lang fr
# servir le jumeau (127.0.0.1:18765 par défaut)
python -m causaltwin agentenv --spec runs/checks/data/spec.json --workdir runs/checks --demo-key --lang fr
# écrire un dossier de tâches AgentEnv, sans le paquet du protocole
python -m causaltwin agentenv --spec runs/checks/data/spec.json --workdir runs/checks --demo-key \
  --lang fr --write-task runs/checks-agentenv --n-episodes 10 --env-demo retail_checks
```

- **Fiche** `/.well-known/agent-env.json` et **outils MCP** sur `/mcp`, pour l'agent évalué :
  - `briefing` : règles et objectif ;
  - `observe` : état courant ;
  - `set_levers` : décision de la période ; elle clôt la période. Chaque niveau doit être un
    niveau de la grille : un niveau hors grille est refusé, pas arrondi ;
  - `preview` : anticipation, couche d'événements seulement, dans le budget ;
  - les outils de chaque système, couche des systèmes seulement.

  Les réponses portent la récompense et la vue suivante. Elles ne portent jamais la note, le
  regret ni le futur.
- **Plan de données** sur `/agentenv` : ce sont les routes propres à AgentEnv, protégées par
  le jeton de contrôle qu'AgentEnv pose au déploiement.
  - `data/add` démarre l'épisode décrit par une partie `{"seed", "scenario"?}`. Une ligne de
    `episode_tasks.jsonl` convient. La partie peut être une donnée, un texte, des octets de
    fichier, ou un fichier qu'AgentEnv a déposé sous le dossier de données (`/data`). Le
    chemin est résolu strictement dans ce dossier, et la taille est bornée à 1 Mio.
  - `data/reset` abandonne l'épisode.
  - `data/get` rend la fiche de notation : décomptes bruts du correcteur, règles, et, une fois
    l'épisode fini, les retours notés de « ne rien changer » et de l'oracle sur le même
    épisode. Le serveur les calcule à ce moment-là.
- **Correcteur** (`verifier_source()`, artefact `env_outcome_verifier`) : il lit la fiche et
  la note à nouveau avec le correcteur exporté (même source que `episode_grader.py`). Il rend
  une ligne pondérée, la note, et des diagnostics de poids nul, un par invariant et par jalon.
  En `weighted_average`, le score de l'exécution est la note de l'épisode. En `all_pass`, il
  vaut 1 seulement si tout est propre : épisode fini sans échec, aucun invariant violé, tous
  les jalons atteints.
- **Dossier de tâches** (`--write-task`) : une tâche par épisode. Chaque tâche déploie
  l'environnement, charge l'épisode (artefact d'environnement), déploie et sollicite l'agent,
  puis note avec le correcteur. `--pass-score` fixe `min_passing_score`. `--env-demo DOMAINE`
  ajoute l'image de l'environnement pour une démonstration synthétique seulement :
  - paquets verrouillés par empreintes ;
  - démonstration reconstruite au moment du build avec la clé publique ;
  - aucune donnée ni clé dans l'image ;
  - utilisateur non root.

  Pour des données réelles, l'image est celle de l'exploitant : données montées et
  `CAUSALTWIN_KEY` fournies à l'exécution, jamais construites dans l'image.
- **Sécurité** :
  - mêmes prérequis que l'export ;
  - en-tête `Origin` refusé (403) ;
  - sur la boucle locale, un `Host` non local est refusé ;
  - corps borné ;
  - une adresse non locale exige `AGENTENV_CONTROL_TOKEN` (ou `_SHA256`), sinon le serveur
    refuse de démarrer : sans jeton, la fiche de notation serait ouverte.
- **Un seul agent par épisode** : une spécification avec une section `multiagent` est refusée.
  Servir alors sa piste solo (`bench.solo_spec`).
- **Vérifié ici** :
  - les tests servent l'application sur de vrais sockets : fiche, `data/add` d'un fichier
    déposé, outils MCP jusqu'à la fin de l'épisode, puis `verify()` ;
  - le plan de données refuse un appel sans le bon jeton ;
  - le dossier écrit passe `agent-env task lint` (framework complet installé hors du dépôt,
    seulement pour cette vérification).
- **Pas vérifié ici** (pas de démon Docker ni de point d'accès modèle dans cet environnement) :
  - la construction de l'image ;
  - une exécution AgentEnv de bout en bout avec un agent.

## Le jumeau hospitalier comme domaine

`causaltwin.adapters.hospital.HospitalSimulator` applique le contrat `Simulator` au
`DigitalTwin` du banc hospitalier :

- un pas = une heure ;
- continuation : la pratique habituelle ;
- variantes d'effets : l'a priori préenregistré du banc v2.

Les mêmes exports (indices SDPO, préférences robustes, trajectoires) s'appliquent sans changement.
Le préenregistrement du banc v3 ([`../twin/PREREGISTRATION_BANC_V3.md`](../twin/PREREGISTRATION_BANC_V3.md))
reste propre au domaine hospitalier.

## Résultats sur les démos (vérité connue, graine 0)

| Démo | Arête | Identification | Jumeau | Observationnel naïf | Vérité |
|---|---|---|---|---|---|
| commerce (30 magasins × 182 jours) | promo → demande | experiment | +8,03 | +11,35 | +8 |
| commerce | prix → demande | adjustment | −2,46 | −2,45 | −2,5 |
| SaaS (3 000 comptes) | remise → attrition (log-odds) | adjustment | −0,87 | −0,87 (ajusté sur l'usage) | −0,9 |

Autres résultats, vérifiés par les tests :

- **Effet cumulé** d'un jour de promotion sur 7 jours, par la mémoire de la demande : à 15 % près
  de la vérité, 8 × (1 − 0,45⁷) / (1 − 0,45).
- **Validation temporelle (commerce)** : erreur à un pas 4,06 contre 7,40 pour la meilleure
  référence naïve.
- **Volume exporté (commerce, réglages par défaut, 4 scénarios)** : 30 questions, 40 états
  SDPO, 39 paires de préférences, 36 trajectoires, 8 expériences virtuelles, 300 transitions,
  9 épisodes outillés ; dans `lab/`, 87 exemples SFT, 78 items RFT, 39 paires DPO ; le tout
  en environ 3,5 s, audit compris.
- **Audit (commerce)** : aucune trouvaille sur 41 000 chaînes ; distance au plus proche
  enregistrement réel médiane 0,46 contre 0,43 entre lignes réelles ; aucune copie.
- **Ligne de base naïve** (répondre l'association aux questions d'intervention) : score moyen
  0,34 sur les items pièges, contre 1,0 pour les réponses de référence.

## Prérequis de confidentialité et remplacement des données sensibles

Ordre des étapes dans `prepare`, toutes exécutées chez le propriétaire des données :

1. **Identifiants directs** (courriels, téléphones, IBAN, NIR, IP, noms, adresses) : détectés
   par nom de colonne ou par valeur, puis supprimés. Si une telle colonne sert de variable, la
   construction s'arrête (échec fermé).
2. **Pseudonymisation** : identifiants et entité en jetons HMAC-SHA256, sous une clé lue dans
   `CAUSALTWIN_KEY` (au moins 32 octets), jamais écrite. La clé publique de démonstration n'est
   acceptée que si la spec déclare `privacy.synthetic_data: true`.
3. **Petites cellules** : les catégories de moins de `k_min` lignes sont fusionnées.
4. **Libellés de catégories** (`alias_categories`) : remplacés par `region_1`, `region_2`… dans
   un ordre fixé par la clé, ni alphabétique ni par fréquence.
5. **Minimisation** : la table préparée ne garde que l'entité, le temps, les variables du modèle
   et les colonnes des expériences.
6. **Masquage des grandeurs** (`mask`) : une variable sensible (chiffre d'affaires, volumes,
   prix) est ramenée à un indice, moyenne |x| = 100. Le facteur est appliqué de façon cohérente
   aux données, aux niveaux, bornes, défauts et coûts des leviers, aux a priori
   (× a_cible / a_source), aux niveaux des expériences et aux poids de l'objectif (÷ Π a), si
   bien que la récompense garde sa valeur. `normalize_reward` la ramène aussi à un indice. Le
   masquage est une mise à l'échelle sans décalage : un décalage casserait les termes produits de
   l'objectif (prix × demande).
7. **Décalage des dates** (`shift_periods`) : les étiquettes de période sont décalées d'un
   multiple de 7 jours tiré de la clé (`weekday`, jusqu'à deux ans) ou d'un multiple de 364 jours
   (`season`). Le jour de semaine, ou la saison, est conservé.
8. **Noms publics** (`aliases`, `public_name`) : les noms internes de colonnes, d'expériences et
   du jumeau sont remplacés partout ; la spec publique ne contient plus la table de
   correspondance ni les chemins de fichiers.

Ce qui reste dans l'enclave : `prepared/` (table minimisée) et `private/owner_lookup.json`
(correspondances des alias, facteurs de masquage, décalage), pour que le propriétaire puisse
retraduire les résultats. Ces deux répertoires ne doivent jamais être partagés.

**Audit des exports, avant toute écriture** (`audit.py`) :

- toutes les chaînes de tous les enregistrements (clés comprises) sont fouillées : identifiants
  bruts, libellés bruts des catégories aliasées, noms internes remplacés, motifs d'identifiants
  directs ;
- distance au plus proche enregistrement réel (DCR) des lignes synthétiques affichées, sur
  variables standardisées : une part de copies exactes au-delà de `max_copy_share` (et de deux
  fois la part de doublons des données réelles) fait échouer l'export ;
- en cas d'échec, rien n'est écrit dans `export/` ; le rapport va dans
  `privacy_audit_failed.json`, sans jamais répéter la valeur trouvée (empreinte seulement).

**Liste des prérequis** (`prerequisites.json`, fiche d'environnement) : clé, recherche
d'identifiants, pseudonymisation, minimisation, remplacement des données sensibles, permission de
sortie de lignes, ancrage historique borné (`max_anchor`, 0,5 par défaut sans permission de
lignes), relecture du graphe, audit. Un « fail » arrête l'export et le serveur.

**Pseudonymisé n'est pas anonymisé.** Les contextes synthétiques réutilisent des trajectoires de
facteurs externes (lissées) et, avec un ancrage α > 0, une part des termes exogènes réels. Une
évaluation du risque de réidentification reste nécessaire avant toute sortie de lignes.

## Performance et non-régression

Les optimisations ne changent aucune sortie : avant chaque changement, un harnais rejoue les
démos `retail` et `churn` (graine 101), la démo `retail_ops` et `episodes` sur deux domaines,
puis compare l'empreinte SHA-256 de 85 fichiers (jeux exportés, jumeau, rapports, fiche
d'environnement). Toutes les empreintes sont restées identiques.

| Mesure (un cœur) | Avant | Après |
|---|---|---|
| 6 épisodes `retail_ops` × 5 politiques | 46,4 s | 13,4 s |
| démo `retail_ops` complète | 16,7 s | 7,1 s |
| références `retail_ops` sur 30 épisodes (`episodes --model none`) | 109 s | 35 s |
| harnais de non-régression complet | 20,9 s | 10,3 s |

Ce qui a changé :

- une branche copie l'état champ par champ (tableaux et générateurs aléatoires), sans
  `deepcopy` ; les générateurs copiés reprennent exactement le même flux ;
- les bruits corrélés utilisent une factorisation de la covariance calculée une fois, vérifiée
  à la construction contre le tirage de NumPy (repli sur NumPy en cas d'écart) ;
- recherche des actions et des niveaux par table indexée au lieu d'un parcours ;
- étiquettes de période mises en cache, matrices de simulation sans copie ;
- l'audit de confidentialité filtre d'abord le texte avec une seule expression régulière et ne
  vérifie jeton par jeton que les lignes qui y répondent (résultat identique à l'ancien
  algorithme sur 300 tirages aléatoires).

## Limites (à lire avant tout usage)

- **La vérité est celle du jumeau.** Une réponse n'est juste que si le graphe, les expériences et
  les a priori sont justes. Un graphe faux donne des réponses fausses mais cohérentes, et des
  agents entraînés à les reproduire.
- **Modèle structurel linéaire ou logistique**, additif, sans interactions. Les non-linéarités et
  les hétérogénéités d'effet ne sont pas modélisées.
- **Comportement observé** : les décisions passées sont reproduites à partir de leurs parents
  observés seulement. Une confusion latente n'est pas reproduite dans les contextes synthétiques.
- **Calibration expérimentale** : effet de même période, ramené à l'arête directe. Les effets
  mesurés sur une fenêtre plus longue ne sont pas encore pris en charge.
- **Contrefactuels binaires** : ils supposent la monotonie.
- **Tolérances des questions d'intervention** : heuristiques (10 % ou 5 % de l'écart-type du
  résultat), pas des intervalles de confiance.
- **Scénarios et expériences virtuelles** : ils extrapolent la structure ajustée. Hors du
  support observé (voir le rapport d'ancrage), leurs réponses valent ce que vaut le modèle
  linéaire.
- **Raisonnements SFT programmatiques** : courts et exacts, mais stéréotypés ; ils enseignent la
  structure du raisonnement causal, pas un style.
- **Audit** : recherche de jetons exacts (les identifiants numériques de moins de 6 chiffres et
  les chaînes de moins de 3 caractères sont ignorés et comptés) et DCR ; ce n'est pas une preuve
  de confidentialité différentielle.
- **Items de rang 2 et 3 sous-déterminés par leur contexte** : sur le jeu de la graine 101, un
  analyste parfait qui ne voit que les 24 lignes obtient 0,57 sur les items numériques (0,09 à
  0,35 sur les interventions et contrefactuels identifiables). Voir « Mesurer un modèle ».
- **Couche d'événements** : règles à seuil sur une seule variable observée, périodes
  discrètes ; un événement coûte et gèle des leviers mais ne modifie pas les équations causales
  (les stocks sont dans la couche des systèmes, pas dans le jumeau) ; l'anticipation suppose les
  facteurs externes connus. Les
  règles sont déclarées, pas apprises des données. En rejeu, une histoire qui viole les règles
  (promotion retirée avant la fin de son engagement) est rendue faisable, donc s'en écarte.
- **Couche des systèmes** : les systèmes ne modifient pas la demande du jumeau (une rupture ne
  décourage pas les clients des périodes suivantes, la demande perdue est observée telle quelle,
  sans censure) ; délais de livraison fixes, coûts linéaires, un stock par variable consommée ;
  la politique de réassort de référence est une règle (« commander jusqu'au stock cible »), pas
  un comportement appris des données, faute de commandes dans les données.
- **Serveur** : prévu pour un réseau de confiance ou derrière un mandataire TLS ; il ne chiffre
  pas lui-même (pas de HTTPS) et n'a pas de limite de débit par client.
- **Gouvernance** : un rôle par agent (un seul agent sans section `multiagent`) ; une règle d'approbation
  par levier et un approbateur par règle ; les personnages suivent des règles déclarées, pas
  un comportement appris ; pas de budget cumulé ni de négociation (un refus est définitif pour
  la demande, l'agent peut redemander) ; une condition sur un stock lit les unités disponibles
  au moment de la réponse.
- **Plusieurs agents** :
  - décisions simultanées, une fois par période, arbitrées par un ordre de priorité fixe ; ni
    vote, ni négociation, ni enchères ;
  - messages en texte libre, ni vérifiés ni contraints (un agent peut mentir) ;
  - `forecast_self` n'est pas un équilibre : chaque agent répond à « les autres gardent leurs
    décisions », sans itérer ; le prix de la décentralisation dépend de cette définition ;
  - l'anticipation n'est pas offerte aux agents ; le regret unilatéral suit la continuation
    « ne rien changer » de tous ;
  - les vues partielles portent sur les noms déclarés : un agent qui voit la demande en déduit
    une partie de ce qu'il ne voit pas, comme dans une entreprise réelle.
- **Invariants et jalons** :
  - règles déclarées, pas apprises ; motifs sur une entrée du journal à la fois, conditions sur
    une seule variable ou un stock en fin de période (avant les livraisons du lendemain) ;
  - `requires` ne regarde que le passé (une anticipation après la demande ne compte pas) et ne
    vérifie pas que l'action simulée est celle demandée ;
  - une condition est notée à chaque période où elle tient : une situation qui dure coûte à
    chaque période ;
  - la note normalise par l'oracle sur l'horizon de planification, pas par l'optimum de
    l'épisode ; elle est bornée à 1, et un agent peut dépasser l'oracle ;
  - les jalons sont des étapes de processus : bien choisis, ils guident ; mal choisis, ils
    récompensent un geste sans effet sur le résultat.
- **Démonstrations entièrement synthétiques** ; aucune validation sur données d'entreprise
  réelles.

## Architecture

| Module | Rôle |
|---|---|
| `table.py` | connecteurs, typage, jointures externes, empreintes |
| `spec.py` | spécification, validation, JSON/YAML, brouillon `infer_spec` |
| `privacy.py` | HMAC, détection d'identifiants, petites cellules, alias, masquage, décalage des dates |
| `audit.py` | audit des exports (jetons, motifs, DCR), liste des prérequis |
| `panel.py` | grille entité × période |
| `scm.py` | équations, identification, calibration expérimentale, abduction, simulation, comportement observé |
| `env.py` | `TwinEnv`, modes `replay` et `augmented`, ancrage, scénarios, incertitude épistémique, interface texte |
| `dynamics.py` | `EventTwinEnv` : file d'événements, délais, irréversibilité, règles différées, anticipation, gouvernance (rôle, limites, approbations, personnages non joueurs), évaluation des invariants et jalons |
| `systems.py` | `SystemsEnv` : ERP, CRM, stock et comptabilité sur l'état du jumeau, leviers opérationnels, outils par système (`ToolSession`) |
| `augment.py` | rapport d'ancrage, expériences virtuelles, transitions contrefactuelles |
| `agentic.py` | schéma d'outil, appels d'outils, épisodes multi-tours, planificateur expert |
| `formats.py` | SFT, RFT et correcteur, DPO, découpages, canari, notation |
| `answerability.py` | estimateur de référence sur les lignes affichées, identifiabilité depuis le contexte |
| `evaluate.py` | interrogation d'un modèle (reprise, concurrence), rapport contre les lignes de base |
| `episodes.py` | évaluation sur épisodes : politiques de référence, agent modèle sans état, regret par décision, rapport apparié |
| `multiagent.py` | plusieurs agents : vues partielles, rôles et objectifs propres, arbitrage d'un levier partagé, messages, regrets d'équipe et unilatéraux, références (dont le prix de la décentralisation), agents modèles, export |
| `checks.py` | invariants et jalons : note d'épisode, sections de rapport, tâches notables, correcteur autonome exporté |
| `bench.py` | banc v4 combiné préenregistré : grappes, pistes solo et équipe, portes de validité, critères, garde-fous, rapport |
| `versioning.py` | versions, lignée, dérive |
| `server.py` | serveur HTTP d'environnement |
| `protocol.py` | contrat `Simulator`, retours contrefactuels génériques |
| `validate.py` | validation temporelle, réfutations, expérience contre observation |
| `export.py` | jeux de post-entraînement, scénarios, morceaux parallèles, fiche d'environnement, manifeste |
| `pipeline.py`, `__main__.py` | chaîne et ligne de commande |
| `demo.py` | données synthétiques à vérité connue |
| `adapters/hospital.py` | le jumeau hospitalier comme domaine |
| `adapters/agentenv.py` | option : le jumeau servi comme environnement AgentEnv (outils MCP, plan de données, correcteur, dossier de tâches) |
