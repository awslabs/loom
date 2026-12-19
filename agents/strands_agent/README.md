# Strands Agent for AgentCore Runtime

Pre-built agent code for deployment on Amazon Bedrock AgentCore Runtime, powered by the Strands Agents SDK.

## Overview

This agent is configured entirely via environment variables and/or a JSON configuration file — no user-authored code is generated. Users configure agents through system prompts, behavioral guidelines, and integration settings. Feature flags toggle integrations (MCP tools, A2A agents, memory) at deploy time.

## Directory Structure

```
strands_agent/
├── etc/
│   ├── config.json         # Local development configuration
│   └── environment.sh      # Local env vars (gitignored)
├── src/
│   ├── __init__.py
│   ├── handler.py          # AgentCore Runtime entry point
│   ├── agent.py            # Agent initialization and configuration
│   ├── config.py           # Configuration loading and validation
│   ├── integrations/
│   │   ├── __init__.py
│   │   ├── mcp_client.py   # MCP tool client vending
│   │   ├── a2a_client.py   # A2A agent client vending
│   │   ├── approval.py     # Human-in-the-loop approval hook
│   │   ├── tool_input_display.py # Formats a gated call's input for the reviewer (32 KB limit)
│   │   ├── browser.py           # AgentCore Browser tools
│   │   ├── code_interpreter.py  # AgentCore Code Interpreter tools
│   │   └── memory.py       # AgentCore Memory hooks
│   └── telemetry.py        # OTEL instrumentation setup
├── tests/
│   ├── __init__.py
│   ├── test_config.py
│   ├── test_agent.py
│   ├── test_code_interpreter.py
│   ├── test_handler.py
│   ├── test_telemetry.py
│   ├── test_mcp_client.py
│   ├── test_a2a_client.py
│   └── test_memory.py
├── makefile
├── requirements.in     # Direct dependencies (version ranges)
├── requirements.txt    # Generated: every dependency pinned (make lock)
└── README.md
```

## Configuration

The agent reads configuration from one of two sources (checked in order):

1. `AGENT_CONFIG_JSON` — inline JSON string
2. `AGENT_CONFIG_PATH` — path to a JSON configuration file

### Configuration Schema

```json
{
  "system_prompt": "You are a helpful assistant...",
  "model_id": "us.anthropic.claude-sonnet-4-20250514",
  "integrations": {
    "mcp_servers": [
      {
        "name": "jira",
        "enabled": true,
        "transport": "streamable_http",
        "endpoint_url": "https://mcp.example.com/jira",
        "auth": {
          "type": "oauth2",
          "credential_provider_name": "loom-myagent-mcp-jira",
          "well_known_endpoint": "https://auth.example.com/.well-known/openid-configuration",
          "scopes": "api://default/.default",
          "delegation_mode": "obo",
          "obo_grant_type": "TOKEN_EXCHANGE",
          "audience": "api://my-resource"
        }
      }
    ],
    "a2a_agents": [
      {
        "name": "summarizer",
        "enabled": true,
        "endpoint_url": "https://a2a.example.com/summarizer",
        "auth": {
          "type": "oauth2",
          "well_known_endpoint": "https://auth.example.com/.well-known/openid-configuration",
          "credentials_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/a2a-creds"
        }
      }
    ],
    "memory": {
      "enabled": true
    },
    "code_interpreter": {
      "enabled": true,
      "region": "us-west-2",
      "identifier": ""
    },
    "browser": {
      "enabled": true,
      "region": "us-east-1",
      "identifier": "loom_br_my_agent_EXAMPLE",
      "network_mode": "PUBLIC"
    }
  }
}
```

### System Prompt Injection

The system prompt is resolved with the following precedence:

1. `AGENT_SYSTEM_PROMPT` environment variable (highest priority — injected by the frontend at deploy time)
2. `system_prompt` field in the configuration JSON file

