# Computer Use Qwen 27B — atelier d’actions et lecteur

## Portée livrée

Dans le cockpit local, ouvrir **Actions** (`#/atelier`). Choisir **Préparer cet exercice**, vérifier l’état initial, le changement et le créneau, puis **Approuver cette demande exacte**. Préparer ou regarder n’exécute rien. Le worker est un processus séparé. Les quatre opérations ci-dessous sont intentionnellement choisies par l’opérateur : ce ne sont pas des recommandations du world model.

| Poste fictif | Changement effectivement inscrit dans le bac à sable | Ce que cela ne fait pas |
|---|---|---|
| Planning de garde | Réaffecte le poste IDE P07 de U0 à U1 sur la garde ; met les deux effectifs à jour ensemble. | Ni changement d’un planning réel ni validation de toutes les règles RH. |
| Renforts, type Hublo | Publie la mission de remplacement R04, initialement en brouillon. | Aucune diffusion externe, candidature ou affectation d’une personne. |
| Orientation, type ViaTrajectoire | Transmet le dossier entièrement fictif D17 au SMR fictif A, présélectionné. | Ni décision clinique, ni acceptation par le destinataire, ni saisie dans ViaTrajectoire. |
| Lits et flux | Réserve le lit libre U1-04 pour le transfert T04 et passe la fiche de flux en attente de mouvement. | Le transfert physique n’est pas déclaré réalisé. |

Le parcours historique de **bionettoyage** reste accessible dans **Plan de garde** à partir d’une archive H4 `change_supported`. Son approbation ne peut autoriser aucune des quatre autres opérations. Aucune connexion fournisseur n’est livrée.

Le modèle est `Qwen/Qwen3.5-27B`, appelé par une API compatible OpenAI. Il voit seulement la zone PNG autorisée du poste fictif et choisit un contrôle visible. Les paramètres métier viennent de la proposition figée par le serveur (archive H4 ou scénario d’atelier), jamais du modèle.

## Boucle et responsabilités

1. Le cockpit crée un exercice. Dans l’atelier, le serveur lie à cet exercice une seule action, un objet synthétique et les empreintes des états avant/après.
2. Dans le parcours H4 uniquement, l’API exige la concordance de l’archive, du créneau et du bras `shift-change`.
3. Une personne approuve l’empreinte exacte. Ce geste ne lance pas de clic dans la requête HTTP.
4. Un worker séparé prend un bail de 90 secondes, ouvre Chromium et transmet uniquement les captures du poste fictif à Qwen.
5. À chaque étape, le contrôleur exige l’empreinte de la capture, une confiance ≥ 0,80 et le contrôle attendu. Toute divergence retourne la tâche en revue humaine.
6. Dans l’atelier, l’écriture conditionnelle compare l’état réel de la fiche à l’état approuvé, puis inscrit sa modification et le reçu dans une seule transaction. Une fiche modifiée entre-temps provoque un refus. Le poste relit le résultat par une requête distincte et le registre vérifie à nouveau la fiche et le reçu. Un clic seul n’est jamais une preuve de réussite.

## Suivi et relecture

**Suivre l’agent en direct** affiche les captures du worker, sa cible et la transcription horodatée. Cliquer sur **Pause**, déplacer le curseur ou choisir une étape pour revoir le passage à 1×, 2× ou 4×. Le marqueur de clic est positionné sur l’image qui a servi à la décision ; la vérification finale se réfère à la capture de relecture. Le lecteur ne prend jamais le contrôle. Si le worker ne tourne pas, il ne montre aucune scène inventée.

Le dernier passage reste consultable après un rechargement dans le même onglet. Seule la capacité de lecture est conservée en session ; elle n’autorise ni approbation ni écriture. Le registre ne conserve que des empreintes des capacités. Un bail worker distinct est exigé pour la saisie. Les captures n’incluent ni la barre d’adresse, ni le reçu brut, ni les secrets ; aucune image n’est prise si le contrat d’écran n’est pas reconnu. Seules les origines de boucle locale sont acceptées pour le poste. Les données de lecture expirent après sept jours ; les enregistrements expirés sont purgés au démarrage ou à la création d’un nouvel exercice. Le journal de décision est distinct. Pas de gestion d’identités hospitalières ou multi-sites dans cette version.

Les phases, empreintes et transitions sont conservées dans SQLite. Un timeout après le clic reprend par une relecture ; il ne reclique pas. Le token de bail et `QWEN_API_KEY` ne sont jamais envoyés au navigateur du cockpit ni au modèle.

## Démarrage local isolé

L’API par défaut reste en observation seule et n’expose aucune route Computer Use. Pour les quatre postes sans charger le world model :

```bash
export HOSPITALOS_CU_DB=/var/lib/hospitalos/cu-sandbox.sqlite
uvicorn services.api.computer_use_routes:create_workshop_app --factory --host 127.0.0.1 --port 8000
```

Lancer le cockpit local (`cd web && npm ci && npm run dev`), puis ouvrir son onglet **Actions**. Pour inclure aussi le parcours H4, remplacer la commande Uvicorn ci-dessus par la factory hybride :

```bash
export HOSPITALOS_CU_DB=/var/lib/hospitalos/cu-sandbox.sqlite
uvicorn services.api.hybrid_app:create_computer_use_app --factory --host 127.0.0.1
```

Le worker utilise le même fichier SQLite et un endpoint Qwen 27B déjà hébergé :

```bash
python -m pip install -r services/cu_sandbox/requirements.txt
playwright install chromium
export HOSPITALOS_CU_BASE_URL=http://127.0.0.1:8000
export QWEN_BASE_URL=https://qwen.example.internal
export QWEN_API_KEY='...'
python -m services.cu_sandbox.worker --once
```

Le worker doit rester sur un réseau isolé. Le modèle ne doit recevoir aucune donnée identifiante dans cette tranche. L’étape suivante avant un connecteur réel est une qualification sur captures pseudonymisées : taux de succès par parcours, faux clics, reprise après timeout, changement de résolution et refus sur écran inattendu.

Le test navigateur est reproductible sans clé Qwen : installer les dépendances Playwright et Chromium, puis lancer `HOSPITALOS_CU_BROWSER_TEST=1 python -m pytest -q tests/hybrid/test_computer_use_playback.py`. Il utilise le vrai poste HTML et un décideur déterministe de test. Pour un Chrome système, ajouter `CU_TEST_CHROMIUM=/chemin/vers/chrome`. Ce test ne mesure pas la performance visuelle de Qwen.

## Non-validé

Le code et les tests synthétiques ne démontrent ni compatibilité avec un logiciel hospitalier réel, ni conformité HDS/SecNumCloud, ni efficacité clinique, ni autonomie. Un connecteur réel exigera une API ou un contrat d’écran versionné, une authentification de service, une politique par action, une preuve de relecture externe et un test supervisé avec l’éditeur.
