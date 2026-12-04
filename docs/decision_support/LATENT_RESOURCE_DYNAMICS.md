# Quand une équipe ou une place sera-t-elle de nouveau disponible ?

**MAIN-H4-07 · Durées et demandes apprises en rejeu H4/H8 · G2 NO-GO**

Une équipe en mission depuis 45 minutes peut se libérer avant H4 et repartir aussitôt pour une autre unité. La probabilité de restitution et la probabilité de disponibilité répondent donc à deux questions différentes.

Dans **Dynamique apprise**, activer le [partage entre unités](LATENT_SHARED_RESOURCES.md) puis **Apprendre les occupations et les nouvelles demandes**. Faire varier l’ancienneté de la mission, la demande extérieure ou la capacité. Choisir un plan de priorité puis une heure. Le cockpit présente le délai restant au relevé, la capacité mobilisable à l’heure choisie et l’attente que ce plan déplace. Les données de cette garde sont fictives.

## Périmètre

Le moteur ajuste des lois statistiques sur l’historique fourni à chaque rejeu. Les poids de GraphWorld restent identiques. Le calcul est local à l’établissement. Il n’existe ici aucune ingestion automatique, adaptation persistante de ces lois, mutualisation interhospitalière ni autorisation d’action. L’API limite ce mode au rejeu, avec `comparison_only`, sans référence opérationnelle. Le comportement historique reste accessible en omettant `resource_learning` et en conservant les durées fixes.

## Construire une requête

Pour obtenir un exemple JSON complet reproductible depuis la racine du dépôt, avec les dépendances du cockpit installées, exécuter la commande suivante. Envoyer sa sortie à `POST /hybrid/latent/scenarios/replay` dans un environnement de développement synthétique.

```sh
PYTHONPATH=src:. python - <<'PY'
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.check_latent_resource_dynamics import packet
print(ScenarioRequest.model_validate(packet()).model_dump_json(indent=2))
PY
```

1. Déclarer les identités physiques et les plages protégées dans `shared_resources`. Remplacer la durée d’un besoin partagé par `"hold_minutes": "learned"` pour apprendre son occupation. Une date dédiée reste garantie. Représenter aussi son occupation dans les plages protégées si elle utilise le même parc.
2. Ajouter `resource_learning.observed_at`, date du relevé du parc, comprise entre le relevé des unités et la réception de l’inventaire. Toutes les informations doivent être connues à la décision. Le site des historiques et de l’inventaire doit correspondre au site du relevé. L’appelant reste responsable de la provenance et de la déduplication physique.
3. Fournir dans `service_history` une observation par couple `resource` et `operation_id`, avec `hospital_id`, `started_at`, `observed_until`, `available_at` et `status`. Utiliser `completed` à la remise à disposition ou `right_censored` si le suivi finit avant celle-ci. Le suivi s’arrête au plus tard au relevé du parc. Inclure exactement les types appris, au plus 4 096 observations au total.
4. Dans `active`, indiquer `asset_id` et `started_at` pour une occupation en cours dont la fin est incertaine. Une fin garantie se déclare comme plage protégée. Une occupation incertaine déjà active et une plage protégée qui pourrait la chevaucher sont incompatibles.
5. Dans `streams`, décrire chaque flux extérieur par `id`, les listes de ressources compatibles `transport` et/ou `smr`, puis `history`. Chaque journée donne `hospital_id`, `day_utc`, `available_at` et 24 valeurs `counts`. Compter les demandes devenues éligibles, y compris celles encore en attente. Zéro signifie une heure observée sans demande. Une valeur nulle signifie une heure non couverte. Chaque heure renseignée doit être terminée au relevé et à la réception de ses données.
6. Dans `waiting`, conserver chaque demande extérieure déjà en file avec `id`, `stream_id` et `ready_at`. Exclure des flux extérieurs tous les séjours déjà simulés individuellement et les réservations déjà servies. Une demande conjointe compte une seule fois. Sa prise des deux ressources est simultanée.
7. Pour une suspension annoncée, renseigner `streams[].suspensions` avec des intervalles disjoints `start_at` inclus, `end_at` exclu et `available_at` au plus tard à la décision. Pour une suspension déjà en vigueur, déclarer la partie restante à partir de la décision. Seules les nouvelles demandes du flux pendant ces intervalles disparaissent. Le moteur conserve la file, les occupations et les tirages hors suspension.

## Hypothèses et horloges

