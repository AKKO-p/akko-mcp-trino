# Guide d'audit

[English](../en/audit.md) · **Français**

Cette page s'adresse à qui audite ce que des agents ont fait par le serveur : un auditeur interne,
une équipe de sécurité, l'inspecteur d'un superviseur. Elle dit ce que contient la piste, comment
suivre un appel de sa ligne d'audit jusqu'aux requêtes que Trino a exécutées et aux décisions que
Ranger a prises, comment envoyer la piste à un SIEM dans un schéma standard, et ce que chaque point
des exigences de journalisation de DORA y trouve. Les champs eux-mêmes sont décrits dans
[Exploitation](operations.md#audit-et-journaux), et leur schéma est
[`docs/audit-schema-v2.json`](../audit-schema-v2.json).

## Ce que contient la piste

Chaque processus écrit une ligne par appel de tool (`tool_call`), une par requête refusée avant
tout tool (`refused`), une au démarrage (`server_start`) et une à l'arrêt (`server_stop`), sur le
logger `mcp.audit`, en JSON avec `MCP_LOG_FORMAT=json`. Une ligne ne contient jamais de jeton,
d'argument de tool, de texte d'instruction ni de valeur lue : elle dit qui a appelé, d'où, quel
tool, les requêtes Trino envoyées (leurs identifiants, l'empreinte de l'instruction), les tables
que l'instruction nomme, le résultat, la durée, et comment retrouver l'appel dans la trace du
client.

| Gardé par | Ce qu'il garde d'un appel | Où |
|---|---|---|
| le serveur | la ligne d'audit | le collecteur de journaux de la plateforme |
| Trino | chaque requête, avec le `request_id` de l'appel en trace token et en tag client | un event listener (HTTP, MySQL, Kafka, OpenLineage), `/v1/query` |
| Ranger | chaque décision d'accès demandée par Trino | la destination d'audit du plugin (Solr, HDFS, un fichier, un journal) |
| le backend de traces | les spans du serveur, sous la trace du client (`MCP_OTEL=on`) | le backend OpenTelemetry |

## Les questions d'un audit

| Question | La ligne d'audit | Trino | Ranger |
|---|---|---|---|
| Qui ? | `subject`, celui d'un jeton vérifié | `user` (en mode `service` le compte du serveur, et `subject` dans `client_info`) | `reqUser`, comme le `user` de Trino |
| Par quelle application ? | `client_id`, vérifié ; `mcp_client`, déclaré | `client_info.client_id` | non |
| D'où ? | `client_ip` (derrière un proxy de confiance, l'adresse qu'il transmet) | l'adresse du serveur, pas celle de l'appelant | plugin propre à Trino : `cliIP`, l'adresse du serveur |
| Quand ? | `ts` (UTC, millisecondes, la fin de l'appel), `duration_ms` | `created`, `end` | `evtTime` |
| Quel tool ? | `tool` ; jamais ses arguments | `client_tags` `tool=` | non |
| Quelles requêtes ? | `query_ids` | `query_id`, `trace_token` = `request_id` | plugin propre à Trino : un enregistrement `queryid` |
| Quelle instruction ? | `sql_sha256`, l'empreinte du texte que garde Trino | `query` | plugin propre à Trino : `reqData` |
| Quelles tables ? | `tables`, celles que nomme l'instruction | les tables lues, vues résolues | `resource` de chaque décision |
| Avec quel résultat ? | `ok`, `error` (un code), `rows`, `truncated` | `query_state`, `error_code` | `result`, `policy` |
| Refusé avant tout tool ? | `event=refused`, `reason`, `status` ; pour un appel de tool, `tool`, `rpc_id` et `trace_id` aussi | non | non |
| Quelle configuration tournait ? | `server_start` : `version`, `build`, `config_sha256`, `trino.user` (le compte Trino propre au serveur, s'il en a un) | | `policy_version` |
| Quel serveur l'a écrite ? | `server` (`akko-mcp-trino`), sur chaque ligne | `client_info.app` | non |
| La piste est-elle complète ? | `seq` sans trou pour chaque `instance`, `server_stop.last_seq` | | |

## Relier un appel à Trino et à Ranger

Les commandes ci-dessous demandent `jq` 1.6 ou plus récent et `sha256sum` (sur macOS,
`shasum -a 256`). Elles lisent trois fichiers, un objet JSON par ligne, exportés de l'endroit où
chaque composant garde ses enregistrements :

| Fichier | Ce qu'il contient | Exporté de |
|---|---|---|
| `audit.jsonl` | les lignes d'audit du serveur | le collecteur de journaux, les lignes de `mcp.audit` |
| `trino-queries.jsonl` | l'historique de Trino, avec `query_id`, `user`, `trace_token`, `client_tags_json`, `query`, `query_state` | un event listener, par exemple celui de MySQL (la requête ci-dessous) |
| `ranger-audit.jsonl` | les enregistrements d'audit de Ranger | la destination d'audit du plugin |

L'historique de l'event listener MySQL de Trino, en un objet JSON par requête :

```sql
SELECT JSON_OBJECT('query_id', query_id, 'user', user, 'source', source,
  'trace_token', trace_token, 'client_info', client_info,
  'client_tags_json', client_tags_json, 'query', query, 'query_state', query_state)
FROM trino_queries WHERE source = 'trino-mcp' ORDER BY query_id;
```

### 1. Les appels d'une personne

La personne et l'appel audités ; chaque étape ci-dessous lit ces deux variables.

```bash
SUBJECT=alice
REQUEST_ID=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03
```

Les appels de la personne, puis la ligne de l'appel :

```bash
jq -c --arg who "$SUBJECT" 'select(.event == "tool_call" and .subject == $who)
  | {ts, request_id, tool, ok, error, query_ids, tables}' audit.jsonl
jq -c --arg id "$REQUEST_ID" 'select(.request_id == $id)' audit.jsonl > call.json
jq '{ts, subject, client_id, trino_user, tool, ok, error, duration_ms, query_ids, sql_sha256, tables}' call.json
```

Une requête refusée avant tout tool a aussi sa ligne, avec sa raison : à la porte, par les
limites du serveur, pour un appel de tool que le serveur ne prend pas (`unknown_tool`,
`invalid_arguments`), et pour un appel annulé avant que son tool s'exécute (`cancelled`) :

```bash
jq -c 'select(.event == "refused") | {ts, request_id, reason, status, client_ip}' audit.jsonl
```

### 2. Ce que Trino a exécuté

Les requêtes dont la ligne donne l'identifiant, et celles que Trino garde sous le trace token de
l'appel :

```bash
jq -c --slurpfile call call.json 'select(.query_id as $q | $call[0].query_ids | index($q))
  | {query_id, user, trace_token, query_state}' trino-queries.jsonl
jq -c --arg id "$REQUEST_ID" 'select(.trace_token == $id) | {query_id, client_tags_json}' trino-queries.jsonl
```

L'instruction que Trino a gardée est celle que l'appel a envoyée quand son empreinte est le
`sql_sha256` de la ligne (les deux lignes affichent la même empreinte) :

```bash
QUERY_ID=$(jq -r '.query_ids[-1]' call.json)
jq -j --arg q "$QUERY_ID" 'select(.query_id == $q) | .query' trino-queries.jsonl | sha256sum | cut -d' ' -f1
jq -r '.sql_sha256' call.json
```

### 3. Ce que Ranger a décidé, avec le plugin propre à Trino

Le plugin Ranger propre à Trino (`access-control.name=ranger`) enregistre la requête elle-même,
sous son identifiant, et chaque décision sur les données avec l'instruction (`reqData`).
L'enregistrement de la requête :

```bash
QUERY_ID=$(jq -r '.query_ids[-1]' call.json)
jq -c --arg q "$QUERY_ID" 'select(.resType == "queryid" and .resource == $q)
  | {evtTime, reqUser, access, result, policy, policy_version}' ranger-audit.jsonl
```

Les décisions de l'appel sur les données : celles dont l'instruction a l'empreinte de la ligne.

```bash
SQL_SHA256=$(jq -r '.sql_sha256' call.json)
jq -c 'select(.reqData != null)' ranger-audit.jsonl | while IFS= read -r record; do
  digest=$(printf '%s' "$record" | jq -j '.reqData' | sha256sum | cut -d' ' -f1)
  if [ "$digest" = "$SQL_SHA256" ]; then
    printf '%s' "$record" | jq -c '{evtTime, reqUser, resource, resType, action, result, policy}'
  fi
done
```

Avec `TRINO_SQL_COMMENT=on`, `reqData` commence aussi par
`/* akko-mcp-trino request_id='<id>' tool='<tool>' */` : l'appel se lit dans l'enregistrement
lui-même.

### 4. Ce que Ranger a décidé, avec le plugin d'Apache Ranger 2.4

Le plugin d'Apache Ranger 2.4 (`plugin-trino`) ne garde ni l'instruction ni l'identifiant de la
requête : ses décisions se relient à un appel par l'utilisateur vu par Trino, l'heure de l'appel et
ses tables. `evtTime` est dans le fuseau de la JVM de Trino ; les commandes ci-dessous le lisent
en UTC.

```bash
TRINO_USER=$(jq -r '.trino_user' call.json)
END=$(jq -r '.ts | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601 + 1' call.json)
START=$(jq -r --argjson end "$END" '$end - 2 - (.duration_ms / 1000 | ceil)' call.json)
jq -c --arg user "$TRINO_USER" --argjson start "$START" --argjson end "$END" \
  --slurpfile call call.json '
  ($call[0].tables | map(gsub("\\."; "/"))) as $tables
  | select(.reqUser == $user)
  | (.evtTime | sub(" "; "T") | sub("\\.[0-9]+$"; "") + "Z" | fromdateiso8601) as $t
  | select($t >= $start and $t <= $end)
  | select(.resource as $r | any($tables[]; . as $p | $r | startswith($p)))
  | {evtTime, reqUser, resource, resType, action, result, policy}' ranger-audit.jsonl
```

Deux appels du même utilisateur sur les mêmes tables dans la même seconde ne s'y distinguent pas :
l'historique de Trino, par son trace token, dit quelles requêtes chacun a envoyées.

### Ce que la jointure ne dit pas

- **Les arguments d'un tool.** Jamais journalisés ; l'instruction que Trino a gardée, et son
  empreinte dans la ligne, tiennent lieu de ceux d'`execute_query` et d'`explain_query`.
- **Les tables lues.** `tables` liste les tables que nomme l'instruction, pas celles que lit une
  vue : l'event listener de Trino (`inputs`) les donne.
- **La personne, en mode `service`.** Trino et Ranger voient le compte du serveur pour chaque
  appelant : le `subject` de la ligne, et le `subject` de `client_info` dans l'historique de Trino,
  disent qui a appelé.
- **Ce que le client a déclaré.** `mcp_client` est ce que le client MCP a dit être, jamais vérifié ;
  `client_id` est vérifié.
- **La session, quand il n'y en a pas.** En HTTP streamable sans session
  (`MCP_STATELESS_HTTP=true`, le défaut), `mcp_session` est vide sur toutes les lignes, la ligne
  `refused` d'un appel de tool comprise, et `mcp_client` l'est pour un client de la révision
  2025-11-25, qui ne se déclare qu'à son initialisation : un tel refus se relie à son client par
  `request_id`, `rpc_id`, `trace_id` et `token_id`, jamais par la session.

## Envoyer la piste à un SIEM

Lire les lignes en JSON (`MCP_LOG_FORMAT=json`) et garder celles du logger `mcp.audit`. Deux
exemples le font, chacun testé sur des lignes écrites par le serveur :
[`examples/siem/vector.yaml`](../../examples/siem/vector.yaml) pour Vector, et
[`examples/siem/otel-collector.yaml`](../../examples/siem/otel-collector.yaml) pour
l'OpenTelemetry Collector (contrib).

### Les champs en ECS, OCSF et OpenTelemetry

L'exemple Vector écrit chaque ligne dans l'Elastic Common Schema (ECS 9.6) et en OCSF 1.10 : une
ligne `tool_call` ou `refused` est une API Activity (`class_uid` 6003 ; `activity_id` 2, Read,
pour un appel, puisque le serveur ne fait que lire ; 99, Other, pour un refus), une ligne
`server_start` ou `server_stop` une Application Lifecycle (6002 ; 3, Start, ou 4, Stop). L'exemple
OpenTelemetry Collector écrit chaque ligne comme un enregistrement de journal, son nom d'événement
`akko_mcp_trino.<event>`, sa trace celle de l'appel. Un champ vide est omis. Un champ qu'aucune
colonne ne nomme garde son nom et sa valeur, sous `akko_mcp_trino.` en ECS et sous `unmapped.` en
OCSF, et comme attribut en OpenTelemetry : rien d'une ligne n'est perdu.

| Ligne | ECS | OCSF | OpenTelemetry |
|---|---|---|---|
| `ts` | `@timestamp` | `time` (millisecondes), `metadata.original_time` | l'horodatage de l'enregistrement |
| `level` | `log.level` | `metadata.log_level` | la sévérité de l'enregistrement |
| `logger` | `log.logger` | `metadata.log_name` | `logger` |
| `event` | `event.action` ; `event.category` et `event.type` | `class_uid`, `activity_id`, `type_uid` | le nom d'événement de l'enregistrement |
| `request_id` | `http.request.id` | `api.request.uid` | `akko.mcp_trino.request_id` |
| `tool` | `akko_mcp_trino.tool` | `api.operation` | `gen_ai.tool.name` |
| `subject` | `user.name` | `actor.user.name` | `user.name` |
| `client_id` | `akko_mcp_trino.client_id` | `actor.app_uid` | `client_id` |
| `mcp_client` | `user_agent.original` | `actor.app_name` | `mcp_client` |
| `client_ip` | `client.ip` | `src_endpoint.ip` | `client.address` |
| `ok` | `event.outcome` | `status_id`, `status` | `ok` |
| `error` | `error.code` | `status_code`, `api.response.error` | `error.type` |
| `duration_ms` | `event.duration` (nanosecondes) | `duration` | `duration_ms` |
| `reason` | `event.reason` | `status_detail` | `error.type`, pour un refus |
| `status` | `http.response.status_code` | `status_code`, `api.response.code` | `http.response.status_code` |
| `protocol_version` | `akko_mcp_trino.protocol_version` | `api.version` | `mcp.protocol.version` |
| `rpc_id` | `akko_mcp_trino.rpc_id` | `unmapped.rpc_id` | `jsonrpc.request.id` |
| `mcp_session` | `akko_mcp_trino.mcp_session` | `actor.session.uid` | `mcp_session` |
| `trace_id` | `trace.id` | `trace.uid` | l'identifiant de trace de l'enregistrement |
| `tables` | `akko_mcp_trino.tables` | `resources` (`type` `table`) | `tables` |
| `seq` | `event.sequence` | `metadata.sequence` | `seq` |
| `instance` | `service.node.name` | `unmapped.instance` | `instance` |
| `version` | `service.version` | `metadata.product.version`, `app.version` | `version` |
| `server` | `service.name` | `metadata.product.name`, `api.service.name` | `server` |

### Vector

```bash
vector --config examples/siem/vector.yaml
vector test examples/siem/vector.yaml
```

Le fichier lit `/var/log/akko-mcp-trino/*.log` et écrit `/var/lib/siem/ecs.jsonl` et
`ocsf.jsonl` : changer ces chemins dans le fichier, puisque Vector ne lit pas les variables
d'environnement dans sa configuration par défaut. Remplacer ses sinks de fichier par le sink du
SIEM, et sa source de fichier par `kubernetes_logs` sur Kubernetes. `vector test` lance les tests de la
fin du fichier : un appel auquel Trino a répondu, un appel que Trino a refusé, une requête refusée
avant tout tool, un démarrage.

### OpenTelemetry Collector

```bash
AUDIT_LOGS='/var/log/akko-mcp-trino/*.log' SIEM_OUT=/var/lib/siem \
  otelcol-contrib --config examples/siem/otel-collector.yaml
```

`AUDIT_LOGS` (`/var/log/akko-mcp-trino/*.log`) et `SIEM_OUT` (`/var/lib/siem`) disent
ce qu'il lit et où il écrit `otel-logs.jsonl` (OTLP en JSON). Remplacer son exporter de fichier
par l'exporter du backend. Un enregistrement porte la trace de son appel : avec `MCP_OTEL=on`, un
backend qui garde les spans montre la ligne avec eux.

## DORA, article 12 du règlement délégué (UE) 2024/1774

L'article 12 du [règlement délégué (UE) 2024/1774 de la Commission](https://eur-lex.europa.eu/eli/reg_del/2024/1774/oj),
pris en application du règlement (UE) 2022/2554 (DORA), demande à une entité financière des
procédures de journalisation. Ce que le serveur apporte, et ce qui reste au déploiement :

| Point | Ce qu'il demande, en bref | Ce que le serveur apporte | Ce qui reste au déploiement |
|---|---|---|---|
| 12(2)(a) | les événements à journaliser, leur conservation, leur protection | les événements et leurs champs (cette page, [Exploitation](operations.md#audit-et-journaux)), le schéma | la durée de conservation, fixée d'après les objectifs métier et de sécurité, la raison de chaque journal et l'évaluation des risques liés aux TIC ; le stockage des lignes |
| 12(2)(b) | un niveau de détail qui sert la détection des activités anormales | une raison stable pour chaque refus, des métriques par tool, résultat et refus | les règles de détection du SIEM |
| 12(2)(c)(i) | le contrôle d'accès logique et physique, la gestion des identités | chaque appel et chaque refus, avec `subject`, `client_id`, `trino_user` | le journal du fournisseur d'identité ; l'accès physique, avec l'hébergement |
| 12(2)(c)(iii) | la gestion des changements | `server_start` (`version`, `build`, `config_sha256`), `mcp_trino_build_info` | le journal du déploiement (Helm, GitOps) |
| 12(2)(c)(iv) | les activités des systèmes de TIC | une ligne par appel, reliée aux requêtes de Trino et aux décisions de Ranger | l'event listener de Trino, gardé aussi longtemps |
| 12(2)(d) | la protection contre l'altération, la suppression et l'accès non autorisé | rien de secret dans une ligne ; le serveur ne stocke rien | un stockage non réinscriptible, le contrôle d'accès du SIEM |
| 12(2)(e) | la détection d'une panne de la journalisation | `seq` sans trou pour chaque `instance`, `server_stop.last_seq`, `mcp_trino_audit_lines_total` | une alerte sur un trou et sur le collecteur |
| 12(2)(f) | des horloges synchronisées sur une référence documentée | `ts` en UTC, en millisecondes | NTP sur les nœuds, documenté |

L'article 12 demande aussi de journaliser la gestion des capacités (12(2)(c)(ii)) et le trafic
réseau (12(2)(c)(v)). Ces journaux viennent de la plateforme et du réseau, pas de ce serveur.

La conformité relève du déploiement, pas d'un composant : le tableau dit où se trouve chaque
réponse.

## Conservation et intégrité

Le serveur écrit ses lignes sur stderr et ne garde rien. Leur durée de conservation et leur
protection (écriture unique, stockage haché ou signé, contrôle d'accès) relèvent de la plateforme,
selon la politique de l'organisation. Garder les lignes d'audit, l'historique de Trino et l'audit
de Ranger aussi longtemps les uns que les autres : une jointure a besoin des trois. Un trou dans
`seq` pour une `instance`, ou un `server_stop` dont le `last_seq` n'est pas celui de la dernière
ligne, est une ligne perdue.
