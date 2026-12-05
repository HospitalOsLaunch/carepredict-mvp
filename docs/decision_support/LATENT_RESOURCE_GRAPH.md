# MAIN-H4-09 · GraphWorld et ressources partagées

**4 décembre 2026 · Développement synthétique · G1 à figer · G2 NO-GO**

Conserver le moteur actuel du cockpit. Le graphe enrichi améliore certaines estimations à huit heures. Une fois les coefficients de lecture réajustés sur les mêmes gardes, il choisit cependant les mêmes plans que le graphe précédent sur les 12 sites, à H4 comme à H8. Le simulateur qui ignore les sorties du graphe obtient même une erreur moyenne d’effet légèrement inférieure aux deux horizons. Les marges d’incertitude restent larges.

Cette expérience prolonge le [pré-entraînement intégré](LATENT_INTEGRATED_PRETRAINING.md) et le [moteur de ressources partagées](LATENT_RESOURCE_DYNAMICS.md). Elle utilise la recette de référence reconstruite à partir du code de `main` au commit `aa1a877`. La version déployée reste inconnue. Aucune donnée patient, aucun poids privé et aucun jeu réservé de qualification ne sont intervenus.

## Ce que le modèle apprend

Une équipe de transport ou une place SMR possède son propre état récurrent. Un autre nœud représente les équipes de bionettoyage. Toutes les quinze minutes, chaque unité transmet sa demande aux ressources compatibles. Les ressources mettent leur état à jour puis renvoient un message aux unités. Une priorité accordée à une unité peut ainsi modifier l’état latent de sa voisine.

Les entrées comprennent les réservations protégées, les opérations en cours et leur ancienneté, les lois locales de service estimées avec censure, la file extérieure, son intensité horaire moyenne sur chaque quart d’heure, les suspensions annoncées, les demandes compatibles, les fenêtres de priorité et les engagements de nettoyage. Les identifiants servent à relier les objets. Les réalisations futures restent réservées au calcul des cibles. Les caractéristiques décrivent ce qui est connu à la décision. Le réseau doit inférer l’évolution future des files.

Le socle MAIN-H4-08 est gelé. Le module supplémentaire apprend des messages dans les deux sens, avec un état de dimension 16 par ressource. La dernière couche des messages démarre à zéro, ce qui restitue la dynamique initiale. Toutes les demi-heures le graphe prédit la file, l’occupation et la charge infirmière par unité. Deux probabilités auxiliaires décrivent l’absence de transport ou de place SMR utilisable juste avant l’échéance.

### Deux sorties à distinguer

- **Trajectoires du moteur.** Le rejeu Python `explore(..., resource_graph=...)` utilise les prédictions du graphe dans les équations d’admission et de charge. Les sorties individuelles, les engagements, le nombre de lits et les affectations restent sous le contrôle du simulateur physique. Le rejeu exige le modèle de base et les coefficients associés. Le mode expérimental reste en comparaison seule, sans recommandation, activation API ou modification du cockpit.
- **Diagnostics neuronaux.** Le champ `experimental_resource_graph` expose les espérances brutes et les probabilités auxiliaires. Elles peuvent diverger même quand deux plans donnent les mêmes affectations. Ne pas les employer pour réserver, recommander ou afficher une disponibilité opérationnelle.

La revue a identifié un défaut important. Dans une première version du prototype, une priorité pouvait changer les admissions même quand toutes les équipes restaient indisponibles pendant neuf heures. Désormais, pour chaque tirage, le moteur compare la priorité au maintien à effectif infirmier identique. Il utilise la trajectoire latente de référence jusqu’à la première différence effective de sorties ou de lits bloqués, calculée avant les admissions du pas courant. Ensuite, il utilise la trajectoire du plan. La même règle sert à ajuster les coefficients. Ce contrôle évite un effet fictif avant divergence. Après divergence, l’ampleur des effets reste à valider.

## Protocole

Chaque garde comprend deux unités, une ou deux équipes de transport, une ou deux places SMR et une ou deux équipes de nettoyage. Les plans couvrent le maintien, deux priorités de sortie, deux priorités de nettoyage et, si l’effectif le permet, un prêt infirmier seul ou combiné avec le nettoyage. Les mêmes aléas sont réutilisés entre plans. Un calendrier de contrôle indépendant de l’allocateur du produit ordonne les demandes réalisables selon la disponibilité, la priorité et l’ancienneté. Il alimente le générateur existant des flux et du nettoyage. Les historiques synthétiques changent entre gardes.

