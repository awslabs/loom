"""Tests for per-run limits (issue #97): parsing, clamping, and the plugin
stopping a real ADK run before the next model call."""

import asyncio
import unittest
from typing import Any, AsyncGenerator, Optional
from unittest.mock import AsyncMock, patch

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools import FunctionTool
from google.genai import types

from src.config import _parse_config
from src.integrations.run_limits import (
    LIMIT_METADATA_KEY,
    RunLimiter,
    RunLimitsConfig,
    RunLimitsPlugin,
    current_limiter,
    effective_limits,
    is_limit_response,
    parse_run_limits,
)


class _LoopingLlm(BaseLlm):
    """Calls ``lookup`` on every turn, reporting ``output_tokens`` per call."""

    model: str = "looping"
    calls: int = 0
    output_tokens: int = 50

    async def generate_content_async(self, llm_request: Any, stream: bool = False) -> AsyncGenerator[LlmResponse, None]:
        self.calls += 1
        part = types.Part(function_call=types.FunctionCall(name="lookup", args={"q": str(self.calls)}))
        yield LlmResponse(
            content=types.Content(role="model", parts=[part]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=10, candidates_token_count=self.output_tokens,
            ),
        )


def lookup(q: str = "") -> dict:
    """Look something up."""
    return {"result": q}


def _runner(llm: BaseLlm) -> InMemoryRunner:
    agent = LlmAgent(name="root", model=llm, tools=[FunctionTool(lookup)])
    return InMemoryRunner(agent=agent, app_name="t", plugins=[RunLimitsPlugin()])


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class TestParseAndClamp(unittest.TestCase):
    def test_absent_means_no_ceilings(self) -> None:
        self.assertIsNone(parse_run_limits(None))

    def test_rejects_non_object(self) -> None:
        with self.assertRaises(ValueError):
            parse_run_limits([1])

    def test_keeps_positive_ints_only(self) -> None:
        limits = parse_run_limits({"max_iterations": 5, "timeout_seconds": 0, "max_output_tokens": True})
        self.assertEqual(limits, RunLimitsConfig(max_iterations=5))

    def test_config_parses_run_limits(self) -> None:
        config = _parse_config({"system_prompt": "x", "model_id": "m", "run_limits": {"max_iterations": 9}})
        self.assertEqual(config.run_limits, RunLimitsConfig(max_iterations=9))
        self.assertIsNone(_parse_config({"system_prompt": "x", "model_id": "m"}).run_limits)

    def test_request_narrows_but_never_raises(self) -> None:
        ceilings = RunLimitsConfig(max_iterations=10, timeout_seconds=60, max_output_tokens=None)
        limits = effective_limits({"max_iterations": 3, "timeout_seconds": 600, "max_output_tokens": 500}, ceilings)
        self.assertEqual(limits, RunLimitsConfig(max_iterations=3, timeout_seconds=60, max_output_tokens=500))

    def test_missing_request_uses_ceilings(self) -> None:
        ceilings = RunLimitsConfig(max_iterations=10)
        self.assertEqual(effective_limits(None, ceilings), ceilings)
        self.assertEqual(effective_limits({"max_iterations": "3"}, ceilings), ceilings)

    def test_no_ceilings(self) -> None:
        self.assertEqual(effective_limits({"max_iterations": 4}, None), RunLimitsConfig(max_iterations=4))


class TestRunLimiter(unittest.TestCase):
    def test_iterations(self) -> None:
        limiter = RunLimiter(RunLimitsConfig(max_iterations=2))
        self.assertIsNone(limiter.check())
        self.assertIsNone(limiter.check())
        self.assertEqual(limiter.check(), "max_iterations")
        self.assertEqual(limiter.limit_event(), {
            "limit_reached": {"limit": "max_iterations", "stop_reason": "max_iterations_exceeded"},
        })

    def test_backstop_is_one_past_the_limit(self) -> None:
        self.assertEqual(RunLimiter(RunLimitsConfig(max_iterations=2)).max_llm_calls(), 3)
        self.assertEqual(RunLimiter(RunLimitsConfig()).max_llm_calls(), 0)

    def test_timeout(self) -> None:
        clock = _FakeClock()
        limiter = RunLimiter(RunLimitsConfig(timeout_seconds=30), clock=clock)
        limiter.start()
        self.assertIsNone(limiter.check())
        clock.now = 30.0
        self.assertEqual(limiter.check(), "timeout_seconds")
        self.assertEqual(limiter.limit_event()["limit_reached"]["stop_reason"], "timeout_exceeded")

    def test_output_tokens(self) -> None:
        used = {"n": 0}
        limiter = RunLimiter(RunLimitsConfig(max_output_tokens=100), output_tokens=lambda: used["n"])
        self.assertIsNone(limiter.check())
        used["n"] = 100
        self.assertEqual(limiter.check(), "max_output_tokens")

    def test_no_limit_no_event(self) -> None:
        limiter = RunLimiter(RunLimitsConfig())
        for _ in range(5):
            self.assertIsNone(limiter.check())
        self.assertIsNone(limiter.limit_event())

    def test_mark_keeps_first_limit(self) -> None:
        limiter = RunLimiter(RunLimitsConfig())
        limiter.mark("max_iterations")
        limiter.mark("timeout_seconds")
        self.assertEqual(limiter.limit_event()["limit_reached"]["limit"], "max_iterations")


