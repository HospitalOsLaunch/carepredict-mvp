# Computer Use Qwen 27B — atelier d’actions et lecteur

## Portée livrée

Dans le cockpit local, ouvrir **Actions** (`#/atelier`) → **Anticiper la tension des quatre prochaines heures**. Renseigner une relève synthétique, puis **Prévoir la tension et comparer les actions**. Le cockpit redonne la date de maintenant au scénario d’exercice ; il ne charge pas les données du jour d’un établissement. Aucun bouton ne permet de choisir arbitrairement l’action gagnante.

Le moteur H4 produit le profil d’arrivées et le risque de dépasser, à chaque demi-heure, les seuils de file, d’occupation et de charge soignante en attente. L’écran affiche pour U1 le pic de chaque risque sous le plan conservé, son heure, la valeur moyenne et le seuil physique. Ce n’est ni le risque cumulé sur quatre heures, ni le nombre d’IDE à recruter. Le risque d’occupation peut être sous-estimé.

La règle métier, distincte du modèle de prévision, compare neuf opérations et l’inaction depuis la même relève. Elle retient un levier admissible associé au pic le plus probable au-dessus ou à **50 %** (seuil de démonstration). Une réaffectation sûre qui couvre le manque prévaut sur la simple publication d’une mission ; U0 doit conserver deux IDE et ne pas être elle-même en alerte de charge. En cas d’égalité non arbitrable, d’absence de levier ou de préconditions inconnues, aucun ordre. Le système ne prétend pas simuler l’effet causal de ces neuf actions sur la tension.

| Poste fictif | Changement effectivement inscrit dans le bac à sable | Ce que cela ne fait pas |
|---|---|---|
| Planning de garde | Réaffecte le poste IDE P07 de U0 à U1 sur la garde ; met les deux effectifs à jour ensemble. | Ni changement d’un planning réel ni validation de toutes les règles RH. |
| Renforts, type Hublo | Publie la mission de remplacement R04, initialement en brouillon. | Aucune diffusion externe, candidature ou affectation d’une personne. |
| Orientation, type ViaTrajectoire | Transmet le dossier entièrement fictif D17 au SMR fictif A, présélectionné. | Ni décision clinique, ni acceptation par le destinataire, ni saisie dans ViaTrajectoire. |
| Lits et flux | Réserve le lit libre U1-04 pour le transfert T04 et passe la fiche de flux en attente de mouvement. | Le transfert physique n’est pas déclaré réalisé. |
| Bionettoyage | Transmet l’ordre validé B04 pour une chambre déjà libérée. | Ne change pas l’ordre de priorité et ne déclare pas le lit propre. |
| Accueil / affluence | Ouvre la seconde file fictive A02 si le poste et l’équipe sont prêts et l’ouverture autorisée. | Ne modifie pas le nombre d’arrivées et ne prouve pas une baisse de l’attente. |
| Flux internes | Demande un transport validé T07 si destination et transporteur sont disponibles. | Ne confirme ni réalisation ni déplacement physique. |
| Arrivées | Enregistre l’entrée administrative A12 déjà constatée. | Ne décide pas d’admettre quelqu’un. |
| Sorties | Enregistre la sortie S11 autorisée, une fois le départ physique constaté. | Ne signe pas de sortie et ne déclare pas un lit disponible. |

Le parcours distinct **Plan de garde** ne propose de changer la priorité de bionettoyage que sur une comparaison H4 appariée, vérifiée et archivée (`change_supported`). Il n’autorise pas les autres opérations. Les exercices métier en bas de l’écran **Actions** fonctionnent sans prévision : ils enseignent des mécanismes sur fiches fictives et ne remplacent jamais une prévision H4 indisponible.

Le modèle est `Qwen/Qwen3.5-27B`, appelé par une API compatible OpenAI. Il reçoit la capture autorisée, les choix visibles et la mémoire du passage. Les paramètres métier viennent de la proposition figée par le serveur (archive H4 ou scénario d’atelier), jamais du modèle.

## Boucle et responsabilités

