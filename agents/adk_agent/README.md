# Google ADK Agent for AgentCore Runtime

Pre-built agent code for deployment on Amazon Bedrock AgentCore Runtime, powered by Google's Agent Development Kit (ADK). This is an alternate custom-code framework to [`strands_agent`](../strands_agent/README.md) — selectable per agent via `agent_framework="adk"` at deploy time.

## Overview

This agent is configured entirely via environment variables and/or a JSON configuration file — no user-authored code is generated. The configuration schema, AgentCore Runtime entrypoint contract (streaming SSE event shapes), and telemetry span structure are kept identical to `strands_agent` so that the rest of Loom (backend, frontend, traces UI) behaves the same regardless of which framework an agent uses.

## Directory Structure

```
adk_agent/
├── etc/
│   ├── config.json         # Local development configuration
│   └── environment.sh      # Local env vars (gitignored)
├── src/
│   ├── __init__.py
│   ├── handler.py          # AgentCore Runtime entry point (BedrockAgentCoreApp)
│   ├── agent.py            # LlmAgent/Runner construction and model selection
│   ├── config.py           # Configuration loading and validation (identical schema to strands_agent)
│   ├── integrations/
│   │   ├── __init__.py
│   │   ├── mcp_client.py         # MCP tool client vending (McpToolset, OAuth2/OBO header providers)
│   │   ├── a2a_client.py         # A2A agent client vending (RemoteA2aAgent)
│   │   ├── memory.py             # AgentCore Memory plugin (MemoryPlugin)
│   │   ├── approval.py           # HITL/approval policy translation layer
│   │   ├── tool_input_display.py # Formats a gated call's input for the reviewer (32 KB limit)
│   │   ├── browser.py            # AgentCore Browser tools
│   │   └── code_interpreter.py   # AgentCore Code Interpreter tool wrapper
│   └── telemetry.py        # OTEL instrumentation (TelemetryPlugin)
├── tests/
├── makefile
├── requirements.in     # Direct dependencies (version ranges)
├── requirements.txt    # Generated: every dependency pinned (make lock)
└── README.md
```

## Configuration

