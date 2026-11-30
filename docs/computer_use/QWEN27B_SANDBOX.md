# Computer Use Qwen 27B — bac à sable du plan de garde

## Portée livrée

Cette boucle transforme uniquement une recommandation `change_supported` du plan de garde H4 en demande de priorité de bionettoyage sur un **poste fictif**. Elle ne se connecte à aucun DPI, logiciel de lits ou outil de bionettoyage hospitalier.

Le modèle est `Qwen/Qwen3.5-27B`, appelé par une API compatible OpenAI. Il voit une capture PNG du poste fictif et choisit un contrôle visible. Il ne construit jamais les arguments métier : unité, créneau, archive et empreintes proviennent de l’archive serveur immuable.

## Boucle et responsabilités

1. Le cockpit crée un exercice et remplace le site du scénario par l’identifiant synthétique retourné.
2. L’API archive la comparaison live. Une proposition n’existe que si le plan, le créneau et le bras `shift-change` concordent.
3. Une personne approuve l’empreinte exacte. Ce geste ne lance pas de clic dans la requête HTTP.
4. Un worker séparé prend un bail de 90 secondes, ouvre Chromium et transmet uniquement les captures du poste fictif à Qwen.
5. À chaque étape, le contrôleur exige l’empreinte de la capture, une confiance ≥ 0,80 et le contrôle attendu. Toute divergence retourne la tâche en revue humaine.
6. Le poste inscrit une demande idempotente. Le worker relit le reçu complet et le ledger vérifie chaque champ avant l’état `verified`.

Les phases, empreintes et transitions sont conservées dans SQLite. Un timeout après le clic reprend par une relecture ; il ne reclique pas. Le token de bail et `QWEN_API_KEY` ne sont jamais envoyés au navigateur du cockpit ni au modèle.

## Démarrage local isolé

L’API par défaut reste en observation seule et n’expose aucune route Computer Use. Pour le bac à sable :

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

## Non-validé

Le code et les tests synthétiques ne démontrent ni compatibilité avec un logiciel hospitalier réel, ni conformité HDS/SecNumCloud, ni efficacité clinique, ni autonomie. Un connecteur réel exigera une API ou un contrat d’écran versionné, une authentification de service, une politique par action, une preuve de relecture externe et un test supervisé avec l’éditeur.
