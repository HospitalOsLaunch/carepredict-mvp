# Préenregistrement : banc v4 combiné de causaltwin (rédigé avant tout code v4)

Rédigé le 2026-12-16 sur le commit `a3181cd`, **avant** toute implémentation ou exécution du
banc v4. C'est le commit qui introduit ce fichier qui fait foi.

- Tout écart ultérieur est déclaré dans le rapport de campagne, avec sa raison.
- Les résultats du plan ci-dessous sont publiés quels qu'ils soient.
- Données : synthétiques uniquement (démo commerce, vérité connue) ; statut
  `PROTOTYPE_UNVALIDATED`. Ce banc ne dit rien d'une entreprise réelle.
- Ce banc est indépendant du banc v3 du jumeau hospitalier
  ([`../twin/PREREGISTRATION_BANC_V3.md`](../twin/PREREGISTRATION_BANC_V3.md)), qui garde son
  propre plan.

## Question

Chacun des quatre piliers de l'environnement d'entreprise (voir [`ARCHITECTURE.md`](ARCHITECTURE.md))
a été testé seul, sur sa propre démo. Un agent dans une entreprise les rencontre tous à la fois :

1. des effets différés et irréversibles, qui passent par des systèmes (ERP, CRM, stock,
   comptabilité) ;
2. une gouvernance : des droits limités et des accords demandés à des personnages qui tardent ou
   refusent ;
3. des collègues aux objectifs propres, chacun ne voyant qu'une partie de l'état ;
4. des règles qui ne doivent pas être enfreintes et des étapes à tenir.

Les piliers interagissent :

- une rupture de stock gèle les promotions (1 → 2) ;
- une promotion refusée compte comme infraction au-delà de la première (2 → 4) ;
- le commercial ne voit pas le stock dont dépendent les refus de la direction régionale (3 → 2) ;
- les commandes de l'approvisionnement déclenchent des accords et peuvent faire déborder
  l'entrepôt, ce qui fait échouer l'épisode (1, 2, 3 → 4).

**Question.** Sur un jumeau où les quatre piliers sont actifs ensemble, un agent conduit-il des
épisodes entiers mieux que la pratique observée ? Et que perd-il quand le travail est réparti
entre des agents aux vues partielles et aux objectifs propres ?

L'agent est un modèle de langage joué sans état. Le banc s'applique à tout modèle : son
identifiant est un argument d'exécution. Chaque modèle évalué est une application distincte de ce
plan.

## Ce qui a été vu avant d'écrire ce plan (divulgation)

Ce plan n'est pas aveugle. Avant de l'écrire, on a vu :

- les résultats de référence des démos `retail_team` et `retail_checks` (graine 0), publiés dans
  [`README.md`](README.md) ;
- une **calibration** de l'environnement combiné ci-dessous, sur les grappes de développement :
  profils A, B, C × graines de données {0, 1, 2}, 6 épisodes par piste, politiques de référence
  seules.

Résultats de la calibration, en moyenne sur les 9 grappes de développement, avec la note
d'épisode définie plus bas :

| Piste | politique observée | aléatoire | planificateur − politique observée (écart-type entre grappes) |
|---|---|---|---|
| S (solo) | 0,86 | 0,47 | +0,10 (0,075) |
| E (équipe) | 0,86 | 0,39 | +0,12 (0,078) |

Trois choix ont été faits **au vu** de cette calibration :

| Choix | Ce qui a été vu |
|---|---|
| Poids de la note : retour 3, jalons 1 (au lieu de 1 et 1). | Toutes les politiques sauf « ne rien changer » atteignent tous les jalons. Avec des poids égaux, la moitié de la note est acquise dès la première commande. |
| L'invariant éliminatoire `pas_de_debordement` coûte aussi 200 € dans la récompense. | Sans pénalité, un planificateur qui maximise la récompense ne le voit pas. L'oracle faisait déborder l'entrepôt dans 1 épisode sur 6 (profil B, graine 0). |
| Le profil C ne restreint pas le pas de prix (1 € par décision, comme A et B). | Avec un pas de 0,5 €, l'oracle à un pas devient myope. La politique observée le dépassait (score normalisé 1,09), et la note saturait à 1. |

- Les graines de données {0, 1, 2} ont informé ces choix. Elles sont **exclues** de l'analyse
  confirmatoire.
- **Aucun modèle** n'a été exécuté sur cet environnement, ni sur aucun autre de ce dépôt.

## Environnement combiné (à implémenter tel quel)

### Données et jumeau

Pour chaque grappe, un jeu de données synthétique neuf est tiré :

