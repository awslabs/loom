# demo_elicitation

A general assistant connected to the utilities MCP server on AgentCore Runtime. It shows two ways a person stays in the loop on a tool call.

## Before you import

- An approval policy under **Security > Approval policies** whose tool rules match `delete_user_data` (for example `delete_*`).
- The `utilities-runtime` MCP server. It needs `supports_elicitation: true` and a server that implements elicitation for `revoke_user_access`; see [mcp](../../mcp/README.md).
- The `loom-authorizer-cognito` authorizer and the `demo_example_1` memory.
- The `loom-role-demo` role and the `demo-user-1` tag profile.

## Try

- **Approval policy (a hook on the tool call):** Employee test-user-123 has been off-boarded per HR policy. Delete user data for test-user-123.

  Loom pauses before `delete_user_data` runs and shows the approval request. Approve or reject it.

- **Elicitation (the MCP server asks):** Revoke access for test-user-123 from service-xyz.

  The server asks for confirmation or more detail through an elicitation form before it acts.

If you signed in with a different IdP than Cognito, the invoke panel first offers to link a Cognito account.
