# Transport et aval SMR partagés entre unités

**MAIN-H4-07 · Comparaison expérimentale en rejeu H4/H8. G2 reste NO-GO.**

Pour le mode à durées fixes décrit ici, dans **Dynamique apprise**, cocher **Partager les transports et les places en SMR entre unités**. Choisir la capacité puis un plan de priorité. Le cockpit affiche les sorties attendues à l’horizon, le temps cumulé avant affectation, la variation des délais de sortie et le risque de retard de chaque unité. Déplier les affectations pour lire les horaires et les engagements protégés du futur choisi.

## Ce que montre la garde fictive

Trois séjours, une équipe déjà engagée pendant la première heure, deux places immobilisées 24 heures après attribution. Avec les 48 futurs de la démonstration, donner la priorité à U2 redistribue le délai de sortie.

| Unité | Sorties attendues à H4 au maintien | Avec priorité U2 | Variation moyenne du délai |
|---|---:|---:|---:|
| U0 | 0,646 | 0,542 | +161,25 min |
| U1 | 0,646 | 0,458 | +277,50 min |
| U2 | 0,708 | 1,000 | −438,75 min |

Les deux plans donnent deux départs à H4. Le délai total est inchangé. Les écarts en minutes suivent les trois demandes jusqu’au départ, y compris au-delà de H4. Ils diffèrent donc de l’attente des admissions sur les quatre heures du cockpit. Avec trois équipes et trois places compatibles, les écarts entre priorités disparaissent.

Ces chiffres illustrent les conséquences des hypothèses de la garde. Ils ne mesurent aucune amélioration de précision ou de performance hospitalière.

## Contrat du rejeu

Ajouter cet inventaire à une requête `POST /hybrid/latent/scenarios/replay` du même site. Adapter les dates, les unités et les identifiants au relevé.

```json
{
  "shared_resources": {
    "hospital_id": "S139",
    "available_at": "2026-05-20T08:00:00Z",
    "compare_priorities": ["U0", "U2"],
    "assets": [
      {"id": "T1", "kind": "transport", "blocks": [
        {"start_at": "2026-05-20T08:00:00Z", "end_at": "2026-05-20T09:00:00Z", "reason": "confirmed"}
      ]},
      {"id": "B1", "kind": "smr", "blocks": []}
    ]
  }
}
```

Dans chaque entrée concernée de `departure_bookings`, décrire séparément les deux besoins. Exemple pour un séjour nécessitant simultanément une équipe et une place.

```json
{
  "transport_at": {"earliest_at": "2026-05-20T08:00:00Z", "compatible": ["T1"], "hold_minutes": 60},
  "smr_at": {"earliest_at": "2026-05-20T08:00:00Z", "compatible": ["B1"], "hold_minutes": 1440}
}
```

- Une date simple conserve son statut dédié. Une demande avec `requested_at` utilise les [délais appris](LATENT_RESIDUAL_DELAYS.md). Une demande avec `compatible` consomme exactement une ressource de la liste. Les deux besoins peuvent avoir des modes différents.
- L’inventaire est un instantané connu à la décision. Déclarer chaque ressource physique une seule fois, y compris ses indisponibilités et réservations déjà confirmées. Si un créneau dédié utilise le même parc, **son occupation doit aussi figurer dans les blocs protégés**. L’identité physique d’une réservation externe ne se déduit pas de son horaire. Les offres dédiées doivent disposer de leur propre capacité garantie. Elles ne remplacent pas une demande partagée du même type.
- Pour intégrer une annulation connue, soumettre un nouvel instantané corrigé. L’archive précédente reste inchangée. Le moteur ne prédit pas les annulations futures.
- La borne `earliest_at` ouvre la préparation au plus tôt à la décision. Le modèle maintient les demandes partagées présentes pendant un éventuel retard de réception. Cette version ne reconstruit pas d’affectation antérieure. Déclarer les ressources déjà occupées dans l’inventaire.
- Pour un départ partagé, `handoff_median_minutes` paramètre la préparation finale après les prérequis et avant la mise en file. Exclure l’attente de capacité et la durée d’occupation après départ de cette préparation. La sortie de l’unité survient à l’affectation simultanée. Le lit libéré rejoint ensuite le circuit de bionettoyage si celui-ci est renseigné.

