"""Tests for the AgentCore Browser integration (src/integrations/browser.py)."""

import ast
import base64
import json
import unittest
from pathlib import Path
from typing import Any, Callable, Optional
from unittest.mock import MagicMock, patch

from src.agent import build_agent
from src.config import AgentConfig, BrowserConfig, IntegrationsConfig, MemoryConfig, _parse_config
from src.integrations import browser as browser_module
from src.integrations.approval import _match_names
from src.integrations.browser import (
    MAX_TEXT_CHARS,
    NEW_SESSION_NOTE,
    SESSION_RESET_NOTE,
    AgentCoreBrowserTools,
    build_browser_tools,
    click_expression,
    release_browser_sessions,
    text_expression,
    truncate_text,
    validate_url,
)

ADK_BROWSER = Path(__file__).resolve().parents[2] / "adk_agent" / "src" / "integrations" / "browser.py"
TOOL_NAMES = ["browser_navigate", "browser_get_text", "browser_click", "browser_type", "browser_screenshot"]
PNG = b"\x89PNG\r\n\x1a\nfake"


class FakeSocket:
    """A CDP WebSocket that answers commands from a handler function."""

    def __init__(self, handler: Callable[[str, dict[str, Any]], Any]) -> None:
        self.handler = handler
        self.sent: list[dict[str, Any]] = []
        self._replies: list[str] = []
        self.closed = False

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        reply = self.handler(message["method"], message.get("params", {}))
        if isinstance(reply, Exception):
            raise reply
        # An unrelated event first, which the client must skip.
        self._replies.append(json.dumps({"method": "Page.frameNavigated", "params": {}}))
        self._replies.append(json.dumps({"id": message["id"], "result": reply}))

    def recv(self, timeout: Optional[float] = None) -> str:
        return self._replies.pop(0)

    def close(self) -> None:
        self.closed = True

    def methods(self) -> list[str]:
        return [m["method"] for m in self.sent]


def page_handler(text: str = "Example Domain", url: str = "https://example.com/") -> Callable[..., Any]:
    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "service_worker", "targetId": "sw"}, {"type": "page", "targetId": "p1"}]}
        if method == "Target.attachToTarget":
            return {"sessionId": "cdp-1"}
        if method == "Runtime.evaluate":
            expr = params["expression"]
            if expr == "document.readyState":
                return {"result": {"value": "complete"}}
            if expr.startswith("JSON.stringify"):
                return {"result": {"value": json.dumps({"url": url, "title": "Example"})}}
            if "innerText" in expr:
                return {"result": {"value": None if "#missing" in expr else text}}
            if "#missing" in expr:
                return {"result": {"value": "not_found"}}
            return {"result": {"value": "ok"}}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(PNG).decode()}
        return {}
    return handler


class _BrowserCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clients: list[MagicMock] = []
        self.sockets: list[FakeSocket] = []
        self.handler = page_handler()

    def tearDown(self) -> None:
        release_browser_sessions()

    def _client(self, region: str) -> MagicMock:
        client = MagicMock()
        client.session_id = f"bs-{len(self.clients) + 1}"
        client.generate_ws_headers.return_value = ("wss://browser.example/automation", {"Authorization": "sig"})
        client.get_session.return_value = {"status": "READY"}
        self.clients.append(client)
        return client

    def _connect(self, url: str, **kwargs: Any) -> FakeSocket:
        self.connect_kwargs = kwargs
        socket = FakeSocket(self.handler)
        self.sockets.append(socket)
        return socket

    def _browser(self, **kwargs: Any) -> AgentCoreBrowserTools:
        return AgentCoreBrowserTools(
            region="us-east-1", client_factory=self._client, connector=self._connect, **kwargs
        )


