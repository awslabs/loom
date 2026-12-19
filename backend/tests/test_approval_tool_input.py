"""Approval requests show the whole tool input, and a cut input can't be approved (issue #128)."""
import asyncio
import json
import unittest
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

from app.routers import invocations
from app.routers.invocations import _agent_tool_input_fields, invoke_agent_stream, invoke_harness_agent_stream
from app.services.tool_input_display import APPROVAL_INPUT_MAX_BYTES


class TestAgentToolInputFields(unittest.TestCase):
    def test_reported_complete_input_passes_through(self) -> None:
        reason = {"tool_input_summary": "{}", "tool_input_size": 2, "tool_input_truncated": False}
        self.assertEqual(_agent_tool_input_fields(reason),
                         {"tool_input_summary": "{}", "tool_input_size": 2, "tool_input_truncated": False})

    def test_reported_truncation_passes_through(self) -> None:
        reason = {"tool_input_summary": "x", "tool_input_size": 40000, "tool_input_truncated": True}
        self.assertTrue(_agent_tool_input_fields(reason)["tool_input_truncated"])

    def test_summary_over_the_limit_is_cut_and_flagged(self) -> None:
        reason = {"tool_input_summary": "x" * (APPROVAL_INPUT_MAX_BYTES + 10),
                  "tool_input_size": APPROVAL_INPUT_MAX_BYTES + 10, "tool_input_truncated": False}
        fields = _agent_tool_input_fields(reason)
        self.assertTrue(fields["tool_input_truncated"])
        self.assertEqual(len(fields["tool_input_summary"]), APPROVAL_INPUT_MAX_BYTES)

    def test_older_agent_with_a_cut_summary_is_flagged(self) -> None:
        fields = _agent_tool_input_fields({"tool_input_summary": "x" * 500})
        self.assertIsNone(fields["tool_input_size"])
        self.assertTrue(fields["tool_input_truncated"])

    def test_older_agent_with_a_short_summary_is_not_flagged(self) -> None:
        fields = _agent_tool_input_fields({"tool_input_summary": "{'x': 1}"})
        self.assertFalse(fields["tool_input_truncated"])

    def test_missing_reason_fields(self) -> None:
        self.assertEqual(_agent_tool_input_fields({}),
                         {"tool_input_summary": "", "tool_input_size": None, "tool_input_truncated": False})


def _parse_sse(raw: list[str]) -> list[dict[str, Any]]:
    events = []
    for block in raw:
        lines = dict(line.split(": ", 1) for line in block.strip().splitlines() if ": " in line)
        if "event" in lines and "data" in lines:
            events.append({"event": lines["event"], **json.loads(lines["data"])})
    return events


def _interrupt_chunk(reason: dict[str, Any]) -> dict[str, Any]:
    return {"type": "structured", "content": {"interrupt": {"interrupts": [
        {"id": "intr-1", "name": "code_interpreter-approval", "reason": {"tool_name": "code_interpreter", **reason}}]}}}


