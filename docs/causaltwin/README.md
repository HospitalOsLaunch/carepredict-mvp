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

## Démarrage rapide

```bash
# démonstration commerce : vérité connue, chaîne complète (≈ 3 s)
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-retail --domain retail
```

```bash
# démonstration SaaS : attrition, coupe transversale
PYTHONPATH=src python -m causaltwin demo --workdir runs/ct-churn --domain churn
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
   - `--qa`, `--hints`, `--preferences` : nombre d'enregistrements ;
   - `--horizon` : horizon contrefactuel ;
   - `--variants` : variantes d'effets pour les préférences ;
   - `--row-level` : contextes tirés des lignes réelles pseudonymisées, seulement si la spec
     l'autorise ;
   - `--lang fr|en`.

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
privacy: {k_min: 5, allow_row_level_export: false}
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
  actions en JSON et l'objectif. `parse_action(texte)` lit un objet JSON ou un indice et le
  ramène à la grille.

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
| `env_card.json`, `ENV_CARD.md` | Fiche d'environnement | Provenance (empreintes SHA-256, aucune valeur), confidentialité, identification, alertes de validation, limites. |
| `manifest.json` | Intégrité | Empreintes SHA-256 des fichiers. |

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
- **Volume exporté (commerce, réglages par défaut)** : 36 questions, 40 états SDPO, 40 paires de
  préférences et 32 trajectoires, en environ 3 s.

## Confidentialité et menace

- **Pseudonymisation** : identifiants et entité en jetons HMAC-SHA256, sous une clé lue dans
  `CAUSALTWIN_KEY`. La clé n'est jamais écrite.
- **Identifiants directs** : courriels, téléphones, IBAN, NIR, IP, noms, adresses. Ils sont
  détectés par nom de colonne ou par valeur, puis supprimés. Si une telle colonne sert de
  variable, la construction s'arrête (échec fermé).
- **Petites cellules** : les catégories de moins de `k_min` lignes sont fusionnées.
- **Séparation des sorties** :
  - `prepared/` contient la table pseudonymisée et reste chez le propriétaire ;
  - `twin.json`, les rapports et `export/` ne contiennent que des paramètres, des agrégats et
    des contextes synthétiques.
- **Ce qui peut fuir des contextes synthétiques** : les trajectoires de facteurs externes et les
  covariables statiques d'entités rééchantillonnées. La fiche d'environnement le dit.
- **Pseudonymisé n'est pas anonymisé.** Une évaluation du risque de réidentification reste
  nécessaire avant toute sortie de lignes.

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
- **Démonstrations entièrement synthétiques** ; aucune validation sur données d'entreprise
  réelles.

## Architecture

| Module | Rôle |
|---|---|
| `table.py` | connecteurs, typage, jointures externes, empreintes |
| `spec.py` | spécification, validation, JSON/YAML, brouillon `infer_spec` |
| `privacy.py` | HMAC, détection d'identifiants, petites cellules |
| `panel.py` | grille entité × période |
| `scm.py` | équations, identification, calibration expérimentale, abduction, simulation, comportement observé |
| `env.py` | `TwinEnv`, modes `replay` et `augmented`, interface texte |
| `protocol.py` | contrat `Simulator`, retours contrefactuels génériques |
| `validate.py` | validation temporelle, réfutations, expérience contre observation |
| `export.py` | jeux de post-entraînement, fiche d'environnement, manifeste |
| `pipeline.py`, `__main__.py` | chaîne et ligne de commande |
| `demo.py` | données synthétiques à vérité connue |
| `adapters/hospital.py` | le jumeau hospitalier comme domaine |
