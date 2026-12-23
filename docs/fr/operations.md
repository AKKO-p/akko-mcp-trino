# Exploitation

[English](../en/operations.md) · **Français**

## Mise à l'échelle et groupes de ressources

La requête d'agrégats de [`profile_table`](tools.md#profile_table) porte l'étiquette client
`MCP_PROFILE_CLIENT_TAG` (`mcp-profile` par défaut). Les groupes de ressources de Trino peuvent
donc borner le nombre de ces requêtes en cours et la mémoire qu'elles prennent. Voici un exemple
pour le gestionnaire de groupes de ressources par fichier. Les chiffres sont un point de départ,
pas une mesure. Chaque sélecteur nomme un groupe feuille : les requêtes sans l'étiquette ont donc
besoin de leur propre groupe (ici `global.other`), sinon Trino les rejette :

```json
{
  "rootGroups": [
    {
      "name": "global",
      "softMemoryLimit": "80%",
      "hardConcurrencyLimit": 100,
      "maxQueued": 1000,
      "subGroups": [
        {"name": "profile", "softMemoryLimit": "10%", "hardConcurrencyLimit": 2, "maxQueued": 20},
        {"name": "other", "softMemoryLimit": "70%", "hardConcurrencyLimit": 98, "maxQueued": 980}
      ]
    }
  ],
  "selectors": [
    {"clientTags": ["mcp-profile"], "group": "global.profile"},
    {"group": "global.other"}
  ]
}
```

Le groupe de ressources borne Trino, et `MCP_PROFILE_MAX_CONCURRENT` (4) borne chaque réplica de ce
serveur. Un profil en file dans Trino tient quand même l'une des `MCP_MAX_CONCURRENT_CALLS`
places du réplica. Au-delà de ce nombre de profils simultanés, un appel rend donc aussitôt
`"kind": "busy"` et n'envoie aucune requête. Gardez-le au plus égal à `hardConcurrencyLimit` plus
`maxQueued` du groupe, divisé par le nombre de réplicas.

Chaque réplica exécute au plus `MCP_MAX_CONCURRENT_CALLS` appels de tools à la fois (32 par
défaut) ; au-delà, un appel est refusé `busy` aussitôt au lieu d'attendre dans une file du pod.
Mesuré sur un réplica d'un CPU, le serveur répond à environ 375 appels par seconde qui ne
touchent pas Trino et dépense environ 10 ms de CPU pour un appel qui le touche : le plafond est
atteint quand les appels attendent Trino, pas quand le serveur travaille. Dimensionnez-le
d'après Trino, pas d'après le pod :

- gardez `MCP_MAX_CONCURRENT_CALLS` fois le nombre de réplicas au plus égal à
  `hardConcurrencyLimit` plus `maxQueued` du groupe qui reçoit la `TRINO_SOURCE` du serveur, pour
  que la file soit dans Trino, visible et bornée, plutôt que dans les pods ;
- prenez au moins `appels simultanés en pointe / MCP_MAX_CONCURRENT_CALLS` réplicas, et
  surveillez `mcp_trino_tool_calls_in_flight` et `mcp_trino_request_refusals_total{reason="busy"}`.

Un même appelant exécute au plus `MCP_MAX_CONCURRENT_CALLS_PER_CALLER` appels à la fois sur un
réplica (4 par défaut, `limits.maxConcurrentCallsPerCaller` dans la chart) : un agent qui lance de
longues requêtes côte à côte ne fait pas refuser `busy` tous les autres. Gardez-le au quart de
`MCP_MAX_CONCURRENT_CALLS` ou moins. Au-delà, seul cet appelant est refusé, avec
`"kind": "busy"` et `retry_after_seconds` ; l'audit et la métrique donnent la raison
`caller_busy`. Chaque réplica compte les appels qu'il exécute : avec N réplicas, un appelant peut
en exécuter N fois plus. Les appels sans appelant vérifié comptent pour un seul appelant
(`TRINO_USER` en mode `service`) : si tous les utilisateurs joignent le serveur sous un même
compte technique, ou si la porte est désactivée, ce compte est un seul appelant, et le réglage doit
valoir `0` ou être dimensionné pour tous.

Un appel garde sa place jusqu'à la fin de son fil, même quand il a déjà répondu son erreur
`time_budget` : sur un Trino qui ne répond jamais, les places se remplissent et les nouveaux
appels sont refusés `busy` au lieu d'empiler des fils. Le budget compte dès l'arrivée de
l'appel, et une requête n'attend pas Trino plus longtemps que son budget
(`TRINO_REQUEST_TIMEOUT_SECONDS`) : les places se libèrent dans le budget.