| Usage | Sites distincts | Gardes par site | Futurs de contrôle par plan |
|---|---:|---:|---:|
| Apprentissage des messages et des coefficients | 24 | 4 | 3 |
| Choix de l’itération | 6 | 2 | 8 |
| Diagnostic de développement | 12 | 1 | 128 |

Le diagnostic porte sur 74 plans et 9 472 trajectoires de contrôle à huit heures. Leurs quatre premières heures servent aussi à H4. Chaque prévision du moteur utilise 64 tirages. Les 12 sites de diagnostic sont distincts des sites d’apprentissage et de sélection. Ils font désormais partie du développement.

Pour chaque paire plan–maintien, les erreurs de stock sont normalisées par les lits, avec un facteur supplémentaire de 30 pour les minutes infirmières, puis pondérées par 1 pour la file, 1,4 pour l’occupation et 2,5 pour la charge. La perte additionne l’erreur quadratique moyenne de niveau, deux fois celle du contraste et 0,03 fois l’entropie croisée des indisponibilités. AdamW effectue 320 mises à jour par initialisation, par lots de 16 plans avec leurs témoins. Le choix d’itération se fait tous les 20 pas sur les six sites de sélection. La graine principale 409 retient le pas 120. Les graines 410 et 411 mesurent la sensibilité.

Onze variantes sont évaluées. Le témoin de même architecture conserve les types de nœuds, le nombre de ressources individuelles, les liens et les priorités actives. Il masque les autres caractéristiques, dont le nombre d’équipes du nœud de nettoyage. Les variantes réajustées apprennent leurs coefficients sur les mêmes trajectoires physiques. Le témoin sans sortie latente conserve les variables observables, les modèles statistiques et l’allocateur. La référence et MAIN-H4-08 utilisent leurs propres coefficients historiques.

## Résultats appariés

L’erreur d’effet mesure, en patients·minutes par unité, l’écart absolu entre variation d’attente prévue et variation moyenne de contrôle face au maintien. Elle donne le même poids à chaque site, puis à chaque action et unité du site. Le regret mesure l’attente totale supplémentaire du plan classé premier face au meilleur plan selon les 128 futurs. Une valeur faible est préférable. Ce classement minimise l’attente agrégée à titre de diagnostic et ignore les seuils de dégradation locale. Le produit conserve le maintien.

| Variante | Erreur H4 | Regret H4 | Erreur H8 | Regret H8 |
|---|---:|---:|---:|---:|
| Recette de main | 7,22 | 1,37 | 19,14 | 2,87 |
| MAIN-H4-08, lecture habituelle | 6,89 | 0,00 | 18,05 | 0,99 |
| MAIN-H4-08, lecture complète | 6,91 | 0,00 | 17,90 | 1,14 |
| Même graphe, lecture complète réajustée | 6,86 | 0,93 | 17,43 | 0,96 |
| Sans sortie latente, réajusté | **6,67** | 0,93 | **16,99** | 1,36 |
| Liens et priorités, graine 409 | 6,91 | 0,93 | 17,34 | 0,96 |
| Ressources complètes, graine 409 | 6,87 | 0,93 | 17,13 | 0,96 |
| Ressources complètes, graine 410 | 6,86 | 0,93 | 17,19 | 1,54 |
| Ressources complètes, graine 411 | 6,78 | 0,93 | 17,09 | 1,14 |

Les deux autres témoins avec liens et priorités figurent dans le JSON détaillé. Les intervalles ci-dessous sont les percentiles à 95 % de 10 000 rééchantillonnages appariés des sites, sans correction pour comparaisons multiples. Un écart négatif favorise le candidat principal. Ces intervalles exploratoires ne couvrent pas toute l’incertitude du générateur, du choix des plans ou de l’entraînement.

| Écart d’erreur d’effet du candidat | H4 | H8 |
|---|---:|---:|
| Face à main | −0,35 [−0,89 à +0,10] | −2,01 [−3,15 à −0,96] |
| Face au graphe précédent réajusté | +0,01 [−0,13 à +0,13] | −0,30 [−0,69 à +0,05] |
| Face au témoin de même architecture | −0,04 [−0,19 à +0,08] | −0,21 [−0,46 à −0,01] |
| Face au témoin sans sortie latente | +0,20 [−0,10 à +0,50] | +0,13 [−0,20 à +0,47] |

