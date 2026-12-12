# Plusieurs instances et dimensionnement

[English](../en/scaling.md) · **Français**

Le serveur ne garde rien entre deux requêtes dont un autre réplica aurait besoin : ni cache de
résultats, ni état d'un appelant. Plusieurs réplicas derrière un même Service, une Route ou un
Ingress servent les mêmes clients, à condition que le transport ne garde pas de session dans un
pod. Cette page dit comment, comment dimensionner un réplica, et comment un réplica s'arrête sans
couper un appel ni laisser une requête dans Trino.

## Révisions du protocole et sessions

Un client MCP parle une révision du protocole. Le SDK officiel 2.3 les sert toutes, de deux
façons :

| Révision du client | Ce que le client envoie | Servi par |
|---|---|---|
| 2026-07-28 | chaque requête seule, sans poignée de main ni `Mcp-Session-Id` | n'importe quel réplica, quel que soit le réglage ci-dessous |
| 2024-11-05 à 2025-11-25 | une poignée de main `initialize`, puis ses requêtes | n'importe quel réplica avec `MCP_STATELESS_HTTP=true` (le défaut) ; avec `false`, seulement le réplica qui garde sa session |

`MCP_STATELESS_HTTP=true`, le défaut depuis la 0.9.0, sert chaque requête du streamable HTTP
seule, sans session. Un client d'une révision 2025 ne reçoit pas de `Mcp-Session-Id`, et chaque
réplica répond à chacune de ses requêtes. Le serveur n'envoie aucune requête au client (ni
sampling, ni elicitation) et aucune notification en dehors d'un appel : une session ne
porterait rien. Le client perd le flux qu'il peut ouvrir par `GET` pour ces notifications : le
serveur répond `405`, comme la spécification MCP le demande à un serveur qui n'offre pas ce flux,
et le client officiel continue sans lui.

Une session appartient à l'appelant vérifié qui l'a ouverte, ici comme en `sse` : une requête qui
la nomme avec le token d'un autre utilisateur, ou d'une autre application, reçoit
`404 Session not found`. Le même appelant la garde quand son token est renouvelé.

Avec `MCP_STATELESS_HTTP=false`, la session vit dans la mémoire d'un pod. Un client dont la
requête suivante atteint un autre pod reçoit `404 Session not found`, et le client officiel
n'ouvre pas de nouvelle session : le MCP host affiche l'erreur. Un tel déploiement a besoin
d'une affinité qui envoie toutes les connexions d'un client au même pod :

| Devant le serveur | Affinité |
|---|---|
| Service Kubernetes (clients dans le cluster) | `service.sessionAffinity: ClientIP` dans la chart (`sessionAffinityTimeoutSeconds`, 10800 s par défaut) |
| Route OpenShift | le cookie du routeur, par défaut, pour les MCP hosts qui renvoient les cookies ; sinon `haproxy.router.openshift.io/balance: source` et `haproxy.router.openshift.io/disable_cookies: "true"` dans `route.annotations` |
| ingress-nginx | `nginx.ingress.kubernetes.io/upstream-hash-by: "$remote_addr"`, ou son affinité par cookie |

Une affinité par adresse du client envoie au même pod tous les clients placés derrière un même
NAT ou un même proxy. Et une session disparaît avec son pod, à une mise à jour comme à une
panne : le SDK ne propose pas de stockage partagé des sessions. Le transport `sse` garde
toujours sa session dans un pod, et demande lui aussi une affinité.

Avec plus d'un réplica (`replicaCount`, ou `autoscaling.maxReplicas`), les notes de la chart
avertissent quand le transport garde des sessions et que le Service ne pose aucune affinité.
Elles avertissent au lieu de refuser : un déploiement dont tous les clients parlent 2026-07-28
fonctionne sans l'un ni l'autre.

## Dimensionner un réplica

Ordres de grandeur, avec le SDK officiel comme client, Trino sur un CPU :

