# MAIN-H4-08 · Pré-entraînement synthétique intégré de GraphWorld

**Contrat de développement v1 · G1 à figer · G2 NO-GO.** La recette produit un candidat isolé. Le lancement du cockpit et les poids utilisés par défaut restent inchangés.

## Question testée

Un graphe exposé à des gardes avec concurrence pour les ressources prévoit-il mieux l’effet d’un renfort sur les unités ? Apprendre explicitement la différence entre deux futurs aide-t-il à choisir un plan qui réduit l’attente ? Il faut examiner séparément la trajectoire, l’effet et la décision. Deux prévisions biaisées peuvent donner un écart correct. Deux plans très proches peuvent aussi changer de rang au moindre bruit.

## Contrat d’apprentissage

À chaque origine, les deux futurs partagent les six relevés, la configuration, les engagements hérités et les innovations exogènes. Le maintien annule uniquement le mouvement proposé. Le générateur à quatre unités inverse la loi de Poisson avec un uniforme commun par cellule. Une variation du taux peut ainsi changer le nombre d’arrivées sans décaler les tirages suivants. Cette option est propre à la nouvelle recette.

Le graphe déroule huit échéances de 30 minutes. Ses cibles par unité sont la file, l’occupation et les minutes infirmières en attente, normalisées par la capacité et par 30 pour les minutes. Pour chaque plan, soit \(e_p\) l’erreur pondérée composante par composante par \((1,1{,}4,2{,}5)\). La perte moyenne est

\[
L=\tfrac12\operatorname{moy}(e_0^2+e_1^2)
+\lambda\operatorname{moy}((e_1-e_0)^2).
\]

Le candidat utilise \(\lambda=1\). Le témoin utilise zéro pendant les mises à jour. Les deux voient les mêmes paires, avec les mêmes initialisations, lots et critères de sélection. Tous les 20 pas, la sélection mesure la perte avec contraste sur des sites séparés, pondérée à 75 % pour les réseaux à quatre unités et 25 % pour les gardes à deux unités. Adam effectue 620 mises à jour de 48 paires, avec un pas de 0,003 et une norme de gradient limitée à 2.

### Ce qui est appris à chaque niveau

| Composant | Données, objectif et limites |
|---|---|
| GraphWorld partagé | Trois lots sur quatre viennent de réseaux à quatre unités. Un lot sur quatre provient de gardes à deux unités où les départs dépendent de l’aval et du transport. L’état récurrent conserve les effets après la fin des mouvements. Les engagements infirmiers restent des entrées explicites. |
| Affluence, séjours et flux | Après sélection du graphe, réajustement des coefficients d’arrivées, de survie avec censure, d’admission et de charge. Calibration séparée des intervalles de séjour. Les exemples de rappel proviennent exclusivement de l’apprentissage. |
| Lits prêts et actions | Réajustement des sorties du modèle de flux avec bionettoyage. Ajout de 192 trajectoires issues de 16 sites, quatre futurs et trois priorités. Les têtes récurrentes apprennent aussi l’écart d’attente entre plans. Un témoin masque les sorties du graphe. |
| Délais et ressources | À chaque rejeu, les historiques du site servent à estimer les délais résiduels, les occupations et les demandes concurrentes. Aucun historique local ne devient un poids partagé. Les affectations, compatibilités et engagements restent contraints par le moteur physique. |

L’intégration se fait par étapes. Les gradients des têtes ne remontent pas dans le graphe sélectionné. Le graphe reçoit directement les mouvements infirmiers et apprend sur des stocks affectés par les autres ressources. Il ne voit pas encore la file de transport ou les places SMR comme des nœuds. Les effets de priorité passent par les sorties simulées et les flux. Ne pas attribuer au seul graphe une amélioration des délais ou de la durée de séjour.

### Séparation des données synthétiques

| Usage | Sites et volumes |
|---|---|
| Graphe à quatre unités | 8100–8131, 2 048 origines d’apprentissage. Sélection 8200–8207, calibration 8300–8311, diagnostic 8400–8407, avec 24 origines par site dans ces trois groupes. |
| Gardes à deux unités | 8500–8515, huit gardes par site. Sélection 8700–8707, quatre gardes par site. En l’absence de mouvement réalisable, les deux bras conservent le maintien. Une unité vide ne génère aucune réservation fictive. |
| Ajustements complémentaires | Sites historiques synthétiques 20–31 pour les flux et séjours, 63–74 pour les marges de séjour, 2000–2015 pour le bionettoyage et 2400–2415 pour les actions. |
| Diagnostic intégré | 8600–8607, une garde par site, 64 futurs prédits et huit futurs de contrôle par plan. Les mêmes réalisations H8 alimentent H4 par troncature. |

