"""Per-run limits and allowed tools (issue #97).

The agent owner sets each agent's ceilings at deploy time; a caller can only
narrow them for one invocation. Ceilings the owner leaves unset fall back to
Loom defaults, which match AgentCore's own harness defaults (75 iterations,
3600 seconds, no output-token cap) and can be changed through the
environment. Effective ceilings are baked into AGENT_CONFIG_JSON as
``run_limits`` so the agent runtime enforces the same numbers even when it's
invoked without Loom.

``allowed_tools`` applies to managed (harness) agents only: it's the
harness's ``allowedTools`` list of tool names and glob patterns (``*``,
``@builtin``, ``@server`` or ``@server/tool``).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, fields
from typing import Any

# AgentCore harness defaults, read back from GetHarness on a harness created
# without these fields (issue #97). maxTokens has no default, so none here.
DEFAULT_MAX_ITERATIONS = 75
DEFAULT_TIMEOUT_SECONDS = 3600

# Upper bounds on what an owner can configure, to catch typos rather than to
# express policy.
MAX_ITERATIONS_LIMIT = 10_000
MAX_TIMEOUT_SECONDS = 8 * 60 * 60
MAX_OUTPUT_TOKENS_LIMIT = 10_000_000

# The harness tool the human-confirmation flow relies on; it must stay
# allowed whenever the agent has it, or approvals would silently stop.
CONFIRMATION_TOOL = "user_confirmation"

# HarnessAllowedTool: 1-64 characters, pattern (\*|@?[^/]+(/[^/]+)?).
_ALLOWED_TOOL_PATTERN = re.compile(r"\*|@?[^/]+(/[^/]+)?")
MAX_ALLOWED_TOOLS = 64
MAX_ALLOWED_TOOL_LENGTH = 64


@dataclass(frozen=True)
class RunLimits:
    """Limits for one agent run. None means no limit on that dimension."""

    max_iterations: int | None = None
    timeout_seconds: int | None = None
    max_output_tokens: int | None = None

    def to_dict(self) -> dict[str, int | None]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def is_empty(self) -> bool:
        return all(v is None for v in self.to_dict().values())

    @classmethod
    def from_dict(cls, data: Any) -> "RunLimits":
        """Build from a stored or requested dict, ignoring anything invalid."""
        if not isinstance(data, dict):
            return cls()
        values: dict[str, int | None] = {}
        for f in fields(cls):
            value = data.get(f.name)
            values[f.name] = value if _is_positive_int(value) else None
        return cls(**values)


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _env_int(name: str, default: int | None) -> int | None:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else None


def default_ceilings() -> RunLimits:
    """Loom's ceilings for limits the owner hasn't set.

    LOOM_DEFAULT_MAX_OUTPUT_TOKENS is unset by default: the harness has no
    output-token cap unless one is configured, so neither does Loom.
    """
    return RunLimits(
        max_iterations=_env_int("LOOM_DEFAULT_MAX_ITERATIONS", DEFAULT_MAX_ITERATIONS),
        timeout_seconds=_env_int("LOOM_DEFAULT_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
        max_output_tokens=_env_int("LOOM_DEFAULT_MAX_OUTPUT_TOKENS", None),
    )


def resolve_ceilings(owner: RunLimits | None) -> RunLimits:
    """The owner's values, with Loom defaults filling the gaps."""
    owner = owner or RunLimits()
    defaults = default_ceilings()
    return RunLimits(**{
        name: owner_value if owner_value is not None else getattr(defaults, name)
        for name, owner_value in owner.to_dict().items()
    })


def ceilings_from_config(config: dict[str, Any]) -> RunLimits:
    """An agent's ceilings from its AGENT_CONFIG_JSON.

    Agents deployed before issue #97 have no ``run_limits`` block. Harness
    agents may carry ``harness_config.max_iterations`` from the older
    ``harness_max_iterations`` field; everything else uses Loom defaults.
    """
    stored = config.get("run_limits")
    if isinstance(stored, dict):
        return resolve_ceilings(RunLimits.from_dict(stored))
    legacy = (config.get("harness_config") or {}).get("max_iterations")
    return resolve_ceilings(RunLimits(max_iterations=legacy if _is_positive_int(legacy) else None))


def narrow(requested: RunLimits, ceilings: RunLimits) -> tuple[RunLimits, list[str]]:
    """Apply a caller's requested limits under the agent's ceilings.

    A requested value can lower a ceiling but never raise it. Returns the
    effective limits and the names of the fields where the request was
    above its ceiling and was lowered to it.
    """
    effective: dict[str, int | None] = {}
    clamped: list[str] = []
    for name, ceiling in ceilings.to_dict().items():
        value = getattr(requested, name)
        if value is None:
            effective[name] = ceiling
        elif ceiling is not None and value > ceiling:
            effective[name] = ceiling
            clamped.append(name)
        else:
            effective[name] = value
    return RunLimits(**effective), clamped


