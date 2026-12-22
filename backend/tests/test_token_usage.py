"""Measured token usage and prompt-cache pricing (issues #94 and #97)."""
import asyncio
import json
import unittest
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

from app.routers import invocations
from app.routers.invocations import invoke_agent_stream, invoke_harness_agent_stream
from app.services import harness, model_catalog, token_usage
from app.services.token_usage import (
    MAX_REPORTED_TOKENS,
    USAGE_SOURCE_AGENT,
    USAGE_SOURCE_ESTIMATED,
    USAGE_SOURCE_HARNESS,
    USAGE_SOURCE_PARTIAL,
    HarnessLegTracker,
    TokenUsage,
    UsageCollector,
    finalize_usage,
    parse_reported_usage,
    price_usage,
)

MODEL = "us.anthropic.claude-sonnet-4-6"
PRICING = {
    "model_id": MODEL,
    "input_price_per_1k_tokens": 3.0,
    "output_price_per_1k_tokens": 15.0,
    "cache_read_price_per_1k_tokens": 0.3,
    "cache_write_price_per_1k_tokens": 3.75,
}


def _usage_chunk(**counts: int) -> dict[str, Any]:
    return {"type": "structured", "content": {"usage": {
        "inputTokens": 0, "outputTokens": 0, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 0,
        "modelCalls": 1, **counts}}}


def _parse_sse(raw: list[str]) -> list[dict[str, Any]]:
    events = []
    for block in raw:
        lines = dict(line.split(": ", 1) for line in block.strip().splitlines() if ": " in line)
        if "event" in lines and "data" in lines:
            events.append({"event": lines["event"], **json.loads(lines["data"])})
    return events


class TestParseReportedUsage(unittest.TestCase):
    def test_full_event(self) -> None:
        usage = parse_reported_usage({"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 100,
                                      "cacheWriteInputTokens": 20, "modelCalls": 3})
        self.assertEqual(usage, TokenUsage(10, 5, 100, 20, 3))

    def test_cache_fields_and_calls_are_optional(self) -> None:
        self.assertEqual(parse_reported_usage({"inputTokens": 1, "outputTokens": 2}), TokenUsage(1, 2, 0, 0, 0))

    def test_rejects_bad_reports(self) -> None:
        for payload in (
            None, [], "usage",
            {"outputTokens": 2},
            {"inputTokens": 1},
            {"inputTokens": -1, "outputTokens": 2},
            {"inputTokens": 1.5, "outputTokens": 2},
            {"inputTokens": True, "outputTokens": 2},
            {"inputTokens": "10", "outputTokens": 2},
            {"inputTokens": MAX_REPORTED_TOKENS + 1, "outputTokens": 2},
            {"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": -5},
            {"inputTokens": 1, "outputTokens": 2, "modelCalls": 10 ** 9},
        ):
            with self.subTest(payload=payload):
                self.assertIsNone(parse_reported_usage(payload))


class TestUsageCollector(unittest.TestCase):
    def test_sums_legs(self) -> None:
        collector = UsageCollector()
        self.assertTrue(collector.record_agent_event({"inputTokens": 10, "outputTokens": 5, "modelCalls": 2}))
        self.assertTrue(collector.record_agent_event({"inputTokens": 4, "outputTokens": 1, "cacheReadInputTokens": 7,
                                                      "modelCalls": 1}))
        self.assertEqual(collector.total(), TokenUsage(14, 6, 7, 0, 3))
        self.assertEqual(collector.source(), USAGE_SOURCE_AGENT)

    def test_rejected_report_is_not_counted(self) -> None:
        collector = UsageCollector()
        self.assertFalse(collector.record_agent_event({"inputTokens": -1, "outputTokens": 1}))
        self.assertFalse(collector.has_usage)
        self.assertEqual(collector.rejected_reports, 1)

    def test_sources(self) -> None:
        collector = UsageCollector(measured_source=USAGE_SOURCE_HARNESS)
        self.assertEqual(collector.source(), USAGE_SOURCE_ESTIMATED)
        collector.add_measured(TokenUsage(1, 1))
        self.assertEqual(collector.source(), USAGE_SOURCE_HARNESS)
        collector.add_estimated(TokenUsage(1, 1))
        self.assertEqual(collector.source(), USAGE_SOURCE_PARTIAL)


