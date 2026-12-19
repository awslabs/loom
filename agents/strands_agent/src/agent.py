"""Strands Agent initialization and configuration."""

import logging
import os
from typing import Optional

from strands import Agent
from strands.models import CacheConfig, Model
from strands.models.bedrock import BedrockModel
from strands.models.openai import OpenAIModel
from strands.models.anthropic import AnthropicModel
from strands.models.litellm import LiteLLMModel

from src.config import AgentConfig, MCPServerConfig
from src.integrations.approval import ApprovalHook
from src.integrations.browser import build_browser_tools
from src.integrations.code_interpreter import AgentCoreCodeInterpreterTools, build_code_interpreter_tools
from src.integrations.guardrails import enforce_applies
from src.integrations.mcp_client import build_mcp_clients, create_mcp_clients, has_oauth2_servers, _install_logging_callback, TokenInfoHook
from src.integrations.a2a_client import create_a2a_clients
from src.integrations.memory import MemoryHook
from src.integrations.secrets import resolve_secret
from src.telemetry import TelemetryHook

logger = logging.getLogger(__name__)


def _build_model(config: AgentConfig) -> Model:
    """Instantiate the Strands model provider selected by ``config.provider``.

    Supports ``bedrock`` (default, IAM-authenticated), ``openai``, ``anthropic``,
    and ``litellm``. The latter three require an API key, resolved once from
    Secrets Manager via ``config.api_key_secret_arn``.
    """
    provider = config.provider or "bedrock"
    guardrail = config.guardrail

    if guardrail is not None and guardrail.mode == "enforce" and not enforce_applies(guardrail, provider):
        # The backend rejects this combination at deploy time; be defensive.
        logger.warning(
            "Guardrail %s is in enforce mode but provider '%s' is not bedrock; "
            "the guardrail will NOT be attached to model calls",
            guardrail.guardrail_id, provider,
        )

    if provider == "bedrock":
        model_kwargs: dict = {
            "model_id": config.model_id,
            "max_tokens": config.max_tokens,
            "streaming": True,
        }
        if guardrail is not None and enforce_applies(guardrail, provider):
            model_kwargs.update(
                guardrail_id=guardrail.identifier,
                guardrail_version=guardrail.guardrail_version,
                guardrail_trace="enabled",
                guardrail_stream_processing_mode=guardrail.stream_processing_mode,
                guardrail_redact_input=True,
                guardrail_redact_output=guardrail.redact_history,
            )
            logger.info(
                "Attaching guardrail %s version %s to BedrockModel (stream_processing_mode=%s redact_history=%s)",
                guardrail.guardrail_id, guardrail.guardrail_version,
                guardrail.stream_processing_mode, guardrail.redact_history,
            )
        if config.prompt_cache is not None:
            # "auto" places cache points on the tools, system prompt and latest
            # message for Claude models, and leaves other models uncached.
            # One TTL everywhere keeps Bedrock's non-increasing-TTL rule.
            model_kwargs["cache_config"] = CacheConfig(
                strategy="auto", ttl=config.prompt_cache.ttl, system_prompt_ttl=True, tools_ttl=True,
            )
            logger.info("Prompt caching enabled for BedrockModel (ttl=%s)", config.prompt_cache.ttl)
        return BedrockModel(**model_kwargs)

    if provider not in ("openai", "anthropic", "litellm"):
        raise ValueError(f"Unsupported model provider: '{provider}'")

    if not config.api_key_secret_arn:
        raise ValueError(f"Provider '{provider}' requires 'api_key_secret_arn' to be configured")
    api_key = resolve_secret(config.api_key_secret_arn)

    # Without an explicit timeout, a network path that accepts the TCP
    # connection but never responds (misconfigured security group/NACL,
    # unreachable ALB target, wrong port) hangs the underlying httpx client
    # indefinitely instead of raising — which means nothing ever gets logged
    # and the failure only ever surfaces as the *caller's* read timeout on
    # invoke_agent_runtime, minutes later, with zero detail. Bound it so a
    # bad connection fails fast with a loggable exception.
    request_timeout = float(os.environ.get("LOOM_MODEL_REQUEST_TIMEOUT_SECONDS", "30"))

    if provider == "anthropic":
        client_args: dict = {"api_key": api_key, "timeout": request_timeout}
        return AnthropicModel(
            client_args=client_args,
            model_id=config.model_id,
            max_tokens=config.max_tokens,
        )

    # openai and litellm share the same client_args/params shape
    client_args = {"api_key": api_key, "timeout": request_timeout}
    if config.base_url:
        client_args["base_url"] = config.base_url
    if provider == "litellm":
        # Without this, a bare model_id (e.g. "claude-sonnet-5") is handed to
        # litellm's SDK unprefixed, so litellm's own provider auto-detection
        # routes the call straight at the real upstream provider (e.g.
        # Anthropic) instead of through our proxy's base_url — using the
        # proxy's virtual key as if it were a real provider key. Setting this
        # makes LiteLLMModel._apply_proxy_prefix add a "litellm_proxy/"
        # prefix, forcing the proxy route. See
        # https://github.com/BerriAI/litellm/issues/13454.
        client_args["use_litellm_proxy"] = True
        logger.info(
            "LiteLLM client configured: base_url=%s use_litellm_proxy=%s timeout=%s api_key_len=%d",
            config.base_url or "<unset>",
            client_args["use_litellm_proxy"],
            request_timeout,
            len(api_key or ""),
        )

    model_cls = OpenAIModel if provider == "openai" else LiteLLMModel
    return model_cls(
        client_args=client_args,
        model_id=config.model_id,
        params={"max_tokens": config.max_tokens},
    )


