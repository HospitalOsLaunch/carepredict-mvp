# Cockpit HospitalOS — libérer → attribuer

Interface du MVP hybride (`src/hospitalos/hybrid`). Un seul parcours couplé :
le **cadre de santé** voit ce qui bloque chaque sortie, le **gestionnaire de lits**
voit qui attend quel lit, et les deux lisent la même proposition simulée.

Conçu pour l'usage en tension : bande de tension lisible en un regard, une seule action
suivante, flux Libérer → Lits → Attribuer, changement d'unité sans ouvrir chaque unité, et
tout au clavier (`?` affiche les raccourcis).

Prototype local en **mode observation** : l'interface n'émet aucune commande, ne
réserve rien et n'expose aucun bouton d'exécution. Valider une proposition signifie « je
m'en occupe » : la personne agit dans ses outils habituels, HospitalOS garde la trace (validée,
faite, refusée avec motif, sans réponse, remplacée) dans le journal des décisions, conservé sur
le poste dans ce prototype.

## Lancer

```bash
cd web
npm ci
npm run dev                 # http://localhost:5173
```

Sans API joignable, le cockpit bascule sur les **données de démonstration** :
sorties du vrai planificateur sur une unité fictive (`src/fixtures`, générées).

Avec l'API locale (depuis la racine du dépôt) :

```bash
# API hybride + unité fictive en mode shadow (horloge figée à 08:30)
PYTHONPATH=src:. python web/dev/serve_demo_api.py
# … ou horloge qui avance : les confirmations deviennent périmées, l'outil s'abstient
PYTHONPATH=src:. python web/dev/serve_demo_api.py --ageing
```

Vite relaie `/api/*` vers `http://127.0.0.1:8000` (`services/api/hybrid_app.py`,
inchangé). Le cockpit détecte seul la source :

| Source | Détection | Appels |
|---|---|---|
| API locale, unité en direct | `GET /hybrid/live` répond | `GET /hybrid/live`, `POST /hybrid/shadow` (chaque évaluation = un épisode) |
| API locale, scénarios fictifs | `/health` répond, pas de LiveStore | `POST /hybrid/plan` avec les requêtes de démonstration |
| Démonstration | API injoignable | aucun ; sorties précalculées |

La démonstration couvre quatre unités fictives d'un même pôle, chacune calculée par le vrai
planificateur : médecine polyvalente (proposition, plus trois situations), court séjour
gériatrique sous tension (proposition), médecine interne (rien à changer), pneumologie dont le
flux s'est interrompu (abstention). L'API locale ne sert qu'une unité à la fois ; le sélecteur
s'adapte.

```bash
npm run typecheck && npm test   # 66 tests : vocabulaire, dérivations, rendu, unités, raccourcis, cycle de décision, journal
npm run build                   # dist/ pour l'API locale
npm run build:demo              # dist-demo/index.html autonome (aperçu partageable)
npm run fixtures                # régénère src/fixtures depuis le planificateur
```

## Ce que montre chaque écran

**Plan de garde.** Ouvrir `#/garde` pour reprendre la priorité consignée au point lits et tester un changement de bionettoyage entre deux unités sur quatre heures. Le cockpit affiche l’attente estimée dans chacune et la décision qu’aurait donnée une règle fondée sur l’ancienneté des lits à nettoyer. [Exemple, format d’entrée et évaluation synthétique](../docs/decision_support/SHIFT_PLAN_H4.md)

**Unité.** La **bande de tension** (à placer, lits utilisables, sorties, données), puis
l'**action suivante** (point focal) : l'action, les faits qui la rendent lisible, l'effet
simulé contre « sans action » sur les mêmes scénarios, l'échéance, deux réponses. Puis le flux :
**Libérer** (chaîne avis médical → documents → accompagnant → aval → transport et la seule étape
qui manque), **Lits** (tableau en aimants), **Attribuer** (patients à placer par priorité).

**Proposition.** Toutes les options simulées (moyenne et pire décile, version tableau),
le déroulé apparié d'un scénario, les hypothèses déclarées et la traçabilité (plan,
empreinte d'état, graine, contrat).

**Données.** État reconstruit et contrôles en échec, âge des informations, ressources
confirmées, dernier export de la source, journal d'observation, et ce que le prototype
ne fait pas.

## Règles de conception

- **Le backend reste l'autorité.** Étapes, blocages, péremption et décision viennent de
  l'API ; l'interface ne relit les faits que pour montrer *quel maillon* manque.
- **L'abstention est un état de premier rang** : pas de proposition sur un état
  incomplet, périmé ou contradictoire, avec la liste de ce qu'il faut mettre à jour.
  Un lit exclu par le backend reste sur le tableau, hachuré, « Périmé » ou « Manquant ».
