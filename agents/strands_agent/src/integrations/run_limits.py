"""Per-run limits for the Strands agent (issue #97).

The agent's config carries the owner's ceilings (``run_limits``, with Loom's
defaults already filled in). Loom sends each invocation's effective limits
in the payload; the agent clamps them to its own ceilings again, so a caller
that reaches the runtime without Loom still can't raise them.

Strands enforces two of the three itself: ``limits={"turns",
"output_tokens"}`` on ``stream_async`` stops the loop at the next turn
boundary. The timeout is a ``cancel_signal`` set by a timer.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

LIMIT_FIELDS = ("max_iterations", "timeout_seconds", "max_output_tokens")

# Strands stop_reason for each limit.
_STOP_REASON_LIMITS = {
    "limit_turns": "max_iterations",
    "limit_output_tokens": "max_output_tokens",
}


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
    """Applies one invocation's limits to a ``stream_async`` call."""

    limits: RunLimitsConfig
    cancel_signal: threading.Event = field(default_factory=threading.Event)
    _timer: Optional[threading.Timer] = None
    timed_out: bool = False

    def stream_kwargs(self) -> dict[str, Any]:
        """``limits`` and ``cancel_signal`` arguments for ``stream_async``."""
        strands_limits: dict[str, int] = {}
        if self.limits.max_iterations:
            strands_limits["turns"] = self.limits.max_iterations
        if self.limits.max_output_tokens:
            strands_limits["output_tokens"] = self.limits.max_output_tokens
        kwargs: dict[str, Any] = {"limits": strands_limits or None}
        if self.limits.timeout_seconds:
            kwargs["cancel_signal"] = self.cancel_signal
        return kwargs

    def start(self) -> None:
        """Start the timeout timer, if there's a timeout."""
        if not self.limits.timeout_seconds or self._timer is not None:
            return
        self._timer = threading.Timer(self.limits.timeout_seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        self.timed_out = True
        logger.info("Run timeout of %ss reached; cancelling the agent loop", self.limits.timeout_seconds)
        self.cancel_signal.set()

    def stop(self) -> None:
        """Cancel the timer. Safe to call more than once."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def limit_event(self, result: Any) -> Optional[dict[str, Any]]:
        """A ``limit_reached`` event when a limit ended the run, else None."""
        stop_reason = getattr(result, "stop_reason", None)
        limit = _STOP_REASON_LIMITS.get(stop_reason or "")
        if limit is None and self.timed_out and stop_reason == "cancelled":
            limit = "timeout_seconds"
        if limit is None:
            return None
        return {"limit_reached": {"limit": limit, "stop_reason": stop_reason}}
