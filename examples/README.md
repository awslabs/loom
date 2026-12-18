# Examples

These are the demo agents shown in the [Platform Catalog screenshot](../assets/loom_catalog.png), with the resources they depend on. Every file is a JSON manifest you can import into Loom: each create form has a JSON panel (paste or drop a file, then **Apply**), and the agent wizard takes a whole manifest on its first screen.

The examples come from a working demo environment, with every account-specific value replaced:

- `<...>` marks a value you supply, such as `<okta-loom-client-id>` or `<mcp-m2m-client-secret>`. Loom stores secrets in AWS Secrets Manager, so the secret placeholders are where your own client secrets and API keys go.
- `111122223333` is AWS's documentation account ID. Replace it with yours.
- `us-east-1_EXAMPLE`, `vpc-0123456789abcdef0` and similar IDs stand in for resources in your account.

## What's here

| Folder | Contents |
|---|---|
| [`agents/`](agents/) | Seven demo agents. Each folder has a `manifest.json` and a README with its prerequisites and prompts to try. |
| [`tagging/`](tagging/) | Two custom tag definitions and the `demo` and `demo-user-1` tag profiles. |
| [`security/`](security/) | Authorizers and identity providers for Cognito, Okta and Entra ID, and how their app registrations fit together. |
| [`memory/`](memory/) | The `demo_example_1` memory (summary and user-preference strategies). |
| [`mcp/`](mcp/) | MCP server registrations: Exa web search and the `utilities` server the demo agents use. |
| [`a2a/`](a2a/) | An A2A agent registration for a Salesforce Agentforce agent. |
| [`evaluations/`](evaluations/) | Test cases for the Code Interpreter and PDF skill agents. |
| [`settings/`](settings/) | A VPC configuration, for agents that run in `VPC` network mode. |

## Agents

| Agent | Shows | Depends on |
|---|---|---|
| [`demo_code_interpreter`](agents/demo_code_interpreter/) | Code Interpreter: the agent writes and runs Python in a sandbox, then checks its own result | `loom-ci-role-demo`, `utilities`, `demo_example_1` |
| [`demo_skills`](agents/demo_skills/) | An approved skill folded into the system prompt | a `pdf` skill, `loom-authorizer-okta`, `utilities`, `demo_example_1` |
| [`demo_elicitation`](agents/demo_elicitation/) | Tool approval (human-in-the-loop) and MCP elicitation | `loom-authorizer-cognito`, `utilities-runtime`, `demo_example_1` |
| [`demo_obo_entraid`](agents/demo_obo_entraid/) | On-behalf-of token exchange with Entra ID, one and two hops | `loom-authorizer-entraid`, `utilities-obo-entraid`, `demo_example_1` |
| [`demo_obo_okta`](agents/demo_obo_okta/) | On-behalf-of token exchange with Okta, one and two hops | `loom-authorizer-okta`, `utilities-obo-okta`, `demo_example_1` |
| [`demo_inline_harness`](agents/demo_inline_harness/) | A managed (harness) agent with an inline confirmation tool | `loom-authorizer-entraid`, `utilities` |
| [`demo_support_assistant`](agents/demo_support_assistant/) | A Bedrock guardrail: PII masking and blocking, prompt-attack and content filters | a guardrail from `make guardrail`, `demo_example_1` |

Every agent uses the `loom-role-demo` execution role and the `demo` or `demo-user-1` tag profile.

## Setup order

Agent manifests refer to other resources by name, and the import drops a name it can't find, so create the dependencies first:

1. **Tagging** (Settings > Tagging). Create the custom tags, then the tag profiles: a profile keeps only tag keys that already exist. Every resource needs a profile that sets `loom:group`.
2. **Roles** (Security > IAM roles). Deploy `loom-role-demo` and `loom-ci-role-demo` from `shared/` and register them. See [`security/`](security/README.md#roles).
3. **Identity providers and authorizers** (Security). The identity providers import as `inactive`; activate the one you sign in with. See [`security/`](security/).
4. **Memory** (Memory). Import [`memory/demo_example_1.json`](memory/demo_example_1.json).
5. **MCP servers and A2A agents** (Integrations). The MCP and A2A import doesn't read `tags`, so pick a tag profile in the form.
6. **Skills and guardrails**, for `demo_skills` and `demo_support_assistant`. See those agents' READMEs.
7. **Agents** (Agents > Add Agent). Import an agent's `manifest.json`, check the review step, and deploy.
8. **Evaluations** (an agent's Evaluations tab). Import the test cases for that agent.

The agent import fills in the deploy wizard and stops at the review step, so you can see what it resolved before anything is created. A model, role or tag profile it couldn't match shows as a step that still needs input.

## A suggested walkthrough

These agents were built to be shown together:

1. **Activate the Entra ID identity provider and sign in with it.** Ask `demo_inline_harness` to delete user data. The managed agent pauses for confirmation.
2. **Stay signed in.** `demo_elicitation` is protected by the Cognito authorizer, which isn't the IdP you signed in with, so the invoke panel offers to link a Cognito account (an OAuth popup that uses the authorizer's `user_client_id` and `user_redirect_uri`). Once linked, try its approval and elicitation prompts.
3. **Still with Entra ID,** ask `demo_obo_entraid` for the weather (one hop) and the time (two hops) in New York City.
4. **Activate the Okta identity provider, then sign in with Okta** and ask `demo_obo_okta` the same two questions.