This allows the frontend to pass the user-configured prompt as a deploy-time parameter without modifying the static config file.

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `AGENT_CONFIG_JSON` | Inline configuration JSON string | — |
| `AGENT_CONFIG_PATH` | Path to configuration JSON file (local dev) | — |
| `AGENT_SYSTEM_PROMPT` | System prompt (overrides config file) | — |
| `AGENT_OBSERVABILITY_ENABLED` | Enables ADOT export pipeline | — |
| `OTEL_SERVICE_NAME` | Service name for ADOT telemetry | `loom-agent` |
| `WORKLOAD_IDENTITY_NAME` | Workload identity name for credential providers | `loom-{agent_name}` |
| `MEMORY_STORE_ID` | AgentCore Memory store identifier | — |
| `AWS_REGION` | AWS region | `us-east-1` |
| `LOG_LEVEL` | Logging level | `INFO` |

## Development

### Setup

```bash
make install
```

### Update Dependencies

`requirements.txt` pins every dependency, including transitive ones, so two builds of the same Loom release deploy the same versions. Don't edit it by hand: change `requirements.in`, then regenerate it with:

```bash
make lock
```

The lock resolves for the AgentCore Runtime build target (linux/arm64, Python 3.13). After re-locking, run `make install` and `make test`.

### Run Locally

```bash
source etc/environment.sh
make run
```

### Run Tests

```bash
make test
```

### Build Deployment Artifact

```bash
make build
```

Produces `build/agent.zip` — a self-contained zip deployable to AgentCore Runtime.

## Integrations

### MCP Tool Servers

MCP (Model Context Protocol) tool servers are dynamically loaded from configuration. The agent creates MCP clients at startup for each enabled server. Currently supports `streamable_http` transport.

**Authentication types:**
- `oauth2` — Uses `_OAuth2Auth` httpx handler to exchange workload tokens for downstream access tokens via AgentCore Identity credential providers. Supports two delegation modes:
  - **M2M** (machine-to-machine, default): Uses `oauth2Flow: M2M` for client credentials exchange.
  - **OBO** (on-behalf-of): Uses `oauth2Flow: ON_BEHALF_OF_TOKEN_EXCHANGE` with the user's access token for RFC 8693 token exchange. Supports `TOKEN_EXCHANGE` (Okta and others) and `JWT_AUTHORIZATION_GRANT` (Microsoft Entra ID) grant types.
- `api_key` — Uses `_ApiKeyAuth` httpx handler. Resolves the API key once from AWS Secrets Manager at initialization (not per-request) to avoid throttling. Header injection follows `api_key_header_name` — `Authorization` headers use `Bearer` prefix; all others set the raw key.
- Unauthenticated — no auth handler.