class TestPriceUsage(unittest.TestCase):
    def test_cache_tokens_use_cache_prices(self) -> None:
        usage = TokenUsage(input_tokens=1000, output_tokens=1000, cache_read_input_tokens=10000,
                           cache_write_input_tokens=2000)
        self.assertEqual(price_usage(usage, PRICING), round(3.0 + 15.0 + 3.0 + 7.5, 6))

    def test_missing_cache_prices_fall_back_to_input_price(self) -> None:
        pricing = {"input_price_per_1k_tokens": 3.0, "output_price_per_1k_tokens": 15.0}
        usage = TokenUsage(cache_read_input_tokens=1000, cache_write_input_tokens=1000)
        self.assertEqual(price_usage(usage, pricing), 6.0)

    def test_unpriced_model(self) -> None:
        self.assertIsNone(price_usage(TokenUsage(1, 1), None))


class TestFinalizeUsage(unittest.TestCase):
    def test_reported_usage_is_not_reestimated(self) -> None:
        collector = UsageCollector()
        collector.add_measured(TokenUsage(500, 50, 2000, 0, 2))
        with patch.object(token_usage, "count_input_tokens") as count_in, \
                patch.object(token_usage, "find_model_pricing", return_value=PRICING):
            result = finalize_usage(collector, MODEL, "hi", "hello", "us-east-1")
        count_in.assert_not_called()
        self.assertEqual(result.usage_source, USAGE_SOURCE_AGENT)
        self.assertEqual(result.usage, TokenUsage(500, 50, 2000, 0, 2))
        self.assertEqual(result.estimated_cost, round(1.5 + 0.75 + 0.6, 6))

    def test_nothing_reported_is_estimated(self) -> None:
        with patch.object(token_usage, "count_input_tokens", return_value=7), \
                patch.object(token_usage, "count_output_tokens", return_value=3), \
                patch.object(token_usage, "find_model_pricing", return_value=None):
            result = finalize_usage(UsageCollector(), MODEL, "hi", "hello", "us-east-1")
        self.assertEqual(result.usage_source, USAGE_SOURCE_ESTIMATED)
        self.assertEqual((result.usage.input_tokens, result.usage.output_tokens), (7, 3))
        self.assertIsNone(result.estimated_cost)

    def test_heuristic_without_model(self) -> None:
        result = finalize_usage(UsageCollector(), None, "x" * 40, "y" * 8, "us-east-1")
        self.assertEqual((result.usage.input_tokens, result.usage.output_tokens), (10, 2))


class TestHarnessLegTracker(unittest.TestCase):
    def test_leg_with_metadata_is_measured(self) -> None:
        collector = UsageCollector(measured_source=USAGE_SOURCE_HARNESS)
        legs = HarnessLegTracker(collector, None, "us-east-1")
        legs.start("prompt")
        legs.add_metadata({"input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": 90, "model_calls": 2})
        legs.finish()
        self.assertEqual(collector.total(), TokenUsage(10, 4, 90, 0, 2))
        self.assertEqual(collector.source(), USAGE_SOURCE_HARNESS)

    def test_leg_without_metadata_is_estimated(self) -> None:
        # Issue #97: the leg that ends in tool_use carries no metadata event.
        collector = UsageCollector(measured_source=USAGE_SOURCE_HARNESS)
        legs = HarnessLegTracker(collector, None, "us-east-1")
        legs.start("p" * 400)
        legs.add_text("t" * 40)
        legs.finish({"action_summary": "x"})
        legs.start("tool result")
        legs.add_metadata({"input_tokens": 300, "output_tokens": 20, "model_calls": 1})
        legs.finish()
        self.assertEqual(collector.source(), USAGE_SOURCE_PARTIAL)
        self.assertEqual(collector.estimated.input_tokens, 100)
        self.assertGreater(collector.estimated.output_tokens, 10)
        self.assertEqual(collector.measured, TokenUsage(300, 20, 0, 0, 1))

    def test_finish_is_idempotent(self) -> None:
        collector = UsageCollector()
        legs = HarnessLegTracker(collector, None, "us-east-1")
        legs.start("abcd")
        legs.finish()
        legs.finish()
        self.assertEqual(collector.estimated_legs, 1)

    def test_bad_metadata_values_count_as_zero(self) -> None:
        collector = UsageCollector()
        legs = HarnessLegTracker(collector, None, "us-east-1")
        legs.start("abcd")
        legs.add_metadata({"input_tokens": -4, "output_tokens": "9"})
        legs.finish()
        self.assertEqual(collector.measured, TokenUsage())