def validate_owner_limits(limits: RunLimits) -> None:
    """Reject owner ceilings outside sane bounds (ValueError)."""
    bounds = {
        "max_iterations": MAX_ITERATIONS_LIMIT,
        "timeout_seconds": MAX_TIMEOUT_SECONDS,
        "max_output_tokens": MAX_OUTPUT_TOKENS_LIMIT,
    }
    for name, bound in bounds.items():
        value = getattr(limits, name)
        if value is not None and value > bound:
            raise ValueError(f"run_limits.{name} must be at most {bound}")


# ---------------------------------------------------------------------------
# allowed_tools (managed agents)
# ---------------------------------------------------------------------------


def validate_allowed_tools(tools: list[str] | None) -> list[str] | None:
    """Normalize an allowed_tools list, or raise ValueError.

    None means "not configured" (the harness default, every tool). An empty
    list is refused: AgentCore needs at least one entry, and an agent with no
    tools at all should simply not be given any.
    """
    if tools is None:
        return None
    if not isinstance(tools, list) or not tools:
        raise ValueError("allowed_tools must be a non-empty list, or omitted for all tools")
    if len(tools) > MAX_ALLOWED_TOOLS:
        raise ValueError(f"allowed_tools can have at most {MAX_ALLOWED_TOOLS} entries")
    normalized: list[str] = []
    for tool in tools:
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError("allowed_tools entries must be non-empty strings")
        tool = tool.strip()
        if len(tool) > MAX_ALLOWED_TOOL_LENGTH or not _ALLOWED_TOOL_PATTERN.fullmatch(tool):
            raise ValueError(
                f"allowed_tools entry '{tool[:80]}' is not valid: use '*', '@builtin', "
                "'@server', '@server/tool' or a tool name"
            )
        if tool not in normalized:
            normalized.append(tool)
    return normalized


def _covers(granted: str, requested: str) -> bool:
    """True when an agent's allowed entry covers a requested entry."""
    if granted == "*" or granted == requested:
        return True
    # "@server" grants every tool of that server.
    return granted.startswith("@") and "/" not in granted and requested.startswith(granted + "/")


def with_required_tools(tools: list[str] | None, required: list[str]) -> list[str] | None:
    """Add tools that must stay allowed (e.g. user_confirmation) to a list."""
    if tools is None:
        return None
    result = list(tools)
    for name in required:
        if not any(_covers(entry, name) for entry in result):
            result.append(name)
    return result


def narrow_allowed_tools(
    requested: list[str] | None, agent_allowed: list[str] | None, required: list[str],
) -> list[str] | None:
    """A caller's allowed_tools, checked against the agent's, or ValueError.

    Every requested entry must be covered by the agent's list (``*`` when
    the agent has none configured). Required tools are always added back, so
    a caller can't switch off approvals by leaving user_confirmation out.
    """
    if requested is None:
        return with_required_tools(agent_allowed, required)
    requested = validate_allowed_tools(requested) or []
    granted = agent_allowed or ["*"]
    outside = [r for r in requested if not any(_covers(g, r) for g in granted)]
    if outside:
        raise ValueError(
            "allowed_tools can only narrow the agent's allowed tools; not allowed: "
            + ", ".join(outside[:10])
        )
    return with_required_tools(requested, required)


# ---------------------------------------------------------------------------
# Reporting a limit that stopped a run
# ---------------------------------------------------------------------------

LIMIT_NAMES = ("max_iterations", "timeout_seconds", "max_output_tokens")

# The harness's messageStop stopReason for each limit (seen on InvokeHarness,
# issue #97).
HARNESS_LIMIT_STOP_REASONS: dict[str, str] = {
    "max_iterations_exceeded": "max_iterations",
    "timeout_exceeded": "timeout_seconds",
    "max_output_tokens_exceeded": "max_output_tokens",
}


def limit_reached_event(limit: str, stop_reason: str) -> dict[str, Any]:
    """The structured chunk both agent types emit when a limit ends a run."""
    return {"type": "structured", "content": {"limit_reached": {"limit": limit, "stop_reason": stop_reason}}}


def sanitize_limit_reached(data: Any) -> dict[str, str] | None:
    """Relay only a known limit name and a short stop reason."""
    if not isinstance(data, dict) or data.get("limit") not in LIMIT_NAMES:
        return None
    reason = data.get("stop_reason")
    return {
        "limit": data["limit"],
        "stop_reason": reason[:64] if isinstance(reason, str) else "",
    }
