"""Per-run limits and managed-agent allowed tools (issue #97)."""
import asyncio
import json
import os
import unittest
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models.agent import Agent
from app.models.config_entry import ConfigEntry
from app.routers import invocations
from app.routers.invocations import (
    InvokeRequest,
    _harness_run_kwargs,
    _resolve_run_settings,
    invoke_agent_stream,
    invoke_harness_agent_stream,
)
from app.services import harness, token_usage
from app.services.run_limits import (
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_TIMEOUT_SECONDS,
    RunLimits,
    ceilings_from_config,
    default_ceilings,
    narrow,
    narrow_allowed_tools,
    resolve_ceilings,
    sanitize_limit_reached,
    validate_allowed_tools,
    validate_owner_limits,
    with_required_tools,
)

MODEL = "us.anthropic.claude-sonnet-4-6-v1"
ROLE = "arn:aws:iam::123456789012:role/test-role"
CONFIRMATION_TOOL_SPEC = {"name": "user_confirmation", "type": "inline_function"}


def _parse_sse(raw: list[str]) -> list[dict[str, Any]]:
    events = []
    for block in raw:
        lines = dict(line.split(": ", 1) for line in block.strip().splitlines() if ": " in line)
        if "event" in lines and "data" in lines:
            events.append({"event": lines["event"], **json.loads(lines["data"])})
    return events


# ---------------------------------------------------------------------------
# Service: ceilings and narrowing
# ---------------------------------------------------------------------------