class TestHarnessStreamUsage(unittest.TestCase):
    def test_sums_usage_blocks_including_cache(self) -> None:
        usage = harness._StreamUsage()
        usage.add({"inputTokens": 10, "outputTokens": 3, "cacheReadInputTokens": 50, "cacheWriteInputTokens": 5})
        usage.add({"inputTokens": 2, "outputTokens": 1})
        usage.add({})
        usage.add(None)
        event = usage.event()
        self.assertEqual(event["type"], "metadata")
        self.assertEqual(event["content"], {
            "input_tokens": 12, "output_tokens": 4, "cache_read_input_tokens": 50,
            "cache_write_input_tokens": 5, "total_tokens": 71, "model_calls": 2,
        })

    def test_no_usage_means_no_event(self) -> None:
        self.assertIsNone(harness._StreamUsage().event())


class TestCatalogCachePrices(unittest.TestCase):
    def test_litellm_cache_costs_become_per_1k_prices(self) -> None:
        pricing = model_catalog._litellm_pricing_by_normalized_id({
            "anthropic.claude-sonnet-4-6": {  # nosec B105 - LiteLLM pricing keys, not credentials
                "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05,  # nosec B105 - LiteLLM pricing keys, not credentials
                "cache_read_input_token_cost": 3e-07, "cache_creation_input_token_cost": 3.75e-06,
            },
            "amazon.nova-lite-v1:0": {"input_cost_per_token": 6e-08, "output_cost_per_token": 2.4e-07},  # nosec B105 - LiteLLM pricing keys, not credentials
        })
        claude = pricing[model_catalog._normalize_model_id("anthropic.claude-sonnet-4-6")]
        self.assertAlmostEqual(claude["cache_read_price_per_1k_tokens"], 0.0003)
        self.assertAlmostEqual(claude["cache_write_price_per_1k_tokens"], 0.00375)
        nova = pricing[model_catalog._normalize_model_id("amazon.nova-lite-v1:0")]
        self.assertIsNone(nova["cache_read_price_per_1k_tokens"])

    def test_merged_entry_carries_cache_prices(self) -> None:
        static = [{"model_id": MODEL, "display_name": "Sonnet", "input_price_per_1k_tokens": 1,
                   "output_price_per_1k_tokens": 2}]
        pricing = {model_catalog._normalize_model_id(MODEL): {  # nosec B105 - LiteLLM pricing keys, not credentials
            "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05,
            "cache_read_price_per_1k_tokens": 0.0003, "cache_write_price_per_1k_tokens": 0.00375,
        }}
        merged = model_catalog._merge_models(static, None, pricing)
        self.assertEqual(merged[0]["cache_read_price_per_1k_tokens"], 0.0003)
        self.assertEqual(merged[0]["cache_write_price_per_1k_tokens"], 0.00375)


def _agent() -> MagicMock:
    entry = MagicMock(key="AGENT_CONFIG_JSON", value=json.dumps({"model_id": MODEL}))
    return MagicMock(config_entries=[entry], arn="arn", region="us-east-1", runtime_id="rt")


class _Invocation:
    """Stands in for the Invocation row so recorded columns can be read back."""

    invocation_id = "i1"
    cold_start_latency_ms = None
    agent_start_time = None
    client_duration_ms = None
    memory_estimated_cost = None
    memory_events_sent = None
    memory_retrievals = None
    stm_cost = None
    ltm_cost = None


