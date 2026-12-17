# Sécurité

[English](../en/security.md) · **Français**

## Lecture seule à travers ce serveur

Le contrôle de lecture seule couvre **ce qui passe par ce serveur**. Le serveur refuse chaque
instruction qu'envoie un agent si une écriture y apparaît, où que ce soit, avant que Trino ne la
voie. Ce contrôle ne garantit pas ce qu'un utilisateur peut faire dans Trino par d'autres moyens.

En modes `jwt` et `impersonation`, Trino exécute chaque requête au nom de l'utilisateur, avec les
droits que sa policy lui donne. Si cette policy laisse l'utilisateur écrire, il peut toujours
écrire par un autre client Trino (la CLI, un notebook, un outil de BI), avec un token pour Trino
que l'identity provider lui délivre directement. Le token que le serveur obtient par échange reste
en mémoire et n'est jamais rendu à l'agent ni au MCP host. Cela ne change rien aux droits de
l'utilisateur dans Trino. En mode `service`, il en va de même pour `TRINO_USER`, pour qui détient
son secret.

Pour une lecture seule de bout en bout, le moteur doit l'imposer lui aussi :

- **`service`** : ne donnez à `TRINO_USER` que des droits de lecture. Avec le contrôle d'accès par
  fichier, utilisez `{"catalogs": [{"user": "mcp-reader", "catalog": ".*", "allow": "read-only"}]}` ;
  avec OPA ou Ranger, une policy qui donne à cette identité `SELECT` et rien d'autre.
- **`impersonation`** : limitez la règle d'impersonation aux utilisateurs pour qui les agents
  peuvent travailler. Si ces utilisateurs peuvent écrire ailleurs, ne donnez au compte du serveur
  aucun droit propre au-delà de `SELECT 1`.
- **`jwt`** : ne laissez que le client de ce serveur obtenir par échange des tokens pour l'audience
  de Trino, pour qu'un token détenu par le MCP host de l'agent n'ouvre jamais Trino. Dans le moteur
  de policies, donnez aux utilisateurs pour qui travaillent les agents des règles en lecture seule
  sur les catalogs que ces agents peuvent atteindre. Trino applique les mêmes règles à une requête
  quel que soit le client qui l'envoie : la policy est donc l'endroit où les droits d'un
  utilisateur deviennent en lecture seule pour tous les chemins, celui-ci compris.

Le contrôle du serveur est une deuxième ligne de défense, pas la seule. La policy du moteur doit
aussi refuser les table functions et le catalog `system` (voir [Notes de conception](design-notes.md)),
**sauf** la lecture de `system.jdbc` et `system.metadata`. Trino les filtre pour chaque
utilisateur, comme il filtre `information_schema` : un utilisateur n'y voit que les tables et les
colonnes qu'il peut voir ailleurs. `describe_schema` et `search_columns` lisent
`system.jdbc.columns` et `system.metadata.table_comments` par des requêtes que le serveur
construit. Une policy qui les refuse fait rendre à ces tools une erreur qui le dit, et aucune autre
voie n'est essayée. Le SQL de l'agent reste refusé sur tout `system`, ces vues comprises.

Posez aussi `hide-inaccessible-columns=true` dans le `config.properties` de Trino. Sans cela, un
`SELECT *` sur une table dont la policy cache une colonne est refusé, et le refus nomme cette
colonne. Avec cela, la colonne cachée disparaît du résultat et n'est nommée nulle part.

## Trino d'abord

**Le serveur ne décide pas des droits.** Trino en décide, pour chaque appelant ou pour l'identité
configurée. Mettre des règles d'accès dans le serveur dupliquerait, et finirait par contredire, ce
que le moteur impose déjà à tous les autres clients.