class TestCeilings(unittest.TestCase):
    def test_defaults_match_the_harness(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            for name in ("LOOM_DEFAULT_MAX_ITERATIONS", "LOOM_DEFAULT_TIMEOUT_SECONDS", "LOOM_DEFAULT_MAX_OUTPUT_TOKENS"):
                os.environ.pop(name, None)
            self.assertEqual(default_ceilings(), RunLimits(DEFAULT_MAX_ITERATIONS, DEFAULT_TIMEOUT_SECONDS, None))

    def test_defaults_come_from_the_environment(self) -> None:
        env = {"LOOM_DEFAULT_MAX_ITERATIONS": "20", "LOOM_DEFAULT_TIMEOUT_SECONDS": "600",
               "LOOM_DEFAULT_MAX_OUTPUT_TOKENS": "50000"}
        with patch.dict(os.environ, env):
            self.assertEqual(default_ceilings(), RunLimits(20, 600, 50000))

    def test_bad_environment_values(self) -> None:
        with patch.dict(os.environ, {"LOOM_DEFAULT_MAX_ITERATIONS": "lots", "LOOM_DEFAULT_TIMEOUT_SECONDS": "0"}):
            ceilings = default_ceilings()
        self.assertEqual(ceilings.max_iterations, DEFAULT_MAX_ITERATIONS)
        # 0 turns the default limit off.
        self.assertIsNone(ceilings.timeout_seconds)

    def test_owner_values_win_over_defaults(self) -> None:
        resolved = resolve_ceilings(RunLimits(max_iterations=5, max_output_tokens=900))
        self.assertEqual(resolved.max_iterations, 5)
        self.assertEqual(resolved.max_output_tokens, 900)
        self.assertEqual(resolved.timeout_seconds, default_ceilings().timeout_seconds)

    def test_from_config(self) -> None:
        stored = ceilings_from_config({"run_limits": {"max_iterations": 9, "timeout_seconds": 30,
                                                      "max_output_tokens": None}})
        self.assertEqual(stored, RunLimits(9, 30, default_ceilings().max_output_tokens))
        # Harness agents deployed before #97 kept max_iterations in harness_config.
        legacy = ceilings_from_config({"harness_config": {"max_iterations": 12}})
        self.assertEqual(legacy.max_iterations, 12)
        self.assertEqual(ceilings_from_config({}), default_ceilings())

    def test_from_dict_ignores_bad_values(self) -> None:
        self.assertEqual(RunLimits.from_dict({"max_iterations": "5", "timeout_seconds": -1,
                                              "max_output_tokens": True}), RunLimits())
        self.assertEqual(RunLimits.from_dict(None), RunLimits())

    def test_owner_bounds(self) -> None:
        validate_owner_limits(RunLimits(10_000, 8 * 3600, 10_000_000))
        for limits in (RunLimits(max_iterations=10_001), RunLimits(timeout_seconds=8 * 3600 + 1),
                       RunLimits(max_output_tokens=10_000_001)):
            with self.assertRaises(ValueError):
                validate_owner_limits(limits)


class TestNarrow(unittest.TestCase):
    CEILINGS = RunLimits(max_iterations=20, timeout_seconds=600, max_output_tokens=None)

    def test_unset_request_uses_ceilings(self) -> None:
        self.assertEqual(narrow(RunLimits(), self.CEILINGS), (self.CEILINGS, []))

    def test_lower_values_apply(self) -> None:
        effective, clamped = narrow(RunLimits(5, 60, 1000), self.CEILINGS)
        self.assertEqual(effective, RunLimits(5, 60, 1000))
        self.assertEqual(clamped, [])

    def test_higher_values_are_clamped_and_reported(self) -> None:
        effective, clamped = narrow(RunLimits(50, 6000, None), self.CEILINGS)
        self.assertEqual(effective, self.CEILINGS)
        self.assertEqual(clamped, ["max_iterations", "timeout_seconds"])


class TestAllowedTools(unittest.TestCase):
    def test_validation(self) -> None:
        self.assertIsNone(validate_allowed_tools(None))
        self.assertEqual(validate_allowed_tools([" * ", "@builtin", "@docs", "@docs/search", "my_tool", "my_tool"]),
                         ["*", "@builtin", "@docs", "@docs/search", "my_tool"])
        for bad in ([], [""], ["a/b/c"], ["x" * 65], ["ok"] * 0 + [str(i) for i in range(65)], [3]):
            with self.assertRaises(ValueError, msg=bad):
                validate_allowed_tools(bad)

    def test_required_tools_are_added_once(self) -> None:
        self.assertEqual(with_required_tools(["@docs"], ["user_confirmation"]), ["@docs", "user_confirmation"])
        self.assertEqual(with_required_tools(["*"], ["user_confirmation"]), ["*"])
        self.assertIsNone(with_required_tools(None, ["user_confirmation"]))

    def test_narrowing(self) -> None:
        agent = ["@docs", "@builtin", "calc"]
        self.assertEqual(narrow_allowed_tools(["@docs/search", "calc"], agent, []), ["@docs/search", "calc"])
        self.assertEqual(narrow_allowed_tools(None, agent, []), agent)
        # Nothing configured means every tool, so any list narrows it.
        self.assertEqual(narrow_allowed_tools(["@other"], None, []), ["@other"])

    def test_narrowing_cannot_widen(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            narrow_allowed_tools(["*"], ["@docs"], [])
        self.assertIn("*", str(ctx.exception))
        with self.assertRaises(ValueError):
            narrow_allowed_tools(["@docs"], ["@docs/search"], [])

    def test_confirmation_cannot_be_dropped(self) -> None:
        self.assertEqual(narrow_allowed_tools(["calc"], ["*"], ["user_confirmation"]), ["calc", "user_confirmation"])


class TestLimitReachedEvent(unittest.TestCase):
    def test_sanitize(self) -> None:
        self.assertEqual(sanitize_limit_reached({"limit": "max_iterations", "stop_reason": "limit_turns", "x": 1}),
                         {"limit": "max_iterations", "stop_reason": "limit_turns"})
        self.assertEqual(sanitize_limit_reached({"limit": "timeout_seconds", "stop_reason": "r" * 200})["stop_reason"],
                         "r" * 64)
        self.assertIsNone(sanitize_limit_reached({"limit": "made_up"}))
        self.assertIsNone(sanitize_limit_reached("max_iterations"))


# ---------------------------------------------------------------------------
# Harness service: limits sent to AgentCore and stop reasons parsed back
# ---------------------------------------------------------------------------


class TestHarnessServiceLimits(unittest.TestCase):
    @patch("boto3.client")
    def test_create_sends_harness_level_limits(self, mock_boto3_client: MagicMock) -> None:
        client = MagicMock()
        client.create_harness.return_value = {"harnessId": "h-1", "status": "CREATING"}
        mock_boto3_client.return_value = client
        harness.create_harness(
            name="h", model_id=MODEL, execution_role_arn=ROLE, system_prompt="hi", region="us-east-1",
            max_iterations=10, timeout_seconds=120, max_output_tokens=5000, allowed_tools=["@builtin"],
        )
        kwargs = client.create_harness.call_args.kwargs
        self.assertEqual(kwargs["maxIterations"], 10)
        self.assertEqual(kwargs["timeoutSeconds"], 120)
        self.assertEqual(kwargs["maxTokens"], 5000)
        self.assertEqual(kwargs["allowedTools"], ["@builtin"])

    @patch("boto3.client")
    def test_invoke_sends_per_run_limits(self, mock_boto3_client: MagicMock) -> None:
        client = MagicMock()
        client.invoke_harness.return_value = {"stream": [{"messageStop": {"stopReason": "end_turn"}}]}
        mock_boto3_client.return_value = client
        list(harness.invoke_harness_stream(
            harness_arn="arn:harness", session_id="s", region="us-east-1", prompt="hi",
            **_harness_run_kwargs(RunLimits(3, 30, 400), ["@docs"]),
        ))
        kwargs = client.invoke_harness.call_args.kwargs
        self.assertEqual((kwargs["maxIterations"], kwargs["timeoutSeconds"], kwargs["maxTokens"]), (3, 30, 400))
        self.assertEqual(kwargs["allowedTools"], ["@docs"])

    def _stop_events(self, stop_reason: str) -> list[dict[str, Any]]:
        with patch("boto3.client") as mock_boto3_client:
            client = MagicMock()
            client.invoke_harness.return_value = {"stream": [
                {"contentBlockDelta": {"delta": {"text": "partial"}}},
                {"messageStop": {"stopReason": "tool_use"}},
                {"metadata": {"usage": {"inputTokens": 5, "outputTokens": 2}}},
                {"messageStop": {"stopReason": stop_reason}},
            ]}
            mock_boto3_client.return_value = client
            return list(harness.invoke_harness_stream(
                harness_arn="arn:harness", session_id="s", region="us-east-1", prompt="hi",
            ))

    def test_limit_stop_reasons_become_limit_events(self) -> None:
        for stop_reason, limit in (("max_iterations_exceeded", "max_iterations"),
                                   ("timeout_exceeded", "timeout_seconds"),
                                   ("max_output_tokens_exceeded", "max_output_tokens")):
            events = self._stop_events(stop_reason)
            limit_events = [e for e in events if e["type"] == "structured" and "limit_reached" in e["content"]]
            self.assertEqual(limit_events, [{"type": "structured", "content": {
                "limit_reached": {"limit": limit, "stop_reason": stop_reason}}}])
            # After the usage event, as the custom agents send it.
            types_in_order = [e["type"] for e in events]
            self.assertLess(types_in_order.index("metadata"), events.index(limit_events[0]))

    def test_end_turn_has_no_limit_event(self) -> None:
        events = self._stop_events("end_turn")
        self.assertFalse(any(e["type"] == "structured" and "limit_reached" in e["content"] for e in events))


# ---------------------------------------------------------------------------
# Deploy and redeploy
# ---------------------------------------------------------------------------


class _ApiTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                                   poolclass=StaticPool)
        Base.metadata.create_all(bind=cls.engine)
        cls.Session = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

    def setUp(self) -> None:
        self.session = self.Session()

        def override_get_db():
            yield self.session

        app.dependency_overrides[get_db] = override_get_db
        import app.routers.agents as agents_mod
        self._original_session_local = agents_mod.SessionLocal
        agents_mod.SessionLocal = self.Session
        self.client = TestClient(app)

    def tearDown(self) -> None:
        import app.routers.agents as agents_mod
        agents_mod.SessionLocal = self._original_session_local
        app.dependency_overrides.pop(get_db, None)
        self.session.rollback()
        self.session.close()
        Base.metadata.drop_all(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

    def _stored_config(self, name: str) -> dict[str, Any]:
        self.session.expire_all()
        agent = self.session.query(Agent).filter(Agent.name == name).first()
        entry = self.session.query(ConfigEntry).filter(
            ConfigEntry.agent_id == agent.id, ConfigEntry.key == "AGENT_CONFIG_JSON").first()
        return json.loads(entry.value)


HARNESS_CREATED = {
    "harnessId": "h-rl",
    "harnessArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/h-rl",
    "status": "CREATING",
    "environment": {"agentCoreRuntimeEnvironment": {}},
}


class TestHarnessDeployLimits(_ApiTestBase):
    def _deploy(self, **extra: Any):
        body = {"tags": {"loom:group": "demo"}, "source": "harness", "name": "limited_harness",
                "model_id": MODEL, "role_arn": ROLE, **extra}
        return self.client.post("/api/agents", json=body)

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_limits_and_tools_reach_the_harness_and_the_config(self, mock_create: MagicMock) -> None:
        response = self._deploy(
            run_limits={"max_iterations": 12, "timeout_seconds": 300, "max_output_tokens": 8000},
            allowed_tools=["@builtin", "@docs"],
        )
        self.assertEqual(response.status_code, 201, response.text)
        kwargs = mock_create.call_args.kwargs
        self.assertEqual((kwargs["max_iterations"], kwargs["timeout_seconds"], kwargs["max_output_tokens"]),
                         (12, 300, 8000))
        self.assertEqual(kwargs["allowed_tools"], ["@builtin", "@docs"])
        config = self._stored_config("limited_harness")
        self.assertEqual(config["run_limits"], {"max_iterations": 12, "timeout_seconds": 300,
                                                "max_output_tokens": 8000})
        self.assertEqual(config["allowed_tools"], ["@builtin", "@docs"])

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_defaults_fill_unset_limits(self, mock_create: MagicMock) -> None:
        self.assertEqual(self._deploy().status_code, 201)
        defaults = default_ceilings()
        kwargs = mock_create.call_args.kwargs
        self.assertEqual(kwargs["max_iterations"], defaults.max_iterations)
        self.assertEqual(kwargs["timeout_seconds"], defaults.timeout_seconds)
        self.assertIsNone(kwargs["allowed_tools"])
        config = self._stored_config("limited_harness")
        self.assertEqual(config["run_limits"], defaults.to_dict())
        self.assertIsNone(config["allowed_tools"])

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_legacy_max_iterations_field(self, mock_create: MagicMock) -> None:
        self.assertEqual(self._deploy(harness_max_iterations=7).status_code, 201)
        self.assertEqual(mock_create.call_args.kwargs["max_iterations"], 7)
        self.assertEqual(self._stored_config("limited_harness")["run_limits"]["max_iterations"], 7)

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_confirmation_tool_stays_allowed(self, mock_create: MagicMock) -> None:
        # The tool the form sends when human confirmation is on.
        confirmation = {"name": "user_confirmation", "type": "inline_function", "config": {"inlineFunction": {
            "description": "Ask first.", "inputSchema": {"type": "object", "properties": {}}}}}
        response = self._deploy(allowed_tools=["@docs"], harness_tools=[confirmation])
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(mock_create.call_args.kwargs["allowed_tools"], ["@docs", "user_confirmation"])
        self.assertEqual(self._stored_config("limited_harness")["allowed_tools"], ["@docs", "user_confirmation"])

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_bad_values_are_refused(self, mock_create: MagicMock) -> None:
        self.assertEqual(self._deploy(run_limits={"max_iterations": 0}).status_code, 422)
        self.assertEqual(self._deploy(run_limits={"timeout_seconds": 999_999}).status_code, 422)
        self.assertEqual(self._deploy(allowed_tools=[]).status_code, 422)
        self.assertEqual(self._deploy(allowed_tools=["a/b/c"]).status_code, 422)
        mock_create.assert_not_called()

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_agent_response_and_export_carry_them(self, mock_create: MagicMock) -> None:
        response = self._deploy(run_limits={"max_iterations": 4}, allowed_tools=["@builtin"])
        agent_id = response.json()["id"]
        detail = self.client.get(f"/api/agents/{agent_id}").json()
        self.assertEqual(detail["run_limits"]["max_iterations"], 4)
        self.assertEqual(detail["allowed_tools"], ["@builtin"])
        with patch("app.routers.agents.get_secret", return_value=""):
            exported = self.client.get(f"/api/agents/{agent_id}/export")
        self.assertEqual(exported.status_code, 200, exported.text)
        data = exported.json()
        data = data.get("agent", data)
        self.assertEqual(data["run_limits"]["max_iterations"], 4)
        self.assertEqual(data["allowed_tools"], ["@builtin"])
        self.assertEqual(data["max_iterations"], 4)


class TestCustomDeployLimits(_ApiTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.create_runtime = MagicMock(return_value={
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-rl",
            "agentRuntimeId": "rt-rl", "status": "ACTIVE",
        })
        for target, mock in (
            ("app.routers.agents.build_agent_artifact", MagicMock(return_value=("bucket", "artifacts/a.zip"))),
            ("app.routers.agents.bake_config_into_artifact", MagicMock()),
            ("app.routers.agents.create_runtime", self.create_runtime),
        ):
            patcher = patch(target, mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _deploy(self, **extra: Any):
        body = {"tags": {"loom:group": "demo"}, "source": "deploy", "role_arn": ROLE, "name": "limited_custom",
                "model_id": MODEL, "agent_description": "Be helpful.", **extra}
        return self.client.post("/api/agents", json=body)

    def test_limits_are_baked_into_the_runtime_config(self) -> None:
        response = self._deploy(run_limits={"max_iterations": 6, "max_output_tokens": 2000})
        self.assertEqual(response.status_code, 201, response.text)
        sent = json.loads(self.create_runtime.call_args.kwargs["env_vars"]["AGENT_CONFIG_JSON"])
        self.assertEqual(sent["run_limits"], {"max_iterations": 6, "timeout_seconds": default_ceilings().timeout_seconds,
                                              "max_output_tokens": 2000})
        self.assertEqual(self._stored_config("limited_custom")["run_limits"], sent["run_limits"])

    def test_allowed_tools_is_refused(self) -> None:
        response = self._deploy(allowed_tools=["*"])
        self.assertEqual(response.status_code, 422)
        self.assertIn("managed agents", response.text)
        self.create_runtime.assert_not_called()


# ---------------------------------------------------------------------------
# Invoke
# ---------------------------------------------------------------------------


def _agent(source: str, config: dict[str, Any]) -> MagicMock:
    entry = MagicMock(key="AGENT_CONFIG_JSON", value=json.dumps({"model_id": MODEL, **config}))
    return MagicMock(source=source, config_entries=[entry], arn="arn", region="us-east-1", runtime_id="rt",
                     harness_arn="arn:harness")


class TestResolveRunSettings(unittest.TestCase):
    def test_narrows_and_reports_clamped(self) -> None:
        agent = _agent("deploy", {"run_limits": {"max_iterations": 10, "timeout_seconds": 60}})
        effective, clamped, tools = _resolve_run_settings(agent, InvokeRequest(
            prompt="hi", max_iterations=50, timeout_seconds=30, max_output_tokens=500))
        self.assertEqual(effective, RunLimits(10, 30, 500))
        self.assertEqual(clamped, ["max_iterations"])
        self.assertIsNone(tools)

    def test_custom_agent_refuses_allowed_tools(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            _resolve_run_settings(_agent("deploy", {}), InvokeRequest(prompt="hi", allowed_tools=["*"]))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_harness_tools_narrow_and_keep_confirmation(self) -> None:
        agent = _agent("harness", {"allowed_tools": ["@docs", "user_confirmation"],
                                   "harness_config": {"deploy_tools": [CONFIRMATION_TOOL_SPEC]}})
        _, _, tools = _resolve_run_settings(agent, InvokeRequest(prompt="hi", allowed_tools=["@docs/search"]))
        self.assertEqual(tools, ["@docs/search", "user_confirmation"])
        with self.assertRaises(HTTPException) as ctx:
            _resolve_run_settings(agent, InvokeRequest(prompt="hi", allowed_tools=["@other"]))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_request_validation(self) -> None:
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            InvokeRequest(prompt="hi", max_iterations=0)
        with self.assertRaises(ValidationError):
            InvokeRequest(prompt="hi", allowed_tools=[str(i) for i in range(65)])


class _Invocation:
    invocation_id = "i1"
    cold_start_latency_ms = None
    agent_start_time = None
    client_duration_ms = None
    memory_estimated_cost = None
    memory_events_sent = None
    memory_retrievals = None
    stm_cost = None
    ltm_cost = None


LIMIT_CHUNK = {"type": "structured", "content": {"limit_reached": {
    "limit": "max_iterations", "stop_reason": "limit_turns"}}}


class TestCustomAgentInvoke(unittest.TestCase):
    def test_limits_sent_reported_and_relayed(self) -> None:
        sent: list[dict[str, Any]] = []

        def fake_invoke_agent(**kwargs: Any) -> Iterator[dict[str, Any]]:
            sent.append(kwargs)
            yield {"type": "text", "content": "partial answer"}
            yield LIMIT_CHUNK

        session = MagicMock(session_id="s1", qualifier="DEFAULT", user_id="u1")
        limits = RunLimits(4, 60, None)

        async def collect() -> list[str]:
            return [e async for e in invoke_agent_stream(
                _agent("deploy", {}), session, _Invocation(), MagicMock(), 0.0, "hi",
                run_limits=limits, run_limits_clamped=["max_iterations"])]

        with patch.object(invocations, "invoke_agent", side_effect=fake_invoke_agent), \
                patch.object(invocations, "get_log_events", return_value=[]), \
                patch.object(token_usage, "find_model_pricing", return_value=None), \
                patch.object(token_usage, "count_input_tokens", return_value=1), \
                patch.object(token_usage, "count_output_tokens", return_value=1):
            events = _parse_sse(asyncio.run(collect()))

        self.assertEqual(sent[0]["run_limits"], limits.to_dict())
        start = next(e for e in events if e["event"] == "session_start")
        self.assertEqual(start["run_limits"], limits.to_dict())
        self.assertEqual(start["run_limits_clamped"], ["max_iterations"])
        self.assertNotIn("allowed_tools", start)
        limit_events = [e for e in events if e["event"] == "limit_reached"]
        self.assertEqual(limit_events, [{"event": "limit_reached", "limit": "max_iterations",
                                         "stop_reason": "limit_turns"}])
        self.assertEqual("".join(e.get("text", "") for e in events if e["event"] == "chunk"), "partial answer")


class TestManagedAgentInvoke(unittest.TestCase):
    def _run(self, main: list[dict[str, Any]], resume: list[dict[str, Any]]
             ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        invoke_calls: list[dict[str, Any]] = []
        resume_calls: list[dict[str, Any]] = []

        def fake_invoke_harness_stream(**kwargs: Any) -> Iterator[dict[str, Any]]:
            invoke_calls.append(kwargs)
            yield from main

        def fake_resume(**kwargs: Any) -> Iterator[dict[str, Any]]:
            resume_calls.append(kwargs)
            return iter(resume)

        async def fake_wait(request_id: str, timeout: float) -> dict[str, Any]:
            return {"decision": "approved", "decided_by": "reviewer", "reason": None}

        session = MagicMock(session_id="s1", qualifier="DEFAULT", user_id="u1")

        async def collect() -> list[str]:
            return [e async for e in invoke_harness_agent_stream(
                _agent("harness", {}), session, _Invocation(), MagicMock(), 0.0, "hi",
                run_limits=RunLimits(5, 90, 3000), run_limits_clamped=[], allowed_tools=["@docs"])]

        with patch.object(invocations, "invoke_harness_stream", side_effect=fake_invoke_harness_stream), \
                patch("app.services.harness.resume_harness_stream", side_effect=fake_resume), \
                patch("app.routers.approvals.create_approval_request", return_value="req-1"), \
                patch("app.routers.approvals.wait_for_approval", side_effect=fake_wait), \
                patch.object(token_usage, "find_model_pricing", return_value=None), \
                patch.object(token_usage, "count_input_tokens", return_value=1), \
                patch.object(token_usage, "count_output_tokens", return_value=1):
            events = _parse_sse(asyncio.run(collect()))
        return events, invoke_calls, resume_calls

    def test_limits_and_tools_on_invoke_and_resume(self) -> None:
        stop = {"type": "tool_use_stop", "content": {"tool_use_id": "tu-1", "tool_name": "user_confirmation",
                                                     "tool_input": {"action_summary": "x"}}}
        limit = {"type": "structured", "content": {"limit_reached": {
            "limit": "max_output_tokens", "stop_reason": "max_output_tokens_exceeded"}}}
        events, invoke_calls, resume_calls = self._run([{"type": "text", "content": "asking"}, stop],
                                                       [{"type": "text", "content": "more"}, limit])
        expected = {"max_iterations": 5, "timeout_seconds": 90, "max_tokens": 3000, "allowed_tools": ["@docs"]}
        for calls in (invoke_calls, resume_calls):
            self.assertEqual(len(calls), 1)
            self.assertEqual({k: calls[0].get(k) for k in expected}, expected)
        start = next(e for e in events if e["event"] == "session_start")
        self.assertEqual(start["run_limits"], {"max_iterations": 5, "timeout_seconds": 90, "max_output_tokens": 3000})
        self.assertEqual(start["allowed_tools"], ["@docs"])
        self.assertEqual([e for e in events if e["event"] == "limit_reached"], [
            {"event": "limit_reached", "limit": "max_output_tokens", "stop_reason": "max_output_tokens_exceeded"}])

    def test_limit_on_the_first_leg(self) -> None:
        limit = {"type": "structured", "content": {"limit_reached": {
            "limit": "timeout_seconds", "stop_reason": "timeout_exceeded"}}}
        events, _, resume_calls = self._run([{"type": "text", "content": "slow"}, limit], [])
        self.assertEqual(resume_calls, [])
        self.assertEqual([e["limit"] for e in events if e["event"] == "limit_reached"], ["timeout_seconds"])



class TestDefaultsEndpoint(_ApiTestBase):
    def test_reports_run_limit_defaults(self) -> None:
        with patch.dict(os.environ, {"LOOM_DEFAULT_MAX_ITERATIONS": "30"}):
            data = self.client.get("/api/agents/defaults").json()
        self.assertEqual(data["run_limits"]["max_iterations"], 30)
        self.assertIn("timeout_seconds", data["run_limits"])



class TestRedeployKeepsLimits(_ApiTestBase):
    """A redeploy that omits run_limits / allowed_tools keeps the stored values (as in #147)."""

    def _managed_agent(self) -> int:
        with patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED):
            response = self.client.post("/api/agents", json={
                "tags": {"loom:group": "demo"}, "source": "harness", "name": "kept_harness",
                "model_id": MODEL, "role_arn": ROLE,
                "run_limits": {"max_iterations": 8, "timeout_seconds": 120}, "allowed_tools": ["@docs"],
            })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def _redeploy_harness(self, agent_id: int, **extra: Any) -> MagicMock:
        body = {"tags": {"loom:group": "demo"}, "source": "harness", "name": "kept_harness",
                "model_id": MODEL, "role_arn": ROLE, **extra}
        with patch("app.routers.agents.update_harness_api", return_value=HARNESS_CREATED) as update:
            response = self.client.put(f"/api/agents/{agent_id}/redeploy-harness", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return update

    def test_omitted_fields_keep_the_stored_values(self) -> None:
        agent_id = self._managed_agent()
        update = self._redeploy_harness(agent_id)
        kwargs = update.call_args.kwargs
        self.assertEqual((kwargs["max_iterations"], kwargs["timeout_seconds"]), (8, 120))
        self.assertEqual(kwargs["allowed_tools"], ["@docs"])
        config = self._stored_config("kept_harness")
        self.assertEqual(config["run_limits"]["max_iterations"], 8)
        self.assertEqual(config["allowed_tools"], ["@docs"])

    def test_explicit_null_resets(self) -> None:
        agent_id = self._managed_agent()
        update = self._redeploy_harness(agent_id, run_limits=None, allowed_tools=None)
        kwargs = update.call_args.kwargs
        self.assertEqual(kwargs["max_iterations"], default_ceilings().max_iterations)
        self.assertIsNone(kwargs["allowed_tools"])
        self.assertIsNone(self._stored_config("kept_harness")["allowed_tools"])

    def test_new_values_replace_the_stored_ones(self) -> None:
        agent_id = self._managed_agent()
        update = self._redeploy_harness(agent_id, run_limits={"max_iterations": 3}, allowed_tools=["@builtin"])
        self.assertEqual(update.call_args.kwargs["max_iterations"], 3)
        self.assertEqual(update.call_args.kwargs["allowed_tools"], ["@builtin"])
        self.assertEqual(self._stored_config("kept_harness")["run_limits"]["timeout_seconds"],
                         default_ceilings().timeout_seconds)

    def test_custom_redeploy_keeps_stored_limits(self) -> None:
        agent = Agent(arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-1", runtime_id="rt-1",
                      name="kept_custom", status="READY", region="us-east-1", account_id="123456789012",
                      source="deploy", execution_role_arn=ROLE)
        agent.set_tags({"loom:group": "demo"})
        self.session.add(agent)
        self.session.commit()
        stored = {"system_prompt": "hi", "model_id": MODEL,
                  "run_limits": {"max_iterations": 6, "timeout_seconds": 90, "max_output_tokens": 1500}}
        self.session.add(ConfigEntry(agent_id=agent.id, key="AGENT_CONFIG_JSON", value=json.dumps(stored),
                                     is_secret=False, source="env_var"))
        self.session.commit()
        update_runtime = MagicMock(return_value={"agentRuntimeId": "rt-1", "status": "UPDATING"})
        body = {"tags": {"loom:group": "demo"}, "source": "deploy", "role_arn": ROLE, "name": "kept_custom",
                "model_id": MODEL, "agent_description": "Be helpful."}
        with patch("app.routers.agents.build_agent_artifact", return_value=("bucket", "a.zip")), \
                patch("app.routers.agents.bake_config_into_artifact"), \
                patch("app.routers.agents.update_runtime", update_runtime):
            response = self.client.put(f"/api/agents/{agent.id}/redeploy-deploy", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        sent = json.loads(update_runtime.call_args.kwargs["env_vars"]["AGENT_CONFIG_JSON"])
        self.assertEqual(sent["run_limits"], stored["run_limits"])


if __name__ == "__main__":
    unittest.main()
