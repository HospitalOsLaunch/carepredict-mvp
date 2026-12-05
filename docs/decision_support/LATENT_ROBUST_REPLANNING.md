# MAIN-H4-15 · Planification robuste et révision toutes les 30 minutes

**HospitalOS · 4 décembre 2026 · Développement synthétique hors ligne · G2 NO-GO**

Le moteur peut désormais réexaminer la garde toutes les 30 minutes et ajouter un renfort réalisable en préservant les engagements. Son bénéfice opérationnel reste à démontrer. Sur les 24 nouveaux établissements synthétiques, la prise en compte de trois régimes conserve exactement les mêmes choix initiaux que la stratégie nominale. Les 16 révisions à H8 concernent toutes le même établissement. Dans le régime le moins favorable, elles augmentent légèrement l’attente moyenne du panel.

**Décision.** Conserver les deux mécanismes en recherche. Maintenir les seuils, les alertes et l’abstention. Aucun changement du cockpit, de l’API servie ou du modèle déployé. G1 reste à figer. Aucune donnée patient, aucun accès au jeu réservé, aucun entraînement payant.

## Le résultat qui oriente la suite

Même en examinant les futurs de contrôle après coup, aucune des 744 options immédiates actives (31 par site) ne satisfait simultanément les trois critères dans les trois régimes. Un succès conjoint associe une baisse stricte de l’attente totale à l’absence de forte perte locale, définie comme une hausse de plus de 60 patients·minutes dans une unité. Le tableau compte les couples établissement–plan restant à chaque filtre. Il exclut le maintien et les ajouts différés.

| Critères cumulés dans les trois régimes | H4 | H8 |
|---|---:|---:|
| Baisse moyenne stricte de l’attente | 209 | 220 |
| Et au plus 20 % de fortes pertes locales | 46 | 11 |
| Et au moins 65 % de succès conjoints | **0** | **0** |
| Meilleur taux de succès dans le régime le moins favorable parmi les options des deux premières lignes | 46,9 % | 34,4 % |

À H8, les 11 options de la deuxième ligne concernent sept sites. Si le régime était connu, au moins une option passerait tous les critères sur trois sites en régime stable, trois en régime neutre et six en régime inversé. Les sites peuvent se recouper. Les calculs utilisent 32 tirages par régime et sélectionnent sur les mêmes futurs que ceux servant à mesurer. Cette décomposition rétrospective décrit le menu testé. Elle ne démontre aucune impossibilité générale.

**Conséquence pour la recherche.** Améliorer le classement seul ne permettrait pas de trouver un plan immédiat satisfaisant ces critères sur ces tirages. La prochaine expérience devrait élargir les interventions réalisables et mieux identifier les situations où il faut conserver le plan en cours.

## Comparaison principale

Chaque cellule repose sur 24 sites × 32 tirages, soit 768 gardes par régime. Les quatre politiques sont comparées sur les mêmes aléas. H4 et H8 partagent les futurs physiques. Ces croisements produisent 18 432 évaluations de politique et 221 184 échéances de décision, avec 24 établissements comme unités statistiques.

Les gains ci-dessous sont des patients·minutes d’attente évitées par garde face au maintien, abstentions comprises. Un gain négatif signifie plus d’attente. Les deux taux de droite portent uniquement sur les interventions simulées.

| Horizon et régime | Gain robuste fixe | Gain adaptatif | Interventions adaptatives | Dont révisions | Succès adaptatif | Forte perte locale |
|---|---:|---:|---:|---:|---:|---:|
| H4 stable | −0,18 | −0,18 | 32/768 | 0 | 43,8 % | 12,5 % |
| H4 neutre | +1,29 | +1,29 | 32/768 | 0 | 65,6 % | 9,4 % |
| H4 inversé | +4,63 | +4,63 | 32/768 | 0 | 90,6 % | 6,3 % |
| H8 stable | −0,25 | −0,49 | 37/768 | 5 | 29,7 % | 10,8 % |
| H8 neutre | +1,07 | +1,15 | 37/768 | 5 | 59,5 % | 16,2 % |
| H8 inversé | +5,23 | +6,97 | 38/768 | 6 | 76,3 % | 15,8 % |

La politique nominale, la politique robuste fixe et la révision sans observations donnent les mêmes résultats. Seul le site 15113 reçoit une intervention initiale, avec des plans différents à H4 et H8. À H8, la révision adaptative ajoute un renfort au site 15122 dans 16 cas issus de six tirages appariés distincts. Aucun autre site ne change de plan. Le taux d’intervention reste sous 5 % dans toutes les cellules, y compris 38/768, soit 4,95 %.