Ces ensembles servent au développement. Aucun jeu de qualification indépendant ni holdout réservé n’entre dans la commande. Les dates des artefacts appartiennent à l’horloge synthétique. Chaque garde est un épisode et ne constitue pas un suivi longitudinal réel.

### Contrôle des sorties

Un simulateur de référence distinct de l’allocateur de prévision représente une équipe occupée depuis 45 minutes, une décision SMR en attente depuis 30 minutes par séjour réservé et quatre intensités de demande extérieure. Il génère les durées avant de trier les demandes éligibles. Il transmet les heures de départ réalisées uniquement au calcul des cibles. Les prédictions reçoivent les historiques observables et les engagements. Le simulateur de référence partage les familles de lois et certains générateurs avec l’apprentissage, ce qui limite la portée du diagnostic.

Chaque plan passe par les fonctions du cockpit qui simulent les flux et les séjours. Les contrôles vérifient les stocks, les lits et la concordance des probabilités individuelles avec les affectations. Les résultats incluent les erreurs physiques, la couverture, le score de Brier, l’erreur d’effet par unité et le regret estimé. Ce dernier mesure l’attente supplémentaire du plan classé premier face au meilleur plan du menu selon les huit futurs de contrôle. Ce classement hors ligne ignore les arbitrages cliniques et reste sensible au bruit du petit échantillon.

## Reproduction CPU

Depuis la racine, avec les dépendances du projet installées, utiliser un répertoire neuf.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run=$(mktemp -d)
python -m scripts.latent_pretraining --output "$run/candidate"
python -m scripts.latent_pretraining --without-contrast --output "$run/control"
python -m scripts.compare_latent_pretraining --candidate "$run/candidate" \
  --without-contrast "$run/control" > "$run/comparison.json"
```

La comparaison reconstruit la recette synthétique par défaut dans un répertoire temporaire. Elle vérifie les empreintes des sources, du graphe, des coefficients et des diagnostics des candidats. Le manifeste décrit les partitions, les paramètres et les versions numériques. La publication locale du répertoire intervient après relecture et diagnostic. Une destination existante est refusée.

Pour examiner un plan hors ligne avec le couple exact de fichiers, exécuter dans le même terminal

```sh
python - "$run/candidate" <<'PY'
import sys
from pathlib import Path
from scripts.latent_pretraining import load_pair
from scripts.latent_pretraining_data import request
from hospitalos.latent_world.scenarios import explore
net, weights = load_pair(Path(sys.argv[1]))
result = explore(request(8600, False), net, 0, weights)
for plan in result["plans"]:
    print(plan["id"], plan["expected_wait_patient_minutes"])
