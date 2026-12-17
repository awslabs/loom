"""Tests for the Code Interpreter integration (src/integrations/code_interpreter.py)."""

import ast
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from src.config import (
    AgentConfig,
    CodeInterpreterConfig,
    IntegrationsConfig,
    MemoryConfig,
)
from src.agent import build_agent
from src.integrations import code_interpreter as ci_module
from src.integrations.code_interpreter import (
    SESSION_RESET_NOTE,
    AgentCoreCodeInterpreterTools,
    build_code_interpreter_tools,
)

ADK_CODE_INTERPRETER = Path(__file__).resolve().parents[2] / "adk_agent" / "src" / "integrations" / "code_interpreter.py"
TOOL_NAMES = [
    "code_interpreter_execute_code", "code_interpreter_execute_command", "code_interpreter_write_files",
    "code_interpreter_read_files", "code_interpreter_list_files", "code_interpreter_remove_files",
]


def _stream(result: dict[str, Any]) -> dict[str, Any]:
    """An invoke_code_interpreter response whose event stream carries `result`."""
    return {"stream": iter([{"result": result}])}


def _not_active() -> ClientError:
    """What AgentCore returns for a call to a timed-out session."""
    return ClientError(
        {"Error": {"Code": "ValidationException", "Message": "Code interpreter session s1 is not active"}},
        "InvokeCodeInterpreter",
    )


class _CacheIsolation(unittest.TestCase):
    def setUp(self) -> None:
        ci_module._session_cache.clear()

    def tearDown(self) -> None:
        ci_module._session_cache.clear()

    def _tools(self, **kwargs: Any) -> dict[str, Any]:
        tools = AgentCoreCodeInterpreterTools(region="us-east-1", **kwargs)
        return {t.tool_name: t for t in tools.build_tools()}