1. **Représenter** : `POST /hybrid/cu/exercises/{key}/context` journalise les faits structurés, leur date d’effet et leur réception serveur. Les deux dates doivent être connues à la coupure de prévision. Un changement de relève invalide l’ordre non écrit. Le bac à sable utilise des unités et objets fictifs, isolés par exercice.
2. **Simuler et recommander** : `POST /hybrid/latent/scenarios` émet le bulletin. `POST /hybrid/cu/exercises/{key}/forecasts/{id}/recommend` relit l’archive serveur du même site ; il n’accepte ni risque ni gagnant dans la requête. Chaque option porte ses préconditions et son effet administratif immédiat. Le plan, les empreintes du modèle, des entrées, de l’archive et de l’ordre sont liés. `GET /hybrid/cu/tasks/{episode}/comparison-check` rejoue la comparaison sur les éléments figés ; un reçu ou un score fourni par l’agent ne suffit pas.
3. Pour une première écriture H4, l’approbation exige la révision opérationnelle courante. Deux bulletins contradictoires au même instant suspendent cette décision jusqu’à un bulletin plus récent ; les preuves antérieures restent consultables. Le worker vérifie la référence avant son premier clic et le poste la verrouille jusqu’à la fin de sa transaction d’écriture. Une personne approuve l’empreinte exacte. Ce geste ne lance pas de clic dans la requête HTTP.
4. Le worker réserve la tâche pour 90 secondes. Pendant la consultation, la saisie ou la relecture, il tente de renouveler ce bail toutes les 20 secondes, dans une limite de 10 minutes par passage. Cela ne prolonge jamais le délai métier de la demande. Si le worker s’arrête, le bail expire au plus tard 90 secondes après le dernier renouvellement.
5. Le contrôleur lie chaque réponse à la capture et à la mémoire de la décision. Il exige une confiance ≥ 0,80. La consultation permet un lien visible unique. La saisie exige le contrôle exact de la commande approuvée.
6. Dans l’atelier, l’écriture conditionnelle compare l’état réel de la fiche à l’état approuvé, puis inscrit sa modification et le reçu dans une seule transaction. Une fiche modifiée entre-temps provoque un refus. Le poste relit le résultat par une requête distincte et le registre vérifie à nouveau la fiche et le reçu. Un clic seul n’est jamais une preuve de réussite.

## Mémoire du worker

Le module `services.cu_sandbox.worker` utilise la navigation par défaut pour les neuf opérations et la priorité de bionettoyage du Plan de garde. Dans **Actions**, après approbation, ouvrir **Suivre l’agent en direct**. Le lecteur affiche la consigne, le poste retenu, les liens suivis et les captures de consultation.

1. Dans un navigateur isolé, le worker affiche un répertoire fictif construit à partir des opérations du bac à sable. La disposition et l’ordre varient par exercice. Qwen choisit l’action dans le catalogue, lit sa fiche avec le contrôleur et rejoint l’annuaire. Le contrôleur extrait le nom du poste sur la fiche vérifiée. Qwen doit réutiliser cette information pour choisir le poste dans l’annuaire.
2. Chaque transition validée est enregistrée dans le journal de l’épisode avec l’empreinte de la commande, la version du répertoire et les empreintes des deux écrans. Une erreur de destination laisse le dernier point de reprise utilisable. Le lecteur présente ces étapes comme des consultations.
3. Le worker vérifie que la fiche de destination propose l’action approuvée. Il ferme le navigateur de consultation puis ouvre le poste de saisie de l’API dans un autre navigateur. Il contrôle la référence avant la consultation et après les décisions du modèle en saisie. La confirmation exige également une concordance entre le bouton sélectionné, le statut affiché et la commande.
4. Après une interruption avant envoi, attendre l’expiration du bail si nécessaire et approuver à nouveau la commande encore valide dans le cockpit. Le worker relit la source du poste mémorisé et vérifie le dernier écran avant de continuer. La sélection éphémère de l’ancien navigateur doit être refaite. Une divergence du catalogue ou du contexte bloque la saisie.
5. Si un reçu existe, **Reprendre la relecture** va directement au contrôle du reçu, même sans configuration Qwen. Un envoi incertain reste bloqué.

Le parcours nominal comporte trois décisions de consultation et deux décisions de saisie. Les cinq inférences et le navigateur doivent terminer avant la fin du bail renouvelé. Les tests de bout en bout emploient le vrai client HTTP avec un répondant déterministe local. La latence et le taux de réussite de Qwen restent à mesurer. Le [protocole de recherche](NAVIGATION_MEMOIRE.md) garde sa base SQLite dédiée et ses résultats de consultation séparés.

## Suivi et relecture

**Suivre l’agent en direct** affiche les captures du worker, sa cible et la transcription horodatée. Cliquer sur **Pause**, déplacer le curseur ou choisir une étape pour revoir le passage à 1×, 2× ou 4×. Le marqueur de clic est positionné sur l’image qui a servi à la décision ; la vérification finale se réfère à la capture de relecture. Le lecteur ne prend jamais le contrôle. Si le worker ne tourne pas, il ne montre aucune scène inventée.

Le dernier passage reste consultable après un rechargement dans le même onglet. Seule la capacité de lecture est conservée en session ; elle n’autorise ni approbation ni écriture. Le registre ne conserve que des empreintes des capacités. Un bail worker distinct est exigé pour la saisie. Les captures n’incluent ni la barre d’adresse, ni le reçu brut, ni les secrets ; les captures de consultation sont limitées aux documents intégrés au répertoire. Le poste de saisie exige toujours une surface reconnue avant capture. Seules les origines de boucle locale sont acceptées pour le poste. Les données de lecture expirent après sept jours ; les enregistrements expirés sont purgés au démarrage ou à la création d’un nouvel exercice. Le journal de décision est distinct. Pas de gestion d’identités hospitalières ou multi-sites dans cette version.