**Attribution.** L’amélioration apparente de 10,5 % à H8 face à main inclut le changement de socle, de lecture et de données d’ajustement. Une grande partie se retrouve avec le graphe précédent réajusté. Les informations détaillées apportent un signal modeste face au témoin masqué à H8. Sur les deux seules priorités de transport, l’erreur passe de 15,50 à 15,01 face au graphe précédent réajusté, avec un écart de −0,48 [−1,02 à −0,06]. Le témoin sans sortie latente atteint 14,94.

**Décisions.** Face à main, trois choix changent à H4 et deux à H8. Face au graphe précédent réajusté, aucun choix ne change pour la graine principale. Le regret H8 varie de 0,96 à 1,54 selon l’initialisation. Le meilleur plan de contrôle change entre les deux moitiés de 64 futurs sur trois sites à chaque horizon. Le meilleur coût empirique est optimiste par construction. Un regret nul sur cet échantillon ne garantit donc pas l’optimalité.

**Effets locaux.** Sur la garde 9308 à H8, donner la priorité de transport à U1 réduit son attente de 225,94 patients·minutes en moyenne mais ajoute 175,66 à U0. Le gain net de 50,27 masque ce transfert. Il s’agit des moyennes du générateur de contrôle. Le candidat prévoit le même sens de transfert, avec +182,58 pour U0 et −218,67 pour U1. L’unité la plus pénalisée sur l’ensemble des choix H8 subit +230,39 patients·minutes sur la garde 9301.

**Stocks.** À H8, l’erreur sur les lits prêts vaut 0,574 lit pour le candidat, 0,591 pour main et 0,572 sans sortie latente. L’erreur sur la charge vaut respectivement 29,04, 30,86 et 28,94 minutes infirmières. Sur la file, elle reste proche de 3,24 patients dans les trois cas.

### Pourquoi conserver le simulateur physique

À H8, le graphe brut estime moins bien les effets des priorités de sortie qu’une prédiction systématique d’effet nul, avec une erreur moyenne de 151,28 contre 89,96 patients·minutes. À H4, les valeurs sont 20,90 et 8,79. Le moteur complet ramène ces erreurs à 15,01 et 2,88. Le graphe peut donc réagir fortement à la priorité tout en se trompant sur l’amplitude ou le sens de son effet.

La disponibilité donne le même signal. Le score de Brier compare la probabilité annoncée à chaque indisponibilité réalisée. L’écart de calibration regroupe les probabilités en dix classes de largeur 0,1 puis moyenne, selon leur poids, les écarts absolus entre prévision et fréquence observée. Chaque site compte autant. Les deux scores sont à minimiser.

| Événement à H8, toutes échéances cumulées dans le calcul | Brier physique | Brier neuronal | Écart physique | Écart neuronal |
|---|---:|---:|---:|---:|
| Aucun transport utilisable | 0,162 | 0,218 | 2,87 points | 17,22 points |
| Aucune place SMR utilisable | 0,118 | 0,191 | 1,87 point | 6,71 points |

La probabilité porte sur chaque type de ressource séparément, juste avant chaque échéance. Une place libre peut rester inutilisable si un service de durée incertaine risque d’empiéter sur une réservation protégée. Les résultats à H4 vont dans le même sens. Les classes détaillées figurent dans le diagnostic complémentaire.

### Vérifications et limites

Les 814 comparaisons plan–variante retrouvent les mêmes moyennes de trajectoire sur le préfixe H4 de H8 à la tolérance numérique près, ainsi que les mêmes indicateurs physiques de ressources. Pour un plan et un horizon donnés, toutes les variantes produisent des rapports d’affectation et des prévisions individuelles identiques. Les contrôles de conservation couvrent les futurs du générateur et ont aussi été exécutés sur les 9 472 trajectoires du candidat principal aux deux horizons réunis. Un contrôle complémentaire sur 408 plans historiques du moteur standard a retrouvé les mêmes réponses sérialisées.

Sur la garde 9303 à H4, cinq plans et 64 tirages, le temps médian du rejeu passe de 130 à 154 ms face à main. Le P95 passe de 161 à 258 ms (+60 % environ). Le graphe précédent réajusté donne 131 et 171 ms. Ces mesures locales sur CPU portent sur 30 répétitions par variante, en alternant leur ordre après trois passages de chauffe. Elles excluent chargement initial, HTTP, archivage et interface. Un seul cas et peu de répétitions limitent la précision du P95. Le seuil envisagé sur le parcours API reste à mesurer.