- **Inconnu ≠ zéro ≠ non requis** : trois rendus distincts (hachuré, bloqué, pointillé).
- **L'encre pâlit** : chaque information affiche son âge ; seule l'API la déclare périmée.
- **Aucune revendication** : « simulation sous hypothèses synthétiques » sur chaque
  proposition ; le protocole v2 non concluant est rappelé dans l'écran Données.
- **Identifiants pseudonymes uniquement** ; aucun nom, aucune valeur source affichée
  par la qualification.
- **Horloge** : l'interface ancre le temps sur l'instant reconstruit par le serveur
  (`state.at`) plus le temps écoulé, jamais sur l'horloge du poste. Une proposition
  live expire au TTL de l'évaluation (120 s par défaut), un plan à 15 min.

Système visuel : `DESIGN.md`.

## Suite côté API (non livré ici)

1. `GET /hybrid/shadow/latest` : retrouver la dernière évaluation après un rechargement.
2. Journal des décisions partagé, qui remplace le stockage local de `src/data/journal.ts` :
   `POST /hybrid/decisions/{plan_id}/events` (validée, faite, refusée, finalement non, note ;
   motif codé, acteur authentifié, horodatage serveur) et `GET /hybrid/decisions?unit=&since=`
   pour l'historique. C'est aussi la donnée qui mesure la pertinence en pilote silencieux, et ce
   qui permet à un collègue d'ouvrir le lien `#/journal/<id>` depuis un autre poste.
3. Exposer le TTL de fraîcheur de la politique live dans `LiveSnapshot` (le cockpit
   suppose 5 min pour l'indice visuel « vieillissant »).
4. Authentification opérateur et périmètre par unité avant tout usage hors poste local.

## Plan à 24 h (moteur d'aide à la décision)

Route `#/plan` (« Plan 24 h », touche `P`) : proposition calculée automatiquement par
`src/hospitalos/decision_support` sur une unité fictive distincte, puis mode manuel X1/X2 sur le
même moteur. Vite relaie `/api/decision/*` vers `web/decision/serve.py` (127.0.0.1:8765) ; sans ce
serveur, l'écran affiche les sorties embarquées (`src/fixtures/decision.json`, générées par
`web/dev/build_decision_fixtures.py`). Voir `docs/decision_support/README_REPRISE.md`.

### Tension infirmière en observation

Dans « Plan 24 h », le serveur calcule quatre prévisions IDE pour la pratique habituelle de l’unité, sur les heures commençant à H+2, H+3, H+4 et H+5. Chaque ligne affiche la probabilité de dépasser strictement 30 minutes de soins IDE non couverts et leur volume attendu. Les modèles isotones de `configs/decision_support/STAFFING_TENSION_H4.json` ont été ajustés sur les unités synthétiques des sites 6000–6127, avec la marge signée « demande IDE arrondie en minutes moins 60 minutes par IDE planifié ». Les créneaux autres que 14 h–18 h, la charge dérivée des séjours individuels et la performance en établissement demandent une qualification spécifique. Le calcul se fait après le classement des plans.

Tant que l’onglet est ouvert et relié à l’API, il actualise la prévision toutes les 30 minutes ou sur demande. L’origine reste celle des observations du moteur. Le serveur de démonstration utilise des situations synthétiques datées. En mode hors ligne, les résultats embarqués portent leur date d’origine.

En mode API, le journal SQLite conserve un document agrégé par prévision distincte. Le recalcul d’une même situation est idempotent. L’identifiant du document permet sa relecture via `GET /api/decision/doc/<observation_id>`. Le chemin par défaut est `~/.local/state/hospitalos/staffing.sqlite3` ou celui indiqué par `HOSPITALOS_STAFFING_JOURNAL`. En conteneur, il est monté sur le volume nommé `staffing-observations`.

Pour évaluer le pilote, fournir un JSONL de mesures horaires au programme suivant depuis la racine du dépôt.

```sh
python scripts/score_staffing_observations.py forecasts.sqlite3 mesures.jsonl --as-of 2026-12-01T12:00:00+01:00
```

Chaque ligne contient `observation_id`, `start` (début de l’heure cible avec fuseau), `available_at` (disponibilité de la mesure après l’heure terminée), `observed_uncovered_minutes` (IDE) et `baseline_maintained` (booléen). Associer une mesure à l’identifiant suppose de vérifier que l’unité et l’heure correspondent. Indiquer `true` lorsque les décisions prises depuis l’origine jusqu’à la fin de l’heure sont conformes à la trajectoire de référence. Garder les mesures inconnues absentes. Le programme retient la dernière révision connue à la date d’évaluation et rapporte par version le nombre d’heures mesurées, absentes ou sous plan modifié, le score de Brier, l’erreur absolue moyenne, le rappel et le nombre de fausses alertes au seuil expérimental de 50 %. Les raccordements aux mesures de terrain restent à réaliser par site.
