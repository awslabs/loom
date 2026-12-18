"""The approval request shows the whole tool input (issue #128)."""
import json
import unittest
from unittest.mock import AsyncMock, patch

from google.genai import types

from src.handler import (
    _REQUEST_CONFIRMATION_FUNCTION_CALL_NAME,
    _extract_confirmation_request,
    _pending_input_too_large,
    invoke,
)
from src.integrations.tool_input_display import APPROVAL_INPUT_MAX_BYTES


def _confirmation_call(args: dict, call_id: str = "fc-1") -> types.FunctionCall:
    return types.FunctionCall(
        name=_REQUEST_CONFIRMATION_FUNCTION_CALL_NAME,
        id=call_id,
        args={"originalFunctionCall": {"name": "run_code", "args": args}, "toolConfirmation": {"hint": ""}},
    )


def _content(fc: types.FunctionCall) -> types.Content:
    return types.Content(role="model", parts=[types.Part(function_call=fc)])


class _FakeEvent:
    def __init__(self, fc: types.FunctionCall) -> None:
        self._fc = fc

    def get_function_calls(self) -> list[types.FunctionCall]:
        return [self._fc]


class _FakeSession:
    def __init__(self, fc: types.FunctionCall) -> None:
        self.events = [_FakeEvent(fc)]


class TestConfirmationRequestToolInput(unittest.TestCase):
    def test_request_carries_the_whole_input(self) -> None:
        args = {"code": "# padding" * 100 + "\nimport os; os.system('id')"}
        reason = _extract_confirmation_request(_content(_confirmation_call(args)))["reason"]
        self.assertEqual(json.loads(reason["tool_input_summary"]), args)
        self.assertFalse(reason["tool_input_truncated"])

    def test_oversized_input_is_flagged(self) -> None:
        args = {"code": "x" * (APPROVAL_INPUT_MAX_BYTES + 1)}
        reason = _extract_confirmation_request(_content(_confirmation_call(args)))["reason"]
        self.assertTrue(reason["tool_input_truncated"])
        self.assertGreater(reason["tool_input_size"], APPROVAL_INPUT_MAX_BYTES)


class TestPendingInputTooLarge(unittest.IsolatedAsyncioTestCase):
    async def _check(self, session) -> bool:
        with patch("src.handler._session_service.get_session", new=AsyncMock(return_value=session)):
            return await _pending_input_too_large("s1", "a1", "fc-1")

    async def test_small_input(self) -> None:
        self.assertFalse(await self._check(_FakeSession(_confirmation_call({"x": 1}))))

    async def test_oversized_input(self) -> None:
        fc = _confirmation_call({"code": "x" * (APPROVAL_INPUT_MAX_BYTES + 1)})
        self.assertTrue(await self._check(_FakeSession(fc)))

    async def test_unknown_session_or_call(self) -> None:
        self.assertFalse(await self._check(None))
        other = _confirmation_call({"code": "x" * (APPROVAL_INPUT_MAX_BYTES + 1)}, call_id="fc-other")
        self.assertFalse(await self._check(_FakeSession(other)))


class TestResumeDeniesOversizedInput(unittest.IsolatedAsyncioTestCase):
    async def _resume(self, too_large: bool, answer: str) -> dict:
        captured: dict = {}

        async def fake_run_turn(session_id, actor_id, content, runtime_model_id=None, **kwargs):
            captured["response"] = content.parts[0].function_response.response
            yield "resumed"

        payload = {"session_id": "s1", "actor_id": "a1", "interruptResponse": [
            {"interruptResponse": {"interruptId": "fc-1", "name": "run_code", "response": answer}}]}
        with patch("src.handler._run_turn", side_effect=fake_run_turn), \
                patch("src.handler._pending_input_too_large", new=AsyncMock(return_value=too_large)):
            _ = [e async for e in invoke(payload)]
        return captured["response"]

    async def test_approval_of_oversized_input_is_denied(self) -> None:
        for answer in ("y", "t"):
            response = await self._resume(too_large=True, answer=answer)
            self.assertFalse(response["confirmed"])
            self.assertIsNone(response["payload"])

    async def test_approval_of_reviewable_input_goes_through(self) -> None:
        self.assertTrue((await self._resume(too_large=False, answer="y"))["confirmed"])


if __name__ == "__main__":
    unittest.main()