- **Avant le départ**, séparer les prérequis, la préparation finale et l’attente d’une capacité compatible. Le séjour quitte l’unité à l’affectation. La même réalisation alimente la sortie individuelle, les trajectoires collectives et le bionettoyage éventuel. Les [délais de prérequis](LATENT_RESIDUAL_DELAYS.md) ont leur propre historique.
- **Après l’affectation**, mesurer toute la durée jusqu’à réutilisation, retour de l’équipe ou remise à disposition de la place compris. Exclure l’attente préalable de cet historique. Une Weibull par type de ressource prend en compte la censure à droite. Elle exige au moins cinq fins observées, avec au moins deux durées distinctes. Pour une occupation d’âge \(a\), la survie résiduelle à \(u\) vaut \(S(a+u)/S(a)\). Le cockpit signale un P90 dépassant le suivi maximal. Les intervalles conditionnent sur les paramètres ajustés.
- **Nouvelles demandes**. Pour chaque flux et heure UTC, le taux de Poisson vaut \((n_h+\bar\lambda)/(e_h+1)\), où \(n_h\) compte les demandes, \(e_h\) les heures observées et \(\bar\lambda\) le taux horaire global du flux. Les heures sans couverture reprennent ce taux global. Les instants sont uniformes dans chaque fraction d’heure. Le tirage commence au relevé du parc, même en cas de retard de réception. Les séjours du relevé des unités restent éligibles au plus tôt à la décision.
- **Affectation**. La politique voit la file éligible, les disponibilités courantes et les engagements connus. Elle ignore les demandes futures et la réalisation future des durées. Une occupation apprise sans borne garantie attend la fin du dernier engagement protégé sur la ressource considérée. Ce choix prudent peut laisser des intervalles inutilisés. Une occupation fixe peut utiliser un intervalle suffisant. Les tirages de demande et de durée sont appariés entre plans par identité, indépendamment de l’ordre de service. Une priorité peut allonger l’attente extérieure.
- **Lecture**. À chaque demi-heure \(t\), `dispatch.resource_steps` décrit l’état juste avant \(t\). Les cumuls couvrent la période depuis la décision incluse jusqu’à \(t\) exclu. Les prises et restitutions excluent les plages protégées. La capacité libre tient compte de toutes les occupations. La capacité mobilisable ajoute la règle prudente pour une demande de durée incertaine, avant les compatibilités propres à cette demande. Les indicateurs extérieurs comptent les arrivées, le stock en attente et la somme des minutes en file pendant cette période. Ces demandes ne créent aucun patient dans les unités suivies.
- **Limites du rejeu**. H4 et H8 partagent la même génération jusqu’à H24 après décision. Ensuite la file se vide sans nouvelle arrivée. Les écarts jusqu’au départ peuvent donc sous-estimer l’attente tardive. Le contrat accepte huit flux, 366 jours par flux, 64 demandes héritées, 64 nouvelles demandes attendues au total par futur et 128 réalisées. Un dépassement est refusé. Les intervalles horaires entièrement suspendus sont ignorés. Pour une suspension partielle, les plafonds s’appliquent avant retrait des arrivées suspendues afin de préserver les tirages.
- **Traçabilité**. L’archive conserve la requête, la version du moteur et le résultat. Les lois entrent dans l’empreinte de calibration. La réponse expose les effectifs, les taux, les paramètres, les suspensions et trois exemples d’affectation. Les dates des traces sont exprimées en minutes depuis le relevé des unités.

## Diagnostic de développement synthétique

Lancer `PYTHONPATH=src:. python -m scripts.check_latent_resource_dynamics`. Une équipe dessert deux séjours prêts aux minutes 70 et 130. Le script génère 240 occupations avec censure indépendante et 28 jours de comptages. Pour chaque âge initial de mission (15, 60, 120 minutes), il compare 256 futurs à 3 000 trajectoires d’un simulateur FIFO distinct. Chaque régime comporte donc 9 000 trajectoires de contrôle. Le comparateur fixe utilise la médiane des seules occupations terminées. Le score de Brier moyen évalue deux probabilités individuelles de sortie avant H4. Plus il est faible, mieux c’est.

| Régime et information disponible | Sorties prévues à H4 | Brier sorties | Brier équipe occupée |
|---|---:|---:|---:|
| Stable, durée fixe sans nouvelles demandes | 2,000 | 0,3949 | 0,9658 |
| Stable, occupations apprises seules | 1,878 | 0,3264 | 0,2059 |
| Stable, occupations et demandes apprises | 1,211 | 0,1857 | 0,0331 |
| Arrêt des demandes, durée fixe | 2,000 | 0,0449 | 0,4916 |
| Arrêt des demandes, occupations apprises seules | 1,878 | 0,0413 | 0,2527 |
| Arrêt imprévu, occupations et demandes apprises | 1,211 | 0,2053 | 0,4739 |
| Arrêt annoncé, mêmes historiques et suspension explicite | 1,878 | 0,0413 | 0,2527 |

Le contrôle donne 1,210 sortie en régime stable et 1,910 après arrêt. Le générateur stable suit les familles statistiques du modèle, ce qui favorise ce dernier. La rupture imprévue inverse le résultat. Seul le dernier bras reçoit l’annonce. Ce diagnostic à une équipe porte sur l’allocation isolée, avec un seul historique synthétique. Il ne qualifie ni GraphWorld, ni la précision SMR, ni la qualité des décisions en hôpital.

### Coût du rejeu

La commande précédente avec `--latency` chronomètre le parcours API local avec archivage et sans réseau externe. Deux séjours, une équipe, trois plans, 64 futurs, trois requêtes de chauffe puis 40 mesures par mode, alternées avec graines appariées. Le mode fixe bloque l’équipe 30 minutes puis suppose 75 minutes par mission. Le mode appris transmet l’historique, ajuste les lois et simule les demandes concurrentes. La mesure inclut donc le coût de la fonctionnalité complète.

Mesure locale du 4 décembre 2026. La médiane passe de 43,04 à 81,71 ms et le P95 de 76,21 à 228,75 ms. **Le seuil candidat de +10 % au P95 est dépassé sur ce cas.** Ce petit échantillon sur une machine ne suffit pas à estimer le coût en production. Le mode appris reste facultatif et limité au rejeu.

### Qualification restante

Exécuter `pytest -q tests/hybrid/test_latent_resource_dynamics.py tests/hybrid/test_latent_shared_resources.py` pour les invariants. Avant toute promotion, évaluer sur des univers distincts la censure informative, les variations par équipe, les séjours SMR longs, les pointes corrélées entre flux, les changements de régime et les effets des actions sur la demande. Le modèle actuel suppose des flux exogènes indépendants et une loi commune par type au sein du site. Mesurer aussi la calibration, le regret décisionnel, les effets locaux, les lits prêts, la charge infirmière et la latence en charge représentative. La valeur ajoutée d’un graphe hétérogène reste à établir.