def build_agent(
    config: AgentConfig, defer_mcp: bool = False
) -> tuple[Agent, ApprovalHook, AgentCoreCodeInterpreterTools | None]:
    """Build a Strands Agent from the provided configuration.

    Initializes the Bedrock model, loads enabled integrations
    (MCP tools, memory hooks), and returns a configured Agent
    ready for invocation.

    Args:
        config: The agent configuration specifying model, system prompt,
                and integration settings.
        defer_mcp: If True, skip MCP client initialization.  Used when
                   OAuth2-authenticated MCP servers require a workload
                   access token that is only available during invocation.

    Returns:
        A configured Strands Agent instance.
    """
    model = _build_model(config)
    logger.info("Initialized %s with provider=%s model_id=%s", type(model).__name__, config.provider, config.model_id)

    tools: list = []
    hooks: list = []
    ci: AgentCoreCodeInterpreterTools | None = None

    # MCP tool clients (R3) — may be deferred for authenticated servers
    if not defer_mcp and config.integrations.mcp_servers:
        enabled_servers = [s for s in config.integrations.mcp_servers if s.enabled]
        if enabled_servers:
            mcp_clients = build_mcp_clients(config.integrations.mcp_servers)
            tools.extend(mcp_clients)
            logger.info("Loaded %d MCP tool client(s)", len(mcp_clients))

    # A2A agent clients (R4 - scaffold)
    if config.integrations.a2a_agents:
        enabled_agents = [a for a in config.integrations.a2a_agents if a.enabled]
        if enabled_agents:
            a2a_clients = create_a2a_clients(config.integrations.a2a_agents)
            if a2a_clients:
                tools.extend(a2a_clients)
                logger.info("Loaded %d A2A client(s)", len(a2a_clients))

    # Code Interpreter tools (AgentCore sandbox; see integrations/code_interpreter.py)
    if config.integrations.code_interpreter.enabled:
        ci_tools, ci = build_code_interpreter_tools(config.integrations.code_interpreter)
        tools.extend(ci_tools)
        logger.info("Loaded %d Code Interpreter tool(s) (region=%s)", len(ci_tools), ci.region)

    # Browser tools (AgentCore Browser; see integrations/browser.py). The
    # handler stops their session at the end of each invocation.
    if config.integrations.browser.enabled:
        browser_tools, browser = build_browser_tools(config.integrations.browser)
        tools.extend(browser_tools)
        logger.info("Loaded %d browser tool(s) (browser=%s)", len(browser_tools), browser.identifier)

    # Approval hook (HITL Method 1) — policies injected at invocation time
    approval_hook = ApprovalHook(agent_tags=config.tags if hasattr(config, "tags") else None)
    hooks.append(approval_hook)
    if approval_hook.policies:
        logger.info("Enabled approval hook with %d static policy(ies)", len(approval_hook.policies))

    # Token info extraction hook — captures __TOKEN_INFO__ from MCP tool results
    hooks.append(TokenInfoHook())

    # Telemetry hook (R7)
    telemetry_hook = TelemetryHook()
    hooks.append(telemetry_hook)
    logger.info("Enabled telemetry hook")

    # Memory hooks (R8)
    if config.integrations.memory.enabled:
        memory_store_id = None
        if config.integrations.memory.resources:
            memory_store_id = config.integrations.memory.resources[0].memory_id
        memory_hook = MemoryHook(memory_store_id=memory_store_id)
        hooks.append(memory_hook)
        logger.info("Enabled AgentCore Memory hook (store_id=%s)", memory_store_id)

    try:
        agent = Agent(
            model=model,
            system_prompt=config.system_prompt,
            tools=tools,
            hooks=hooks,
        )
    except BaseException as e:
        if tools:
            logger.warning(
                "Agent init failed with %d tool(s): %s. Retrying without tools.",
                len(tools), e,
            )
            for tool in tools:
                if hasattr(tool, "stop"):
                    try:
                        tool.stop()
                    except BaseException:
                        pass
            agent = Agent(
                model=model,
                system_prompt=config.system_prompt,
                tools=[],
                hooks=hooks,
            )
        else:
            raise
    logger.info("Agent initialized with %d tool(s) and %d hook(s)", len(agent.tool_registry.registry), len(hooks))
    return agent, approval_hook, ci