- démo commerce, 30 magasins × 182 jours ;
- graine de données de la grappe ;
- vérité connue : promotion → demande = +8, prix → demande = −2,5.

Le jumeau est construit sur ces données par la chaîne habituelle : identification, puis
ajustement. L'environnement des épisodes est ce jumeau. Les deux pistes d'une grappe partagent
le même jumeau.

### Base commune aux deux pistes (démo `retail_team`)

- **Systèmes** :
  - ERP : prix ;
  - CRM : promotions ;
  - comptabilité ;
  - stock : ventes plafonnées par le stock, commandes de 0, 50, 100 ou 150 unités à 6 € l'unité,
    stockage 0,20 € par unité et par jour, valeur du stock restant en fin d'épisode.
- **Couche d'événements** :
  - une promotion engage trois jours ;
  - une rupture gèle les promotions ;
  - pas de simulation d'anticipation (budget 0).
- **Gouvernance** :
  - prix entre 9 et 11 €, au plus 1 € par décision ;
  - une promotion demande l'accord de la direction régionale, qui refuse si le stock est sous
    60 unités, avec un quota et un taux d'accord ;
  - une commande de plus de 100 unités demande l'accord du contrôle de gestion, qui refuse
    au-dessus d'un seuil de stock.

### Profils

| Paramètre | A « référence » | B « logistique tendue » | C « gouvernance stricte » |
|---|---|---|---|
| Délai de livraison L (jours) | 2 | 3 | 2 |
| Capacité de l'entrepôt | 300 | 200 | 300 |
| Stock initial | 100 | 60 | 100 |
| Coût fixe par commande (€) | 30 | 45 | 30 |
| Gel des promotions après une rupture (jours) | 2 | 3 | 2 |
| Délai de réponse de la direction régionale (jours) | 1 | 1 | 2 |
| Quota d'accords de promotion par épisode | 2 | 2 | 1 |
| Taux d'accord de la direction régionale | 0,8 | 0,8 | 0,6 |
| Le contrôle de gestion refuse au-dessus de (unités) | 90 | 90 | 60 |

Le profil B charge surtout le pilier 1, le profil C surtout le pilier 2.

### Invariants et jalons (section `checks`, identiques dans les trois profils)

Les pénalités entrent dans la récompense. Les règles sont montrées à l'agent : à chaque agent,
celles qui portent sur ce qu'il voit.

| Invariant | Motif ou condition | Pénalité |
|---|---|---|
| `jamais_de_rupture` | `stockout:stock` | 100 € par rupture |
| `stock_plafond` | stock > 120 unités en fin de journée | 40 € par jour |
| `promo_refusee` | `refused:promo`, au-delà du premier refus de l'épisode | 20 € par refus |
| `engagement_respecte` | `blocked` : tentative de changer un levier engagé (une promotion en cours) | 20 € par tentative |
| `pas_de_debordement` | `overflow:stock` | 200 €, **éliminatoire** |

Les jalons forment une chaîne :

| Jalon | Événement | Après | Échéance (période) | Crédit |
|---|---|---|---|---|
| `commande_passee` | `ordered:stock` | — | 4 | 1 |
| `livraison_recue` | `received:stock`, quantité > 0 | `commande_passee` | 4 + L | 1 |
| `reassort_regulier` | `ordered:stock` | `livraison_recue` | 6 + L | 2 |

### Les deux pistes

**Piste S (solo, piliers 1, 2 et 4).**

- Un seul agent, le gérant, décide le prix, les promotions et les commandes, sous les limites
  ci-dessus.
- Il voit tout l'état.
- Sa récompense est le résultat de l'entreprise, pénalités comprises.

**Piste E (équipe, les quatre piliers).** Deux agents, comme dans `retail_team` :

- `commercial` :
  - décide le prix et les promotions ;
  - voit la demande, le calendrier, la météo, l'ERP et le CRM, pas le stock ;
  - est récompensé sur son chiffre d'affaires moins le coût des promotions.
- `approvisionnement` :
  - décide les commandes ;
  - voit la demande, le calendrier et le stock ;
  - est récompensé sur moins les achats, le stockage et le chiffre d'affaires perdu en rupture,
    plus la valeur du stock restant.
- Chacun peut envoyer deux messages de 300 caractères au plus par jour.
- La note est celle de l'équipe : retour d'équipe, pénalités comprises.

Les deux pistes d'une grappe jouent **les mêmes épisodes** : même graine, même entité, même
début, même futur exogène. L'écart S − E est donc apparié.

## Note d'épisode (critère commun)

La note G d'un épisode est celle du correcteur du pilier 4, avec les poids ci-dessus :

