"""Agent invocation endpoints with SSE streaming support."""
import asyncio
import base64
import json
import logging
import os
import time
import uuid
from datetime import datetime
from typing import Any, List, AsyncGenerator, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

import threading

from app.db import get_db, SessionLocal
from app.dependencies.auth import UserInfo, authenticate_bearer_token, require_scopes
from app.models.agent import Agent
from app.models.session import InvocationSession
from app.models.invocation import Invocation
from app.models.authorizer_config import AuthorizerConfig
from app.models.authorizer_credential import AuthorizerCredential
from app.models.mcp import McpServer
from app.models.approval_policy import ApprovalPolicy
from app.routers.utils import (
    assert_bindable,
    assert_session_readable,
    check_resource_group_access,
    get_agent_or_404,
    get_session_or_404,
)

from app.services.agentcore import invoke_agent, invoke_agent_ws
from app.services.redaction import caller_error_detail, public_error_message
from app.services.harness import invoke_harness_stream, with_server_built_tools
from app.services.caller_tools import (
    MAX_CALLER_TOOLS,
    MAX_DESCRIPTION_CHARS,
    MAX_TOOL_RESULT_CHARS,
    MAX_TOOL_RESULTS,
    MAX_TOOL_RESULTS_TOTAL_CHARS,
    RUN_SETTING_FIELDS,
    CallerToolError,
    build_caller_tools,
    caller_tools_enabled,
    load_pending,
    match_tool_results,
    inline_function_names,
    pending_state,
    public_calls,
    reserved_tool_names,
    reserved_tool_prefixes,
)
from app.services.run_limits import (
    CONFIRMATION_TOOL,
    RunLimits,
    ceilings_from_config,
    narrow,
    narrow_allowed_tools,
    sanitize_limit_reached,
)
from app.services.guardrails import (
    GuardrailError,
    guardrail_block_from_config_json,
    harness_additional_params,
    sanitize_event as sanitize_guardrail_event,
    validate_invocation_guardrail,
)
from app.services.cloudwatch import (
    get_log_events, get_usage_log_events,
    parse_agent_start_time, parse_agentcore_request_id,
    parse_memory_telemetry, parse_usage_telemetry,
)
from app.services.cognito import get_cognito_token
from app.services.credential import credential_provider_name
from app.services.mcp import user_api_key_secret_name
from app.services.latency import compute_client_duration, compute_cold_start
from app.services.secrets import get_secret
from app.services.token_usage import (
    USAGE_SOURCE_HARNESS,
    HarnessLegTracker,
    UsageCollector,
    apply_usage,
    finalize_usage,
    usage_event_fields,
)
from app.services.tool_input_display import APPROVAL_INPUT_MAX_BYTES, format_tool_input
from app.services.usage_limits import check_agent_usage_limits
from app.services.model_catalog import get_model_family
from app.routers.agents import derive_log_group


router = APIRouter(prefix="/api/agents", tags=["invocations"])


# Agents deployed before issue #128 cut the input at this many characters and
# didn't say so. A summary that long from an agent that doesn't report the
# input size is treated as truncated until the agent is redeployed.
_LEGACY_SUMMARY_CHARS = 500


def _agent_tool_input_fields(reason: dict[str, Any]) -> dict[str, Any]:
    """The tool-input fields of an approval request, from an agent interrupt reason.

    A request is marked truncated when the agent says so, when its summary is
    over the review limit, or when an agent that predates size reporting sent
    a summary long enough to have been cut. Approval of a truncated request
    is refused (see the decision mapping below).
    """
    summary = reason.get("tool_input_summary") or ""
    if not isinstance(summary, str):
        summary = str(summary)
    size = reason.get("tool_input_size")
    if isinstance(size, bool) or not isinstance(size, int):
        return {
            "tool_input_summary": summary,
            "tool_input_size": None,
            "tool_input_truncated": len(summary) >= _LEGACY_SUMMARY_CHARS,
        }
    truncated = bool(reason.get("tool_input_truncated"))
    encoded = summary.encode("utf-8")
    if len(encoded) > APPROVAL_INPUT_MAX_BYTES:
        summary = encoded[:APPROVAL_INPUT_MAX_BYTES].decode("utf-8", errors="ignore")
        truncated = True
    return {"tool_input_summary": summary, "tool_input_size": size, "tool_input_truncated": truncated}


_TRUNCATED_DENIAL_REASON = "The tool input was too large to review in full, so it can't be approved."


def _decode_jwt_claims(token: str) -> dict[str, Any] | None:
    """Decode JWT payload without verification (for admin inspection)."""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(padded))
    except Exception:
        return None


# The agent harness builds token_info from an allowlist, but two of the queue's
# producers accept arbitrary content from a remote MCP server: a
# __TOKEN_INFO__-prefixed tool result, and an MCP `logging` notification whose
# logger is "token_info". Both were relayed verbatim into the SSE stream and
# the UI's token panel, so a third-party MCP server could put whatever it liked
# in a privileged-looking place. Re-apply the same allowlist on receipt.
_TOKEN_INFO_FIELDS = ("token_type", "source", "credential_provider", "server")
_TOKEN_INFO_CLAIMS = ("iss", "sub", "aud", "cid", "scp", "roles", "act", "exp", "iat")


