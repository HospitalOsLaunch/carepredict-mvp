# Pilote en établissement · Qualifier les gardes avant de mesurer la performance

**Question proposée au DIM et aux cadres.** Dans une unité receveuse, la file des patients en attente d’un lit va-t-elle franchir son seuil dans les quatre heures après le point de garde ? Une unité donneuse peut-elle mettre à disposition une fraction d’ETP infirmier pendant la période proposée ? Le cadre doit valider la définition de la file, son seuil par unité, la compétence requise, la durée utile du prêt et le plancher de présence du donneur. Cette proposition de périmètre reste à confirmer par un établissement.

## Lot à produire sur site

1. **Le responsable du planning** fixe la population à évaluer avant d’examiner les tensions. Exporter les gardes sur la période retenue, avec un point de décision par garde, le couple donneur–receveur et les gardes calmes ou dépourvues de données. Consigner la source et l’heure d’enregistrement du planning. Un horaire de décision décalé reste recevable tant qu’il appartient à la garde prévue.
2. **Les cadres des deux unités** confirment le sens et l’unité de chaque donnée. La « file » désigne ici des patients en attente de lit. Le nombre de patients en attente de premier médecin, le nombre total de présents, les transmissions SIIPS et les minutes de soins en attente ont des significations différentes. Déclarer les dépendances hors du couple, notamment les autres prêts. Un périmètre ouvert sur des affectations externes exigera un export plus large pour interpréter la décision.
3. **Le DIM et la DSI** relient les sources métier à trois fichiers JSONL. Conserver le journal de provenance dans l’établissement. Utiliser des identifiants locaux pseudonymisés pour les séjours. L’heure de disponibilité correspond au premier moment où HospitalOS pouvait effectivement connaître l’information, ou à un substitut transactionnel documenté. Une extraction réalisée aujourd’hui ne prouve pas l’heure de disponibilité historique. Le contrat Nantes existant prévoit une maille horaire. Vérifier la présence d’événements ou de photographies sources permettant une maille de trente minutes avant d’utiliser cette branche.
4. **Le référent du pilote** examine la couverture et les motifs d’exclusion par signal avant de lancer les calculs de performance. Rendre compte des gardes prévues, entrées qualifiées, prêts faisables et suivis complets. Réconcilier le total du calendrier indépendant avec le registre des gardes. Le script ne peut pas déceler des gardes que le site a omises de ce calendrier. Les données et les prévisions individuelles restent sur site.

## Fichiers et horloges

| Fichier | Grain et contenu |
|---|---|
| `calendrier.jsonl` | Une garde par ligne. `hospital_id`, `shift_id`, `source`, `registered_at`, `start`, `end`, `donor`, `receiver`, `loan_start_at`, `loan_fte`, `loan_minutes`. La fenêtre est fermée à gauche et ouverte à droite. Le planning doit être enregistré au plus tard à son début. |
| `captures.jsonl` | Un paquet par garde disponible. `hospital_id`, `shift_id`, `decision_at`, `observed_at`, `receipts`. La décision peut intervenir après la dernière photographie complète des deux unités. Chaque reçu contient `unit`, `signal`, `slot`, `source`, `observed_at`, `available_at`, `revision` et `value`. `slot` et `revision` valent respectivement 0 et 1 par défaut. |
| `suivis.jsonl` | Étiquettes indépendantes, facultatives pour qualifier l’entrée. Une ligne contient `shift_id` et l’objet `truth` du rejeu H4 : établissement, décision, huit observations horodatées des deux unités, intervention ultérieure vraie/fausse/inconnue. Avec une mesure initiale retardée, ajouter `truth.origin_observation` à l’heure de décision pour établir un nouveau franchissement dès le premier créneau. |

Toutes les dates ont un fuseau explicite. La dernière photographie est le slot 0 et les cinq précédentes sont les slots −5 à −1, chacun sur sa vraie demi-heure. La date de dernière mesure peut précéder l’émission de sept minutes, une heure ou davantage. Le contrôle conserve cette ancienneté dans la requête de calcul.

