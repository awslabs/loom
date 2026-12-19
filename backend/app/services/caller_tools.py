"""Caller-defined inline functions for managed agents (issue #97, step 4).

An agent owner can let callers add their own tools to a run
(``caller_tools.enabled`` in AGENT_CONFIG_JSON). A caller's tool is an
AgentCore harness ``inline_function``: the harness doesn't run it, it stops
the run with ``stopReason: tool_use`` and waits for the result. Loom passes
the call to the caller in a ``tool_call_request`` event and keeps the run's
pending calls on the session. The caller resumes by invoking the same session
with ``tool_results``.

Live behaviour of the harness this relies on (probed in us-east-1):

- Parallel calls arrive as several toolUse blocks before one ``tool_use``
  stop, and one message carrying every toolResult resumes the run.
- The resume must send the inline function definitions again ("Pending inline
  function '<name>' is no longer available in this invocation"), so Loom
  stores the caller's tools with the pending calls.
- A new user prompt while calls are pending fails ("Inline function result is
  missing toolUseId ..."), so Loom refuses one with 409 until the caller
  answers.
- A wrong toolUseId fails the same way and leaves the run waiting.
- A toolResult with ``status: error`` resumes normally; the model reports it.

Only the caller's own tools go back to the caller. Inline functions the owner
defines at deploy time keep going through the approval flow, as before: the
chat UI can't answer a tool_call_request, so routing them to the caller would
leave UI sessions stuck.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from app.services.run_limits import CONFIRMATION_TOOL

# Limits on what a caller can send. The name pattern and description length
# are the harness's own (HarnessTool.name, HarnessInlineFunctionConfig).
MAX_CALLER_TOOLS = 16
MAX_DESCRIPTION_CHARS = 4096
MAX_INPUT_SCHEMA_BYTES = 16 * 1024
MAX_CALLER_TOOLS_BYTES = 64 * 1024
# A run can stop on many parallel calls of the same tool, so this is above
# MAX_CALLER_TOOLS; the total keeps one resume body bounded.
MAX_TOOL_RESULTS = 64
MAX_TOOL_RESULT_CHARS = 100_000
MAX_TOOL_RESULTS_TOTAL_CHARS = 1_000_000
TOOL_NAME_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,64}")
TOOL_USE_ID_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,64}")

# The harness's built-in tools; a caller's tool must not shadow one.
BUILTIN_TOOL_NAMES = frozenset({
    "shell", "read", "write", "edit", "web_fetch", "subagent",
    "retrieve_context", "todo_write", "file_operations",
})

# Invoke fields a resume takes from the run it continues rather than from
# the request.
RUN_SETTING_FIELDS = (
    "model_id", "connector_ids", "guardrail_id", "guardrail_version",
    "max_iterations", "timeout_seconds", "max_output_tokens", "allowed_tools", "tools",
)


class CallerToolError(ValueError):
    """A caller's tools or tool results were rejected."""


def caller_tools_enabled(config: dict[str, Any]) -> bool:
    """Whether the agent's owner lets callers add inline functions."""
    block = config.get("caller_tools")
    return isinstance(block, dict) and block.get("enabled") is True


def _configured_tools(config: dict[str, Any]) -> list[dict[str, Any]]:
    harness_config = config.get("harness_config") or {}
    tools: list[dict[str, Any]] = []
    for key in ("tools", "deploy_tools"):
        tools.extend(t for t in harness_config.get(key) or [] if isinstance(t, dict))
    return tools


def reserved_tool_names(config: dict[str, Any], connector_names: list[str] | None = None) -> set[str]:
    """Lower-cased names a caller's tool may not take: every tool the agent
    has, the run's connectors, the built-ins and user_confirmation. A caller
    reusing user_confirmation could answer its own approval prompts."""
    names = {CONFIRMATION_TOOL, *BUILTIN_TOOL_NAMES}
    names.update(t["name"] for t in _configured_tools(config) if isinstance(t.get("name"), str))
    names.update(n for n in connector_names or [] if isinstance(n, str))
    return {n.lower() for n in names}


def reserved_tool_prefixes(config: dict[str, Any], connector_names: list[str] | None = None) -> set[str]:
    """Lower-cased ``<server>_`` prefixes a caller's tool name may not start with.

    The harness exposes a server's tools as ``<server>_<tool>`` (checked live
    for remote_mcp), and an allowedTools entry with that full name enables the
    tool. A caller's tool named that way would re-enable a server tool the
    agent's allowed_tools leaves out, so every configured non-inline tool and
    every connector of the run reserves its prefix.
    """
    names = [t["name"] for t in _configured_tools(config)
             if isinstance(t.get("name"), str) and t.get("type") != "inline_function"]
    names.extend(n for n in connector_names or [] if isinstance(n, str))
    return {n.lower() + "_" for n in names}