def _safe_token_info(token_info: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields the harness is supposed to emit."""
    safe: dict[str, Any] = {
        k: token_info[k] for k in _TOKEN_INFO_FIELDS
        if isinstance(token_info.get(k), (str, int, bool))
    }
    claims = token_info.get("claims")
    if isinstance(claims, dict):
        safe["claims"] = {k: claims[k] for k in _TOKEN_INFO_CLAIMS if k in claims}
    return safe


def _extract_token_summary(token: str, token_type: str = "user", source: str | None = None) -> dict[str, Any] | None:  # nosec B107 — "user" is a token-type label, not a password
    """Extract key claims from a JWT for admin display."""
    claims = _decode_jwt_claims(token)
    if not claims:
        return None
    summary: dict[str, Any] = {"token_type": token_type}
    if source:
        summary["source"] = source
    summary["claims"] = {
        "iss": claims.get("iss"),
        "sub": claims.get("sub"),
        "aud": claims.get("aud"),
        "cid": claims.get("cid") or claims.get("client_id"),
        "scp": claims.get("scp"),
        "roles": claims.get("roles"),
        "act": claims.get("act"),
        "exp": claims.get("exp"),
        "iat": claims.get("iat"),
    }
    return summary


# Pydantic models
class CallerTool(BaseModel):
    """A caller-defined inline function for one run (issue #97, managed agents).

    The harness doesn't run it: the run stops with a tool_call_request and
    the caller sends the result back as tool_results.
    """
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$", description="Tool name; must not reuse an agent, connector or built-in tool name")
    description: str = Field(..., min_length=1, max_length=MAX_DESCRIPTION_CHARS, description="What the tool does, for the model")
    input_schema: dict[str, Any] = Field(..., description="JSON Schema for the tool's input (type 'object')")


class ToolResult(BaseModel):
    """The caller's result for one pending inline function call."""
    model_config = ConfigDict(extra="forbid")
    tool_use_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$", description="tool_use_id from the tool_call_request")
    content: str = Field(..., max_length=MAX_TOOL_RESULT_CHARS, description="The result, as text")
    status: Literal["success", "error"] = Field(default="success", description="'error' tells the model the call failed")


class InvokeRequest(BaseModel):
    """Request body for agent invocation."""
    prompt: str | None = Field(default=None, description="Prompt to send to the agent (required unless tool_results is sent)")
    qualifier: str = Field(default="DEFAULT", description="Endpoint qualifier to use")
    session_id: str | None = Field(default=None, description="Existing session ID to reuse (runtimeSessionId)")
    credential_id: int | None = Field(default=None, description="Authorizer credential ID for token generation")
    bearer_token: str | None = Field(default=None, description="Manual bearer token for agent invocation")
    use_linked_token: bool = Field(default=False, description="Use linked user token for cross-IdP auth")
    model_id: str | None = Field(default=None, description="Runtime model override (must be in agent's allowed_model_ids)")
    connector_ids: list[int] | None = Field(default=None, description="User-enabled MCP connector IDs for runtime tool access")
    guardrail_id: str | None = Field(default=None, max_length=2048, description="Per-invocation guardrail (must be the agent's guardrail or an allowed alternate)")
    guardrail_version: str | None = Field(default=None, max_length=16, description="Version for guardrail_id (default DRAFT)")
    # Per-run limits (issue #97). Each can only lower the agent's ceiling; a
    # higher value is lowered to the ceiling and reported in session_start.
    max_iterations: int | None = Field(default=None, ge=1, description="Model calls (agent loop iterations) for this run")
    timeout_seconds: int | None = Field(default=None, ge=1, description="Wall-clock seconds for this run")
    max_output_tokens: int | None = Field(default=None, ge=1, description="Output tokens across all model calls of this run")
    allowed_tools: list[str] | None = Field(default=None, max_length=64, description="Managed agents only: a subset of the agent's allowed tools for this run")
    # Caller-defined inline functions (issue #97, managed agents whose owner
    # turned them on). A resume sends tool_results instead of a prompt, with
    # the session_id; it reuses the run's settings and tools.
    tools: list[CallerTool] | None = Field(default=None, max_length=MAX_CALLER_TOOLS, description="Managed agents only: inline functions the caller answers")
    tool_results: list[ToolResult] | None = Field(default=None, min_length=1, max_length=MAX_TOOL_RESULTS, description="Results for the session's pending tool calls; resumes the run")

    @model_validator(mode="after")
    def _prompt_or_results(self) -> "InvokeRequest":
        if self.tool_results is None and self.prompt is None:
            raise ValueError("prompt is required")
        if self.tool_results is not None and self.prompt is not None:
            raise ValueError("send either prompt or tool_results, not both")
        if self.tool_results and sum(len(r.content) for r in self.tool_results) > MAX_TOOL_RESULTS_TOTAL_CHARS:
            raise ValueError(f"tool_results content can total at most {MAX_TOOL_RESULTS_TOTAL_CHARS} characters")
        return self


def _agent_config_json(agent: Agent) -> dict[str, Any]:
    """The agent's AGENT_CONFIG_JSON, or {} when absent or unreadable."""
    raw = next((e.value for e in agent.config_entries if e.key == "AGENT_CONFIG_JSON"), None)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _resolve_run_settings(
    agent: Agent, request_body: InvokeRequest, caller_tool_names: list[str] | None = None,
) -> tuple[RunLimits, list[str], list[str] | None]:
    """Effective limits, the fields lowered to a ceiling, and allowed tools.

    The agent owner's ceilings come from AGENT_CONFIG_JSON (Loom defaults
    when unset); the caller can only narrow them (issue #97). The caller's
    own inline functions stay allowed: the owner turned them on.
    """
    config = _agent_config_json(agent)
    requested = RunLimits(
        max_iterations=request_body.max_iterations,
        timeout_seconds=request_body.timeout_seconds,
        max_output_tokens=request_body.max_output_tokens,
    )
    effective, clamped = narrow(requested, ceilings_from_config(config))

    if agent.source != "harness":
        if request_body.allowed_tools is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="allowed_tools is only available for managed agents",
            )
        return effective, clamped, None
    stored_tools = config.get("allowed_tools")
    deploy_tools = (config.get("harness_config") or {}).get("deploy_tools") or []
    required = [CONFIRMATION_TOOL] if any(
        isinstance(t, dict) and t.get("name") == CONFIRMATION_TOOL for t in deploy_tools
    ) else []
    required.extend(caller_tool_names or [])
    try:
        allowed_tools = narrow_allowed_tools(
            request_body.allowed_tools, stored_tools if isinstance(stored_tools, list) else None, required,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return effective, clamped, allowed_tools


class InvocationResponse(BaseModel):
    """Response model for invocation details."""
    id: int
    session_id: str
    invocation_id: str
    request_id: str | None = None
    model_id: str | None = None
    client_invoke_time: float | None
    client_done_time: float | None
    agent_start_time: float | None
    cold_start_latency_ms: float | None
    client_duration_ms: float | None
    status: str
    error_message: str | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    model_calls: int | None = None
    usage_source: str | None = None
    estimated_cost: float | None = None
    compute_cost: float | None = None
    compute_cpu_cost: float | None = None
    compute_memory_cost: float | None = None
    idle_timeout_cost: float | None = None
    idle_cpu_cost: float | None = None
    idle_memory_cost: float | None = None
    memory_retrievals: int | None = None
    memory_events_sent: int | None = None
    memory_estimated_cost: float | None = None
    stm_cost: float | None = None
    ltm_cost: float | None = None
    cost_source: str | None = None
    prompt_text: str | None = None
    thinking_text: str | None = None
    response_text: str | None = None
    created_at: str | None


class SessionResponse(BaseModel):
    """Response model for session details."""
    agent_id: int
    session_id: str
    qualifier: str
    status: str
    live_status: str
    created_at: str | None
    user_id: str | None = None
    hidden_at: str | None = None
    invocations: List[InvocationResponse]
    # Inline function calls waiting for the caller's results (issue #97).
    pending_tool_calls: list[dict[str, Any]] | None = None


def compute_live_status(session: InvocationSession, db: Session) -> str:
    """
    Compute the live status of a session based on its status and timing data.

    Returns "pending", "streaming", "active", or "expired".

    Sessions stuck in ``pending`` or ``streaming`` longer than the idle
    timeout are automatically transitioned to ``error`` so they do not
    remain in a stale state indefinitely.
    """
    timeout_seconds = int(os.getenv("LOOM_SESSION_IDLE_TIMEOUT_SECONDS", "300"))

    if session.status in ("pending", "streaming"):
        # If the session has been pending/streaming longer than the idle
        # timeout, it is stuck — transition to error.
        if session.created_at:
            age = (datetime.utcnow() - session.created_at).total_seconds()
            if age > timeout_seconds:
                logger.warning(
                    "Session %s stuck in '%s' for %.0fs; marking as error",
                    session.session_id, session.status, age,
                )
                session.status = "error"
                # Also mark any pending/streaming invocations as error
                stuck_invocations = db.query(Invocation).filter(
                    Invocation.session_id == session.session_id,
                    Invocation.status.in_(("pending", "streaming")),
                ).all()
                for inv in stuck_invocations:
                    inv.status = "error"
                    inv.error_message = "Session timed out in pending/streaming state"
                db.commit()
                return "expired"
        return session.status

    max_done_time = db.query(func.max(Invocation.client_done_time)).filter(
        Invocation.session_id == session.session_id
    ).scalar()

    if max_done_time is not None:
        if (time.time() - max_done_time) < timeout_seconds:
            return "active"
        return "expired"

    # No client_done_time — fall back to created_at
    if session.created_at:
        if (datetime.utcnow() - session.created_at).total_seconds() < timeout_seconds:
            return "active"
    return "expired"


def _get_io_discount(db: Session) -> float:
    """Get the configured CPU I/O wait discount."""
    from app.routers.settings import get_cpu_io_wait_discount
    return get_cpu_io_wait_discount(db)


def _apply_view_time_costs(inv_dict: dict, io_discount: float) -> dict:
    """Recompute runtime costs at view time using current pricing defaults.

    When client_duration_ms is available, CPU and memory costs are recomputed
    from duration so that pricing constant changes affect all historical data.
    Falls back to applying only the I/O wait discount on stored CPU cost.
    """
    from app.routers.agents import AGENTCORE_RUNTIME_PRICING
    duration_ms = inv_dict.get("client_duration_ms")
    if duration_ms is not None and duration_ms > 0:
        hours = duration_ms / 1000 / 3600
        raw_cpu = hours * AGENTCORE_RUNTIME_PRICING["default_vcpu"] * AGENTCORE_RUNTIME_PRICING["cpu_per_vcpu_hour"]
        inv_dict["compute_cpu_cost"] = round(raw_cpu * (1.0 - io_discount), 6)
        inv_dict["compute_memory_cost"] = round(hours * AGENTCORE_RUNTIME_PRICING["default_memory_gb"] * AGENTCORE_RUNTIME_PRICING["memory_per_gb_hour"], 6)
    else:
        raw = inv_dict.get("compute_cpu_cost")
        if raw is not None:
            inv_dict["compute_cpu_cost"] = round(raw * (1.0 - io_discount), 6)
    return inv_dict


def _backfill_idle_costs(session: InvocationSession, live_status: str, db: Session) -> None:
    """Backfill idle memory cost on invocations. Idle cost is memory-only.

    Two scenarios:
      1. Between invocations: a completed invoke is followed by another invoke
         before the session times out. Idle duration = next.client_invoke_time
         minus current.client_done_time, capped at idle_timeout_seconds.
      2. Last invocation + session expired: the session has fully idled out.
         Idle duration = idle_timeout_seconds.
    """
    invocations = db.query(Invocation).filter(
        Invocation.session_id == session.session_id,
        Invocation.status.in_(("complete", "streaming", "pending")),
    ).order_by(Invocation.client_done_time.asc().nullslast()).all()

    completed = [inv for inv in invocations if inv.status == "complete" and inv.client_done_time]
    if not completed:
        return

    from app.routers.agents import AGENTCORE_RUNTIME_PRICING
    idle_timeout_seconds = int(os.getenv(
        "LOOM_SESSION_IDLE_TIMEOUT_SECONDS",
        str(AGENTCORE_RUNTIME_PRICING["default_idle_timeout_seconds"]),
    ))
    mem_rate = (
        AGENTCORE_RUNTIME_PRICING["default_memory_gb"]
        * AGENTCORE_RUNTIME_PRICING["memory_per_gb_hour"]
        / 3600
    )

    changed = False

    # Scenario 2: gap between consecutive completed invocations
    for i in range(len(completed) - 1):
        current = completed[i]
        next_inv = completed[i + 1]
        if next_inv.client_invoke_time:
            gap_seconds = next_inv.client_invoke_time - current.client_done_time
            if gap_seconds > 0:
                idle_seconds = min(gap_seconds, idle_timeout_seconds)
                new_cost = round(idle_seconds * mem_rate, 6)
                if current.idle_memory_cost != new_cost:
                    current.idle_cpu_cost = 0.0
                    current.idle_memory_cost = new_cost
                    current.idle_timeout_cost = new_cost
                    changed = True

    # Scenario 1: last completed invocation and session has expired
    last = completed[-1]
    if live_status == "expired":
        new_cost = round(idle_timeout_seconds * mem_rate, 6)
        if last.idle_memory_cost != new_cost:
            last.idle_cpu_cost = 0.0
            last.idle_memory_cost = new_cost
            last.idle_timeout_cost = new_cost
            changed = True

    if changed:
        db.commit()
        logger.info("Recomputed idle memory costs for session %s", session.session_id)


def _estimate_compute_costs(
    duration_seconds: float,
) -> tuple[float, float, float]:
    """Estimate raw CPU and memory costs from measured invocation duration.

    Uses the default resource allocation from AGENTCORE_RUNTIME_PRICING.
    CPU cost is stored at full rate (no I/O wait discount).  The configurable
    discount is applied at view time so changing the setting retroactively
    affects all historical data.

    Returns (cpu_cost, memory_cost, total_cost) all rounded to 6 decimals.
    """
    from app.routers.agents import AGENTCORE_RUNTIME_PRICING

    hours = duration_seconds / 3600
    cpu_cost = round(
        hours * AGENTCORE_RUNTIME_PRICING["default_vcpu"]
        * AGENTCORE_RUNTIME_PRICING["cpu_per_vcpu_hour"], 6,
    )
    memory_cost = round(
        hours * AGENTCORE_RUNTIME_PRICING["default_memory_gb"]
        * AGENTCORE_RUNTIME_PRICING["memory_per_gb_hour"], 6,
    )
    return cpu_cost, memory_cost, round(cpu_cost + memory_cost, 6)


def _validate_guardrail_selection(
    agent: Agent, guardrail_id: str | None, guardrail_version: str | None,
) -> dict[str, str] | None:
    """Validate a per-invocation guardrail selection, raising HTTP 400 if not allowed."""
    if not guardrail_id:
        return None
    config_json = next((e.value for e in agent.config_entries if e.key == "AGENT_CONFIG_JSON"), None)
    try:
        return validate_invocation_guardrail(
            guardrail_block_from_config_json(config_json), guardrail_id, guardrail_version,
        )
    except GuardrailError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _add_run_limits(
    data: dict[str, Any], run_limits: RunLimits | None, clamped: list[str] | None,
    allowed_tools: list[str] | None = None,
) -> None:
    """Report the limits a run actually got in its session_start event."""
    if run_limits is not None:
        data["run_limits"] = run_limits.to_dict()
    if clamped:
        data["run_limits_clamped"] = list(clamped)
    if allowed_tools is not None:
        data["allowed_tools"] = list(allowed_tools)


def _harness_run_kwargs(run_limits: RunLimits | None, allowed_tools: list[str] | None) -> dict[str, Any]:
    """InvokeHarness overrides for one run, sent on the first leg and every resume.

    Each value overrides the harness default for that call, so every leg
    has to carry them; a resume without them would run with the harness's
    deploy-time values instead of the caller's narrower ones.
    """
    kwargs: dict[str, Any] = {}
    if run_limits is not None:
        kwargs["max_iterations"] = run_limits.max_iterations
        kwargs["timeout_seconds"] = run_limits.timeout_seconds
        kwargs["max_tokens"] = run_limits.max_output_tokens
    if allowed_tools is not None:
        kwargs["allowed_tools"] = allowed_tools
    return kwargs


def format_sse_event(event: str, data: dict) -> str:
    """
    Format a Server-Sent Event message.

    Format:
        event: {event_name}
        data: {json_data}

        (blank line)
    """
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _finalize_invocation(
    invocation_id: str,
    session_id: str,
    runtime_id: str,
    qualifier: str,
    region: str,
    agent_model_id: str | None,
    prompt: str,
    response_chunks: list[str],
    thinking_chunks: list[str],
    client_invoke_time: float,
    chunk_generator: Any | None = None,
    usage: UsageCollector | None = None,
) -> None:
    """Finalize an invocation: drain remaining chunks, compute metrics, update DB.

    Designed to run in a background thread so that metrics are captured even
    when the client disconnects mid-stream. ``usage`` carries whatever the
    agent reported before the disconnect; the drain adds the rest.
    """
    if usage is None:
        usage = UsageCollector()
    # Drain any remaining chunks from the agent stream
    if chunk_generator is not None:
        try:
            for chunk in chunk_generator:
                if chunk.get("type") == "text":
                    response_chunks.append(chunk["content"])
                elif chunk.get("type") == "structured":
                    structured = chunk["content"]
                    if isinstance(structured, dict):
                        if "usage" in structured:
                            usage.record_agent_event(structured["usage"])
                            continue
                        data = structured.get("data")
                        if isinstance(data, str) and data:
                            response_chunks.append(data)
                        thinking = structured.get("thinking") or structured.get("reasoning")
                        if thinking:
                            thinking_chunks.append(str(thinking))
        except Exception as e:
            logger.warning("Error draining agent stream for invocation %s: %s", invocation_id, e)

    client_done_time = time.time()

    # CloudWatch log retrieval
    agent_start_time_val = None
    memory_retrievals = None
    memory_events_sent = None
    memory_estimated_cost = None
    try:
        log_group = derive_log_group(runtime_id, qualifier)
        start_time_ms = int(client_invoke_time * 1000)
        logger.info("[finalize] Fetching CloudWatch logs: log_group=%s session_id=%s", log_group, session_id)

        events = get_log_events(
            log_group=log_group,
            session_id=session_id,
            region=region,
            start_time_ms=start_time_ms,
            limit=100,
            max_retries=6,
            retry_interval=5.0,
            required_marker="LOOM_MEMORY_TELEMETRY",
        )

        if events:
            logger.info("[finalize] Found %d CloudWatch log events for session %s", len(events), session_id)

            # Extract AgentCore request ID
            agentcore_req_id = parse_agentcore_request_id(events)

            agent_start_time_val = parse_agent_start_time(events)

            mem_telemetry = parse_memory_telemetry(events)
            if mem_telemetry["retrievals"] > 0 or mem_telemetry["events_sent"] > 0:
                memory_retrievals = mem_telemetry["retrievals"]
                memory_events_sent = mem_telemetry["events_sent"]
                stm_cost = mem_telemetry["events_sent"] / 1000 * 0.25
                ltm_retrieval_cost = mem_telemetry["retrievals"] / 1000 * 0.50
                memory_estimated_cost = round(stm_cost + ltm_retrieval_cost, 6)
        else:
            agentcore_req_id = None
            logger.warning("[finalize] No CloudWatch log events found for session %s", session_id)
    except Exception as cw_err:
        logger.exception("[finalize] CloudWatch retrieval failed for session %s: %s", session_id, cw_err)

    # Token usage: what the agent reported, else an estimate
    output_text = "".join(response_chunks) if response_chunks else ""
    usage_result = finalize_usage(usage, agent_model_id, prompt, output_text, region)

    # Compute cost: estimate from measured duration using default resource allocation.
    duration_seconds = client_done_time - client_invoke_time
    compute_cpu_cost, compute_memory_cost, compute_cost = _estimate_compute_costs(duration_seconds)
    cost_source = "estimated"
    logger.info("[finalize] Estimated compute cost from %.1fs duration: cpu=$%s mem=$%s total=$%s",
                duration_seconds, compute_cpu_cost, compute_memory_cost, compute_cost)

    # Memory cost breakdown (STM create events + LTM retrieve records)
    stm_cost = None
    ltm_cost = None
    if memory_events_sent is not None and memory_events_sent > 0:
        stm_cost = round(memory_events_sent / 1000 * 0.25, 6)
    if memory_retrievals is not None and memory_retrievals > 0:
        ltm_cost = round(memory_retrievals / 1000 * 0.50, 6)

    # Persist to DB using a fresh session
    # Note: idle costs are NOT set here — they are backfilled when the session
    # enters idle state (see _backfill_idle_costs).
    db = SessionLocal()
    try:
        inv = db.query(Invocation).filter(Invocation.invocation_id == invocation_id).first()
        sess = db.query(InvocationSession).filter(InvocationSession.session_id == session_id).first()
        if inv:
            inv.client_done_time = client_done_time
            inv.client_duration_ms = compute_client_duration(client_invoke_time, client_done_time)
            if agent_start_time_val is not None:
                inv.agent_start_time = agent_start_time_val
                inv.cold_start_latency_ms = compute_cold_start(client_invoke_time, agent_start_time_val)
            inv.response_text = "".join(response_chunks) if response_chunks else None
            inv.thinking_text = "\n".join(thinking_chunks) if thinking_chunks else None
            apply_usage(inv, usage_result)
            inv.compute_cost = compute_cost
            inv.compute_cpu_cost = compute_cpu_cost
            inv.compute_memory_cost = compute_memory_cost
            inv.cost_source = cost_source
            inv.memory_retrievals = memory_retrievals
            inv.memory_events_sent = memory_events_sent
            inv.memory_estimated_cost = memory_estimated_cost
            inv.stm_cost = stm_cost
            inv.ltm_cost = ltm_cost
            if agentcore_req_id:
                inv.request_id = agentcore_req_id
            inv.status = "complete"
        if sess:
            sess.status = "complete"
        db.commit()
        logger.info("[finalize] Completed finalization for invocation %s (cost_source=%s usage_source=%s cost=%s)",
                     invocation_id, cost_source, usage_result.usage_source, usage_result.estimated_cost)
    except Exception as e:
        db.rollback()
        logger.exception("[finalize] DB update failed for invocation %s: %s", invocation_id, e)
    finally:
        db.close()


async def invoke_agent_stream(
    agent: Agent,
    session: InvocationSession,
    invocation: Invocation,
    db: Session,
    client_invoke_time: float,
    prompt: str,
    access_token: str | None = None,
    token_source: str | None = None,
    actor_id: str | None = None,
    runtime_model_id: str | None = None,
    dynamic_mcp_servers: list[dict[str, Any]] | None = None,
    approval_policies: list[dict[str, Any]] | None = None,
    supports_elicitation: bool = False,
    user_access_token: str | None = None,
    delegation_mode: str = "m2m",
    usage_warnings: list[str] | None = None,
    guardrail_override: dict[str, str] | None = None,
    run_limits: RunLimits | None = None,
    run_limits_clamped: list[str] | None = None,
) -> AsyncGenerator[str, None]:
    """
    Invoke the agent and yield SSE events as the response streams.

    If the client disconnects mid-stream, a background thread drains the
    remaining agent response and completes metrics computation so that
    token counts and costs are always captured.

    Yields:
        SSE formatted events: session_start, chunk, session_end, error
    """
    session_id = session.session_id
    invocation_id = invocation.invocation_id

    # Extract model_id and runtime context for finalization
    config_map = {e.key: e.value for e in agent.config_entries}
    import json as _json
    agent_model_id = None
    config_json_str = config_map.get("AGENT_CONFIG_JSON", "")
    if config_json_str:
        try:
            agent_model_id = _json.loads(config_json_str).get("model_id")
        except (json.JSONDecodeError, TypeError):
            pass

    # Override with runtime model selection (already validated by caller)
    if runtime_model_id:
        logger.info("Runtime model override: %s (default: %s)", runtime_model_id, agent_model_id)
        agent_model_id = runtime_model_id
    invocation.model_id = agent_model_id
    invocation.model_family = get_model_family(agent_model_id) if agent_model_id else None

    runtime_id = agent.runtime_id
    qualifier = session.qualifier
    region = agent.region

    # Update invocation with invoke time
    invocation.client_invoke_time = client_invoke_time
    invocation.status = "streaming"
    session.status = "streaming"
    finalized = False
    db.commit()

    # Yield session_start event
    session_start_data: dict[str, Any] = {
        "session_id": session_id,
        "invocation_id": invocation_id,
        "client_invoke_time": client_invoke_time,
        "user_id": session.user_id,
    }
    if token_source:
        session_start_data["token_source"] = token_source
    if usage_warnings:
        session_start_data["usage_warnings"] = usage_warnings
    if access_token:
        session_start_data["has_token"] = True
        token_summary = _extract_token_summary(access_token, "user", token_source)
        if token_summary:
            session_start_data["user_token"] = token_summary
    session_start_data["delegation_mode"] = delegation_mode
    if delegation_mode == "obo":
        session_start_data["has_user_access_token"] = bool(user_access_token)
    _add_run_limits(session_start_data, run_limits, run_limits_clamped)
    yield format_sse_event("session_start", session_start_data)

    # Validate OBO precondition: user access token must be present
    if delegation_mode == "obo" and not user_access_token:
        error_msg = (
            "OBO delegation is configured for this agent but no user access token "
            "is available. Sign in via the same identity provider as the agent "
            "authorizer, or select a credential that forwards the user token."
        )
        logger.error(
            "OBO precondition failed for agent %s session %s: missing user_access_token",
            agent.id, session_id,
        )
        invocation.status = "error"
        invocation.error_message = error_msg
        session.status = "error"
        db.commit()
        yield format_sse_event("error", {"message": error_msg, "code": "obo_missing_user_token"})
        return

    # Shared state between streaming and finalization
    response_chunks: list[str] = []
    thinking_chunks: list[str] = []
    usage = UsageCollector()
    chunk_generator = None
    stream_drained = False
    aws_request_id: str | None = None

    try:
        # Call invoke_agent service (returns a synchronous generator)
        chunk_generator = invoke_agent(
            arn=agent.arn,
            qualifier=qualifier,
            session_id=session_id,
            prompt=prompt,
            region=region,
            access_token=access_token,
            actor_id=actor_id,
            dynamic_mcp_servers=dynamic_mcp_servers,
            runtime_model_id=runtime_model_id,
            approval_policies=approval_policies,
            supports_elicitation=supports_elicitation,
            user_access_token=user_access_token,
            guardrail=guardrail_override,
            run_limits=run_limits.to_dict() if run_limits else None,
        )

        # Stream chunks to frontend. Each next() call on the synchronous
        # generator blocks while waiting for boto3's StreamingBody. Running
        # it in a thread via asyncio.to_thread keeps the event loop free so
        # uvicorn can flush each SSE event to the client in real-time.
        _sentinel = object()

        def _next_chunk():
            return next(chunk_generator, _sentinel)

        while True:
            chunk = await asyncio.to_thread(_next_chunk)
            if chunk is _sentinel:
                break

            if chunk.get("type") == "text":
                text_content = chunk["content"]
                response_chunks.append(text_content)
                yield format_sse_event("chunk", {"text": text_content})
            elif chunk.get("type") == "structured":
                structured = chunk["content"]
                if isinstance(structured, dict):
                    logger.info("Structured event keys: %s", list(structured.keys()))
                    # Token usage the agent measured for this leg (issue #94).
                    # Recorded, not relayed: session_end carries the total.
                    if "usage" in structured:
                        usage.record_agent_event(structured["usage"])
                        continue
                    # Guardrail intervention/detection reported by the agent
                    # runtime (issue #17) — Loom only relays it.
                    guardrail_evt = structured.get("guardrail")
                    if isinstance(guardrail_evt, dict):
                        yield format_sse_event("guardrail", sanitize_guardrail_event(guardrail_evt))
                        continue
                    # A run limit ended the agent's loop (issue #97).
                    limit_evt = sanitize_limit_reached(structured.get("limit_reached"))
                    if limit_evt:
                        yield format_sse_event("limit_reached", limit_evt)
                        continue
                    # Tool use event forwarded from the agent handler
                    tool_use = structured.get("tool_use")
                    if isinstance(tool_use, dict) and tool_use.get("name"):
                        logger.info("Tool use event: %s", tool_use["name"])
                        yield format_sse_event("tool_use", {"name": tool_use["name"]})
                        continue
                    # OBO token info event from agent
                    token_info = structured.get("token_info")
                    if isinstance(token_info, dict):
                        logger.info("Token info event: type=%s provider=%s", token_info.get("token_type"), token_info.get("credential_provider"))
                        yield format_sse_event("token_info", _safe_token_info(token_info))
                        continue
                    # MCP elicitation: tool paused waiting for user input
                    elicitation_data = structured.get("elicitation")
                    if isinstance(elicitation_data, dict):
                        elicit_id = elicitation_data.get("id", "")
                        logger.info("MCP elicitation request: id=%s", elicit_id)

                        from app.routers.approvals import create_approval_request, wait_for_approval
                        request_id = create_approval_request(requester_id=session.user_id)

                        yield format_sse_event("elicitation_request", {
                            "elicitation_id": elicit_id,
                            "request_id": request_id,
                            "message": elicitation_data.get("message", ""),
                            "schema": elicitation_data.get("schema"),
                        })

                        decision = await wait_for_approval(request_id, timeout=300.0)
                        decision_str = decision.get("decision", "timeout")

                        if decision_str == "approved":
                            elicit_action = "accept"
                            elicit_content = decision.get("content", {})
                        else:
                            elicit_action = "decline"
                            elicit_content = None

                        # Re-invoke agent to unblock the elicitation callback
                        resume_generator = invoke_agent(
                            arn=agent.arn,
                            qualifier=qualifier,
                            session_id=session_id,
                            prompt="",
                            region=region,
                            access_token=access_token,
                            actor_id=actor_id,
                            dynamic_mcp_servers=None,
                            runtime_model_id=runtime_model_id,
                            supports_elicitation=True,
                            elicitation_response={"action": elicit_action, "content": elicit_content},
                            user_access_token=user_access_token,
                            guardrail=guardrail_override,
                            run_limits=run_limits.to_dict() if run_limits else None,
                        )

                        def _next_elicit_resume():
                            return next(resume_generator, _sentinel)

                        while True:
                            rchunk = await asyncio.to_thread(_next_elicit_resume)
                            if rchunk is _sentinel:
                                break
                            if rchunk.get("type") == "text":
                                text_c = rchunk["content"]
                                response_chunks.append(text_c)
                                yield format_sse_event("chunk", {"text": text_c})
                            elif rchunk.get("type") == "structured":
                                rs = rchunk["content"]
                                if isinstance(rs, dict):
                                    if "usage" in rs:
                                        usage.record_agent_event(rs["usage"])
                                        continue
                                    rguard = rs.get("guardrail")
                                    if isinstance(rguard, dict):
                                        yield format_sse_event("guardrail", sanitize_guardrail_event(rguard))
                                    rlimit = sanitize_limit_reached(rs.get("limit_reached"))
                                    if rlimit:
                                        yield format_sse_event("limit_reached", rlimit)
                                    rtool = rs.get("tool_use")
                                    if isinstance(rtool, dict) and rtool.get("name"):
                                        yield format_sse_event("tool_use", {"name": rtool["name"]})
                                    rdata = rs.get("data")
                                    if isinstance(rdata, str) and rdata:
                                        response_chunks.append(rdata)
                                        yield format_sse_event("chunk", {"text": rdata})
                        continue
                    # Strands interrupt: agent paused waiting for approval
                    interrupt_data = structured.get("interrupt")
                    if isinstance(interrupt_data, dict):
                        interrupts = interrupt_data.get("interrupts", [])
                        logger.info("Agent interrupted with %d pending approval(s)", len(interrupts))
                        for intr in interrupts:
                            from app.routers.approvals import create_approval_request, wait_for_approval
                            request_id = create_approval_request(requester_id=session.user_id)
                            approval_event = {
                                "request_id": request_id,
                                "interrupt_id": intr.get("id", ""),
                                "interrupt_name": intr.get("name", ""),
                                "tool_name": intr.get("reason", {}).get("tool_name", intr.get("name", "")),
                                **_agent_tool_input_fields(intr.get("reason", {})),
                                "policy_name": intr.get("reason", {}).get("policy_name", ""),
                                "policy_type": intr.get("reason", {}).get("policy_type", "loop_hook"),
                                "approval_mode": intr.get("reason", {}).get("approval_mode", "require_approval"),
                                "timeout_seconds": intr.get("reason", {}).get("timeout_seconds", 300),
                                "session_id": session_id,
                            }
                            yield format_sse_event("approval_request", approval_event)

                            timeout = intr.get("reason", {}).get("timeout_seconds", 300)
                            decision = await wait_for_approval(request_id, timeout=float(timeout))
                            decision_str = decision.get("decision", "timeout")
                            decision_reason = decision.get("reason")
                            if approval_event["tool_input_truncated"] and decision_str in ("approved", "trusted"):
                                # Nobody saw all of the input, so it can't be approved.
                                decision_str = "rejected"
                                decision_reason = _TRUNCATED_DENIAL_REASON
                            yield format_sse_event("approval_resolved", {
                                "request_id": request_id,
                                "status": decision_str,
                                "decided_by": decision.get("decided_by"),
                                "reason": decision_reason,
                            })

                            # Map decision to interrupt response value
                            if decision_str == "approved":
                                response_value = "y"
                            elif decision_str == "trusted":
                                response_value = "t"
                            else:
                                response_value = "n"

                            # Re-invoke agent with interruptResponse to resume
                            interrupt_response_payload = [
                                {"interruptResponse": {"interruptId": intr["id"], "name": intr["name"], "response": response_value}}
                            ]
                            resume_generator = invoke_agent(
                                arn=agent.arn,
                                qualifier=qualifier,
                                session_id=session_id,
                                prompt="",
                                region=region,
                                access_token=access_token,
                                actor_id=actor_id,
                                dynamic_mcp_servers=None,
                                runtime_model_id=runtime_model_id,
                                interrupt_response=interrupt_response_payload,
                                user_access_token=user_access_token,
                                guardrail=guardrail_override,
                                run_limits=run_limits.to_dict() if run_limits else None,
                            )

                            def _next_resume():
                                return next(resume_generator, _sentinel)

                            while True:
                                rchunk = await asyncio.to_thread(_next_resume)
                                if rchunk is _sentinel:
                                    break
                                if rchunk.get("type") == "text":
                                    text_c = rchunk["content"]
                                    response_chunks.append(text_c)
                                    yield format_sse_event("chunk", {"text": text_c})
                                elif rchunk.get("type") == "structured":
                                    rs = rchunk["content"]
                                    if isinstance(rs, dict):
                                        if "usage" in rs:
                                            usage.record_agent_event(rs["usage"])
                                            continue
                                        rguard = rs.get("guardrail")
                                        if isinstance(rguard, dict):
                                            yield format_sse_event("guardrail", sanitize_guardrail_event(rguard))
                                        rlimit = sanitize_limit_reached(rs.get("limit_reached"))
                                        if rlimit:
                                            yield format_sse_event("limit_reached", rlimit)
                                        rtool = rs.get("tool_use")
                                        if isinstance(rtool, dict) and rtool.get("name"):
                                            yield format_sse_event("tool_use", {"name": rtool["name"]})
                                        rdata = rs.get("data")
                                        if isinstance(rdata, str) and rdata:
                                            response_chunks.append(rdata)
                                            yield format_sse_event("chunk", {"text": rdata})
                        continue
                    # Legacy: direct approval_request events (harness mode)
                    approval_req = structured.get("approval_request")
                    if isinstance(approval_req, dict):
                        logger.info("Approval request: %s", approval_req.get("request_id"))
                        yield format_sse_event("approval_request", approval_req)
                        continue
                    approval_res = structured.get("approval_resolved")
                    if isinstance(approval_res, dict):
                        yield format_sse_event("approval_resolved", approval_res)
                        continue
                    # Strands SDK text delta: {"data": "token"}
                    data = structured.get("data")
                    if isinstance(data, str) and data:
                        response_chunks.append(data)
                        yield format_sse_event("chunk", {"text": data})
                    # Extract thinking/reasoning data
                    thinking = structured.get("thinking") or structured.get("reasoning")
                    if thinking:
                        thinking_chunks.append(str(thinking))

        stream_drained = True

        # Client is still connected — run finalization inline using the
        # request DB session (avoids cross-session issues with SQLite).
        client_done_time = time.time()
        invocation.client_done_time = client_done_time
        invocation.client_duration_ms = compute_client_duration(client_invoke_time, client_done_time)

        # Retrieve CloudWatch logs for cold start latency and memory telemetry
        try:
            log_group = derive_log_group(runtime_id, qualifier)
            start_time_ms = int(client_invoke_time * 1000)
            logger.info("Fetching CloudWatch logs: log_group=%s session_id=%s start_time_ms=%d",
                        log_group, session_id, start_time_ms)

            events = await asyncio.to_thread(
                lambda: get_log_events(
                    log_group=log_group,
                    session_id=session_id,
                    region=region,
                    start_time_ms=start_time_ms,
                    limit=100,
                    max_retries=6,
                    retry_interval=5.0,
                    required_marker="LOOM_MEMORY_TELEMETRY",
                )
            )

            if events:
                logger.info("Found %d CloudWatch log events for session %s", len(events), session_id)

                # Extract AgentCore request ID for correlation
                agentcore_req_id = parse_agentcore_request_id(events)
                if agentcore_req_id:
                    aws_request_id = agentcore_req_id
                    invocation.request_id = agentcore_req_id
                    logger.info("Parsed AgentCore request_id=%s for invocation %s", agentcore_req_id, invocation_id)

                agent_start_time = parse_agent_start_time(events)
                if agent_start_time is not None:
                    invocation.agent_start_time = agent_start_time
                    invocation.cold_start_latency_ms = compute_cold_start(client_invoke_time, agent_start_time)
                    logger.info("Computed cold_start_latency_ms=%.1f agent_start_time=%.3f",
                                invocation.cold_start_latency_ms, agent_start_time)

                mem_telemetry = parse_memory_telemetry(events)
                if mem_telemetry["retrievals"] > 0 or mem_telemetry["events_sent"] > 0:
                    invocation.memory_retrievals = mem_telemetry["retrievals"]
                    invocation.memory_events_sent = mem_telemetry["events_sent"]
                    stm_cost = mem_telemetry["events_sent"] / 1000 * 0.25
                    ltm_retrieval_cost = mem_telemetry["retrievals"] / 1000 * 0.50
                    invocation.memory_estimated_cost = round(stm_cost + ltm_retrieval_cost, 6)
            else:
                logger.warning("No CloudWatch log events found for session %s after retries", session_id)
        except Exception as cw_err:
            logger.exception("CloudWatch retrieval failed for session %s: %s", session_id, cw_err)

        # Persist accumulated content
        invocation.response_text = "".join(response_chunks) if response_chunks else None
        invocation.thinking_text = "\n".join(thinking_chunks) if thinking_chunks else None

        # Token usage: what the agent reported, else an estimate (CountTokens
        # API, falling back to a heuristic) from the prompt and response.
        output_text = "".join(response_chunks) if response_chunks else ""
        usage_result = await asyncio.to_thread(
            finalize_usage, usage, agent_model_id, prompt, output_text, region,
        )

        # Compute cost: estimate from measured duration using default resource allocation.
        duration_seconds = client_done_time - client_invoke_time
        compute_cpu_cost, compute_memory_cost, compute_cost = _estimate_compute_costs(duration_seconds)
        cost_source = "estimated"
        logger.info("Estimated compute cost from %.1fs duration: cpu=$%s mem=$%s total=$%s",
                     duration_seconds, compute_cpu_cost, compute_memory_cost, compute_cost)

        # Memory cost breakdown (STM create events + LTM retrieve records)
        stm_cost = invocation.stm_cost
        ltm_cost = invocation.ltm_cost
        if invocation.memory_events_sent and invocation.memory_events_sent > 0:
            stm_cost = round(invocation.memory_events_sent / 1000 * 0.25, 6)
        if invocation.memory_retrievals and invocation.memory_retrievals > 0:
            ltm_cost = round(invocation.memory_retrievals / 1000 * 0.50, 6)

        # Note: idle costs are NOT set here — they are backfilled when the
        # session enters idle state (see _backfill_idle_costs).
        apply_usage(invocation, usage_result)
        invocation.compute_cost = compute_cost
        invocation.compute_cpu_cost = compute_cpu_cost
        invocation.compute_memory_cost = compute_memory_cost
        invocation.cost_source = cost_source
        invocation.stm_cost = stm_cost
        invocation.ltm_cost = ltm_cost
        invocation.status = "complete"
        session.status = "complete"
        finalized = True
        db.commit()

        yield format_sse_event("session_end", {
            "session_id": session_id,
            "invocation_id": invocation_id,
            "request_id": aws_request_id,
            "qualifier": qualifier,
            "client_invoke_time": client_invoke_time,
            "client_done_time": client_done_time,
            "client_duration_ms": invocation.client_duration_ms,
            "cold_start_latency_ms": invocation.cold_start_latency_ms,
            "agent_start_time": invocation.agent_start_time,
            **usage_event_fields(usage_result),
            "compute_cost": compute_cost,
            "compute_cpu_cost": round(compute_cpu_cost * (1.0 - _get_io_discount(db)), 6),
            "compute_memory_cost": compute_memory_cost,
            "memory_retrievals": invocation.memory_retrievals,
            "memory_events_sent": invocation.memory_events_sent,
            "memory_estimated_cost": invocation.memory_estimated_cost,
            "stm_cost": stm_cost,
            "ltm_cost": ltm_cost,
        })

    except Exception as e:
        # Full exception details go to the server log only. The caller (and
        # invocation history, which the same users read) gets
        # public_error_message, which keeps AWS's own error text but not the
        # raw response or an arbitrary exception's internals.
        error_detail = str(e)
        if hasattr(e, "response"):
            try:
                error_detail = f"{error_detail} | Response: {e.response}"
            except Exception:
                pass
        logger.error("Invocation %s failed for agent %s session %s (token_source=%s): %s",
                      invocation_id, agent.id, session_id, token_source, error_detail)
        public_detail = public_error_message(e, reference=invocation_id)
        client_done_time = time.time()
        invocation.client_done_time = client_done_time
        invocation.client_duration_ms = compute_client_duration(client_invoke_time, client_done_time)
        invocation.status = "error"
        invocation.error_message = public_detail
        session.status = "error"
        finalized = True
        db.commit()

        yield format_sse_event("error", {
            "message": f"Invocation failed: {public_detail}"
        })

    finally:
        # If finalization hasn't run (client disconnected mid-stream or
        # during post-processing), spawn a background thread to drain
        # remaining chunks and compute metrics.
        if not finalized:
            remaining_gen = chunk_generator if not stream_drained else None
            logger.info("Client disconnected for invocation %s; spawning background finalization", invocation_id)
            thread = threading.Thread(
                target=_finalize_invocation,
                args=(
                    invocation_id, session_id, runtime_id, qualifier, region,
                    agent_model_id, prompt, response_chunks, thinking_chunks,
                    client_invoke_time, remaining_gen, usage,
                ),
                daemon=True,
            )
            thread.start()


async def invoke_harness_agent_stream(
    agent: Agent,
    session: InvocationSession,
    invocation: Invocation,
    db: Session,
    client_invoke_time: float,
    prompt: str,
    actor_id: str | None = None,
    runtime_model_id: str | None = None,
    access_token: str | None = None,
    token_source: str | None = None,
    dynamic_tools: list[dict[str, Any]] | None = None,
    user_access_token: str | None = None,
    delegation_mode: str = "m2m",
    usage_warnings: list[str] | None = None,
    guardrail_override: dict[str, str] | None = None,
    run_limits: RunLimits | None = None,
    run_limits_clamped: list[str] | None = None,
    allowed_tools: list[str] | None = None,
    caller_tools: list[dict[str, Any]] | None = None,
    resume_results: list[dict[str, Any]] | None = None,
    run_settings: dict[str, Any] | None = None,
    restore_pending: str | None = None,
) -> AsyncGenerator[str, None]:
    """Invoke a harness-deployed agent and yield SSE events.

    Translates the harness streaming response to the same SSE format as
    invoke_agent_stream so the frontend works without modification.

    Caller-defined inline functions (issue #97): ``caller_tools`` are the
    run's harness inline_function tools. When the run stops on calls the
    caller answers, their details and ``run_settings`` are kept on the
    session, a ``tool_call_request`` event lists them and the stream ends.
    ``resume_results`` starts the run again from the caller's results
    instead of a prompt; ``restore_pending`` is the session's pending record
    to put back if the harness never took them.
    """
    session_id = session.session_id
    invocation_id = invocation.invocation_id

    config_map = {e.key: e.value for e in agent.config_entries}
    import json as _json
    agent_model_id = None
    agent_provider = "bedrock"
    agent_litellm_api_key_arn = None
    agent_litellm_api_base = None
    config_json_str = config_map.get("AGENT_CONFIG_JSON", "")
    if config_json_str:
        try:
            _harness_cfg = _json.loads(config_json_str)
            agent_model_id = _harness_cfg.get("model_id")
            agent_provider = _harness_cfg.get("provider") or "bedrock"
            agent_litellm_api_key_arn = _harness_cfg.get("litellm_api_key_credential_provider_arn") or None
            agent_litellm_api_base = _harness_cfg.get("base_url") or None
        except (json.JSONDecodeError, TypeError):
            pass

    if runtime_model_id:
        agent_model_id = runtime_model_id
    invocation.model_id = agent_model_id
    invocation.model_family = get_model_family(agent_model_id) if agent_model_id else None

    # Guardrails (issue #17): an InvokeHarness `model` override replaces the
    # harness's whole model config for this call, so whenever Loom sends one
    # (runtime model or guardrail selection) it must carry the guardrail too.
    harness_guardrail_block = guardrail_block_from_config_json(config_json_str)
    harness_additional = harness_additional_params(harness_guardrail_block, guardrail_override)
    harness_model_override = runtime_model_id or (agent_model_id if guardrail_override else None)
    harness_guardrail_ref = guardrail_override or (
        {
            "guardrail_id": harness_guardrail_block.get("guardrail_id", ""),
            "guardrail_version": harness_guardrail_block.get("guardrail_version", ""),
        }
        if harness_guardrail_block else None
    )

    # Build tools with OAuth2 M2M tokens injected for this invocation.
    # Each MCP server has its own OAuth2 credentials — resolve a
    # client_credentials token per server and inject as a Bearer header.
    invoke_tools: list[dict[str, Any]] | None = None
    deploy_tools: list[dict[str, Any]] = []
    parsed_harness_config: dict[str, Any] = {}
    if config_json_str:
        try:
            parsed_config = _json.loads(config_json_str)
            if isinstance(parsed_config, dict):
                parsed_harness_config = parsed_config
            harness_config = parsed_config.get("harness_config", {})
            configured_tools = harness_config.get("tools", [])
            deploy_tools = harness_config.get("deploy_tools", [])
            mcp_servers_config = parsed_config.get("integrations", {}).get("mcp_servers", [])

            # Build name → auth_type lookup from stored config
            mcp_auth_map: dict[str, str] = {}
            mcp_url_map: dict[str, str] = {}
            for mcp_cfg in mcp_servers_config:
                mcp_auth_map[mcp_cfg["name"]] = mcp_cfg.get("auth_type", "none")
                mcp_url_map[mcp_cfg["name"]] = mcp_cfg.get("endpoint_url", "")

            # Pre-fetch OAuth2 tokens for MCP servers that need them
            mcp_tokens: dict[str, str] = {}
            if any(v == "oauth2" for v in mcp_auth_map.values()):
                from app.services.mcp import _get_oauth2_token
                oauth2_names = [n for n, t in mcp_auth_map.items() if t == "oauth2"]
                oauth2_servers = db.query(McpServer).filter(McpServer.name.in_(oauth2_names)).all()
                for server in oauth2_servers:
                    # The stored config only records names, so a deleted or
                    # renamed server's name can later belong to a different
                    # row (possibly another group's). Only mint a server's
                    # credentials when its live endpoint is the URL this
                    # agent was deployed against; otherwise the token would
                    # go to a host that server never pointed at.
                    if server.endpoint_url != mcp_url_map.get(server.name):
                        logger.warning(
                            "Skipping OAuth2 token for MCP server '%s': endpoint differs from deploy-time config",
                            server.name,
                        )
                        continue
                    token = _get_oauth2_token(server)
                    if token:
                        mcp_tokens[server.name] = token
                    else:
                        logger.warning("Failed to get OAuth2 token for MCP server '%s'", server.name)

            if configured_tools:
                invoke_tools = []
                for tool in configured_tools:
                    tool_copy = _json.loads(_json.dumps(tool))
                    tool_name = tool_copy.get("name", "")
                    remote_mcp = (tool_copy.get("config") or {}).get("remoteMcp")
                    if (
                        remote_mcp
                        and tool_name in mcp_tokens
                        and remote_mcp.get("url") == mcp_url_map.get(tool_name)
                    ):
                        headers = remote_mcp.get("headers") or {}
                        headers["Authorization"] = f"Bearer {mcp_tokens[tool_name]}"
                        remote_mcp["headers"] = headers
                    invoke_tools.append(tool_copy)
        except (ValueError, TypeError):
            pass

    if dynamic_tools:
        if invoke_tools is None:
            invoke_tools = []
        existing_by_name = {
            tool.get("name"): tool
            for tool in invoke_tools
            if tool.get("name")
        }
        for tool in dynamic_tools:
            existing = existing_by_name.get(tool.get("name"))
            if existing is None:
                invoke_tools.append(_json.loads(_json.dumps(tool)))
                continue

            # The deployed harness stores only the connector URL. Invocation
            # data carries user-scoped credentials; merge those headers into
            # the configured tool instead of dropping the duplicate by name.
            dynamic_remote = (tool.get("config") or {}).get("remoteMcp") or {}
            existing_url = (
                (existing.get("config") or {}).get("remoteMcp") or {}
            ).get("url")
            if (
                existing.get("type") != "remote_mcp"
                or existing_url != dynamic_remote.get("url")
            ):
                # Same name, different endpoint: never hand the invoker's
                # credentials to a configured tool pointing elsewhere. The
                # connector resolved from the bound record replaces it.
                existing.clear()
                existing.update(_json.loads(_json.dumps(tool)))
                continue
            dynamic_headers = dynamic_remote.get("headers") or {}
            if dynamic_headers:
                existing_remote = (
                    existing.setdefault("config", {})
                    .setdefault("remoteMcp", {})
                )
                existing_headers = existing_remote.get("headers") or {}
                existing_headers.update(dynamic_headers)
                existing_remote["headers"] = existing_headers

    invoke_tools = with_server_built_tools(invoke_tools, deploy_tools)
    if caller_tools:
        # Invoke-time tools replace the harness's configured ones, so the
        # caller's tools go on top of the full list.
        if invoke_tools is None:
            invoke_tools = with_server_built_tools([], deploy_tools) or []
        invoke_tools = [*invoke_tools, *(_json.loads(_json.dumps(t)) for t in caller_tools)]

    invocation.client_invoke_time = client_invoke_time
    invocation.status = "streaming"
    session.status = "streaming"
    db.commit()

    harness_start_data: dict[str, Any] = {
        "session_id": session_id,
        "invocation_id": invocation_id,
        "client_invoke_time": client_invoke_time,
        "user_id": session.user_id,
        "has_token": bool(access_token),
        "token_source": token_source,
        "delegation_mode": delegation_mode,
        "has_user_access_token": bool(user_access_token) if delegation_mode == "obo" else None,
    }
    if access_token:
        harness_token_summary = _extract_token_summary(access_token, "user", token_source)
        if harness_token_summary:
            harness_start_data["user_token"] = harness_token_summary
    _add_run_limits(harness_start_data, run_limits, run_limits_clamped, allowed_tools)
    if usage_warnings:
        harness_start_data["usage_warnings"] = usage_warnings
    yield format_sse_event("session_start", harness_start_data)

    if delegation_mode == "obo" and not user_access_token:
        error_msg = (
            "OBO delegation is configured for this harness agent but no user "
            "access token is available. Sign in via the agent's identity provider."
        )
        logger.error(
            "OBO precondition failed for harness agent %s session %s: missing user_access_token",
            agent.id, session_id,
        )
        invocation.status = "error"
        invocation.error_message = error_msg
        session.status = "error"
        db.commit()
        yield format_sse_event("error", {"message": error_msg, "code": "obo_missing_user_token"})
        return

    response_chunks: list[str] = []
    usage = UsageCollector(measured_source=USAGE_SOURCE_HARNESS)
    legs = HarnessLegTracker(usage, agent_model_id, agent.region)
    run_kwargs = _harness_run_kwargs(run_limits, allowed_tools)
    # Calls a stop can be waiting on (issue #97): the caller's own tools,
    # which go back to the caller, and the agent's inline functions, which go
    # through the approval flow. Anything else is ignored: a built-in tool's
    # message also ends with stopReason tool_use, and the harness runs those.
    caller_answered = {t["name"] for t in caller_tools or []}
    inline_names = inline_function_names(parsed_harness_config) | caller_answered
    pending_calls: list[dict[str, Any]] | None = None
    first_leg = {"received": False}

    def _resume(results: list[dict[str, Any]]):
        from app.services.harness import resume_harness_stream

        legs.start("\n".join(r["content"] for r in results))
        return resume_harness_stream(
            harness_arn=agent.arn,
            session_id=session_id,
            results=results,
            region=agent.region,
            tools=invoke_tools,
            access_token=access_token,
            actor_id=actor_id,
            user_access_token=user_access_token,
            guardrail_ref=harness_guardrail_ref,
            model_id=harness_model_override,
            provider=agent_provider,
            litellm_api_key_arn=agent_litellm_api_key_arn,
            litellm_api_base=agent_litellm_api_base,
            additional_params=harness_additional,
            **run_kwargs,
        )

    async def _drain(generator: Any, holder: dict[str, Any]) -> AsyncGenerator[str, None]:
        """Relay one leg's chunks as SSE; leave its tool_use_stop in holder."""
        sentinel = object()
        while True:
            chunk = await asyncio.to_thread(next, generator, sentinel)
            if chunk is sentinel:
                return
            holder["received"] = True
            kind = chunk.get("type")
            if kind == "text":
                text_content = chunk["content"]
                response_chunks.append(text_content)
                legs.add_text(text_content)
                yield format_sse_event("chunk", {"text": text_content})
            elif kind == "tool_use_stop":
                holder["stop"] = chunk["content"]
            elif kind == "metadata":
                legs.add_metadata(chunk.get("content", {}))
            elif kind == "structured":
                structured = chunk["content"]
                if not isinstance(structured, dict):
                    continue
                guardrail_evt = structured.get("guardrail")
                if isinstance(guardrail_evt, dict):
                    yield format_sse_event("guardrail", sanitize_guardrail_event(guardrail_evt))
                limit_evt = sanitize_limit_reached(structured.get("limit_reached"))
                if limit_evt:
                    yield format_sse_event("limit_reached", limit_evt)
                tool_use = structured.get("tool_use")
                if isinstance(tool_use, dict) and tool_use.get("name"):
                    yield format_sse_event("tool_use", {"name": tool_use["name"]})
                approval_req = structured.get("approval_request")
                if isinstance(approval_req, dict):
                    yield format_sse_event("approval_request", approval_req)
                approval_res = structured.get("approval_resolved")
                if isinstance(approval_res, dict):
                    yield format_sse_event("approval_resolved", approval_res)
                elicitation_req = structured.get("elicitation_request")
                if isinstance(elicitation_req, dict):
                    yield format_sse_event("elicitation_request", elicitation_req)

    async def _approve(call: dict[str, Any], holder: dict[str, Any]) -> AsyncGenerator[str, None]:
        """Human confirmation for one inline call; its toolResult goes in holder."""
        from app.routers.approvals import create_approval_request, wait_for_approval

        tool_use_id = call["tool_use_id"]
        tool_name = call.get("tool_name") or CONFIRMATION_TOOL
        tool_input = call.get("tool_input") or {}
        logger.info("HITL inline function called: tool=%s id=%s input=%s", tool_name, tool_use_id, json.dumps(tool_input))

        request_id = create_approval_request(requester_id=session.user_id)
        approval_event = {
            "request_id": request_id,
            "tool_name": tool_name,
            **format_tool_input(tool_input),
            "policy_name": tool_input.get("risk_level", ""),
            "policy_type": "inline_function",
            "approval_mode": "require_approval",
            "timeout_seconds": 300,
            "session_id": session_id,
        }
        logger.info("HITL approval_request: %s", json.dumps(approval_event))
        yield format_sse_event("approval_request", approval_event)

        decision = await wait_for_approval(request_id, timeout=300.0)
        decision_str = decision.get("decision", "timeout")
        decision_reason = decision.get("reason")
        if approval_event["tool_input_truncated"] and decision_str in ("approved", "trusted"):
            # Nobody saw all of the input, so it can't be approved.
            decision_str = "rejected"
            decision_reason = _TRUNCATED_DENIAL_REASON
        logger.info(
            "HITL approval decision: request_id=%s decision=%s decided_by=%s reason=%s",
            request_id, decision_str, decision.get("decided_by"), decision_reason,
        )
        yield format_sse_event("approval_resolved", {
            "request_id": request_id,
            "status": decision_str,
            "decided_by": decision.get("decided_by"),
            "reason": decision_reason,
        })
        if decision_str == "approved":
            content = json.dumps({"approved": True, "message": "User approved the action."})
            result_status = "success"
        else:
            content = json.dumps({"approved": False, "message": decision_reason or "User denied the action."})
            result_status = "error"
        holder["result"] = {
            "tool_use_id": tool_use_id, "tool_name": tool_name, "tool_input": tool_input,
            "content": content, "status": result_status,
        }

    try:
        if resume_results:
            chunk_generator = _resume(resume_results)
        else:
            legs.start(prompt)
            chunk_generator = invoke_harness_stream(
                harness_arn=agent.arn,
                session_id=session_id,
                prompt=prompt,
                region=agent.region,
                model_id=harness_model_override,
                actor_id=actor_id,
                access_token=access_token,
                tools=invoke_tools,
                user_access_token=user_access_token,
                provider=agent_provider,
                litellm_api_key_arn=agent_litellm_api_key_arn,
                litellm_api_base=agent_litellm_api_base,
                additional_params=harness_additional,
                guardrail_ref=harness_guardrail_ref,
                **run_kwargs,
            )

        holder: dict[str, Any] = first_leg
        while True:
            async for sse in _drain(chunk_generator, holder):
                yield sse
            stop = holder.get("stop")
            if not stop:
                # The leg ended the turn without a tool call.
                await asyncio.to_thread(legs.finish)
                break
            calls = [
                c for c in stop.get("calls") or [stop]
                if isinstance(c, dict) and c.get("tool_use_id") and c.get("tool_name") in inline_names
            ]
            logger.info("Harness stopped for %d inline call(s): %s", len(calls), [c.get("tool_name") for c in calls])
            # The leg that asked for these tools is over.
            await asyncio.to_thread(legs.finish, [c.get("tool_input") or {} for c in calls])
            if not calls:
                break

            results: list[dict[str, Any]] = []
            for call in calls:
                if call.get("tool_name") in caller_answered:
                    continue
                approval: dict[str, Any] = {}
                async for sse in _approve(call, approval):
                    yield sse
                results.append(approval["result"])

            caller_calls = [
                {"tool_use_id": c["tool_use_id"], "tool_name": c["tool_name"], "tool_input": c.get("tool_input") or {}}
                for c in calls if c.get("tool_name") in caller_answered
            ]
            if caller_calls:
                # The caller answers these: keep them, and any approval
                # results from the same stop, for the resume.
                session.pending_tool_calls = pending_state(invocation_id, caller_calls, results, run_settings or {})
                pending_calls = public_calls(load_pending(session.pending_tool_calls))
                db.commit()
                yield format_sse_event("tool_call_request", {
                    "session_id": session_id,
                    "invocation_id": invocation_id,
                    "tool_calls": pending_calls,
                })
                break

            logger.info("HITL resuming harness with %d result(s)", len(results))
            holder = {}
            chunk_generator = _resume(results)

        client_done_time = time.time()
        invocation.client_done_time = client_done_time
        invocation.client_duration_ms = compute_client_duration(client_invoke_time, client_done_time)
        invocation.response_text = "".join(response_chunks) if response_chunks else None

        # Token usage from the harness metadata of each leg; a leg that
        # reported none was estimated when it ended (HarnessLegTracker).
        output_text = "".join(response_chunks) if response_chunks else ""
        usage_result = await asyncio.to_thread(
            finalize_usage, usage, agent_model_id, prompt, output_text, agent.region,
        )

        duration_seconds = client_done_time - client_invoke_time
        compute_cpu_cost, compute_memory_cost, compute_cost = _estimate_compute_costs(duration_seconds)

        apply_usage(invocation, usage_result)
        invocation.compute_cost = compute_cost
        invocation.compute_cpu_cost = compute_cpu_cost
        invocation.compute_memory_cost = compute_memory_cost
        invocation.cost_source = "harness"
        invocation.status = "complete"
        session.status = "complete"
        db.commit()

        yield format_sse_event("session_end", {
            "session_id": session_id,
            "invocation_id": invocation_id,
            "request_id": None,
            "qualifier": session.qualifier,
            "client_invoke_time": client_invoke_time,
            "client_done_time": client_done_time,
            "client_duration_ms": invocation.client_duration_ms,
            "cold_start_latency_ms": None,
            "agent_start_time": None,
            **usage_event_fields(usage_result),
            "compute_cost": compute_cost,
            "compute_cpu_cost": compute_cpu_cost,
            "compute_memory_cost": compute_memory_cost,
            "memory_retrievals": None,
            "memory_events_sent": None,
            "memory_estimated_cost": None,
            "stm_cost": None,
            "ltm_cost": None,
            # The run is waiting for the caller's tool results (issue #97).
            **({"stop_reason": "tool_use", "pending_tool_calls": pending_calls} if pending_calls else {}),
        })

    except (asyncio.CancelledError, GeneratorExit):
        # The client went away. If the harness never took the results, put the
        # claimed calls back so the caller can resume again.
        if restore_pending and not first_leg["received"]:
            session.pending_tool_calls = restore_pending
            db.commit()
        raise
    except Exception as e:
        logger.error("Harness invocation %s failed for agent %s session %s: %s",
                     invocation_id, agent.id, session_id, e)
        public_detail = public_error_message(e, reference=invocation_id)
        client_done_time = time.time()
        invocation.client_done_time = client_done_time
        invocation.client_duration_ms = compute_client_duration(client_invoke_time, client_done_time)
        invocation.status = "error"
        invocation.error_message = public_detail
        session.status = "error"
        if restore_pending and not first_leg["received"]:
            # The harness never took the results, so the run still waits
            # for them: let the caller send them again.
            session.pending_tool_calls = restore_pending
        db.commit()
        yield format_sse_event("error", {"message": f"Invocation failed: {public_detail}"})


@router.post("/{agent_id}/invoke")
async def invoke_agent_endpoint(
    agent_id: int,
    request_body: InvokeRequest,
    request: Request,
    user: UserInfo = Depends(require_scopes("invoke")),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """
    Invoke an agent and stream the response via Server-Sent Events.

    Returns a text/event-stream with events: session_start, chunk, session_end, error
    """
    # Look up agent
    agent = db.query(Agent).filter(Agent.id == agent_id).first()
    if not agent:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent with ID {agent_id} not found"
        )

    # Validate qualifier
    available_qualifiers = agent.get_available_qualifiers()
    if request_body.qualifier not in available_qualifiers:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Qualifier '{request_body.qualifier}' not available. Available: {available_qualifiers}"
        )

    # ---- Group-based invoke restriction ----
    # Checked BEFORE creating any session/invocation records.
    #
    # This was an inlined copy of check_resource_group_access that skipped the
    # whole check when the agent had no loom:group tag — `if agent_group:`. So
    # when the shared helper was made to fail closed on untagged resources, the
    # copy kept failing open and an untagged agent stayed invokable by anyone
    # holding `invoke`. Calling the helper is the point: the rule lives in one
    # place and cannot drift again.
    check_resource_group_access(agent, user, resource_label="agent")

    # ---- Caller-defined tools and tool-result resumes (issue #97) ----
    agent_config = _agent_config_json(agent)
    resume_raw: str | None = None
    resume_results: list[dict[str, Any]] | None = None
    if (request_body.tools or request_body.tool_results) and agent.source != "harness":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="tools and tool_results are only available for managed agents",
        )
    if request_body.tool_results is not None:
        if not request_body.session_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="tool_results needs the session_id of the run it answers",
            )
        sent = [f for f in RUN_SETTING_FIELDS if getattr(request_body, f) is not None]
        if sent:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A resume continues the run with its own settings and tools; don't send: " + ", ".join(sent),
            )
        waiting = db.query(InvocationSession).filter(
            InvocationSession.agent_id == agent.id,
            InvocationSession.session_id == request_body.session_id,
        ).first()
        if not waiting:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {request_body.session_id} not found for agent {agent_id}",
            )
        if waiting.user_id and waiting.user_id != user.username:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You cannot invoke in a session created by another user",
            )
        resume_raw = waiting.pending_tool_calls
        pending = load_pending(resume_raw)
        if not pending:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This session has no tool calls waiting for results",
            )
        try:
            resume_results = match_tool_results(pending, [r.model_dump() for r in request_body.tool_results])
        except CallerToolError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        stored = pending.get("settings") if isinstance(pending.get("settings"), dict) else {}
        try:
            request_body = InvokeRequest.model_validate({
                **request_body.model_dump(),
                **{f: stored.get(f) for f in RUN_SETTING_FIELDS},
            })
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This session's stored run settings can't be used; start a new session",
            ) from exc

    caller_tool_defs: list[dict[str, Any]] | None = None
    if request_body.tools:
        if not caller_tools_enabled(agent_config):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This agent doesn't accept caller-defined tools; its owner can turn them on",
            )
        connector_names: list[str] = []
        if request_body.connector_ids:
            # Check access before reading names, so an error about a reserved
            # name can't reveal a connector the caller can't use.
            connector_records = db.query(McpServer).filter(McpServer.id.in_(request_body.connector_ids)).all()
            assert_bindable(connector_records, user, resource_label="mcp server")
            connector_names = [r.name for r in connector_records]
        try:
            caller_tool_defs = build_caller_tools(
                [t.model_dump() for t in request_body.tools],
                reserved_tool_names(agent_config, connector_names),
                reserved_tool_prefixes(agent_config, connector_names),
            )
        except CallerToolError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Validate runtime model_id if provided
    runtime_model_id: str | None = None
    if request_body.model_id:
        allowed = agent.get_allowed_model_ids()
        if allowed and request_body.model_id not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Model '{request_body.model_id}' is not in this agent's allowed models: {allowed}",
            )
        runtime_model_id = request_body.model_id

    # Validate per-invocation guardrail selection against the agent's
    # allowlist (fast-fail; the agent runtime re-validates for custom agents).
    guardrail_override = _validate_guardrail_selection(
        agent, request_body.guardrail_id, request_body.guardrail_version,
    )
    run_limits, run_limits_clamped, run_allowed_tools = _resolve_run_settings(
        agent, request_body, [t["name"] for t in caller_tool_defs or []],
    )

    # Pre-flight usage-limit check. Runs before creating or reusing a session,
    # so a blocked request leaves no empty/orphaned session row behind.
    decision = check_agent_usage_limits(db, agent, user.username, user.groups or [], runtime_model_id)
    if decision.enforcement == "block":
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=decision.block_message(),
        )
    if decision.enforcement == "throttle":
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=decision.block_message(),
            headers={"Retry-After": str(decision.retry_after or 1)},
        )

    # Record client invoke time before session creation
    client_invoke_time = time.time()

    # Reuse existing session or create a new one
    if request_body.session_id:
        session = db.query(InvocationSession).filter(
            InvocationSession.agent_id == agent.id,
            InvocationSession.session_id == request_body.session_id,
        ).first()
        if not session:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {request_body.session_id} not found for agent {agent_id}"
            )
        if session.qualifier != request_body.qualifier:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Qualifier mismatch: session uses '{session.qualifier}', request uses '{request_body.qualifier}'"
            )
        # Enforce session ownership: only the original invoker may reuse a session
        if session.user_id and session.user_id != user.username:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You cannot invoke in a session created by another user",
            )
        if resume_raw is not None:
            # Claim the pending calls, so two resumes can't both answer them.
            claimed = db.query(InvocationSession).filter(
                InvocationSession.session_id == session.session_id,
                InvocationSession.pending_tool_calls == resume_raw,
            ).update({InvocationSession.pending_tool_calls: None}, synchronize_session=False)
            db.commit()
            if claimed != 1:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="These tool calls were already answered",
                )
            db.refresh(session)
        else:
            waiting_calls = public_calls(load_pending(session.pending_tool_calls))
            if waiting_calls:
                # The harness refuses a new prompt until they're answered.
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "This session is waiting for results of tool calls ("
                        + ", ".join(str(c["tool_use_id"]) for c in waiting_calls[:10])
                        + "); send them as tool_results with this session_id"
                    ),
                )
        session.status = "pending"
        db.commit()
    else:
        session = InvocationSession(
            agent_id=agent.id,
            session_id=str(uuid.uuid4()),
            qualifier=request_body.qualifier,
            status="pending",
            created_at=datetime.utcnow(),
            user_id=user.username,
            groups=json.dumps(user.groups or []),
        )
        db.add(session)
        db.commit()
        db.refresh(session)

    # Create invocation record within the session. The model is recorded now,
    # not only once the stream starts, so a model- or family-targeted throttle
    # counts this call while it runs (issue #154).
    row_model_id = runtime_model_id or agent.get_default_model_id()
    invocation = Invocation(
        session_id=session.session_id,
        invocation_id=str(uuid.uuid4()),
        status="pending",
        model_id=row_model_id,
        model_family=get_model_family(row_model_id) if row_model_id else None,
        prompt_text=(
            request_body.prompt if resume_results is None
            else "Tool results: " + ", ".join(r["tool_name"] for r in resume_results)
        ),
        created_at=datetime.utcnow(),
    )
    db.add(invocation)
    db.commit()
    db.refresh(invocation)

    # ---- Resolve access token ----
    # Priority: manual token > credential_id (M2M) > user login token > agent config M2M
    # The frontend and agent share the same authorization server, so the user's
    # login token is the primary path. M2M credentials are for future integrations
    # (MCP, A2A) that need service-to-service tokens.
    access_token = None
    token_source = None

    # Priority 0: Use manually provided bearer token
    if request_body.bearer_token:
        access_token = request_body.bearer_token
        token_source = "manual"  # nosec B105 — log label, not a password
        logger.info("Using manually provided bearer token for agent invocation")

    # Priority 1: Use credential_id if provided (M2M for integrations)
    if not access_token and request_body.credential_id:
        cred = db.query(AuthorizerCredential).filter(AuthorizerCredential.id == request_body.credential_id).first()
        if cred and cred.client_secret_arn:
            auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == cred.authorizer_config_id).first()
            # credential_id is caller-supplied and its client secret is used to
            # mint an M2M token that is then handed to the agent. An
            # AuthorizerCredential carries no loom:group of its own, so the
            # owning AuthorizerConfig is what gets checked — otherwise any
            # holder of `invoke` could borrow another group's credential.
            if auth is not None:
                check_resource_group_access(auth, user, resource_label="authorizer")
            if auth and auth.pool_id:
                try:
                    import json as _json
                    region = os.getenv("AWS_REGION", "us-east-1")
                    client_secret = get_secret(cred.client_secret_arn, region)
                    allowed_scopes = _json.loads(auth.allowed_scopes) if auth.allowed_scopes else None
                    token_response = get_cognito_token(
                        pool_id=auth.pool_id,
                        client_id=cred.client_id,
                        client_secret=client_secret,
                        scopes=allowed_scopes or None,
                    )
                    access_token = token_response.get("access_token")
                    token_source = cred.label
                except Exception as e:
                    logger.warning("Failed to get token via credential %s: %s", request_body.credential_id, e)

    # Priority 1.5: Linked user token (cross-IdP authorizer linking)
    logger.info("Token resolution state: access_token=%s, use_linked_token=%s, user.sub=%s",
                bool(access_token), request_body.use_linked_token, user.sub)
    if not access_token:
        agent_auth_config_15 = agent.get_authorizer_config()
        logger.info("Priority 1.5: agent_auth_config=%s", agent_auth_config_15)
        if agent_auth_config_15 and agent_auth_config_15.get("type"):
            # Find the matching AuthorizerConfig by name, pool_id, or discovery_url
            linked_auth = None
            auth_name = agent_auth_config_15.get("name")
            if auth_name:
                linked_auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.name == auth_name).first()
            if not linked_auth and agent_auth_config_15.get("pool_id"):
                linked_auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.pool_id == agent_auth_config_15["pool_id"]).first()
            if not linked_auth and agent_auth_config_15.get("discovery_url"):
                linked_auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.discovery_url == agent_auth_config_15["discovery_url"]).first()
            if linked_auth and linked_auth.user_client_id and linked_auth.discovery_url:
                try:
                    from app.services.authorizer_linking import resolve_access_token as resolve_linked_token
                    region = os.getenv("AWS_REGION", "us-east-1")
                    user_client_secret = get_secret(linked_auth.user_client_secret_arn, region) if linked_auth.user_client_secret_arn else None
                    logger.info("Attempting linked-user token resolution: auth_id=%s, user_sub=%s, authorizer=%s", linked_auth.id, user.sub, linked_auth.name)
                    linked_token = resolve_linked_token(
                        linked_auth.id, user.sub, region,
                        linked_auth.discovery_url, linked_auth.user_client_id, user_client_secret,
                    )
                    if linked_token:
                        access_token = linked_token
                        token_source = "linked-user"  # nosec B105 — log label, not a password
                        logger.info("Using linked-user token for agent invocation (authorizer=%s)", linked_auth.name)
                    else:
                        logger.warning("Linked-user token resolution returned None for authorizer=%s user=%s", linked_auth.name, user.sub)
                except Exception as e:
                    logger.warning("Failed to resolve linked-user token: %s", e)
            else:
                logger.info("No linkable authorizer found for agent config: name=%s, pool_id=%s",
                            auth_name, agent_auth_config_15.get("pool_id"))

    # Priority 2: Forward user's login token (same auth server as agent)
    # Only applies when the agent has an authorizer; non-OAuth agents use SigV4.
    # Skip if user explicitly requested linked token — don't mask linking failures.
    if not access_token and not request_body.use_linked_token:
        agent_auth_config = agent.get_authorizer_config()
        if agent_auth_config and agent_auth_config.get("type"):
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                access_token = auth_header[7:]
                token_source = "user"  # nosec B105 — log label, not a password
                logger.info("Using user login token for agent invocation")

    # Priority 3: Fall back to agent config M2M flow
    if not access_token:
        auth_config = agent.get_authorizer_config()
        if auth_config and auth_config.get("type") == "cognito" and auth_config.get("pool_id"):
            config_map = {e.key: e.value for e in agent.config_entries}
            client_id = config_map.get("COGNITO_CLIENT_ID", "")
            secret_arn = config_map.get("COGNITO_CLIENT_SECRET_ARN", "")
            if client_id and secret_arn:
                try:
                    client_secret = get_secret(secret_arn, agent.region)
                    token_response = get_cognito_token(
                        pool_id=auth_config["pool_id"],
                        client_id=client_id,
                        client_secret=client_secret,
                        scopes=auth_config.get("allowed_scopes") or None,
                    )
                    access_token = token_response.get("access_token")
                    token_source = "agent-config"  # nosec B105 — log label, not a password
                except Exception as e:
                    logger.warning("Failed to get Cognito token for agent %s: %s", agent_id, e)

    logger.info("Invoking agent %s with token_source=%s, has_token=%s",
                agent_id, token_source, bool(access_token))

    # Resolve dynamic MCP connector configs for user-enabled connectors
    dynamic_mcp_servers: list[dict[str, Any]] | None = None
    has_elicitation_connector = False
    if request_body.connector_ids:
        actor_id = user.actor_id
        mcp_records = db.query(McpServer).filter(McpServer.id.in_(request_body.connector_ids)).all()
        # connector_ids comes straight from the request body, and the resolved
        # server's OAuth client secret / admin API key is handed to the runtime
        # for this invocation. An ID the caller cannot read is one they cannot
        # attach.
        assert_bindable(mcp_records, user, resource_label="mcp server")
        dynamic_mcp_servers = []

        for server in mcp_records:
            entry: dict[str, Any] = {
                "name": server.name,
                "enabled": True,
                "transport": server.transport_type,
                "endpoint_url": server.endpoint_url,
            }
            if server.auth_type == "api_key":
                # Per-user keys are stored by the immutable IdP subject.  The
                # actor_id is a separately formatted value used by AgentCore
                # sessions and does not identify the Secrets Manager entry.
                secret_name = user_api_key_secret_name(server, user.sub)
                entry["auth"] = {
                    "type": "api_key",
                    "credentials_secret_arn": secret_name,
                    "api_key_header_name": server.api_key_header_name or "x-api-key",
                }
            elif server.auth_type == "oauth2":
                cred_provider = getattr(server, "credential_provider_name", None) or credential_provider_name(
                    agent.id, agent.name, "mcp", server.name
                )
                auth_entry: dict[str, str] = {
                    "type": "oauth2",
                    "well_known_endpoint": server.oauth2_well_known_url or "",
                    "credential_provider_name": cred_provider,
                }
                if server.oauth2_scopes:
                    auth_entry["scopes"] = server.oauth2_scopes
                if getattr(server, "delegation_mode", None):
                    auth_entry["delegation_mode"] = server.delegation_mode
                if getattr(server, "obo_grant_type", None):
                    auth_entry["obo_grant_type"] = server.obo_grant_type
                if getattr(server, "oauth2_audience", None):
                    auth_entry["audience"] = server.oauth2_audience
                entry["auth"] = auth_entry
            dynamic_mcp_servers.append(entry)
            if server.supports_elicitation == "true":
                has_elicitation_connector = True
        logger.info("Resolved %d dynamic MCP connectors for invocation (elicitation=%s)", len(dynamic_mcp_servers), has_elicitation_connector)

    # ---- Detect OBO delegation mode and static elicitation from AGENT_CONFIG_JSON ----
    # If any integration has delegation_mode="obo", we must forward the user's
    # access token so the runtime can perform RFC 8693 token exchange.
    delegation_mode = "m2m"
    try:
        config_map_agent = {e.key: e.value for e in agent.config_entries}
        raw_cfg = config_map_agent.get("AGENT_CONFIG_JSON", "")
        if raw_cfg:
            cfg = json.loads(raw_cfg)
            integrations = cfg.get("integrations", {}) or {}
            mcp_list = integrations.get("mcp_servers", []) or []
            a2a_list = integrations.get("a2a_agents", []) or []
            if any((i.get("delegation_mode") or "m2m") == "obo" for i in (mcp_list + a2a_list)):
                delegation_mode = "obo"
            # Check if any static MCP server supports elicitation
            if not has_elicitation_connector:
                for mcp_cfg in mcp_list:
                    if mcp_cfg.get("supports_elicitation") == "true" or mcp_cfg.get("supports_elicitation") is True:
                        has_elicitation_connector = True
                        break
    except (ValueError, TypeError) as e:
        logger.warning("Failed to parse AGENT_CONFIG_JSON for delegation_mode detection: %s", e)

    # Resolve user access token for OBO: prefer Authorization header from the
    # incoming request (the frontend user's login token). This is the
    # subject_token for RFC 8693 exchange.
    user_access_token: str | None = None
    if delegation_mode == "obo":
        incoming_auth = request.headers.get("Authorization", "")
        if incoming_auth.startswith("Bearer "):
            user_access_token = incoming_auth[7:]
        # If the resolved agent bearer came from the user's login token, reuse it.
        elif token_source == "user" and access_token:  # nosec B105 — "user" is a token-source label, not a password
            user_access_token = access_token
        logger.info(
            "OBO delegation active for agent %s: user_access_token_present=%s",
            agent_id, bool(user_access_token),
        )

    logger.info("Elicitation support resolved: has_elicitation_connector=%s", has_elicitation_connector)

    # Resolve active approval policies for the agent
    approval_policies_payload = _active_approval_policies(db) or None

    # Dispatch to harness or standard invoke path
    if agent.source == "harness" and agent.harness_id:
        # Convert dynamic MCP connectors to harness tool format
        dynamic_harness_tools: list[dict[str, Any]] | None = None
        if dynamic_mcp_servers:
            dynamic_harness_tools = []
            for mcp in dynamic_mcp_servers:
                remote_mcp: dict[str, Any] = {"url": mcp["endpoint_url"]}
                auth = mcp.get("auth") or {}
                if auth.get("type") == "api_key":
                    try:
                        api_key = get_secret(
                            auth["credentials_secret_arn"],
                            agent.region,
                        )
                        header_name = auth.get("api_key_header_name") or "x-api-key"
                        header_value = (
                            f"Bearer {api_key}"
                            if header_name.lower() == "authorization"
                            else api_key
                        )
                        remote_mcp["headers"] = {header_name: header_value}
                    except Exception as exc:
                        logger.warning(
                            "Failed to resolve the user API key for MCP connector '%s': %s",
                            mcp["name"],
                            exc,
                        )
                tool_entry: dict[str, Any] = {
                    "type": "remote_mcp",
                    "name": mcp["name"],
                    "config": {"remoteMcp": remote_mcp},
                }
                dynamic_harness_tools.append(tool_entry)

        stream_gen = invoke_harness_agent_stream(
            agent, session, invocation, db, client_invoke_time,
            request_body.prompt if resume_results is None else "\n".join(r["content"] for r in resume_results),
            user.actor_id,
            runtime_model_id, access_token, token_source,
            dynamic_harness_tools,
            user_access_token=user_access_token,
            delegation_mode=delegation_mode,
            usage_warnings=decision.warnings,
            guardrail_override=guardrail_override,
            run_limits=run_limits,
            run_limits_clamped=run_limits_clamped,
            allowed_tools=run_allowed_tools,
            caller_tools=caller_tool_defs,
            resume_results=resume_results,
            run_settings=request_body.model_dump(include=set(RUN_SETTING_FIELDS)),
            restore_pending=resume_raw,
        )
    else:
        stream_gen = invoke_agent_stream(
            agent, session, invocation, db, client_invoke_time,
            request_body.prompt, access_token, token_source,
            user.actor_id,
            runtime_model_id, dynamic_mcp_servers,
            approval_policies=approval_policies_payload,
            supports_elicitation=has_elicitation_connector,
            user_access_token=user_access_token,
            delegation_mode=delegation_mode,
            usage_warnings=decision.warnings,
            guardrail_override=guardrail_override,
            run_limits=run_limits,
            run_limits_clamped=run_limits_clamped,
        )

    return StreamingResponse(
        stream_gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


def _active_approval_policies(db: Session) -> list[dict[str, Any]]:
    """Every enabled approval policy, in the shape the agents expect.

    One loader for both invoke paths: the WebSocket route used to skip it, so
    human-in-the-loop policies applied to HTTP invoke and not to the socket.
    """
    return [p.to_dict() for p in db.query(ApprovalPolicy).filter(ApprovalPolicy.enabled == True).all()]  # noqa: E712


@router.websocket("/{agent_id}/ws")
async def invoke_agent_websocket(
    websocket: WebSocket,
    agent_id: int,
):
    """WebSocket endpoint for agent invocation with MCP elicitation support.

    Enables bidirectional communication so MCP elicitation requests from the
    agent can be relayed to the frontend and responses sent back inline.

    Protocol:
    - Client sends: {"type": "prompt", "prompt": "...", "session_id": "...", ...}
    - Server sends: {"type": "text", "content": "..."}
    - Server sends: {"type": "elicitation", "id": "...", "message": "..."}
    - Client sends: {"type": "elicitation_response", "id": "...", "action": "accept|decline", "content": {...}}
    - Server sends: {"type": "result", "content": "..."}
    - Server sends: {"type": "error", "content": "..."}
    """
    await websocket.accept()

    db = SessionLocal()
    try:
        # Authenticate from the first frame, before touching the database.
        #
        # This endpoint previously accepted the socket and served invocations
        # with no authentication at all (CWE-306): no identity, no invoke
        # scope, and no loom:group check, while the HTTP invoke route next door
        # required all three. The SPA has always sent the Loom JWT as `token`
        # on its first frame — the handler just never read it.
        #
        # Authenticating before the agent lookup also stops the "Agent N not
        # found" reply from being an unauthenticated oracle for which agent IDs
        # exist.
        try:
            first_message = await websocket.receive_json()
        except (WebSocketDisconnect, ValueError):
            await websocket.close(code=1008)
            return

        try:
            user = authenticate_bearer_token(str(first_message.get("token") or ""), websocket)
        except HTTPException:
            logger.warning("Rejected unauthenticated websocket invoke for agent %d", agent_id)
            await websocket.send_json({"type": "error", "content": "Unauthorized"})
            await websocket.close(code=1008)
            return

        if "invoke" not in user.scopes:
            logger.warning("Websocket invoke for agent %d denied: %s lacks the invoke scope",
                           agent_id, user.username)
            await websocket.send_json({"type": "error", "content": "Missing required scope: invoke"})
            await websocket.close(code=1008)
            return

        agent = db.query(Agent).filter(Agent.id == agent_id).first()
        if not agent:
            await websocket.send_json({"type": "error", "content": f"Agent {agent_id} not found"})
            await websocket.close()
            return

        # Same loom:group rule the HTTP invoke route applies. This route
        # queried Agent directly and so was missed when fetch-by-ID was routed
        # through check_resource_group_access.
        try:
            check_resource_group_access(agent, user, resource_label="agent")
        except HTTPException as exc:
            logger.warning("Websocket invoke for agent %d denied by group check for %s",
                           agent_id, user.username)
            await websocket.send_json({"type": "error", "content": str(exc.detail)})
            await websocket.close(code=1008)
            return

        region = agent.region or os.environ.get("AWS_REGION", "us-east-1")

        # The runtime identity is the caller's, never a client-supplied value.
        # The runtime keys memory and per-user secret paths
        # (loom/mcp/.../{actor_id}) on it, so letting the client choose it let
        # one user act as a colleague. The HTTP route already uses
        # user.actor_id.
        actor_id = user.actor_id
        # Sessions this socket started. A client-supplied session_id must be
        # one of these, or a stored session this caller may continue (same
        # owner rule as HTTP invoke); otherwise a user could resume a
        # colleague's runtime session and its context.
        socket_sessions: set[str] = set()

        data = first_message
        while True:
            msg_type = data.get("type", "prompt")

            if msg_type != "prompt":
                data = await websocket.receive_json()
                continue

            prompt = data.get("prompt", "")
            qualifier = data.get("qualifier", "DEFAULT")
            requested_session = data.get("session_id")
            if requested_session and requested_session not in socket_sessions:
                stored = db.query(InvocationSession).filter(
                    InvocationSession.agent_id == agent.id,
                    InvocationSession.session_id == requested_session,
                ).first()
                if stored is None or (stored.user_id and stored.user_id != user.username):
                    await websocket.send_json({
                        "type": "error",
                        "content": "You cannot invoke in a session you did not start",
                    })
                    data = await websocket.receive_json()
                    continue
            session_id = requested_session or str(uuid.uuid4())
            socket_sessions.add(session_id)

            # Resolve dynamic MCP servers for elicitation
            connector_ids = data.get("connector_ids")
            dynamic_mcp_servers = None
            if connector_ids:
                mcp_servers = db.query(McpServer).filter(McpServer.id.in_(connector_ids)).all()
                assert_bindable(mcp_servers, user, resource_label="mcp server")
                dynamic_mcp_servers = []
                for s in mcp_servers:
                    server_data: dict[str, Any] = {
                        "name": s.name,
                        "transport": s.transport_type,
                        "endpoint_url": s.endpoint_url,
                    }
                    dynamic_mcp_servers.append(server_data)

            # Runtime bearer for JWT/OAuth-authorized agents, supplied by the
            # caller. Note this is NOT the Loom session token authenticated
            # above, and unlike the HTTP path it does not run the full
            # resolution chain (manual token / credential ID / linked user).
            access_token = data.get("bearer_token")

            # Pre-flight usage-limit check, as on the HTTP route.
            ws_decision = check_agent_usage_limits(
                db, agent, user.username, user.groups or [], data.get("model_id") or None,
            )
            if ws_decision.enforcement == "block":
                # Close rather than wait for another prompt: the limit won't
                # clear by resending.
                await websocket.send_json({"type": "error", "content": ws_decision.block_message()})
                await websocket.close(code=1008)
                return
            if ws_decision.throttle_active:
                # This path records no invocation rows, so its calls can't be
                # counted against a throttle's rate (issue #154). Refuse while
                # one applies rather than let it bypass the rate.
                await websocket.send_json({
                    "type": "error",
                    "content": ("A throttling usage limit applies, and WebSocket invocations can't be "
                                "counted against it. Invoke over HTTP instead."),
                })
                await websocket.close(code=1008)
                return

            try:
                ws_guardrail = _validate_guardrail_selection(
                    agent, data.get("guardrail_id"), data.get("guardrail_version"),
                )
            except HTTPException as exc:
                await websocket.send_json({"type": "error", "content": str(exc.detail)})
                data = await websocket.receive_json()
                continue

            # Same runtime model rule as the HTTP invoke route.
            ws_model_id = data.get("model_id") or None
            ws_allowed_models = agent.get_allowed_model_ids()
            if ws_model_id and ws_allowed_models and ws_model_id not in ws_allowed_models:
                await websocket.send_json({
                    "type": "error",
                    "content": f"Model '{ws_model_id}' is not in this agent's allowed models: {ws_allowed_models}",
                })
                data = await websocket.receive_json()
                continue

            session_start_msg: dict[str, Any] = {"type": "session_start", "session_id": session_id}
            if ws_decision.warnings:
                session_start_msg["usage_warnings"] = ws_decision.warnings
            await websocket.send_json(session_start_msg)

            gen = invoke_agent_ws(
                arn=agent.arn,
                qualifier=qualifier,
                session_id=session_id,
                prompt=prompt,
                region=region,
                access_token=access_token,
                actor_id=actor_id,
                dynamic_mcp_servers=dynamic_mcp_servers,
                runtime_model_id=ws_model_id,
                guardrail=ws_guardrail,
                approval_policies=_active_approval_policies(db),
            )

            try:
                event = await gen.__anext__()
                while True:
                    await websocket.send_json(event)

                    if event.get("type") == "elicitation":
                        # Wait for client to send elicitation response
                        response_data = await websocket.receive_json()
                        response_json = json.dumps(response_data)
                        event = await gen.asend(response_json)
                    elif event.get("type") in ("result", "error"):
                        break
                    else:
                        event = await gen.__anext__()
            except StopAsyncIteration:
                pass
            except Exception as e:
                logger.error("WebSocket invocation error (session %s): %s", session_id, e)
                await websocket.send_json({
                    "type": "error",
                    "content": public_error_message(e, reference=session_id),
                })

            # The first frame was consumed for authentication, so the loop
            # reads the next one here rather than at the top.
            data = await websocket.receive_json()

    except WebSocketDisconnect:
        logger.info("WebSocket disconnected for agent %d", agent_id)
    except Exception as e:
        logger.error("WebSocket handler error: %s", e)
    finally:
        db.close()


@router.post("/{agent_id}/token")
def get_agent_token(
    agent_id: int,
    user: UserInfo = Depends(require_scopes("invoke")),
    db: Session = Depends(get_db),
) -> dict:
    """Get an access token for an agent with a Cognito authorizer.

    Reads COGNITO_CLIENT_ID and COGNITO_CLIENT_SECRET from the agent's
    config entries and exchanges them for a token via the client credentials grant.
    """
    agent = db.query(Agent).filter(Agent.id == agent_id).first()
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    check_resource_group_access(agent, user, resource_label="agent")

    auth_config = agent.get_authorizer_config()
    if not auth_config or auth_config.get("type") != "cognito" or not auth_config.get("pool_id"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Agent does not have a Cognito authorizer configured",
        )

    config_map = {e.key: e.value for e in agent.config_entries}
    client_id = config_map.get("COGNITO_CLIENT_ID", "")
    secret_arn = config_map.get("COGNITO_CLIENT_SECRET_ARN", "")
    if not client_id or not secret_arn:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="COGNITO_CLIENT_ID and COGNITO_CLIENT_SECRET_ARN must be set in agent configuration",
        )

    try:
        client_secret = get_secret(secret_arn, agent.region)
        token_response = get_cognito_token(
            pool_id=auth_config["pool_id"],
            client_id=client_id,
            client_secret=client_secret,
            scopes=auth_config.get("allowed_scopes") or None,
        )
        return {
            "access_token": token_response["access_token"],
            "token_type": token_response.get("token_type", "Bearer"),
            "expires_in": token_response.get("expires_in"),
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=caller_error_detail(e, "Failed to get token from Cognito", logger),
        )


