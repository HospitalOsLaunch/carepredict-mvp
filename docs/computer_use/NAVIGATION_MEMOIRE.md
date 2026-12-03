# Agent de consultation à mémoire persistante

Ce prototype retrouve le point de rendez-vous d’un bon de transport fictif sur plusieurs écrans. La fiche du bon contient le circuit. Seule la fiche du circuit contient le lieu. Le navigateur peut être fermé entre les deux. Sur le poste en cartes, il faut repasser par l’accueil, où le circuit a disparu de l’écran.

## Essayer la reprise entre deux processus

Depuis la racine du dépôt, utiliser Python 3.11 ou 3.12, Playwright et Chromium. Le mode `ocr` utilise Tesseract avec la langue `eng`. Pillow permet une seconde lecture agrandie. Pour la lecture du texte rendu, choisir `--perception dom`. Les documents du poste sont servis en mémoire, sans serveur web.

```bash
python -m pip install -r services/cu_sandbox/requirements.txt Pillow "pydantic>=2.7,<3"
python -m playwright install chromium

demo_dir=$(mktemp -d)
db="$demo_dir/navigation.sqlite"
python -m services.cu_research --db "$db" start \
    --layout cards --seed 2027 --perception ocr --steps 3 > "$demo_dir/pause.json"
cat "$demo_dir/pause.json"
episode=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$demo_dir/pause.json")
python -m services.cu_research --db "$db" resume "$episode"
python -m services.cu_research --db "$db" show "$episode"
```

On peut ajouter `--chromium /chemin/vers/chromium` aux commandes `start` et `resume`. L’exemple s’arrête à l’accueil avec le circuit `C84` associé au bon `T60`. Le second processus ouvre les circuits et sélectionne `C84`. La réponse relue est « Galerie verte ». Cinq navigations ont été effectuées au total. Un second `resume` sur cet épisode restitue le résultat déjà enregistré.

`--goal "Quel est le lieu de rendez-vous du bon T60 ?"` permet de formuler la consigne de cette graine. Le décideur local couvre cette famille de consultations en français. `--steps` borne le travail d’un appel. Le budget de douze décisions s’applique à l’épisode entier.

## Ce que l’agent peut observer et faire

| Composant | Informations et capacités |
| --- | --- |
| Poste | Chromium affiche des documents HTML fictifs embarqués. Le contexte est hors ligne, JavaScript désactivé. Seuls les GET de documents connus dans la fenêtre principale sont servis. Le catalogue peut accueillir une nouvelle maquette via `case_factory` sans ajouter de parcours au décideur. |
| Perception | Une capture PNG bornée, le titre, le texte et les libellés de liens visibles. En mode OCR, le titre et les faits viennent des pixels. Pour suivre un lien, son libellé doit aussi être ancré dans l’image et autorisé par le navigateur. |
| Décision | La politique reçoit la consigne initiale, le sujet, l’observation, les liens suivis et le circuit retenu. Elle peut suivre un lien, fournir une réponse ou s’arrêter. Les clés des pages, le corrigé et le prochain clic attendu restent privés au contrôleur. |
| Mémoire | Le journal SQLite partage le schéma d’audit, l’insertion d’événements et les transactions de la PR #57. Il conserve l’objectif, la version du poste, les transitions, les empreintes des observations et la provenance du fait mémorisé. La reprise reconstruit l’état depuis ces événements. La commande `show` ouvre le fichier en lecture seule. La présence de données du cockpit dans le fichier bloque l’accès de recherche. |
| Vérification | Le navigateur recontrôle l’empreinte avant le clic et l’écran obtenu après. Avant de mémoriser le circuit proposé, le contrôleur confirme sa présence unique sur le bon rendu. À la fin, il rouvre la fiche, contrôle l’identifiant du circuit affiché et exige un champ de rendez-vous unique. Il rapproche sa valeur du corrigé indépendant, de la page attendue et du circuit observé sur la fiche du bon. |

Deux processus qui reprennent le même épisode peuvent chacun lire un écran fictif. L’ajout au journal compare la séquence attendue en transaction : un seul avance le point de reprise. Après une coupure avant enregistrement, la seule opération à rejouer est l’ouverture d’un document statique. Les refus permanents et les cycles aboutissent à `review`. Une panne du lecteur OCR ou du service d’inférence local conserve un point de reprise.