class TestPluginStopsARealRun(unittest.TestCase):
    """The plugin answers in the model's place; the turn ends on a model message."""

    def _run(self, limiter: Optional[RunLimiter], llm: _LoopingLlm) -> list[Any]:
        runner = _runner(llm)

        async def _go() -> list[Any]:
            session = await runner.session_service.create_session(app_name="t", user_id="u")
            token = current_limiter.set(limiter)
            try:
                message = types.Content(role="user", parts=[types.Part(text="go")])
                events = [e async for e in runner.run_async(user_id="u", session_id=session.id, new_message=message)]
            finally:
                current_limiter.reset(token)
            stored = await runner.session_service.get_session(app_name="t", user_id="u", session_id=session.id)
            return events, stored
        return asyncio.run(_go())

    def test_iteration_limit(self) -> None:
        llm = _LoopingLlm()
        events, session = self._run(RunLimiter(RunLimitsConfig(max_iterations=2)), llm)
        self.assertEqual(llm.calls, 2)
        self.assertTrue(is_limit_response(events[-1]))
        self.assertEqual(events[-1].custom_metadata[LIMIT_METADATA_KEY], "max_iterations")
        # The session ends on the model's (stand-in) reply, not a dangling tool result.
        last = session.events[-1]
        self.assertEqual(last.content.role, "model")
        self.assertFalse(any(p.function_call for p in last.content.parts))

    def test_output_token_limit(self) -> None:
        llm = _LoopingLlm(output_tokens=40)
        total = {"n": 0}

        limiter = RunLimiter(RunLimitsConfig(max_output_tokens=100), output_tokens=lambda: total["n"])
        runner = _runner(llm)

        async def _go() -> None:
            session = await runner.session_service.create_session(app_name="t", user_id="u")
            token = current_limiter.set(limiter)
            try:
                message = types.Content(role="user", parts=[types.Part(text="go")])
                async for event in runner.run_async(user_id="u", session_id=session.id, new_message=message):
                    usage = getattr(event, "usage_metadata", None)
                    if usage is not None and not event.partial:
                        total["n"] += usage.candidates_token_count or 0
            finally:
                current_limiter.reset(token)
        asyncio.run(_go())
        # 40 + 40 + 40 = 120 >= 100 after the third call; the fourth is stopped.
        self.assertEqual(llm.calls, 3)
        self.assertEqual(limiter.reached, "max_output_tokens")

    def test_no_limiter_means_no_plugin_effect(self) -> None:
        llm = _LoopingLlm()
        runner = _runner(llm)

        async def _go() -> None:
            session = await runner.session_service.create_session(app_name="t", user_id="u")
            message = types.Content(role="user", parts=[types.Part(text="go")])
            count = 0
            async for _ in runner.run_async(user_id="u", session_id=session.id, new_message=message):
                count += 1
                if llm.calls >= 4:
                    break
        asyncio.run(_go())
        self.assertGreaterEqual(llm.calls, 4)


class TestRunTurnReportsLimit(unittest.IsolatedAsyncioTestCase):
    """``_run_turn`` clamps the payload's limits, hides the stand-in text, and
    ends with usage then ``limit_reached``."""

    async def test_limit_event_after_usage(self) -> None:
        from src import handler

        llm = _LoopingLlm(output_tokens=7)
        runner = _runner(llm)
        session = await runner.session_service.create_session(app_name="t", user_id="u")
        config = _parse_config({"system_prompt": "x", "model_id": "m", "run_limits": {"max_iterations": 3}})
        with patch("src.handler._get_runner", new=AsyncMock(return_value=runner)), \
             patch("src.handler._get_or_create_session", new=AsyncMock(return_value=session)), \
             patch("src.handler._resolve_model_for_invocation", return_value=None), \
             patch("src.handler._config", config), \
             patch("src.handler._agent", None):
            message = types.Content(role="user", parts=[types.Part(text="go")])
            events = [e async for e in handler._run_turn(
                session.id, "u", message, run_limits_request={"max_iterations": 50},
            )]
        # The payload asked for 50; the config's ceiling of 3 wins.
        self.assertEqual(llm.calls, 3)
        self.assertFalse(any(isinstance(e, str) and "Run stopped" in e for e in events))
        dicts = [e for e in events if isinstance(e, dict) and ("usage" in e or "limit_reached" in e)]
        self.assertEqual([next(iter(d)) for d in dicts], ["usage", "limit_reached"])
        self.assertEqual(dicts[0]["usage"]["outputTokens"], 21)
        self.assertEqual(dicts[1]["limit_reached"], {"limit": "max_iterations", "stop_reason": "max_iterations_exceeded"})
        self.assertIsNone(current_limiter.get())


if __name__ == "__main__":
    unittest.main()