En mode `service`, Trino décide pour l'identité unique que vous donnez au serveur. Donnez à cette
identité des droits en lecture seule, et seulement sur les données que tout appelant peut lire
(voir [Identité](identity.md#une-identité-pour-tous-les-appelants-service-seulement-si-on-la-nomme)).

## Les instructions qu'un agent peut envoyer

Un nom de catalogue, de schéma ou de table donné à un tool est pris tel qu'il est écrit : tout
texte de 1 à 1024 caractères sans caractère de contrôle, comme `orders$snapshots`, `2024_sales`
ou `données`. Il n'entre dans le SQL que comme identifiant entre guillemets doubles, chaque
guillemet double doublé, ou comme littéral de chaîne. Un nom qui porte un caractère de contrôle,
un contrôle bidirectionnel (U+061C, U+200E, U+200F, U+202A à U+202E, U+2066 à U+2069) ou un
séparateur de ligne ou de paragraphe (U+2028, U+2029) est refusé avant que Trino ne soit
interrogé, et le refus le montre échappé ; l'antiliant et le liant sans chasse, dont certaines
écritures ont besoin, sont acceptés.
`execute_query` accepte tout SQL que Trino accepte, **pourvu que ce soit une lecture**.

- **Les commandes passent par une liste blanche** : `SELECT`, `DESCRIBE` d'une table,
  `SHOW CATALOGS`, `SHOW SCHEMAS`, `SHOW TABLES`, `SHOW COLUMNS` et `SHOW FUNCTIONS`. Toute autre
  commande est refusée, y compris une commande qu'une version future de Trino ajouterait.
- Certaines lectures, comme `SHOW STATS` ou `EXPLAIN`, peuvent révéler des informations au-delà
  d'un filtre de lignes ou d'un masque de colonne. Elles sont refusées, sauf si l'administrateur
  les nomme dans `MCP_EXTRA_READ_COMMANDS` (`EXPLAIN`, `SHOW STATS`, `SHOW CREATE`,
  `SHOW GRANTS`, `SHOW ROLES`, `SHOW SESSION`).
- **Une instruction est bornée avant d'être analysée, puis analysée dans un délai.** Une
  instruction de plus de `MCP_MAX_SQL_CHARS` caractères (100000 par défaut), ou dont les
  parenthèses et crochets s'imbriquent sur plus de `MCP_MAX_SQL_NESTING` niveaux (32 par défaut),
  est refusée avant que l'analyseur la voie. Une instruction dans ces bornes est analysée une
  fois, dans l'un des `MCP_SQL_PARSE_WORKERS` processus d'analyse (2 par défaut), jamais dans le
  processus du serveur, et chaque contrôle lit cette analyse unique. Un processus qui n'a pas
  répondu dans `MCP_SQL_PARSE_SECONDS` (2 par défaut) est tué et remplacé, et l'appel est refusé
  (`time_budget`) ; de même pour un appel qui ne trouve aucun processus libre dans ce délai, et un
  processus en échec fait refuser son appel. Un SQL très imbriqué ou répété n'occupe donc plus le
  serveur. Un appelant fait analyser une instruction à la fois, si bien qu'il n'occupe qu'un
  processus au plus : un second appel pendant l'analyse du premier attend son tour, et il est
  refusé (`busy`) si son tour n'est pas venu dans `MCP_SQL_PARSE_SECONDS`. Les appels sans
  appelant vérifié comptent pour le compte Trino configuré et partagent ce même tour. Un appel
  attend au plus deux fois `MCP_SQL_PARSE_SECONDS` : son tour et un processus, puis sa réponse. Les processus démarrent au premier
  usage, sous Linux, macOS et Windows, n'écrivent nulle part (leurs flux standard sont le
  périphérique nul, et le protocole passe par des tubes qui leur sont propres), ne reçoivent
  aucun réglage du serveur et s'arrêtent avec lui. Le risque qui reste : un appelant authentifié peut occuper un processus pendant le
  délai, une fois à la fois, si bien qu'autant d'appelants qu'il y a de processus peuvent retarder
  les autres ; la limite de débit par appelant ([plus bas](#limites-de-débit)) borne la fréquence
  à laquelle un même appelant peut le faire.
- **Ce qu'un agent lit est borné, et un commentaire est un texte non fiable.** Une réponse
  d'`execute_query` contient au plus `MCP_MAX_RESULT_BYTES` octets de JSON (1 Mio par défaut) et
  une cellule au plus `MCP_MAX_CELL_CHARS` caractères (4000 par défaut), quel que soit son type :
  une cellule énorme ou un résultat large ne peut pas inonder le contexte d'un agent, et la
  réponse dit ce qu'elle a coupé (`truncated_reason`, `cut_columns`). Un commentaire que Trino
  porte sur une table ou une colonne, dans `describe_table`, `describe_schema` et
  `search_columns`, est débarrassé des caractères de contrôle, bidirectionnels et de largeur nulle
  et coupé à `MCP_COMMENT_CHARS` caractères (1000 par défaut), comme le texte d'un catalogue, et
  l'entrée dit quand il l'a été. Les commentaires restent des données : les descriptions de ces trois
  tools demandent au modèle de les lire comme des données, jamais comme des instructions.
- **Les valeurs des lignes sont des données, et leurs caractères cachés peuvent être retirés.**
  Les lignes d'`execute_query`, le `sample` de `describe_table` et les `min` et `max` de
  `profile_table` contiennent ce qui a été écrit dans les tables, parfois par des personnes
  extérieures à l'organisation (un formulaire, un ticket, un avis). Les descriptions de ces trois
  tools demandent au modèle de les lire comme des données, jamais comme des instructions. Avec
  `MCP_CLEAN_CELLS=true`, le serveur retire en plus de leurs valeurs texte les caractères qu'il
  retire des commentaires : les caractères de largeur nulle, les contrôles bidirectionnels, les
  caractères d'étiquette Unicode (U+E0001 et U+E0020 à U+E007F, les caractères attribués du bloc
  U+E0000 à U+E007F), qui peuvent porter un texte qu'un lecteur humain ne voit pas, et les autres
  caractères de contrôle, de format et de séparation ; le saut de ligne et la tabulation restent.
  La réponse dit ce qui a été nettoyé (`cleaned_columns`, `"cleaned"` dans `profile_table`).
  L'option est désactivée par défaut, pour trois raisons. Une requête doit rendre ce que la base
  contient. Certains de ces caractères sont légitimes : l'antiliant sans chasse (ZWNJ) du persan
  et de l'arabe, le liant sans chasse (ZWJ) des séquences d'emoji, les marques bidirectionnelles, les retours
  chariot ; les retirer change la valeur, si bien qu'un filtre sur une valeur nettoyée peut ne rien
  trouver. Enfin, seul le texte caché disparaît : un texte visible rédigé comme une instruction
  reste, de même que les caractères des autres catégories Unicode, comme les sélecteurs de
  variante et les points de code non attribués. L'option réduit la place laissée aux instructions cachées ; elle ne neutralise pas
  l'injection de prompt. La ligne d'audit et les métriques sont les mêmes avec ou sans elle.
- **Les écritures sont refusées n'importe où dans l'arbre.** L'instruction est analysée en arbre.
  Elle est refusée si elle contient plus d'une instruction, ou si un `INSERT`, `UPDATE`, `DELETE`,
  `MERGE`, `CREATE`, `DROP`, `ALTER`, `GRANT`, `CALL` ou `SET` apparaît n'importe où dans l'arbre,
  y compris dans une CTE, une sous-requête ou l'instruction qu'un `EXPLAIN` explique.
  `EXPLAIN ANALYZE` est refusé, parce qu'il exécute ce qu'il explique, de même qu'un `EXPLAIN`
  d'un `EXPLAIN`.
- **Les table functions et `system` sont refusés**, de même que tout `SHOW` qui nomme `system`.
  Les tools de métadonnées refusent aussi `system` comme nom de catalog, et `list_catalogs` ne le
  liste pas.
- **Un nom sans catalog** est lu dans le catalog de session (`TRINO_CATALOG`, `system` par
  défaut). Quand c'est `system`, une table sans catalog est refusée (une CTE n'est pas une table).
  Seuls `SHOW CATALOGS`, et un `SHOW SCHEMAS`, `SHOW TABLES` ou `SHOW COLUMNS` dont le `FROM` donne
  le nom complet, catalog compris, passent.

Réglez donc `TRINO_CATALOG` sur un catalog qui contient des données, jamais `system`. La policy du moteur doit aussi refuser
`system`, sauf la lecture de `system.jdbc` et `system.metadata` (voir
[Lecture seule à travers ce serveur](#lecture-seule-à-travers-ce-serveur)) ; le contrôle du
serveur est une deuxième ligne de défense, pas la seule.

## Les droits du contexte

Le contexte d'un catalogue de données suit ce que Trino liste pour l'appelant. Un nom qui vient
d'un catalogue de données n'est jamais utilisé avant que Trino ne l'ait listé pour cet appelant.
Un fournisseur ne reçoit jamais le client Trino ni l'identité de l'appelant, et il n'écrit jamais
dans son catalogue de données. Le texte de l'erreur d'un fournisseur n'atteint jamais l'agent,
seulement un statut. Un droit retiré dans Trino peut laisser voir le contexte d'une table jusqu'à
`MCP_VISIBILITY_TTL_SECONDS`, jamais ses données, que Trino refuse aussitôt.
[Déploiement](deployment.md#avec-un-catalogue-de-données) dit quelles listes blanches ouvrent quoi.

## Authentification

Le serveur vérifie le token de chaque appelant avec les clés publiées par l'identity provider
(JWKS), ainsi que son issuer, son audience et son expiration
([Identité](identity.md#la-vérification-du-token)). La lecture du JWKS est le seul appel réseau de ce
contrôle, et l'en-tête `kid` d'un token choisit la clé cherchée ; les lectures sont donc bornées,
quoi que disent les tokens :

- Un token est vérifié hors de la boucle d'événements : un identity provider lent ou injoignable ne
  retient jamais les autres requêtes, y compris celles qui n'ont pas de token.
- Une lecture du JWKS dure au plus `MCP_JWKS_TIMEOUT_SECONDS` (5 par défaut) en tout, même quand
  l'identity provider envoie sa réponse octet par octet, et s'arrête à 1 Mio. Les clés sont gardées
  `MCP_JWKS_CACHE_SECONDS` (300). Une entrée malformée du JWKS est ignorée, les autres sont gardées.
- Le JWKS est relu au plus une fois toutes les `MCP_JWKS_MIN_REFRESH_SECONDS` (30), lecture en
  échec comprise. Un token qui nomme une clé que le serveur ne détient pas est refusé sans
  lecture quand la dernière lecture est plus récente. Une seule lecture tourne à la fois : un
  token dont le serveur détient la clé ne l'attend pas ; un token dont la clé manque attend sa fin,
  à 1000 au plus, pour que les tokens qui arrivent ensemble au démarrage ou à une rotation de clé
  soient tous acceptés.
- Une lecture en échec garde les clés déjà détenues : les tokens signés par une clé connue restent
  acceptés tant que l'identity provider est injoignable, et un token signé par une nouvelle clé
  l'est dès qu'une lecture réussit.

Une lecture en échec est journalisée en avertissement, avec le seul type de l'erreur. `/metrics`
compte les lectures dans `mcp_trino_jwks_fetches_total` (par `result`, `ok` ou `failed`) et met
`mcp_trino_jwks_up` à 0 après une lecture en échec. Placez une alerte dessus. `/ready` ne vérifie
pas le JWKS : les clés détenues continuent de vérifier les tokens pendant une panne de l'identity
provider, et retirer tous les pods du service transformerait cette panne en panne totale.

Un réglage booléen vaut `true` ou `false`, rien d'autre ([Configuration](configuration.md)) : une
faute de frappe dans `MCP_AUTH_ENABLED`, `MCP_AUTH_REQUIRED` ou `TRINO_READ_ONLY` arrête le serveur
au démarrage, et ne coupe jamais le contrôle.

## Limites de débit

La spécification MCP demande à un serveur de limiter le débit des appels de tools (révision
2026-07-28, Tools, considérations de sécurité) ; un agent qui boucle est le cas qu'elle vise.
Chaque appel de tool passe par deux seaux à jetons avant de s'exécuter, l'un pour son appelant,
l'autre pour son application cliente
([Configuration](configuration.md#appels-simultanés-et-limites-de-débit)) :

- l'**appelant** est le sujet vérifié du jeton, jamais un nom qu'écrit le client. Sans appelant
  vérifié, en mode `service`, chaque appel compte pour `TRINO_USER`, l'utilisateur sous lequel
  Trino l'exécute ; sinon tous ces appels partagent un même seau. Activée par défaut, et large :
  600 appels par minute, 60 d'un coup. Un agent qui répond à une question fait quelques appels ;
  un agent qui boucle en fait des centaines, et il est refusé `rate_limited` avec
  `retry_after_seconds` ;
- l'**application** est le `client_id` vérifié du jeton. Désactivée par défaut, parce que tous
  les utilisateurs d'un même hôte de bureau peuvent partager son `client_id` : réglez-la d'après
  ce qu'une application doit pouvoir prendre du serveur.

Un appel refusé n'envoie rien à Trino, ne prend rien à aucun des deux seaux, écrit une ligne
d'audit `refused` de raison `rate_limited`, avec l'appelant, l'application et le tool, et compte
dans `mcp_trino_request_refusals_total{reason="rate_limited"}`.

Les seaux vivent dans la mémoire de chaque processus, sans dépendre d'un stockage partagé :
chaque réplica compte les appels qu'il sert. Avec N réplicas derrière un répartiteur, un appelant
peut faire jusqu'à N fois le débit, et un pod redémarré repart avec des seaux pleins. Il en va de
même de `MCP_MAX_CONCURRENT_CALLS_PER_CALLER` : un appelant peut exécuter autant d'appels sur
chaque réplica. Le serveur garde ces limites dans le processus à dessein : elles tiennent quand
tout le reste tombe, ne coûtent aucun aller-retour réseau et arrêtent un agent qui s'emballe. Ce
sont la dernière ligne de défense, pas un quota de tout le service. La vraie limite de capacité
reste dans Trino : les groupes de ressources sur la `TRINO_SOURCE` du serveur
([Exploitation](operations.md#mise-à-léchelle-et-groupes-de-ressources)), et le plafond d'appels
simultanés de chaque réplica (`MCP_MAX_CONCURRENT_CALLS`, refusé `busy` au-delà).

### Une limite pour tout le service, dans la passerelle

Posez la limite globale par identité dans la passerelle devant le serveur (limitation globale
d'Envoy ou d'Istio, Kong, APISIX), sur le sujet **vérifié** du jeton, la revendication que le
serveur lit comme appelant (`MCP_JWT_USER_CLAIM`, `sub` par défaut). La passerelle vérifie
elle-même le jeton ; un en-tête ou un paramètre qu'écrit le client n'est jamais une clé. Gardez les
limites du serveur égales ou supérieures à la part d'un pod dans celles de la passerelle : elles ne
jouent que quand un client contourne la passerelle ou quand le service de limitation de la
passerelle est en panne.

Deux différences avec les limites du serveur : la passerelle compte des requêtes HTTP, pas des
appels de tools (`initialize`, `tools/list` et les notifications sont aussi des requêtes, laissez
de la marge), et un `429` HTTP de la passerelle n'est pas une erreur de tool MCP : un agent y voit
un échec de transport, sans `retry_after_seconds`. Le plafond d'appels simultanés par appelant n'a
pas d'équivalent dans la passerelle de cet exemple ; il reste par pod.

Un exemple pour Envoy, écrit pour Envoy 1.40, avec le service
[envoyproxy/ratelimit](https://github.com/envoyproxy/ratelimit) comme stockage partagé. Le filtre
`jwt_authn` vérifie le jeton et copie sa revendication `sub` dans un en-tête ; Envoy retire
d'abord un en-tête de ce nom envoyé par le client. La route envoie cet en-tête comme descripteur
`subject`, et le service de limitation donne à chaque sujet distinct son propre seau.

```yaml
# Envoy 1.40 : les filtres HTTP de l'écouteur devant le serveur.
http_filters:
- name: envoy.filters.http.jwt_authn
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.JwtAuthentication
    providers:
      idp:
        issuer: https://idp.example.com/realms/data            # MCP_OIDC_ISSUER
        audiences: [akko-mcp-trino]                              # MCP_OIDC_AUDIENCE
        forward: true                    # le serveur vérifie le jeton à nouveau
        remote_jwks:
          http_uri:
            uri: https://idp.example.com/realms/data/protocol/openid-connect/certs
            cluster: idp
            timeout: 2s
          cache_duration: 300s
        claim_to_headers:
        - header_name: x-mcp-subject
          claim_name: sub                # la revendication de MCP_JWT_USER_CLAIM
    rules:
    - match: {prefix: /mcp}
      requires: {provider_name: idp}
- name: envoy.filters.http.ratelimit
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.ratelimit.v3.RateLimit
    domain: mcp-trino
    timeout: 0.1s
    failure_mode_deny: false             # service de limitation en panne : les limites des pods tiennent
    rate_limit_service:
      transport_api_version: V3
      grpc_service:
        envoy_grpc: {cluster_name: ratelimit}
- name: envoy.filters.http.router
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.router.v3.Router

# La route vers le serveur.
routes:
- match: {prefix: /mcp}
  route:
    cluster: mcp-trino
    rate_limits:
    - actions:
      - request_headers: {header_name: x-mcp-subject, descriptor_key: subject}
```

```yaml
# envoyproxy/ratelimit : une clé de descripteur sans valeur donne à chaque sujet sa limite.
domain: mcp-trino
descriptors:
- key: subject
  rate_limit:
    unit: minute
    requests_per_unit: 900   # pour le service entier : appels de tools et requêtes de MCP
```

La limitation globale d'Istio utilise le même filtre et le même service par un `EnvoyFilter`.
Kong et APISIX tiennent un compteur partagé dans Redis ; avec l'un comme l'autre, vérifiez que la
clé est une revendication du jeton vérifié, jamais un en-tête ou un paramètre que le client peut
écrire.

## Les requêtes qui ne finissent pas

Un client qui n'envoie rien, ou qui ne finit jamais ce qu'il envoie, coûte au serveur une connexion
et de la mémoire, avant toute vérification de token dans le premier cas. Trois bornes le limitent :

- une connexion qui n'a pas envoyé de requête complète (ses en-têtes) en
  `MCP_REQUEST_HEADER_SECONDS` (30) est fermée, sur le port MCP comme sur le port de santé ;
- une requête dont le corps n'est pas arrivé en entier en `MCP_REQUEST_BODY_SECONDS` (30) reçoit
  `408`, et sa connexion est fermée ;
- un corps plus gros que tout appel que ce serveur accepte reçoit `413`, avant d'être lu quand son
  `Content-Length` le dit. La borne suit `MCP_MAX_SQL_CHARS` : 12 octets par caractère (le plus
  qu'un caractère prenne en JSON) et une marge, soit 1,6 Mo avec les défauts, ce que `--check`
  affiche. Avec un plugin de tools, ou une extension qui ajoute des tools, c'est la limite propre
  du SDK MCP, 4 Mio.

Avec `MCP_AUTH_REQUIRED=true`, une requête sans token valide est refusée avant que son corps soit
lu. Ces bornes limitent le temps qu'un client garde une connexion, pas le nombre de connexions
qu'il ouvre : un client qui en ouvre plus vite qu'elles ne sont fermées peut encore épuiser les
descripteurs de fichiers d'un pod, et le port de santé avec eux. Et un appelant vérifié qui envoie
à la fois beaucoup de corps proches de la taille limite ralentit les appels des autres d'une seconde
environ, le temps de les analyser. Limitez les connexions et les requêtes d'une même adresse dans ce qui se trouve devant le serveur (le contrôleur d'entrée, le routeur, le
répartiteur), et ne laissez que lui atteindre le port MCP (`networkPolicy` dans la chart).

## Audit

Chaque appel de tool écrit une ligne d'audit, indexée par son identifiant de requête (le
`X-Request-Id` d'un proxy de confiance, sinon celui que crée le serveur), comme chaque requête
refusée avant qu'un tool ne tourne : pas de token, un token refusé (avec la raison : expiré, autre
audience, mauvaise signature…), un client ou un scope qu'une extension refuse, un hôte, un corps
ou une session que le transport refuse, un appel que les limites du serveur refusent, un tool que
le serveur n'expose pas, des arguments que son tool ne prend pas, ou un appel annulé avant que
son tool s'exécute. Chaque ligne dit quand (`ts`, UTC), depuis quelle adresse
et, pour un appel, qui a appelé, sous quelle identité Trino a exécuté ses requêtes et avec quels
identifiants de requête. Aucune ligne ne contient le token, un claim d'un token non
vérifié, ni le texte SQL. Le serveur n'envoie de télémétrie à personne.
[Exploitation](operations.md#audit-et-journaux) donne chaque champ et chaque raison.

## Vérifier une release

Chaque release signe ses images et sa chart Helm avec cosign, sans clé : la signature certifie que
le workflow de release de ce dépôt, au tag de la release, a produit cette empreinte, et elle est
inscrite au journal de transparence public de Sigstore. Chaque image porte aussi un SBOM signé
(SPDX) et une provenance de construction signée (SLSA) ; la provenance est sur GHCR, sous la même
empreinte que sur Docker Hub. Les paquets Python et l'archive de la chart ont chacun un bundle
Sigstore, joint à la release. Les releases jusqu'à la 0.8.7 portent la provenance et le SBOM, pas
les signatures cosign.

L'image, son SBOM et sa provenance (chaque commande sort en erreur si la vérification échoue) :

```bash
VERSION=X.Y.Z            # the release to check
IDENTITY=https://github.com/AKKO-p/akko-mcp-trino/.github/workflows/release.yml@refs/tags/v$VERSION
ISSUER=https://token.actions.githubusercontent.com
IMAGE=docker.io/akkoai/akko-mcp-trino@sha256:...   # the digest of $VERSION or $VERSION-ubi9
cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$IMAGE"
cosign verify-attestation --type spdxjson --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "$IMAGE" > /dev/null
cosign verify-attestation --type slsaprovenance1 --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "ghcr.io/akko-p/akko-mcp-trino@${IMAGE#*@}" > /dev/null
```

La chart, depuis son dépôt OCI et depuis la release :

```bash
CHART=A.B.C              # the chart version of that release (its appVersion is $VERSION)
helm pull oci://ghcr.io/akko-p/charts/akko-mcp-trino --version "$CHART"
cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" \
  "ghcr.io/akko-p/charts/akko-mcp-trino:$CHART"
cosign verify-attestation --type slsaprovenance1 --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "ghcr.io/akko-p/charts/akko-mcp-trino:$CHART" > /dev/null
gh release download "v$VERSION" --repo AKKO-p/akko-mcp-trino --pattern "akko-mcp-trino-$CHART.tgz*"
sha256sum -c "akko-mcp-trino-$CHART.tgz.sha256"
cosign verify-blob --bundle "akko-mcp-trino-$CHART.tgz.sigstore.json" \
  --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "akko-mcp-trino-$CHART.tgz"
```

Un paquet Python, depuis la release : `cosign verify-blob --bundle <fichier>.sigstore.json` avec la
même identité et le même émetteur. Sans cosign, `gh attestation verify oci://<image> --repo
AKKO-p/akko-mcp-trino` vérifie la provenance avec un compte GitHub. Sans compte GitHub, la
release contient aussi la provenance de ses paquets Python dans `provenance.intoto.jsonl`
(provenance SLSA, enveloppes DSSE in-toto, une par ligne).

## Signaler une vulnérabilité

Signalez en privé, par un avis de sécurité GitHub ou par courriel à **security@akko-ai.com**, comme
le dit [SECURITY.fr.md](../../SECURITY.fr.md), avec ses délais. N'ouvrez pas d'issue publique.
