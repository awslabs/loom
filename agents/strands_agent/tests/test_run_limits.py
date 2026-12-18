"""Per-run limits (issue #97): parsing, clamping, and the handler passing them
to ``stream_async`` and reporting a limit that ended the run."""
import asyncio
import threading
import time
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from strands.telemetry.metrics import EventLoopMetrics

from src.config import _parse_config
from src.handler import invoke
from src.integrations.run_limits import RunLimiter, RunLimitsConfig, effective_limits, parse_run_limits


class TestParseAndClamp(unittest.TestCase):
    def test_absent_means_no_ceilings(self) -> None:
        self.assertIsNone(parse_run_limits(None))

    def test_rejects_non_object(self) -> None:
        with self.assertRaises(ValueError):
            parse_run_limits("75")

    def test_keeps_positive_ints_only(self) -> None:
        self.assertEqual(parse_run_limits({"max_iterations": 5, "timeout_seconds": -1, "max_output_tokens": False}),
                         RunLimitsConfig(max_iterations=5))

    def test_config_parses_run_limits(self) -> None:
        config = _parse_config({"system_prompt": "x", "model_id": "m", "run_limits": {"timeout_seconds": 30}})
        self.assertEqual(config.run_limits, RunLimitsConfig(timeout_seconds=30))

    def test_request_narrows_but_never_raises(self) -> None:
        ceilings = RunLimitsConfig(max_iterations=10, timeout_seconds=60)
        self.assertEqual(effective_limits({"max_iterations": 99, "timeout_seconds": 5, "max_output_tokens": 300}, ceilings),
                         RunLimitsConfig(max_iterations=10, timeout_seconds=5, max_output_tokens=300))
        self.assertEqual(effective_limits(None, ceilings), ceilings)
        self.assertEqual(effective_limits({"max_iterations": 3}, None), RunLimitsConfig(max_iterations=3))


class TestRunLimiter(unittest.TestCase):
    def test_stream_kwargs(self) -> None:
        limiter = RunLimiter(RunLimitsConfig(max_iterations=4, max_output_tokens=900, timeout_seconds=10))
        kwargs = limiter.stream_kwargs()
        self.assertEqual(kwargs["limits"], {"turns": 4, "output_tokens": 900})
        self.assertIsInstance(kwargs["cancel_signal"], threading.Event)

    def test_no_limits(self) -> None:
        self.assertEqual(RunLimiter(RunLimitsConfig()).stream_kwargs(), {"limits": None})

    def test_timeout_sets_the_cancel_signal(self) -> None:
        limiter = RunLimiter(RunLimitsConfig(timeout_seconds=1))
        with patch("src.integrations.run_limits.threading.Timer") as timer_cls:
            limiter.start()
            callback = timer_cls.call_args.args[1]
        callback()
        self.assertTrue(limiter.cancel_signal.is_set())
        self.assertEqual(limiter.limit_event(MagicMock(stop_reason="cancelled")),
                         {"limit_reached": {"limit": "timeout_seconds", "stop_reason": "cancelled"}})

    def test_stop_cancels_the_timer(self) -> None:
        limiter = RunLimiter(RunLimitsConfig(timeout_seconds=60))
        limiter.start()
        limiter.stop()
        limiter.stop()
        time.sleep(0.01)
        self.assertFalse(limiter.cancel_signal.is_set())

    def test_limit_events(self) -> None:
        limiter = RunLimiter(RunLimitsConfig())
        self.assertEqual(limiter.limit_event(MagicMock(stop_reason="limit_turns"))["limit_reached"]["limit"],
                         "max_iterations")
        self.assertEqual(limiter.limit_event(MagicMock(stop_reason="limit_output_tokens"))["limit_reached"]["limit"],
                         "max_output_tokens")
        # A cancel that wasn't the timeout isn't reported as a limit.
        self.assertIsNone(limiter.limit_event(MagicMock(stop_reason="cancelled")))
        self.assertIsNone(limiter.limit_event(MagicMock(stop_reason="end_turn")))
        self.assertIsNone(limiter.limit_event(None))


class TestHandlerAppliesLimits(unittest.TestCase):
    def _agent(self, stop_reason: str) -> tuple[MagicMock, list[dict[str, Any]]]:
        agent = MagicMock(event_loop_metrics=EventLoopMetrics())
        calls: list[dict[str, Any]] = []

        async def stream(prompt: Any, **kwargs: Any):
            calls.append(kwargs)
            agent.event_loop_metrics.reset_usage_metrics()
            agent.event_loop_metrics.start_cycle(attributes={"event_loop_cycle_id": "0"})
            agent.event_loop_metrics.update_usage({"inputTokens": 10, "outputTokens": 4, "totalTokens": 14})
            yield {"data": "Hi"}
            yield {"result": MagicMock(stop_reason=stop_reason, interrupts=[])}

        agent.stream_async = stream
        return agent, calls

    def _collect(self, agent: MagicMock, payload: dict[str, Any], config: Any = None) -> list[Any]:
        async def collect() -> list[Any]:
            return [e async for e in invoke(payload)]

        with patch("src.handler._get_agent", return_value=agent), patch("src.handler._config", config):
            return asyncio.run(collect())

    def test_payload_limits_clamped_to_config_and_reported(self) -> None:
        config = _parse_config({"system_prompt": "x", "model_id": "m", "run_limits": {"max_iterations": 5}})
        for extra in ({}, {"supports_elicitation": True}):
            with self.subTest(elicitation=bool(extra)):
                agent, calls = self._agent("limit_turns")
                events = self._collect(agent, {"prompt": "Hi", "session_id": "s", "run_limits": {
                    "max_iterations": 50, "max_output_tokens": 200}, **extra}, config)
                self.assertEqual(calls[0]["limits"], {"turns": 5, "output_tokens": 200})
                dicts = [e for e in events if isinstance(e, dict)]
                self.assertEqual([next(iter(e)) for e in dicts], ["usage", "limit_reached"])
                self.assertEqual(dicts[1]["limit_reached"], {"limit": "max_iterations", "stop_reason": "limit_turns"})

    def test_normal_end_has_no_limit_event(self) -> None:
        agent, calls = self._agent("end_turn")
        events = self._collect(agent, {"prompt": "Hi", "session_id": "s"})
        self.assertIsNone(calls[0]["limits"])
        self.assertFalse(any(isinstance(e, dict) and "limit_reached" in e for e in events))


if __name__ == "__main__":
    unittest.main()
