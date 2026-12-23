# Configuration

[English](../en/configuration.md) · **Français**

Le serveur lit chaque réglage dans l'environnement ; rien n'est écrit en dur. Une extension lit
ses propres variables dans le même environnement. `akko-mcp-trino --check` affiche la
configuration effective, jamais un secret. Une « erreur de démarrage » ci-dessous veut dire que le
serveur refuse de démarrer et dit pourquoi.

Un réglage booléen ne prend que `true` ou `false`, quelle que soit la casse et sans compter les
espaces autour. Toute autre valeur (`1`, `yes`, une faute de frappe) est une erreur de démarrage,
et `--check` nomme la variable, la valeur reçue et les valeurs permises : un réglage qui protège
le serveur n'est jamais lu comme désactivé par accident. Un nombre de secondes est un nombre
fini : `nan` et `inf` sont des erreurs de démarrage.

## Trino

| Variable | Rôle | Défaut |
|---|---|---|
| `TRINO_HOST`, `TRINO_PORT` | le coordinateur | `localhost`, `8080` |
| `TRINO_USER` | le compte Trino propre au serveur. En mode `service`, chaque requête s'exécute sous ce compte ; en mode `impersonation`, il s'authentifie et agit au nom de l'appelant ; ignoré en mode `oauth2` | `trino` |
| `TRINO_PASSWORD` | son mot de passe, envoyé par authentification Basic ; refusé en `http`. `--check` dit si un mot de passe est posé, jamais lequel | aucun |
| `TRINO_CLIENT_CERT`, `TRINO_CLIENT_KEY` | un certificat client et sa clé (chemins PEM) avec lesquels le compte s'authentifie à la place (mTLS) ; https seulement | aucun |
| `TRINO_CATALOG` | le catalog de session, où un nom sans catalog est lu. Réglez-le sur un catalog qui contient vos données, comme `iceberg` : avec `system`, de tels noms sont refusés | `system` |
| `TRINO_READ_ONLY` | refuser les écritures dans `execute_query` | `true` |
| `MCP_EXTRA_READ_COMMANDS` | commandes de lecture refusées par défaut, ouvertes une à une, séparées par des virgules : `EXPLAIN` (ouvre aussi le plan dans `explain_query`), `SHOW STATS`, `SHOW CREATE`, `SHOW GRANTS`, `SHOW ROLES` (avec `SHOW CURRENT ROLES` et `SHOW ROLE GRANTS`), `SHOW SESSION`. Lisez [Sécurité](security.md#les-instructions-quun-agent-peut-envoyer) avant d'en ouvrir une. Annoncé à chaque démarrage et à chaque MCP host ; un nom inconnu est une erreur de démarrage | aucune |
| `TRINO_SOURCE` | la source que Trino enregistre pour chaque requête (`X-Trino-Source`) | le nom du serveur |
| `TRINO_TRACE_TOKEN` | `request_id` : chaque requête d'un appel porte le `request_id` de l'appel comme trace token (`X-Trino-Trace-Token`), que gardent les event listeners de Trino et `/v1/query` ; `off` n'en envoie aucun. Voir [Exploitation](operations.md#ce-que-reçoit-trino) | `request_id` |
| `TRINO_CLIENT_INFO` | `on` : chaque requête porte un JSON compact de son appel dans `X-Trino-Client-Info` (`app`, `v`, `request_id`, `tool`, `mcp_client`, `client_id`, `trace_id`, et `subject` en mode `service` seulement), 1 Kio au plus ; `off` n'en envoie aucun | `on` |
| `TRINO_CLIENT_TAGS` | `on` : chaque requête d'un appel porte les client tags `request_id=<id>` et `tool=<tool>` ; `off` n'envoie ni l'un ni l'autre. Les tags du filtre par les droits de Trino (`mcp-gate`) et de `profile_table` partent dans tous les cas | `on` |
| `TRINO_SQL_COMMENT` | `on` : chaque requête d'un appel commence par `/* akko-mcp-trino request_id='<id>' tool='<tool>' */`, pour qu'un audit qui garde l'instruction et rien d'autre (celui d'un moteur de politiques) nomme l'appel ; `off` envoie l'instruction telle quelle | `off` |
| `TRINO_HTTP_SCHEME` | `http` ou `https` ; un mot de passe ne circule jamais en `http` | `http` |
| `TRINO_VERIFY` | vérification TLS : `true`, `false`, ou le chemin d'un paquet d'autorités avec lequel la chaîne TLS de Trino est vérifiée. Une valeur comme `1`, `0`, `yes` ou `no` est une erreur de démarrage, de même pour `TRINO_TOKEN_EXCHANGE_VERIFY` | `true` |
| `TRINO_REQUEST_TIMEOUT_SECONDS` | délai d'une requête HTTP du client Trino. Une requête qui a un budget de temps n'attend pas une réponse plus longtemps que ce budget, et ne fait que les tentatives qui y tiennent (3 au plus) : un Trino qui accepte les connexions sans jamais répondre coûte le budget, pas trois fois ce délai | `30` |
| `TRINO_CANCEL_TIMEOUT_SECONDS` | combien de temps le serveur attend que Trino confirme l'annulation d'une requête, plus de 0. Une annulation non confirmée est renvoyée plusieurs fois en arrière-plan ; l'appel ne l'attend pas, et plus rien de la requête n'est lu | `2` |
| `TRINO_MAX_PAGE_BYTES` | taille maximale d'une page de la réponse de Trino, décompressée, en octets, 2097152 ou plus. Le serveur demande des pages de 1 Mo ; seule une ligne plus grosse donne une page plus grosse. Au-delà de la borne, la requête est arrêtée et l'erreur nomme ce réglage. La mémoire du processus en dépend : deux grosses pages sont lues à la fois, pas plus | `33554432` |
| `TRINO_IDENTITY_MODE` | qui est le serveur pour Trino : `jwt`, `impersonation`, `oauth2` ou `service` (voir [Identité](identity.md)). Une extension peut en ajouter d'autres ; un mode inconnu est une erreur de démarrage | `jwt` |
| `TRINO_TOKEN_EXCHANGE_URL` | `jwt` : l'endpoint de token de l'identity provider (https seulement). Un échange dure au plus `TRINO_REQUEST_TIMEOUT_SECONDS` en tout ; les appels qui arrivent ensemble avec le même token partagent un seul échange | aucune (obligatoire en `jwt`) |
| `TRINO_TOKEN_EXCHANGE_CLIENT_ID`, `TRINO_TOKEN_EXCHANGE_CLIENT_SECRET` | `jwt` : le client confidentiel de ce serveur auprès de l'identity provider, envoyé par authentification Basic. `--check` n'affiche jamais le secret | aucun (obligatoires en `jwt`) |
| `TRINO_TOKEN_EXCHANGE_AUDIENCE` | `jwt` : l'audience du token demandé pour Trino, celle que nomme le `required-audience` de Trino ; jamais une audience que ce serveur accepte | aucune (obligatoire en `jwt`) |
| `TRINO_TOKEN_EXCHANGE_SCOPE` | `jwt` : les portées à demander avec ce token, séparées par des espaces | aucune |
| `TRINO_TOKEN_EXCHANGE_VERIFY` | vérification TLS de l'endpoint de token : `true`, `false`, ou le chemin d'un paquet d'autorités | `true` |

## Bornes et budgets de temps

| Variable | Rôle | Défaut |
|---|---|---|
| `TRINO_MAX_ROWS` | plafond de résultat, au moins 1. Le serveur lit une ligne de plus pour dire si la réponse a été coupée (`truncated`). C'est aussi la taille d'une page de liste | `100` |
| `TRINO_QUERY_TIMEOUT_SECONDS` | budget de temps d'une requête : au-delà, le serveur annule la requête dans Trino. `0` laisse la limite à Trino | `60` |
| `MCP_CALL_TIMEOUT_SECONDS` | budget de temps d'un appel de tool, toutes ses requêtes comprises, compté dès l'arrivée de l'appel. Au-delà, aucune requête ne démarre, la requête en cours est annulée et l'agent reçoit une erreur, à une demi-seconde près, quoi que l'appel attende encore. `0` ne pose aucun budget | `120` |
| `MCP_PROGRESS_SECONDS` | secondes entre deux notifications d'avancement pendant un appel de tool, envoyées seulement à un client qui les a demandées (`progressToken`) : les secondes écoulées, rien de la requête ni des données. Les lignes arrivent toujours en une fois, avec la réponse. 1 ou plus, ou `0` pour aucune | `5` |
| `MCP_MAX_SQL_CHARS` | longueur maximale, en caractères, d'une instruction que lisent `execute_query` et `explain_query`, au moins 1000. Une instruction plus longue est refusée (`invalid_argument`) avant d'être analysée | `100000` |
| `MCP_MAX_SQL_NESTING` | profondeur maximale des parenthèses et des crochets imbriqués dans une instruction de `execute_query` et `explain_query`, au moins 8. Ceux d'une chaîne, d'un nom entre guillemets ou d'un commentaire ne comptent pas. Une instruction plus profonde est refusée (`invalid_argument`) avant d'être analysée : un premier refus peu coûteux, le délai d'analyse ci-dessous borne le reste | `32` |
| `MCP_MAX_RESULT_BYTES` | nombre maximal d'octets de JSON dans une réponse d'`execute_query`, au moins 1000. Les lignes s'ajoutent dans l'ordre tant que la réponse tient ; la première qui ne tiendrait pas, et celles d'après, sont écartées (`truncated` vrai, `truncated_reason` `bytes`). La mesure porte sur le texte que le tool rend | `1048576` |
| `MCP_MAX_CELL_CHARS` | nombre maximal de caractères d'une cellule d'une réponse d'`execute_query`, au moins 1. Un texte plus long est coupé ; une valeur binaire (rendue en hexadécimal), un tableau, une map, une row, un nombre ou une date dont le texte JSON est plus long est remplacé par ce texte coupé. `cut_columns` nomme les colonnes dont une cellule a été coupée | `4000` |
| `MCP_COMMENT_CHARS` | nombre maximal de caractères d'un commentaire que Trino porte sur une table ou une colonne, tel que `describe_table`, `describe_schema` et `search_columns` le rendent, au moins 1. Un commentaire est débarrassé des caractères de contrôle, de format et de séparation, comme le texte d'un catalogue, puis coupé ; l'entrée dit `"cut": ["comment"]` (`comments_cut` liste les colonnes dans `describe_table`) | `1000` |
| `MCP_CLEAN_CELLS` | `true` : les valeurs texte des lignes d'`execute_query`, du `sample` de `describe_table` et des `min` et `max` de `profile_table` sont débarrassées des caractères de contrôle, de format et de séparation comme les commentaires (le saut de ligne et la tabulation restent), y compris le texte d'un tableau, d'une map ou d'une row, avant que `MCP_MAX_CELL_CHARS` s'applique ; `cleaned_columns` (`"cleaned"` dans `profile_table`) dit ce qui a été nettoyé. `false` : les valeurs sont rendues telles que Trino les renvoie. Désactivé par défaut, parce que certains de ces caractères sont légitimes et que seul le texte caché disparaît (voir [Sécurité](security.md#les-instructions-quun-agent-peut-envoyer)) | `false` |
| `MCP_SQL_PARSE_SECONDS` | temps, en secondes, dont dispose un processus d'analyse pour analyser et contrôler une instruction de `execute_query` ou `explain_query`, plus de 0 et 300 au plus. Au-delà, le processus est tué et remplacé et l'appel refusé (`time_budget`) ; un appel qui n'a pas eu son tour et un processus libre dans ce délai est refusé aussi, si bien qu'un appel attend au plus deux fois ce délai : son tour et un processus, puis sa réponse | `2` |
| `MCP_SQL_PARSE_WORKERS` | nombre de processus qui analysent les instructions, au moins 1, démarrés au premier usage. Chaque appelant fait analyser une instruction à la fois, si bien qu'il n'occupe qu'un processus au plus ; un second appel pendant ce temps attend son tour, et il est refusé (`busy`) si son tour n'est pas venu dans `MCP_SQL_PARSE_SECONDS`. Les appels sans appelant vérifié comptent pour le compte Trino configuré et partagent ce même tour | `2` |

## Appels simultanés et limites de débit

Chaque appel de tool passe par la même porte : les limites de débit d'abord, puis une place
parmi les appels simultanés, puis le budget de l'appel. Un appel que la porte refuse
n'exécute rien : l'agent reçoit une erreur de tool MCP (`isError: true`) dont le texte est
`{"error", "kind", "hint", "retry_after_seconds"}`, `kind` valant `busy` ou `rate_limited`, et
l'audit écrit une ligne `refused` (voir [Exploitation](operations.md#une-requête-refusée)).
`retry_after_seconds` est un nombre entier de secondes : jusqu'à ce que le seau tienne un appel de
plus pour `rate_limited`, `2` pour `busy`, une courte pause fixe, puisque le serveur ne peut
pas savoir quand une place se libère. Chaque limite est tenue dans la mémoire de chaque processus, et
s'applique donc par réplica : lire [Sécurité](security.md#limites-de-débit) pour ce que cela
implique à plusieurs réplicas, et pour la limite de tout le service, qui revient à la passerelle.

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_MAX_CONCURRENT_CALLS` | appels de tools qu'un processus du serveur exécute à la fois, de 1 à 1024, chacun dans un fil à lui. Au-delà, un appel est refusé `busy` aussitôt, jamais mis en file. Un appel qui a répondu à son échéance garde sa place jusqu'à ce que son fil se termine vraiment | `32` |
| `MCP_MAX_CONCURRENT_CALLS_PER_CALLER` | combien de ces appels un même appelant peut exécuter à la fois, jusqu'à 1024, `0` pour aucune limite propre. L'appelant est le même que pour le débit ci-dessous. Au-delà, seul cet appelant est refusé `busy`, et l'audit dit `caller_busy` : un agent qui lance ses appels en éventail ne prend pas toutes les places. Les appels sans appelant vérifié comptent pour un seul appelant : avec `MCP_AUTH_ENABLED=false`, ou tous les utilisateurs derrière un même compte technique, posez `0` ou une valeur plus grande | `4` |
| `MCP_RATE_LIMIT_CALLER_PER_MINUTE` | appels par minute permis à chaque appelant, `0` pour aucune limite. L'appelant est le sujet vérifié ; sans lui, en mode `service`, chaque appel compte pour `TRINO_USER`, et sinon pour un même appelant partagé | `600` |
| `MCP_RATE_LIMIT_CALLER_BURST` | appels qu'un appelant peut faire d'un coup avant que le débit s'applique, de 1 à 1000000 | `60` |
| `MCP_RATE_LIMIT_CLIENT_PER_MINUTE` | appels par minute permis à chaque application cliente, quel que soit son utilisateur, `0` pour aucune limite. L'application est le `client_id` vérifié du jeton (`MCP_JWT_CLIENT_CLAIMS`) ; un appel sans lui n'a pas cette limite. Désactivée par défaut : tous les utilisateurs d'un même hôte de bureau peuvent partager son `client_id` | `0` |
| `MCP_RATE_LIMIT_CLIENT_BURST` | appels qu'une application peut faire d'un coup avant que le débit s'applique, de 1 à 1000000 | `600` |

## Listes et recherche

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_MAX_CATALOGS` | nombre maximal de catalogs que `list_catalogs` lit avant de les paginer, `system` à part ; au moins 1. Au-delà, le tool rend une erreur, jamais une liste coupée | `10000` |
| `MCP_DESCRIBE_SCHEMA_TABLES` | nombre maximal de tables d'une page de `describe_schema`, de 1 à 100. Une page lit chacune de ses tables par sa propre branche, donc son coût grandit avec la page | `20` |
| `MCP_DESCRIBE_SCHEMA_COLUMNS` | nombre maximal de colonnes d'une page de `describe_schema`, au moins 1. La première table d'une page vient entière si large soit-elle, et une page raccourcie pour ce budget le dit | `1000` |
| `MCP_DESCRIBE_MAX_COLUMNS` | nombre maximal de colonnes d'une table que `describe_table` lit, page par page, de 1 à 100 000. Au-delà, la réponse dit `columns_cut` | `5000` |
| `MCP_SEARCH_MIN_LENGTH` | le mot le plus court que cherche `search_columns`, au moins 1. Les mots plus courts sont ignorés, et un texte où il n'en reste aucun est refusé | `3` |
| `MCP_SEARCH_MAX_WORDS` | nombre maximal de mots d'un texte de `search_columns`, au moins 1. Au-delà, la recherche est refusée avant d'appeler Trino | `8` |
| `MCP_SEARCH_MAX_WORD_LENGTH` | le mot le plus long qu'accepte `search_columns`, pas en dessous de `MCP_SEARCH_MIN_LENGTH`. Un mot plus long est refusé avant d'appeler Trino | `64` |
| `MCP_SEARCH_CONCURRENCY` | catalogs qu'un appel de `search_columns` lit à la fois, de 1 à 32 : autant de requêtes de métadonnées en cours dans Trino pour cet appel. Le monter au-delà de 8 ajoute surtout de la charge de métadonnées sur Trino, pour peu de gain. | `8` |
| `MCP_SEARCH_MAX_THREADS` | nombre maximal de lectures de `search_columns` en cours dans les threads d'un processus, tous appels confondus, de 1 à 256. Un appel qui ne trouve aucun thread libre lit lui-même son catalog suivant | `32` |
| `MCP_SEARCH_RESERVE_SECONDS` | secondes du budget de l'appel que `search_columns` garde en réserve, pour rendre ce qu'il a parcouru avant la fin de l'appel. 0 ou plus, en dessous de `MCP_CALL_TIMEOUT_SECONDS` quand il est posé. `0` déclenche un avertissement | `2` |

## Identité

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_AUTH_ENABLED` | vérifier les bearer tokens des appelants (la vérification du token) | `true` |
| `MCP_AUTH_REQUIRED` | refuser avec un `401` une requête sans token valide. En modes `jwt` et `impersonation`, le serveur refuse de démarrer sans lui. En mode `oauth2`, ajoute un contrôle de token MCP et ne désactive jamais la connexion à Trino | `true` |
| `MCP_JWKS_URL` | l'endpoint JWKS de l'identity provider | aucune (obligatoire quand l'authentification est active) |
| `MCP_OIDC_ISSUER` | l'issuer qu'un token doit porter | aucun (obligatoire quand l'authentification est active : vide, le serveur refuse de démarrer) |
| `MCP_OIDC_AUDIENCE` | l'audience qu'un token doit porter : celle que l'identity provider donne aux tokens émis pour ce serveur (RFC 8707) ; jamais celle de Trino | aucune (celle-ci ou `MCP_RESOURCE_URL` est obligatoire quand l'authentification est active) |
| `MCP_RESOURCE_URL` | l'URL canonique de ce serveur, comme `https://mcp.example.com/mcp`. Elle est acceptée comme audience, et nommée dans les métadonnées de ressource protégée que le serveur publie alors (RFC 9728) et dans le challenge d'un `401` | aucune |
| `MCP_JWT_LEEWAY_SECONDS` | tolérance sur `exp`, `nbf` et `iat` pour le décalage d'horloge entre l'issuer et ce serveur | `30` |
| `MCP_JWKS_TIMEOUT_SECONDS` | durée totale maximale d'une lecture du JWKS, en secondes, au-dessus de 0. Au-delà, la lecture a échoué, même si l'identity provider envoie encore | `5` |
| `MCP_JWKS_CACHE_SECONDS` | durée pendant laquelle les clés lues dans le JWKS sont gardées avant d'être relues, au moins `MCP_JWKS_MIN_REFRESH_SECONDS` | `300` |
| `MCP_JWKS_MIN_REFRESH_SECONDS` | intervalle minimal entre deux lectures du JWKS, une lecture en échec comprise, 1 ou plus : un token qui nomme une clé que le serveur ne détient pas ne provoque une lecture qu'une fois cet intervalle écoulé (voir [Sécurité](security.md#authentification)) | `30` |
| `MCP_JWT_USER_CLAIM` | le claim qui nomme l'utilisateur, tel que vos règles d'accès le connaissent. Keycloak, Entra ID, Okta et Dex mettent un identifiant opaque dans `sub` : nommez un autre claim, comme `preferred_username`, `upn` ou `uid`. Un token sans ce claim est refusé ; aucun autre claim n'est essayé | `sub` |
| `MCP_JWT_ALGORITHMS` | les algorithmes de signature que peut utiliser le token d'un appelant, séparés par des virgules, parmi `RS256`, `RS384`, `RS512`, `PS256`, `PS384`, `PS512`, `ES256`, `ES384` et `ES512` (par exemple `RS256,RS512` pour un identity provider qui signe avec l'un ou l'autre). Un algorithme à secret partagé (comme `HS256`) ou `none` est une erreur de démarrage | `RS256` |
| `MCP_JWT_CLIENT_CLAIMS`, `MCP_JWT_SCOPE_CLAIMS` | les claims qui nomment l'application qui a demandé le token, et ceux qui portent ses portées, séparés par des virgules, dans l'ordre : le premier que porte le token l'emporte. Un claim de portées est une chaîne séparée par des espaces ou une liste de chaînes ; toute autre valeur ne donne aucune portée. Keycloak : les défauts ; Entra ID : `azp` ou `appid` selon la version du token, et `scp` ; Okta : `cid` et `scp` (voir [Modules](modules.md)) | `azp,client_id`, `scope` |
| `MCP_ALLOWED_HOSTS` | filtre de l'en-tête Host (la protection contre le DNS rebinding du SDK) : des entrées `host` ou `host:port`, séparées par des virgules, `host:*` pour tout port (le seul joker). Vide, il sert tout Host | aucun (désactivé) |
| `MCP_ALLOWED_ORIGINS` | origines web dont les requêtes sont acceptées, séparées par des virgules : un schéma, un hôte, et un port s'il n'est pas celui par défaut (`https://app.example.com`), sans chemin ni joker. Un navigateur ajoute un en-tête `Origin` à chaque POST d'une page web, donc à chaque message MCP ; une requête qui en porte un hors de la liste est refusée (403) avant la lecture de son jeton. Un hôte MCP qui n'est pas un navigateur n'en envoie en général pas, et n'est alors pas concerné. Un GET vers l'origine de la page elle-même n'en porte pas : contre le DNS rebinding, poser aussi `MCP_ALLOWED_HOSTS`. Les documents publics (`/.well-known/`) sont servis à tous. Le serveur n'envoie aucun en-tête CORS : un client dans un navigateur, sur une autre origine, a aussi besoin d'une passerelle qui le fasse | aucune (tout `Origin` est refusé) |

[Identité](identity.md#la-vérification-du-token) dit quelles combinaisons empêchent le serveur de
démarrer.

## Exécution du serveur

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_TRANSPORT` | `streamable-http`, `sse` ou `stdio` | `streamable-http` |
| `MCP_PORT`, `MCP_HEALTH_PORT` | ports d'écoute, transports HTTP seulement | `3000`, `3001` |
| `MCP_READY_TIMEOUT_SECONDS` | le plus de secondes que `/ready` attend Trino, plus de 0 ; au-delà, `/ready` répond `trino_timeout`. La sonde tourne dans un fil à elle, une à la fois, si bien que `/health` n'attend jamais Trino. À garder sous le `timeoutSeconds` de la sonde de disponibilité (5 dans la chart) | `3` |
| `MCP_READY_CACHE_SECONDS` | combien de temps une réponse en échec de `/ready` est gardée, 0 ou plus : des sondes fréquentes n'interrogent pas toutes Trino. `0` interroge Trino à chaque requête | `5` |
| `MCP_READY_KEEP_SECONDS` | combien de temps une réponse `ready` de `/ready` est gardée, quand c'est plus long que `MCP_READY_CACHE_SECONDS` : un Trino qui répond reçoit au plus une sonde par minute de chaque réplica, aucune tant que les requêtes des agents réussissent, avec l'étiquette client `mcp-ready`. Un Trino qui s'arrête est alors vu dans ce délai | `60` |
| `MCP_SERVER_NAME` | nom annoncé aux MCP hosts | `trino-mcp` |
| `MCP_USER_TOKEN` | stdio seulement : le token d'accès de l'utilisateur, vérifié comme un en-tête bearer | aucun (obligatoire quand `MCP_AUTH_REQUIRED=true`) |
| `MCP_STATELESS_HTTP` | `streamable-http` seulement : `true` sert chaque requête seule, sans session, si bien que n'importe quel réplica répond à n'importe quel client, quelle que soit sa révision du protocole ; `false` garde une session par client dans le processus, et un client d'une révision 2025 a alors besoin d'une affinité vers un réplica. Voir [Plusieurs instances](scaling.md) | `true` |
| `MCP_SHUTDOWN_DELAY_SECONDS` | transports HTTP : à SIGTERM, secondes pendant lesquelles le serveur sert encore, chaque réponse fermant sa connexion, pour que le répartiteur et les clients passent aux autres réplicas | `5` |
| `MCP_SHUTDOWN_TIMEOUT_SECONDS` | transports HTTP : ensuite, secondes laissées aux appels en cours pour finir, avant que le serveur annule leurs requêtes Trino et s'arrête. Un client au repos n'est pas attendu (voir [Un arrêt propre](scaling.md#un-arrêt-propre)) | `MCP_CALL_TIMEOUT_SECONDS`, sinon `TRINO_QUERY_TIMEOUT_SECONDS`, sinon `120` |
| `MCP_REQUEST_HEADER_SECONDS` | transports HTTP, les deux ports : secondes dont une connexion dispose pour envoyer une requête complète (ses en-têtes), 0 ou plus. Au-delà, la connexion est fermée et comptée. Une connexion dont une requête est en cours n'est jamais fermée par cette borne. `0` ne pose aucune limite | `30` |
| `MCP_REQUEST_BODY_SECONDS` | transports HTTP : secondes dont une requête dispose pour envoyer tout son corps, 0 ou plus. Au-delà, il lui est répondu `408` et sa connexion est fermée. `0` ne pose aucune limite. La taille d'un corps est bornée elle aussi, par `MCP_MAX_SQL_CHARS` (voir [Sécurité](security.md#les-requêtes-qui-ne-finissent-pas)) | `30` |

## Audit

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_AUDIT_MAX_NAMES` | les noms que garde chaque liste de l'enregistrement d'audit d'un appel (ses tables, les tables dont il a servi la description, les identifiants de ses requêtes Trino), de 1 à 100 000. Les autres sont comptés, une fois chacun, jamais écrits | `200` |
| `MCP_AUDIT_REFUSALS_PER_MINUTE` | les lignes `refused` d'une même raison et d'un même appelant vérifié écrites par minute (les requêtes sans appelant vérifié comptent ensemble). Au-delà, une seule ligne compte les autres (`repeated`) : un afflux de requêtes refusées ne chasse pas les appels du journal d'un pod. `0` les écrit toutes | `600` |
| `MCP_AUDIT_REQUIRED` | `true` : aucun appel de tool ne tourne tant que la ligne d'audit ne peut pas être écrite, et une réponse ne part qu'une fois sa ligne écrite. L'agent reçoit alors une erreur de `kind` `audit_unavailable`, et `/ready` répond 503. `false` : les appels sont servis, et les lignes attendent leur tour. Voir [Quand la sortie des journaux casse](operations.md#quand-la-sortie-des-journaux-casse) | `false` |
| `MCP_LOG_FORMAT` | les lignes de journal : `text` (`NIVEAU:logger:message`, comme dans les versions précédentes) ou `json` (un objet JSON par ligne, avec `ts`, `level`, `logger`, et les champs de l'audit au premier niveau). Chaque ligne d'audit porte son `ts` dans les deux. Voir [Audit et journaux](operations.md#audit-et-journaux) | `text` |
| `MCP_LOG_LEVEL` | le niveau des lignes de journal techniques : `DEBUG`, `INFO`, `WARNING` ou `ERROR`. L'audit est écrit à tous les niveaux, par un gestionnaire qui lui est propre ; aucun niveau n'écrit d'instruction, de token ni de valeur lue, et les bibliothèques qui écrivent les URL ou le corps des requêtes (`httpx`, `httpcore`, `httpx2`, `httpcore2`, `urllib3`, `trino`, `sse_starlette`) ne descendent jamais sous `WARNING`. Voir [Exploitation](operations.md#niveaux-de-journal) | `INFO` |
| `MCP_SDK_LOG_LEVEL` | le niveau des loggers propres au SDK MCP (`mcp.*`, sauf l'audit). En `INFO`, ils écrivent les identifiants de session, en `DEBUG` les requêtes, instructions comprises : ne le montez que pour un diagnostic, et `--check` le dit | `WARNING` |
| `MCP_OTEL` | `on` envoie les propres spans OpenTelemetry du serveur, un par requête et un par requête Trino d'un appel de tool, sans instruction, message ni personne, vers l'exportateur que règlent les variables standard `OTEL_*` ; il lui faut l'extra `otel`, sinon le serveur refuse de démarrer. `off` n'en envoie aucun, et retire les spans du SDK MCP : voir [OpenTelemetry](operations.md#opentelemetry) | `off` |
| `MCP_TRUSTED_PROXIES` | les proxys placés devant le serveur, CIDR ou adresses séparés par des virgules : l'audit lit l'adresse du client dans leur `X-Forwarded-For`, depuis la droite, jusqu'à la première adresse qui n'est pas l'un d'eux, le `X-Request-Id` qu'ils posent nomme la requête, et l'en-tête `traceparent` qu'ils posent rattache la ligne d'un appel à leur trace (`trace_origin` `edge`) ; le `X-Request-Id` ou le `traceparent` d'un client n'est jamais lu. Une adresse ou un réseau illisible refuse le démarrage | aucun : l'adresse du pair |

## Plugins et extensions

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_TOOL_PLUGINS` | noms, séparés par des virgules, des fonctions d'enregistrement installées dans le groupe d'entry points `akko_mcp_trino.tools` | aucun |
| `MCP_EXTENSIONS` | noms, séparés par des virgules, des extensions installées dans le groupe d'entry points `akko_mcp_trino.extensions`, les [modules](modules.md) compris | aucune |

## Tools exposés

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_TOOLSETS` | groupes de tools intégrés, séparés par des virgules : `discovery` (`search_columns`, `list_catalogs`, `list_schemas`, `list_tables`, `describe_schema`, `describe_table`), `profile` (`profile_table`), `query` (`explain_query`, `execute_query`). Avec une valeur vide, aucun groupe | non définie : tous les groupes, les neuf tools |
| `MCP_TOOLS` | tools intégrés ajoutés aux groupes, séparés par des virgules | aucun |
| `MCP_EXCLUDE_TOOLS` | tools retirés, séparés par des virgules, ceux d'un plugin ou d'une extension compris ; il l'emporte sur les deux autres | aucun |

Un tool retiré n'est pas enregistré : il n'apparaît pas dans `tools/list`, et son appel est
refusé comme celui d'un tool inconnu. Un nom qui n'est ni un groupe ni un tool empêche le
démarrage, tout comme un choix qui ne laisse aucun tool. Les tools de `MCP_TOOL_PLUGINS` et de
`MCP_EXTENSIONS` n'appartiennent à aucun groupe : ils sont exposés sauf si `MCP_EXCLUDE_TOOLS`
les nomme. Aucun de ces réglages n'ouvre une écriture : le contrôle de lecture seule ne dépend
que de `TRINO_READ_ONLY`. Retirer tous les tools de `discovery` donne un avertissement, car
l'agent écrirait alors ses requêtes sans lister ni décrire les tables. `--check` et le journal de
démarrage disent les tools exposés, et quand ils sont moins de neuf, les instructions envoyées
aux MCP hosts les listent. Une version ultérieure pourra rattacher un groupe à un scope du token
de l'appelant.

## Modules

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_ALLOWED_CLIENTS` | `token-policy` : les clients qu'un token peut nommer, séparés par des virgules ou des espaces | aucun : tout client |
| `MCP_REQUIRED_SCOPES` | `token-policy` : les portées qu'un token doit toutes porter, séparées par des virgules ou des espaces | aucune |

## Profilage

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_PROFILE_MAX_COLUMNS`, `MCP_PROFILE_SAMPLE_ROWS` | nombre maximal de colonnes que `profile_table` profile en un appel (de 1 à 500), et lignes que lit son mode `sample` (au moins 1) | `50`, `100000` |
| `MCP_PROFILE_MODES` | les modes que `profile_table` permet, séparés par des virgules, parmi `sample`, `bernoulli` et `full`. Vide ou un nom inconnu est une erreur de démarrage | `sample,bernoulli,full` |
| `MCP_PROFILE_VALUE_CHARS` | les caractères d'un `min` ou d'un `max` texte qu'il rend, ou les octets d'un binaire. Trino en lit un de plus et pas davantage, et une valeur plus longue est coupée. Au moins 1 | `200` |
| `MCP_PROFILE_TYPE_CHARS` | les caractères du type d'une colonne qu'il rend, de 1 à 100 000. Un type plus long est coupé, avec `"type"` dans `cut`. `MCP_PROFILE_VALUE_CHARS` ne coupe jamais un type | `500` |
| `MCP_PROFILE_DESCRIBE_ROWS` | les lignes de son `DESCRIBE` qu'il lit, au-delà du plafond de lignes, au moins 1. Une colonne au-delà ne peut pas être nommée | `5000` |
| `MCP_PROFILE_CLIENT_TAG` | l'étiquette client de sa requête d'agrégats (pas de son `DESCRIBE`), pour un groupe de ressources de Trino : de 1 à 100 lettres, chiffres et `_ . : = / -` | `mcp-profile` |
| `MCP_PROFILE_TIMEOUT_SECONDS` | budget de temps de la requête d'agrégats ; Trino annule la requête quand il est épuisé. Le budget effectif est la plus petite valeur non nulle parmi ce réglage, `TRINO_QUERY_TIMEOUT_SECONDS` et `MCP_CALL_TIMEOUT_SECONDS`. `0` veut dire « prendre les deux autres ». Une valeur non nulle ne doit dépasser aucun des deux quand ils sont posés. `--check` affiche le budget effectif | `0` |
| `MCP_PROFILE_MAX_CONCURRENT` | les appels de `profile_table` qu'un processus du serveur exécute à la fois, de 1 à 64. Au-delà, un appel rend aussitôt `"kind": "busy"` et n'envoie aucune requête | `4` |

## Contexte d'un catalogue de données

| Variable | Rôle | Défaut |
|---|---|---|
| `MCP_CONTEXT_PROVIDERS` | noms, séparés par des virgules, des fournisseurs installés dans le groupe d'entry points `akko_mcp_trino.context` ; un nom inconnu est une erreur de démarrage | aucun |
| `MCP_CONTEXT_TIMEOUT_SECONDS` | budget de temps d'une lecture de contexte, strictement positif | `5` |
| `MCP_CONTEXT_RESERVE_SECONDS` | secondes du budget d'un appel gardées en réserve, pour que le contexte finisse avant l'appel. Au moins 0,3 quand un fournisseur est chargé (le serveur refuse moins), 0 ou plus sinon | `0.5` |
| `MCP_CONTEXT_MAX_CONCURRENCY` | nombre maximal de lectures de contexte en cours pour un fournisseur, au moins 1. Il compte les lectures envoyées au fournisseur, jusqu'à ce que chacune finisse vraiment, y compris une lecture coupée à son échéance. Un appel qui n'a besoin que de ce qu'un autre appel est déjà en train de lire attend cette lecture, dans sa propre échéance, et ne prend aucune place ; rien d'autre ne borne ces appels en attente : il y en a un par appel en cours, et chacun finit à sa propre échéance. Seul l'appel qui a envoyé une lecture juge le fournisseur et peut ouvrir son coupe-circuit ; un appel qui a attendu une lecture en échec, ou arrivée à l'échéance de son émetteur, dit `unavailable`, ou `partial` si des tables étaient déjà servies (`refused` et `error` sont transmis tels quels). Au-delà de la limite, un appel qui enverrait une lecture dit `unavailable`, ou `partial` si des tables étaient déjà servies, sans attendre le fournisseur et sans ouvrir de coupe-circuit ; un appel dont les tables sont en partie lues par un autre appel et en partie non n'attend pas la partie en cours | `32` |
| `MCP_CONTEXT_RETRY_AFTER_SECONDS` | délai avant de rappeler une source en panne, 0 ou plus | `30` |
| `MCP_CONTEXT_REFUSED_RETRY_SECONDS` | délai avant de rappeler une source qui a refusé le compte (`SIGHUP` le lève aussitôt), 0 ou plus | `3600` |
| `MCP_CONTEXT_BATCH` | les tables que contient une lecture d'une source, au moins 1 | `50` |
| `MCP_CONTEXT_TTL_SECONDS` | durée de conservation d'une lecture de contexte, 0 ou plus | `900` |
| `MCP_CONTEXT_CACHE_BYTES`, `MCP_CONTEXT_TERMS_CACHE_BYTES` | les limites des caches des tables et des termes de glossaire, au moins 1. Chaque limite compte la longueur de la forme JSON des entrées gardées. Le processus en tient environ trois à quatre fois plus en mémoire : dimensionnez le pod en conséquence | `134217728`, `16777216` |
| `MCP_VISIBILITY_TTL_SECONDS` | durée de conservation de ce que Trino a listé pour un appelant, 0 ou plus | `60` |
| `MCP_VISIBILITY_CACHE_BYTES`, `MCP_VISIBILITY_MAX_NAMES` | la limite de ce cache, et le nombre maximal de noms gardés pour un appelant, au moins 1. Chaque entrée compte sa clé comme sa valeur. Mesuré avec des chaînes neuves, le processus en tient de 3,6 à 8 fois plus en mémoire : dimensionnez le pod pour huit fois plus | `33554432`, `10000` |
| `MCP_CONTEXT_REQUIRE_SELECT` | `true` : `describe_table` ne sert le contexte que si Trino valide un SELECT des colonnes qu'il liste. `describe_schema` et les plugins ne sont pas concernés (voir [Contexte d'un catalogue de données](catalog-context.md)) | `false` |
| `MCP_CONTEXT_CANARY` | une table, `catalog.schema.table`, qu'aucun appelant de ce serveur ne doit voir : le contexte n'est servi à un appelant que tant que Trino la lui cache. Son absence déclenche un avertissement quand un fournisseur est chargé | aucune |
| `MCP_CONTEXT_TEXT_CHARS`, `MCP_CONTEXT_RESPONSE_CHARS`, `MCP_CONTEXT_MAX_COLUMNS` | le texte le plus long d'un champ de contexte, le contexte le plus long d'une réponse, et le nombre maximal de colonnes décrites dans une table, au moins 1 | `500`, `60000`, `500` |
| `MCP_VISIBILITY_ENABLED` | supprimé en 0.8 : le filtre par les droits de Trino ne se désactive pas, et `false` est une erreur de démarrage | aucune |

Les variables propres au fournisseur `file` sont dans
[Contexte d'un catalogue de données](catalog-context.md#le-fournisseur-file).
