"""Opt-in Bedrock prompt caching for custom agents (issue #94)."""
import json
import unittest

from fastapi import HTTPException
from pydantic import ValidationError

from app.models.agent import Agent
from app.models.config_entry import ConfigEntry
from app.routers.agents import (
    AgentCreateRequest,
    _prompt_cache_block_or_422,
    prompt_cache_block_from_config_json,
)


def _request(**prompt_cache: object) -> AgentCreateRequest:
    return AgentCreateRequest(source="deploy", name="a", model_id="m", prompt_cache=prompt_cache or None)


class TestPromptCacheBlock(unittest.TestCase):
    def test_off_unless_enabled(self) -> None:
        self.assertIsNone(_prompt_cache_block_or_422(_request(), "deploy", "bedrock"))
        self.assertIsNone(_prompt_cache_block_or_422(_request(enabled=False, ttl="1h"), "deploy", "bedrock"))

    def test_enabled_block(self) -> None:
        self.assertEqual(_prompt_cache_block_or_422(_request(enabled=True), "deploy", "bedrock"),
                         {"enabled": True, "ttl": "5m"})
        self.assertEqual(_prompt_cache_block_or_422(_request(enabled=True, ttl="1h"), "deploy", None),
                         {"enabled": True, "ttl": "1h"})

    def test_refused_where_nothing_would_be_cached(self) -> None:
        for source, provider in (("harness", "bedrock"), ("deploy", "litellm"), ("deploy", "openai")):
            with self.subTest(source=source, provider=provider):
                with self.assertRaises(HTTPException) as ctx:
                    _prompt_cache_block_or_422(_request(enabled=True), source, provider)
                self.assertEqual(ctx.exception.status_code, 422)

    def test_disabled_is_fine_anywhere(self) -> None:
        self.assertIsNone(_prompt_cache_block_or_422(_request(enabled=False), "harness", "litellm"))

    def test_ttl_is_validated(self) -> None:
        with self.assertRaises(ValidationError):
            _request(enabled=True, ttl="30m")


class TestManagedAgentsCacheAutomatically(unittest.TestCase):
    def test_refusal_says_caching_is_automatic(self) -> None:
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            _prompt_cache_block_or_422(_request(enabled=True), "harness", "bedrock")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("automatically", ctx.exception.detail)


class TestPromptCacheFromConfig(unittest.TestCase):
    def test_reads_enabled_block(self) -> None:
        config = json.dumps({"model_id": "m", "prompt_cache": {"enabled": True, "ttl": "1h"}})
        self.assertEqual(prompt_cache_block_from_config_json(config), {"enabled": True, "ttl": "1h"})

    def test_off_or_missing(self) -> None:
        for value in (None, "", "not json", json.dumps({"model_id": "m"}),
                      json.dumps({"prompt_cache": None}), json.dumps({"prompt_cache": {"enabled": False}}),
                      json.dumps(["x"])):
            with self.subTest(value=value):
                self.assertIsNone(prompt_cache_block_from_config_json(value))


class TestDefaultModelId(unittest.TestCase):
    def test_reads_agent_config_json(self) -> None:
        agent = Agent(config_entries=[ConfigEntry(key="AGENT_CONFIG_JSON", value=json.dumps({"model_id": "m1"}))])
        self.assertEqual(agent.get_default_model_id(), "m1")

    def test_missing_or_bad(self) -> None:
        self.assertIsNone(Agent(config_entries=[]).get_default_model_id())
        self.assertIsNone(Agent(config_entries=[ConfigEntry(key="AGENT_CONFIG_JSON", value="{")]).get_default_model_id())
        self.assertIsNone(Agent(config_entries=[ConfigEntry(key="AGENT_CONFIG_JSON", value="[]")]).get_default_model_id())


if __name__ == "__main__":
    unittest.main()
