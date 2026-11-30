# Risque de tension H4 après adaptation de GraphWorld

**Résultat de la réplication.** Sur 16 nouveaux établissements synthétiques, le réajustement conjoint des coefficients d'admission et de charge augmente légèrement l'erreur de prévision de l'occupation. Le score de Brier passe de 0,134390 pour le modèle adaptatif à 0,134462 avec recalibration. L'écart D moins B vaut +0,000072, avec un intervalle apparié à 95 % de +0,000021 à +0,000139. Cela correspond à une hausse relative de 0,054 %. L'objectif fixé de réduction de 10 % est manqué. G2 reste NO-GO.

Le protocole a été publié au commit `7ac9f48` avant la première réplication. Il fixe les cohortes, les expositions, les deux gardes nécessaires à chaque décision de promotion, le seuil de réussite et le rééchantillonnage des établissements. Le code du banc est au commit `173f472`. [Protocole des quatre bras](LATENT_H4_JOINT_PROTOCOL.md)

## Émissions du cockpit

| Configuration | Brier file | Brier occupation | Brier charge infirmière | Couverture à 90 % de l'occupation | Largeur moyenne en lits |
|---|---:|---:|---:|---:|---:|
| A · Gelé | 0,079808 | 0,134481 | 0,055564 | 92,77 % | 3,58 |
| B · Adaptatif | 0,079823 | 0,134390 | 0,055548 | 94,68 % | 4,29 |
| C · Promotion et retour arrière | 0,079823 | 0,134438 | 0,055564 | 92,87 % | 3,62 |
| D · Recalibration conjointe | 0,079823 | 0,134462 | 0,055551 | 94,68 % | 4,29 |

Chaque ligne porte sur les mêmes 128 gardes des sites 6200–6215, avec 2 048 observations par cible. Un Brier plus petit correspond à une meilleure prévision probabiliste. Les probabilités de franchissement et les bandes de prédiction portent sur deux propriétés distinctes. D annonce un risque moyen d'occupation de 23,79 % en U0 et de 19,60 % en U1. Les fréquences observées y atteignent respectivement 33,98 % et 30,27 %.

**Retour arrière.** La règle C a promu la version figée sur quatre des 16 nouveaux sites. Elle l'a utilisée pour 12 gardes sur 128. Aucun retour à la référence n'a été déclenché pendant le suivi. Sur l'occupation, l'écart de Brier C moins B vaut +0,000049, avec un intervalle à 95 % de −0,000046 à +0,000146. Le test logiciel déclenche une promotion suivie d'un retour arrière sur des observations contrôlées. Le bénéfice opérationnel d'un retour effectif reste à mesurer. La règle de sélection appartient au banc d'évaluation synthétique.

**Première cohorte.** Les 256 archives et les 256 suivis des bras A et B des sites 6100–6115 reproduisent octet pour octet l'étude précédente. Sur ces sites, l'écart d'occupation D moins B vaut +0,000018, avec un intervalle à 95 % de −0,000031 à +0,000076. C a servi une version promue pendant quatre gardes sur deux sites. Les deux cohortes totalisent 256 gardes distinctes, soit 1 024 évaluations d'un bras sur une garde. À la même décision, plusieurs bras peuvent servir la même archive.

## D'où vient le biais moyen d'occupation

La décomposition suivante est exploratoire. Elle a été ajoutée après le calcul du critère principal. À chaque demi-heure, le registre vérifie que l'écart d'occupation égale l'écart des admissions cumulées moins celui des sorties cumulées. Les nombres expriment la prévision moins l'observation par unité à la fin de la quatrième heure pour D.

| Cohorte | Admissions excédentaires prévues | Sorties excédentaires prévues | Écart de lits occupés |
|---|---:|---:|---:|
| Première cohorte | +0,23 | +0,79 | −0,55 |
| Nouveaux établissements | +0,23 | +0,85 | −0,61 |

Sur les nouveaux sites, l'intervalle à 95 % de l'excès de sorties va de +0,70 à +1,00 patient par unité. Celui de l'erreur d'occupation va de −0,76 à −0,47 lit. Les admissions prévues en excès compensent en partie les sorties prévues en excès. Cette identité explique le biais du **nombre moyen de lits occupés**. L'effet de la loi des sorties sur la probabilité de dépasser un seuil doit faire l'objet d'une expérience distincte, en séparant les patients déjà présents et les nouvelles admissions.

## Vérification et reproduction

Les quatre bras reçoivent les mêmes actions et réalisations. Les issues du cockpit sont relues avant la génération du suivi. Le calcul strict vérifie la version des composants, le plan, les contrôles et l'horaire. Les nouveaux coefficients sont liés au graphe, au site, au canal et à leur instant de disponibilité. Chacune des deux cohortes comprend 128 trajectoires factuelles et 2 592 exemples archivés de trajectoires prédites contrôlés pour la conservation des patients et des lits, avec zéro violation. L'archive conserve trois des 64 tirages par plan. Les contrôles de conservation portent sur ces exemples et sur les réalisations.

Trois exécutions, avec trois ou quatre processus, ont produit quatre archives identiques à l'octet près. Un second calcul à partir des franchissements observés et des probabilités archivées a reproduit les 24 Brier des quatre bras, des trois cibles et des deux cohortes. Les archives contiennent les plans émis, les versions présentées au cockpit ou évaluées en parallèle, les décisions de promotion avec leurs observations antérieures et la trajectoire factuelle par garde. La synthèse fournit leurs empreintes et les intervalles par établissement. [Données et scores complets](LATENT_H4_JOINT_RESULTS/summary.json)

Depuis la racine du dépôt, pour recalculer les résultats à partir des seules archives synthétiques publiées, puis pour régénérer toutes les émissions avec les poids du cockpit préparés, utiliser deux commandes indépendantes.

```sh
PYTHONPATH=src:. python -m scripts.evaluate_latent_joint_risk docs/decision_support/LATENT_H4_JOINT_RESULTS --rescore
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONPATH=src:. python -m scripts.evaluate_latent_joint_risk /tmp/hospitalos-h4-quatre-bras --workers 4
```

Chaque établissement fournit huit gardes dans le même univers synthétique. Les intervalles décrivent l'incertitude entre établissements pour cette graine et cette politique d'exposition. L'efficacité des interventions, la robustesse sous d'autres changements de régime et la performance hospitalière réelle restent à établir.
