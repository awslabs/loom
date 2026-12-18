"""Token usage and model cost for one invocation (issue #94).

An agent's own model calls are the only accurate count of what an
invocation used: the system prompt, tool specs, conversation history, every
tool-loop call and any prompt-cache hits are all invisible to Loom. So the
agent runtimes report usage at the end of each leg of an invocation (the
first call, then each approval or elicitation resume), and managed agents
report it in the harness stream's ``metadata`` events. This module sums
those legs, falls back to an estimate when nothing was measured (an agent
deployed before this was added), and prices the result.

``input_tokens`` is the uncached input, as Bedrock Converse reports it:
cache reads and writes are counted separately, never inside it.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from app.services.tokens import count_input_tokens, count_output_tokens

logger = logging.getLogger(__name__)

# usage_source values: where an invocation's token counts came from.
USAGE_SOURCE_AGENT = "agent_reported"
USAGE_SOURCE_HARNESS = "harness_reported"
USAGE_SOURCE_ESTIMATED = "estimated"
# Some legs measured, others estimated (a harness leg with no usage metadata).
USAGE_SOURCE_PARTIAL = "partially_estimated"

# A reported value above these is treated as bad data rather than recorded.
MAX_REPORTED_TOKENS = 1_000_000_000
MAX_REPORTED_MODEL_CALLS = 100_000

# Keys of the agent's ``{"usage": {...}}`` stream event (Converse names).
_REPORTED_TOKEN_KEYS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_read_input_tokens": "cacheReadInputTokens",
    "cache_write_input_tokens": "cacheWriteInputTokens",
}


@dataclass
class TokenUsage:
    """Token counts for one leg, or summed across legs."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    model_calls: int = 0

    def add(self, other: "TokenUsage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_input_tokens += other.cache_read_input_tokens
        self.cache_write_input_tokens += other.cache_write_input_tokens
        self.model_calls += other.model_calls

    def is_empty(self) -> bool:
        return not (
            self.input_tokens or self.output_tokens
            or self.cache_read_input_tokens or self.cache_write_input_tokens
        )


def _count(value: Any, limit: int) -> int | None:
    """A reported count as a non-negative int within ``limit``, else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > limit:
        return None
    return value


def parse_reported_usage(payload: Any) -> TokenUsage | None:
    """Validate an agent's ``usage`` event payload.

    The agent runtime is a container the agent's builder controls, so its
    numbers are checked rather than trusted: every present field must be a
    non-negative int within bounds, and input and output must both be
    present. Anything else rejects the whole event (returns None), so a
    malformed report falls back to the estimate instead of recording junk.
    """
    if not isinstance(payload, dict):
        return None
    counts: dict[str, int] = {}
    for attr, key in _REPORTED_TOKEN_KEYS.items():
        if key not in payload:
            if key in ("inputTokens", "outputTokens"):
                return None
            counts[attr] = 0
            continue
        value = _count(payload[key], MAX_REPORTED_TOKENS)
        if value is None:
            return None
        counts[attr] = value
    model_calls = 0
    if "modelCalls" in payload:
        parsed_calls = _count(payload["modelCalls"], MAX_REPORTED_MODEL_CALLS)
        if parsed_calls is None:
            return None
        model_calls = parsed_calls
    return TokenUsage(model_calls=model_calls, **counts)


@dataclass
class UsageCollector:
    """Sums one invocation's usage across its legs.

    ``measured_source`` is what a fully measured invocation is labelled:
    ``agent_reported`` for agent runtimes, ``harness_reported`` for managed
    agents.
    """

    measured_source: str = USAGE_SOURCE_AGENT
    measured: TokenUsage = field(default_factory=TokenUsage)
    estimated: TokenUsage = field(default_factory=TokenUsage)
    measured_legs: int = 0
    estimated_legs: int = 0
    rejected_reports: int = 0

    def add_measured(self, usage: TokenUsage) -> None:
        self.measured.add(usage)
        self.measured_legs += 1

    def add_estimated(self, usage: TokenUsage) -> None:
        self.estimated.add(usage)
        self.estimated_legs += 1

    def record_agent_event(self, payload: Any) -> bool:
        """Record an agent's ``usage`` event. Returns False if it was rejected."""
        usage = parse_reported_usage(payload)
        if usage is None:
            self.rejected_reports += 1
            logger.warning("Ignoring malformed usage event from agent runtime")
            return False
        self.add_measured(usage)
        return True

    @property
    def has_usage(self) -> bool:
        return bool(self.measured_legs or self.estimated_legs)

    def total(self) -> TokenUsage:
        total = TokenUsage()
        total.add(self.measured)
        total.add(self.estimated)
        return total

    def source(self) -> str:
        if self.measured_legs and self.estimated_legs:
            return USAGE_SOURCE_PARTIAL
        if self.measured_legs:
            return self.measured_source
        return USAGE_SOURCE_ESTIMATED


@dataclass
class UsageResult:
    """An invocation's final token counts, where they came from, and their cost."""

    usage: TokenUsage
    usage_source: str
    estimated_cost: float | None


def estimate_usage(model_id: str | None, input_text: str, output_text: str, region: str) -> TokenUsage:
    """Estimate one leg from its visible text (a lower bound: the system
    prompt, tool specs and history the model also read aren't counted)."""
    if model_id:
        input_tokens = count_input_tokens(model_id, input_text, region) if input_text else 0
        output_tokens = count_output_tokens(model_id, output_text, region) if output_text else 0
    else:
        input_tokens = max(1, len(input_text) // 4) if input_text else 0
        output_tokens = max(1, len(output_text) // 4) if output_text else 0
    return TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens)


def find_model_pricing(model_id: str | None) -> dict[str, Any] | None:
    """The catalog entry that prices ``model_id``, or None if it isn't priced."""
    if not model_id:
        return None
    from app.routers.agents import DEFAULT_REGION
    from app.services.model_catalog import get_merged_models

    models = get_merged_models(DEFAULT_REGION)
    return next((m for m in models if m["model_id"] == model_id), None)


def price_usage(usage: TokenUsage, pricing: dict[str, Any] | None) -> float | None:
    """Model cost of ``usage`` at the catalog's per-1k-token prices.

    Cache tokens use the model's cache read/write prices. A model whose
    catalog entry has none (curated entries LiteLLM's pricing didn't enrich)
    prices them at the input rate, which overstates reads and slightly
    understates writes for models that discount them.
    """
    if pricing is None:
        return None
    input_price = pricing.get("input_price_per_1k_tokens") or 0
    output_price = pricing.get("output_price_per_1k_tokens") or 0
    cache_read_price = pricing.get("cache_read_price_per_1k_tokens")
    cache_write_price = pricing.get("cache_write_price_per_1k_tokens")
    if cache_read_price is None:
        cache_read_price = input_price
    if cache_write_price is None:
        cache_write_price = input_price
    cost = (
        usage.input_tokens / 1000 * input_price
        + usage.output_tokens / 1000 * output_price
        + usage.cache_read_input_tokens / 1000 * cache_read_price
        + usage.cache_write_input_tokens / 1000 * cache_write_price
    )
    return round(cost, 6)


def finalize_usage(
    collector: UsageCollector,
    model_id: str | None,
    prompt: str,
    output_text: str,
    region: str,
) -> UsageResult:
    """Total an invocation's usage and price it.

    Blocking (CountTokens and the model catalog can call AWS): async
    callers run it with ``asyncio.to_thread``. When no leg reported or
    estimated anything, the whole invocation is estimated from the prompt
    and response text, as Loom did before agents reported usage.
    """
    if not collector.has_usage:
        collector.add_estimated(estimate_usage(model_id, prompt, output_text, region))
    usage = collector.total()
    cost = price_usage(usage, find_model_pricing(model_id))
    result = UsageResult(usage=usage, usage_source=collector.source(), estimated_cost=cost)
    logger.info(
        "Token usage (%s): input=%d output=%d cache_read=%d cache_write=%d model_calls=%d cost=%s",
        result.usage_source, usage.input_tokens, usage.output_tokens,
        usage.cache_read_input_tokens, usage.cache_write_input_tokens, usage.model_calls, cost,
    )
    return result


def apply_usage(invocation: Any, result: UsageResult) -> None:
    """Write ``result`` onto an Invocation row (the caller commits)."""
    invocation.input_tokens = result.usage.input_tokens
    invocation.output_tokens = result.usage.output_tokens
    invocation.cache_read_input_tokens = result.usage.cache_read_input_tokens
    invocation.cache_write_input_tokens = result.usage.cache_write_input_tokens
    invocation.model_calls = result.usage.model_calls or None
    invocation.usage_source = result.usage_source
    invocation.estimated_cost = result.estimated_cost


def usage_event_fields(result: UsageResult) -> dict[str, Any]:
    """The usage fields of a ``session_end`` SSE event."""
    return {
        "input_tokens": result.usage.input_tokens,
        "output_tokens": result.usage.output_tokens,
        "cache_read_input_tokens": result.usage.cache_read_input_tokens,
        "cache_write_input_tokens": result.usage.cache_write_input_tokens,
        "model_calls": result.usage.model_calls or None,
        "usage_source": result.usage_source,
        "estimated_cost": result.estimated_cost,
    }


def usage_from_harness_metadata(meta: Any) -> TokenUsage:
    """A TokenUsage from a harness stream's ``metadata`` chunk
    (``app.services.harness._StreamUsage.event``)."""
    if not isinstance(meta, dict):
        return TokenUsage()

    def _value(key: str, limit: int = MAX_REPORTED_TOKENS) -> int:
        return _count(meta.get(key, 0), limit) or 0

    return TokenUsage(
        input_tokens=_value("input_tokens"),
        output_tokens=_value("output_tokens"),
        cache_read_input_tokens=_value("cache_read_input_tokens"),
        cache_write_input_tokens=_value("cache_write_input_tokens"),
        model_calls=_value("model_calls", MAX_REPORTED_MODEL_CALLS),
    )


class HarnessLegTracker:
    """Per-leg usage for a managed-agent invocation.

    A harness invocation runs as legs: the first call, then one resume per
    inline-function round trip. Each leg's stream should end with a
    ``metadata`` chunk, but a leg ending in ``tool_use`` has been seen to
    emit none (issue #97), which used to leave that leg's tokens out. A leg
    that ends without one is estimated from its own input and output text
    instead, and the invocation is labelled ``partially_estimated``.
    """

    def __init__(self, collector: UsageCollector, model_id: str | None, region: str) -> None:
        self.collector = collector
        self.model_id = model_id
        self.region = region
        self._open = False
        self._input_text = ""
        self._output: list[str] = []
        self._reported = False

    def start(self, input_text: str) -> None:
        """Begin a leg whose model input is ``input_text``."""
        self._open = True
        self._input_text = input_text
        self._output = []
        self._reported = False

    def add_text(self, text: str) -> None:
        if self._open:
            self._output.append(text)

    def add_metadata(self, meta: Any) -> None:
        self.collector.add_measured(usage_from_harness_metadata(meta))
        self._reported = True

    def finish(self, tool_input: Any = None) -> None:
        """End the leg; estimate it if it reported no usage. Blocking
        (CountTokens): async callers run it with ``asyncio.to_thread``."""
        if not self._open:
            return
        self._open = False
        if self._reported:
            return
        output_text = "".join(self._output)
        if tool_input:
            output_text += json.dumps(tool_input)
        logger.info("Harness leg reported no usage; estimating it")
        self.collector.add_estimated(
            estimate_usage(self.model_id, self._input_text, output_text, self.region)
        )