class TestHelpers(unittest.TestCase):
    def test_only_http_urls_with_a_host(self) -> None:
        self.assertEqual(validate_url("  https://example.com/a "), "https://example.com/a")
        self.assertEqual(validate_url("HTTP://example.com"), "HTTP://example.com")
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "chrome://settings", "data:text/html,x",
                    "about:blank", "https://", "example.com", ""):
            with self.subTest(url=bad), self.assertRaises(browser_module.BrowserToolError):
                validate_url(bad)

    def test_text_is_capped(self) -> None:
        self.assertEqual(truncate_text("short"), "short")
        long = "x" * (MAX_TEXT_CHARS + 10)
        out = truncate_text(long)
        self.assertTrue(out.startswith("x" * MAX_TEXT_CHARS))
        self.assertIn(f"showing {MAX_TEXT_CHARS} of {MAX_TEXT_CHARS + 10}", out)

    def test_selectors_are_encoded_as_data(self) -> None:
        nasty = "a'); fetch('https://evil.example'); ('"
        expr = click_expression(nasty)
        self.assertIn(json.dumps(nasty), expr)
        self.assertNotIn("('a');", expr)
        self.assertIn("document.body", text_expression(""))
        self.assertIn(json.dumps("#main"), text_expression("#main"))


class TestSessionLifecycle(_BrowserCase):
    def test_no_session_until_first_call(self) -> None:
        self._browser()
        self.assertEqual(self.clients, [])

    def test_session_started_with_timeout_viewport_and_identifier(self) -> None:
        browser = self._browser(identifier="loom_br_demo-abc", session_timeout_seconds=600)
        browser.navigate("https://example.com")
        kwargs = self.clients[0].start.call_args.kwargs
        self.assertEqual(kwargs["identifier"], "loom_br_demo-abc")
        self.assertEqual(kwargs["session_timeout_seconds"], 600)
        self.assertEqual(kwargs["viewport"], {"width": 1280, "height": 800})
        self.assertEqual(self.connect_kwargs["additional_headers"], {"Authorization": "sig"})
        self.assertGreater(self.connect_kwargs["max_size"], 1024 * 1024)

    def test_defaults(self) -> None:
        browser = self._browser()
        self.assertEqual(browser.identifier, "aws.browser.v1")
        self.assertEqual(browser.session_timeout_seconds, 900)

    def test_attaches_to_the_page_target(self) -> None:
        self._browser().navigate("https://example.com")
        attach = next(m for m in self.sockets[0].sent if m["method"] == "Target.attachToTarget")
        self.assertEqual(attach["params"], {"targetId": "p1", "flatten": True})
        navigate = next(m for m in self.sockets[0].sent if m["method"] == "Page.navigate")
        self.assertEqual(navigate["sessionId"], "cdp-1")

    def test_creates_a_page_when_there_is_none(self) -> None:
        base = page_handler()

        def handler(method: str, params: dict[str, Any]) -> Any:
            if method == "Target.getTargets":
                return {"targetInfos": []}
            if method == "Target.createTarget":
                return {"targetId": "new"}
            return base(method, params)

        self.handler = handler
        self._browser().navigate("https://example.com")
        self.assertIn("Target.createTarget", self.sockets[0].methods())

    def test_one_session_reused_within_an_invocation(self) -> None:
        browser = self._browser()
        browser.navigate("https://example.com")
        browser.get_text()
        browser.screenshot()
        self.assertEqual(len(self.clients), 1)

    def test_release_stops_every_session(self) -> None:
        first, second = self._browser(), self._browser()
        first.navigate("https://example.com")
        second.navigate("https://example.org")
        self.assertEqual(release_browser_sessions(), 2)
        for client in self.clients:
            client.stop.assert_called_once()
        self.assertTrue(all(s.closed for s in self.sockets))
        self.assertEqual(release_browser_sessions(), 0)

    def test_release_keeps_the_session_while_an_approval_is_pending(self) -> None:
        self._browser().navigate("https://example.com")
        self.assertEqual(release_browser_sessions(MagicMock(stop_reason="interrupt")), 0)
        self.clients[0].stop.assert_not_called()
        self.assertEqual(release_browser_sessions(MagicMock(stop_reason="end_turn")), 1)

    def test_next_call_after_release_starts_a_new_session(self) -> None:
        browser = self._browser()
        browser.navigate("https://example.com")
        release_browser_sessions()
        result = browser.get_text()
        self.assertEqual(result["status"], "success")
        self.assertEqual(len(self.clients), 2)
        self.assertEqual(result["content"][0]["text"], NEW_SESSION_NOTE)

    def test_first_session_has_no_note(self) -> None:
        result = self._browser().navigate("https://example.com")
        self.assertTrue(result["content"][0]["text"].startswith("URL:"))

    def test_stop_failure_is_not_raised(self) -> None:
        browser = self._browser()
        browser.navigate("https://example.com")
        self.clients[0].stop.side_effect = RuntimeError("boom")
        self.assertFalse(browser.close())

    def test_failed_connect_stops_the_session(self) -> None:
        def handler(method: str, params: dict[str, Any]) -> Any:
            return ConnectionError("refused") if method == "Target.getTargets" else {}

        self.handler = handler
        result = self._browser().navigate("https://example.com")
        self.assertEqual(result["status"], "error")
        self.clients[0].stop.assert_called_once()


