"""Approval matching across frameworks, and refusal on non-interactive channels."""
import unittest
from typing import Any
from unittest.mock import MagicMock

from src.integrations.approval import (
    NON_INTERACTIVE_STATE_KEY,
    ApprovalHook,
    _match_names,
    _matches_tool,
)


def _hook(rules: list[str]) -> ApprovalHook:
    return ApprovalHook(policies=[{
        "name": "Guard", "policy_type": "loop_hook", "tool_match_rules": rules,
        "approval_mode": "require_approval", "enabled": True,
    }])


def _event(name: str, tool_input: Any, state: dict[str, Any] | None = None) -> MagicMock:
    event = MagicMock()
    event.tool_use = {"name": name, "input": tool_input}
    values = state or {}
    event.agent.state.get.side_effect = lambda key: values.get(key)
    event.interrupt.return_value = "y"
    event.cancel_tool = None
    return event


class TestCodeInterpreterNames(unittest.TestCase):
    """The code interpreter is one tool per operation (code_interpreter_execute_code,
    ...), as in the ADK agent. An operation rule gates that operation, and the
    family name code_interpreter still gates all of them."""

    OPERATIONS = (
        "code_interpreter_execute_code", "code_interpreter_execute_command", "code_interpreter_write_files",
        "code_interpreter_read_files", "code_interpreter_list_files", "code_interpreter_remove_files",
    )

    def test_each_operation_also_answers_to_the_family_name(self) -> None:
        for name in self.OPERATIONS:
            with self.subTest(name=name):
                self.assertEqual(_match_names(name), [name, "code_interpreter"])

    def test_operation_rule_gates_only_that_operation(self) -> None:
        rules = ["code_interpreter_execute_code"]
        self.assertTrue(_matches_tool("code_interpreter_execute_code", rules))
        self.assertFalse(_matches_tool("code_interpreter_read_files", rules))

    def test_family_and_glob_rules_gate_every_operation(self) -> None:
        for rules in (["code_interpreter"], ["code_interpreter*"], ["*"], []):
            for name in self.OPERATIONS:
                with self.subTest(rules=rules, name=name):
                    self.assertTrue(_matches_tool(name, rules))

    def test_other_tools_are_matched_by_their_own_name_only(self) -> None:
        self.assertEqual(_match_names("db_write"), ["db_write"])
        self.assertFalse(_matches_tool("db_write", ["code_interpreter"]))

    def test_hook_interrupts_for_a_family_rule(self) -> None:
        event = _event("code_interpreter_execute_code", {"code": "print(1)"})
        _hook(["code_interpreter"])._check_approval(event)
        event.interrupt.assert_called_once()

    def test_hook_interrupts_for_an_operation_rule(self) -> None:
        event = _event("code_interpreter_execute_command", {"command": "ls"})
        _hook(["code_interpreter_execute_command"])._check_approval(event)
        event.interrupt.assert_called_once()


class TestNonInteractiveChannel(unittest.TestCase):
    """The WebSocket path can't relay an approval request and resume, so a
    gated tool is refused there instead of running or leaving a pending
    interrupt."""

    def test_gated_tool_is_cancelled_without_interrupting(self) -> None:
        event = _event("db_write", {}, {NON_INTERACTIVE_STATE_KEY: True})
        _hook(["*"])._check_approval(event)
        event.interrupt.assert_not_called()
        self.assertIn("requires approval", event.cancel_tool)

    def test_ungated_tool_still_runs(self) -> None:
        event = _event("read_only", {}, {NON_INTERACTIVE_STATE_KEY: True})
        _hook(["db_*"])._check_approval(event)
        event.interrupt.assert_not_called()
        self.assertIsNone(event.cancel_tool)

    def test_session_trust_still_applies(self) -> None:
        event = _event("db_write", {}, {NON_INTERACTIVE_STATE_KEY: True, "db_write-approval": "t"})
        _hook(["*"])._check_approval(event)
        event.interrupt.assert_not_called()
        self.assertIsNone(event.cancel_tool)

    def test_interactive_channel_still_interrupts(self) -> None:
        """Positive control: without the flag the same call pauses for approval."""
        event = _event("db_write", {})
        _hook(["*"])._check_approval(event)
        event.interrupt.assert_called_once()


if __name__ == "__main__":
    unittest.main()