### Critère principal et incertitude

Le critère est le minimum des trois gains moyens par régime. Il diffère de la moyenne des pires futurs individuels. Les intervalles descriptifs à 95 % utilisent 10 000 rééchantillonnages appariés des sites. Les intervalles nuls traduisent des décisions identiques sur ce panel. Ils ne prouvent aucune équivalence dans d’autres hôpitaux.

| Écart sur le critère principal | H4 | H8 |
|---|---:|---:|
| Robuste fixe moins nominale | 0 [0 à 0] | 0 [0 à 0] |
| Adaptative moins robuste fixe | 0 [0 à 0] | −0,23 [−0,70 à 0] |
| Adaptative moins révision sans observations, 32 tirages | 0 [0 à 0] | −0,23 [−0,70 à 0] |
| Adaptative moins témoin des 16 premiers tirages | 0 [0 à 0] | +0,04 [0 à +0,12] |
| Adaptative moins témoin des 16 derniers tirages | 0 [0 à 0] | −0,23 [−0,70 à 0] |

Les deux témoins à effectif égal changent le signe de l’écart ponctuel à H8. Le premier révise 32 fois par régime, le second jamais. L’effet propre des observations reste incertain. Les deux évolutions échouent aux critères de gain, de couverture et de succès à chaque horizon. Le plafond de forte perte locale est respecté en moyenne parmi les interventions du panel principal.

## Une décision à 11 h, trois conséquences

Site 15122, tirage 8, horizon H8. Cet exemple a été choisi après examen pour illustrer une révision. À 10 h, le plan reste inchangé. À 10 h 30, le risque maximal estimé pour le renfort atteint 31,25 %. À 11 h, il descend à 18,75 % et le succès minimal estimé atteint 68,75 %. Le moteur simule alors le transfert d’un ETP infirmier de U2 à U1 jusqu’à 14 h. Les alertes antérieures des trois unités restent visibles.

Les observations sont **strictement identiques jusqu’à 11 h** dans les trois futurs. La révision prend donc la même décision. Le tableau donne les variations d’attente face au maintien, positives quand l’attente augmente.

| Régime simulé | U0 | U1 | U2 | Total |
|---|---:|---:|---:|---:|
| Stable | 0 | 0 | +180 | **+180** |
| Neutre | 0 | −90 | +180 | **+90** |
| Inversé | 0 | −420 | 0 | **−420** |

Le même renfort peut donc pénaliser l’unité qui cède du personnel ou réduire fortement l’attente de celle qui le reçoit. L’exemple est reproductible à partir du journal fourni.

## Répétition ciblée après examen du panel

Nous avons conservé les politiques et généré 256 nouveaux tirages appariés par régime sur chacun des deux sites où le moteur avait agi. Les tirages 1000 à 1255 sont distincts du test principal. Les sites ont été choisis après lecture des résultats. Cette répétition renseigne sur la variabilité des futurs de ces deux sites. Elle ne constitue pas une validation sur de nouveaux établissements et ne change pas le verdict principal.

| Site et régime à H8 | Actions sur 256 | Succès parmi les actions | Forte perte parmi les actions | Gain moyen toutes gardes |
|---|---:|---:|---:|---:|
| 15113 stable, décision initiale | 256 | 32,0 % | 10,9 % | −5,57 |
| 15113 neutre | 256 | 59,0 % | 7,4 % | +37,44 |
| 15113 inversé | 256 | 83,6 % | 7,4 % | +169,16 |
| 15122 stable, révisions | 45 | 37,8 % | 13,3 % | +3,40 |
| 15122 neutre | 42 | 66,7 % | 11,9 % | +17,17 |
| 15122 inversé | 40 | 77,5 % | 17,5 % | +37,50 |

Sur le site 15122, le gain moyen en régime stable devient positif avec les nouveaux tirages. Pourtant, seulement 17 des 45 révisions réussissent (37,8 %). Au moment de ces 45 décisions, la fréquence de succès prévue (minimum sur les trois hypothèses pour chaque décision) était en moyenne de 69,7 %. L’écart atteint donc 31,9 points sur ces révisions sélectionnées. Sur le site 15113, le plan initial à H8 avait un succès simulé de 68,75 % sous l’hypothèse positive. Il réussit dans 82 des 256 contrôles stables. Ces écarts justifient une nouvelle qualification du risque après sélection. Ils ne suffisent pas à établir une courbe de calibration générale. À H4, le site 15122 ne révise que deux à trois fois par régime, trop peu pour conclure.

## Proposition MAIN-H4-16

