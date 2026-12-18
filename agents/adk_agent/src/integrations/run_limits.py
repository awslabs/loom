"""Per-run limits for the ADK agent (issue #97).

Mirrors ``agents/strands_agent/src/integrations/run_limits.py``: the agent's
config carries the owner's ceilings (``run_limits``, with Loom's defaults
filled in), Loom sends each invocation's effective limits in the payload, and
the agent clamps them to its own ceilings again, so a caller that reaches the
runtime without Loom still can't raise them.

ADK has no turn, output-token or time limit of its own beyond
``RunConfig.max_llm_calls`` (which raises mid-turn), so ``RunLimitsPlugin``
checks all three before each model call. When one is reached it answers in
the model's place, so the turn ends on a model message rather than on a tool
result with no reply, and the session stays valid for the next prompt. Like
Strands and the managed harness, the checks fall between model calls: a call
already under way finishes, so a run can go a little past its output-token
budget or its timeout.

The limits apply per leg: a prompt, or one approval resume.
"""

from __future__ import annotations

import contextvars
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

logger = logging.getLogger(__name__)

LIMIT_FIELDS = ("max_iterations", "timeout_seconds", "max_output_tokens")

# ``custom_metadata`` key on the stand-in model response, so the handler
# doesn't stream its text as if the model had written it.
LIMIT_METADATA_KEY = "loom_limit_reached"

# Stop reasons, in the managed harness's vocabulary.
_STOP_REASONS = {
    "max_iterations": "max_iterations_exceeded",
    "timeout_seconds": "timeout_exceeded",
    "max_output_tokens": "max_output_tokens_exceeded",
}

_STOP_TEXT = "[Run stopped: the {limit} limit was reached.]"


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


@dataclass(frozen=True)
class RunLimitsConfig:
    """Ceilings from the agent config. None means no limit on that dimension."""

    max_iterations: Optional[int] = None
    timeout_seconds: Optional[int] = None
    max_output_tokens: Optional[int] = None


def parse_run_limits(data: Any) -> Optional[RunLimitsConfig]:
    """Parse the config's ``run_limits`` block. Absent means no ceilings."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("'run_limits' must be an object")
    return RunLimitsConfig(**{name: _positive_int(data.get(name)) for name in LIMIT_FIELDS})


def effective_limits(requested: Any, ceilings: Optional[RunLimitsConfig]) -> RunLimitsConfig:
    """The payload's limits, never above the config's ceilings."""
    ceilings = ceilings or RunLimitsConfig()
    requested = requested if isinstance(requested, dict) else {}
    values: dict[str, Optional[int]] = {}
    for name in LIMIT_FIELDS:
        ceiling = getattr(ceilings, name)
        value = _positive_int(requested.get(name))
        if value is None:
            values[name] = ceiling
        elif ceiling is not None and value > ceiling:
            logger.warning("Payload run_limits.%s=%s above the agent's ceiling %s; using the ceiling", name, value, ceiling)
            values[name] = ceiling
        else:
            values[name] = value
    return RunLimitsConfig(**values)


@dataclass
class RunLimiter:
    """One leg's limits and progress against them.

    ``output_tokens`` reads the leg's measured output so far (the handler's
    ``LegUsage``), so the token budget counts exactly what Loom records.
    """

    limits: RunLimitsConfig
    output_tokens: Callable[[], int] = lambda: 0
    clock: Callable[[], float] = time.monotonic
    model_calls: int = 0
    reached: Optional[str] = None
    _started_at: Optional[float] = field(default=None, repr=False)

    def start(self) -> None:
        """Start the clock for the timeout."""
        self._started_at = self.clock()

    def max_llm_calls(self) -> int:
        """``RunConfig.max_llm_calls``: a backstop one past the plugin's limit,
        so the plugin's clean stop wins. 0 leaves ADK's own default."""
        return self.limits.max_iterations + 1 if self.limits.max_iterations else 0

    def check(self) -> Optional[str]:
        """The limit that stops the next model call, if any; counts the call otherwise."""
        if self.reached:
            return self.reached
        limit: Optional[str] = None
        if self.limits.max_iterations and self.model_calls >= self.limits.max_iterations:
            limit = "max_iterations"
        elif (
            self.limits.timeout_seconds
            and self._started_at is not None
            and self.clock() - self._started_at >= self.limits.timeout_seconds
        ):
            limit = "timeout_seconds"
        elif self.limits.max_output_tokens and self.output_tokens() >= self.limits.max_output_tokens:
            limit = "max_output_tokens"
        if limit:
            self.reached = limit
            logger.info("Run limit %s reached after %d model call(s); stopping the turn", limit, self.model_calls)
            return limit
        self.model_calls += 1
        return None

    def mark(self, limit: str) -> None:
        """Record a limit that ADK enforced itself (``max_llm_calls``)."""
        self.reached = self.reached or limit

    def limit_event(self) -> Optional[dict[str, Any]]:
        """A ``limit_reached`` event when a limit ended the leg, else None."""
        if not self.reached:
            return None
        return {"limit_reached": {"limit": self.reached, "stop_reason": _STOP_REASONS[self.reached]}}


# The current leg's limiter. Set by the handler before ``runner.run_async``,
# read by the plugin (the runner shares one plugin instance across callers).
current_limiter: contextvars.ContextVar[Optional[RunLimiter]] = contextvars.ContextVar(
    "loom_run_limiter", default=None,
)


def is_limit_response(event: Any) -> bool:
    """True for the stand-in response the plugin returns when a limit is reached."""
    metadata = getattr(event, "custom_metadata", None)
    return isinstance(metadata, dict) and bool(metadata.get(LIMIT_METADATA_KEY))


class RunLimitsPlugin(BasePlugin):
    """Stops the agent loop before a model call once a run limit is reached."""

    def __init__(self, name: str = "loom_run_limits_plugin") -> None:
        super().__init__(name=name)

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> Optional[LlmResponse]:
        limiter = current_limiter.get()
        if limiter is None:
            return None
        limit = limiter.check()
        if limit is None:
            return None
        return LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=_STOP_TEXT.format(limit=limit))]),
            custom_metadata={LIMIT_METADATA_KEY: limit},
        )
