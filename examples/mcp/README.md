# MCP servers

Register these under **Integrations > MCP Servers**. The MCP import doesn't read `tags`, so choose a tag profile (`demo`) in the form after you apply the JSON.

| File | Server | Auth | Used by |
|---|---|---|---|
| [`exa_web_search.json`](exa_web_search.json) | [Exa](https://exa.ai)'s hosted MCP server | API key | none of the demo agents; attach it to any agent for web search |
| [`utilities.json`](utilities.json) | The utilities server behind an AgentCore Gateway | OAuth2, machine-to-machine | `demo_code_interpreter`, `demo_skills`, `demo_inline_harness` |
| [`utilities_runtime.json`](utilities_runtime.json) | The utilities server called directly on AgentCore Runtime, which allows elicitation | OAuth2, machine-to-machine | `demo_elicitation` |
| [`utilities_obo_entraid.json`](utilities_obo_entraid.json) | The utilities server on AgentCore Runtime, behind an Entra ID authorizer | OAuth2, on-behalf-of (`JWT_AUTHORIZATION_GRANT`) | `demo_obo_entraid` |
| [`utilities_obo_okta.json`](utilities_obo_okta.json) | The utilities server on AgentCore Runtime, behind an Okta authorizer | OAuth2, on-behalf-of (`TOKEN_EXCHANGE`) | `demo_obo_okta` |

## The utilities server

The utilities server isn't part of Loom. Any MCP server with these tools works with the demo agents' prompts:

| Tool | Used by |
|---|---|
| `delete_user_data` | `demo_inline_harness`, `demo_elicitation`: a destructive tool for the approval demos |
| `revoke_user_access` | `demo_elicitation`: asks the user for input through MCP elicitation before it acts |
| `get_weather`, `geocode_location` | `demo_obo_*`: the single-hop on-behalf-of call |
| `get_current_time` | `demo_obo_*`: the double hop, where the MCP server exchanges the user's token again to call a downstream API |
| `web_search`, `fetch_webpage`, `calculate_math` and similar | general-purpose tools for the other agents |

Notes:
- The `oauth2_scopes` values are the resource-server scopes your server's IdP defines. The examples show a Cognito resource server named `utilities` with a read and a write scope per tool. Use whatever scopes your server requires.
- Least privilege: the examples request every tool's read and write scope, including `delete_user_data:write`, so all the demos work from one connection. For real use, request only the scopes your agents need, and register a separate connection with narrower scopes when an agent shouldn't reach the destructive tools.
- The direct-runtime `endpoint_url` is the AgentCore invocation URL for the MCP server's runtime, with its ARN URL-encoded.
- `supports_elicitation: true` tells Loom the server can ask the user for input mid-call. The demo uses it only on the direct runtime connections; the gateway connection in `utilities.json` has it off.
