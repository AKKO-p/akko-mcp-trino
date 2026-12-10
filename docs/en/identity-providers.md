# Okta and Microsoft Entra ID

**English** · [Français](../fr/identity-providers.md)

This page gives the settings for Okta and for Microsoft Entra ID (formerly Azure AD). Read
[Identity](identity.md) first: it explains the identity modes. Keycloak is covered there.

| | Okta | Entra ID |
|---|---|---|
| Identity mode | `jwt` (the default) | `impersonation` |
| Why | Okta documents OAuth 2.0 Token Exchange (RFC 8693) | Microsoft documents another flow, [on-behalf-of](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-on-behalf-of-flow), which this server does not speak |
| What you need | custom authorization servers, so the API Access Management product in production | one app registration for this server |
| Client claim | `cid` | `azp` (v2.0 tokens) |
| Scope claim | `scp` | `scp` |

The settings come from the documentation of Okta and Microsoft, and the tests check them against
tokens of that shape. They have not been run against a live Okta or Entra ID tenant: check one of
your own tokens before you open the server to users.

## Okta

### What to create in Okta

Use custom authorization servers. The tokens of the org authorization server are
[not meant for your own servers](https://developer.okta.com/docs/concepts/auth-servers/).

1. Create a custom authorization server for this MCP server, with the audience
   `https://mcp.example.com/mcp`. The tokens of your MCP hosts come from it.
2. Create a second one for Trino, with the audience `trino`. Under **Trusted servers**, add the
   first one, so that it accepts the first one's tokens in an exchange.
3. On both, add a claim `trino_user` to the **access token**, with the expression `user.login` and
   included in any scope. Trino's rules then see the login, such as `alice@example.com`.
4. On both, create a scope, such as `trino.read`.
5. Create an **API Services** app for this server. Under **Grant type > Advanced**, select
   **Token Exchange**. Keep its client ID and its secret.
6. Create an access policy on each authorization server, with a rule that allows `trino.read`. On
   the first one, assign it to the apps of your MCP hosts. On the second one, assign it to the app
   of step 5.

Okta's guide, [Set up token exchange](https://developer.okta.com/docs/guides/set-up-token-exchange/main/),
shows each screen. The **Token Preview** tab of an authorization server shows the claims a user
would get.

### Settings of this server

`OKTA_MCP` and `OKTA_TRINO` are the issuers of the two authorization servers. Add your connection to
Trino (`TRINO_HOST`, `TRINO_HTTP_SCHEME=https`) as in [Deployment](deployment.md#run):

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

Give the secret of the app in `TRINO_TOKEN_EXCHANGE_CLIENT_SECRET`, from your secret manager. Keep
`trino_user` as the name on both authorization servers: this server reads it in the first token,
Trino in the second.

### Settings of Trino

Trino verifies the tokens of the second authorization server:

```properties
http-server.authentication.type=JWT
http-server.authentication.jwt.key-file=https://example.okta.com/oauth2/aus2trino/v1/keys
http-server.authentication.jwt.required-issuer=https://example.okta.com/oauth2/aus2trino
http-server.authentication.jwt.required-audience=trino
http-server.authentication.jwt.principal-field=trino_user
```

## Microsoft Entra ID

### What to create in Entra ID

1. Register an application for this server. Note its **Application (client) ID** and the
   **Directory (tenant) ID**.
2. In its manifest, set `requestedAccessTokenVersion` to `2`. Left empty, Entra ID issues v1.0
   tokens, whose issuer and audience differ from the settings below.
3. Under **Expose an API**, accept the default Application ID URI (`api://<client ID>`), then add
   a scope, such as `trino.read`.
4. Register each MCP host as another application, and add it under **Authorized client
   applications** with that scope.
5. Have the hosts ask for `api://<client ID>/trino.read` and `profile`. Entra ID puts
   `preferred_username` in the access token only with the `profile` scope.

### Settings of this server

In a v2.0 token, the audience is the client ID of the API, not its URI:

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

The issuer holds your tenant ID, so the tokens of any other tenant are refused. Do not use
`common` in its place. A token an application got for itself, without a user, has no
`preferred_username`: the server refuses it.

### Settings of Trino

Trino authenticates `mcp-service` and allows it, and only it, to act as your users: see
[Without token exchange](identity.md#without-token-exchange-impersonation). Trino receives the
whole name, such as `alice@example.com`. Limit the rule to your domain:

```json
{"impersonation": [{"original_user": "mcp-service", "new_user": ".*@example\\.com", "allow": true}]}
```

### Which claim names the user

`preferred_username` can change, and
[Microsoft advises against it for authorization](https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference).
If a name freed by someone who left is given to someone else, that person gets the rights written
for it. Choose one of these:

- keep `preferred_username`, if your rules name users that way and your organization never gives a
  name to someone else;
- set `MCP_JWT_USER_CLAIM=oid`, the identifier that never changes, and write Trino's rules for
  those identifiers. It suits rules generated by a tool better than rules written by hand.

`sub` does not work here: Entra ID gives the same user a different `sub` in each application.

## Check a token

Get a token as one of your users, then start the server with these settings. A refused token gets
a `401`, and [Operations](operations.md#refusals) lists the reasons. Compare these claims with
your settings:

| Claim of the token | Setting | Usual cause of a difference |
|---|---|---|
| `iss` | `MCP_OIDC_ISSUER` | Okta: a token of the org authorization server. Entra ID: a v1.0 token, whose issuer is `https://sts.windows.net/<tenant ID>/` |
| `aud` | `MCP_OIDC_AUDIENCE` or `MCP_RESOURCE_URL` | the host asked for a token for another API, such as Microsoft Graph |
| the user claim | `MCP_JWT_USER_CLAIM` | Okta: the claim is on the ID token only. Entra ID: the host did not ask for `profile` |

Read the token on your own machine, never on a website: it opens your data until it expires.

To accept only some applications or scopes, add the [`token-policy`](modules.md#token-policy)
module.
With Entra ID, `scp` holds the short name (`trino.read`), while a host asks for the full one
(`api://<client ID>/trino.read`): set the full name in the host's configuration, because the one
the server publishes is the short one.
