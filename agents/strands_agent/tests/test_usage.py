"""Each invocation leg reports its measured token usage (issue #94)."""

import asyncio
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from strands.telemetry.metrics import EventLoopMetrics

from src.handler import invoke
from src.integrations.usage import LegUsage, normalize_usage


def _record_call(metrics: EventLoopMetrics, usage: dict[str, int]) -> None:
    """What Strands does for one model call: a cycle, then its usage."""
    metrics.start_cycle(attributes={"event_loop_cycle_id": str(len(metrics.traces))})
    metrics.update_usage(usage)


class TestNormalizeUsage(unittest.TestCase):
    def test_bedrock_reports_cache_apart_from_input(self) -> None:
        usage = {"inputTokens": 20, "outputTokens": 10, "totalTokens": 1530,
                 "cacheReadInputTokens": 1000, "cacheWriteInputTokens": 500}
        self.assertEqual(normalize_usage(usage), {"inputTokens": 20, "outputTokens": 10,
                                                  "cacheReadInputTokens": 1000, "cacheWriteInputTokens": 500})

    def test_cache_folded_into_input_is_taken_out(self) -> None:
        usage = {"inputTokens": 1520, "outputTokens": 10, "totalTokens": 1530,
                 "cacheReadInputTokens": 1000, "cacheWriteInputTokens": 500}
        self.assertEqual(normalize_usage(usage)["inputTokens"], 20)

    def test_bad_values_count_as_zero(self) -> None:
        self.assertEqual(normalize_usage({"inputTokens": -1, "outputTokens": "3"}),
                         {"inputTokens": 0, "outputTokens": 0, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 0})
        self.assertEqual(normalize_usage(None)["inputTokens"], 0)


class TestLegUsage(unittest.TestCase):
    def test_reports_only_the_newest_invocation(self) -> None:
        agent = MagicMock(event_loop_metrics=EventLoopMetrics())
        metrics = agent.event_loop_metrics
        metrics.reset_usage_metrics()
        _record_call(metrics, {"inputTokens": 999, "outputTokens": 99, "totalTokens": 1098})

        leg = LegUsage(agent)
        metrics.reset_usage_metrics()
        _record_call(metrics, {"inputTokens": 100, "outputTokens": 10, "totalTokens": 2110,
                               "cacheReadInputTokens": 2000})
        _record_call(metrics, {"inputTokens": 50, "outputTokens": 5, "totalTokens": 55})
        self.assertEqual(leg.event(), {"usage": {
            "inputTokens": 150, "outputTokens": 15, "cacheReadInputTokens": 2000,
            "cacheWriteInputTokens": 0, "modelCalls": 2}})

    def test_leg_that_never_started_reports_nothing(self) -> None:
        agent = MagicMock(event_loop_metrics=EventLoopMetrics())
        agent.event_loop_metrics.reset_usage_metrics()
        _record_call(agent.event_loop_metrics, {"inputTokens": 5, "outputTokens": 5, "totalTokens": 10})
        self.assertIsNone(LegUsage(agent).event())

    def test_agent_without_metrics(self) -> None:
        self.assertIsNone(LegUsage(object()).event())


class TestHandlerReportsUsage(unittest.TestCase):
    def _agent(self, fail: bool = False) -> MagicMock:
        agent = MagicMock(event_loop_metrics=EventLoopMetrics())

        async def stream(prompt: Any, **kwargs: Any):
            agent.event_loop_metrics.reset_usage_metrics()
            _record_call(agent.event_loop_metrics, {"inputTokens": 30, "outputTokens": 7, "totalTokens": 37})
            yield {"data": "Hi"}
            if fail:
                raise RuntimeError("boom")

        agent.stream_async = stream
        return agent

    def _collect(self, agent: MagicMock, payload: dict[str, Any]) -> list[Any]:
        async def collect() -> list[Any]:
            return [e async for e in invoke(payload)]

        with patch("src.handler._get_agent", return_value=agent):
            return asyncio.run(collect())

    def test_simple_path_ends_with_usage(self) -> None:
        events = self._collect(self._agent(), {"prompt": "Hi", "session_id": "s1"})
        self.assertEqual(events[0], "Hi")
        self.assertEqual(events[-1]["usage"]["inputTokens"], 30)
        self.assertEqual(events[-1]["usage"]["modelCalls"], 1)

    def test_failed_leg_still_reports_usage(self) -> None:
        events = self._collect(self._agent(fail=True), {"prompt": "Hi", "session_id": "s1"})
        self.assertTrue(any(isinstance(e, str) and "Error" in e for e in events))
        self.assertEqual(events[-1]["usage"]["outputTokens"], 7)

    def test_elicitation_path_ends_with_usage(self) -> None:
        events = self._collect(self._agent(), {"prompt": "Hi", "session_id": "s2", "supports_elicitation": True})
        self.assertEqual(events[0], "Hi")
        self.assertEqual(events[-1]["usage"]["inputTokens"], 30)

    def test_elicitation_path_reports_usage_after_an_error(self) -> None:
        events = self._collect(self._agent(fail=True),
                               {"prompt": "Hi", "session_id": "s3", "supports_elicitation": True})
        self.assertIn("\n\nError: RuntimeError: boom", events)
        self.assertEqual(events[-1]["usage"]["outputTokens"], 7)

    def test_usage_comes_before_an_interrupt(self) -> None:
        agent = self._agent()
        inner = agent.stream_async

        async def interrupted(prompt: Any, **kwargs: Any):
            async for event in inner(prompt, **kwargs):
                yield event
            interrupt = MagicMock(id="i-1", reason={"tool_name": "t"})
            interrupt.name = "t-approval"
            yield {"result": MagicMock(stop_reason="interrupt", interrupts=[interrupt])}

        agent.stream_async = interrupted
        for payload in ({"prompt": "Hi", "session_id": "s4"},
                        {"prompt": "Hi", "session_id": "s5", "supports_elicitation": True}):
            with self.subTest(elicitation=payload.get("supports_elicitation", False)):
                events = [e for e in self._collect(agent, payload) if isinstance(e, dict)]
                self.assertEqual([next(iter(e)) for e in events], ["usage", "interrupt"])


if __name__ == "__main__":
    unittest.main()