| Mesure | Valeur |
|---|---|
| appels qui n'atteignent jamais Trino (une écriture refusée), un réplica d'un CPU | environ 375 appels/s, p95 sous 130 ms à 32 clients |
| la même chose, deux et trois réplicas | 450 à 600 appels/s, limités par l'unique client de charge |
| mémoire d'un réplica | 70 à 135 Mio au repos et en charge |
| 32 appels à la fois sur un réplica de 768 Mio (la limite de la chart), Trino 484, Linux | lignes de 1 Mo : 350 Mio au pic ; petites lignes (une table de faits) : 530 Mio ; lignes de 10 000 entiers dans un tableau : 340 Mio ; lignes de 9 tableaux de ce genre : tué par manque de mémoire |
| 8 appels à la fois, lignes de 8 Mo | 265 Mio au pic |
| appels avec une requête Trino légère | environ 10 appels/s, Trino à son unique CPU pendant que le serveur restait sous 0,2 CPU |

Le serveur est rarement le goulot : c'est Trino. Dimensionnez d'abord les réplicas pour la
disponibilité (deux au moins, pour qu'un réponde pendant que l'autre redémarre), puis pour la
concurrence : un réplica exécute `MCP_MAX_CONCURRENT_CALLS` appels de tool à la fois (32 par
défaut) et répond `busy` au-delà, donc gardez `réplicas ≥ appels simultanés en pointe /
MCP_MAX_CONCURRENT_CALLS`, avec une marge. La mémoire d'un appel suit une page de la réponse de
Trino une fois lue, plusieurs fois sa taille : là où des agents lisent côte à côte de larges
tableaux ou maps, montez la limite de mémoire à 1 Gio ou baissez `MCP_MAX_CONCURRENT_CALLS`. Les
images posent `MALLOC_ARENA_MAX=2` ; posez-le aussi quand le serveur tourne hors d'elles sous
Linux, sinon les mêmes appels prennent environ deux fois plus de mémoire. Dimensionnez ensuite Trino et
ses groupes de ressources, là où se règle la vraie capacité (voir
[Exploitation](operations.md#mise-à-léchelle-et-groupes-de-ressources)).

| Usage | requests | limits | Réplicas |
|---|---|---|---|
| test, démonstration (les défauts de la chart) | `100m` / `192Mi` | `1` / `768Mi` | 1, ou 2 pour essayer une bascule |
| production ([`ci/production-values.yaml`](../../charts/akko-mcp-trino/ci/production-values.yaml)) | `250m` / `384Mi` | `1` / `768Mi` | 2 à 6 par l'autoscaler, un budget de perturbation, répartis sur les nœuds et les zones |

## Un arrêt propre

Kubernetes arrête un pod par SIGTERM, le retire des points d'accès du Service au même moment, et
le tue une fois `terminationGracePeriodSeconds` écoulé. Le serveur alors :

1. sert encore pendant `MCP_SHUTDOWN_DELAY_SECONDS` (`shutdown.delaySeconds`, 5 s par défaut),
   chaque réponse fermant sa connexion (`Connection: close`), pendant que les points d'accès
   quittent les répartiteurs : chaque client ouvre une nouvelle connexion pour sa requête
   suivante, qui atteint un autre réplica. Aucune connexion n'est fermée sous un client qui y
   envoie une requête ;
2. cesse d'accepter des connexions et met fin à ce qui ne porte aucun appel : les connexions au
   repos, les flux d'événements que des clients gardent ouverts, et les requêtes dont le corps
   n'est pas arrivé en entier, auxquelles il répond `503`. Un client au repos ne retient pas le
   pod, et un pod sans appel en cours s'arrête ici. En `sse`, où les réponses passent par les flux
   d'événements, les flux se ferment une fois qu'aucun appel ne tourne ;
3. laisse aux appels en cours `MCP_SHUTDOWN_TIMEOUT_SECONDS`
   (`shutdown.timeoutSeconds`) pour finir et répondre. Non posé, c'est le plus long qu'un appel
   peut durer : `MCP_CALL_TIMEOUT_SECONDS`, sinon `TRINO_QUERY_TIMEOUT_SECONDS`, sinon 120 s ;
4. au-delà, arrête les appels encore en cours, annule leurs requêtes dans Trino, et s'arrête.
   Aucune requête ne reste à tourner jusqu'à la limite propre de Trino.

La chart calcule le délai de grâce à partir de ces étapes : le délai, le temps d'arrêt,
une requête vers Trino pour les annulations (`trino.requestTimeoutSeconds`, 30 s par défaut) et
`shutdown.marginSeconds`, soit 165 s avec les défauts. Un délai de grâce plus court posé à la
main déclenche un avertissement.

Le délai est celui du serveur, pas un hook `preStop` qui lance `sleep` : il ne demande aucun
binaire dans l'image, et les réponses qu'il sert ferment leur connexion, ce qu'un `sleep` ne
sait pas faire. Sans le délai, le répartiteur
envoie encore un instant de nouvelles connexions au pod qui s'arrête, et les clients qui se
connectent pendant l'arrêt sont refusés ; gardez la valeur par défaut de 5 s.

Une requête encore en cours au-delà du temps d'arrêt est annulée dans Trino (`USER_CANCELED`),
avant la fin de son propre budget ; un appel qui tient dans le temps d'arrêt finit sur le pod qui
s'arrête et son client reçoit la réponse.

### Un arrêt immédiat

Un second SIGTERM, à n'importe quel moment de l'arrêt, ou un premier SIGINT (Ctrl+C), arrête
aussitôt : le serveur annule dans Trino les requêtes des appels en cours, répond à ces appels par
une erreur, et s'arrête, sa ligne d'audit `server_stop` écrite. Cela prend environ une seconde. Un
Trino qui ne répond pas le retient 5 s au plus : le processus se termine alors quoi qu'il attende
encore, avec le code de sortie 128 plus le numéro du signal.

En stdio, un serveur n'a qu'un utilisateur et s'arrête aussitôt dès le premier SIGTERM ou Ctrl+C :
il laisse 2 s au plus aux annulations, écrit sa ligne `server_stop`, ferme les fournisseurs de
contexte, et s'arrête. Quand le MCP host ferme son stdin, les appels en cours sont annulés dans
Trino aussi.

## Mises à jour et vidages de nœuds

La stratégie de mise à jour de la chart est `maxUnavailable: 0` et `maxSurge: 1` : un nouveau pod
est prêt avant qu'un ancien s'arrête, puis l'ancien s'arrête proprement comme ci-dessus. Le
Deployment garde 3 anciens ReplicaSets pour un retour arrière (`revisionHistoryLimit`), là où
Kubernetes en garde 10 : chacun compte dans le quota du namespace. Avec le
transport sans état par défaut, un client continue de fonctionner pendant la mise à jour : son
appel en cours finit sur l'ancien pod, et sa requête suivante atteint un nouveau. Avec le
transport sans état, les clients traversent une mise à jour progressive sans erreur.

Ce qui reste perdu :

- un appel coupé par SIGKILL : un pod supprimé avec `--grace-period=0 --force`, tué par le noyau
  par manque de mémoire, ou au-delà de son délai de grâce. Son client attend son délai de
  lecture ;
- un appel plus long que le temps d'arrêt : son client reçoit une erreur, et sa requête est
  annulée ;
- avec `MCP_STATELESS_HTTP=false` ou `sse`, toutes les sessions du pod qui s'arrête : le client
  d'une révision 2025 reçoit `404 Session not found` à sa requête suivante.

Pour les vidages de nœuds, posez `podDisruptionBudget.enabled: true` avec `maxUnavailable: 1` ;
avec plus d'un réplica, les notes avertissent tant qu'il est désactivé. `podAntiAffinity: soft`,
le défaut, répartit les réplicas sur les nœuds quand c'est possible, et `hard` impose un réplica
par nœud. Ajoutez des `topologySpreadConstraints` pour les répartir sur les zones.

## Autoscaling

`autoscaling.enabled: true` ajoute un HorizontalPodAutoscaler (`autoscaling/v2`) entre
`minReplicas` (2) et `maxReplicas` (6), sur le CPU à `targetCPUUtilizationPercentage` (70) de
`resources.requests.cpu`, qui doit alors être posé : le rendu le refuse sinon. Une cible mémoire
est désactivée par défaut : un processus Python rend peu de mémoire, elle ferait monter le
nombre de réplicas et rarement descendre. Le Deployment laisse alors le nombre de réplicas à
l'autoscaler.

Ajouter des réplicas au serveur n'ajoute aucune capacité à Trino : un autoscaler sur le serveur
n'aide que si Trino a de la place pour plus de requêtes à la fois.
