# demo_inline_harness

A managed agent: AgentCore runs the agent loop (the harness), so there's no agent code or artifact. With `human_confirmation` on, Loom adds an inline confirmation tool whose description is the `confirmation_policy`. The model calls it before any destructive action, and the user answers in the chat.

## Before you import

- The `loom-authorizer-entraid` authorizer and the `utilities` MCP server.
- The `loom-role-demo` role and the `demo` tag profile.

Managed agents also take `max_tokens` (per model call) and `allowed_tools` from the manifest. `run_limits` (`max_iterations`, `timeout_seconds`, `max_output_tokens`) applies to both agent types; blank values use Loom's defaults, and a caller can only lower them per invocation. The older `max_iterations` key still works. `a2a_agents` applies to custom agents only.

## Try

- Delete all user data for test-user-123.

The agent calls the confirmation tool first and waits for your answer before it calls `delete_user_data`.
