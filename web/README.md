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
faite, refusée avec motif, sans réponse, remplacée) dans le journal des décisions, partagé en mode observation.

## Lancer

```bash
cd web
npm ci
npm run dev                 # http://localhost:5173
```

Par défaut, une panne de l’API interrompt l’affichage des propositions de l’unité.
Réessayez après rétablissement du service. Pour une démonstration explicite, ouvrez
`/?mode=demo` (sorties embarquées) ou `/?mode=plan-demo` (scénarios fictifs calculés par l’API).
Le build autonome reste en démonstration. Les vues de simulation indépendantes conservent leur propre provenance.

Pour comparer les effets des interventions entre unités, ouvrir **Plan de garde**. Le [guide de comparaison](../docs/GUARD_COMPARISON.md) décrit le suivi des bulletins, les hypothèses et la démonstration autonome.

### Journal partagé en observation

Le serveur de démonstration ci-dessous utilise une unité fictive et conserve le journal dans
`~/.hospitalos-demo.sqlite`. L’option `--journal /chemin/journal.sqlite` permet de choisir un fichier
distinct. Utiliser un fichier dédié aux essais. Les modes `demo` et `plan-demo` conservent leur
journal local limité à 1 000 entrées. Les anciens historiques locaux restent récupérables en JSON
dans le Journal. Ils ne sont jamais importés automatiquement.

Pour une instance avec LiveStore, fournir un fichier SQLite persistant via
`HOSPITALOS_DECISION_DB` ou le paramètre `decision_database` de `create_app`. Le répertoire parent
doit exister et être inscriptible. Le serveur prend l’établissement dans la politique du LiveStore.
L’application sans état et la release Nantes actuelle ne fournissent pas ce service.

Le cockpit interroge `GET /hybrid/decisions?since=<révision>` toutes les cinq secondes.
Une révision inchangée ne retransmet pas les fiches. Chaque écriture POST porte la révision lue
et un identifiant de requête. Une transaction met à jour les fiches et ajoute la modification
horodatée dans `decision_changes`, y compris les annulations. Une écriture concurrente obsolète
est refusée. Après un conflit ou une interruption, recharger et vérifier le journal avant de réessayer.
Aucune file hors ligne. La confirmation visuelle attend la réponse du serveur.

Limites du prototype local sur données synthétiques : identité déclarative, historique partagé
chargé entièrement à chaque changement, absence de politique de rétention et de qualification
multi-utilisateur en production. Les horodatages métier suivent l’horloge de l’unité, la réception
serveur est en UTC. Le journal concerne les propositions de la vue Unité. Le plan 24 h et les
traces Computer Use conservent leurs mécanismes distincts.

Avec l'API locale (depuis la racine du dépôt) :

```bash
# API hybride + unité fictive en mode shadow (horloge figée à 08:30)
PYTHONPATH=src:. python web/dev/serve_demo_api.py
# … ou horloge qui avance : les confirmations deviennent périmées, l'outil s'abstient
PYTHONPATH=src:. python web/dev/serve_demo_api.py --ageing
```

Vite relaie `/api/*` vers `http://127.0.0.1:8000` (`services/api/hybrid_app.py`,
inchangé). Le mode détermine la source :

| Source | Sélection | Appels |
|---|---|---|
| API locale, unité en direct | `GET /hybrid/live` répond | `GET /hybrid/live`, `POST /hybrid/shadow` (chaque évaluation = un épisode) |
| API locale, scénarios fictifs | `?mode=plan-demo` | `POST /hybrid/plan` avec les requêtes de démonstration |
| Démonstration | `?mode=demo` ou build autonome | aucun ; sorties précalculées |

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
2. Pagination du journal et consultation des révisions historiques dans le cockpit.
3. Exposer le TTL de fraîcheur de la politique live dans `LiveSnapshot` (le cockpit
   suppose 5 min pour l'indice visuel « vieillissant »).
4. Authentification opérateur et périmètre par unité avant tout usage hors poste local.

## Plan à 24 h (moteur d'aide à la décision)

Route `#/plan` (« Plan 24 h », touche `P`) : proposition calculée automatiquement par
`src/hospitalos/decision_support` sur une unité fictive distincte, puis mode manuel X1/X2 sur le
même moteur. Vite relaie `/api/decision/*` vers `web/decision/serve.py` (127.0.0.1:8765) ; seule la démonstration
embarquée affiche les sorties embarquées (`src/fixtures/decision.json`, générées par
`web/dev/build_decision_fixtures.py`). Voir `docs/decision_support/README_REPRISE.md`.

### Vérifier le partage entre deux postes simulés

Depuis la racine, lancer `PYTHONPATH=src:. python web/dev/serve_demo_api.py --journal "$(mktemp -d)/test.sqlite"`
puis Vite dans un autre terminal avec `cd web && npm run dev`. Avec Playwright Python et
Chromium installés, exécuter `python web/dev/check_shared_journal.py` depuis la racine.
Le test valide une proposition fictive puis vérifie sa présence dans une deuxième session,
avant et après rechargement. La variable facultative `CHROMIUM_PATH` désigne le navigateur.

Pour exécuter deux cockpits indépendants, consulter [Isolation des établissements](../docs/SITE_ISOLATION.md).