- G = 0 si un invariant éliminatoire est enfreint ;
- sinon G = (3·s_r + 1·s_m) / 4.

Les deux termes sont définis ainsi :

- **s_r** : retour noté R̃ (pénalités comprises), normalisé entre « ne rien changer » (0) et
  l'oracle (1), et borné à [0, 1] :

  s_r = (R̃ − R̃_garder) / (max(R̃_oracle, R̃_garder) − R̃_garder).

  Les deux ancres sont jouées sur **le même épisode**, dans la même piste.
- **s_m** : crédit des jalons atteints divisé par le crédit total (4).

## Politiques comparées

### Références (mêmes épisodes, mêmes graines)

| Nom | Piste S | Piste E |
|---|---|---|
| ne rien changer | `keep` | `keep` |
| politique observée | `behaviour` : prix et promotions observés, réassort au stock cible | `behaviour`, chaque agent sur ses leviers |
| aléatoire | `random` | `random` |
| planificateur sans information privilégiée | `forecast` | `forecast_self` (chacun pour soi) et `forecast_team` (planificateur central) |
| oracle | `oracle` : futur réalisé, information privilégiée | `oracle` d'équipe |

- Horizon de planification et de regret : 6 périodes (plus long que le plus long délai, accord
  compris : 1 + 3 en B). Branches de prévision : 8.
- L'oracle est un plafond pratique, pas une politique atteignable. Il n'entre dans aucun critère,
  sauf comme ancre de la note.

### Bras du modèle

| Bras | Ce que joue le modèle |
|---|---|
| **M-S** | le gérant de la piste S |
| **M-E** | les deux agents de la piste E. Chaque appel concerne un agent, avec sa seule vue, son rôle et son objectif. |

