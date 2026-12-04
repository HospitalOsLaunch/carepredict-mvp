# Délais restants dans les scénarios H4 et H8

**Rejeu expérimental uniquement. G2 reste NO-GO.** Le moteur ajuste des distributions de durée par établissement et par ressource sur l’historique fourni à chaque rejeu. Les poids de GraphWorld restent inchangés. Aucun flux hospitalier automatique n’alimente cette fonction.

## Essayer dans le cockpit

Dans **Dynamique apprise**, cocher **Apprendre les délais restants sur un historique fictif**. Faire varier l’ancienneté des demandes et comparer le maintien, la réservation du transport, celle du SMR, puis les deux ensemble. Le sélecteur de plan change les disponibilités, la prévision de sortie du séjour U0-S1 et les trajectoires des unités. L’archive conserve le calcul initial.

La démonstration utilise douze observations fictives par ressource, dont deux inachevées. Dans la garde H4 reçue immédiatement, après 45 minutes d’attente, la sortie médiane de U0-S1 passe d’environ 179 minutes au maintien à 75 minutes si les deux créneaux sont obtenus. Ces chiffres illustrent le calcul. Aucun gain hospitalier n’est établi.

## Fournir les observations

Sur `POST /hybrid/latent/scenarios/replay`, ajouter `delay_learning.history` à la requête habituelle. Chaque ligne décrit une opération distincte. Exemple d’une observation encore inachevée après 45 minutes de suivi.

```json
{
  "hospital_id": "site-A",
  "operation_id": "t-417",
  "resource": "transport",
  "started_at": "2026-05-19T10:00:00Z",
  "observed_until": "2026-05-19T10:45:00Z",
  "available_at": "2026-05-19T10:52:00Z",
  "status": "right_censored"
}
```

| Ressource | Début du chronomètre | Fin si `completed` |
|---|---|---|
| `transport` | Demande | Disponibilité du transport pour le départ |
| `smr` | Demande | Disponibilité effective de la place acceptée |
| `cleaning` | Début du travail de l’équipe | Lit prêt |

Pour une opération inachevée, arrêter le suivi au dernier constat qu’elle est toujours en cours. À chaque rejeu, fournir le dernier état admissible par couple ressource et opération. Remplacer une ligne censurée lorsque sa fin devient connue. Les annulations ne sont pas modélisées. Les exclure du jeu de développement et en suivre séparément la fréquence et les motifs. Leur exclusion peut introduire un biais.

Le serveur refuse les doublons, les autres établissements, le suivi postérieur au relevé, la réception postérieure à la décision et les horodatages sans fuseau. Il s’appuie sur les dates déclarées. Le fournisseur doit garantir leur provenance. La requête accepte jusqu’à 4 096 lignes et exige au moins cinq fins avec des durées variées par ressource apprise. Ce minimum technique ne garantit aucune précision.

## Distinguer disponibilité et engagement

- Dans `departure_bookings`, une date simple pour `transport_at` ou `smr_at` reste un créneau dédié. Une demande attestée en attente au relevé prend la forme `{"requested_at":"2026-05-20T07:15:00Z","earliest_at":"2026-05-20T09:30:00Z"}`. La seconde date est une borne physique. Les offres dédiées restent limitées aux créneaux antérieurs à cette borne et acceptables à partir de la décision. Une offre retenue remplace uniquement la demande correspondante.
- Le départ attend la préparation du séjour et les deux disponibilités, puis le délai de transfert final déjà prévu par le contrat. Ce dernier doit couvrir exclusivement le travail restant après disponibilité. Un historique qui inclut ce transfert compterait le même délai deux fois.
- Avec un historique de nettoyage, un lit en cours avec `started_at` et sans heure de fin utilise le temps de service restant. Une heure de fin renseignée reste fixe. La file existante détermine quand une équipe peut commencer le travail suivant. À ce moment, le moteur utilise une durée complète apprise à l’échelle du site à la place du temps fixe par unité. La file reste partagée et les interventions en cours restent non interruptibles.
- Sans historique, le parcours habituel conserve les durées fixes et exige une heure de fin pour les nettoyages actifs. Le comparateur de garde enregistré et la route d’émission opérationnelle refusent le mode expérimental. Un rejeu ne peut ni autoriser une écriture du cockpit ni alimenter l’apprentissage factuel.

