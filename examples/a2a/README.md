# A2A agents

Register this under **Integrations > A2A Agents**, then add it to an agent's `a2a_agents` list (custom agents only) so it can delegate to it. None of the demo agents uses it. The A2A import doesn't read `tags`, so choose a tag profile in the form.

| File | Agent | Auth |
|---|---|---|
| [`agentforce_employee_assistant.json`](agentforce_employee_assistant.json) | A Salesforce Agentforce agent exposed over A2A | OAuth2 client credentials through a Salesforce connected app |

Loom fetches the agent card from `base_url` when you register an agent. If you leave out `name`, the card's name is used.
