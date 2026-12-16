# HospitalOS

**Aide à la décision pour la gestion des lits et des sorties, en mode observation.**

Statut : `PROTOTYPE_UNVALIDATED` · `clinical_validation=false` · `G2=NO-GO`. Toutes les données sont
**synthétiques** ; aucun système d'information hospitalier n'est raccordé ; l'outil n'émet aucune
commande et ne prend aucune décision clinique.

## Le produit

Un **cockpit web** et deux moteurs, pensés pour le cadre de santé et le gestionnaire de lits en
période de tension.

| Brique | Ce qu'elle fait | Code |
|---|---|---|
| **Cockpit « Libérer → Attribuer »** | Pour une unité : ce qui bloque chaque sortie, qui attend quel lit, **une seule action proposée** (réserver un lit propre compatible, prioriser un nettoyage, demander un transport, ou ne rien faire), avec son effet simulé contre « sans action » ; journal des décisions (validée, faite, refusée, sans réponse) | `web/` |
| **Moteur hybride** | Faits horodatés (heure de l'événement et heure de disponibilité), abstention si les données sont périmées ou contradictoires, simulation par scénarios appariés, notateur indépendant, proposition qui expire après 15 minutes | `src/hospitalos/hybrid`, `services/api/hybrid_app.py` |
| **Planificateur 24 h** | Plan de couverture soignante d'une unité : compétences, prêts entre unités, prévision de référence ; recommandation automatique puis mode manuel | `src/hospitalos/decision_support`, `web/decision/serve.py` |
| **Pilote silencieux** | Stockage par unité en mode *shadow*, contrôles de complétude et de fraîcheur, import d'un export local (6 tables) | `src/hospitalos/hybrid/live_*`, `docs/operational/live-unit-pilot.md` |

Ce que le produit **ne fait pas** : raccordement à un SI, authentification, exécution d'actions,
validation clinique. Sur données synthétiques, le planificateur 24 h réduit les minutes-soignant non
couvertes face à la pratique habituelle (lecture « exploratoire », `docs/decision_support/P5_P5a_REPORT.md`) ;
aucun bénéfice réel n'est établi.

## Démarrer

Environnement unique et verrouillé (`requirements.lock`, Python 3.11) — détails dans
[`docs/ENVIRONMENT.md`](docs/ENVIRONMENT.md).

```bash
python3.11 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
.venv/bin/pip install --no-deps -e .

# Démonstrateurs en ligne de commande
PYTHONPATH=src .venv/bin/python -m hospitalos.hybrid --demo
PYTHONPATH=src .venv/bin/python -m hospitalos.decision_support --help

# Cockpit (deux API locales + interface)
PYTHONPATH=src:. .venv/bin/uvicorn services.api.hybrid_app:app --host 127.0.0.1 --port 8000 &
PYTHONPATH=src:. .venv/bin/python web/decision/serve.py --port 8765 &
cd web && npm ci && npm run dev
# API sans état ci-dessus : http://localhost:5173/?mode=plan-demo
# Démo embarquée sans API : http://localhost:5173/?mode=demo
# La racine exige une API avec LiveStore. Voir web/README.md.
```

## Déployer (enclave hors ligne)

`deploy/nantes/docker-compose.release.yml` : cockpit (127.0.0.1:8080) et les deux API sur un réseau
interne, plus la pile de données CarePredict. Images épinglées par empreinte, secrets obligatoires,
aucun port de base de données, privilèges réduits. Contrôle automatique :

```bash
python scripts/deploy/check_release.py --env deploy/nantes/.env.release
```

Enveloppe et état des contrôles : [`docs/nantes/deployment_envelope.md`](docs/nantes/deployment_envelope.md).

## Qualité

```bash
PYTHONPATH=src:. .venv/bin/python -m pytest -q      # ≈ 1 370 tests
.venv/bin/ruff check . && .venv/bin/mypy --strict services data tests/unit tests/hybrid
cd web && npm run typecheck && npm test
```

CI : `.github/workflows/` (produit hybride, cockpit, fondation synthétique, fondation
opérationnelle, qualité générale, porte de sécurité Nantes). Périmètres de lint et de typage, et dette
restante : [`docs/ENVIRONMENT.md`](docs/ENVIRONMENT.md).

## Organisation du dépôt

| Dossier | Contenu | Statut |
|---|---|---|
| `web/`, `src/hospitalos/hybrid`, `src/hospitalos/decision_support`, `services/api/hybrid_app.py` | **produit** | maintenu |
| `src/hospitalos/synthetic`, `src/hospitalos/operational` | générateur multi-hôpitaux, contrat opérationnel | maintenu |
| `services/` (connecteurs, validation, API CarePredict), `orchestration/`, `infrastructure/` | pile de données et ingestion (agrégats Nantes) | maintenu |
| `deploy/` | enveloppe de déploiement et compose de release | maintenu |
| `src/hospitalos/{howm,howm2,howmint,bfrag*,p5}`, `scripts/int1`, `scripts/filter_*`, `scripts/plan48`, `evidence/` | **recherche** (world models, filtrage, campagnes gelées et leurs preuves) | gelé, non lint |
| `src/hospitalos/{dynamics,encoders,training,eval}`, `rs_jepa/` | prévision CarePredict v2 (TS-JEPA, RSSM) | historique |
| `src/hospitalos/twin` | **recherche** : jumeau numérique sur séjours pseudonymisés, apprentissage contrefactuel hybride RL + SDPO | maintenu, lint |
| `src/causaltwin` | **recherche** : jumeau causal générique (toute entreprise, toute donnée), export de post-entraînement pour agents | maintenu, lint |

## Recherche

Les world models et la prévision restent de la R&D, derrière l'interface du planificateur :

- **Prévision de charge v2** : ne bat pas les références naïves (`docs/v2_findings.md`).
- **World model INT-1** : +3,5 % d'attente face à la règle historique, +0,4 % face au meilleur modèle
  direct, en synthétique (`docs/howm_int1/RAPPORT_INT1.md`).
- **Jumeau numérique + SDPO** : séjours pseudonymisés (HMAC, décalage de dates), augmentation
  ancrée sur les semaines observées, contrefactuels appariés, distillation d'un professeur guidé par
  des indices privilégiés ; démontré sur des exports de substitution seulement. Banc v2
  préenregistré (levier d'aval à effet différé, 9 grappes, deux revues hostiles) : l'hybride
  RL + SDPO fait moins bien que la meilleure règle réglée, Δ = −10,4 [−20,7 ; −0,05] par semaine
  de test, soit un ÉCHEC du critère (`docs/twin/BANC_V2.md`). Banc v3 préenregistré (horizon et queue de
  168 h, 15 grappes neuves), pas encore exécuté (`docs/twin/PREREGISTRATION_BANC_V3.md`).
- **Jumeau causal générique `causaltwin`** : n'importe quelle donnée d'entreprise (CSV, JSON,
  SQLite, Parquet, sources externes, expériences A/B) devient un modèle causal structurel
  identifié par expérience, ajustement ou a priori déclaré. Il donne un environnement
  contrefactuel pour agents et des jeux de post-entraînement vérifiables : questions causales par
  niveau de Pearl, indices SDPO privilégiés, préférences robustes, trajectoires, expériences
  virtuelles, transitions contrefactuelles, épisodes outillés. Sorties aux formats de
  laboratoire (SFT, RFT avec correcteur, DPO, découpages, canari). Prérequis de confidentialité
  avant toute sortie : pseudonymisation, minimisation, alias, masquage des grandeurs, décalage
  des dates, audit en échec fermé. Augmentation ancrée dans l'historique (ancrage réglable,
  scénarios, incertitude épistémique), versions avec rapport de dérive, serveur HTTP
  d'environnement. Couche d'événements facultative : délais de mise en œuvre, coûts de
  changement, leviers irréversibles, règles différées (alerte, réparation à temps, gel de
  leviers), anticipation budgétée. Systèmes simulés facultatifs partageant l'état du jumeau :
  ERP et CRM portent les leviers, un stock plafonne les ventes et livre avec délai (une rupture
  gèle les promotions), une comptabilité tient les comptes, avec des outils par système
  (démo `retail_ops`). Positionnement parmi les quatre piliers d'un environnement
  d'entreprise dans `docs/causaltwin/ARCHITECTURE.md`. Évaluation sur épisodes (`episodes`) :
  un modèle conduit des épisodes entiers à côté de politiques de référence (dont un planificateur
  par prévision et un oracle), regret exact par décision. Harnais d'évaluation de modèles (`evaluate`, reprise, intervalles
  bootstrap) avec un plafond « contexte » : ce qu'un analyste parfait tire des seules lignes
  affichées (0,57 sur les items numériques du jeu de la graine 101). Le jumeau hospitalier en
  devient un domaine. Démontré sur données synthétiques à vérité connue
  (`docs/causaltwin/README.md`).
- **Correctifs du 23 novembre** sur les campagnes de filtrage (`docs/research/CORRECTIFS_2026-11-23.md`).

L'ancien README (CarePredict) est archivé dans `docs/carepredict/README_CAREPREDICT_2026-10.md`.
