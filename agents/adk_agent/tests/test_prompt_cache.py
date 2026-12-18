"""Opt-in Bedrock prompt caching (issue #94)."""

import unittest
from unittest.mock import MagicMock, patch

from src.agent import build_model
from src.config import AgentConfig, PromptCacheConfig, _parse_config, _parse_prompt_cache

CLAUDE = "us.anthropic.claude-sonnet-4-6"


class TestParsePromptCache(unittest.TestCase):
    def test_absent_or_disabled_means_off(self) -> None:
        for block in (None, {}, {"enabled": False}):
            with self.subTest(block=block):
                self.assertIsNone(_parse_prompt_cache(block))

    def test_enabled(self) -> None:
        self.assertEqual(_parse_prompt_cache({"enabled": True, "ttl": "1h"}), PromptCacheConfig(ttl="1h"))
        config = _parse_config({"system_prompt": "x", "model_id": CLAUDE, "prompt_cache": {"enabled": True}})
        self.assertEqual(config.prompt_cache, PromptCacheConfig(ttl="5m"))

    def test_bad_ttl_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            _parse_prompt_cache({"enabled": True, "ttl": "forever"})


class TestLiteLlmCaching(unittest.TestCase):
    @patch("src.agent.LiteLlm")
    def test_injection_points_for_claude(self, lite_llm: MagicMock) -> None:
        build_model(AgentConfig(system_prompt="x", model_id=CLAUDE, prompt_cache=PromptCacheConfig(ttl="1h")))
        control = {"type": "ephemeral", "ttl": "1h"}
        self.assertEqual(lite_llm.call_args.kwargs["cache_control_injection_points"], [
            {"location": "message", "role": "system", "control": control},
            {"location": "message", "index": -1, "control": control},
        ])

    @patch("src.agent.LiteLlm")
    def test_non_claude_model_runs_uncached(self, lite_llm: MagicMock) -> None:
        build_model(AgentConfig(system_prompt="x", model_id="us.amazon.nova-pro-v1:0",
                                prompt_cache=PromptCacheConfig()))
        self.assertNotIn("cache_control_injection_points", lite_llm.call_args.kwargs)

    @patch("src.agent.LiteLlm")
    def test_off_by_default(self, lite_llm: MagicMock) -> None:
        build_model(AgentConfig(system_prompt="x", model_id=CLAUDE))
        self.assertNotIn("cache_control_injection_points", lite_llm.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