class TestCustomAgentUsage(unittest.TestCase):
    """invoke_agent_stream records what the agent reported across legs."""

    def _run(self, main: list[dict[str, Any]], resume: list[dict[str, Any]] | None = None
             ) -> tuple[list[dict[str, Any]], _Invocation, MagicMock]:
        def fake_invoke_agent(**kwargs: Any) -> Iterator[dict[str, Any]]:
            yield from (resume or []) if kwargs.get("interrupt_response") else main

        async def fake_wait(request_id: str, timeout: float) -> dict[str, Any]:
            return {"decision": "approved", "decided_by": "reviewer", "reason": None}

        invocation = _Invocation()
        session = MagicMock(session_id="s1", qualifier="DEFAULT", user_id="u1")

        async def collect() -> list[str]:
            return [e async for e in invoke_agent_stream(_agent(), session, invocation, MagicMock(), 0.0, "hi")]

        with patch.object(invocations, "invoke_agent", side_effect=fake_invoke_agent), \
                patch("app.routers.approvals.create_approval_request", return_value="req-1"), \
                patch("app.routers.approvals.wait_for_approval", side_effect=fake_wait), \
                patch.object(invocations, "get_log_events", return_value=[]), \
                patch.object(token_usage, "find_model_pricing", return_value=PRICING), \
                patch.object(token_usage, "count_input_tokens", return_value=1) as count_in, \
                patch.object(token_usage, "count_output_tokens", return_value=1):
            events = _parse_sse(asyncio.run(collect()))
        return events, invocation, count_in

    def test_usage_summed_across_an_approval_resume(self) -> None:
        interrupt = {"type": "structured", "content": {"interrupt": {"interrupts": [
            {"id": "intr-1", "name": "tool-approval", "reason": {"tool_name": "t", "tool_input_summary": "{}",
                                                                 "tool_input_size": 2}}]}}}
        main = [{"type": "text", "content": "checking"}, _usage_chunk(inputTokens=1200, outputTokens=40,
                                                                      cacheWriteInputTokens=3000), interrupt]
        resume = [{"type": "text", "content": "done"}, _usage_chunk(inputTokens=300, outputTokens=60,
                                                                    cacheReadInputTokens=3000, modelCalls=2)]
        events, invocation, count_in = self._run(main, resume)
        count_in.assert_not_called()
        self.assertEqual(invocation.input_tokens, 1500)
        self.assertEqual(invocation.output_tokens, 100)
        self.assertEqual(invocation.cache_read_input_tokens, 3000)
        self.assertEqual(invocation.cache_write_input_tokens, 3000)
        self.assertEqual(invocation.model_calls, 3)
        self.assertEqual(invocation.usage_source, USAGE_SOURCE_AGENT)
        self.assertEqual(invocation.cost_source, "estimated")
        expected_cost = round(1.5 * 3.0 + 0.1 * 15.0 + 3.0 * 0.3 + 3.0 * 3.75, 6)
        self.assertEqual(invocation.estimated_cost, expected_cost)
        end = next(e for e in events if e["event"] == "session_end")
        self.assertEqual(end["usage_source"], USAGE_SOURCE_AGENT)
        self.assertEqual(end["cache_read_input_tokens"], 3000)
        self.assertEqual(end["estimated_cost"], expected_cost)
        # Usage is recorded, never relayed as text.
        self.assertEqual("".join(e.get("text", "") for e in events if e["event"] == "chunk"), "checkingdone")

    def test_agent_without_usage_events_is_estimated(self) -> None:
        events, invocation, count_in = self._run([{"type": "text", "content": "hello"}])
        count_in.assert_called_once()
        self.assertEqual(invocation.usage_source, USAGE_SOURCE_ESTIMATED)
        self.assertEqual((invocation.input_tokens, invocation.output_tokens), (1, 1))
        self.assertEqual(invocation.cache_read_input_tokens, 0)

    def test_malformed_usage_falls_back_to_estimate(self) -> None:
        bad = {"type": "structured", "content": {"usage": {"inputTokens": -5, "outputTokens": 1}}}
        events, invocation, count_in = self._run([{"type": "text", "content": "hello"}, bad])
        count_in.assert_called_once()
        self.assertEqual(invocation.usage_source, USAGE_SOURCE_ESTIMATED)


class TestBackgroundFinalizeUsage(unittest.TestCase):
    def test_drain_records_reported_usage(self) -> None:
        reported = UsageCollector()
        reported.add_measured(TokenUsage(100, 10, 0, 0, 1))
        remaining = iter([{"type": "text", "content": "rest"}, _usage_chunk(inputTokens=50, outputTokens=5)])
        row = MagicMock()
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = row
        with patch.object(invocations, "SessionLocal", return_value=db), \
                patch.object(invocations, "get_log_events", return_value=[]), \
                patch.object(token_usage, "find_model_pricing", return_value=None):
            invocations._finalize_invocation("i1", "s1", "rt", "DEFAULT", "us-east-1", MODEL, "hi", [], [],
                                             0.0, remaining, reported)
        self.assertEqual((row.input_tokens, row.output_tokens), (150, 15))
        self.assertEqual(row.usage_source, USAGE_SOURCE_AGENT)
        self.assertEqual(row.response_text, "rest")


