# demo_obo_entraid

A general assistant that calls MCP tools as the signed-in user. Loom exchanges your Entra ID token for one scoped to the MCP server (on-behalf-of, using `JWT_AUTHORIZATION_GRANT`, the Entra ID on-behalf-of flow), so the tools see your identity instead of a shared service account.

## Before you import

- Sign in to Loom with Entra ID. The exchange starts from your sign-in token.
- The Entra ID app registrations described in [security](../../security/README.md#on-behalf-of-obo-app-registrations), and the `loom-authorizer-entraid` authorizer.
- The `utilities-obo-entraid` MCP server and the `demo_example_1` memory.
- The `loom-role-demo` role and the `demo-user-1` tag profile.

## Try

- **Single hop:** What's the weather in New York City?

  Loom exchanges your token for the MCP server, and the weather tool runs as you.

- **Double hop:** What time is it in New York City?

  The MCP server exchanges the token it received again, this time for the downstream API's `time:read` scope.
