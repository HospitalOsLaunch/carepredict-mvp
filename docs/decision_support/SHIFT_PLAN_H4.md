# Tester le plan de garde à quatre heures

Dans **Plan de garde** (`#/garde`), relire ou corriger l’unité prioritaire du point lits, puis choisir **Tester ce plan sur quatre heures**. Les tirages comparent le plan consigné à une autre priorité de bionettoyage pendant le même créneau. Chaque unité garde ses seuils, les équipes terminent les tâches entamées et les créneaux dédiés de transport et d’aval conditionnent les deux trajectoires.

## Rejouer un point lits

La garde synthétique est disponible dans le cockpit local et dans sa démonstration hors ligne. Les deux résultats de cette dernière proviennent de la route de rejeu. Pour utiliser une autre garde avec l’API locale, ouvrir **Charger un point lits**, télécharger l’exemple JSON, puis charger le paquet voulu. Le champ `packet` du [cas livré](../../web/src/fixtures/shift-plan-demo.json) contient ce même format. Les heures portent un fuseau explicite.

Le paquet suit le contrat `ScenarioRequest` avec deux unités, un inventaire de bionettoyage, `horizon_hours=4`, `generate_plans=false` et `plans=[]`. Son champ `shift_plan` contient les informations suivantes.

| Champ | Sens au moment de la décision |
| --- | --- |
| `recorded_at` | Heure à laquelle le cadre a consigné le plan initial. |
| `start_at`, `end_at` | Créneau absolu de la priorité, dans les quatre heures à venir. |
| `planned_unit_id` | Unité déjà prioritaire. La valeur `null` conserve l’ordre de passage et les engagements hérités. |
| `alternative_unit_id` | Unité à prioriser dans la variante testée. |
| `transport_check` | Facultatif. Pour un séjour ayant un transport réservé, indiquer un retard possible déjà signalé (`known_at`, `delayed_transport_at`) et l’heure prévue de réponse (`answer_by`). |

`POST /hybrid/latent/scenarios/replay` ancre le calcul à l’heure du paquet. L’option **Consigner en observation** utilise `POST /hybrid/latent/scenarios` et l’heure du serveur. Avant le calcul, l’API enregistre le plan initial pour l’établissement, les deux unités et le créneau. Deux soumissions concurrentes avec des plans initiaux contradictoires donnent un conflit. La clé de reprise et le plan initial sont réservés ensemble. Un conflit de clé laisse libre le créneau de l’envoi refusé. Une reprise du même envoi conserve son résultat archivé. Un créneau commencé avant la réception est refusé. Si le créneau commence pendant le calcul, l’archive indique de conserver le plan.

Chaque variante partage les tirages du plan initial. Une seconde série indépendante réestime le gain et les effets par unité. Un changement peut être examiné si le gain initial est positif, si la borne inférieure unilatérale à 95 % du gain moyen dans la seconde série est positive et si les deux séries respectent les tolérances par unité. Cette borne décrit la variabilité des tirages du simulateur. Si un retard de transport signalé change le choix, l’écran demande une confirmation uniquement quand la réponse peut encore précéder l’action. Dans ce cas, l’API renvoie `recommendation_status=review_required` et conserve le plan initial. L’archive conserve les deux résultats conditionnels. En observation, le cockpit calcule l’échéance depuis l’heure de réception fournie par le serveur, y compris lors d’une reprise.

Le suivi en observation passe par l’archive et `POST /hybrid/latent/outcome`. `executed_plan_id=no_op` désigne le plan consigné, `shift-change` la priorité modifiée. Une autre exposition peut être déclarée avec ses actions réelles. Seule la trajectoire effectivement suivie fournit des observations. L’identifiant du plan et la description de la même action ont la même échéance. Quand une priorité de nettoyage déjà engagée couvre la garde, le suivi peut calibrer les intervalles. L’apprentissage du graphe exige un bloc de quatre heures sans cette intervention.

## Comparaison de développement

Huit sites synthétiques (9060 à 9067), huit gardes chacun. Le plan initial alterne entre les deux unités avant tout calcul. La règle simple priorise l’unité du lit libéré en attente de nettoyage depuis le plus longtemps au relevé. Une égalité entre unités conserve le plan. Les choix émis par l’API sont relus dans l’archive et évalués sur quatre trajectoires indépendantes du moteur de prévision, appariées par garde. Cette comparaison porte sur le bionettoyage. Le cas du cockpit et les tests couvrent séparément le transport.

| Mesure sur les 64 gardes | HospitalOS | Règle simple |
| --- | ---: | ---: |
| Changements du plan initial | 2 | 28 |
| Gardes où une unité attend davantage que sous le plan initial, en moyenne sur les quatre trajectoires d’évaluation | 0 | 20 |

Les choix diffèrent sur 30 gardes. HospitalOS évite en moyenne 0,53 minute-patient par garde face au plan initial (intervalle à 95 % par rééchantillonnage des sites de 0 à 1,35). Face à la règle, l’estimation est de 0,23 minute-patient par garde (de −6,86 à +6,80). Ces données laissent ouvert le signe du gain face à la règle. Le comparateur initial est généré. La valeur ajoutée face au plan d’un cadre hospitalier reste à mesurer.

```bash
PYTHONPATH=src:. python -m scripts.evaluate_latent_world --prepare-cockpit
PYTHONPATH=src:. python -m scripts.evaluate_shift_plan
PYTHONPATH=src:. python web/dev/build_shift_plan_demo.py
```
