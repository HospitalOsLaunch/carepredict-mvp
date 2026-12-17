# causaltwin dans un environnement d'entreprise complet

Statut : `PROTOTYPE_UNVALIDATED`. Note d'architecture : ce que `causaltwin` couvre, ce qu'il ne
couvre pas, et dans quel ordre combler les manques.

## Le cadre

Un environnement d'entraînement d'agents d'entreprise de type « world model » repose sur quatre
piliers :

1. **Graphe causal et effets différés** : horloge simulée et file d'événements, propagation d'état
   entre logiciels, irréversibilité et coût de réparation.
2. **Gouvernance** : permissions (RBAC, ABAC), approbations, personnages non joueurs (collègues,
   clients, fournisseurs) qui répondent, refusent ou tardent.
3. **Multi-agents et observabilité partielle** : plusieurs agents, des objectifs en conflit,
   chacun ne voyant qu'une partie de l'état.
4. **Correcteurs d'invariants et jalons** : des règles qui ne doivent jamais être violées, des
   étapes intermédiaires vérifiables, une attribution du mérite sur de longues trajectoires.

## Où en est causaltwin

| Pilier | Couvert | Manque |
|---|---|---|
| 1. Causalité et effets différés | modèle structurel identifié sur les données (expérience, ajustement, a priori) ; effets retardés (`lag`) ; file d'événements déterministe, délais de mise en œuvre, coûts de changement, irréversibilité avec engagement, règles différées avec alerte, réparation à temps, gel de leviers, imputation en fin d'horizon ; anticipation budgétée (`dynamics.py`) ; plusieurs systèmes simulés sur l'état du jumeau : ERP et CRM portent les leviers, un stock plafonne les ventes, livre avec délai et gèle des leviers en rupture, une comptabilité tient les comptes, outils par système (`systems.py`) | règles et paramètres des systèmes déclarés, pas appris ; les systèmes ne rétroagissent pas sur les équations du jumeau (une rupture ne décourage pas la demande suivante) ; pas de connecteur vers de vrais logiciels |
| 2. Gouvernance | rôle de l'agent avec refus par défaut, limites par levier (plage, plus grand changement par décision), approbations avec délai de réponse, personnages non joueurs qui refusent sur condition observée, quota ou au hasard (tirages fixés par épisode, contrefactuels exacts), outils et serveur filtrés par le rôle (`dynamics.py`, section `governance`) | personnages au comportement appris des journaux d'approbation ; approbations à plusieurs niveaux ; budget cumulé par rôle ; séparation des tâches ; personnages qui prennent l'initiative (demandes, relances) |
| 3. Multi-agents, observabilité partielle | plusieurs agents sur un même jumeau, chacun avec ses leviers, son rôle, sa vue (variables, systèmes et messages d'événements filtrés) et son objectif (part de la récompense commune, termes, lignes de comptabilité) ; arbitrage d'un levier partagé par priorité, avec notification ; messages remis à la période suivante ; regret d'équipe et regret unilatéral exacts ; prix de la décentralisation mesuré contre un planificateur central (`multiagent.py`, section `multiagent`) ; confondeurs latents, règles et personnages cachés | négociation, vote ou enchères ; messages vérifiés ; équilibres (meilleures réponses itérées) ; agents qui arrivent ou partent en cours d'épisode ; vues apprises des droits d'accès réels |
| 4. Correcteurs et jalons | invariants déclaratifs évalués sur le journal d'événements pendant l'épisode : motifs (« jamais de rupture », au plus N fois, « jamais de demande d'engagement irréversible sans anticipation » avec `requires`), conditions sur l'état de fin de période, pénalités dans la récompense ou en notation seule, invariants éliminatoires ; jalons datés, chaînés (`after`), avec échéance et crédit ; note d'épisode normalisée par « ne rien changer » et l'oracle ; tâches notables et correcteur autonome exportés ; règles et messages filtrés par la vue de chaque agent (`checks.py`, section `checks`) ; correcteur RFT à crédit partiel ; retour contrefactuel exact de chaque action sous nombres aléatoires communs | règles apprises des incidents passés ; invariants sur des séquences (motifs temporels à plusieurs entrées) ; jalons hiérarchiques ; vérification que l'anticipation porte sur l'action engagée |

## Positionnement : un moteur de conséquences

Les simulateurs d'environnement d'entreprise reproduisent surtout des **flux de travail** : des
applications, des tickets, des courriels, des permissions. Ils répondent à « l'agent a-t-il fait la
bonne suite d'opérations ? ». Ce qu'ils ne savent pas dire, c'est **ce que cette suite produit
dans le monde** : la demande, l'attrition, la marge, les ruptures, des semaines plus tard.

`causaltwin` répond à cette seconde question à partir des données de l'entreprise : un modèle
causal identifié, des contrefactuels exacts, des conséquences différées et irréversibles. Il est
complémentaire d'un simulateur de flux : celui-ci décide quelles actions sont possibles et qui
doit les approuver ; `causaltwin` calcule leurs effets. Le contrat `Simulator` (`protocol.py`) et
le serveur HTTP sont les points de branchement.

## Ordre proposé

1. **Fait** : file d'événements, délais, irréversibilité, règles différées, anticipation
   (`dynamics.py`, section `dynamics` de la spec).
2. **Fait** : applications simulées (`systems.py`, section `systems` de la spec). ERP, CRM,
   stock et comptabilité partagent l'état du jumeau, chacun avec ses outils ; une décision passe
   par le système qui la porte et se propage aux autres (campagne → demande → stock → rupture →
   CRM gelé → comptes). Reste : rétroaction des systèmes sur le jumeau, paramètres appris des
   journaux de commandes quand ils existent.
3. **Fait** : gouvernance (section `governance` de la spec, dans la couche d'événements). Le
   rôle de l'agent fixe les leviers qu'il peut changer et dans quelles limites ; un changement
   soumis à approbation devient une demande, gelée jusqu'à la réponse d'un personnage non
   joueur qui peut refuser (condition, quota, hasard). Reste : comportement des personnages
   appris des journaux d'approbation quand ils existent, approbations à plusieurs niveaux,
   budget cumulé, séparation des tâches.
4. **Fait** : plusieurs agents (section `multiagent` de la spec, `multiagent.py`). Chaque agent
   décide ses leviers sous son rôle, voit une partie de l'état et poursuit son objectif ; un
   levier partagé est arbitré par priorité ; les agents échangent de courts messages. Le
   rapport mesure le retour d'équipe et celui de chaque agent, les regrets et le prix de la
   décentralisation. Reste : négociation, équilibres, messages vérifiés.
5. **Fait** : invariants et jalons (section `checks` de la spec, évaluée dans la couche
   d'événements, notée par `checks.py`). Les règles sont évaluées sur le journal pendant
   l'épisode ; une infraction coûte sa pénalité et peut faire échouer l'épisode ; un jalon
   atteint à temps rapporte son crédit. La note d'épisode combine le retour noté et le score
   des jalons ; le correcteur autonome et des tâches notables sont exportés. Reste : motifs
   temporels à plusieurs entrées, règles apprises des incidents passés.

## Ce que mesure aujourd'hui l'évaluation

- `evaluate` : l'inférence causale question par question (associations, interventions,
  contrefactuels, décisions à un pas) contre les lignes de base et le plafond du contexte.
- `episodes` : la conduite d'épisodes entiers avec la couche d'événements et, quand la spec en
  déclare, les systèmes (commandes, ruptures, comptes), contre des politiques de référence sur
  les mêmes graines, avec un regret exact par décision ; avec ou sans les effets identifiés
  donnés au modèle. Sous gouvernance, les actions comparées sont les actions permises et le
  rapport compte demandes, accords et refus par motif.

- Avec une section `checks`, `episodes` et `multi` notent aussi chaque politique : note
  d'épisode, échecs, pénalités, infractions par invariant, jalons atteints.

- `multi` : le travail à plusieurs agents. Le modèle joue tout ou partie des agents, les autres
  suivent une politique de référence. On mesure le retour d'équipe et celui de chaque agent, les
  regrets d'équipe et unilatéraux, les conflits d'arbitrage, les messages et les demandes
  d'approbation. Le prix de la décentralisation est mesuré entre un planificateur central et
  des agents qui ne suivent que leur intérêt.

- `bench` : le banc v4 combiné, préenregistré
  ([`PREREGISTRATION_BANC_V4.md`](PREREGISTRATION_BANC_V4.md)). Les quatre piliers sont actifs
  ensemble, sur 15 grappes (trois profils d'entreprise × cinq graines). Deux pistes jouent les
  mêmes épisodes sur le même jumeau : un agent seul (piliers 1, 2, 4) et une équipe de deux
  agents (les quatre piliers). La note d'épisode est celle du correcteur exporté. Il y a quatre
  portes de validité sur les références avant toute campagne modèle, un critère principal et
  trois critères secondaires corrigés par Holm (`bench.py`).

- `agentenv` (option, `adapters/agentenv.py`) : le jumeau servi comme environnement AgentEnv.
  Il expose des outils MCP pour l'agent et un plan de données protégé par jeton (chargement de
  l'épisode, fiche de notation). L'artefact correcteur reprend le correcteur exporté. Le module
  écrit aussi des dossiers de tâches. Le cœur ne l'importe pas, et ses paquets ont leur propre
  verrou (`requirements-agentenv.lock`).