La capture de surfaces inédites s’appuie sur la provenance des HTML fournis par le laboratoire. Le worker opérationnel de la PR #57 garde son contrôle de surface avant toute capture. Le prototype ne possède ni route d’écriture, ni bail, ni tâche approuvée. Le registre d’écriture du cockpit conserve ses vérifications d’empreinte, de bulletin, de reçu et de relecture, y compris les blocages sur un envoi incertain.

## Résultats locaux

L’unité mesurée est un **objectif vérifié de bout en bout**. Le benchmark de clics peut mesurer la précision de sélection d’un contrôle déjà désigné. Ici le décideur doit trouver lui-même le prochain lien et employer une information visible sur un écran antérieur. Aucune mesure du benchmark de clics n’entre dans les résultats.

| Expérience | Résultat |
| --- | --- |
| Ablation, texte rendu, quatre graines × deux présentations | 8/8 avec mémoire, 0/8 à objectif et observations identiques quand la mémoire est masquée avant chaque décision. Quatre arrêts dans l’annuaire et quatre cycles depuis l’accueil. |
| OCR, huit graines de mise au point × deux présentations | Lecture simple 11/16. Avec une seconde lecture agrandie en cas d’abstention 14/16, soit 7/8 par présentation. |
| OCR, quatre nouvelles graines fixées avant l’essai × deux présentations | 8/8 vérifiés. |
| Portail indépendant, conçu après le décideur | Au premier essai DOM, quatre transitions correctes, puis refus du vérificateur sur le libellé « Lieu de rendez-vous ». La relecture accepte désormais ce champ s’il est unique et concordant. Sur le portail conservé, DOM et OCR aboutissent après reprise, avec le bon T29, le circuit C45 et la réponse « Auvent nord ». L’OCR simple s’était arrêté sur un lien partiellement lu. |

Les résultats par épisode, avec la variante, l’empreinte du poste, la réponse attendue et le motif d’arrêt, sont disponibles dans [local_trials.csv](../../evidence/cu_navigation/local_trials.csv).

Les graines de l’ablation sont 2, 17, 42 et 73. Les essais de mise au point ajoutent 109, 731, 2027 et 55021. Les graines prospectives sont 813, 1911, 3802 et 9901. La graine 109 pose encore problème sur les deux présentations. Le circuit C08 est retenu sur le bon, puis son libellé est mal lu dans l’annuaire. L’agent revient à l’accueil et la détection de cycle l’arrête. Aucune mauvaise réponse n’a été acceptée pendant ces essais. Les variantes partagent un même métier et un petit vocabulaire. Elles ne permettent pas d’estimer une performance hospitalière générale.

Les mesures emploient Chromium 158, Playwright 1.62, Tesseract 5.5 (`eng`) et Pillow 13. Pour reproduire les tests navigateur, avec les dépendances de test du dépôt installées :

```bash
HOSPITALOS_CU_BROWSER_TEST=1 PYTHONPATH=src:. python -m pytest -q \
    tests/cu_research tests/hybrid/test_computer_use.py tests/hybrid/test_computer_use_playback.py
```

Pour un navigateur système, ajouter `CU_TEST_CHROMIUM=/chemin/vers/chromium` à l’environnement du test. Le test H4 historique séparé s’exécute après préparation des poids synthétiques selon le workflow `hybrid-mvp`.

## Modèle de vision local facultatif

Avec un modèle multimodal **déjà servi localement**, ajouter `--vision-endpoint http://127.0.0.1:8001 --model NOM_DU_MODELE` à `start` et à `resume`. L’adaptateur utilise un chemin Chat Completions fixe et refuse les redirections. Il transmet la capture fictive, les informations visibles, la mémoire et l’objectif. La réponse doit être rattachée à l’empreinte de cette observation. Le contrôleur vérifie ensuite le lien ou le résultat comme pour le décideur local. La qualité d’un modèle de vision-langage reste à mesurer : les essais de l’adaptateur emploient un répondant local simulé. Le démonstrateur par défaut s’exécute entièrement sur CPU avec un décideur déterministe.