class TestRecovery(_BrowserCase):
    def test_dropped_session_is_replaced_once_with_a_note(self) -> None:
        browser = self._browser()
        browser.navigate("https://example.com")
        self.sockets[0].handler = lambda m, p: ConnectionError("closed")
        self.clients[0].get_session.return_value = {"status": "TERMINATED"}
        result = browser.get_text()
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["content"][0]["text"], SESSION_RESET_NOTE)
        self.assertEqual(len(self.clients), 2)
        self.clients[0].stop.assert_called_once()

    def test_timeout_on_a_live_session_keeps_the_page(self) -> None:
        browser = self._browser()
        browser.navigate("https://example.com")
        self.sockets[0].handler = lambda m, p: TimeoutError("slow")
        result = browser.get_text()
        self.assertEqual(result["status"], "error")
        self.assertIn("didn't respond in time", result["content"][0]["text"])
        self.assertEqual(len(self.clients), 1)

    def test_page_errors_are_reported_not_retried(self) -> None:
        browser = self._browser()
        result = browser.click("#missing")
        self.assertEqual(result["status"], "error")
        self.assertIn("No element matches", result["content"][0]["text"])
        self.assertEqual(len(self.clients), 1)

    def test_script_exception_is_reported(self) -> None:
        def handler(method: str, params: dict[str, Any]) -> Any:
            if method == "Runtime.evaluate" and "querySelector" in params["expression"]:
                return {"result": {}, "exceptionDetails": {"exception": {"description": "SyntaxError: bad selector\n at x"}}}
            return page_handler()(method, params)

        self.handler = handler
        result = self._browser().click("[[[")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["content"][0]["text"], "SyntaxError: bad selector")


class TestOperations(_BrowserCase):
    def test_navigate_returns_url_and_title(self) -> None:
        result = self._browser().navigate("https://example.com")
        self.assertEqual(result["status"], "success")
        self.assertIn("URL: https://example.com/", result["content"][0]["text"])
        self.assertIn("Title: Example", result["content"][0]["text"])

    def test_navigate_rejects_non_http_without_starting_a_session(self) -> None:
        result = self._browser().navigate("file:///etc/passwd")
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.clients, [])

    def test_navigate_reports_a_network_error(self) -> None:
        base = page_handler()
        self.handler = lambda m, p: {"errorText": "net::ERR_NAME_NOT_RESOLVED"} if m == "Page.navigate" else base(m, p)
        result = self._browser().navigate("https://nope.invalid")
        self.assertEqual(result["status"], "error")
        self.assertIn("ERR_NAME_NOT_RESOLVED", result["content"][0]["text"])

    def test_get_text_is_capped(self) -> None:
        self.handler = page_handler(text="y" * (MAX_TEXT_CHARS * 2))
        text = self._browser().get_text()["content"][0]["text"]
        self.assertIn("[Truncated", text)
        self.assertLess(len(text), MAX_TEXT_CHARS + 500)

    def test_get_text_of_a_missing_element(self) -> None:
        result = self._browser().get_text("#missing")
        self.assertEqual(result["status"], "error")

    def test_type_inserts_text_and_can_submit(self) -> None:
        browser = self._browser()
        result = browser.type_text("input[name=q]", "loom", submit=True)
        self.assertEqual(result["status"], "success")
        insert = next(m for m in self.sockets[0].sent if m["method"] == "Input.insertText")
        self.assertEqual(insert["params"], {"text": "loom"})
        keys = [m["params"]["type"] for m in self.sockets[0].sent if m["method"] == "Input.dispatchKeyEvent"]
        self.assertEqual(keys, ["keyDown", "keyUp"])

    def test_type_without_submit_presses_nothing(self) -> None:
        self._browser().type_text("input", "x")
        self.assertNotIn("Input.dispatchKeyEvent", self.sockets[0].methods())

    def test_screenshot_is_an_image_block(self) -> None:
        result = self._browser().screenshot()
        self.assertEqual(result["status"], "success")
        image = result["content"][-1]["image"]
        self.assertEqual(image["format"], "png")
        self.assertEqual(image["source"]["bytes"], PNG)