## Calcul et traçabilité

Par ressource, le moteur ajuste une loi de Weibull par maximum de vraisemblance avec censure à droite. Toutes les durées contribuent à l’exposition, seules les fins observées contribuent au nombre d’événements. La forme est bornée entre 0,25 et 8. Pour une opération encore en cours après une durée \(a\), la survie du temps restant à \(d\) vaut \(S(a+d)/S(a)\). Cette estimation suppose une censure indépendante et une population suffisamment homogène.

L’ancienneté s’arrête au dernier relevé. Si sa réception est tardive, le moteur simule l’intervalle jusqu’à la décision. Les disponibilités affichées partent du relevé et respectent les bornes. Les probabilités individuelles de sortie à la décision sont conditionnées à la présence du patient à cette date.

Les deux disponibilités incertaines sont supposées indépendantes. Le moteur utilise 512 quantiles équiprobables par demande, aux milieux des intervalles. Il combine leurs fonctions de répartition pour calculer la loi du dernier prérequis, puis celle du départ avec le transfert exponentiel. Les trajectoires tirent dans les mêmes distributions discrètes. Les événements rares au-delà des derniers quantiles sont approximés, ce qui peut affecter les séjours très improbables à la décision. Les tirages restent appariés par graine, futur et demande ou lit connu. Pour les futurs lits libérés, l’appariement suit le rang de libération dans chaque unité.

La réponse `delay_learning` donne la version, les paramètres, les effectifs, la dernière réception et les estimations au relevé. Le cockpit signale les P90 dépassant le plus long suivi observé. Le paquet d’entrée archivé contient l’historique. L’empreinte de calibration inclut les paramètres appris. Utiliser des identifiants fictifs pour les essais.

## Diagnostic de développement reproductible

Exécuter `PYTHONPATH=src:. python scripts/check_latent_residual_delays.py`. Pour chaque famille, 1 200 durées synthétiques d’ajustement avec censure indépendante, puis 12 000 nouvelles durées. Le score porte sur les opérations encore en cours à un instant tiré parmi 15, 45, 90 et 150 minutes. Les deux colonnes d’erreur comparent la même loi ajustée, en remettant le compteur à zéro ou en tenant compte de son ancienneté. Le script donne aussi les résultats lorsqu’on ignore les lignes censurées.

| Générateur | Opérations évaluées | Erreur absolue moyenne à zéro | Erreur conditionnelle | Couverture P10–P90 conditionnelle |
|---|---:|---:|---:|---:|
| Weibull à risque croissant | 7 138 | 40,31 min | 29,64 min | 79,62 % |
| Exponentiel sans mémoire | 6 397 | 70,96 min | 70,97 min | 78,88 % |
| Deux populations lognormales mélangées | 7 684 | 74,50 min | 74,99 min | 88,11 % |

Le mélange dégrade légèrement l’erreur et produit un intervalle trop large. Une seule loi par ressource peut masquer des régimes distincts. Ce diagnostic à graine fixe évalue les durées isolées. Il ne mesure ni un gain face au cockpit historique ni un effet causal. Aucun holdout réservé n’intervient.

Avant tout usage opérationnel, comparer des modèles stratifiés par type de demande et contexte, mesurer la calibration par ancienneté, les lits prêts, les effets locaux et la latence sur des univers indépendants. Les capacités concurrentes des transports et du SMR restent à modéliser. Les tests de cohérence et de conservation sont dans `tests/hybrid/test_latent_residual_delays.py`.