def inline_function_names(config: dict[str, Any]) -> set[str]:
    """The agent's own inline functions, user_confirmation always included.

    A stop is only treated as waiting on these (approvals) or on the run's
    caller tools: a built-in tool's message also ends with stopReason
    tool_use, and the harness answers those itself.
    """
    return {CONFIRMATION_TOOL} | {
        t["name"] for t in _configured_tools(config)
        if t.get("type") == "inline_function" and isinstance(t.get("name"), str)
    }


def build_caller_tools(
    tools: list[dict[str, Any]], reserved: set[str], reserved_prefixes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Validate a caller's tools and return them as harness inline functions.

    Each entry is ``{name, description, input_schema}``; Loom builds the
    harness shape itself, so a caller can only ever add an inline function.
    ``reserved`` names and names starting with a ``reserved_prefixes`` entry
    are refused.
    """
    if len(tools) > MAX_CALLER_TOOLS:
        raise CallerToolError(f"At most {MAX_CALLER_TOOLS} tools can be added to a run")
    built: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    for index, tool in enumerate(tools):
        name = tool.get("name")
        description = tool.get("description")
        schema = tool.get("input_schema")
        if not isinstance(name, str) or not TOOL_NAME_PATTERN.fullmatch(name):
            raise CallerToolError(f"tools[{index}].name must be 1-64 letters, digits, '_' or '-'")
        if name.lower() in reserved or any(name.lower().startswith(p) for p in reserved_prefixes or ()):
            raise CallerToolError(f"tools[{index}].name '{name}' is reserved: it's an agent, connector or built-in tool, or named like a connector's tools")
        if name.lower() in seen:
            raise CallerToolError(f"tools[{index}].name '{name}' is used more than once")
        seen.add(name.lower())
        if not isinstance(description, str) or not description.strip() or len(description) > MAX_DESCRIPTION_CHARS:
            raise CallerToolError(f"tools[{index}].description must be 1-{MAX_DESCRIPTION_CHARS} characters")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise CallerToolError(f"tools[{index}].input_schema must be a JSON Schema object with type 'object'")
        schema_bytes = len(json.dumps(schema).encode())
        if schema_bytes > MAX_INPUT_SCHEMA_BYTES:
            raise CallerToolError(f"tools[{index}].input_schema is over {MAX_INPUT_SCHEMA_BYTES // 1024} KB")
        total += schema_bytes + len(description.encode())
        built.append({
            "type": "inline_function",
            "name": name,
            "config": {"inlineFunction": {"description": description, "inputSchema": schema}},
        })
    if total > MAX_CALLER_TOOLS_BYTES:
        raise CallerToolError(f"tools are over {MAX_CALLER_TOOLS_BYTES // 1024} KB in total")
    return built


def pending_state(
    invocation_id: str,
    calls: list[dict[str, Any]],
    resolved: list[dict[str, Any]],
    settings: dict[str, Any],
) -> str:
    """The session's pending-calls record, as stored JSON.

    ``calls`` are the calls the caller must answer; ``resolved`` are results
    Loom already has for the same stop (approval decisions), sent with the
    caller's on resume. ``settings`` are the run's invoke settings.
    """
    return json.dumps({
        "invocation_id": invocation_id,
        "created_at": datetime.utcnow().isoformat() + "Z",
        "calls": calls,
        "resolved": resolved,
        "settings": settings,
    })


def load_pending(raw: str | None) -> dict[str, Any] | None:
    """The stored pending-calls record, or None when nothing is pending."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("calls"), list) or not data["calls"]:
        return None
    return data


def public_calls(pending: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """The pending calls as shown to the caller."""
    if not pending:
        return None
    return [
        {"tool_use_id": c.get("tool_use_id"), "name": c.get("tool_name"), "input": c.get("tool_input") or {}}
        for c in pending["calls"]
    ]


def match_tool_results(pending: dict[str, Any], results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pair a caller's results with the pending calls, or CallerToolError.

    Every pending call needs exactly one result and nothing else is accepted.
    Returns the full result list for the resume, Loom's own resolved results
    first, each with the call's name and input.
    """
    calls = {c["tool_use_id"]: c for c in pending["calls"]}
    seen: set[str] = set()
    matched: list[dict[str, Any]] = []
    for index, result in enumerate(results):
        tool_use_id = result.get("tool_use_id")
        if tool_use_id not in calls:
            raise CallerToolError(f"tool_results[{index}].tool_use_id isn't a pending call in this session")
        if tool_use_id in seen:
            raise CallerToolError(f"tool_results[{index}].tool_use_id is answered more than once")
        seen.add(tool_use_id)
        call = calls[tool_use_id]
        matched.append({
            "tool_use_id": tool_use_id,
            "tool_name": call["tool_name"],
            "tool_input": call.get("tool_input") or {},
            "content": result["content"],
            "status": result.get("status") or "success",
        })
    missing = [i for i in calls if i not in seen]
    if missing:
        raise CallerToolError("tool_results must answer every pending call; missing: " + ", ".join(missing[:10]))
    return [*(pending.get("resolved") or []), *matched]