PY
```

Le chargeur est réservé à cette évaluation hors ligne. Fournir uniquement le graphe au service courant pourrait l’associer à d’autres coefficients. Aucune promotion, écriture opérationnelle ou adaptation d’un établissement réel ne fait partie de ce contrat.

## Résultats du 4 décembre 2026

**Décision proposée — conserver la recette de main.** Les deux bras intégrés ont retenu le pas 620. Le candidat a été reconstruit deux fois sur CPU avec des fichiers identiques octet pour octet. Les 108 comparaisons de plans H4/H8 des deux bras retrouvent les mêmes moyennes de trajectoire sur les quatre premières heures à la tolérance numérique près et les mêmes indicateurs de ressources.

### Graphe seul sur 192 origines à quatre unités

Les trois premières colonnes mesurent l’erreur absolue moyenne de niveau. Les trois dernières mesurent l’erreur sur la différence entre mouvement proposé et maintien. Les unités sont respectivement des patients, des lits et des minutes de soins infirmiers.

| Recette | File | Occupés | Soins | Effet file | Effet occupés | Effet soins |
|---|---:|---:|---:|---:|---:|---:|
| Main reconstruite | 0,846 | 1,642 | 9,893 | 0,179 | 0,282 | 2,110 |
| Intégrée sans perte de contraste | 1,085 | 1,714 | 11,677 | 0,179 | 0,288 | 2,231 |
| Intégrée avec contraste | 1,035 | 1,764 | 11,546 | 0,174 | 0,291 | 2,276 |

Le contraste réduit légèrement l’erreur d’effet sur la file. La précision des niveaux se dégrade face à la référence sur les trois grandeurs. Sur la première unité, les bandes nominales à 90 % du candidat couvrent respectivement 92,8 %, 88,5 % et 89,7 % des observations. Ces bandes sont calibrées sur le générateur à quatre unités. Leur transfert aux gardes intégrées reste à mesurer.

### Rejeu intégré sur huit sites à deux unités

Lecture habituelle avec bionettoyage (`work_only`), 54 plans par horizon. Chaque site pèse autant. L’erreur d’effet porte sur la variation d’attente par unité face au maintien, en patients·minutes. Le regret porte sur le total des unités. Une valeur plus faible est préférable.

| Recette | Erreur d’effet H4 | Regret H4 | Erreur d’effet H8 | Regret H8 |
|---|---:|---:|---:|---:|
| Main reconstruite | 12,23 | 7,27 | 16,33 | 26,48 |
| Intégrée sans perte de contraste | 12,49 | 7,73 | 16,72 | 26,48 |
| Intégrée avec contraste | 12,48 | 7,73 | 16,66 | 26,48 |

À H8, le candidat réduit légèrement l’erreur moyenne sur les lits prêts (0,714 à 0,696 lit) et sur la charge (27,80 à 27,12 minutes). Les huit choix de plan restent identiques. À H4, un seul choix change, sur le site 8603. Son écart de 3,75 patients·minutes sur huit futurs explique tout l’écart de regret moyen. Les probabilités de départ des séjours réservés reposent sur le même allocateur dans les trois bras. Leur score de Brier identique ne démontre aucun gain du graphe.

**Analyse exploratoire du désaccord.** Après avoir identifié le site 8603, nous avons évalué les deux priorités sur 512 nouveaux futurs appariés. Le signe s’inverse. La priorité U1 du candidat donne en moyenne 5,48 patients·minutes d’attente en moins que la priorité U0 de la référence à H4. U1 gagne sur 165 futurs, perd sur 123 et fait jeu égal sur 224. L’intervalle bootstrap à 95 % de la différence U1 moins U0 est [−10,28 à −0,82]. Il décrit uniquement l’incertitude Monte-Carlo pour cette garde choisie après inspection. Il ne mesure ni la variabilité entre sites ni un gain hospitalier. Le tableau initial reste inchangé. Augmenter le nombre de futurs de contrôle pour tous les plans avant toute conclusion sur le regret.

Reproduction de cette analyse complémentaire, avec les mêmes variables d’environnement que ci-dessus

```sh
python - <<'PY'
import numpy as np
from scripts.latent_pretraining_data import request,truth
from scripts.latent_bed_turnover_data import eight_hours
from hospitalos.latent_world.scenarios import cost
r=request(8603,False)
long=eight_hours(r)
def wait(seed,priority):
 return float(cost(r,truth(long,8603,seed,priority)[0][:8,None])[0])
d=np.array([wait(i,"U1")-wait(i,"U0") for i in range(4100000,4100512)])
print(d.mean(),d.std(ddof=1)/len(d)**.5, np.sum(d<0),np.sum(d==0),np.sum(d>0))
print(np.percentile(np.random.default_rng(408).choice(d,(10000,len(d))).mean(1),[2.5,97.5]))
PY
```

Les témoins `no_latent` et `action_observed` masquent les sorties du graphe dans leurs lectures respectives. La lecture récurrente `action_state` du candidat donne un regret de 9,84 à H4 et 18,52 à H8, contre 4,22 et 17,81 pour la même lecture de la référence. Comparer les lectures séparément évite de confondre un changement de politique avec un progrès du graphe.

### Portée et suite

Une initialisation, huit gardes de diagnostic et des hypothèses de génération proches du modèle limitent ces résultats. Les historiques locaux synthétiques sont reconstruits par épisode. Ils ne reproduisent pas une série hospitalière longitudinale. Le diagnostic porte sur une seule équipe et une attente d’accord SMR. La concurrence pour plusieurs places physiques, les changements de régime, les annulations et les interactions territoriales restent à qualifier. H8 extrapole une dynamique entraînée à H4. La latence de la PR #69 reste un point ouvert.

La prochaine comparaison devrait isoler la valeur de rendre la file, les capacités et les engagements visibles au graphe, face au même simulateur à ressources explicites. Conserver aussi un témoin sans graphe, répliquer sur plusieurs initialisations et réserver de nouveaux sites avant de figer des seuils. Exiger la conservation des stocks, l’absence de double affectation et de fuite temporelle, puis examiner conjointement calibration, regret, dégradations locales et P95. Aucun seuil de promotion n’est validé ici.