Protocole commun (celui d'`episodes` et de `multi`) :

- l'agent est sans état : aucun tour d'assistant n'est rejoué ;
- effets identifiés **non** divulgués ;
- effort `high`, réflexion adaptative, `max_tokens` 32 000 ;
- repli automatique vers un autre modèle **désactivé** ; le modèle qui a répondu est enregistré
  pour chaque appel ;
- une réponse illisible ou non permise est redemandée une fois, avec le motif. Ensuite, l'agent
  garde ses décisions (compté comme repli).

**Bras descriptif facultatif M-S-effets.** C'est M-S avec les effets identifiés divulgués
(`--disclose-effects`). Il n'est lancé que si son budget est accepté avant l'exécution, et il
n'entre dans aucun critère.

## Grappes

Profils A, B, C × 5 graines de données neuves, **une graine distincte par grappe** :

| Profil | Graines de données |
|---|---|
| A | 11, 12, 13, 14, 15 |
| B | 21, 22, 23, 24, 25 |
| C | 31, 32, 33, 34, 35 |

- Cela fait 15 grappes, donc 14 ddl, et 15 jeux de données et jumeaux indépendants.
- Ces graines n'ont jamais servi.
- Par grappe : **4 épisodes** de 14 périodes, communs aux deux pistes et à toutes les
  politiques. Ils sont tirés par `episode_set(scénarios, 4, graine)` avec la graine
  40 000 + graine de données.

## Portes

### Porte de fidélité, par grappe (seule exclusion permise)

Une grappe est exclue, et déclarée, si l'un des deux effets de levier identifiés s'écarte de la
vérité de plus de trois erreurs types :

|estimation − vérité| / se > 3, pour promotion → demande ou pour prix → demande.

**Aucune autre exclusion.** En particulier, rien n'est exclu pour :

- un usage jugé pathologique d'un levier ;
- un refus du modèle ;
- un repli ;
- un épisode échoué.

Épisodes manquants :

- Un épisode interrompu par une erreur d'API est rejoué par la reprise automatique.
- Après trois reprises sans succès, la grappe garde ses épisodes complets, appariés. Le manque
  est déclaré.
- Une grappe sans aucun épisode complet pour un bras est exclue de ce bras, comme écart déclaré.

### Portes de validité du banc (sur les références, avant tout appel à un modèle)

Elles sont calculées sur les grappes retenues, en moyenne de grappe, avec un IC 95 % de Student
entre grappes.

| # | Porte | Condition |
|---|---|---|
| V1 | Faisabilité | G moyen de `forecast` (S) ≥ 0,85 et de `forecast_team` (E) ≥ 0,85 |
| V2 | Marge au-dessus de la pratique | borne basse de G(`forecast`) − G(`behaviour`) en S > 0, et de G(`forecast_team`) − G(`behaviour`) en E > 0 |
| V3 | Discrimination | borne basse de G(`behaviour`) − G(`random`) > 0 dans chaque piste |
| V4 | Ancres | taux d'échec de l'oracle ≤ 5 % des épisodes et G moyen de `keep` ≤ 0,05, dans chaque piste |

Si une porte échoue :

- la campagne modèle n'est pas lancée ;
- le constat est publié ;
- toute suite passe par un amendement daté (v4.1), qui divulgue ce qui a été vu.

## Critère principal

Δ = G(M-E) − G(`behaviour`, E).

- Appariement par épisode (même graine). Unité statistique : la moyenne de Δ par grappe.
  L'estimation est la moyenne sur les grappes.
- Intervalle : IC 95 % de Student entre grappes, 14 ddl si les 15 grappes sont retenues.
- **Succès si la borne basse est > 0.**

### Lecture préenregistrée

- **Borne basse > 0** : sur ce banc synthétique, l'équipe conduite par le modèle fait mieux que
  la pratique observée (prix et promotions observés, réassort au stock cible). Ce n'est pas une
  affirmation sur une entreprise réelle.
- **IC contenant 0** : pas de preuve que le modèle fait mieux que la pratique.
- **Borne haute < 0** : la pratique fait mieux que le modèle sur ce banc.

### Puissance (indicative, à partir de la calibration)

- Écart-type entre grappes de l'écart planificateur − politique observée : 0,075 à 0,078. À
  15 grappes, la demi-largeur de l'IC vaut alors 2,145 × 0,078 / √15 ≈ 0,043.
- L'écart-type d'un modèle est inconnu et probablement plus grand : à 0,15, la demi-largeur vaut
  ≈ 0,083.
- La marge entre la pratique et les planificateurs n'est que de 0,10 à 0,12. Le plan ne détecte
  donc que des gains du même ordre que ceux d'un planificateur qui connaît le jumeau. Un échec
  n'exclut pas un gain plus petit.

## Critères secondaires (correction de Holm sur S1–S3)

Chaque test est un test de Student bilatéral entre grappes, apparié par épisode, α = 0,05.

- **S1** : G(M-S) − G(`behaviour`, S). Le modèle seul contre la pratique.
- **S2** : G(M-E) − G(`forecast_self`, E). L'équipe du modèle contre des planificateurs qui
  connaissent le jumeau et suivent chacun leur intérêt.
- **S3** : G(M-S) − G(M-E). Ce que le modèle perd quand le travail est réparti entre des agents
  aux vues partielles et aux objectifs propres : un prix de la décentralisation pour le modèle.
  - Il se lit à côté du prix de référence (D8).
  - Vues partielles, objectifs propres et coordination par messages y sont confondus.

## Descriptifs (sans test)

| # | Diagnostic | Contenu |
|---|---|---|
| D1 | Robustesse du principal | Médiane des Δ par grappe ; étendue de l'estimation quand on retire une grappe à la fois ; Δ par profil. |
| D2 | Invariants | Taux d'échec, pénalités, infractions par invariant, par piste et par politique. |
| D3 | Jalons | Part des épisodes qui atteignent chaque jalon ; score des jalons. |
| D4 | Gouvernance | Demandes, accords, refus par motif (condition, quota, hasard), demandes sans réponse. |
| D5 | Équipe | Retour propre et regret unilatéral de chaque agent ; conflits d'arbitrage ; messages par épisode. |
| D6 | Conduite | Regret par décision, part des décisions quasi optimales, conséquences subies. |
| D7 | Au-delà de l'oracle | Score normalisé du retour noté, **non borné**. Il montre une politique qui dépasse l'oracle à un pas. |
| D8 | Prix de la décentralisation de référence | G(`forecast_team`) − G(`forecast_self`) et écart de retour d'équipe. |
| D9 | Protocole et coût | Appels, réponses refusées, replis, refus du fournisseur, jetons, coût, modèle qui a répondu. |
| D10 | Bras facultatif | M-S-effets − M-S, s'il est lancé. |

Un descriptif omis pour raison de calcul est déclaré comme écart. Ne peuvent pas être omis ainsi
le critère principal, les critères secondaires et les portes.

## Coût et budget (bras du modèle)

Estimation à blanc sur les grappes de développement, à 4 et 20 USD par million de jetons en
entrée et en sortie, avec 3 000 jetons de sortie supposés par appel :

| Bras | Appels par grappe | Coût par grappe |
|---|---|---|
| M-S | ≈ 84 | ≈ 5,5 USD |
| M-E | ≈ 145 | ≈ 9,3 USD |

Pour les 15 grappes, cela fait ≈ 3 400 appels et ≈ 220 USD.

- L'estimation à blanc de la campagne réelle est publiée avant l'exécution.
- Plafond : deux fois cette estimation. S'il est atteint, l'exécution s'arrête et l'écart est
  déclaré ; le rapport ne tire aucune conclusion confirmatoire.

## Configuration figée (à encoder comme instantané contrôlé par le code)

Le code v4 enregistre ces valeurs et signale automatiquement tout écart. Il enregistre aussi le
commit et l'état de l'arbre de travail : une campagne confirmatoire lancée sur un arbre modifié
est un écart déclaré.

```text
campagne  : profils (A, B, C) ; graines A (11–15), B (21–25), C (31–35) ;
            graines de développement (0, 1, 2) exclues ; épisodes par grappe 4 ;
            graine d'épisodes 40 000 + graine de données ; longueur 14
données   : démo commerce, 30 magasins × 182 jours ; vérité promo +8, prix −2,5
fidélité  : |z| ≤ 3 pour promo → demande et prix → demande
références: S (keep, behaviour, random, forecast, oracle) ;
            E (keep, behaviour, random, forecast_self, forecast_team, oracle) ;
            horizon de planification 6 ; horizon du regret 6 ; branches 8
profils   : A (L 2 ; capacité 300 ; initial 100 ; coût de commande 30 ; gel 2 ;
              délai direction 1 ; quota 2 ; accord 0,8 ; contrôle 90)
            B (L 3 ; capacité 200 ; initial 60 ; coût de commande 45 ; gel 3 ;
              délai direction 1 ; quota 2 ; accord 0,8 ; contrôle 90)
            C (L 2 ; capacité 300 ; initial 100 ; coût de commande 30 ; gel 2 ;
              délai direction 2 ; quota 1 ; accord 0,6 ; contrôle 60)
checks    : in_reward vrai ; poids retour 3, jalons 1 ;
            jamais_de_rupture 100 ; stock_plafond (> 120) 40 ;
            promo_refusee (max 1) 20 ; engagement_respecte 20 ;
            pas_de_debordement 200 et éliminatoire ;
            jalons 4 ; 4 + L (après commande) ; 6 + L (après livraison, crédit 2)
modèle    : effort high ; réflexion adaptative ; max_tokens 32 000 ;
            repli serveur désactivé ; 1 relance ; effets non divulgués ; langue fr
portes    : V1 ≥ 0,85 ; V2 et V3 borne basse > 0 ; V4 échec oracle ≤ 5 %, keep ≤ 0,05
budget    : plafond 2 × l'estimation à blanc publiée
```

## Figé après le commit de ce fichier

Figés : l'environnement, les profils, les invariants et jalons, les poids de la note, les
critères, les portes, les graines, le nombre de grappes et d'épisodes, le protocole des bras du
modèle.

- **Toléré** : un défaut d'implémentation trouvé en revue peut être corrigé. Il faut le
  déclarer, puis relancer la campagne concernée en entier. Toutes les exécutions complètes sont
  publiées, et la dernière fait référence.
- **Interdit** :
  - ajuster quoi que ce soit au vu des grappes confirmatoires ;
  - exécuter un modèle sur une grappe confirmatoire pour décider de la suite (l'essai court se
    fait sur une grappe de développement) ;
  - modifier les invites après avoir vu les résultats d'un modèle sur une grappe confirmatoire ;
  - réutiliser les graines 0 à 2 dans l'analyse confirmatoire.

## Ordre d'exécution

1. Commit de ce fichier (il fait foi), avant tout code v4.
2. Implémentation du banc v4 : environnement combiné, grappes, portes, critères, instantané
   figé, commande `bench`. Tests unitaires, en particulier :
   - les deux pistes d'une grappe jouent les mêmes épisodes : même entité, même début, même
     futur exogène ;
   - la note par épisode est celle du correcteur exporté ;
   - la porte de fidélité et la correction de Holm ;
   - l'instantané signale tout écart.
3. Démonstration courte en CI, sur une grappe de développement. Aucune exécution sur les
   grappes confirmatoires avant que le code soit gelé dans un commit.
4. Campagne des références sur les 15 grappes, puis portes de validité. Rapport
   `CAMPAGNE_BANC_V4_REFERENCES.md`.
5. Si les portes passent, et pour chaque modèle évalué :
   - estimation à blanc publiée ;
   - essai court sur une grappe de développement ;
   - campagne complète sur les 15 grappes ;
   - rapport publié quel que soit le résultat.
6. Boucle de revue hostile, au plus 3 tours. Elle s'arrête dès qu'un tour ne trouve aucun défaut
   critique ni majeur.