**OBO token exchange flow:**
1. The user's access token is forwarded from the Loom backend to the agent runtime via the invocation payload (`user_access_token` field).
2. The `_OAuth2Auth` handler captures the workload token eagerly at construction time (before the MCP client's background thread starts) to avoid ContextVar propagation issues.
3. On each MCP request, the handler calls `get_resource_oauth2_token` with `oauth2Flow: ON_BEHALF_OF_TOKEN_EXCHANGE` and the user's token as subject.
4. The resulting downstream token is scoped to the invoking user's permissions.
5. Token caching is keyed by `(credential_provider_name, oauth2_flow, workload_token_prefix)` with TTL-based expiry.

**Token info extraction:**
- `TokenInfoHook` (Strands `HookProvider`) monitors MCP tool results for `__TOKEN_INFO__` markers embedded by the MCP server (since server-initiated notifications cannot traverse the AgentCore proxy).
- Decoded JWT claims from OBO tokens are emitted as `token_info` SSE events for the frontend to display.

**Dynamic MCP connectors:** The handler accepts `dynamic_mcp_servers` in the invocation payload for per-invocation MCP server attachment. A connection pool keyed by `(server_name, actor_id)` reuses previously-connected servers across invocations. For API key connectors, the `{actor_id}` placeholder in `credentials_secret_arn` is resolved to the invoking user's identity.

**Graceful MCP failures:** Servers that fail to connect (e.g., 401 Unauthorized due to expired tokens) are skipped rather than failing the entire agent initialization. The agent retries MCP attachment on the next invocation. Strands internal loggers are temporarily suppressed to CRITICAL during attachment to avoid noisy stack traces.

### A2A Agent Clients

Agent-to-agent (A2A) communication uses the Strands SDK `A2AAgent` class. Each enabled A2A agent in the configuration is wrapped as a `@tool` function that the orchestrating agent can invoke during conversation.

**`_AuthenticatedA2AAgent`** — Subclass of `A2AAgent` for OAuth2-protected A2A endpoints. Injects OAuth2 Bearer tokens from the AgentCore Identity service using the same `_OAuth2Auth` handler as MCP servers: M2M by default, or on-behalf-of (`delegation_mode: obo`) with the configured `obo_grant_type` and `audience`. An A2A agent configured for OAuth2 without a `credential_provider_name` logs a warning and is called unauthenticated. Handles:

- **Agent Card fetching** with authentication, backfilling required fields that older agent cards may omit, and overriding the card's internal URL with the external AgentCore Runtime endpoint.
- **Message sending** with capability-aware method selection. Checks `agent_card.capabilities.streaming` — uses `message/stream` (SSE) only when streaming is supported, otherwise goes directly to `message/send`. Falls back from `message/stream` to `message/send` when the server returns "Method not found".
- **SSE response parsing** — handles both `text/event-stream` (standard A2A streaming) and `application/json` (AgentCore proxy-collapsed) content types. Buffers `Message` events and yields them after `Task` events so that `stream_async` picks the content-bearing `Message` as the `last_complete_event`.
- **Manual task tracking** instead of `ClientTaskManager` to handle duplicate `Task` events emitted by some A2A servers.
- **Salesforce Agentforce support** — detects Salesforce URLs and uses `/v1/card` for Agent Card endpoint instead of `/.well-known/agent.json`. Trusts the card's declared RPC URL (does not override with the configured endpoint) since Salesforce RPC URLs differ from base URLs.

**Authentication flow:** The `_OAuth2Auth` httpx handler (shared with MCP clients) exchanges the ephemeral container workload token for a downstream OAuth2 access token via the AgentCore Identity service credential provider.

### Browser

When enabled (`integrations.browser`), the agent can open and read web pages in a remote AgentCore Browser session (issue #97). The browser runs in AWS, not in the agent's container.

**Configuration fields** (the backend writes them at deploy time):
- `enabled` (bool) — Toggle the integration on/off.
- `identifier` (string) — The agent's own browser resource, which the backend creates at deploy time and deletes with the agent. Empty uses the AWS-managed `aws.browser.v1`.
- `region` (string, optional) — Defaults to the agent's region.
- `session_timeout_seconds` (int, optional) — Upper bound on a session the agent fails to stop. Default 900.

**Tools** (`src/integrations/browser.py`): `browser_navigate(url)`, `browser_get_text(selector="")`, `browser_click(selector)`, `browser_type(selector, text, submit=False)` and `browser_screenshot()`. The ADK agent has the same names and parameters, and a test checks that the two modules' session code is identical.

**How it works:**
1. The tools use `bedrock_agentcore`'s `BrowserClient` to start and stop sessions and to sign the WebSocket, and drive the page with a small Chrome DevTools Protocol client over `websockets`. Both packages are already dependencies of `bedrock-agentcore`, so the browser adds none. `strands-agents-tools` is deprecated (#137) and isn't used.
2. A session starts on the first browser call of an invocation, and the handler stops it when the invocation ends (`release_browser_sessions`). AgentCore's own `close` action doesn't stop a session, so the agent stops what it starts. A run that pauses for a tool approval keeps its session, so the page is still open when the approved call resumes.
3. Pages don't carry over between invocations. The first browser call of a later invocation tells the model it has a new session. A session that drops mid-invocation is replaced once, with a note that the page is gone.
4. Screenshots go back to the model as PNG images, not file paths.

**Limits:** only `http://` and `https://` URLs can be opened. Page text is capped at 20,000 characters per call. Selectors and typed text reach the page as JSON string literals, never as script source.

**Approval policies:** a rule naming `browser` gates all five tools; a rule can also name one, such as `browser_type`.

**IAM permissions:** the agent role needs browser session actions on its own browser. `shared/iac/role.yaml` grants them when deployed with `pEnableBrowser=true` (`P_ENABLE_BROWSER` in `shared/etc/environment.sh`), scoped to `browser-custom/loom_br_<agent>_*`.

**Security:** a web page can contain text written to steer the agent, and the browser gives the agent a way to send data to any site it can reach. Turn the browser on only for agents that need it. In VPC mode the browser runs in the agent's subnets and security groups and can reach whatever they can, including internal endpoints.

### AgentCore Memory

When enabled, the agent uses the `MemoryHook` (a Strands `HookProvider`) to load and save conversational context via AgentCore Memory. The memory store must be pre-provisioned and its ID provided via `MEMORY_STORE_ID`.

**Lifecycle:**
- **Before invocation:** Retrieves memory records via `retrieve_memory_records` using the last user message as the search query. Retrieved records are injected into `invocation_state["memory"]`.
- **After invocation:** Creates events in the memory store for each message in the conversation result via `create_event`.

**Cost telemetry:** The hook always emits a `LOOM_MEMORY_TELEMETRY: retrievals=N, events_sent=M` structured log line at INFO level after each invocation. The backend parses this to compute memory costs (`stm_cost = events_sent / 1000 * $0.25`, `ltm_cost = retrievals / 1000 * $0.50`).

**Error handling:** `AccessDeniedException` and other errors are caught and logged at WARNING level without interrupting the agent invocation. If memory operations fail, the telemetry line still emits with zero counters.

### Code Interpreter

When enabled, the agent gains access to a sandboxed Code Interpreter tool powered by AWS Bedrock AgentCore. The agent can generate and execute Python, JavaScript, or TypeScript code in an isolated environment — useful for calculations, data analysis, and validating AI-generated logic before surfacing results.

**Configuration fields:**
- `enabled` (bool) — Toggle the integration on/off.
- `region` (string, optional) — AWS region for the Code Interpreter service. Defaults to the agent's region if empty.
- `identifier` (string, optional) — Custom code interpreter identifier. When set, the agent uses the specified customer-owned Code Interpreter resource instead of the default system interpreter (`aws.codeinterpreter.v1`). The backend populates this automatically when a custom CI resource is created during deployment.

**How it works:**
1. `src/integrations/code_interpreter.py` registers six tools, built directly on `bedrock_agentcore.tools.code_interpreter_client.CodeInterpreter`: `code_interpreter_execute_code`, `code_interpreter_execute_command`, `code_interpreter_write_files`, `code_interpreter_read_files`, `code_interpreter_list_files` and `code_interpreter_remove_files`. The names, parameters and descriptions match the ADK agent's (a test checks this).
2. The agent can invoke the tools to execute code, read/write files, and run shell commands within the sandbox.
3. Sessions are managed automatically. Each container starts one session on first use (or at cold start, via `prewarm()`) and reuses it across invocations, so variables and files persist between turns.
4. Sessions end after 900 seconds by default. If a call fails because its session has ended, the agent starts a new session, retries the call once, and adds a note to the result telling the model that earlier variables and files are gone.
5. Code execution failures (syntax errors, exceptions) are returned as structured errors without crashing the agent.

**Approval policies:** a rule naming `code_interpreter` gates all six tools. A rule can also name one operation, such as `code_interpreter_execute_command`.

This module replaces the `AgentCoreCodeInterpreter` tool from `strands-agents-tools`, which Loom no longer depends on. The package's 0.9.0 release removed that tool, and its suggested replacement runs model-written code in the agent's own process rather than an isolated AgentCore session.

**Custom Code Interpreter resource:** When a CI execution role is configured in the deployment form, the backend creates a custom `bedrock-agentcore-control` Code Interpreter resource and stores its ID in `agents.code_interpreter_id`. The resource identifier is then injected into `AGENT_CONFIG_JSON` as `integrations.code_interpreter.identifier` before the runtime is deployed.

**IAM permissions:** The agent execution role must include `bedrock-agentcore` actions for two ARN patterns:
- `code-interpreter/*` — system-managed interpreters
- `code-interpreter-custom/*` — customer-owned interpreter resources

A separate CI execution role (deployed via `shared/iac/code_interpreter_role.yaml`) serves as the sandbox identity for the custom interpreter. This two-role pattern keeps agent execution permissions separate from sandbox execution permissions.

**Security:** The sandbox has no access to the host filesystem or network. All code runs in an isolated environment managed by AWS.

### Bedrock Guardrails

The optional top-level `guardrail` config key (absent or `null` = no guardrail) is written by Loom at deploy time:

```json
"guardrail": {
  "guardrail_id": "<guardrail-id>",
  "guardrail_arn": "",
  "guardrail_version": "1",
  "mode": "enforce",
  "stream_processing_mode": "sync",
  "redact_history": true,
  "source": "default",
  "allowed": [{"guardrail_id": "<other-guardrail-id>", "guardrail_arn": "", "guardrail_version": "DRAFT"}]
}
```

- **`enforce`** (provider `bedrock` only): the guardrail is attached to every `BedrockModel` call (`guardrail_id` = `guardrail_arn or guardrail_id`, `guardrail_trace="enabled"`, `guardrail_stream_processing_mode`, `guardrail_redact_input=True`, `guardrail_redact_output=redact_history`), so it covers every model call in the tool loop. Interventions are detected from the stream's `metadata.trace.guardrail` assessments (`inputAssessment` → `INPUT`, `outputAssessments` → `OUTPUT`), with `stop_reason == "guardrail_intervened"` as a fallback (`source: "UNKNOWN"`); each intervention is reported once. On the WebSocket path only the stop reason is available, so events there use `source: "UNKNOWN"`. Enforce on a non-Bedrock provider logs a warning and attaches nothing (the backend rejects that combination). Note that Bedrock can't mask PII in `async` stream processing mode.
- **`monitor`** (any provider): nothing is attached inline. The agent calls `bedrock-runtime:ApplyGuardrail` (off the event loop) on the user prompt (`INPUT`) and on the final streamed response text (`OUTPUT`). Content is never changed; an event is emitted only when the result is `GUARDRAIL_INTERVENED`. Failures are logged as warnings and never break the stream.

**Per-invocation override:** the payload may carry `"guardrail": {"guardrail_id": "...", "guardrail_version": "..."}`. The agent accepts it only if it matches the primary or an `allowed` entry (mode and other settings always come from the primary); otherwise it returns `Error: Requested guardrail is not allowed for this agent.` without calling the model. The same applies to the WebSocket `prompt` message, which gets `{"type": "error", ...}` on rejection.

**Events and logs:** every intervention/detection is streamed as `{"guardrail": {"mode", "source", "action", "guardrail_id", "guardrail_version", "policies"}}` (WebSocket: `{"type": "guardrail", "content": {...}}`) and written to stdout as one JSON line with `"loom_event": "guardrail_intervention"`, which Loom queries with CloudWatch Logs Insights. `policies` lists only the policy, type/name and action — the trace `match` field (which holds the original matched text/PII) and regex patterns are always dropped, and prompt/response text is never logged.

**IAM:** the agent execution role needs `bedrock:ApplyGuardrail` on the guardrail ARNs (`arn:aws:bedrock:${AWS::Region}:${AWS::AccountId}:guardrail/*` in `shared/iac/role.yaml`). This is required for enforce mode too, not only for the standalone API. The guardrail must be in the same region as the model.

### Token Usage and Prompt Caching

**Usage reporting (issue #94):** each leg of an invocation (a prompt, or an approval or elicitation resume) ends with a stream event Loom sums into the invocation's record:

```json
{"usage": {"inputTokens": 4, "outputTokens": 70, "cacheReadInputTokens": 6183, "cacheWriteInputTokens": 6254, "modelCalls": 2}}
```

- The counts come from the newest `AgentInvocation` in `agent.event_loop_metrics` (`src/integrations/usage.py`). Strands starts one per `stream_async` call, so it holds exactly this leg: every model call in the tool loop, with the system prompt, tools and history included.
- `inputTokens` is the uncached input, as Bedrock Converse reports it. A provider that folds cache tokens into it has them taken back out.
- A leg that fails still reports the calls it made.

**Prompt caching:** the optional top-level `prompt_cache` config key turns on Bedrock prompt caching. Loom writes it at deploy time, and absent or `null` means off:

```json
"prompt_cache": {"enabled": true, "ttl": "5m"}
```

The `BedrockModel` gets `CacheConfig(strategy="auto", ttl=<ttl>, system_prompt_ttl=True, tools_ttl=True)`, which caches the tools, the system prompt and the latest message, so each model call re-reads that prefix at the cache price. `auto` caches only Claude model IDs; other models run uncached. `ttl` is `5m` or `1h`, and any other value fails config loading.

**Run limits (issue #97):** the optional top-level `run_limits` config key holds the owner's ceilings, which Loom writes at deploy time with its defaults filled in:

```json
"run_limits": {"max_iterations": 75, "timeout_seconds": 3600, "max_output_tokens": null}
```

- Each invocation's payload may carry `run_limits` with the same fields. Values above the config's ceiling are lowered to it, so a caller that reaches the runtime without Loom can't raise them either. `src/integrations/run_limits.py` does the clamping.
- `max_iterations` and `max_output_tokens` become `stream_async(limits={"turns", "output_tokens"})`, which Strands checks at turn boundaries. The timeout is a `threading.Timer` that sets `stream_async`'s `cancel_signal`.
- A run ended by a limit emits `{"limit_reached": {"limit": ..., "stop_reason": ...}}` after the usage event. Stop reasons are `limit_turns`, `limit_output_tokens` and `cancelled`.
- Limits apply per leg: a prompt, or one approval resume. The WebSocket path applies the configured ceilings, or the payload's `run_limits` when sent.
- Needs `strands-agents>=1.62.0`.

### Observability (OTEL)

The agent emits OpenTelemetry traces and metrics via the AWS Distro for OpenTelemetry (ADOT).

**Span hierarchy:**
- `agent.invocation` (root span per request) — created by `trace_invocation()` in `handler.py`
  - `tool.call` (child spans) — created by `TelemetryHook` via `BeforeToolCallEvent`
  - `model.call` (child spans) — created by `TelemetryHook` via `BeforeModelCallEvent`

**Span attributes:**
- `agent.invocation_id` — session ID passed from the invocation payload
- `agent.session_id` — session ID set on the root span
- `tool.name` — name of the tool being called

**ADOT auto-instrumentation:** The deployment entry point uses `opentelemetry-instrument` as a wrapper (`["opentelemetry-instrument", "src/handler.py"]`), which activates ADOT auto-instrumentation at process startup — before any application code runs. This automatically traces boto3 calls, HTTP clients, and other supported libraries without any manual provider configuration.

**Noop mode:** When running locally without the `opentelemetry-instrument` wrapper, the OpenTelemetry API falls back to noop providers — all tracing APIs succeed without errors and with no performance overhead. The `TelemetryHook` is always registered but produces no-op spans in this mode.

**Deploy-time configuration:** The backend automatically sets `OTEL_SERVICE_NAME` to the agent name when deploying to AgentCore Runtime.
