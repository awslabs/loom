# Security: roles, identity providers and authorizers

## Roles

Loom can't create IAM roles. Every role comes from a CloudFormation stack in `shared/`, and you register it in Loom under **Security > IAM roles** (see [DEPLOYMENT.md](../../DEPLOYMENT.md)). The examples use two:

| Role | Created by | Used for |
|---|---|---|
| `loom-role-demo` | `make role` in `shared/` | the execution role of every `demo_*` agent |
| `loom-ci-role-demo` | `make ci-role` in `shared/` | the Code Interpreter sandbox identity for `demo_code_interpreter` |

Both take their suffix from `P_AGENT_NAME` in `shared/etc/environment.sh`, so set `P_AGENT_NAME=demo` first.

When you register them, tag them into the `demo` group: a deploy that names a role outside your groups is rejected.

## Identity providers

An identity provider is what users sign in to Loom with (**Security > Identity providers**). Import one of these and fill in your own values:

- [`idp_okta.json`](idp_okta.json): a confidential client on an Okta custom authorization server. Groups come from the `groups` claim.
- [`idp_entra_id.json`](idp_entra_id.json): a public client (PKCE) for an Entra ID app registration. Groups come from the `roles` claim (app roles), and `group_mappings` maps each app role ID to a Loom group.

Both files import as `inactive`, so importing one doesn't change how anyone signs in. Once the IdP side is set up, select **Activate** on the provider. Only one provider is active at a time: activating one deactivates the current one and signs you out, so you sign back in through the new provider. Set up the IdP side and its group mappings first, or you can lock yourself out.

## Authorizers

An authorizer is the inbound JWT check on an agent's AgentCore runtime (**Security > Authorizers**). Each demo agent names one:

| Authorizer | File | Used by |
|---|---|---|
| `loom-authorizer-cognito` | [`authorizer_cognito.json`](authorizer_cognito.json) | `demo_elicitation` |
| `loom-authorizer-okta` | [`authorizer_okta.json`](authorizer_okta.json) | `demo_obo_okta`, `demo_skills` |
| `loom-authorizer-entraid` | [`authorizer_entra_id.json`](authorizer_entra_id.json) | `demo_obo_entraid`, `demo_inline_harness` |

- **Cognito:** `make cognito` in `shared/` creates the user pool with a machine-to-machine client and a user client. Put the pool ID in `pool_id` (Loom fills in the discovery URL) and both client IDs in `allowed_clients`.
- **Okta:** `allowed_audience` is the authorization server's audience (`loom` here).
- **Entra ID:** this uses the v1.0 discovery document, whose access tokens carry `api://<client-id>` as the audience.
- **Linking:** `user_client_id` and `user_redirect_uri` let a user who signed in with a different IdP link an account for this authorizer. The redirect URI is Loom's `/oauth/link-callback` page, so use your Loom URL in place of `http://localhost:5173`.

The authorizer import requires `tags` to be a tag profile name. The examples use `demo`.

## On-behalf-of (OBO) app registrations

`demo_obo_okta` and `demo_obo_entraid` exchange the signed-in user's token for one the MCP server accepts, and the MCP server exchanges it again for a downstream API (the "double hop"). That takes three registrations at the IdP:

| Registration | Role | Scope it exposes |
|---|---|---|
| Loom client | What users sign in with (PKCE). It also has a client secret, which Loom uses only for the token exchange. | Okta: `login`. Entra ID: `api://<entra-loom-client-id>/login` |
| MCP server | The audience of the first exchange | `mcp:invoke` |
| Downstream API | The audience of the second exchange, made by the MCP server | `time:read` |

**Okta.** On one custom authorization server (audience `loom`):
- The Loom client is a native app with the authorization code, refresh token and token exchange grants.
- The MCP server and the downstream API are API services apps with the client credentials and token exchange grants.
- Two access policy rules: one for sign-in (client credentials, authorization code, device authorization) and one for the exchange (client credentials, token exchange), limited to users in `t-admin` or `t-user`.
- The MCP registration uses `TOKEN_EXCHANGE` with `oauth2_audience` set to the authorization server's audience.

**Entra ID.**
- The Loom client registration exposes the `login` scope and defines the app roles that `group_mappings` maps to Loom groups.
- It has delegated permission to the MCP server's `mcp:invoke`. The MCP server's registration has delegated permission to the downstream API's `time:read`.
- Each exposed API lists the calling client as an authorized client application.
- The MCP registration uses `JWT_AUTHORIZATION_GRANT`.
