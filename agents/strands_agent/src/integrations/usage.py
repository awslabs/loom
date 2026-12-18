"""Report each invocation leg's measured token usage to Loom (issue #94).

Loom can only estimate an invocation from the prompt and response text it
sees, which misses the system prompt, tool specs, history, every tool-loop
model call and any prompt-cache hits. The model's own usage numbers have
all of that, so the handler ends each leg (a prompt, or an approval or
elicitation resume) with a ``{"usage": {...}}`` stream event that Loom sums
into the invocation's record.

``inputTokens`` is the uncached input, as Bedrock Converse reports it;
cache reads and writes are reported separately.
"""
from typing import Any

_TOKEN_KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens")


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0
    return int(value)


def normalize_usage(usage: Any) -> dict[str, int]:
    """Converse-shaped usage with cache tokens kept out of ``inputTokens``.

    Bedrock reports cache reads and writes alongside ``inputTokens``; some
    other providers fold them into it. Strands' own rule tells the two
    apart: when ``inputTokens + outputTokens == totalTokens`` the cache
    tokens are already inside ``inputTokens``, so they're taken back out.
    """
    if not isinstance(usage, dict):
        usage = {}
    counts = {key: _int(usage.get(key, 0)) for key in _TOKEN_KEYS}
    cached = counts["cacheReadInputTokens"] + counts["cacheWriteInputTokens"]
    total = _int(usage.get("totalTokens", 0))
    if cached and total and counts["inputTokens"] + counts["outputTokens"] == total:
        counts["inputTokens"] = max(0, counts["inputTokens"] - cached)
    return counts


class LegUsage:
    """Usage of one ``agent.stream_async`` call on a long-lived agent.

    Strands starts a new ``AgentInvocation`` in ``event_loop_metrics`` at
    the start of every call, so the newest one is exactly this leg. The
    count is taken before the call, so a leg that failed before Strands
    started one reports nothing rather than the previous leg's usage.
    """

    def __init__(self, agent: Any) -> None:
        self._metrics = getattr(agent, "event_loop_metrics", None)
        self._baseline = self._invocation_count()

    def _invocation_count(self) -> int:
        invocations = getattr(self._metrics, "agent_invocations", None)
        return len(invocations) if isinstance(invocations, list) else 0

    def event(self) -> dict[str, Any] | None:
        """The ``usage`` stream event for this leg, or None if it made no call."""
        if self._invocation_count() <= self._baseline:
            return None
        invocation = self._metrics.agent_invocations[-1]
        counts = normalize_usage(getattr(invocation, "usage", None))
        cycles = getattr(invocation, "cycles", None)
        counts["modelCalls"] = len(cycles) if isinstance(cycles, list) else 0
        return {"usage": counts}