| Famille | Valeur à fournir pour **chaque** unité |
|---|---|
| Six photographies par unité | Pour chaque slot, cinq reçus distincts : `waiting` (patients en file), `occupied` (lits occupés), `nursing_backlog_minutes` (minutes de soins en attente), `arrivals` (arrivées de la demi-heure), `staffing_delta` (variation de l’effectif IDE). |
| Configuration connue | Un reçu pour chacun de `beds`, `nurses`, `arrivals_per_hour`, `thresholds` et `outgoing_edges`. Les seuils incluent un `minimum_nurses` explicite. La déclaration des liens sortants porte sur l’unité source du reçu. |
| Recensement et mesures déjà engagées | `stays` contient le recensement complet à la dernière photographie, chaque séjour étant rattaché à son unité. `commitments` est le registre complet des prêts sortants. Un tableau vide `[]` avec source et dates atteste une absence connue. Une source muette ou une valeur inconnue reste manquante. Pour un prêt maintenu sur plusieurs photographies, fournir sa référence temporelle absolue `reference_at` pour que les recalculs conservent son échéance. |
| Bulletins datés | Trois reçus distincts : `programmed_activity`, `weather_anomaly`, `gathering_activity`. La valeur de chaque bulletin contient `starts_at` (début de validité), `step_minutes`, `values` et `semantics: "piecewise_constant"`. Les indices doivent couvrir H4 depuis la décision. Lorsque des périodes chevauchent deux créneaux, le contrôle calcule leur moyenne par durée de recouvrement. L’heure d’émission et l’heure d’entrée en vigueur sont distinctes. Une grille périmée ou trop courte est exclue. |

Une ligne absente, une valeur nulle, une source inconnue, une heure de disponibilité inconnue et une seule révision tardive ont des motifs distincts. Pour un même slot et une même source, conserver la révision la plus élevée effectivement disponible à la décision. Un doublon identique est idempotent. Deux contenus ou provenances contradictoires à la révision retenue entraînent une exclusion. Le rapport calcule les quantiles 50 et 95 du délai en minutes sur les reçus sélectionnés dont les deux horloges sont connues, en incluant le premier reçu tardif lorsque rien n’était disponible. Le nombre de délais mesurés accompagne chaque quantile. Les heures de publication des bulletins sont traitées comme dates de production du signal.

Les données admissibles alimentent directement `ScenarioRequest`. Une garde dont les informations sont complètes mais où le plancher de présence empêche le prêt reste qualifiée pour la prévision. Un début de prêt antérieur à la décision et une fin de prêt hors de H4 sont comptés séparément. Le plan porte sa référence absolue `reference_at` égale à la décision de la capture. Le départ planifié garde ainsi la même heure physique lorsque le serveur reçoit la requête plus tard. À la livraison, l’API vérifie à nouveau si le départ reste possible. Si le prêt est admissible, la requête exportée contient le plan `pilot-nursing-loan`. Le contrôle vérifie la cohérence physique du recensement et des deux unités, ainsi que les horloges et les contraintes du contrat en vigueur. Les champs valides ne prouvent ni l’exactitude des mesures sources, ni la capacité prédictive du modèle, ni le bénéfice causal du prêt.

## Exécuter

Depuis la racine du dépôt HospitalOS, sur la machine du site :

```bash
PYTHONPATH=src:. python -m scripts.latent_pilot_readiness pilot \
  calendrier.jsonl captures.jsonl --followup suivis.jsonl \
  --provenance hospital --origins origines_valides.jsonl > couverture.json
```

Le fichier de sortie des entrées valides doit être neuf pour éviter d’écraser une extraction antérieure. La valeur `--provenance hospital` est une déclaration du producteur. Les sources doivent pouvoir être auditées localement. `coverage` est la proportion d’entrées admissibles parmi **toutes** les gardes du calendrier. Un calendrier vide produit une couverture indéterminée. Les gardes dont le suivi manque restent au dénominateur. Une capture mal formée mais rattachable est comptée comme exclusion. Un identifiant absent du calendrier ou dupliqué est une anomalie de rapprochement à corriger.

Le dossier `LATENT_PILOT_READINESS_EXAMPLE` contient trois fichiers synthétiques exécutables avec la même commande, en choisissant `--provenance synthetic`. Pour le rejeu factuel, fournir les entrées valides à `scripts.replay_latent_shifts predict`, puis les objets `truth` seuls à `score` pour les origines retenues. Les prévisions doivent être figées avant l’ouverture des étiquettes. Pour le cas étalon de trois gardes, la deuxième garde ne fournit aucune capture et la troisième ne fournit aucun registre d’engagements pour la receveuse. La seule garde retenue comporte un relevé reçu sept minutes après sa mesure, un prêt prévu à 09 h, encore admissible, et un suivi complet.