class TestManagedAgentUsage(unittest.TestCase):
    """invoke_harness_agent_stream sums every leg and estimates one with no metadata (#97)."""

    def _run(self, main: list[dict[str, Any]], resume: list[dict[str, Any]]) -> _Invocation:
        def fake_invoke_harness_stream(**kwargs: Any) -> Iterator[dict[str, Any]]:
            yield from main

        def fake_resume(**kwargs: Any) -> Iterator[dict[str, Any]]:
            return iter(resume)

        async def fake_wait(request_id: str, timeout: float) -> dict[str, Any]:
            return {"decision": "approved", "decided_by": "reviewer", "reason": None}

        invocation = _Invocation()
        session = MagicMock(session_id="s1", qualifier="DEFAULT", user_id="u1")

        async def collect() -> list[str]:
            return [e async for e in invoke_harness_agent_stream(_agent(), session, invocation, MagicMock(), 0.0,
                                                                 "hi")]

        with patch.object(invocations, "invoke_harness_stream", side_effect=fake_invoke_harness_stream), \
                patch("app.services.harness.resume_harness_stream", side_effect=fake_resume), \
                patch("app.routers.approvals.create_approval_request", return_value="req-1"), \
                patch("app.routers.approvals.wait_for_approval", side_effect=fake_wait), \
                patch.object(token_usage, "find_model_pricing", return_value=PRICING), \
                patch.object(token_usage, "count_input_tokens", return_value=25), \
                patch.object(token_usage, "count_output_tokens", return_value=8):
            asyncio.run(collect())
        return invocation

    def test_single_leg_with_metadata(self) -> None:
        meta = {"type": "metadata", "content": {"input_tokens": 900, "output_tokens": 30,
                                                "cache_read_input_tokens": 4000, "model_calls": 3}}
        invocation = self._run([{"type": "text", "content": "ok"}, meta], [])
        self.assertEqual((invocation.input_tokens, invocation.output_tokens), (900, 30))
        self.assertEqual(invocation.cache_read_input_tokens, 4000)
        self.assertEqual(invocation.model_calls, 3)
        self.assertEqual(invocation.usage_source, USAGE_SOURCE_HARNESS)
        self.assertEqual(invocation.cost_source, "harness")

    def test_tool_use_leg_without_metadata_is_estimated(self) -> None:
        stop = {"type": "tool_use_stop", "content": {"tool_use_id": "tu-1", "tool_name": "user_confirmation",
                                                     "tool_input": {"action_summary": "x"}}}
        resume_meta = {"type": "metadata", "content": {"input_tokens": 700, "output_tokens": 50, "model_calls": 1}}
        invocation = self._run([{"type": "text", "content": "asking"}, stop],
                               [{"type": "text", "content": "done"}, resume_meta])
        # Before: the resume's 700/50 alone was recorded as the whole invocation.
        self.assertEqual(invocation.input_tokens, 725)
        self.assertEqual(invocation.output_tokens, 58)
        self.assertEqual(invocation.usage_source, USAGE_SOURCE_PARTIAL)

    def test_no_metadata_anywhere_is_estimated(self) -> None:
        invocation = self._run([{"type": "text", "content": "ok"}], [])
        self.assertEqual((invocation.input_tokens, invocation.output_tokens), (25, 8))
        self.assertEqual(invocation.usage_source, USAGE_SOURCE_ESTIMATED)


class TestEvaluationRunUsage(unittest.TestCase):
    def test_invoke_text_collects_usage(self) -> None:
        from app.routers import evaluations
        chunks = [{"type": "text", "content": "Hi"}, _usage_chunk(inputTokens=40, outputTokens=4)]
        with patch.object(evaluations, "invoke_agent", return_value=iter(chunks)):
            invoked = evaluations._invoke_text("arn", "us-east-1", "s1", "hello", None, None, [])
        self.assertEqual(invoked.text, "Hi")
        self.assertIsNone(invoked.error)
        self.assertEqual(invoked.usage.total(), TokenUsage(40, 4, 0, 0, 1))

    def test_record_invocation_stores_reported_usage_only(self) -> None:
        from app.routers import evaluations
        collector = UsageCollector()
        collector.add_measured(TokenUsage(1000, 100, 0, 0, 1))
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from app.db import Base
        from app.models.invocation import Invocation
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=engine)
        db = sessionmaker(bind=engine)()
        self.addCleanup(db.close)
        with patch.object(evaluations, "find_model_pricing", return_value=PRICING):
            evaluations._record_invocation(db, 1, "s1", "hello", "Hi", "u1", collector, MODEL)
            evaluations._record_invocation(db, 1, "s2", "hello", "Hi", "u1", UsageCollector(), MODEL)
        measured = db.query(Invocation).filter_by(session_id="s1").one()
        unreported = db.query(Invocation).filter_by(session_id="s2").one()
        self.assertEqual((measured.status, unreported.status), ("complete", "complete"))
        self.assertEqual((measured.input_tokens, measured.output_tokens), (1000, 100))
        self.assertEqual(measured.usage_source, USAGE_SOURCE_AGENT)
        self.assertEqual(measured.estimated_cost, 4.5)
        self.assertEqual(measured.model_id, MODEL)
        self.assertIsNone(unreported.input_tokens)
        self.assertIsNone(unreported.usage_source)


if __name__ == "__main__":
    unittest.main()