class TestApprovalDecisionForCutInput(unittest.TestCase):
    """Drive invoke_agent_stream through one approval with AgentCore and the approval wait mocked."""

    def _run(self, reason: dict[str, Any], decision: str) -> tuple[list[dict[str, Any]], str]:
        calls: list[dict[str, Any]] = []

        def fake_invoke_agent(**kwargs: Any) -> Iterator[dict[str, Any]]:
            calls.append(kwargs)
            if kwargs.get("interrupt_response") is None:
                yield _interrupt_chunk(reason)

        async def fake_wait(request_id: str, timeout: float) -> dict[str, Any]:
            return {"decision": decision, "decided_by": "reviewer", "reason": None}

        agent = MagicMock(config_entries=[], arn="arn", region="us-east-1", runtime_id="rt")
        session = MagicMock(session_id="s1", qualifier="DEFAULT", user_id="u1")
        invocation = MagicMock(invocation_id="i1")

        async def collect() -> list[str]:
            return [e async for e in invoke_agent_stream(agent, session, invocation, MagicMock(), 0.0, "hi")]

        with patch.object(invocations, "invoke_agent", side_effect=fake_invoke_agent), \
                patch("app.routers.approvals.create_approval_request", return_value="req-1"), \
                patch("app.routers.approvals.wait_for_approval", side_effect=fake_wait), \
                patch.object(invocations, "get_log_events", return_value=[]):
            events = _parse_sse(asyncio.run(collect()))
        resume = [c for c in calls if c.get("interrupt_response")]
        self.assertEqual(len(resume), 1)
        return events, resume[0]["interrupt_response"][0]["interruptResponse"]["response"]

    def test_complete_input_is_approved(self) -> None:
        events, response = self._run({"tool_input_summary": "{}", "tool_input_size": 2, "tool_input_truncated": False}, "approved")
        self.assertEqual(response, "y")
        resolved = next(e for e in events if e["event"] == "approval_resolved")
        self.assertEqual(resolved["status"], "approved")

    def test_cut_input_is_rejected_even_when_approved(self) -> None:
        for decision in ("approved", "trusted"):
            events, response = self._run({"tool_input_summary": "x" * 500}, decision)
            self.assertEqual(response, "n")
            request = next(e for e in events if e["event"] == "approval_request")
            self.assertTrue(request["tool_input_truncated"])
            resolved = next(e for e in events if e["event"] == "approval_resolved")
            self.assertEqual(resolved["status"], "rejected")
            self.assertIn("too large to review", resolved["reason"])


class TestManagedAgentConfirmation(unittest.TestCase):
    """The managed-agent user_confirmation path shows the whole input and refuses a cut one."""

    def _run(self, tool_input: dict[str, Any], decision: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        resumes: list[dict[str, Any]] = []

        def fake_invoke_harness_stream(**kwargs: Any) -> Iterator[dict[str, Any]]:
            yield {"type": "tool_use_stop", "content": {
                "tool_use_id": "tu-1", "tool_name": "user_confirmation", "tool_input": tool_input}}

        def fake_resume(**kwargs: Any) -> Iterator[dict[str, Any]]:
            resumes.append(kwargs)
            return iter(())

        async def fake_wait(request_id: str, timeout: float) -> dict[str, Any]:
            return {"decision": decision, "decided_by": "reviewer", "reason": None}

        agent = MagicMock(config_entries=[], arn="arn", region="us-east-1", runtime_id="rt")
        session = MagicMock(session_id="s1", qualifier="DEFAULT", user_id="u1")
        invocation = MagicMock(invocation_id="i1")

        async def collect() -> list[str]:
            return [e async for e in invoke_harness_agent_stream(agent, session, invocation, MagicMock(), 0.0, "hi")]

        with patch.object(invocations, "invoke_harness_stream", side_effect=fake_invoke_harness_stream), \
                patch("app.services.harness.resume_harness_stream", side_effect=fake_resume), \
                patch("app.routers.approvals.create_approval_request", return_value="req-1"), \
                patch("app.routers.approvals.wait_for_approval", side_effect=fake_wait), \
                patch.object(invocations, "get_log_events", return_value=[]):
            events = _parse_sse(asyncio.run(collect()))
        self.assertEqual(len(resumes), 1)
        return events, json.loads(resumes[0]["results"][0]["content"])

    def test_whole_input_is_shown(self) -> None:
        tool_input = {"action_summary": "Delete user data", "risk_level": "high", "details": "x" * 1000}
        events, result = self._run(tool_input, "approved")
        request = next(e for e in events if e["event"] == "approval_request")
        self.assertEqual(json.loads(request["tool_input_summary"]), tool_input)
        self.assertFalse(request["tool_input_truncated"])
        self.assertTrue(result["approved"])

    def test_cut_input_is_rejected_even_when_approved(self) -> None:
        events, result = self._run({"action_summary": "x" * (APPROVAL_INPUT_MAX_BYTES + 1)}, "approved")
        request = next(e for e in events if e["event"] == "approval_request")
        self.assertTrue(request["tool_input_truncated"])
        self.assertFalse(result["approved"])
        self.assertIn("too large to review", result["message"])


if __name__ == "__main__":
    unittest.main()