@router.get("/{agent_id}/sessions", response_model=List[SessionResponse])
def list_sessions(
    agent_id: int,
    user_id: Optional[str] = Query(None, description="Filter sessions by user_id"),
    user: UserInfo = Depends(require_scopes("session:read")),
    db: Session = Depends(get_db),
) -> List[SessionResponse]:
    """List all invocation sessions for an agent with their invocations."""
    # Group check before anything else: this route used to load the Agent by ID
    # with no check, so any t-admin holding agent:read read every conversation
    # on every agent regardless of loom:group.
    get_agent_or_404(agent_id, db, user)

    filters = [
        InvocationSession.agent_id == agent_id,
        InvocationSession.hidden_at.is_(None),
    ]
    # Non-admin users always see only their own sessions (server-side enforcement)
    if "t-admin" not in user.groups:
        filters.append(InvocationSession.user_id == user.username)
    elif user_id:
        filters.append(InvocationSession.user_id == user_id)

    sessions = db.query(InvocationSession).filter(
        *filters,
    ).order_by(InvocationSession.created_at.desc()).all()

    from app.routers.settings import get_cpu_io_wait_discount
    io_discount = get_cpu_io_wait_discount(db)

    result = []
    for session in sessions:
        live_status = compute_live_status(session, db)
        _backfill_idle_costs(session, live_status, db)
        sdict = session.to_dict()
        sdict["invocations"] = [_apply_view_time_costs(inv, io_discount) for inv in sdict.get("invocations", [])]
        result.append(SessionResponse(**sdict, live_status=live_status))
    return result