class TestCodeInterpreterIntegration(unittest.TestCase):
    """Code Interpreter tool registration in build_agent."""

    def _make_config(self, ci_enabled: bool = False, ci_region: str = "", ci_identifier: str = "") -> AgentConfig:
        return AgentConfig(
            system_prompt="Test prompt",
            model_id="us.anthropic.claude-sonnet-4-20250514",
            integrations=IntegrationsConfig(
                memory=MemoryConfig(enabled=False),
                code_interpreter=CodeInterpreterConfig(
                    enabled=ci_enabled,
                    region=ci_region,
                    identifier=ci_identifier,
                ),
            ),
        )

    @patch("src.agent.Agent")
    @patch("src.agent.BedrockModel")
    def test_enabled_registers_the_six_tools(self, _model: MagicMock, mock_agent_cls: MagicMock) -> None:
        _agent, _hook, ci = build_agent(self._make_config(ci_enabled=True, ci_region="us-west-2"))
        names = [t.tool_name for t in mock_agent_cls.call_args.kwargs["tools"]]
        self.assertEqual(names, TOOL_NAMES)
        self.assertIsInstance(ci, AgentCoreCodeInterpreterTools)
        self.assertEqual(ci.region, "us-west-2")

    @patch("src.agent.Agent")
    @patch("src.agent.BedrockModel")
    def test_custom_identifier_is_used(self, _model: MagicMock, _agent: MagicMock) -> None:
        _a, _h, ci = build_agent(self._make_config(ci_enabled=True, ci_identifier="my-custom-ci"))
        self.assertEqual(ci.identifier, "my-custom-ci")

    @patch("src.agent.Agent")
    @patch("src.agent.BedrockModel")
    def test_defaults_to_the_system_interpreter(self, _model: MagicMock, _agent: MagicMock) -> None:
        _a, _h, ci = build_agent(self._make_config(ci_enabled=True))
        self.assertEqual(ci.identifier, "aws.codeinterpreter.v1")

    @patch("src.agent.Agent")
    @patch("src.agent.BedrockModel")
    def test_disabled_registers_nothing(self, _model: MagicMock, mock_agent_cls: MagicMock) -> None:
        _a, _h, ci = build_agent(self._make_config(ci_enabled=False))
        self.assertIsNone(ci)
        self.assertEqual(mock_agent_cls.call_args.kwargs["tools"], [])

    def test_strands_agents_tools_is_not_imported(self) -> None:
        """The package is deprecated (0.9.0); nothing in src/ may import it."""
        src = Path(__file__).resolve().parents[1] / "src"
        for path in src.rglob("*.py"):
            modules = []
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    modules += [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules.append(node.module)
            with self.subTest(path=path.name):
                self.assertFalse([m for m in modules if m.split(".")[0] == "strands_tools"])


class TestToolParityWithAdk(unittest.TestCase):
    """Both agents expose the same tools, so approval policies and prompts read
    the same in either framework. The ADK module is read with ast because
    google-adk isn't installed in this agent's venv."""

    def _adk_tools(self) -> dict[str, list[str]]:
        tree = ast.parse(ADK_CODE_INTERPRETER.read_text())
        found: dict[str, list[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("code_interpreter_"):
                found[node.name] = [a.arg for a in node.args.args if a.arg != "tool_context"]
        return found

    def test_same_names_and_parameters(self) -> None:
        strands = {
            t.tool_name: list(t.tool_spec["inputSchema"]["json"]["properties"])
            for t in AgentCoreCodeInterpreterTools(region="us-east-1").build_tools()
        }
        self.assertEqual(strands, self._adk_tools())

    def test_same_required_parameters(self) -> None:
        required = {
            t.tool_name: t.tool_spec["inputSchema"]["json"].get("required", [])
            for t in AgentCoreCodeInterpreterTools(region="us-east-1").build_tools()
        }
        self.assertEqual(required["code_interpreter_execute_code"], ["code"])
        for name in TOOL_NAMES[1:]:
            with self.subTest(name=name):
                self.assertEqual(len(required[name]), 1)


class TestSessionLifecycle(_CacheIsolation):
    """One session per container, started once and reused."""

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_first_call_starts_a_session(self, mock_client_cls: MagicMock) -> None:
        client = MagicMock(session_id="s1")
        client.invoke.return_value = _stream({"content": [], "isError": False})
        mock_client_cls.return_value = client

        self._tools(identifier="ci-1")["code_interpreter_list_files"](path="/")

        mock_client_cls.assert_called_once_with(region="us-east-1")
        client.start.assert_called_once_with(identifier="ci-1", name=ci_module._PROCESS_SESSION_NAME)

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_later_calls_and_rebuilt_tools_reuse_the_session(self, mock_client_cls: MagicMock) -> None:
        client = MagicMock(session_id="s1")
        client.invoke.side_effect = lambda *_a, **_k: _stream({"content": []})
        mock_client_cls.return_value = client

        self._tools()["code_interpreter_list_files"](path="/")
        self._tools()["code_interpreter_list_files"](path="/data")

        client.start.assert_called_once()
        self.assertEqual(client.invoke.call_count, 2)

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_prewarm_starts_the_session(self, mock_client_cls: MagicMock) -> None:
        client = MagicMock(session_id="s1")
        mock_client_cls.return_value = client
        AgentCoreCodeInterpreterTools(region="us-east-1").prewarm()
        client.start.assert_called_once()

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_prewarm_swallows_errors(self, mock_client_cls: MagicMock) -> None:
        mock_client_cls.return_value.start.side_effect = RuntimeError("boom")
        AgentCoreCodeInterpreterTools(region="us-east-1").prewarm()  # must not raise
        self.assertEqual(ci_module._session_cache, {})

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_prewarm_and_a_first_call_start_only_one_session(self, mock_client_cls: MagicMock) -> None:
        """The pre-warm thread and the first tool call can overlap; the session
        lock keeps them from creating two sessions."""
        client = MagicMock(session_id="s1")
        client.start.side_effect = lambda **_k: time.sleep(0.2)
        client.invoke.return_value = _stream({"content": []})
        mock_client_cls.return_value = client

        tools = AgentCoreCodeInterpreterTools(region="us-east-1")
        warm = threading.Thread(target=tools.prewarm)
        warm.start()
        time.sleep(0.05)
        tools.build_tools()[4](path="/")
        warm.join()

        self.assertEqual(mock_client_cls.call_count, 1)
        client.start.assert_called_once()


class TestToolCalls(_CacheIsolation):
    """Each tool makes the AgentCore call AgentCoreCodeInterpreter made."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch("src.integrations.code_interpreter._CodeInterpreterClient")
        self.client = MagicMock(session_id="s1")
        self.client.invoke.side_effect = lambda *_a, **_k: _stream({"content": [{"type": "text", "text": "ok"}]})
        patcher.start().return_value = self.client
        self.addCleanup(patcher.stop)
        self.tools = self._tools()

    def test_operations(self) -> None:
        cases = [
            ("code_interpreter_execute_code", {"code": "print(1)"},
             ("executeCode", {"code": "print(1)", "language": "python", "clearContext": False})),
            ("code_interpreter_execute_code", {"code": "1", "language": "javascript", "clear_context": True},
             ("executeCode", {"code": "1", "language": "javascript", "clearContext": True})),
            ("code_interpreter_execute_command", {"command": "ls"}, ("executeCommand", {"command": "ls"})),
            ("code_interpreter_write_files", {"files": [{"path": "a.txt", "content": "hi"}]},
             ("writeFiles", {"content": [{"path": "a.txt", "text": "hi"}]})),
            ("code_interpreter_read_files", {"paths": ["a.txt"]}, ("readFiles", {"paths": ["a.txt"]})),
            ("code_interpreter_list_files", {"path": "/"}, ("listFiles", {"directoryPath": "/"})),
            ("code_interpreter_remove_files", {"paths": ["a.txt"]}, ("removeFiles", {"paths": ["a.txt"]})),
        ]
        for name, kwargs, expected in cases:
            with self.subTest(name=name, kwargs=kwargs):
                self.client.invoke.reset_mock()
                self.tools[name](**kwargs)
                self.client.invoke.assert_called_once_with(*expected)

    def test_result_is_a_strands_tool_result(self) -> None:
        result = self.tools["code_interpreter_execute_code"](code="print(1)")
        self.assertEqual(result, {"status": "success", "content": [{"text": '[{"type": "text", "text": "ok"}]'}]})

    def test_is_error_becomes_an_error_status(self) -> None:
        self.client.invoke.side_effect = lambda *_a, **_k: _stream(
            {"content": [{"type": "text", "text": "NameError: x"}], "isError": True}
        )
        result = self.tools["code_interpreter_execute_code"](code="print(x)")
        self.assertEqual(result["status"], "error")
        self.assertIn("NameError", result["content"][0]["text"])

    def test_a_response_without_a_result_is_an_error(self) -> None:
        self.client.invoke.side_effect = lambda *_a, **_k: {"stream": iter([{"other": {}}])}
        result = self.tools["code_interpreter_list_files"](path="/")
        self.assertEqual(result["status"], "error")


class TestExpiredSessionRecovery(_CacheIsolation):
    """A timed-out session reports TERMINATED and every call to it fails with
    "session ... is not active" (observed against AgentCore). The tools start
    a new session and retry once instead of failing until the container restarts."""

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_ended_session_is_replaced_and_the_call_retried(self, mock_client_cls: MagicMock) -> None:
        dead, fresh = MagicMock(session_id="s1"), MagicMock(session_id="s2")
        dead.invoke.side_effect = _not_active()
        dead.get_session.return_value = {"status": "TERMINATED"}
        fresh.invoke.return_value = _stream({"content": [{"type": "text", "text": "42"}]})
        mock_client_cls.side_effect = [dead, fresh]

        result = self._tools()["code_interpreter_execute_code"](code="print(42)")

        fresh.start.assert_called_once()
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["content"][0], {"text": SESSION_RESET_NOTE})
        self.assertIn("42", result["content"][1]["text"])
        self.assertIs(next(iter(ci_module._session_cache.values())), fresh)

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_a_session_that_cannot_be_checked_is_treated_as_ended(self, mock_client_cls: MagicMock) -> None:
        dead, fresh = MagicMock(session_id="s1"), MagicMock(session_id="s2")
        dead.invoke.side_effect = _not_active()
        dead.get_session.side_effect = RuntimeError("not found")
        fresh.invoke.return_value = _stream({"content": []})
        mock_client_cls.side_effect = [dead, fresh]

        result = self._tools()["code_interpreter_list_files"](path="/")
        self.assertEqual(result["content"][0], {"text": SESSION_RESET_NOTE})

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_an_error_from_a_live_session_is_not_retried(self, mock_client_cls: MagicMock) -> None:
        live = MagicMock(session_id="s1")
        live.invoke.side_effect = RuntimeError("bad request")
        live.get_session.return_value = {"status": "READY"}
        mock_client_cls.return_value = live

        # Raised to Strands, which reports it to the model as an error result.
        with self.assertRaises(RuntimeError):
            self._tools()["code_interpreter_execute_code"](code="x")
        self.assertEqual(live.invoke.call_count, 1)
        live.start.assert_called_once()

    @patch("src.integrations.code_interpreter._CodeInterpreterClient")
    def test_the_retry_happens_only_once(self, mock_client_cls: MagicMock) -> None:
        first, second = MagicMock(session_id="s1"), MagicMock(session_id="s2")
        for c in (first, second):
            c.invoke.side_effect = _not_active()
            c.get_session.return_value = {"status": "TERMINATED"}
        mock_client_cls.side_effect = [first, second]

        with self.assertRaises(ClientError):
            AgentCoreCodeInterpreterTools(region="us-east-1")._call("listFiles", {"path": "/"})
        self.assertEqual(mock_client_cls.call_count, 2)


class TestBuildCodeInterpreterTools(unittest.TestCase):
    def test_returns_six_tools_and_the_tools_object(self) -> None:
        tools, ci = build_code_interpreter_tools(CodeInterpreterConfig(enabled=True, region="eu-west-1"))
        self.assertEqual([t.tool_name for t in tools], TOOL_NAMES)
        self.assertEqual((ci.region, ci.identifier), ("eu-west-1", "aws.codeinterpreter.v1"))


class TestCodeInterpreterConfig(unittest.TestCase):
    """Tests for CodeInterpreterConfig parsing."""

    def test_default_config(self) -> None:
        config = CodeInterpreterConfig()
        self.assertFalse(config.enabled)
        self.assertEqual(config.region, "")
        self.assertEqual(config.identifier, "")

    def test_config_with_values(self) -> None:
        config = CodeInterpreterConfig(enabled=True, region="us-west-2", identifier="custom-ci")
        self.assertTrue(config.enabled)
        self.assertEqual(config.region, "us-west-2")
        self.assertEqual(config.identifier, "custom-ci")


class TestCodeInterpreterConfigParsing(unittest.TestCase):
    """Tests for parsing code_interpreter from JSON config."""

    def test_parse_with_code_interpreter(self) -> None:
        from src.config import _parse_config
        import os
        from unittest.mock import patch as mock_patch

        data = {
            "system_prompt": "Test",
            "model_id": "test-model",
            "integrations": {
                "code_interpreter": {
                    "enabled": True,
                    "region": "us-west-2",
                    "identifier": "my-ci",
                }
            },
        }
        with mock_patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_SYSTEM_PROMPT", None)
            config = _parse_config(data)

        self.assertTrue(config.integrations.code_interpreter.enabled)
        self.assertEqual(config.integrations.code_interpreter.region, "us-west-2")
        self.assertEqual(config.integrations.code_interpreter.identifier, "my-ci")

    def test_parse_without_code_interpreter(self) -> None:
        from src.config import _parse_config
        import os
        from unittest.mock import patch as mock_patch

        data = {
            "system_prompt": "Test",
            "model_id": "test-model",
            "integrations": {},
        }
        with mock_patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_SYSTEM_PROMPT", None)
            config = _parse_config(data)

        self.assertFalse(config.integrations.code_interpreter.enabled)


if __name__ == "__main__":
    unittest.main()