Tester des renforts de durée et d’intensité variables, la restitution anticipée lorsqu’elle est autorisée et les priorités encore modifiables. Évaluer explicitement l’effet sur l’unité qui cède le personnel jusqu’à la fin du prêt. Maintenir les engagements confirmés et les seuils actuels comme référence.

Avant tout nouveau classement, mesurer sur des sites distincts la proportion de situations pour lesquelles ce menu élargi contient une option acceptable. Comparer ensuite les 16 voisins actuels à des simulations repartant de l’état effectivement observé, puis recalibrer le risque de la politique complète, révisions et abstentions comprises. Réserver une autre cohorte à la vérification finale.

## Vérifications techniques

La suite hybride a été exécutée avec les tests Chromium activés. Les 753 tests passent, dont 48 dédiés à MAIN-H4-15. Deux tests de navigateur avaient échoué lors d’un essai précédent après un arrêt de Chromium. Ils ont été relancés avec toute la suite. Un avertissement de dépréciation concerne le client de test Starlette. Ruff et le typage strict passent sur les 214 fichiers examinés. Le rapport interactif a été vérifié hors ligne sur des largeurs de 390 et 1 240 pixels.

Une seconde implémentation du calcul de décision a repris les mêmes prévisions, le même menu et le même générateur de contrôle. Elle a reproduit les choix, scores retenus, alertes, écarts par unité et comparaisons statistiques sur tout le panel. L’audit des branches a aussi vérifié 552 960 préfixes avant renfort différé. Cette revue logicielle ne constitue pas une validation scientifique externe.

Une copie propre a régénéré à l’identique les prévisions des 24 sites, les résultats principaux, les témoins complémentaires, le rapport interactif et les diagnostics postérieurs. Le rapport interactif présente le panel principal et les témoins à effectif égal. La répétition sur deux sites et la décomposition des critères sont détaillées ici et fournies séparément dans l’archive.

## Ce que fait la révision

À 10 h sur l’horloge fictive, le moteur compare 32 options immédiates, maintien compris. Il évalue aussi 240 prolongements possibles par établissement. Ces prolongements permettent de commencer un renfort infirmier à une échéance ultérieure sans modifier le transport ni le bionettoyage. Les 24 sites proposent tous un transfert de 1 ETP pendant trois heures. Huit sites ont déjà un engagement infirmier. Les effectifs minimaux, les engagements existants, les files et les réservations restent applicables.

À chaque demi-heure, la politique adaptative examine les files, les occupations, les retards de soins infirmiers et les lits bloqués observés depuis le début de la garde. Dans chaque régime, elle retient les 16 trajectoires les plus proches parmi 32. Elle mesure l’écart sur chaque unité et chaque demi-heure achevée, en divisant par l’écart type simulé avec un plancher de 1. Elle conserve les trois hypothèses, même si l’une semble moins plausible. Cette approximation change le poids des trajectoires initiales. Elle ne reconstruit pas un état latent exact à partir du dernier relevé.

Le moteur peut ajouter un renfort si aucun nouveau prêt n’a déjà été engagé. Il compare la nouvelle branche au maintien initial et à la poursuite du plan en cours. Dans chaque hypothèse et face à chacune des deux références, il exige

- une baisse moyenne stricte de l’attente cumulée,
- au moins 65 % de chances simulées de réduire l’attente totale sans forte perte locale,
- au plus 20 % de risques simulés de forte perte locale.

Une forte perte correspond à plus de 60 patients·minutes d’attente supplémentaire dans au moins une unité. Les alertes propres à chaque unité sont conservées même lorsque les seuils globaux sont franchis. Le critère de classement maximise le plus faible gain moyen. Le maintien reste possible à l’origine et la poursuite du plan reste possible ensuite.

Le moteur compare les actions sur les mêmes aléas. Dans les contrôles, les conséquences du choix modifient les observations ultérieures. Avant tout changement de branche, le programme vérifie l’identité exacte du passé simulé. Le journal de rejeu accepte uniquement les intervalles terminés et reçus au moment de la revue. Il bloque tout ajout sur préfixe incomplet ou suspension externe, conserve les engagements et permet une reprise après réception tardive. Une suspension est fournie explicitement à chaque échéance. Le détecteur de MAIN-H4-14 n’est pas appelé automatiquement. Le test principal suppose des remontées complètes et aucune suspension externe.

## Portée scientifique

Le [protocole principal](SHIFT15_PROTOCOL.md) et les [contrôles complémentaires](SHIFT15_CONTROLS.md) ont été fixés avant lecture des résultats du panel. La sélection des recensements exige trois unités représentées et un renfort réalisable. Chaque site fournit une seule situation initiale. Les 32 tirages par site ne sont pas 32 établissements supplémentaires.