Configuration is identical to `strands_agent` — see [`agents/strands_agent/README.md`](../strands_agent/README.md#configuration) for the full schema and environment variable reference. The agent reads configuration from `AGENT_CONFIG_JSON` (inline) or `AGENT_CONFIG_PATH` (file), and the system prompt resolves from `AGENT_SYSTEM_PROMPT` (highest priority) or the config file's `system_prompt` field.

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

### Model Providers

`build_model()` in `src/agent.py` dispatches on `provider`. Bedrock (default) uses `LiteLlm(model="bedrock/{model_id}")` with IAM credentials (no API key). `openai`, `anthropic`, and `litellm` resolve an API key once via `src/integrations/secrets.py::resolve_secret()` and construct the corresponding LiteLLM model string (`anthropic/{model_id}`, `openai/{model_id}`, or `litellm_proxy/{model_id}` with `use_litellm_proxy=True`). ADK has no native Bedrock model class, so all providers route through LiteLLM.

### MCP Tool Servers

MCP servers are loaded via `McpToolset` (`src/integrations/mcp_client.py`), resolved eagerly to concrete tools at agent build time (rather than passed as a lazy toolset) so that approval policies can be attached per tool. OAuth2/OBO and API-key auth are injected via a `header_provider` callable (ADK's per-request auth hook), reusing the same token-exchange logic as `strands_agent`.

**Known parity gap:** `strands_agent`'s MCP `logging/message` notification-based token info extraction has no ADK equivalent (`McpToolset` does not expose the underlying `ClientSession`). Only the result-embedded `__TOKEN_INFO__` marker path works for ADK agents.

### A2A Agent Clients

A2A agents are wrapped using ADK's native `RemoteA2aAgent` + `AgentTool` (`src/integrations/a2a_client.py`), rather than porting `strands_agent`'s raw JSON-RPC/SSE client. This avoids a hard version conflict between the a2a-sdk release Strands pins and the one `google-adk[a2a]` resolves. OAuth2-protected endpoints use an `httpx.Auth` bearer-token handler; Agent Cards are pre-fetched and their URLs corrected (AgentCore-hosted agents report unreachable internal URLs) before being handed to `RemoteA2aAgent`.

### AgentCore Memory

`MemoryPlugin` (`src/integrations/memory.py`) is a `BasePlugin` registered on the `Runner` (ADK plugins are Runner-level, not agent-level). It preserves the same `LOOM_MEMORY_TELEMETRY: retrievals=N, events_sent=M` structured log line used by the backend for cost tracking.

### Code Interpreter

`src/integrations/code_interpreter.py` is a lean, ADK-native wrapper built directly on `bedrock_agentcore.tools.code_interpreter_client.CodeInterpreter`, with no dependency on the Strands SDK. It exposes the same six `code_interpreter_*` tools as `strands_agent` (execute_code, execute_command, write_files, read_files, list_files, remove_files). When a call fails because its session has ended (900 seconds by default), it starts a new session, retries once, and adds a `note` to the result saying earlier variables and files are gone.

The underlying `CodeInterpreter.invoke()` (used by `execute_code`, `execute_command`, `upload_files`, and raw `invoke()` calls) can return a response whose `"stream"` key is a raw `botocore.eventstream.EventStream` rather than a plain dict. ADK serializes tool results via Pydantic and cannot handle that type (`Unable to serialize unknown type: EventStream`). `AgentCoreCodeInterpreterTools._drain_response()` consumes the stream into a plain dict before returning.

### Browser

`src/integrations/browser.py` gives the ADK agent the same five browser tools as `strands_agent` (`browser_navigate`, `browser_get_text`, `browser_click`, `browser_type`, `browser_screenshot`), with the same session code: a session per invocation, stopped by `_run_turn` when the turn ends unless it paused for an approval, no new dependencies, `http(s)` only, page text capped at 20,000 characters. See the Strands agent's README for the details. The ADK-specific part is the result shape: text is returned as `text`, and a screenshot as a `types.Part` under `screenshot`, which ADK moves out of the JSON result and LiteLlm sends to the model as an image. A rule naming `browser` gates all five tools.

### Human-in-the-Loop / Approval Policies

ADK's HITL primitive (`ToolContext.request_confirmation()` + a `require_confirmation` predicate) is structurally different from Strands' dynamic `event.interrupt()`. `src/integrations/approval.py` translates Loom's existing approval-policy configuration into ADK's model:

- For tools built by this package, a per-tool-name predicate closure is attached via `FunctionTool(func, require_confirmation=predicate)`.
- For framework-generated tools (MCP), `apply_confirmation_to_tools()` monkey-patches `check_require_confirmation` directly onto each resolved tool instance, since MCP tool names aren't known until the remote server is queried.
- `ApprovalPlugin` (registered first in the plugin list) enforces the same policies in `before_tool_callback` for **every** tool call, whatever the tool's class. This is the actual enforcement point: `AgentTool` (how A2A agents are attached) never consulted `check_require_confirmation` itself, so the guarantee can't depend on which ADK version an artifact resolves.
- Policy rules match each `code_interpreter_*` tool under its own name and under `code_interpreter`, as the Strands agent does, so one rule gates all six tools in both frameworks.

Approval decisions resume via a synthetic `adk_request_confirmation` FunctionCall in session history, translated in `handler.py` to/from Loom's existing `interruptResponse` wire contract — callers see no difference from `strands_agent`.

The confirmation request carries the call's whole input (`src/integrations/tool_input_display.py`) up to 32 KB. A larger input is flagged as truncated, and the resume path answers `confirmed: false` for it whatever the reviewer chose, because nobody saw all of it.

**Known parity gap:** MCP elicitation (Strands' `ctx.elicit()` / `{"elicitation": ...}` event) and the `{"token_info": ...}` OBO-token-metadata event are not wired for the WebSocket (`ws_invoke`) path — approval policies are applied on that path too (the backend sends them with every prompt), and a tool requiring approval over WebSocket surfaces an error directing the client to fall back to the HTTP `interruptResponse` flow.

### Bedrock Guardrails

The optional top-level `guardrail` config key (same schema as `strands_agent`; absent or `null` = no guardrail) is written by Loom at deploy time:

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

- **`enforce`** (provider `bedrock` only): `LiteLlm` is built with `guardrailConfig` (`guardrailIdentifier` = `guardrail_arn or guardrail_id`, `guardrailVersion`, `trace: "enabled"`, plus `streamProcessingMode: "async"` when configured), which LiteLLM's Bedrock Converse path forwards on every model call. ADK's `LiteLlm` drops both the Bedrock guardrail trace and (in streaming mode) the `content_filter` finish reason LiteLLM maps `guardrail_intervened` to, so the model is given a `GuardrailTraceClient` (`src/integrations/guardrails.py`) that records them per model call. The handler turns `inputAssessment`/`outputAssessments` into `INPUT`/`OUTPUT` events, and a `content_filter`/`SAFETY` finish with no usable trace into a `source: "UNKNOWN"`, `policies: []` event; each intervention is reported once, and a guardrail `SAFETY` finish is not surfaced as an error. `redact_history` has no ADK equivalent and is ignored. Enforce on a non-Bedrock provider logs a warning and attaches nothing (the backend rejects that combination). Note that Bedrock can't mask PII in `async` stream processing mode.
- **`monitor`** (any provider): nothing is attached inline. The agent calls `bedrock-runtime:ApplyGuardrail` (off the event loop) on the user prompt (`INPUT`) and on the final streamed response text (`OUTPUT`). Content is never changed; an event is emitted only when the result is `GUARDRAIL_INTERVENED`. Failures are logged as warnings and never break the stream.

**Per-invocation override:** the payload may carry `"guardrail": {"guardrail_id": "...", "guardrail_version": "..."}`. The agent accepts it only if it matches the primary or an `allowed` entry (mode and other settings always come from the primary); otherwise it returns `Error: Requested guardrail is not allowed for this agent.` without calling the model. The same applies to the WebSocket `prompt` message, which gets `{"type": "error", ...}` on rejection.

**Events and logs:** every intervention/detection is streamed as `{"guardrail": {"mode", "source", "action", "guardrail_id", "guardrail_version", "policies"}}` (WebSocket: `{"type": "guardrail", "content": {...}}`) and written to stdout as one JSON line with `"loom_event": "guardrail_intervention"`, which Loom queries with CloudWatch Logs Insights. `policies` lists only the policy, type/name and action — the trace `match` field (which holds the original matched text/PII) and regex patterns are always dropped, and prompt/response text is never logged.

**IAM:** the agent execution role needs `bedrock:ApplyGuardrail` on the guardrail ARNs (`arn:aws:bedrock:${AWS::Region}:${AWS::AccountId}:guardrail/*` in `shared/iac/role.yaml`). This is required for enforce mode too, not only for the standalone API. The guardrail must be in the same region as the model.

### Token Usage and Prompt Caching

**Usage reporting (issue #94):** like the Strands agent, each leg (a prompt or an approval resume) ends with a `{"usage": {"inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens", "modelCalls"}}` stream event, which Loom sums into the invocation's record.
- `src/integrations/usage.py` sums `usage_metadata` from the turn's non-partial events. ADK's `LiteLlm` attaches each model call's usage to exactly one final event.
- LiteLLM's `prompt_tokens` includes cache reads and writes, so they're subtracted out. `inputTokens` is the uncached input, as Bedrock Converse reports it.

**Prompt caching:** the optional top-level `prompt_cache` config key turns on caching, for example `{"enabled": true, "ttl": "5m"}`. Loom writes it at deploy time.
- For Bedrock Claude models, `LiteLlm` gets `cache_control_injection_points`, one on the system message and one on the latest message. Those are the same places Strands' `auto` strategy uses, so the tools, system prompt and conversation are cached through the tool loop.
- Other models run uncached, since a non-Claude Bedrock model may reject a cache point.
- LiteLLM only forwards the TTL to models that support extended TTLs; others use Bedrock's default of 5 minutes.

**Run limits (issue #97):** the optional top-level `run_limits` config key holds the owner's ceilings (`max_iterations`, `timeout_seconds`, `max_output_tokens`), which Loom writes at deploy time. Each invocation's payload may carry `run_limits` too; values above a ceiling are lowered to it.
- ADK has no turn, time or output-token limit beyond `RunConfig.max_llm_calls`, which raises mid-turn. So `RunLimitsPlugin` (`src/integrations/run_limits.py`) checks all three in `before_model_callback`. When one is reached, it answers in the model's place with a short text response, so the turn ends on a model message, not on a tool result with no reply, and the session stays valid for the next prompt. The handler doesn't stream that text.
- `max_llm_calls` is set one past `max_iterations` as a backstop. If it fires, `LlmCallsLimitExceededError` is reported as the same limit.
- The output-token budget reads the leg's measured usage (`LegUsage`). Checks fall between model calls, so a call already under way finishes.
- A run ended by a limit emits `{"limit_reached": {"limit": ..., "stop_reason": ...}}` after the usage event, using the harness's stop reasons (`max_iterations_exceeded`, `timeout_exceeded`, `max_output_tokens_exceeded`).
- Limits apply per leg: a prompt, or one approval resume. The current leg's limiter is held in a `ContextVar`, since the runner and its plugin are shared across callers.

### Observability (OTEL)

`TelemetryPlugin` (`src/telemetry.py`) is a `BasePlugin` producing the same span hierarchy as `strands_agent`'s `TelemetryHook`: `agent.invocation` (root, per request) with `tool.call` and `model.call` child spans. ADK splits success/error into separate callback pairs (`after_*_callback` / `on_*_error_callback`), both of which close the same pending span so the resulting span shape matches Strands' output exactly.
