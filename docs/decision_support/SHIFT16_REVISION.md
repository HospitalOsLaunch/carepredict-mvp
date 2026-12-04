# MAIN-H4-16 · Rejeu corrigé du 5 décembre 2026

**G2 NO-GO.** Conserver les stratégies en recherche. La correction du calendrier de bionettoyage modifie des décisions à huit heures. La politique recalibrée échoue toujours aux critères exploratoires aux deux horizons.

## Ce qui a été vérifié

La reprise conserve désormais la file et les heures de libération quand les observations concordent avec la simulation. En cas d’écart, la [convention de rapprochement](SHIFT16_PROTOCOL.md) protège les disponibilités connues. Elle peut retarder des travaux dont le début reste inconnu. Une équipe libérée à +29 minutes qui doit travailler 40 minutes termine à +69. L’ancienne reprise pouvait annoncer +55.

Sans nouvelle sortie, la poursuite directe et le redémarrage à +30 donnent le même stock bloqué à +60 dans les 24 configurations, contre 15 auparavant. Sur les 153 préfixes du témoin sans sortie initiale et de stock concordant, le même contrôle donne zéro écart contre 69 auparavant. Ce sont des contrôles de continuité conditionnels.

Le modèle synthétique a été reconstruit sur CPU. Son SHA-256 est identique au modèle initial `8d7add238071b203bd86d4e112bd61ea21e569262b162da70d98cbdf7854311d`. Les corrections de risque ont été réajustées sur les 16 sites de calibration. L’ancien code f21f0e8 et la révision ont chacun été évalués sur les mêmes 24 sites de développement, avec 3 456 évaluations et 41 472 échéances. Ce panel déjà examiné ne fournit aucune confirmation indépendante.

## Attente évitée

Minimum des trois moyennes par régime, en patients·minutes par garde, abstentions incluses. Les gains positifs indiquent moins d’attente. Les comparaisons de plans finaux portent sur 432 évaluations par stratégie et horizon.

| Stratégie | H4 avant et après | H8 avant | H8 après | Plans finaux modifiés à H8 |
|---|---:|---:|---:|---:|
| Trajectoires proches | 7,19 | 14,06 | 14,06 | 0 |
| Reprise, menu restreint | 7,19 | 14,06 | 14,06 | 7 |
| Reprise, menu élargi | 4,48 | 14,69 | 14,69 | 7 |
| Menu élargi et recalibration | 1,46 | 0,00 | 0,31 | 10 |

Aucun plan final ne change à H4. À H8, 24 choix finaux changent, dont 15 avec un effet réalisé différent par unité. Le témoin de proximité est identique sur toutes ses traces. Le gain minimal du bras recalibré face au témoin reste négatif à H8, avec un écart de −13,75 et un intervalle descriptif apparié à 95 % de [−27,81 ; 0,00]. La comparaison proximité–reprise change également les tirages et leur nombre.

## Risque et interventions

À H8, le menu élargi brut agit dans 76 gardes sur 432. La part des gardes actives avec une perte supérieure à 60 patients·minutes dans au moins une unité varie de 24,0 à 29,6 % selon le régime, au-dessus du plafond proposé de 20 %. La stratégie recalibrée agit dans 11 gardes contre 3 auparavant. Cinq réussissent et aucune ne dépasse le seuil de perte. Cet effectif est insuffisant pour garantir la sécurité. Le taux d’action reste inférieur à 5 % dans chaque régime.

Scores de Brier sur les mêmes nominations couvertes de la version corrigée, avant et après transformation des probabilités. Une valeur plus basse est préférable.

| Horizon | Succès brut → corrigé | Perte brute → corrigée |
|---|---:|---:|
| H4 | 0,12516 → 0,13101 | 0,04501 → 0,04440 |
| H8 | 0,13713 → 0,13900 | 0,06229 → 0,06275 |

Après un premier choix libre, aucune des 252 nominations à H4 ou des 30 à H8 ne dispose d’une calibration suffisante. Dans le contrôle à première action imposée, un ajout recalibré sur 144 est retenu à H4 sans succès, deux sur 144 à H8 avec deux succès. Le cas illustratif 16201, tirage 1, régime inversé, donne désormais un gain de 150 patients·minutes à H8. La priorité scientifique reste la qualification du risque après sélection sur une nouvelle cohorte.

## Reproduction

Utiliser les commandes de la section 10 du [rapport initial](LATENT_FLEXIBLE_REPLANNING.md) avec le modèle ci-dessus et un dossier neuf. Les empreintes des protocoles ont changé. Régénérer les deux calibrations et le journal avant comparaison. Les archives de la première version restent associées au code f21f0e8. Aucun changement de politique dans le cockpit.
