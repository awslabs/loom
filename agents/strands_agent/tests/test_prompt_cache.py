"""Opt-in Bedrock prompt caching (issue #94)."""

import unittest
from unittest.mock import MagicMock, patch

from strands.models import CacheConfig

from src.agent import _build_model
from src.config import AgentConfig, PromptCacheConfig, _parse_config, _parse_prompt_cache

CLAUDE = "us.anthropic.claude-sonnet-4-6"


class TestParsePromptCache(unittest.TestCase):
    def test_absent_or_disabled_means_off(self) -> None:
        for block in (None, {}, {"enabled": False, "ttl": "1h"}):
            with self.subTest(block=block):
                self.assertIsNone(_parse_prompt_cache(block))

    def test_enabled_with_default_and_explicit_ttl(self) -> None:
        self.assertEqual(_parse_prompt_cache({"enabled": True}), PromptCacheConfig(ttl="5m"))
        self.assertEqual(_parse_prompt_cache({"enabled": True, "ttl": "1h"}), PromptCacheConfig(ttl="1h"))

    def test_malformed_block_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            _parse_prompt_cache({"enabled": True, "ttl": "30m"})
        with self.assertRaises(ValueError):
            _parse_prompt_cache(["enabled"])

    def test_parsed_into_agent_config(self) -> None:
        config = _parse_config({"system_prompt": "x", "model_id": CLAUDE,
                                "prompt_cache": {"enabled": True, "ttl": "1h"}})
        self.assertEqual(config.prompt_cache, PromptCacheConfig(ttl="1h"))


class TestBedrockModelCaching(unittest.TestCase):
    @patch("src.agent.BedrockModel")
    def test_cache_config_passed_when_enabled(self, bedrock: MagicMock) -> None:
        _build_model(AgentConfig(system_prompt="x", model_id=CLAUDE, prompt_cache=PromptCacheConfig(ttl="1h")))
        cache_config = bedrock.call_args.kwargs["cache_config"]
        self.assertEqual(cache_config, CacheConfig(strategy="auto", ttl="1h", system_prompt_ttl=True, tools_ttl=True))

    @patch("src.agent.BedrockModel")
    def test_no_cache_config_by_default(self, bedrock: MagicMock) -> None:
        _build_model(AgentConfig(system_prompt="x", model_id=CLAUDE))
        self.assertNotIn("cache_config", bedrock.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