class TestRegistration(unittest.TestCase):
    def tearDown(self) -> None:
        release_browser_sessions()

    def _config(self, enabled: bool) -> AgentConfig:
        return AgentConfig(
            system_prompt="Test prompt",
            model_id="us.anthropic.claude-sonnet-4-20250514",
            integrations=IntegrationsConfig(
                memory=MemoryConfig(enabled=False),
                browser=BrowserConfig(enabled=enabled, identifier="loom_br_x-1", session_timeout_seconds=300),
            ),
        )

    @patch("src.agent.Agent")
    @patch("src.agent.BedrockModel")
    def test_enabled_registers_the_five_tools(self, _model: MagicMock, mock_agent_cls: MagicMock) -> None:
        build_agent(self._config(True))
        names = [t.tool_name for t in mock_agent_cls.call_args.kwargs["tools"]]
        self.assertEqual(names, TOOL_NAMES)

    @patch("src.agent.Agent")
    @patch("src.agent.BedrockModel")
    def test_disabled_registers_nothing(self, _model: MagicMock, mock_agent_cls: MagicMock) -> None:
        build_agent(self._config(False))
        self.assertEqual(mock_agent_cls.call_args.kwargs["tools"], [])

    def test_build_uses_config(self) -> None:
        tools, browser = build_browser_tools(BrowserConfig(enabled=True, region="us-west-2", identifier="b-1",
                                                           session_timeout_seconds=120))
        self.assertEqual([t.tool_name for t in tools], TOOL_NAMES)
        self.assertEqual((browser.region, browser.identifier, browser.session_timeout_seconds), ("us-west-2", "b-1", 120))

    def test_config_parsing(self) -> None:
        data = {"system_prompt": "p", "model_id": "m",
                "integrations": {"browser": {"enabled": True, "identifier": "b-2", "session_timeout_seconds": "9"}}}
        config = _parse_config(data)
        self.assertTrue(config.integrations.browser.enabled)
        self.assertEqual(config.integrations.browser.identifier, "b-2")
        self.assertEqual(config.integrations.browser.session_timeout_seconds, 0)  # not an int: ignored

    def test_approval_policies_match_the_browser_group(self) -> None:
        self.assertEqual(_match_names("browser_click"), ["browser_click", "browser"])
        self.assertEqual(_match_names("browserless"), ["browserless"])


class TestToolParityWithAdk(unittest.TestCase):
    """Both agents expose the same browser tools. The ADK module is read with
    ast because google-adk isn't installed in this agent's venv."""

    def _adk_tools(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for node in ast.walk(ast.parse(ADK_BROWSER.read_text())):
            if isinstance(node, ast.FunctionDef) and node.name in TOOL_NAMES:
                found[node.name] = [a.arg for a in node.args.args if a.arg not in ("self", "tool_context")]
        return found

    def test_same_names_and_parameters(self) -> None:
        strands = {
            t.tool_name: list(t.tool_spec["inputSchema"]["json"]["properties"])
            for t in AgentCoreBrowserTools(region="us-east-1").build_tools()
        }
        self.assertEqual(strands, self._adk_tools())

    def test_session_code_is_the_same(self) -> None:
        """The session and CDP code is shared verbatim, so a fix lands in both."""

        def core(path: Path) -> str:
            text = path.read_text()
            body = text[text.index("logger = logging.getLogger(__name__)"):text.index("    # --- tools ---")]
            return "\n".join(line for line in body.splitlines() if "tools that drive an AgentCore Browser" not in line)

        strands_module = Path(browser_module.__file__)
        self.assertEqual(core(strands_module), core(ADK_BROWSER))


if __name__ == "__main__":
    unittest.main()