La prévision reprend le moteur physique de la branche GraphWorld et la correction linéaire gelée de MAIN-H4-10. Comme dans le comparateur de [MAIN-H4-14](LATENT_REGIME_COMBINATIONS.md), la transition physique utilise la lecture sans état latent neuronal. Le test n’établit aucun gain attribuable à l’encodeur neuronal. Il évalue la politique de choix. Aucun poids n’est réentraîné.

Les hypothèses de prévision multiplient **toute la correction linéaire** par +1, 0 ou −1. Dans les futurs de contrôle, seul l’effet retardé de la pression des unités voisines change de signe ou s’annule. Son amplitude non nulle dépend de l’établissement. La première demi-heure de contrôle est donc identique entre régimes pour chaque action. Le décideur ne connaît ni cette amplitude ni le régime. Chaque futur conserve son régime pendant les huit heures. L’expérience couvre une incertitude présente dès la décision, sans nouvelle rupture au milieu de la garde.

Les horizons se terminent à 14 h et 18 h. H4 et H8 sont évalués séparément. Un prêt déclenché avant H4 peut se poursuivre après 14 h, sans que son coût ultérieur entre dans le bilan H4. La fin d’un prêt tardif est limitée à H8. La révision permet au plus un nouveau renfort par garde. Elle ne déplace ni les réservations ni les priorités déjà engagées. Ce périmètre laisse à étudier la révision de plusieurs actions successives et les horizons glissants.

Les fréquences de risque sont brutes. La calibration de MAIN-H4-14 portait sur d’autres menus et une décision unique. La réutiliser ici nécessiterait de vérifier sa validité après sélection répétée. Avec 16 voisins, le seuil de succès demande au moins 11 succès et celui de perte tolère au plus 3 pertes. La distance aux voisins peut rester grande. L’absence d’alerte ne prouve pas la fiabilité. Les patients·minutes mesurent l’attente et ne mesurent aucun effet clinique.

## Reproduction

Appliquer le correctif adapté à la base Git selon le README de l’archive. Depuis la racine du dépôt, définir `run` comme chemin absolu du dossier décompressé. Utiliser les dépendances CPU du dépôt. Versions de référence Python 3.11.18, NumPy 2.4.6, SciPy 1.17.1, PyTorch 2.15.0 CPU et Pydantic 2.14.4. L’identité binaire dépend de la plateforme.

```sh
export PYTHONPATH=src:. OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
out=$(mktemp -d)
python -m scripts.shift15_bank --models "$run/models" --output "$out/bank"
python -m scripts.shift15_experiment --bank "$out/bank" --output "$out/results"
python -m scripts.shift15_sensitivity --bank "$out/bank" --input "$out/results" \
  --output "$out/sensitivity.json"
python -m scripts.shift15_report --input "$out/results" --sensitivity "$out/sensitivity.json" \
  --output "$out/viewer.html"
diff -qr "$run/results" "$out/results"
cmp "$run/sensitivity.json" "$out/sensitivity.json"
cmp "$run/viewer.html" "$out/viewer.html"
python -m scripts.shift15_followup --bank "$out/bank" --output "$out/followup.json"
python -m scripts.shift15_feasibility --output "$out/feasibility.json"
cmp "$run/followup.json" "$out/followup.json"
cmp "$run/feasibility.json" "$out/feasibility.json"
pytest -q tests/hybrid/test_shift15*.py
```

Pour accélérer le rejeu, remplacer `$out/bank` par `$run/bank` et omettre la génération des prévisions. Le modèle synthétique est identifié par son empreinte. Chaque fichier de prévisions contient aussi l’empreinte du recensement et du menu. Les empreintes des fichiers sont conservées dans le manifeste des résultats.

### Rejouer les observations seules

```sh
python -m scripts.shift15_example --bank "$run/bank" --site 15122 --draw 8 \
  --regime stable --horizon H8 --output "$out/example"
diff -qr "$run/example" "$out/example"
python -m scripts.shift15_replay --bank "$run/bank" --journal "$run/example/journal.json" \
  > "$out/replayed.json"
cmp "$out/replayed.json" "$run/example/expected.json"
```

Le journal contient les stocks observés, leur heure de réception, les alertes externes et les suspensions. Pour arrêter le rejeu à une échéance, ne conserver que le début de la liste `reviews` jusqu’à cette échéance incluse. La commande ne lit pas les futurs de contrôle. Le fichier séparé `control.json` décrit le régime simulé, le tirage et l’écart final par unité. Le rejeu reste local, limité aux sites synthétiques de l’expérience. Aucune action n’est transmise.
