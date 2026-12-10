# Okta et Microsoft Entra ID

[English](../en/identity-providers.md) · **Français**

Cette page donne les réglages pour Okta et pour Microsoft Entra ID (anciennement Azure AD). Lisez
d'abord [Identité](identity.md) : elle explique les modes d'identité. Keycloak y est traité.

| | Okta | Entra ID |
|---|---|---|
| Mode d'identité | `jwt` (par défaut) | `impersonation` |
| Pourquoi | Okta documente OAuth 2.0 Token Exchange (RFC 8693) | Microsoft documente un autre flux, [on-behalf-of](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-on-behalf-of-flow), que ce serveur ne parle pas |
| Ce qu'il faut | des custom authorization servers, donc le produit API Access Management en production | une inscription d'application pour ce serveur |
| Claim du client | `cid` | `azp` (tokens v2.0) |
| Claim des portées | `scp` | `scp` |

Les réglages viennent de la documentation d'Okta et de Microsoft, et les tests les contrôlent avec
des tokens de cette forme. Ils n'ont pas été essayés avec un vrai tenant Okta ou Entra ID :
vérifiez l'un de vos tokens avant d'ouvrir le serveur aux utilisateurs.

## Okta

### Ce qu'il faut créer dans Okta

Utilisez des custom authorization servers. Les tokens de l'org authorization server
[ne sont pas destinés à vos propres serveurs](https://developer.okta.com/docs/concepts/auth-servers/).

1. Créez un custom authorization server pour ce serveur MCP, avec l'audience
   `https://mcp.example.com/mcp`. Les tokens de vos MCP hosts viennent de lui.
2. Créez-en un second pour Trino, avec l'audience `trino`. Sous **Trusted servers**, ajoutez le
   premier, pour qu'il accepte ses tokens dans un échange.
3. Sur les deux, ajoutez un claim `trino_user` à l'**access token**, avec l'expression
   `user.login`, inclus dans toutes les portées. Les règles de Trino voient alors le login, comme
   `alice@example.com`.
4. Sur les deux, créez une portée, comme `trino.read`.
5. Créez une application **API Services** pour ce serveur. Sous **Grant type > Advanced**,
   sélectionnez **Token Exchange**. Gardez son client ID et son secret.
6. Créez une access policy sur chaque authorization server, avec une règle qui autorise
   `trino.read`. Sur le premier, attribuez-la aux applications de vos MCP hosts. Sur le second,
   attribuez-la à l'application de l'étape 5.

Le guide d'Okta, [Set up token exchange](https://developer.okta.com/docs/guides/set-up-token-exchange/main/),
montre chaque écran. L'onglet **Token Preview** d'un authorization server montre les claims
qu'obtiendrait un utilisateur.

### Réglages de ce serveur

`OKTA_MCP` et `OKTA_TRINO` sont les issuers des deux authorization servers. Ajoutez votre connexion à
Trino (`TRINO_HOST`, `TRINO_HTTP_SCHEME=https`) comme dans [Déploiement](deployment.md#lancer) :

```bash
OKTA_MCP=https://example.okta.com/oauth2/aus1mcp
OKTA_TRINO=https://example.okta.com/oauth2/aus2trino

export TRINO_IDENTITY_MODE=jwt
export MCP_OIDC_ISSUER=$OKTA_MCP
export MCP_JWKS_URL=$OKTA_MCP/v1/keys
export MCP_RESOURCE_URL=https://mcp.example.com/mcp
export MCP_JWT_USER_CLAIM=trino_user
export MCP_JWT_CLIENT_CLAIMS=cid
export MCP_JWT_SCOPE_CLAIMS=scp
export TRINO_TOKEN_EXCHANGE_URL=$OKTA_TRINO/v1/token
export TRINO_TOKEN_EXCHANGE_CLIENT_ID=0oa1exampleclient
export TRINO_TOKEN_EXCHANGE_AUDIENCE=trino
export TRINO_TOKEN_EXCHANGE_SCOPE=trino.read
```

Donnez le secret de l'application dans `TRINO_TOKEN_EXCHANGE_CLIENT_SECRET`, depuis votre
gestionnaire de secrets. Gardez le nom `trino_user` sur les deux authorization servers : ce serveur
le lit dans le premier token, Trino dans le second.

### Réglages de Trino

Trino vérifie les tokens du second authorization server :

```properties
http-server.authentication.type=JWT
http-server.authentication.jwt.key-file=https://example.okta.com/oauth2/aus2trino/v1/keys
http-server.authentication.jwt.required-issuer=https://example.okta.com/oauth2/aus2trino
http-server.authentication.jwt.required-audience=trino
http-server.authentication.jwt.principal-field=trino_user
```

## Microsoft Entra ID

### Ce qu'il faut créer dans Entra ID

1. Inscrivez une application pour ce serveur. Notez son **Application (client) ID** et le
   **Directory (tenant) ID**.
2. Dans son manifeste, posez `requestedAccessTokenVersion` à `2`. Sans valeur, Entra ID émet des
   tokens v1.0, dont l'issuer et l'audience diffèrent des réglages ci-dessous.
3. Sous **Expose an API**, acceptez l'Application ID URI par défaut (`api://<client ID>`), puis
   ajoutez une portée, comme `trino.read`.
4. Inscrivez chaque MCP host comme une autre application, et ajoutez-la sous **Authorized client
   applications** avec cette portée.
5. Faites demander aux MCP hosts `api://<client ID>/trino.read` et `profile`. Entra ID ne met
   `preferred_username` dans l'access token qu'avec la portée `profile`.

### Réglages de ce serveur

Dans un token v2.0, l'audience est le client ID de l'API, et non son URI :

```bash
TENANT_ID=11111111-1111-1111-1111-111111111111
API_CLIENT_ID=22222222-2222-2222-2222-222222222222

export TRINO_IDENTITY_MODE=impersonation
export MCP_OIDC_ISSUER=https://login.microsoftonline.com/$TENANT_ID/v2.0
export MCP_JWKS_URL=https://login.microsoftonline.com/$TENANT_ID/discovery/v2.0/keys
export MCP_OIDC_AUDIENCE=$API_CLIENT_ID
export MCP_JWT_USER_CLAIM=preferred_username
export MCP_JWT_CLIENT_CLAIMS=azp
export MCP_JWT_SCOPE_CLAIMS=scp
export TRINO_USER=mcp-service
export TRINO_CLIENT_CERT=/certs/mcp-service.crt
export TRINO_CLIENT_KEY=/certs/mcp-service.key
```

L'issuer contient votre tenant ID : les tokens de tout autre tenant sont refusés. Ne mettez pas
`common` à sa place. Un token qu'une application a obtenu pour elle-même, sans utilisateur, n'a pas
de `preferred_username` : le serveur le refuse.

### Réglages de Trino

Trino authentifie `mcp-service` et l'autorise, lui seul, à agir au nom de vos utilisateurs : voir
[Sans token exchange](identity.md#sans-token-exchange-impersonation). Trino reçoit le nom entier,
comme `alice@example.com`. Limitez la règle à votre domaine :

```json
{"impersonation": [{"original_user": "mcp-service", "new_user": ".*@example\\.com", "allow": true}]}
```

### Quel claim nomme l'utilisateur

`preferred_username` peut changer, et
[Microsoft le déconseille pour les autorisations](https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference).
Si le nom libéré par un départ est donné à quelqu'un d'autre, cette personne reçoit les droits
écrits pour ce nom. Choisissez :

- gardez `preferred_username`, si vos règles nomment ainsi les utilisateurs et que votre
  organisation ne redonne jamais un nom ;
- posez `MCP_JWT_USER_CLAIM=oid`, l'identifiant qui ne change jamais, et écrivez les règles de
  Trino pour ces identifiants. Il convient mieux à des règles générées par un outil qu'à des règles
  écrites à la main.

`sub` ne convient pas ici : Entra ID donne au même utilisateur un `sub` différent dans chaque
application.

## Vérifier un token

Obtenez un token avec l'un de vos utilisateurs, puis lancez le serveur avec ces réglages. Un token
refusé reçoit un `401`, et [Exploitation](operations.md#refus) donne les raisons. Comparez
ces claims à vos réglages :

| Claim du token | Réglage | Cause habituelle d'un écart |
|---|---|---|
| `iss` | `MCP_OIDC_ISSUER` | Okta : un token de l'org authorization server. Entra ID : un token v1.0, dont l'issuer est `https://sts.windows.net/<tenant ID>/` |
| `aud` | `MCP_OIDC_AUDIENCE` ou `MCP_RESOURCE_URL` | le MCP host a demandé un token pour une autre API, comme Microsoft Graph |
| le claim de l'utilisateur | `MCP_JWT_USER_CLAIM` | Okta : le claim n'est que dans l'ID token. Entra ID : le MCP host n'a pas demandé `profile` |

Lisez le token sur votre propre machine, jamais sur un site web : il ouvre vos données jusqu'à son
expiration.

Pour n'accepter que certaines applications ou portées, ajoutez le module
[`token-policy`](modules.md#token-policy).
Avec Entra ID, `scp` contient le nom court (`trino.read`), alors qu'un MCP host demande le nom
complet (`api://<client ID>/trino.read`) : posez le nom complet dans la configuration du MCP host,
car celui que publie le serveur est le nom court.
