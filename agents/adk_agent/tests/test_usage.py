"""Each invocation leg reports its measured token usage (issue #94)."""

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import types

from src.handler import _run_turn
from src.integrations.usage import LegUsage


def _usage(prompt: int, output: int, cached: int = 0, created: int | None = None) -> types.GenerateContentResponseUsageMetadata:
    """Usage the way ADK's LiteLlm builds it (cache_creation set as an extra attribute)."""
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt, candidates_token_count=output,
        total_token_count=prompt + output, cached_content_token_count=cached or None,
    )
    if created is not None:
        object.__setattr__(usage, "cache_creation_input_tokens", created)
    return usage


def _event(text: str, partial: bool, usage: Any = None) -> MagicMock:
    event = MagicMock()
    event.error_message = None
    event.content = types.Content(role="model", parts=[types.Part(text=text)])
    event.partial = partial
    event.usage_metadata = usage
    return event


class TestLegUsage(unittest.TestCase):
    def test_cache_tokens_taken_out_of_prompt_tokens(self) -> None:
        leg = LegUsage()
        leg.observe(SimpleNamespace(partial=False, usage_metadata=_usage(1520, 10, cached=1000, created=500)))
        self.assertEqual(leg.event(), {"usage": {
            "inputTokens": 20, "outputTokens": 10, "cacheReadInputTokens": 1000,
            "cacheWriteInputTokens": 500, "modelCalls": 1}})

    def test_sums_calls_and_skips_partials(self) -> None:
        leg = LegUsage()
        leg.observe(SimpleNamespace(partial=True, usage_metadata=_usage(999, 999)))
        leg.observe(SimpleNamespace(partial=False, usage_metadata=_usage(100, 5)))
        leg.observe(SimpleNamespace(partial=False, usage_metadata=None))
        leg.observe(SimpleNamespace(partial=False, usage_metadata=_usage(300, 7, cached=100)))
        self.assertEqual(leg.event()["usage"], {
            "inputTokens": 300, "outputTokens": 12, "cacheReadInputTokens": 100,
            "cacheWriteInputTokens": 0, "modelCalls": 2})

    def test_no_calls_no_event(self) -> None:
        self.assertIsNone(LegUsage().event())


class TestRunTurnReportsUsage(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, runner_events: list[Any]) -> list[Any]:
        runner = MagicMock()

        async def run_async(**kwargs: Any):
            for event in runner_events:
                if isinstance(event, Exception):
                    raise event
                yield event

        runner.run_async = run_async
        with patch("src.handler._get_runner", new=AsyncMock(return_value=runner)), \
                patch("src.handler._get_or_create_session", new=AsyncMock(return_value=MagicMock(id="sess-1"))), \
                patch("src.handler._resolve_model_for_invocation", return_value=None):
            return [e async for e in _run_turn("sess-1", "loom-agent", None)]

    async def test_turn_ends_with_usage(self) -> None:
        events = await self._collect([
            _event("Hello", partial=True),
            _event("Hello", partial=False, usage=_usage(250, 3)),
        ])
        self.assertEqual(events[0], "Hello")
        self.assertEqual(events[-1], {"usage": {
            "inputTokens": 250, "outputTokens": 3, "cacheReadInputTokens": 0,
            "cacheWriteInputTokens": 0, "modelCalls": 1}})

    async def test_failed_turn_still_reports_usage(self) -> None:
        events = await self._collect([
            _event("Hello", partial=False, usage=_usage(250, 3)),
            RuntimeError("boom"),
        ])
        self.assertIn("\n\nError: RuntimeError: boom", events)
        self.assertEqual(events[-1]["usage"]["inputTokens"], 250)

    async def test_usage_comes_before_a_confirmation_interrupt(self) -> None:
        confirm = MagicMock()
        confirm.error_message = None
        confirm.partial = False
        confirm.usage_metadata = _usage(400, 20)
        fc = types.FunctionCall(name="adk_request_confirmation", id="fc-c", args={
            "originalFunctionCall": {"name": "danger", "args": {}}, "toolConfirmation": {"hint": "ok?"}})
        confirm.content = types.Content(role="model", parts=[types.Part(function_call=fc)])
        events = await self._collect([confirm])
        self.assertEqual([next(iter(e)) for e in events], ["usage", "interrupt"])


if __name__ == "__main__":
    unittest.main()
