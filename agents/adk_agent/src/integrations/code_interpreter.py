"""AgentCore Code Interpreter tools for the ADK agent.

This module is a lean wrapper directly against
``bedrock_agentcore.tools.code_interpreter_client.CodeInterpreter`` (already a
dependency via ``bedrock-agentcore``), with no dependency on the Strands SDK.
The Strands agent has its own wrapper with the same six tools
(``agents/strands_agent/src/integrations/code_interpreter.py``). Session
lifecycle:

- Sessions are tracked in a module-level cache keyed by session name, so a
  fresh instance in a later invocation (a new object, same long-running
  AgentCore Runtime container) can reconnect instead of re-creating a
  session (session creation is the expensive step; reconnection is fast).
- A session is auto-created on first use if it doesn't exist yet.
- Sessions are never proactively stopped (``persist_sessions``-equivalent
  behavior) — they survive across invocations in the same container.
- A session that has ended (sessions time out, 900 seconds by default) is
  replaced and the call retried once, with a note to the model that earlier
  state is gone. Before, every later call failed with "session ... is not
  active" until the container restarted.
"""

import logging
import os
import uuid
from typing import Any, Callable, Optional

from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.tool_context import ToolContext

from bedrock_agentcore.tools.code_interpreter_client import CodeInterpreter as _CodeInterpreterClient

from src.config import CodeInterpreterConfig

logger = logging.getLogger(__name__)

# Module-level cache: session_name -> (aws_session_id, client). Persists
# across object instances within the same long-running container.
_session_cache: dict[str, tuple[str, _CodeInterpreterClient]] = {}

# Told to the model when a call had to start a new session, since code that
# relies on earlier variables or files would otherwise fail confusingly.
SESSION_RESET_NOTE = (
    "Note: the previous Code Interpreter session had ended, so a new one was started. "
    "Variables, imports and files from earlier calls are gone; recreate any you need."
)


class AgentCoreCodeInterpreterTools:
    """Builds ADK ``FunctionTool``s that execute code/commands and manage
    files in an AgentCore Code Interpreter sandbox, with automatic session
    creation and reconnection.
    """

    def __init__(self, region: Optional[str] = None, identifier: Optional[str] = None) -> None:
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")
        self.identifier = identifier or "aws.codeinterpreter.v1"
        self.default_session = f"session-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def _drain_response(response: dict[str, Any]) -> dict[str, Any]:
        """Consume ``response["stream"]`` (a ``botocore.eventstream.EventStream``,
        not JSON/Pydantic serializable) into a plain dict.
        """
        if "stream" not in response:
            return response
        for event in response["stream"]:
            if "result" in event:
                return event["result"]
        return {"content": []}

    def _ensure_session(self, session_name: Optional[str]) -> _CodeInterpreterClient:
        """Return a started client for the given (or default) session name,
        creating or reconnecting to it as needed.
        """
        target = session_name or self.default_session

        cached = _session_cache.get(target)
        if cached is not None:
            _, client = cached
            return client

        client = _CodeInterpreterClient(region=self.region)
        client.start(identifier=self.identifier, name=target)
        _session_cache[target] = (client.session_id, client)
        logger.info("Initialized code interpreter session '%s' (id=%s)", target, client.session_id)
        return client

    def _session_is_ready(self, client: _CodeInterpreterClient) -> bool:
        try:
            return client.get_session().get("status") == "READY"
        except Exception as e:
            logger.info("Code interpreter session check failed: %s", e)
            return False

    def _run(self, operation: Callable[[_CodeInterpreterClient], dict[str, Any]]) -> dict[str, Any]:
        """Run one sandbox operation, replacing an ended session once."""
        client = self._ensure_session(None)
        try:
            return operation(client)
        except Exception:
            if self._session_is_ready(client):
                raise
        logger.warning(
            "Code interpreter session '%s' (id=%s) has ended; starting a new one",
            self.default_session, client.session_id,
        )
        cached = _session_cache.get(self.default_session)
        if cached is not None and cached[1] is client:
            del _session_cache[self.default_session]
        result = operation(self._ensure_session(None))
        return {"note": SESSION_RESET_NOTE, **result} if isinstance(result, dict) else result

    def prewarm(self) -> None:
        """Pre-warm the default session. Session creation takes 30-60s; calling
        this at container startup means the session is READY before the first
        tool invocation, avoiding the AgentCore Runtime HTTP streaming timeout —
        matching the pre-warm behavior handler.py applies to the Strands agent.
        """
        try:
            self._ensure_session(None)
        except Exception as e:
            logger.warning("Code interpreter pre-warm failed: %s. Session will be created on first use.", e)

    def build_tools(self) -> list[FunctionTool]:
        """Build the set of code-interpreter FunctionTools for this instance."""

        def code_interpreter_execute_code(
            code: str, tool_context: ToolContext, language: str = "python", clear_context: bool = False
        ) -> dict[str, Any]:
            """Execute code in a persistent sandboxed session and return its output."""
            return self._run(lambda client: self._drain_response(
                client.execute_code(code=code, language=language, clear_context=clear_context)
            ))

        def code_interpreter_execute_command(command: str, tool_context: ToolContext) -> dict[str, Any]:
            """Execute a shell command in the sandboxed session and return its output."""
            return self._run(lambda client: self._drain_response(client.execute_command(command=command)))

        def code_interpreter_write_files(
            files: list[dict[str, str]], tool_context: ToolContext
        ) -> dict[str, Any]:
            """Write one or more files into the sandbox. Each entry needs 'path' and 'content'."""
            return self._run(lambda client: self._drain_response(
                client.upload_files([{"path": f["path"], "content": f["content"]} for f in files])
            ))

        def code_interpreter_read_files(paths: list[str], tool_context: ToolContext) -> dict[str, Any]:
            """Read one or more files from the sandbox by path."""
            return self._run(lambda client: client.download_files(paths))

        def code_interpreter_list_files(path: str, tool_context: ToolContext) -> dict[str, Any]:
            """List files in a sandbox directory."""
            # AgentCore reads the directory from directoryPath; given only
            # "path" it ignores it and lists the sandbox root.
            return self._run(lambda client: self._drain_response(client.invoke("listFiles", {"directoryPath": path})))

        def code_interpreter_remove_files(paths: list[str], tool_context: ToolContext) -> dict[str, Any]:
            """Remove one or more files from the sandbox by path."""
            return self._run(lambda client: self._drain_response(client.invoke("removeFiles", {"paths": paths})))

        return [
            FunctionTool(code_interpreter_execute_code),
            FunctionTool(code_interpreter_execute_command),
            FunctionTool(code_interpreter_write_files),
            FunctionTool(code_interpreter_read_files),
            FunctionTool(code_interpreter_list_files),
            FunctionTool(code_interpreter_remove_files),
        ]


def build_code_interpreter_tools(config: CodeInterpreterConfig) -> tuple[list[FunctionTool], AgentCoreCodeInterpreterTools]:
    """Build code interpreter tools from configuration.

    Returns the tool list plus the ``AgentCoreCodeInterpreterTools`` instance
    itself so the caller (see ``agent.py``/``handler.py``) can trigger a
    background pre-warm of the sandbox session, matching Strands' behavior
    of pre-warming at cold start to avoid the first invocation paying the
    30-60s session-creation cost inline.
    """
    kwargs: dict[str, Any] = {}
    if config.region:
        kwargs["region"] = config.region
    if config.identifier:
        kwargs["identifier"] = config.identifier
    ci = AgentCoreCodeInterpreterTools(**kwargs)
    return ci.build_tools(), ci