Le prototype exige des observations synchronisées, des transitions infirmières sur la grille de quinze minutes, des demandes conjointes transport–SMR à durées apprises et un bionettoyage à durée fixée côté prévision. Il refuse les compatibilités conjointes hétérogènes entre séjours d’une même unité et les flux extérieurs autres que le transport. Le corpus donne accès à toutes les ressources de chaque type. Les calendriers partiels complexes, les annulations, les observations retardées et les transferts interhospitaliers restent à étudier. Une réservation garantie continue de relever du parcours standard.

Le générateur de contrôle fait dépendre les admissions de l’effectif, de la charge et des places accessibles. L’information sur les ressources passe déjà en grande partie par ces variables physiques. Cette structure favorise un bon simulateur explicite. Les résultats ne permettent pas de conclure que les messages seraient inutiles dans un réseau réel.

## Prochaine hypothèse à tester

Apprendre la correction résiduelle du simulateur physique sur des prédictions obtenues hors des sites servant à ajuster celui-ci. Initialiser cette correction à zéro. Introduire un nœud par demande pour conserver les compatibilités conjointes par séjour. Comparer deux familles de mondes sur de nouveaux sites, l’une où les variables physiques suffisent et l’autre où des dépendances persistantes entre unités laissent une erreur prévisible. Exiger que la correction reste faible dans la première et réduise l’erreur et le regret dans la seconde, sans dégradation locale excessive. Figer les seuils, les coûts et le protocole avant qualification.

## Reproduire hors ligne

Depuis la racine du dépôt avec les dépendances CPU installées. L’exécution de référence utilise Python 3.11.18, PyTorch 2.15.0 CPU, NumPy 2.4.6, SciPy 1.17.1 et Pydantic 2.14.4. Les commandes ci-dessous écrivent dans un répertoire temporaire. Les fichiers de sortie et le répertoire des nouveaux poids doivent être absents au départ.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run=$(mktemp -d)
python -m scripts.evaluate_latent_world --prepare-cockpit \
  --checkpoint "$run/reference/synthetic_initial.pt"
python -m scripts.latent_pretraining --output "$run/previous"
python -m scripts.latent_resource_training_data --output "$run/data"
python -m scripts.latent_resource_graph_fit --data "$run/data" \
  --previous "$run/previous" --output "$run/models"
python -m scripts.evaluate_latent_resource_graph --data "$run/data" \
  --models "$run/models" --previous "$run/previous" --reference "$run/reference" \
  --output "$run/results.json"
python -m scripts.diagnose_resource_replay --data "$run/data" \
  --models "$run/models" --previous "$run/previous" --reference "$run/reference" \
  --output "$run/diagnostics.json"
```

Le corpus est réutilisable si les requêtes, les formes et les empreintes du générateur correspondent. Chaque fichier de modèle regroupe le socle, les messages éventuels et les coefficients de lecture. Le chargeur vérifie les empreintes du manifeste. Le rapport conserve les empreintes du manifeste, des sources de modélisation et de la référence. Conserver les fichiers originaux ensemble.

Pour examiner directement le compromis de la garde 9308 avec les poids construits ou fournis, faire pointer `run` vers le répertoire contenant `models`, puis exécuter ce fragment. Il affiche les variations **prédites** pour chaque unité. Les moyennes de contrôle mentionnées plus haut figurent dans `results.json`, sous `sites.H8.9308.resources-409.control_by_unit`.

```sh
python - "$run" <<'PY'
import sys
from pathlib import Path
import numpy as np
from scripts.evaluate_latent_resource_graph import Arm, ordered
from scripts.latent_resource_graph_fit import restore
from scripts.latent_resource_training_data import request
from hospitalos.latent_world.scenarios import wait_by_unit

req = request(9308)
arm = Arm(*restore(Path(sys.argv[1]) / "models", "resources-409"))
rows = ordered(req, arm.replay(req))
wait = np.stack([wait_by_unit(req, np.asarray(p["mean"])) for p in rows])
for row, change in zip(rows, wait - wait[0]):
    print(row["id"], "U0, U1", change.round(2), "total", round(change.sum(), 2))
PY
```
