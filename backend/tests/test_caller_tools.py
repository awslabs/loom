"""Caller-defined inline functions and the tool-result resume (issue #97, step 4)."""
import asyncio
import json
import unittest
from datetime import datetime
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.dependencies.auth import UserInfo, derive_scopes, get_current_user
from app.main import app
from app.models.agent import Agent
from app.models.config_entry import ConfigEntry
from app.models.mcp import McpServer
from app.models.session import InvocationSession
from app.routers import invocations
from app.routers.invocations import InvokeRequest, invoke_harness_agent_stream
from app.services import harness, token_usage
from app.services.caller_tools import (
    MAX_CALLER_TOOLS,
    MAX_TOOL_RESULT_CHARS,
    MAX_TOOL_RESULTS,
    CallerToolError,
    build_caller_tools,
    caller_tools_enabled,
    load_pending,
    match_tool_results,
    inline_function_names,
    pending_state,
    public_calls,
    reserved_tool_names,
    reserved_tool_prefixes,
)

MODEL = "us.anthropic.claude-sonnet-4-6-v1"
ROLE = "arn:aws:iam::123456789012:role/test-role"
HARNESS_ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/h-ct"
WEATHER = {"name": "get_weather", "description": "Weather for one city.",
           "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}
CONFIRMATION = {"type": "inline_function", "name": "user_confirmation",
                "config": {"inlineFunction": {"description": "Ask first.", "inputSchema": {"type": "object"}}}}
MCP_TOOL = {"type": "remote_mcp", "name": "docs", "config": {"remoteMcp": {"url": "https://mcp.example.com"}}}
BROWSER_TOOL = {"type": "agentcore_browser", "name": "browser",
                "config": {"agentCoreBrowser": {"browserArn": "arn:browser"}}}


def _parse_sse(raw: list[str] | str) -> list[dict[str, Any]]:
    blocks = raw.split("\n\n") if isinstance(raw, str) else raw
    events = []
    for block in blocks:
        lines = dict(line.split(": ", 1) for line in block.strip().splitlines() if ": " in line)
        if "event" in lines and "data" in lines:
            events.append({"event": lines["event"], **json.loads(lines["data"])})
    return events


def _stop(*calls: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
    listed = [{"tool_use_id": i, "tool_name": n, "tool_input": inp} for i, n, inp in calls]
    return {"type": "tool_use_stop", "content": {"calls": listed, **listed[0]}}


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class TestBuildCallerTools(unittest.TestCase):
    def test_builds_inline_functions(self) -> None:
        built = build_caller_tools([WEATHER], set())
        self.assertEqual(built, [{"type": "inline_function", "name": "get_weather", "config": {"inlineFunction": {
            "description": "Weather for one city.", "inputSchema": WEATHER["input_schema"]}}}])

    def test_rejections(self) -> None:
        cases = {
            "bad name": [dict(WEATHER, name="get weather")],
            "reserved, any case": [dict(WEATHER, name="User_Confirmation")],
            "duplicate": [WEATHER, dict(WEATHER, name="GET_WEATHER")],
            "empty description": [dict(WEATHER, description="  ")],
            "long description": [dict(WEATHER, description="x" * 4097)],
            "schema not an object": [dict(WEATHER, input_schema={"type": "string"})],
            "schema too big": [dict(WEATHER, input_schema={"type": "object", "description": "x" * 17_000})],
            "too many": [dict(WEATHER, name=f"t{i}") for i in range(MAX_CALLER_TOOLS + 1)],
        }
        reserved = reserved_tool_names({})
        for label, tools in cases.items():
            with self.subTest(label), self.assertRaises(CallerToolError):
                build_caller_tools(tools, reserved)

    def test_total_size_cap(self) -> None:
        big = {"type": "object", "description": "x" * 15_000}
        with self.assertRaises(CallerToolError):
            build_caller_tools([dict(WEATHER, name=f"t{i}", input_schema=big) for i in range(5)], set())


class TestReservedAndOwnerNames(unittest.TestCase):
    CONFIG = {"harness_config": {
        "tools": [MCP_TOOL, CONFIRMATION],
        "deploy_tools": [MCP_TOOL, CONFIRMATION, BROWSER_TOOL,
                         {"type": "inline_function", "name": "lookup_order", "config": {}}],
    }}

    def test_reserved_covers_agent_tools_connectors_and_builtins(self) -> None:
        reserved = reserved_tool_names(self.CONFIG, ["Jira"])
        for name in ("docs", "browser", "lookup_order", "user_confirmation", "shell", "web_fetch", "jira"):
            self.assertIn(name, reserved)
        self.assertNotIn("get_weather", reserved)

    def test_server_tool_prefixes_are_reserved(self) -> None:
        prefixes = reserved_tool_prefixes(self.CONFIG, ["Jira"])
        self.assertEqual(prefixes, {"docs_", "browser_", "jira_"})
        reserved = reserved_tool_names(self.CONFIG, ["Jira"])
        # The harness names a server's tools <server>_<tool>.
        for name in ("docs_search", "Jira_create_issue"):
            with self.subTest(name), self.assertRaises(CallerToolError):
                build_caller_tools([dict(WEATHER, name=name)], reserved, prefixes)
        # Built-in and inline names don't reserve a prefix.
        built = build_caller_tools([dict(WEATHER, name="read_calendar"), dict(WEATHER, name="lookup_order_status")],
                                   reserved, prefixes)
        self.assertEqual([t["name"] for t in built], ["read_calendar", "lookup_order_status"])

    def test_inline_function_names_always_include_confirmation(self) -> None:
        self.assertEqual(inline_function_names(self.CONFIG), {"lookup_order", "user_confirmation"})
        self.assertEqual(inline_function_names({}), {"user_confirmation"})

    def test_opt_in_flag(self) -> None:
        self.assertTrue(caller_tools_enabled({"caller_tools": {"enabled": True}}))
        self.assertFalse(caller_tools_enabled({"caller_tools": {"enabled": "yes"}}))
        self.assertFalse(caller_tools_enabled({}))


class TestMatchToolResults(unittest.TestCase):
    def setUp(self) -> None:
        self.pending = load_pending(pending_state(
            "i1",
            [{"tool_use_id": "a", "tool_name": "get_weather", "tool_input": {"city": "Paris"}},
             {"tool_use_id": "b", "tool_name": "get_weather", "tool_input": {"city": "Tokyo"}}],
            [{"tool_use_id": "c", "tool_name": "user_confirmation", "tool_input": {}, "content": "{}", "status": "success"}],
            {},
        ))

    def test_full_answer_puts_resolved_first(self) -> None:
        results = match_tool_results(self.pending, [
            {"tool_use_id": "b", "content": "Rain", "status": "success"},
            {"tool_use_id": "a", "content": "down", "status": "error"},
        ])
        self.assertEqual([r["tool_use_id"] for r in results], ["c", "b", "a"])
        self.assertEqual(results[2], {"tool_use_id": "a", "tool_name": "get_weather", "tool_input": {"city": "Paris"},
                                      "content": "down", "status": "error"})

    def test_missing_extra_and_duplicate(self) -> None:
        for label, results in {
            "missing": [{"tool_use_id": "a", "content": "x"}],
            "unknown": [{"tool_use_id": "a", "content": "x"}, {"tool_use_id": "b", "content": "x"},
                        {"tool_use_id": "z", "content": "x"}],
            "answers an approval": [{"tool_use_id": "a", "content": "x"}, {"tool_use_id": "c", "content": "x"}],
            "duplicate": [{"tool_use_id": "a", "content": "x"}, {"tool_use_id": "a", "content": "y"}],
        }.items():
            with self.subTest(label), self.assertRaises(CallerToolError):
                match_tool_results(self.pending, results)

    def test_public_calls_and_bad_records(self) -> None:
        self.assertEqual(public_calls(self.pending)[0], {"tool_use_id": "a", "name": "get_weather", "input": {"city": "Paris"}})
        self.assertIsNone(load_pending(None))
        self.assertIsNone(load_pending("not json"))
        self.assertIsNone(load_pending(json.dumps({"calls": []})))


class TestInvokeRequest(unittest.TestCase):
    def test_prompt_or_results(self) -> None:
        from pydantic import ValidationError
        InvokeRequest(prompt="hi")
        InvokeRequest(session_id="s", tool_results=[{"tool_use_id": "a", "content": "x"}])
        for body in ({}, {"prompt": "hi", "tool_results": [{"tool_use_id": "a", "content": "x"}]},
                     {"tool_results": []}, {"tool_results": [{"tool_use_id": "a b", "content": "x"}]},
                     {"tool_results": [{"tool_use_id": "a", "content": "x", "status": "maybe"}]},
                     {"prompt": "hi", "tools": [dict(WEATHER, type="remote_mcp")]}):
            with self.subTest(body), self.assertRaises(ValidationError):
                InvokeRequest(**body)

    def test_result_count_and_total_size(self) -> None:
        from pydantic import ValidationError
        many = [{"tool_use_id": f"t{i}", "content": "x"} for i in range(MAX_TOOL_RESULTS)]
        InvokeRequest(session_id="s", tool_results=many)
        with self.assertRaises(ValidationError):
            InvokeRequest(session_id="s", tool_results=[*many, {"tool_use_id": "extra", "content": "x"}])
        big = [{"tool_use_id": f"t{i}", "content": "x" * MAX_TOOL_RESULT_CHARS} for i in range(11)]
        with self.assertRaises(ValidationError) as caught:
            InvokeRequest(session_id="s", tool_results=big)
        self.assertIn("total", str(caught.exception))


# ---------------------------------------------------------------------------
# Harness service: stream translation and resume
# ---------------------------------------------------------------------------

def _tool_start(name: str, tool_use_id: str) -> dict[str, Any]:
    return {"contentBlockStart": {"start": {"toolUse": {"name": name, "toolUseId": tool_use_id}}}}


def _tool_input(text: str) -> dict[str, Any]:
    return {"contentBlockDelta": {"delta": {"toolUse": {"input": text}}}}


class TestTranslateStream(unittest.TestCase):
    def test_parallel_calls_in_one_stop(self) -> None:
        events = list(harness._translate_stream(iter([
            {"messageStart": {"role": "assistant"}},
            {"contentBlockDelta": {"delta": {"text": "Checking both."}}},
            _tool_start("get_weather", "t1"), _tool_input('{"city": '), _tool_input('"Paris"}'), {"contentBlockStop": {}},
            _tool_start("get_weather", "t2"), _tool_input('{"city": "Tokyo"}'), {"contentBlockStop": {}},
            {"messageStop": {"stopReason": "tool_use"}},
            {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 5}}},
        ])))
        stop = events[-1]
        self.assertEqual(stop["type"], "tool_use_stop")
        self.assertEqual(stop["content"]["calls"], [
            {"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {"city": "Paris"}},
            {"tool_use_id": "t2", "tool_name": "get_weather", "tool_input": {"city": "Tokyo"}},
        ])
        # The single-call fields still name the first call.
        self.assertEqual((stop["content"]["tool_use_id"], stop["content"]["tool_name"]), ("t1", "get_weather"))
        self.assertIn({"type": "metadata", "content": {"input_tokens": 10, "output_tokens": 5,
                                                      "cache_read_input_tokens": 0, "cache_write_input_tokens": 0,
                                                      "total_tokens": 15, "model_calls": 1}}, events)

    def test_only_the_last_message_counts(self) -> None:
        events = list(harness._translate_stream(iter([
            {"messageStart": {}}, _tool_start("shell", "s1"), _tool_input('{"cmd": "ls"}'), {"contentBlockStop": {}},
            {"messageStop": {"stopReason": "tool_use"}},
            {"messageStart": {}}, _tool_start("get_weather", "t1"), _tool_input("{}"), {"contentBlockStop": {}},
            {"messageStop": {"stopReason": "tool_use"}},
        ])))
        self.assertEqual([c["tool_use_id"] for c in events[-1]["content"]["calls"]], ["t1"])

    def test_no_stop_without_calls_or_on_end_turn(self) -> None:
        for stream in ([{"messageStop": {"stopReason": "tool_use"}}],
                       [_tool_start("get_weather", "t1"), {"messageStop": {"stopReason": "end_turn"}}]):
            events = list(harness._translate_stream(iter(stream)))
            self.assertFalse(any(e["type"] == "tool_use_stop" for e in events))

    @patch("boto3.client")
    def test_resume_sends_every_result_in_one_message(self, mock_client: MagicMock) -> None:
        mock_client.return_value.invoke_harness.return_value = {"stream": iter([
            {"contentBlockDelta": {"delta": {"text": "Done."}}}, {"messageStop": {"stopReason": "end_turn"}}])}
        results = [
            {"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {"city": "Paris"}, "content": "Rain", "status": "success"},
            {"tool_use_id": "t2", "tool_name": "get_weather", "tool_input": {"city": "Tokyo"}, "content": "down", "status": "error"},
        ]
        tools = [{"type": "inline_function", "name": "get_weather", "config": {}}]
        events = list(harness.resume_harness_stream("arn:h", "s1", results, "us-east-1", tools=tools, max_iterations=4))
        params = mock_client.return_value.invoke_harness.call_args.kwargs
        assistant, user = params["messages"]
        self.assertEqual([b["toolUse"]["toolUseId"] for b in assistant["content"]], ["t1", "t2"])
        self.assertEqual(user["content"][1]["toolResult"],
                         {"toolUseId": "t2", "content": [{"text": "down"}], "status": "error"})
        self.assertEqual(params["tools"], tools)
        self.assertEqual(params["maxIterations"], 4)
        self.assertEqual(events[0], {"type": "text", "content": "Done."})
        self.assertNotIn("model", params)

    @patch("boto3.client")
    def test_resume_sends_the_model_override_and_guardrail(self, mock_client: MagicMock) -> None:
        mock_client.return_value.invoke_harness.return_value = {"stream": iter([])}
        results = [{"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {}, "content": "x"}]
        guardrail = {"guardrailConfig": {"guardrailIdentifier": "g1", "guardrailVersion": "1"}}
        list(harness.resume_harness_stream("arn:h", "s1", results, "us-east-1",
                                           model_id="m2", additional_params=guardrail))
        model = mock_client.return_value.invoke_harness.call_args.kwargs["model"]
        self.assertEqual(model["bedrockModelConfig"]["modelId"], "m2")
        self.assertEqual(model["bedrockModelConfig"]["additionalParams"], guardrail)


# ---------------------------------------------------------------------------
# Router: the managed-agent stream
# ---------------------------------------------------------------------------

class _Invocation:
    invocation_id = "i1"
    client_duration_ms = None


def _agent(config: dict[str, Any]) -> MagicMock:
    entry = MagicMock(key="AGENT_CONFIG_JSON", value=json.dumps({"model_id": MODEL, **config}))
    return MagicMock(source="harness", config_entries=[entry], arn="arn", region="us-east-1", id=1)


class TestHarnessStream(unittest.TestCase):
    def _run(self, config: dict[str, Any], main: list[dict[str, Any]], resumes: list[Any], **kwargs: Any):
        invoke_calls: list[dict[str, Any]] = []
        resume_calls: list[dict[str, Any]] = []
        session = MagicMock(session_id="s1", qualifier="DEFAULT", user_id="u1", pending_tool_calls=None)
        self._last_session = session

        def fake_invoke(**kw: Any) -> Iterator[dict[str, Any]]:
            invoke_calls.append(kw)
            yield from main

        def fake_resume(**kw: Any) -> Iterator[dict[str, Any]]:
            resume_calls.append(kw)
            step = resumes[len(resume_calls) - 1]
            if isinstance(step, BaseException):
                raise step
            return iter(step)

        async def fake_wait(request_id: str, timeout: float) -> dict[str, Any]:
            return {"decision": "approved", "decided_by": "reviewer", "reason": None}

        async def collect() -> list[str]:
            return [e async for e in invoke_harness_agent_stream(
                _agent(config), session, _Invocation(), MagicMock(), 0.0, "hi", **kwargs)]

        self.raised: BaseException | None = None
        with patch.object(invocations, "invoke_harness_stream", side_effect=fake_invoke), \
                patch("app.services.harness.resume_harness_stream", side_effect=fake_resume), \
                patch("app.routers.approvals.create_approval_request", return_value="req-1"), \
                patch("app.routers.approvals.wait_for_approval", side_effect=fake_wait), \
                patch.object(token_usage, "find_model_pricing", return_value=None), \
                patch.object(token_usage, "count_input_tokens", return_value=1), \
                patch.object(token_usage, "count_output_tokens", return_value=1):
            try:
                events = _parse_sse(asyncio.run(collect()))
            except BaseException as exc:  # noqa: BLE001 - the test inspects it
                self.raised, events = exc, []
        return events, session, invoke_calls, resume_calls

    def test_caller_call_ends_the_stream_and_is_kept(self) -> None:
        tools = build_caller_tools([WEATHER], set())
        config = {"harness_config": {"deploy_tools": [BROWSER_TOOL]}}
        events, session, invoke_calls, resume_calls = self._run(
            config,
            [{"type": "text", "content": "Checking."},
             _stop(("t1", "get_weather", {"city": "Paris"}), ("t2", "get_weather", {"city": "Tokyo"}))],
            [], caller_tools=tools, run_settings={"tools": [WEATHER], "max_iterations": 3},
        )
        self.assertEqual(resume_calls, [])
        # Caller tools go on top of the agent's server-built tools.
        self.assertEqual([t["name"] for t in invoke_calls[0]["tools"]], ["browser", "get_weather"])
        request = next(e for e in events if e["event"] == "tool_call_request")
        self.assertEqual(request["tool_calls"], [
            {"tool_use_id": "t1", "name": "get_weather", "input": {"city": "Paris"}},
            {"tool_use_id": "t2", "name": "get_weather", "input": {"city": "Tokyo"}},
        ])
        end = next(e for e in events if e["event"] == "session_end")
        self.assertEqual(end["stop_reason"], "tool_use")
        self.assertEqual(end["pending_tool_calls"], request["tool_calls"])
        stored = load_pending(session.pending_tool_calls)
        self.assertEqual(stored["settings"], {"tools": [WEATHER], "max_iterations": 3})
        self.assertEqual(stored["resolved"], [])

    def test_approval_in_the_same_stop_is_answered_and_kept(self) -> None:
        events, session, _, resume_calls = self._run(
            {"harness_config": {"deploy_tools": [CONFIRMATION]}},
            [_stop(("c1", "user_confirmation", {"action_summary": "pay"}), ("t1", "get_weather", {"city": "Rome"}))],
            [], caller_tools=build_caller_tools([WEATHER], set()),
        )
        self.assertEqual(resume_calls, [])
        self.assertEqual([e["event"] for e in events if e["event"].startswith("approval")],
                         ["approval_request", "approval_resolved"])
        stored = load_pending(session.pending_tool_calls)
        self.assertEqual([c["tool_use_id"] for c in stored["calls"]], ["t1"])
        self.assertEqual(stored["resolved"][0]["tool_use_id"], "c1")
        self.assertEqual(json.loads(stored["resolved"][0]["content"])["approved"], True)

    def test_owner_inline_function_keeps_the_approval_flow(self) -> None:
        # The chat UI can't answer a tool_call_request, so only the caller's
        # own tools go back to the caller.
        owner_tool = {"type": "inline_function", "name": "lookup_order", "config": {}}
        events, session, _, resume_calls = self._run(
            {"harness_config": {"deploy_tools": [owner_tool]}},
            [_stop(("o1", "lookup_order", {"id": 7}))], [[{"type": "text", "content": "done"}]],
        )
        self.assertEqual(next(e for e in events if e["event"] == "approval_request")["tool_name"], "lookup_order")
        self.assertFalse(any(e["event"] == "tool_call_request" for e in events))
        self.assertEqual(resume_calls[0]["results"][0]["tool_use_id"], "o1")
        self.assertIsNone(session.pending_tool_calls)

    def test_built_in_tool_in_a_stop_is_ignored(self) -> None:
        # A built-in tool's message also ends with stopReason tool_use; a
        # stream that ends there isn't waiting on anyone.
        events, session, _, resume_calls = self._run(
            {}, [{"type": "text", "content": "partial"}, _stop(("s1", "shell", {"cmd": "ls"}))], [],
            caller_tools=build_caller_tools([WEATHER], set()),
        )
        self.assertEqual(resume_calls, [])
        self.assertFalse(any(e["event"] in ("approval_request", "tool_call_request") for e in events))
        self.assertIsNone(session.pending_tool_calls)
        self.assertNotIn("stop_reason", next(e for e in events if e["event"] == "session_end"))

    def test_built_in_call_beside_a_caller_call_is_left_out(self) -> None:
        events, session, _, _ = self._run(
            {}, [_stop(("s1", "shell", {}), ("t1", "get_weather", {"city": "Lima"}))], [],
            caller_tools=build_caller_tools([WEATHER], set()),
        )
        self.assertEqual([c["tool_use_id"] for c in load_pending(session.pending_tool_calls)["calls"]], ["t1"])
        self.assertFalse(any(e["event"] == "approval_request" for e in events))

    def test_resume_starts_from_results_and_can_stop_again(self) -> None:
        tools = build_caller_tools([WEATHER], set())
        results = [{"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {}, "content": "Sunny", "status": "success"}]
        events, session, invoke_calls, resume_calls = self._run(
            {}, [], [[{"type": "text", "content": "Paris is sunny. "}, _stop(("t2", "get_weather", {"city": "Oslo"}))]],
            caller_tools=tools, resume_results=results, allowed_tools=["@docs", "get_weather"],
        )
        self.assertEqual(invoke_calls, [])
        self.assertEqual(resume_calls[0]["results"], results)
        self.assertEqual([t["name"] for t in resume_calls[0]["tools"]], ["get_weather"])
        self.assertEqual(resume_calls[0]["allowed_tools"], ["@docs", "get_weather"])
        self.assertEqual(load_pending(session.pending_tool_calls)["calls"][0]["tool_use_id"], "t2")
        self.assertIn("Paris is sunny. ", [e.get("text") for e in events if e["event"] == "chunk"])

    def test_failed_resume_puts_the_calls_back(self) -> None:
        raw = pending_state("i0", [{"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {}}], [], {})
        results = [{"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {}, "content": "x", "status": "success"}]
        events, session, _, _ = self._run(
            {}, [], [RuntimeError("service unavailable")],
            caller_tools=build_caller_tools([WEATHER], set()), resume_results=results, restore_pending=raw,
        )
        self.assertEqual(events[-1]["event"], "error")
        self.assertEqual(session.pending_tool_calls, raw)

    def test_disconnect_before_the_resume_lands_puts_the_calls_back(self) -> None:
        raw = pending_state("i0", [{"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {}}], [], {})
        results = [{"tool_use_id": "t1", "tool_name": "get_weather", "tool_input": {}, "content": "x", "status": "success"}]
        self._run({}, [], [asyncio.CancelledError()],
                  caller_tools=build_caller_tools([WEATHER], set()), resume_results=results, restore_pending=raw)
        self.assertIsInstance(self.raised, asyncio.CancelledError)
        self.assertEqual(self._last_session.pending_tool_calls, raw)

    def test_resume_legs_keep_the_model_override(self) -> None:
        tools = build_caller_tools([WEATHER], set())
        _, _, invoke_calls, resume_calls = self._run(
            {"harness_config": {"tools": [CONFIRMATION]}},
            [_stop(("a1", "user_confirmation", {"tool_name": "shell"}))],
            [[{"type": "text", "content": "done"}]],
            caller_tools=tools, runtime_model_id="m2",
        )
        self.assertEqual(invoke_calls[0]["model_id"], "m2")
        self.assertEqual(resume_calls[0]["model_id"], "m2")
        self.assertEqual(resume_calls[0]["provider"], invoke_calls[0]["provider"])


# ---------------------------------------------------------------------------
# API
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

    def _agent(self, source: str = "harness", enabled: bool = True, extra: dict[str, Any] | None = None) -> Agent:
        agent = Agent(
            arn=HARNESS_ARN, runtime_id="rt-ct", harness_id="h-ct" if source == "harness" else None,
            name="ct_agent", status="READY", region="us-east-1", account_id="123456789012",
            source=source, registered_at=datetime.utcnow(),
        )
        self.session.add(agent)
        self.session.commit()
        config = {"model_id": MODEL, "caller_tools": {"enabled": enabled},
                  "harness_config": {"tools": [MCP_TOOL], "deploy_tools": [MCP_TOOL]}, **(extra or {})}
        self.session.add(ConfigEntry(agent_id=agent.id, key="AGENT_CONFIG_JSON", value=json.dumps(config)))
        self.session.commit()
        self.session.refresh(agent)
        return agent

    def _invoke(self, agent: Agent, body: dict[str, Any], main: list[dict[str, Any]] | None = None,
                resume: list[dict[str, Any]] | None = None):
        self.invoke_calls: list[dict[str, Any]] = []
        self.resume_calls: list[dict[str, Any]] = []

        def fake_invoke(**kw: Any) -> Iterator[dict[str, Any]]:
            self.invoke_calls.append(kw)
            yield from main or [{"type": "text", "content": "ok"}]

        def fake_resume(**kw: Any) -> Iterator[dict[str, Any]]:
            self.resume_calls.append(kw)
            return iter(resume or [{"type": "text", "content": "done"}])

        with patch.object(invocations, "invoke_harness_stream", side_effect=fake_invoke), \
                patch("app.services.harness.resume_harness_stream", side_effect=fake_resume), \
                patch.object(token_usage, "find_model_pricing", return_value=None), \
                patch.object(token_usage, "count_input_tokens", return_value=1), \
                patch.object(token_usage, "count_output_tokens", return_value=1):
            return self.client.post(f"/api/agents/{agent.id}/invoke", json=body)

    def _pending(self, session_id: str) -> dict[str, Any] | None:
        self.session.expire_all()
        row = self.session.query(InvocationSession).filter(InvocationSession.session_id == session_id).first()
        return load_pending(row.pending_tool_calls)


class TestInvokeWithCallerTools(_ApiTestBase):
    def test_round_trip(self) -> None:
        agent = self._agent()
        first = self._invoke(agent, {"prompt": "Weather in Paris?", "tools": [WEATHER], "max_iterations": 5},
                             main=[_stop(("t1", "get_weather", {"city": "Paris"}))])
        self.assertEqual(first.status_code, 200, first.text)
        events = _parse_sse(first.text)
        session_id = next(e for e in events if e["event"] == "session_start")["session_id"]
        self.assertEqual(next(e for e in events if e["event"] == "tool_call_request")["tool_calls"][0]["tool_use_id"], "t1")
        sent_tools = [t["name"] for t in self.invoke_calls[0]["tools"]]
        self.assertEqual(sent_tools, ["docs", "get_weather"])

        detail = self.client.get(f"/api/agents/{agent.id}/sessions/{session_id}").json()
        self.assertEqual(detail["pending_tool_calls"][0]["name"], "get_weather")

        # A new prompt is refused while the call waits.
        blocked = self._invoke(agent, {"prompt": "Never mind", "session_id": session_id})
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("t1", blocked.json()["detail"])

        resumed = self._invoke(agent, {"session_id": session_id,
                                       "tool_results": [{"tool_use_id": "t1", "content": "Sunny, 21C"}]})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(self.invoke_calls, [])
        call = self.resume_calls[0]
        self.assertEqual(call["results"][0]["content"], "Sunny, 21C")
        self.assertEqual(call["results"][0]["tool_input"], {"city": "Paris"})
        # The run's tools and limits come back from the stored settings.
        self.assertEqual([t["name"] for t in call["tools"]], ["docs", "get_weather"])
        self.assertEqual(call["max_iterations"], 5)
        self.assertIsNone(self._pending(session_id))

        again = self._invoke(agent, {"session_id": session_id,
                                     "tool_results": [{"tool_use_id": "t1", "content": "x"}]})
        self.assertEqual(again.status_code, 409)

    def test_opt_in_and_agent_type(self) -> None:
        off = self._agent(enabled=False)
        response = self._invoke(off, {"prompt": "hi", "tools": [WEATHER]})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.invoke_calls, [])

    def test_custom_agent_refuses_tools_and_results(self) -> None:
        agent = self._agent(source="deploy")
        for body in ({"prompt": "hi", "tools": [WEATHER]},
                     {"session_id": "s", "tool_results": [{"tool_use_id": "a", "content": "x"}]}):
            with self.subTest(body):
                self.assertEqual(self._invoke(agent, body).status_code, 400)

    def test_reserved_names(self) -> None:
        agent = self._agent()
        for name in ("docs", "user_confirmation", "shell", "docs_search"):
            with self.subTest(name):
                response = self._invoke(agent, {"prompt": "hi", "tools": [dict(WEATHER, name=name)]})
                self.assertEqual(response.status_code, 400)
                self.assertIn("reserved", response.json()["detail"])

    def test_connector_names_are_not_revealed_across_groups(self) -> None:
        agent = self._agent()
        agent.set_tags({"loom:group": "demo"})
        hidden = McpServer(name="hidden-connector", description="x", endpoint_url="https://hidden.example.com/mcp",
                           transport_type="streamable_http", auth_type="none")
        hidden.set_tags({"loom:group": "other"})
        self.session.add(hidden)
        self.session.commit()
        groups = ["t-admin", "g-admins-demo"]
        user = UserInfo(sub="u-sub", username="u@example.com", groups=groups, scopes=derive_scopes(groups))
        app.dependency_overrides[get_current_user] = lambda: user
        self.addCleanup(app.dependency_overrides.pop, get_current_user, None)
        response = self._invoke(agent, {"prompt": "hi", "connector_ids": [hidden.id],
                                        "tools": [dict(WEATHER, name="hidden-connector")]})
        # Refused for access, not as a reserved name, so the name isn't confirmed.
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("reserved", response.text)

    def test_resume_validation(self) -> None:
        agent = self._agent()
        first = self._invoke(agent, {"prompt": "hi", "tools": [WEATHER]},
                             main=[_stop(("t1", "get_weather", {}), ("t2", "get_weather", {}))])
        session_id = _parse_sse(first.text)[0]["session_id"]
        cases = {
            "no session": ({"tool_results": [{"tool_use_id": "t1", "content": "x"}]}, 400),
            "settings sent": ({"session_id": session_id, "max_iterations": 2,
                               "tool_results": [{"tool_use_id": "t1", "content": "x"}]}, 400),
            "partial": ({"session_id": session_id, "tool_results": [{"tool_use_id": "t1", "content": "x"}]}, 400),
            "unknown session": ({"session_id": "nope", "tool_results": [{"tool_use_id": "t1", "content": "x"}]}, 404),
        }
        for label, (body, code) in cases.items():
            with self.subTest(label):
                self.assertEqual(self._invoke(agent, body).status_code, code)
        # Nothing was claimed by the refused attempts.
        self.assertEqual(len(self._pending(session_id)["calls"]), 2)

    def test_resume_by_another_user_is_refused(self) -> None:
        agent = self._agent()
        first = self._invoke(agent, {"prompt": "hi", "tools": [WEATHER]}, main=[_stop(("t1", "get_weather", {}))])
        session_id = _parse_sse(first.text)[0]["session_id"]
        row = self.session.query(InvocationSession).filter(InvocationSession.session_id == session_id).first()
        row.user_id = "someone-else"
        self.session.commit()
        response = self._invoke(agent, {"session_id": session_id, "tool_results": [{"tool_use_id": "t1", "content": "x"}]})
        self.assertEqual(response.status_code, 403)

    def test_caller_tools_stay_allowed_under_a_restricted_list(self) -> None:
        agent = self._agent(extra={"allowed_tools": ["@docs"]})
        response = self._invoke(agent, {"prompt": "hi", "tools": [WEATHER]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.invoke_calls[0]["allowed_tools"], ["@docs", "get_weather"])


HARNESS_CREATED = {"harnessId": "h-ct", "harnessArn": HARNESS_ARN, "status": "CREATING",
                   "environment": {"agentCoreRuntimeEnvironment": {}}}


class TestDeployOptIn(_ApiTestBase):
    def _stored_config(self, agent_id: int) -> dict[str, Any]:
        self.session.expire_all()
        entry = self.session.query(ConfigEntry).filter(
            ConfigEntry.agent_id == agent_id, ConfigEntry.key == "AGENT_CONFIG_JSON").first()
        return json.loads(entry.value)

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_deploy_store_response_and_export(self, _create: MagicMock) -> None:
        response = self.client.post("/api/agents", json={
            "tags": {"loom:group": "demo"}, "source": "harness", "name": "ct_harness",
            "model_id": MODEL, "role_arn": ROLE, "caller_tools_enabled": True})
        self.assertEqual(response.status_code, 201, response.text)
        agent_id = response.json()["id"]
        self.assertEqual(self._stored_config(agent_id)["caller_tools"], {"enabled": True})
        self.assertTrue(self.client.get(f"/api/agents/{agent_id}").json()["caller_tools_enabled"])
        with patch("app.routers.agents.get_secret", return_value=""):
            data = self.client.get(f"/api/agents/{agent_id}/export").json()
        self.assertTrue(data.get("agent", data)["caller_tools_enabled"])

    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_off_by_default_and_omitted_from_export(self, _create: MagicMock) -> None:
        response = self.client.post("/api/agents", json={
            "tags": {"loom:group": "demo"}, "source": "harness", "name": "ct_harness",
            "model_id": MODEL, "role_arn": ROLE})
        agent_id = response.json()["id"]
        self.assertEqual(self._stored_config(agent_id)["caller_tools"], {"enabled": False})
        self.assertFalse(self.client.get(f"/api/agents/{agent_id}").json()["caller_tools_enabled"])
        with patch("app.routers.agents.get_secret", return_value=""):
            data = self.client.get(f"/api/agents/{agent_id}/export").json()
        self.assertNotIn("caller_tools_enabled", data.get("agent", data))

    def test_custom_agent_deploy_refuses_it(self) -> None:
        response = self.client.post("/api/agents", json={
            "tags": {"loom:group": "demo"}, "source": "deploy", "name": "ct_custom",
            "model_id": MODEL, "role_arn": ROLE, "caller_tools_enabled": True})
        self.assertEqual(response.status_code, 400)

    @patch("app.routers.agents.update_harness_api", return_value={"harness": {"status": "UPDATING"}})
    @patch("app.routers.agents.create_harness_api", return_value=HARNESS_CREATED)
    def test_redeploy_keeps_it_unless_changed(self, _create: MagicMock, _update: MagicMock) -> None:
        base = {"tags": {"loom:group": "demo"}, "source": "harness", "name": "ct_harness",
                "model_id": MODEL, "role_arn": ROLE}
        agent_id = self.client.post("/api/agents", json={**base, "caller_tools_enabled": True}).json()["id"]
        with patch("app.routers.agents.get_harness_api", return_value={"harness": {"status": "READY"}}):
            kept = self.client.put(f"/api/agents/{agent_id}/redeploy-harness", json=base)
            self.assertEqual(kept.status_code, 200, kept.text)
            self.assertEqual(self._stored_config(agent_id)["caller_tools"], {"enabled": True})
            off = self.client.put(f"/api/agents/{agent_id}/redeploy-harness", json={**base, "caller_tools_enabled": False})
            self.assertEqual(off.status_code, 200, off.text)
        self.assertEqual(self._stored_config(agent_id)["caller_tools"], {"enabled": False})


if __name__ == "__main__":
    unittest.main()
