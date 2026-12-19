"""Tests for the ADK AgentCore Browser integration (src/integrations/browser.py).

The session handling is the same code as the Strands agent's, which its own
tests cover in depth (``agents/strands_agent/tests/test_browser.py``) and a
check there keeps identical. These cover what is ADK-specific: the tool
wrappers, the result shape and image part, registration and the handler's
release.
"""

import base64
import json
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest.mock import MagicMock, patch

from google.genai import types

from src.agent import build_agent
from src.config import AgentConfig, BrowserConfig, IntegrationsConfig, MemoryConfig, _parse_config
from src.integrations.approval import _match_names
from src.integrations.browser import (
    AgentCoreBrowserTools,
    build_browser_tools,
    release_browser_sessions,
    to_adk_result,
)

TOOL_NAMES = ["browser_navigate", "browser_get_text", "browser_click", "browser_type", "browser_screenshot"]
PNG = b"\x89PNG\r\n\x1a\nfake"


class FakeSocket:
    def __init__(self) -> None:
        self._replies: list[str] = []
        self.closed = False

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        method, params = message["method"], message.get("params", {})
        if method == "Target.getTargets":
            result: Any = {"targetInfos": [{"type": "page", "targetId": "p1"}]}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "cdp-1"}
        elif method == "Runtime.evaluate":
            expr = params["expression"]
            if expr == "document.readyState":
                result = {"result": {"value": "complete"}}
            elif expr.startswith("JSON.stringify"):
                result = {"result": {"value": json.dumps({"url": "https://example.com/", "title": "Example"})}}
            else:
                result = {"result": {"value": "Example Domain"}}
        elif method == "Page.captureScreenshot":
            result = {"data": base64.b64encode(PNG).decode()}
        else:
            result = {}
        self._replies.append(json.dumps({"id": message["id"], "result": result}))

    def recv(self, timeout: Optional[float] = None) -> str:
        return self._replies.pop(0)

    def close(self) -> None:
        self.closed = True


class _BrowserCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clients: list[MagicMock] = []

    def tearDown(self) -> None:
        release_browser_sessions()

    def _client(self, region: str) -> MagicMock:
        client = MagicMock()
        client.session_id = f"bs-{len(self.clients) + 1}"
        client.generate_ws_headers.return_value = ("wss://browser.example/automation", {})
        client.get_session.return_value = {"status": "READY"}
        self.clients.append(client)
        return client

    def _tools(self) -> dict[str, Any]:
        browser = AgentCoreBrowserTools(
            region="us-east-1", client_factory=self._client, connector=lambda url, **kw: FakeSocket()
        )
        self.browser = browser
        return {t.name: t.func for t in browser.build_tools()}


class TestTools(_BrowserCase):
    def test_tool_names(self) -> None:
        self.assertEqual(list(self._tools()), TOOL_NAMES)

    def test_navigate_and_text(self) -> None:
        tools = self._tools()
        ctx = MagicMock()
        result = tools["browser_navigate"]("https://example.com", ctx)
        self.assertEqual(result["status"], "success")
        self.assertIn("Title: Example", result["text"])
        self.assertIn("Example Domain", tools["browser_get_text"](ctx)["text"])

    def test_rejects_non_http(self) -> None:
        result = self._tools()["browser_navigate"]("file:///etc/passwd", MagicMock())
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.clients, [])

    def test_screenshot_is_an_image_part(self) -> None:
        result = self._tools()["browser_screenshot"](MagicMock())
        self.assertEqual(result["status"], "success")
        part = result["screenshot"]
        self.assertIsInstance(part, types.Part)
        self.assertEqual(part.inline_data.mime_type, "image/png")
        self.assertEqual(part.inline_data.data, PNG)

    def test_release_stops_the_session(self) -> None:
        self._tools()["browser_navigate"]("https://example.com", MagicMock())
        self.assertEqual(release_browser_sessions(), 1)
        self.clients[0].stop.assert_called_once()


class TestAdkResult(unittest.TestCase):
    def test_text_blocks_are_joined(self) -> None:
        out = to_adk_result({"status": "error", "content": [{"text": "a"}, {"text": "b"}]})
        self.assertEqual(out, {"status": "error", "text": "a\n\nb"})


class TestRegistration(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        release_browser_sessions()

    def _config(self, enabled: bool) -> AgentConfig:
        return AgentConfig(
            system_prompt="Test prompt",
            model_id="us.anthropic.claude-sonnet-4-20250514",
            integrations=IntegrationsConfig(
                memory=MemoryConfig(enabled=False),
                browser=BrowserConfig(enabled=enabled, identifier="loom_br_x-1"),
            ),
        )

    @patch("src.agent.build_browser_tools")
    async def test_enabled_adds_the_tools(self, mock_build: MagicMock) -> None:
        tool = MagicMock()
        mock_build.return_value = ([tool], MagicMock(identifier="loom_br_x-1"))
        await build_agent(self._config(True))
        mock_build.assert_called_once()

    @patch("src.agent.build_browser_tools")
    async def test_disabled_adds_nothing(self, mock_build: MagicMock) -> None:
        await build_agent(self._config(False))
        mock_build.assert_not_called()

    def test_build_uses_config(self) -> None:
        tools, browser = build_browser_tools(BrowserConfig(enabled=True, identifier="b-1", session_timeout_seconds=60))
        self.assertEqual([t.name for t in tools], TOOL_NAMES)
        self.assertEqual((browser.identifier, browser.session_timeout_seconds), ("b-1", 60))

    def test_config_parsing(self) -> None:
        config = _parse_config({
            "system_prompt": "p", "model_id": "m",
            "integrations": {"browser": {"enabled": True, "identifier": "b-2", "session_timeout_seconds": 300}},
        })
        self.assertTrue(config.integrations.browser.enabled)
        self.assertEqual(config.integrations.browser.session_timeout_seconds, 300)

    def test_approval_policies_match_the_browser_group(self) -> None:
        self.assertEqual(_match_names("browser_type"), ["browser_type", "browser"])


class TestHandlerRelease(unittest.TestCase):
    """The turn's finally stops the session unless an approval is pending."""

    def test_finally_releases_unless_confirmations(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "src" / "handler.py").read_text()
        block = source[source.index("async def _run_turn("):source.index("def _build_confirmation_response_content")]
        self.assertIn("if not confirmations:\n            await asyncio.to_thread(release_browser_sessions)", block)


if __name__ == "__main__":
    unittest.main()
