"""Report each invocation leg's measured token usage to Loom (issue #94).

Mirrors ``agents/strands_agent/src/integrations/usage.py``: the handler ends
each leg (a prompt, or an approval resume) with a ``{"usage": {...}}`` stream
event in Converse shape that Loom sums into the invocation's record.

ADK attaches a model call's usage to the final, non-partial ``Event`` of
that call (``LiteLlm`` holds it back until the stream ends and clears it
once attached, so it is never on two events). LiteLLM's ``prompt_tokens``
includes cache reads and writes, so they're taken back out: ``inputTokens``
is the uncached input, as Bedrock Converse reports it.
"""
from typing import Any


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0
    return int(value)


class LegUsage:
    """Sums the usage of one ``runner.run_async`` call's events."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_input_tokens = 0
        self.cache_write_input_tokens = 0
        self.model_calls = 0

    def observe(self, event: Any) -> None:
        """Count ``event``'s usage if it carries a model call's final usage."""
        if getattr(event, "partial", False):
            return
        usage = getattr(event, "usage_metadata", None)
        if usage is None:
            return
        prompt = _int(getattr(usage, "prompt_token_count", 0))
        cache_read = _int(getattr(usage, "cached_content_token_count", 0))
        cache_write = _int(getattr(usage, "cache_creation_input_tokens", 0))
        # LiteLLM's completion_tokens already includes reasoning tokens.
        output = _int(getattr(usage, "candidates_token_count", 0))
        if not (prompt or output):
            return
        self.input_tokens += max(0, prompt - cache_read - cache_write)
        self.output_tokens += output
        self.cache_read_input_tokens += cache_read
        self.cache_write_input_tokens += cache_write
        self.model_calls += 1

    def event(self) -> dict[str, Any] | None:
        """The ``usage`` stream event for this leg, or None if it made no call."""
        if not self.model_calls:
            return None
        return {"usage": {
            "inputTokens": self.input_tokens,
            "outputTokens": self.output_tokens,
            "cacheReadInputTokens": self.cache_read_input_tokens,
            "cacheWriteInputTokens": self.cache_write_input_tokens,
            "modelCalls": self.model_calls,
        }}