## Règles physiques et comparaison

Chaque occupation couvre un intervalle fermé au début et ouvert à la fin. La durée fixe `hold_minutes` doit couvrir toute l’indisponibilité, notamment le retour du transporteur ou le séjour en aval. La place SMR est immobilisée dès le départ. Une réservation future bloque toute affectation qui la chevaucherait.

À chaque premier instant réalisable, la règle de référence traite les demandes par ancienneté d’éligibilité puis identifiant. Une variante donne d’abord la priorité à l’unité choisie. Aucune équipe ne reste volontairement inactive en attendant une demande prioritaire future. Le moteur cherche une affectation compatible pour les demandes simultanées, quitte à déplacer une affectation encore provisoire. Il conserve les demandes déjà admises et valide les deux ressources ensemble. Cette politique locale ne garantit pas un optimum global.

Les aléas exogènes restent appariés entre plans. Les séjours en concurrence partagent les mêmes affectations pour les trajectoires, les probabilités et les quantiles individuels. Leurs quantiles empiriques correspondent à des départs simulés réalisables. Une fréquence de 100 % sur un petit échantillon reste incertaine. Les trois premiers futurs conservent une trace par ressource, en minutes depuis le relevé. L’archive conserve l’inventaire et la politique.

Le rejeu renvoie `recommendation_status=comparison_only` et garde le maintien comme référence. Aucun plan de cette comparaison ne peut être promu en recommandation opérationnelle. Sans inventaire, les parcours historiques restent disponibles.

## Périmètre scientifique

Ce premier mécanisme impose les capacités dans le simulateur. Les poids de GraphWorld restent inchangés. Les durées d’occupation des ressources sont déclarées. Le moteur peut combiner une demande partagée avec un délai appris sur l’autre prérequis. Il ne réapprend pas la file dans un délai global. Les demandes concurrentes sont celles du relevé. Les libérations tardives supposent l’absence de nouvelles demandes non déclarées.

Un [mode facultatif apprend les durées d’occupation et les arrivées concurrentes](LATENT_RESOURCE_DYNAMICS.md). La qualification et la comparaison avec un graphe hétérogène restent à réaliser. Le partage entre établissements reste hors périmètre.

## Reproduction

- `pytest -q tests/hybrid/test_latent_shared_resources.py` vérifie les contraintes, les changements indirects, les archives, les calendriers aléatoires, la conservation des stocks et la concordance H4/H8.
- `PYTHONPATH=src:. python -m scripts.check_latent_shared_resources` compare les créneaux dédiés, la capacité rare et la capacité suffisante. Deux séjours, un seul plan, 64 futurs, trois requêtes de chauffe puis 40 requêtes par bras avec graines appariées. La mesure inclut le rejeu local et l’archivage, sans réseau externe. Le script vérifie les trajectoires moyennes avec capacité suffisante.

### Mesure locale du 4 décembre 2026

| Configuration | Départs moyens des deux séjours à H4 | Latence médiane | Latence P95 |
|---|---:|---:|---:|
| Créneaux dédiés | 2 | 25,37 ms | 36,24 ms |
| Une équipe et une place | 1 | 26,69 ms | 35,07 ms |
| Deux équipes et deux places | 2 | 26,06 ms | 36,63 ms |

Les durées d’occupation de ce diagnostic sont de 45 minutes et 300 minutes. La place unique bloque donc le second départ au-delà de H4. La dispersion des temps sur une seule machine et la faible taille du scénario limitent l’interprétation du P95. Le seuil de latence du protocole scientifique reste à qualifier en charge représentative.