Chaque appel de `search_columns` lance jusqu'à `MCP_SEARCH_CONCURRENCY` requêtes de métadonnées à
la fois dans Trino. Bornez-les par un groupe de ressources sur le `TRINO_SOURCE` du serveur, comme
pour l'étiquette client de `profile_table`, ou posez `MCP_SEARCH_CONCURRENCY=1` pour lire un
catalog à la fois. Le cœur étiquette chaque requête avec son tool (`TRINO_CLIENT_TAGS`, voir
[Ce que reçoit Trino](#ce-que-reçoit-trino)), pour qu'un groupe de ressources cible les requêtes
que les agents écrivent eux-mêmes.

## Refus

Chaque refus porte `X-Reason` et l'identifiant de requête, jamais le token. Le cœur refuse avec un
`401 unauthenticated` une requête sans token valide (absent, falsifié, expiré, ou émis pour une
autre audience, celle de Trino comprise), et dit dans le corps ce qu'il faut envoyer :

```json
{"error": "unauthenticated", "message": "this server requires a bearer token issued for it by the identity provider: send Authorization: Bearer <access token>"}
```

Quand `MCP_RESOURCE_URL` est posé, le serveur publie ses métadonnées de ressource protégée à
`/.well-known/oauth-protected-resource`, et sous le chemin de l'URL, comme
`/.well-known/oauth-protected-resource/mcp`. Ces métadonnées nomment la ressource et
`MCP_OIDC_ISSUER` comme serveur d'autorisation, et le `401` porte
`WWW-Authenticate: Bearer resource_metadata="…"`, comme le demande la spécification d'autorisation
de MCP. Les gardes d'une extension ajoutent leurs propres raisons, et ses documents et ses
challenges passent avant ceux du cœur.

## Avertissements

Une configuration qui laisse quelque chose ouvert est signalée à trois endroits : une ligne
`WARNING` au démarrage, `--check`, et les `instructions` de l'initialisation MCP, envoyées à chaque
MCP host. Le cœur avertit dans ces cas, avec ce texte :

| Condition | Avertissement |
|---|---|
| `TRINO_IDENTITY_MODE=service` | `TRINO_IDENTITY_MODE=service: every query runs as the Trino user '<TRINO_USER>', whoever calls; Trino cannot tell callers apart` |
| `MCP_AUTH_ENABLED=false` | `MCP_AUTH_ENABLED=false: no caller is verified; anyone who reaches this server queries Trino` |
| `MCP_AUTH_REQUIRED=false`, avec l'authentification active | `MCP_AUTH_REQUIRED=false: a request without a valid token is served too` |
| `TRINO_VERIFY=false` (ou `0`, `no`) en https | `TRINO_VERIFY=false: Trino's certificate is not verified, so the server cannot know whom it sends its credentials to; set TRINO_VERIFY=true, or the path of a CA bundle` |
| `MCP_JWKS_URL` hors https, avec la vérification des tokens active | `MCP_JWKS_URL=<url>: the keys that verify tokens are read over plain http, so anyone on the path could substitute them and mint accepted tokens; set an https MCP_JWKS_URL` |
| `TRINO_TOKEN_EXCHANGE_VERIFY=false` (ou `0`, `no`) en mode `jwt` | `TRINO_TOKEN_EXCHANGE_VERIFY=false: the token endpoint's certificate is not verified, so the server cannot know whom it sends its client secret and the callers' tokens to; set TRINO_TOKEN_EXCHANGE_VERIFY=true, or the path of a CA bundle` |
| aucun tool de `discovery` exposé | `MCP_TOOLSETS leaves out every discovery tool: the agent writes its queries without listing or describing the tables it may read; add discovery` |
| `MCP_SEARCH_RESERVE_SECONDS=0` avec un budget d'appel | `MCP_SEARCH_RESERVE_SECONDS=0: a search of search_columns may run to the end of the call's budget, and the call then answers its time_budget error with nothing it found` |
| `MCP_CALL_TIMEOUT_SECONDS=0` | `MCP_CALL_TIMEOUT_SECONDS=0: a tool call has no time budget, so search_columns refuses to search every catalog and searches a named catalog only` |
| `MCP_EXTRA_READ_COMMANDS` nomme des commandes | l'avertissement nomme les commandes qu'il ouvre ; [Sécurité](security.md#les-instructions-quun-agent-peut-envoyer) dit ce qu'elles sont |
| `MCP_DESCRIBE_MAX_COLUMNS` au-dessus de `MCP_PROFILE_DESCRIBE_ROWS` | `MCP_DESCRIBE_MAX_COLUMNS=<n> is above MCP_PROFILE_DESCRIBE_ROWS=<n>: describe_table shows columns profile_table cannot name` |
| `full` dans `MCP_PROFILE_MODES` sans aucun budget de temps | `MCP_PROFILE_MODES allows full while MCP_PROFILE_TIMEOUT_SECONDS, TRINO_QUERY_TIMEOUT_SECONDS and MCP_CALL_TIMEOUT_SECONDS are 0: a full profile reads every row it may read with no time limit` |
| un fournisseur de contexte sans `MCP_CONTEXT_CANARY` | `MCP_CONTEXT_CANARY is not set: nothing checks that Trino filters its listings, and context follows what Trino lists` |
| un fournisseur de contexte en mode `service` | `context visibility is the service account's` |

## Audit et journaux

Le serveur écrit deux sortes de lignes sur stderr : l'audit, dans le logger `mcp.audit`, et le
journal technique de ses autres loggers. En stdio, stderr est ce que garde l'hôte ; dans un pod,
c'est ce que lit le collecteur du cluster. Le serveur n'envoie lui-même aucune ligne nulle part :
les acheminer, les conserver et les protéger revient à la plateforme (voir
[Envoyer les lignes à un SIEM](#envoyer-les-lignes-à-un-siem)).

### Format des journaux

`MCP_LOG_FORMAT` choisit le format de chaque ligne.

- `text`, le défaut en 0.8, garde les lignes des versions précédentes : `NIVEAU:logger:message`.
  La ligne d'audit est le message de `mcp.audit` ; elle sort donc sous la forme
  `INFO:mcp.audit:{...}`.
- `json` écrit chaque ligne comme un objet JSON, sans rien devant : `ts` (UTC, ISO 8601 à la
  milliseconde), `level`, `logger`, puis `msg` pour une ligne technique, ou les champs de l'audit
  au premier niveau. Les lignes d'uvicorn prennent le même format. Une exception qui accompagne
  une ligne technique est dans `exc`, sur la même ligne.

Chaque ligne d'audit porte son propre `ts` dans les deux formats : une ligne gardée sans son
collecteur dit encore quand elle a été écrite. Une version mineure ultérieure pourra faire de
`json` le défaut en HTTP ; [MIGRATING.md](../../MIGRATING.md) le dira d'abord.

### Niveaux de journal

`MCP_LOG_LEVEL` (`INFO`) règle le niveau des lignes techniques : `DEBUG`, `INFO`, `WARNING` ou
`ERROR`. L'audit n'en dépend pas : `mcp.audit` a son propre gestionnaire, au niveau `INFO`, et ne
passe pas par le logger racine ; `WARNING` ou `ERROR` ne coupe donc jamais une ligne d'audit, et
une ligne est écrite une fois quel que soit le niveau. Une ligne que le serveur échoue à écrire
sur stderr est comptée dans `mcp_trino_audit_write_failures_total` et retentée (voir
[Quand la sortie des journaux casse](#quand-la-sortie-des-journaux-casse)) ; avec `seq`, un stockage voit
à la fois les lignes perdues en route et celles jamais écrites.

Aucun niveau n'écrit d'instruction, de token ni de valeur lue : les lignes du serveur n'en
portent jamais, et les bibliothèques qui écrivent les URL ou le corps des requêtes (`httpx`,
`httpcore`, `httpx2`, `httpcore2`, `urllib3`, `trino`, `sse_starlette`) ne descendent jamais sous `WARNING`. Les loggers du SDK MCP
suivent `MCP_SDK_LOG_LEVEL` (`WARNING`) : en `INFO`, ils écrivent chaque identifiant de session
MCP, en `DEBUG` chaque requête, instructions comprises. Ne le montez que pour un diagnostic ;
`--check` dit ce qu'il écrit alors.

### Un appel de tool

Chaque appel de tool, ceux des plugins compris, écrit une ligne. En voici une, en `json`,
en mode `jwt`, venue d'un client de la révision 2025-11-25 sans session (le défaut), dont le SDK
a mis le `traceparent` de son span dans le `_meta` de l'appel, mise sur plusieurs lignes pour la
lecture (le serveur l'écrit sur une seule). Les champs jusqu'à `query_ids` sont ceux de 0.9.0, dans le même ordre ; les autres sont
arrivés avec 0.10.0 (version 2 de la ligne) :

```json
{
  "ts": "2026-11-28T16:15:17.269Z",
  "level": "INFO",
  "logger": "mcp.audit",
  "event": "tool_call",
  "request_id": "7f3a2c19e0b84d6a9c1e5b2f8d4a6c03",
  "tool": "execute_query",
  "subject": "alice",
  "client_id": "reporting-agent",
  "mcp_client": "",
  "client_ip": "198.51.100.7",
  "identity_mode": "jwt",
  "trino_user": "alice",
  "ok": true,
  "error": "",
  "duration_ms": 136,
  "query_ids": ["20261128_161517_00302_qyb4k"],
  "protocol_version": "2025-11-25",
  "rpc_id": "2",
  "mcp_session": "",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "parent_span_id": "00f067aa0ba902b7",
  "trace_origin": "client",
  "token_id": "jti-0001",
  "sql_sha256": "f0359bcef53a8cf104088dca1e2a2ff02ef3c9a2cbd35210117e0e02dce5b93c",
  "tables": ["tpch.tiny.nation"],
  "rows": 25,
  "truncated": false,
  "metadata_served": [],
  "audit_version": 2,
  "instance": "3c9e1f7a2b64",
  "seq": 6,
  "transport": "streamable-http",
  "server": "akko-mcp-trino"
}
```

| Champ | Sens |
|---|---|
| `ts`, `event` | quand la ligne a été écrite (la fin de l'appel), et `tool_call` |
| `request_id` | le `X-Request-Id` envoyé par une passerelle de `MCP_TRUSTED_PROXIES` placée devant le serveur, quand c'est un identifiant simple (lettres, chiffres, `.`, `_`, `:`, `-`, 128 caractères au plus), ou celui que le serveur a créé (l'en-tête d'un client n'est jamais lu : l'identifiant part vers Trino avec les requêtes de l'appel) ; chaque réponse de l'endpoint MCP le renvoie. Un appel en stdio reçoit le sien |
| `tool` | le tool appelé |
| `subject` | l'appelant vérifié, d'après `MCP_JWT_USER_CLAIM` ; vide quand aucun token n'a été vérifié (`MCP_AUTH_ENABLED=false`, stdio sans `MCP_USER_TOKEN`) |
| `client_id` | l'application à qui le token a été délivré, le premier claim de `MCP_JWT_CLIENT_CLAIMS` que porte le token (`azp`, puis `client_id`) ; vérifié avec le token, vide sans token |
| `mcp_client` | `nom/version` du client MCP tel qu'il s'est déclaré à l'initialisation (`clientInfo`), coupés à 64 et 32 caractères, en ASCII imprimable seulement. Déclaré, jamais vérifié : n'importe quel client peut écrire n'importe quel nom. Pour savoir quelle application détient le token, lisez `client_id`. Vide pour un client de la révision 2025-11-25 servi sans session (`MCP_STATELESS_HTTP=true`, le défaut) : il se déclare dans l'initialisation, une requête à part, et aucune requête suivante ne le porte ; un client de la révision 2026-07-28 se déclare dans chaque requête |
| `client_ip` | l'adresse du client : celle du pair, ou derrière `MCP_TRUSTED_PROXIES`, celle que donne leur `X-Forwarded-For` (voir [L'adresse du client](#ladresse-du-client)) ; vide en stdio |
| `identity_mode` | `TRINO_IDENTITY_MODE` : comment le serveur joint Trino |
| `trino_user` | l'utilisateur que Trino a vu pour les requêtes de l'appel : `TRINO_USER` en `service`, l'appelant en `jwt` et `impersonation`, l'utilisateur que Trino a nommé en `oauth2` ; vide quand l'appel n'a lancé aucune requête |
| `ok`, `error` | le résultat ; `error` est un code, jamais un message, parce qu'un message de Trino peut citer une valeur lue dans une ligne (`Cannot cast '<value>' to INT`) : le type et le nom de l'erreur de Trino pour une erreur Trino (`USER_ERROR:INVALID_CAST_ARGUMENT`), la classe de toute autre exception (`TimeoutError`, `CallTimeout` au-delà du budget de l'appel), le code qu'un tool donne à son propre refus (`read_only`, `invalid_argument`, `sql_too_long`, `sql_too_nested`, `parse_deadline`, `parse_no_worker`, `parse_busy`, `parse_failed`, `result_columns_too_long`) ou un plugin avec `note(error=...)`, sinon `tool_error`. L'agent, lui, lit le message entier |
| `duration_ms` | la durée de l'appel |
| `query_ids` | les identifiants que Trino a donnés aux requêtes de l'appel, dans l'ordre, celui d'une requête en échec compris : la clé de l'historique de Trino (`system.runtime.queries`, `/v1/query`, les event listeners). Jusqu'à `MCP_AUDIT_MAX_NAMES` ; au-delà, `query_ids_cut` dit combien il y en avait de plus |
| `protocol_version` | la révision MCP de la requête, telle que le client l'a déclarée (`2025-11-25`, `2026-07-28`), 16 caractères au plus |
| `rpc_id` | l'identifiant JSON-RPC de la requête `tools/call`, tel que le client l'a envoyé, en ASCII imprimable, 64 caractères au plus : la clé de l'appel dans le journal du client, s'il en tient un. Déclaré, jamais vérifié |
| `mcp_session` | les 16 premiers chiffres hexadécimaux du SHA-256 de l'identifiant de session MCP (`Mcp-Session-Id`, ou le `session_id` d'un message SSE), jamais l'identifiant lui-même, qui rattache une requête à une session ; vide en stdio et en streamable HTTP sans session (`MCP_STATELESS_HTTP=true`, la révision 2026-07-28) |
| `trace_id`, `parent_span_id`, `trace_origin` | la trace W3C à laquelle appartient l'appel, quand la requête portait un contexte valide : l'identifiant de trace (32 chiffres hexadécimaux), celui du span de l'appelant (16), et leur origine : `client` (le `traceparent` du `_meta` de la requête, tel que MCP le définit), `edge` (l'en-tête `traceparent` posé par un proxy de confiance, lu seulement quand le pair est dans `MCP_TRUSTED_PROXIES`), ou vide. Déclarés, jamais vérifiés, comme `mcp_client` : un client peut reprendre l'identifiant d'une autre trace, ce qui brouille une recherche et n'ouvre aucun accès. Sans contexte valide, les trois sont vides : le serveur n'en invente aucun, `request_id` reste la clé. `tracestate` et `baggage` ne sont jamais lus ni écrits. Un `traceparent` invalide (une autre version que `00`, des majuscules, un identifiant nul) est ignoré et compté dans `mcp_trino_trace_context_invalid_total` |
| `token_id` | le `jti` du token, jamais le token ; vide sans token vérifié |
| `sql_sha256` | le SHA-256 de l'instruction envoyée à Trino pour l'appelant. Un tool qui en envoie plusieurs garde la dernière qu'il a notée, celle qui a répondu à l'agent (l'agrégat de `profile_table`, l'échantillon de `describe_table`). Trino garde le texte, et un moteur de policies qui l'enregistre aussi : la même empreinte les joint |
| `tables` | les tables nommées dans l'instruction, telle que le serveur l'a analysée, sans résolution des vues : une vue est nommée, pas les tables qu'elle lit. Pour les tables que Trino a vraiment lues, colonnes comprises, lisez l'event listener de Trino (`inputs_json`). `tables_cut`, juste après la liste, quand elle a été coupée |
| `rows`, `truncated`, `truncated_reason` | les lignes ou éléments rendus ; si la réponse a été coupée, et pourquoi (`rows` ou `bytes`, seulement quand elle l'a été) |
| `metadata_served` | les tables dont un fournisseur de catalogue a servi la description à l'appelant ; `metadata_served_cut` quand la liste a été coupée |
| `audit_version` | `2` depuis 0.10.0 (0.9.0 écrivait la version 1 sans le dire) |
| `instance`, `seq` | 12 chiffres hexadécimaux tirés au démarrage du processus, et le rang de la ligne dans ce processus, à partir de 1, toutes lignes d'audit comptées, refus compris. Un trou dans `seq` au sein d'une même `instance` est une ligne perdue entre le serveur et le stockage |
| `transport` | `stdio`, `streamable-http` ou `sse` |
| `server` | `akko-mcp-trino`, sur chaque ligne depuis 0.11.0 : un stockage qui garde les pistes de plusieurs serveurs MCP du même format d'audit (akko-mcp-atlas écrit son propre nom) les distingue par lui |
| `line_cut` | seulement sur une ligne coupée à sa borne, voir plus bas |

La ligne n'a aucun champ qui pourrait contenir le bearer, le texte SQL, les arguments du tool ou une
valeur lue. Chaque liste garde `MCP_AUDIT_MAX_NAMES` noms (200 par défaut) et compte les autres, une
fois chacun, à coût constant : une recherche sur mille catalogs n'écrit jamais une ligne sans
limite. Une ligne sérialisée ne dépasse jamais 15 000 octets, sous les 16 Kio au-delà desquels les
runtimes de conteneurs coupent une ligne : au-delà, les noms de `metadata_served`, puis de `tables`,
puis de `query_ids` sont retirés depuis la fin et comptés dans leur champ `_cut`, et `line_cut` vaut
`true` ; une valeur n'est jamais coupée en deux. Un champ qu'ajoute une extension ne prend jamais la
place d'un champ du cœur : il est retiré et compté dans `extra_dropped`.
[`docs/audit-schema-v2.json`](../audit-schema-v2.json) est le schéma JSON d'une ligne, vérifié par les
tests sur les lignes que le serveur écrit.

### Une requête refusée

Chaque requête refusée avant qu'un tool ne tourne écrit une ligne, avec `"event":"refused"`, et
compte dans `mcp_trino_request_refusals_total{reason}` : à la porte, et pour un appel de tool que
les limites du serveur refusent (`busy`, `rate_limited`, voir
[Configuration](configuration.md#appels-simultanés-et-limites-de-débit)). Une ligne d'exemple, une
requête sans token, la cinquième ligne de son processus :

```json
{"ts":"2026-11-28T16:15:18.547Z","level":"INFO","logger":"mcp.audit","event":"refused","request_id":"b81e4d07a2c94f5e8d3a1c6b9e0f2a47","reason":"missing_token","status":401,"client_ip":"198.51.100.7","subject":"","client_id":"","audit_version":2,"instance":"5a0d8c2e91f3","seq":5,"transport":"streamable-http","server":"akko-mcp-trino"}
```

| Champ | Sens |
|---|---|
| `ts`, `event` | quand, et `refused` |
| `request_id` | comme pour un appel ; le client l'a reçu dans `X-Request-Id` |
| `reason` | pourquoi, un code stable du tableau ci-dessous |
| `status` | le statut HTTP de la réponse ; `0` en stdio, et pour un appel de tool refusé par les limites du serveur, auquel il est répondu dans MCP |
| `tool` | seulement pour un appel de tool refusé avant que son tool s'exécute : le tool demandé, tel que le client l'a nommé (imprimable, 64 caractères au plus, pour un tool que le serveur n'expose pas) |
| `mcp_client`, `identity_mode`, `protocol_version`, `rpc_id`, `mcp_session`, `trace_id`, `parent_span_id`, `trace_origin`, `token_id` | seulement pour un appel de tool refusé avant que son tool s'exécute, après `tool`, et alors toujours : comme pour un appel, pour que le refus rejoigne le journal du client, sa trace et son token. Le schéma les exige sur une ligne `refused` qui nomme un `tool`. En HTTP streamable sans session (`MCP_STATELESS_HTTP=true`, le défaut), `mcp_session` est vide sur ces lignes aussi, et `mcp_client` l'est pour un client de la révision 2025-11-25, qui ne se déclare qu'à son initialisation : un tel refus se relie à son client par `request_id`, `rpc_id`, `trace_id` et `token_id`, jamais par la session |
| `client_ip` | comme pour un appel |
| `repeated`, `since`, `client_ips`, `client_ips_cut` | seulement sur la ligne qui compte les refus non écrits un à un (ci-dessous) |
| `audit_version`, `instance`, `seq`, `transport`, `server` | comme pour un appel : un refus prend son numéro dans la même suite |
| `subject`, `client_id` | ceux d'un token vérifié (un refus après le token, par une extension ou par le transport) ; vides sinon. Un token que le serveur n'a pas pu vérifier ne nomme personne, et aucun de ses claims n'est écrit |

| Raison | Statut | Quand |
|---|---|---|
| `missing_token` | 401 | aucun bearer, avec `MCP_AUTH_REQUIRED=true` |
| `invalid_token` | 401 | un bearer qui ne se lit pas comme un JWT, ou tout autre échec de la vérification |
| `bad_signature` | 401 | signé pour une clé du JWKS, mais la signature ne correspond pas |
| `unknown_key` | 401 | le JWKS a été lu, et aucune de ses clés ne correspond au `kid` du token (ou le token n'en nomme aucun) |
| `jwks_unreachable` | 401 | la dernière lecture du JWKS a échoué (sans réponse complète dans `MCP_JWKS_TIMEOUT_SECONDS`, par exemple), et le serveur ne détient aucune clé pour le `kid` du token |
| `wrong_algorithm` | 401 | un algorithme hors de `MCP_JWT_ALGORITHMS`, ou autre que celui que déclare sa clé |
| `wrong_audience` | 401 | aucune audience que ce serveur accepte, ou l'audience des tokens de Trino (`TRINO_TOKEN_EXCHANGE_AUDIENCE`) |
| `wrong_issuer` | 401 | un autre issuer que `MCP_OIDC_ISSUER` |
| `token_expired`, `token_not_yet_valid` | 401 | après `exp`, ou avant `nbf` ou `iat`, au-delà de `MCP_JWT_LEEWAY_SECONDS` |
| `missing_claim` | 401 | pas d'`exp`, d'`iss` ou d'`aud` |
| `no_user_claim` | 401 | pas de `MCP_JWT_USER_CLAIM` utilisable |
| la raison d'une extension | la sienne | `client_not_allowed`, `insufficient_scope` avec [`token-policy`](modules.md#token-policy) ; une raison qui n'est pas un mot court en minuscules est écrite et comptée comme `extension_refused` |
| `host_not_allowed` | 421 | un `Host` hors de `MCP_ALLOWED_HOSTS` |
| `origin_not_allowed` | 403 | la requête d'une page web : un en-tête `Origin` hors de `MCP_ALLOWED_ORIGINS` |
| `payload_too_large` | 413 | un corps plus gros que tout appel que ce serveur accepte (voir [Sécurité](security.md#les-requêtes-qui-ne-finissent-pas)) |
| `request_body_timeout` | 408 | un corps qui n'est pas arrivé en entier en `MCP_REQUEST_BODY_SECONDS` |
| `transport_refused` | tout autre | tout autre statut par lequel le transport refuse |
| `request_header_timeout` | aucun | une connexion fermée après `MCP_REQUEST_HEADER_SECONDS` sans requête complète, sur l'un ou l'autre port : seulement comptée, car aucune requête n'a été faite, elle n'écrit pas de ligne d'audit |
| `session_invalid` | 404 | une session MCP que le serveur ne connaît pas (celle d'un autre réplica, ou expirée), ou qu'un autre appelant a ouverte ; seulement avec `MCP_STATELESS_HTTP=false` ou `sse` |
| `not_found` | 404 | un chemin que le serveur ne sert pas |
| `bad_request`, `method_not_allowed`, `not_acceptable`, `unsupported_media_type`, `conflict` | 400, 405, 406, 415, 409 | ce que refuse le transport MCP : un corps illisible, une méthode, un `Accept` ou un `Content-Type` qu'il ne sert pas. Sans session (`MCP_STATELESS_HTTP=true`), un client d'une révision 2025 qui demande un flux par `GET` reçoit 405 et continue : `method_not_allowed` n'est alors pas le signe d'un défaut |
| `busy` | 0 | un appel de tool au-delà de `MCP_MAX_CONCURRENT_CALLS` ; l'agent reçoit une erreur de tool de `kind` `busy` |
| `caller_busy` | 0 | un appel de tool au-delà de `MCP_MAX_CONCURRENT_CALLS_PER_CALLER`, alors que le serveur a de la place pour d'autres appelants ; l'agent reçoit une erreur de tool de `kind` `busy` |
| `audit_unavailable` | 0 | un appel de tool alors que l'audit ne peut pas être écrit, avec `MCP_AUDIT_REQUIRED=true` |
| `rate_limited` | 0 | un appel de tool au-delà du débit de l'appelant ou de l'application (`MCP_RATE_LIMIT_*`) ; l'agent reçoit une erreur de tool de `kind` `rate_limited` avec `retry_after_seconds` |
| `unknown_tool` | 0 | un appel d'un tool que le serveur n'expose pas ; le SDK MCP y répond, et aucun tool ne s'exécute |
| `invalid_arguments` | 0 | un appel de tool dont la signature du tool refuse les arguments (un argument manquant, inconnu ou mal typé), ou un appel que le SDK refuse avant tout tool ; le SDK MCP y répond |
| `cancelled` | 0 | un appel de tool que son client a annulé avant que son tool s'exécute ; un appel annulé une fois son tool lancé a sa propre ligne, `error` `cancelled`, et aucune autre |

Une même raison et un même appelant vérifié écrivent au plus `MCP_AUDIT_REFUSALS_PER_MINUTE` (600)
lignes par minute ; les requêtes sans appelant vérifié comptent ensemble. Les autres refus de la
minute sont comptés dans une seule ligne `refused`, écrite à la fin de la minute ou à l'arrêt :
`repeated` dit combien, `since` depuis quand, `client_ips` les 20 premières adresses d'où ils
viennent et `client_ips_cut` combien d'autres requêtes venaient d'ailleurs ; `request_id`,
`client_ip` et `tool` y sont vides ou absents. `seq` n'a pas de trou : un refus compté ne prend
pas de numéro. La métrique les compte tous.

Les refus du middleware portent aussi `X-Reason` pour le client (`unauthenticated` pour ceux du
cœur, la raison de l'extension sinon) ; la `reason` de l'audit est plus fine. Un tool qui refuse
une instruction (`read_only`) ou que Trino refuse (`USER_ERROR:PERMISSION_DENIED`) est un appel de
tool avec `"ok":false`, pas un refus. En stdio, un `MCP_USER_TOKEN` absent ou invalide et le refus
d'une extension à l'admission sont écrits avec `status` 0 avant que le serveur ne s'arrête ; en
mode `oauth2`, une admission refusée sur un appel est écrite aussi. Les requêtes au port de santé
(`/health`, `/ready`, `/metrics`) ne sont pas auditées.

### Le démarrage et l'arrêt du serveur

Chaque processus ouvre son audit par une ligne `server_start`, `seq` 0, au moment de servir, et
le ferme par une ligne `server_stop`. Entre les deux viennent ses appels et ses refus, numérotés à
partir de 1. Un auditeur y lit quelle version et quels réglages ont servi un appel (même
`instance`), et un stockage distingue une ligne perdue de la fin d'un processus : `last_seq` est
le `seq` de la ligne qui précède l'arrêt. Des lignes d'exemple, un serveur jwt qui a
répondu à quatre appels et refusé une requête, arrêté par SIGTERM :

```json
{"ts":"2026-11-28T16:10:02.114Z","level":"INFO","logger":"mcp.audit","event":"server_start","version":"0.10.0","build":"5e2a9c41d07b3f86a1c4e9d2b70f5a3c8e61d94b","python":"3.12.16","mcp_sdk":"2.3.0","trino_client":"0.340.0","identity_mode":"jwt","auth_required":true,"audit_required":false,"trusted_proxies":0,"extensions":[],"tools":["search_columns","list_catalogs","list_schemas","list_tables","describe_schema","describe_table","profile_table","explain_query","execute_query"],"limits":{"max_rows":100,"query_timeout_s":60.0,"call_timeout_s":120.0,"max_concurrent_calls":32,"rate_limit_caller":600,"rate_limit_client":0,"max_concurrent_calls_per_caller":0},"trino":{"address":"trino:8443","catalog":"tpch","source":"trino-mcp","tls_verify":"ca","user":""},"otel":"off","config_sha256":"4d1f0b9a7c2e3856d0a4f1b7e9c25a3d6b8f0e1c4a7d9b2e5f3c6a0d8b1e4f72","audit_version":2,"instance":"e27b4c90d15a","seq":0,"transport":"streamable-http","server":"akko-mcp-trino"}
{"ts":"2026-11-28T16:20:41.903Z","level":"INFO","logger":"mcp.audit","event":"server_stop","reason":"signal","uptime_s":639.789,"calls":4,"last_seq":5,"audit_version":2,"instance":"e27b4c90d15a","seq":6,"transport":"streamable-http","server":"akko-mcp-trino"}
```

Redémarré avec `TRINO_MAX_ROWS=7`, le processus suivant écrit `instance` `6f18a3d2c7e0`,
`limits.max_rows` 7 et un autre `config_sha256` (`a93e51c07d2b84f6...`).

| Champ | Sens |
|---|---|
| `version`, `build` | la version du paquet, et le commit dont l'image est construite ; `build` est vide hors d'une image, ou quand la construction n'a pas passé `BUILD_COMMIT` |
| `python`, `mcp_sdk`, `trino_client` | les versions de Python, du SDK MCP et du client Trino |
| `identity_mode`, `auth_required`, `audit_required`, `trusted_proxies` | le mode d'identité, si un token est exigé, si l'audit l'est (`MCP_AUDIT_REQUIRED`, depuis 0.10.1), combien de réseaux liste `MCP_TRUSTED_PROXIES` |
| `extensions`, `tools` | les extensions chargées, les tools exposés (ceux d'un plugin compris) |
| `limits` | `max_rows`, `query_timeout_s`, `call_timeout_s`, `max_concurrent_calls`, les deux débits par minute, `max_concurrent_calls_per_caller` (depuis 0.11.0) |
| `trino` | `address`, `catalog`, `source`, `tls_verify` : `system`, `ca` (un bundle que nomme la configuration, jamais son chemin) ou `off`, et `user` (depuis 0.11.0) : `TRINO_USER`, le compte avec lequel le serveur s'authentifie auprès de Trino en modes `service` et `impersonation`, vide en mode `jwt`, où Trino authentifie le token de chaque appelant |
| `otel` | `off` ou `on` : le serveur envoie ou non ses propres spans OpenTelemetry (`MCP_OTEL`, voir [OpenTelemetry](#opentelemetry)) |
| `config_sha256` | le SHA-256 d'une forme canonique de tous les réglages du cœur, triés par nom, où chaque secret (`MCP_USER_TOKEN`, `TRINO_PASSWORD`, le secret client de l'échange de token, `MCP_CONTEXT_CANARY`) vaut seulement `set` ou `unset` : changer un secret le laisse, changer une limite le change. Les réglages qu'une extension ou un fournisseur de contexte lit lui-même n'y sont pas |
| `reason` | pourquoi le serveur s'est arrêté : `signal` (SIGTERM, Ctrl+C), `stdin_closed` (l'hôte a fermé stdio), `error` (un démarrage qui a échoué, un port occupé par exemple, ou une exception) |
| `uptime_s`, `calls`, `last_seq` | secondes depuis le démarrage, appels de tool répondus, `seq` de la ligne qui précède l'arrêt |

Un processus tué net (SIGKILL, mémoire épuisée) n'écrit pas de `server_stop` : un `server_start`
sans `server_stop` est un processus qui ne s'est pas arrêté de lui-même. Le condensé de l'image
n'est pas connu dans le conteneur ; lisez-le sur la plateforme
(`status.containerStatuses[].imageID` sur Kubernetes). Une image construite depuis les Dockerfiles
de ce dépôt ne dit son commit que si la construction le passe :
`--build-arg BUILD_COMMIT=$(git rev-parse HEAD)` ; les images publiées le font.

### L'adresse du client

Sans `MCP_TRUSTED_PROXIES`, `client_ip` est l'adresse du pair de la connexion TCP, quoi que dise
`X-Forwarded-For` : un en-tête écrit par un client n'est jamais pris pour une adresse. Derrière un
ingress, un routeur ou une passerelle, posez `MCP_TRUSTED_PROXIES` à leurs adresses, en CIDR
(chart : `server.trustedProxies`). Le serveur lit alors `X-Forwarded-For` depuis la droite, saute
les proxys de confiance et garde la première adresse qui n'en est pas un ; une entrée illisible
arrête la lecture au dernier proxy de confiance. La même règle vaut pour `X-Request-Id` et
`traceparent` : lus d'un proxy de confiance seulement, jamais d'un client, qui pourrait sinon
choisir l'identifiant avec lequel un appel part vers Trino.

### Rejoindre l'historique de Trino

| Mode | Jointure |
|---|---|
| tous les modes | `query_ids` de la ligne = `query_id` dans l'historique de Trino ; `trino_user` = le `user` de Trino ; `source` = `MCP_SERVER_NAME` ou `TRINO_SOURCE` |
| tous les modes, depuis 0.10.0 | le `request_id` de la ligne = le trace token de Trino, et il est dans sa client info et ses `clientTags` (voir [Ce que reçoit Trino](#ce-que-reçoit-trino)) |
| tous les modes, depuis 0.10.0 | `sql_sha256` = le SHA-256 du texte que garde Trino |

Ce que Trino a gardé de l'appel ci-dessus, et d'un second appel de la même requête que Trino a
refusé (`/v1/query`) :

```text
20261128_161517_00302_qyb4k user=alice source=trino-mcp traceToken=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03 clientTags=['request_id=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03', 'tool=execute_query'] FINISHED
20261128_161518_00303_qyb4k user=alice source=trino-mcp traceToken=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03 clientTags=['request_id=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03', 'tool=execute_query'] FAILED PERMISSION_DENIED
```

En mode `service`, Trino voit `TRINO_USER` pour tous les appelants : le `subject` et le
`client_id` de la ligne sont la seule trace de qui a appelé. Gardez les lignes d'audit aussi
longtemps que l'historique de Trino.

### Ce que reçoit Trino

Chaque requête qu'envoie un appel dit à Trino pour quel appel elle tourne. Trino le garde avec la
requête : ses event listeners (HTTP, MySQL, Kafka, OpenLineage) et `/v1/query` le rendent, et un
auditeur rejoint l'historique de Trino et les lignes d'audit sans rapprocher des heures.

| Envoyé | Réglage (défaut) | Ce que garde Trino |
|---|---|---|
| `X-Trino-Trace-Token` : le `request_id` de l'appel | `TRINO_TRACE_TOKEN` (`request_id`) | le `traceToken` de la requête (`trace_token` dans la table de l'event listener MySQL) |
| `X-Trino-Client-Info` : un JSON compact de l'appel, 1 Kio au plus | `TRINO_CLIENT_INFO` (`on`) | `clientInfo` (`client_info`) |
| `X-Trino-Client-Tags` : `request_id=<id>`, `tool=<tool>` | `TRINO_CLIENT_TAGS` (`on`) | `clientTags` (`client_tags_json`) ; les sélecteurs des groupes de ressources s'y appliquent |
| `/* akko-mcp-trino request_id='<id>' tool='<tool>' */` devant l'instruction | `TRINO_SQL_COMMENT` (`off`) | le texte de l'instruction, `query` |

La client info d'un appel, en mode `jwt` :

```json
{"app":"akko-mcp-trino","v":"0.10.0","request_id":"7f3a2c19e0b84d6a9c1e5b2f8d4a6c03","tool":"execute_query","mcp_client":"mcp/0.1.0","client_id":"reporting-agent","trace_id":"4bf92f3577b34da6a3ce929d0e0e4736"}
```

Un champ vide est omis. `subject` vient en dernier, en mode `service` seulement : Trino y voit
`TRINO_USER` pour tous les appelants, et la client info est le seul endroit de l'historique de
Trino qui nomme qui a appelé ; dans les autres modes, le `user` de Trino est déjà l'appelant. Au-delà
de 1 Kio, les champs déclarés sont retirés d'abord (`mcp_client`, `trace_id`, `client_id`, `tool`,
`v`) : `app`, `request_id` et `subject` restent toujours. Chaque valeur est bornée et imprimable ;
`mcp_client` est ce que le client MCP a déclaré, jamais vérifié, comme dans la ligne d'audit.

Le commentaire sert à un audit qui garde l'instruction et rien d'autre, comme celui d'un moteur de
policies. Il change le texte que garde Trino : `sql_sha256` est alors l'empreinte du texte
commenté. Désactivé par défaut.

Ces valeurs sont envoyées par le serveur, jamais reprises de la requête du client, mais Trino ne
les authentifie pas : qui se connecte directement à Trino peut envoyer les mêmes en-têtes. L'id de
requête de la ligne d'audit (`query_ids`) reste la jointure qui prouve quelle requête un appel a
envoyée ; le trace token et les étiquettes retrouvent les requêtes d'un appel, et celles envoyées
hors du serveur.

Désactivé, chaque réglage rend les requêtes de 0.9.0 : `TRINO_TRACE_TOKEN=off`,
`TRINO_CLIENT_INFO=off`, `TRINO_CLIENT_TAGS=off`. Les étiquettes du filtre par les droits de Trino
(`mcp-gate`) et de `profile_table` (`mcp-profile`) sont envoyées dans tous les cas.

#### Avec un plugin Ranger dans Trino

Un plugin Ranger audite les décisions d'accès de Trino, pas les requêtes : ce qu'un auditeur
trouve d'un appel dépend du plugin. Voici ce que chacun enregistre pour un appel à `execute_query`
en mode `jwt`, avec `TRINO_SQL_COMMENT=on` :

| Plugin | Ce que son audit garde de l'appel | Comment le rejoindre à la ligne d'audit |
|---|---|---|
| Celui de Trino (`access-control.name=ranger`, Trino 466 et suivants) | `reqUser` (l'appelant), `resource` et `action` de chaque décision, `evtTime` ; sur les décisions de données, `reqData` (l'instruction telle que Trino l'a reçue, commentaire compris), `cliType` (le client Trino) et `cliIP` (l'adresse du serveur) ; un enregistrement de la requête elle-même, `resType` `queryid`, dont la `resource` est l'id de requête de Trino | la `resource` de l'enregistrement `queryid` = une valeur de `query_ids` ; le commentaire dans `reqData` = `request_id` et `tool` |
| Celui d'Apache Ranger 2.4 (`plugin-trino`) | `reqUser`, `resource`, `action`, `result`, `policy` et `evtTime` de chaque décision ; ni instruction, ni client, ni id de requête | `reqUser` = `trino_user`, et `evtTime` pendant l'appel (`ts` moins `duration_ms`) ; puis l'historique de Trino (trace token, étiquettes) donne le `request_id` |

Une décision de données du plugin de Trino, pour un tel appel :

```json
{"repoType":203,"repo":"trino","reqUser":"alice","evtTime":"2026-11-28 16:15:17.000","access":"SelectFromColumns","resource":"tpch/tiny/nation/name","resType":"column","action":"select","result":1,"agent":"trino","policy":1,"enforcer":"ranger-acl","cliType":"Trino Python Client/0.340.0","cliIP":"198.51.100.20","reqData":"/* akko-mcp-trino request_id='7f3a2c19e0b84d6a9c1e5b2f8d4a6c03' tool='execute_query' */ SELECT name FROM tpch.tiny.nation ORDER BY 1","logType":"RangerAudit"}
```

Avec le plugin d'Apache Ranger 2.4, la même décision porte `reqUser`, `resource`, `resType`,
`action`, `result`, `policy` et `evtTime`, et rien d'autre de l'appel : le commentaire n'y change
rien, et la jointure passe par l'utilisateur et l'heure. En mode `service`, `reqUser` est
`TRINO_USER` pour tous les appelants avec l'un comme l'autre plugin : l'historique de Trino (client
info, `subject`) et la ligne d'audit disent qui a appelé.

### Envoyer les lignes à un SIEM

- Le [guide d'audit](audit.md) fait correspondre les lignes à ECS, OCSF et OpenTelemetry,
  avec un exemple Vector et un exemple OpenTelemetry Collector, et relie un appel à
  l'historique de Trino et à l'audit de Ranger.
- Posez `MCP_LOG_FORMAT=json` : chaque ligne est un objet JSON, qu'un collecteur (Fluent Bit,
  Vector, l'OpenTelemetry Collector, celui de la plateforme) lit sans analyseur. Dirigez le logger
  `mcp.audit`, ou les lignes qui ont un champ `event`, vers l'index d'audit.
- `ts` est l'horloge du serveur, en UTC. Synchronisez les nœuds sur une source de référence
  documentée (NTP) : une piste d'audit ne vaut pas mieux que son horloge.
- L'intégrité des lignes (stockage à écriture unique, signé ou haché) et leur durée de
  conservation reviennent à la plateforme, selon la politique de l'organisation : le serveur écrit
  sur stderr et ne garde rien. Un collecteur qui perd des lignes les perd en silence ; surveillez
  ses propres métriques.
- Alertez sur le débit de `mcp_trino_request_refusals_total` par raison : une rafale de
  `bad_signature` ou de `wrong_audience` est un token forgé ou présenté au mauvais serveur, une
  rafale de `client_not_allowed` une application qui ne devrait pas appeler.
- Ces lignes répondent à ce que les textes demandent d'une piste d'audit : qui, quand, d'où, quoi,
  avec quel résultat, et les tentatives d'accès en échec. Le règlement (UE) 2022/2554 (DORA), par
  le règlement délégué (UE) 2024/1774 de la Commission, article 12, demande la journalisation des
  événements, des accès logiques et des identités, et une horloge synchronisée sur une référence
  documentée ([EUR-Lex](https://eur-lex.europa.eu/eli/reg_del/2024/1774/oj)) ; l'OWASP
  [MCP Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/MCP_Security_Cheat_Sheet.html)
  et l'OWASP [MCP Top 10](https://owasp.org/www-project-mcp-top-10/) (MCP08, absence d'audit et de
  télémétrie) demandent de journaliser chaque appel de tool avec son utilisateur et son heure. La
  conformité est celle du déploiement, pas d'un composant.

### Profils

| Réglage | Test (un poste, stdio, `service`) | Production (HTTP, la chart) |
|---|---|---|
| `MCP_LOG_FORMAT` | `text`, stderr gardé par l'hôte | `json`, lu par le collecteur du cluster |
| `MCP_EXTENSIONS` | aucun (le cœur étiquette chaque requête) | `token-policy` quand le fournisseur d'identité donne des scopes |
| `MCP_TRUSTED_PROXIES` | aucun | le contrôleur d'ingress ou le routeur ; la bordure pose `X-Request-Id`, lu d'eux seuls |
| identité | `service`, annoncé au démarrage | `jwt` ou `impersonation`, porte stricte ; `service` seulement pour un compte technique nommé |
| port de santé | aucun (stdio) | `networkPolicy.enabled: true`, `/metrics` ouvert à Prometheus seul |
| OpenTelemetry | `MCP_OTEL=off` | `off`, ou `on` avec l'extra `otel` et le collecteur de la plateforme (voir [OpenTelemetry](#opentelemetry)) |

Dans la chart, le profil de production s'écrit :

```yaml
server:
  logFormat: json
  extensions: [token-policy]
  trustedProxies: ["10.128.0.0/14"]   # les pods du routeur ou du contrôleur d'ingress
networkPolicy:
  enabled: true
```

### Télémétrie

Le serveur n'envoie rien à son éditeur ni à aucun tiers : il parle à Trino, au fournisseur
d'identité (JWKS, échange de token), aux fournisseurs de contexte qu'on lui a configurés et,
avec `MCP_OTEL=on` seulement, à l'exportateur OpenTelemetry que fixe son exploitant. Rien d'autre.

### OpenTelemetry

`MCP_OTEL` décide si le serveur envoie des spans. Il vaut `off` par défaut.

- **`off`** : aucun span ne sort du serveur. Le SDK MCP enveloppe chaque message dans un span à
  lui, dont le statut porte le message d'une exception imprévue : le serveur le retire, pour que
  rien ne parte même là où la plateforme installe et configure un SDK OpenTelemetry. La ligne
  d'audit lit toujours le contexte de trace du client (`trace_id`, `parent_span_id`, voir
  [Un appel de tool](#un-appel-de-tool)). Un agent d'auto-instrumentation que la plateforme
  ajoute instrumente les bibliothèques de lui-même, le client HTTP qui parle à Trino compris :
  c'est son choix, pas celui du serveur.
- **`on`** : le serveur envoie ses propres spans. Il lui faut l'extra `otel`
  (`pip install 'akko-mcp-trino[otel]'` : le SDK OpenTelemetry et son exportateur OTLP/HTTP, sans
  gRPC). L'image publiée ne le porte pas : construisez par-dessus une image à vous qui installe
  l'extra. Sans lui, le serveur refuse de démarrer et `--check` dit pourquoi. Les variables
  standard règlent l'exportateur et l'échantillonnage : `OTEL_EXPORTER_OTLP_ENDPOINT` (ou
  `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`), `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`
  (`akko-mcp-trino` par défaut), `OTEL_RESOURCE_ATTRIBUTES`, `OTEL_TRACES_SAMPLER` et
  `OTEL_TRACES_SAMPLER_ARG`. Quand la plateforme a déjà installé un fournisseur de traceurs du
  SDK, le serveur s'en sert. Les spans partent par lots, depuis une file bornée, et les derniers
  partent à l'arrêt du serveur.

Les spans, avec `on` :

| Span | Type | Attributs |
|---|---|---|
| `{mcp.method.name} {tool}` pour un appel de tool (`tools/call execute_query`), `{mcp.method.name}` sinon | `SERVER` | `mcp.method.name`, `mcp.protocol.version`, `jsonrpc.request.id`, `gen_ai.operation.name` (`execute_tool`), `gen_ai.tool.name`, `network.transport` (`tcp`, ou `pipe` en stdio), `mcp.session.id` (les 16 premiers chiffres hexadécimaux du SHA-256 de l'identifiant de session, comme dans l'audit, jamais l'identifiant), `akko.mcp_trino.request_id`, `akko.mcp_trino.identity_mode` ; en cas d'échec, `error.type` (le code d'erreur de l'audit) et, pour une erreur JSON-RPC, `rpc.response.status_code` |
| `{db.operation.name} {db.collection.name}` quand l'instruction nomme une seule table (`SELECT tpch.tiny.nation`), `{db.operation.name}` sinon | `CLIENT`, un par requête Trino d'un appel de tool | `db.system.name` (`trino`), `db.namespace` (le catalogue), `db.operation.name`, `db.collection.name`, `server.address`, `server.port`, `db.response.returned_rows`, `trino.query_id` (le nom que Trino donne à ses propres spans), et en cas d'échec `error.type`, le nom de l'erreur de Trino (`PERMISSION_DENIED`) |

Le parent du span SERVER est la trace à laquelle appartient la requête : le `traceparent` du
client dans `_meta`, ou l'en-tête d'un proxy de confiance, tel que l'audit le lit. Avec un
échantillonneur qui suit le parent (`parentbased_*`), une requête qui porte un contexte de trace
est échantillonnée. Le span CLIENT envoie à Trino un `traceparent` à lui, celui du serveur,
jamais celui du client : un Trino qui trace (`tracing.enabled=true`) vers le même collecteur range
son span `query` dessous, et la trace se lit de l'agent jusqu'à la requête. Le `tracestate` et le
`baggage` du client ne partent jamais.

Un span ne porte jamais de message : son statut est `ERROR` sans description, et aucun événement
d'exception n'est enregistré. Il ne porte jamais le SQL (`db.query.text`), les arguments ni le
résultat d'un tool (`gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`), le sujet,
l'identifiant du client ni son adresse : un backend de traces est rarement gardé comme un SIEM.
`akko.mcp_trino.request_id` relie un span à la ligne d'audit, qui les a. Aucune métrique ne passe
par OpenTelemetry : Prometheus lit `/metrics`, et un OpenTelemetry Collector peut le lire aussi.

Un `OTEL_PYTHON_TRACER_PROVIDER` qui nomme un fournisseur qu'aucun paquet installé ne fournit
(une plateforme qui pose les variables OpenTelemetry sur tous les pods) arrêterait le SDK MCP dès
son premier import. Le serveur retire cette variable avant, le dit au démarrage et dans `--check`,
et continue.

### Quand la sortie des journaux casse

Le serveur écrit ses lignes sur stderr et n'en garde aucune : où elles vont, et pour combien de
temps, revient à la plateforme. Le journal d'un pod dure peu : le kubelet le fait tourner selon sa
taille (10 Mio, cinq fichiers par défaut) et il part avec le pod. Sans collecteur, il n'y a pas
d'audit durable.

stderr est un tube que lit le runtime de conteneurs, ou le host en stdio. Quand il n'est plus lu
(un nœud au disque plein, un runtime figé), le tube se remplit. Un seul fil du serveur écrit toutes
les lignes ; aucun appel ne l'attend donc :

| Ce qui arrive | `MCP_AUDIT_REQUIRED=false` (par défaut) | `MCP_AUDIT_REQUIRED=true` |
|---|---|---|
| personne ne lit stderr | les appels sont servis ; jusqu'à 8 Mio de lignes attendent, écrites dans l'ordre dès que stderr est relu | en 5 secondes au plus, chaque appel est refusé `audit_unavailable`, rien n'atteint Trino, `/ready` répond 503 |
| une écriture échoue (disque plein, stderr fermé) | de même ; la ligne est retentée chaque seconde | de même, aussitôt |
| plus de 8 Mio attendent | les lignes suivantes sont perdues, comptées dans `mcp_trino_audit_lines_dropped_total`, et leur `seq` manque | aucun appel ne tourne, aucune n'est donc perdue |
| stderr remarche | rien à faire | les appels sont de nouveau servis, sans redémarrage |

`/health` reste à 200 dans les deux cas : redémarrer le pod ne ferait pas relire son journal. Avec
`true`, la garantie est que la ligne d'une réponse a été remise à la plateforme ; que le collecteur
l'ait gardée relève du collecteur. La ligne d'une réponse retenue est écrite dès que possible, et
dit que l'appel a tourné. Posez une alerte sur `mcp_trino_audit_stalled`, qui vaut 1 tant que
l'audit ne peut pas être écrit.

## Santé et métriques

Ces endpoints n'existent que sur les transports HTTP, sur le port de santé.

- `/health` dit si le serveur répond encore : il surveille la boucle qui sert les tools, et
  répond `503` avec `{"status": "error", "reason": "stalled"}` quand elle n'a pas tourné depuis
  30 secondes, pour que Kubernetes redémarre un pod qui ne répondrait plus à personne.
- `/health` ne touche jamais Trino : une sonde de vie ne peut pas tuer le serveur parce que Trino
  est lent. Rien de ce que fait `/ready` ne le bloque : la sonde de disponibilité tourne dans un
  fil à elle, une à la fois, attendue `MCP_READY_TIMEOUT_SECONDS` (3) au plus, et un échec est
  gardé `MCP_READY_CACHE_SECONDS` (5), une réussite `MCP_READY_KEEP_SECONDS` (60). Un Trino qui accepte les connexions sans jamais répondre
  rend les pods indisponibles (`trino_timeout`), jamais redémarrés.
- Ce que vérifie `/ready` dépend du mode d'identité : en mode `jwt`, le `/v1/info` public de
  Trino ; en modes `impersonation` et `service`, un `SELECT 1` borné sous `TRINO_USER`, au nom de
  personne d'autre. Les requêtes de la sonde ne sont comptées ni dans `mcp_trino_queries_total`,
  ni dans ses voisines. Quand le contrôle échoue, `/ready` rend un `503` avec
  `{"status": "error", "reason": "<code>"}`, jamais l'exception, dont le texte nomme l'adresse de
  Trino : `trino_starting`, `trino_unavailable` (un HTTP 502, 503 ou 504, ou `/v1/info` qui ne
  répond pas 200), `trino_auth_failed`, `trino_permission_denied`, `trino_query_failed`,
  `trino_http_error`, `trino_tls_failed`, `trino_timeout`, `trino_unreachable` (un nom qui ne se
  résout pas, une connexion refusée), `identity_refused` ou `trino_error` ; et `audit_unavailable`, avec
  `MCP_AUDIT_REQUIRED=true`, tant que l'audit ne peut pas être écrit. L'exception va au
  journal du serveur, une fois à chaque changement de raison, comme le retour à l'état prêt :

  ```json
  {"ts":"2026-11-28T16:15:19.126Z","level":"WARNING","logger":"akko_mcp_trino.health","msg":"not ready: trino_unreachable (TrinoConnectionError: failed to execute: HTTPConnectionPool(host='trino-absent', port=8080): Max retries exceeded with url: /v1/statement (Caused by NameResolutionError(\"HTTPConnection(host='trino-absent', port=8080): Failed to resolve 'trino-absent' ([Errno -2] Name or service not known)\")))"}
  ```
- `/metrics` expose `mcp_trino_queries_total`, `mcp_trino_query_errors_total`,
  `mcp_trino_query_duration_seconds` et `mcp_trino_sql_refusals_total`, les instructions refusées
  avant Trino par `reason` : `too_long`, `too_nested`, `caller_busy`, `no_worker`, `deadline` (une
  analyse coupée par le délai) ou `worker_failed` ; jamais une instruction ni un nom. Il expose
  aussi `mcp_trino_request_refusals_total`, les requêtes refusées avant qu'un tool ne tourne, par
  la `reason` de leur [ligne d'audit](#une-requête-refusée) (`busy`, `caller_busy` et `rate_limited` compris),
  `mcp_trino_tool_calls_in_flight`, les appels de tools en cours dans le processus,
  `mcp_trino_trace_context_invalid_total`, les valeurs de `traceparent` ignorées car invalides
  (dans le `_meta` d'une requête, ou dans l'en-tête d'un proxy de confiance, comptées une fois
  par requête HTTP qui le porte), et `mcp_trino_ready_checks_total`, les sondes de disponibilité, par `result` (`ready` ou le code
  de la raison). Avec des fournisseurs de contexte chargés, il expose aussi,
  par fournisseur, `mcp_trino_context_calls_total`, `mcp_trino_context_errors_total` (par statut),
  `mcp_trino_context_call_duration_seconds`, `mcp_trino_context_cache_lookups_total` (trouvé ou
  non), `mcp_trino_context_cache_bytes` et `mcp_trino_context_breaker_open`. Un appel que
  l'outil cesse d'attendre est compté comme s'il avait fini, chaque source lue étant `partial` ou
  `unavailable` ; un arrêt du serveur pendant une lecture en compte ainsi quelques-uns. Avec la
  vérification des tokens, il expose `mcp_trino_jwks_fetches_total` (par `result`, `ok` ou
  `failed`) et `mcp_trino_jwks_up`, à 0 après une lecture du JWKS en échec
  ([Sécurité](security.md#authentification)).
- `/metrics` compte aussi les appels de tool, d'après leurs lignes d'audit :
  `mcp_trino_tool_calls_total` par `tool` et `outcome` (`ok`, `error`, `timeout` pour un appel
  au-delà de son budget, `cancelled` par son client, `refused` par les limites du serveur),
  `mcp_trino_tool_call_duration_seconds` par `tool` (seaux de 0,01 à 300 s, ceux que conseillent
  les conventions OpenTelemetry pour MCP) et `mcp_trino_tool_call_rows` par `tool` (1, 10, 100,
  1 000, 10 000). `tool` est un tool que le serveur a exposé au démarrage, ceux des plugins
  compris, ou `other`. `mcp_trino_audit_lines_total` compte les lignes d'audit par `event`
  (`tool_call`, `refused`, `server_start`, `server_stop`), `mcp_trino_audit_write_failures_total`
  celles dont la première écriture a échoué, `mcp_trino_audit_lines_dropped_total` celles qui sont
  perdues, `mcp_trino_audit_stalled` vaut 1 tant que l'audit ne peut pas être écrit, et
  `mcp_trino_build_info` vaut 1 avec la `version`,
  l'`identity_mode` et le `transport` du processus. Aucun libellé ne nomme un appelant, une
  application, une table ni une erreur de Trino : par appelant, lisez les lignes d'audit dans le
  SIEM.

## Montée de version

[MIGRATING.md](../../MIGRATING.md) (en anglais) donne chaque étape. En bref :

**De la 0.7 à la 0.8.** [MIGRATING.md](../../MIGRATING.md#from-07-to-08) liste les changements, dont
les modules que `MCP_EXTENSIONS` nomme désormais un par un.

**Depuis la 0.7.0.** La 0.7.1 et la 0.7.2 sont des versions de sécurité. `execute_query` refuse
`SHOW STATS`, `EXPLAIN`, `SHOW CREATE` et les autres lectures listées dans
[Sécurité](security.md#les-instructions-quun-agent-peut-envoyer), et l'utilisateur est lu dans
`sub`. Avec Keycloak, posez `MCP_JWT_USER_CLAIM=preferred_username` avant la mise à jour.

**Depuis la 0.6.** La 0.7.0 ne retire et ne renomme rien : elle ajoute `search_columns` et
`describe_schema`, pagine les listes et donne à chaque erreur un `kind`. Laissez la policy du
moteur lire `system.jdbc` et `system.metadata`, que lisent les deux nouveaux tools (la 0.6
conseillait de refuser tout `system`). Gardez `MCP_CALL_TIMEOUT_SECONDS` à 0 ou au-dessus de
`MCP_SEARCH_RESERVE_SECONDS` (2 par défaut), sinon le serveur refuse de démarrer. Une liste
`truncated` n'est plus la fin : lisez la suite avec `next_offset`. Pour les auteurs d'extensions,
une fonction utilitaire change de signature, et en mode `oauth2` les gardes tournent à chaque
requête qui n'est pas de la découverte, et non plus une fois au démarrage.

**Depuis la 0.5.** La 0.6.0 a changé les valeurs par défaut : un appelant vérifié est exigé, et le
mode `jwt` échange le token de l'appelant au lieu de le transmettre.