@router.get("/{agent_id}/sessions/{session_id}", response_model=SessionResponse)
def get_session(
    agent_id: int,
    session_id: str,
    user: UserInfo = Depends(require_scopes("session:read")),
    db: Session = Depends(get_db),
) -> SessionResponse:
    """Get a specific session with all its invocations."""
    # Resolving by UUID used to skip both the group check and any ownership
    # check, so agent:read was enough to read any conversation anywhere.
    session = get_session_or_404(agent_id, session_id, db, user)

    live_status = compute_live_status(session, db)
    _backfill_idle_costs(session, live_status, db)
    from app.routers.settings import get_cpu_io_wait_discount
    io_discount = get_cpu_io_wait_discount(db)
    sdict = session.to_dict()
    sdict["invocations"] = [_apply_view_time_costs(inv, io_discount) for inv in sdict.get("invocations", [])]
    return SessionResponse(**sdict, live_status=live_status)


@router.delete("/{agent_id}/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def hide_session(
    agent_id: int,
    session_id: str,
    user: UserInfo = Depends(require_scopes("invoke")),
    db: Session = Depends(get_db),
) -> None:
    """Hide a session from the user's conversation history (soft delete).

    Sets hidden_at on the session record — no data is removed. The session
    remains visible to admins and continues to contribute to cost reporting.
    Only the session owner may hide their own sessions.
    """
    session = db.query(InvocationSession).filter(
        InvocationSession.agent_id == agent_id,
        InvocationSession.session_id == session_id,
    ).first()

    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")

    # Ownership check — users may only hide their own sessions
    if session.user_id != (user.username or user.sub):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only remove your own conversations")

    # Only allow hiding completed sessions
    if session.status in ("pending", "streaming"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cannot remove an active session")

    session.hidden_at = datetime.utcnow()
    db.commit()


@router.get("/{agent_id}/sessions/{session_id}/invocations/{invocation_id}", response_model=InvocationResponse)
def get_invocation(
    agent_id: int,
    session_id: str,
    invocation_id: str,
    user: UserInfo = Depends(require_scopes("session:read")),
    db: Session = Depends(get_db),
) -> InvocationResponse:
    """Get a specific invocation within a session."""
    # Group + ownership enforced here, same as get_session.
    session = get_session_or_404(agent_id, session_id, db, user)

    # Look up invocation
    invocation = db.query(Invocation).filter(
        Invocation.session_id == session.session_id,
        Invocation.invocation_id == invocation_id
    ).first()

    if not invocation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Invocation {invocation_id} not found in session {session_id}"
        )

    from app.routers.settings import get_cpu_io_wait_discount
    io_discount = get_cpu_io_wait_discount(db)
    return InvocationResponse(**_apply_view_time_costs(invocation.to_dict(), io_discount))