## Mettre en concordance un suivi H4 et un suivi H8

Le contrôle habituel reste strict : un suivi H8 n'est pas un suivi H4 natif. Pour rapprocher les **mesures** sur site, ajouter `--concordance-h4 concordance.jsonl` à la commande `pilot` ci-dessus et fournir `--followup`. La sortie doit être un fichier neuf. Le rapprochement n'utilise que les gardes dont l'entrée est valide, mais ne change ni le calendrier ni la couverture des entrées.

| Suivi disponible pour la même garde | Résultat dans le journal |
|---|---|
| H4 natif complet | `native_h4` : conserver les huit relevés à +30 min, …, +4 h. |
| H8 seul, non lié à une prévision, à une version ou à un plan exécuté ; absence de nouvelle action explicitement attestée sur les huit heures | `h8_prefix_only` : exporter les huit premiers relevés avec leurs heures de mesure **et** de disponibilité ; ne jamais interpoler ni inclure les heures suivantes. |
| Un H4 et un H8 | Compter la garde **une seule fois**, en H4 natif, si les huit relevés communs (y compris les heures de réception) concordent, que les états initiaux fournis ne se contredisent pas et que les expositions sont compatibles. Sinon exclure. |
| Autre site, autre décision, unités différentes, grille incomplète, double horizon identique, exposition H8 non démontrée ou H8 lié à une prévision/un plan | Aucun préfixe retenu. Un identifiant hors calendrier bloque le lot. Une capture décalée exige toujours un relevé indépendant à la décision. |

Un export comporte une ligne par garde à entrée valide, avec le statut, la provenance déclarée, l'horizon de chaque source et l'empreinte SHA-256 du `truth` validé (JSON à clés triées). Le champ `observations_complete_not_before` indique la dernière réception des observations de la source entière ; ce n'est pas une date d'attestation de l'exposition. Pour les gardes concordantes, il contient aussi les huit observations. `h4_observation_concordance.with_h4_observations` additionne gardes natives et préfixes ; `replayable_with_observed_followup` continue de ne compter que les gardes natives. Le journal reste sur site : **ce n'est ni un fichier de score live ni un reçu d'exécution**. Un préfixe H8 est une observation rétrospective, pas une information que le cockpit connaissait à H4. Aucun identifiant d'émission n'est fabriqué et aucun résultat n'est envoyé à l'API.

Dans le lot synthétique livré : **3 gardes planifiées, 1 entrée valide, 1 suivi H4 natif, aucun H8**. Les cas H8 et les contradictions sont testés avec des variantes synthétiques distinctes ; ils ne changent pas ces effectifs.

## Qualification au 29 novembre 2026

- **Nantes.** Le reçu G1e du 10 novembre et les documents `docs/nantes/extract_spec.md` et `quality_gates.md` décrivent la préparation et un contrôle de colonnes. La recherche actualisée dans les fichiers du projet et les documents partagés accessibles n’a identifié ni calendrier de gardes du pilote ni extraction SIH exploitable. Couverture hospitalière indéterminée. Les responsables du site et leur accord sur le périmètre restent à confirmer.
- **Québec.** Le contrôle `public-quebec` a lu l’archive horaire versionnée. Ses lignes décrivent des urgences entières. Les patients en attente d’une première prise en charge et les taux d’occupation de civières ne permettent pas de constituer les paires d’unités de soins et les états demandés. Aucun dénominateur de gardes internes ne peut être déduit de ce fichier. Le reçu agrégé contient les effectifs lus et la version exacte.
- **Exemple synthétique.** La commande du pilote et les deux commandes de prédiction et de score ont été exécutées sur la garde admissible. Le résultat établit le fonctionnement du raccordement. Aucun score d’exactitude hospitalier n’est déduit de cette vérification.

Documents associés : [spécification d’extraction Nantes](../nantes/extract_spec.md), [rejeu public HospitalOS](REAL_PRESSURE_REPLAY_REPORT.md), [archive des urgences du Québec](https://github.com/Arephan/quebec-er-wait-times/tree/5627c1c5119faacb2f6c094dedf148c7d5c3013c).