Les phases, empreintes et transitions sont conservées dans SQLite. Le cockpit et `GET /hybrid/cu/tasks/{episode}` restituent les tentatives dans l’ordre : **échec avant écriture**, **refus confirmé par le poste (aucune écriture)**, **envoi incertain**, **écriture enregistrée mais non vérifiée**, ou **réussite vérifiée par relecture**. Pour un reçu déjà inscrit, l’opérateur choisit **Reprendre la relecture** : le poste vérifie le reçu et l’approbation d’origine, sans nouveau clic de saisie ni nouvel événement d’approbation. Après une expiration de bail, seul un refus de première écriture prouvé par le poste et rattaché à cet envoi permet de conclure « non écrit ». Un envoi sans reçu ni preuve reste incertain et ne peut pas être répété. Un échec passé reste dans l’export JSON après une reprise réussie. L’effet sur la tension reste **non mesuré**, même en cas de réussite. Le token de bail et `QWEN_API_KEY` ne sont jamais envoyés au navigateur du cockpit ni au modèle.

## Démarrage local isolé

L’API par défaut reste en observation seule et n’expose aucune route Computer Use. Pour les exercices de règles sans charger le world model :

```bash
export HOSPITALOS_CU_DB=/var/lib/hospitalos/cu-sandbox.sqlite
uvicorn services.api.computer_use_routes:create_workshop_app --factory --host 127.0.0.1 --port 8000
```

Lancer le cockpit local (`cd web && npm ci && npm run dev`), puis ouvrir son onglet **Actions**. Pour le parcours complet, préparer les poids synthétiques depuis un checkout du dépôt et utiliser la factory hybride :

```bash
export HOSPITALOS_CU_DB=/var/lib/hospitalos/cu-sandbox.sqlite
PYTHONPATH=src:. python -m scripts.evaluate_latent_world --prepare-cockpit
uvicorn services.api.hybrid_app:create_computer_use_app --factory --host 127.0.0.1
```

Le worker utilise le même fichier SQLite et un endpoint Qwen 27B déjà hébergé :

```bash
python -m pip install -r services/cu_sandbox/requirements.txt
playwright install chromium
export HOSPITALOS_CU_BASE_URL=http://127.0.0.1:8000
export QWEN_BASE_URL=https://qwen.example.internal
export QWEN_API_KEY='...'
# Facultatif si Chromium est déjà installé sur le système
# export HOSPITALOS_CU_CHROMIUM=/chemin/vers/chromium
python -m services.cu_sandbox.worker --once
```

Le worker doit rester sur un réseau isolé. Le modèle ne doit recevoir aucune donnée identifiante dans cette tranche. L’étape suivante avant un connecteur réel est une qualification sur captures pseudonymisées : taux de succès par parcours, faux clics, reprise après timeout, changement de résolution et refus sur écran inattendu.

Le test navigateur est reproductible sans clé Qwen : installer les dépendances Playwright et Chromium, puis lancer `HOSPITALOS_CU_BROWSER_TEST=1 python -m pytest -q tests/hybrid/test_computer_use_playback.py`. Il utilise le vrai poste HTML et un décideur déterministe de test. Pour un Chrome système, ajouter `CU_TEST_CHROMIUM=/chemin/vers/chrome`. Ce test ne mesure pas la performance visuelle de Qwen.

## Validité de l’ordre et reprise

La limite d’écriture des politiques H4 v2 est exclusive : au plus 30 minutes depuis l’observation physique, même si le serveur vient de recevoir le bulletin. La relève métier et le créneau ou le pic peuvent la raccourcir. Une preuve v1 reste consultable mais ne peut pas autoriser une nouvelle écriture ; un reçu concordant reste relisible sur la base de l’approbation d’origine, sans en créer une autre. Le statut, le journal et la vérification de comparaison exigent le même droit de lecture par épisode que le player (`X-CU-Viewer`). L’ouverture du poste nécessite un bail de worker qui n’apparaît ni dans l’URL ni dans le HTML.

Après interruption, le journal distingue absence d’écriture, envoi incertain et reçu non vérifié. Un envoi incertain sans reçu ne peut pas être répété. À la migration, un ancien envoi qui ne peut pas être rattaché à son bail reste incertain, même si sa requête parvient au poste. Une relecture déjà en file dont le reçu manque reste également incertaine ; le passage du temps ne prouve pas une absence d’écriture. Après vérification du poste, l’opérateur peut clôturer définitivement un envoi incertain sans reçu. La confirmation inscrit `operator_closed_uncertain` dans le journal et passe la tâche à `closed_uncertain`. La tentative reste indéterminée et aucun renvoi n’est possible sur cet épisode.

Si SQLite signale que le bulletin H4 est occupé pendant la saisie, le poste annule la transaction de saisie et journalise la preuve associée à cet envoi. Une fois le verrou libéré, choisir **Actualiser la demande** puis vérifier et approuver à nouveau si la proposition reste valide. Une erreur réseau seule ne constitue jamais cette preuve. Le reçu confirme l’écriture dans le poste fictif, pas l’effet de cette écriture sur la tension.

## Non-validé

Le code et les tests synthétiques ne démontrent ni compatibilité avec un logiciel hospitalier réel, ni conformité HDS/SecNumCloud, ni efficacité clinique, ni autonomie. Un connecteur réel exigera une API ou un contrat d’écran versionné, une authentification de service, une politique par action, une preuve de relecture externe et un test supervisé avec l’éditeur.