def attach_mcp_tools(agent: Agent, servers: list[MCPServerConfig]) -> None:
    """Attach MCP tool clients to an already-initialized agent.

    Called during the first invocation when the workload access token
    is available in the request context. Servers that fail to connect
    (e.g. 401 Unauthorized) are skipped gracefully.

    Args:
        agent: The running Strands Agent instance.
        servers: MCP server configurations to connect.
    """
    mcp_clients = build_mcp_clients(servers)
    if not mcp_clients:
        logger.warning("build_mcp_clients returned 0 clients for %d server(s)", len(servers))
        return

    strands_mcp_logger = logging.getLogger("strands.tools.mcp.mcp_client")
    strands_registry_logger = logging.getLogger("strands.tools.registry")
    prev_mcp_level = strands_mcp_logger.level
    prev_registry_level = strands_registry_logger.level

    attached = 0
    for client in mcp_clients:
        strands_mcp_logger.setLevel(logging.CRITICAL)
        strands_registry_logger.setLevel(logging.CRITICAL)
        try:
            agent.tool_registry.process_tools([client])
            _install_logging_callback(client)
            attached += 1
        except BaseException as e:
            logger.warning(
                "Failed to attach MCP client: %s. The agent will continue without this server's tools.",
                e,
            )
            try:
                client.stop()
            except BaseException:
                pass
        finally:
            strands_mcp_logger.setLevel(prev_mcp_level)
            strands_registry_logger.setLevel(prev_registry_level)

    tool_names = list(agent.tool_registry.registry.keys())
    logger.info("Attached %d/%d MCP tool client(s) to agent. Registered tools: %s", attached, len(mcp_clients), tool_names)
