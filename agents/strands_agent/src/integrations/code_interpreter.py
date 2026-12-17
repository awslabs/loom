"""AgentCore Code Interpreter tools for the Strands agent.

Model-written code runs in an AgentCore Code Interpreter sandbox, never in the
agent's own process. This module calls ``bedrock_agentcore``'s
``CodeInterpreter`` client directly, as the ADK agent does
(``agents/adk_agent/src/integrations/code_interpreter.py``), and exposes the
same six tools with the same names and parameters, so an approval policy or a
system prompt reads the same in either framework.

It replaces ``strands_tools.code_interpreter.AgentCoreCodeInterpreter``:
``strands-agents-tools`` 0.9.0 deprecated the package, and the replacement it
suggests (``python_repl``/``shell``) runs code in-process. The session
lifecycle is kept from that tool:

- One sandbox session per runtime container, created on first use or by the
  cold-start pre-warm (``prewarm()``), reused across invocations and never
  stopped by the agent, so variables and files persist between calls.
- Each operation is the same AgentCore call (``executeCode``,
  ``executeCommand``, ``writeFiles``, ``readFiles``, ``listFiles``,
  ``removeFiles``), and the result is the same ``{"status", "content"}``
  tool result, with AgentCore's ``isError`` reported as ``status: "error"``.

One thing is new: a session that has ended (sessions time out, 900 seconds
by default) is replaced and the call retried once, with a note to the model
that earlier state is gone. The old tool kept calling the dead session.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from typing import Any, Optional

from bedrock_agentcore.tools.code_interpreter_client import CodeInterpreter as _CodeInterpreterClient
from strands import tool
from strands.types.tools import AgentTool

from src.config import CodeInterpreterConfig

logger = logging.getLogger(__name__)

DEFAULT_IDENTIFIER = "aws.codeinterpreter.v1"

# Told to the model when a call had to start a new session, since code that
# relies on earlier variables or files would otherwise fail confusingly.
SESSION_RESET_NOTE = (
    "Note: the previous Code Interpreter session had ended, so a new one was started. "
    "Variables, imports and files from earlier calls are gone; recreate any you need."
)

# One session name per process: an agent rebuilt in the same container
# reconnects to the session this one started instead of creating another.
_PROCESS_SESSION_NAME = f"loom-{uuid.uuid4().hex[:12]}"

# (region, identifier, session name) -> started client. Module-level so it
# outlives the tools object, as AgentCoreCodeInterpreter's cache did.
_session_cache: dict[tuple[str, str, str], _CodeInterpreterClient] = {}
# Held while a session starts (30-60s), so the pre-warm thread and a first
# tool call can't both create one.
_session_lock = threading.Lock()


def _tool_result(response: dict[str, Any], note: Optional[str] = None) -> dict[str, Any]:
    """Convert an ``invoke_code_interpreter`` response into a Strands tool result.

    The response carries a ``botocore`` event stream whose ``result`` event
    holds ``content`` and ``isError``; the stream itself isn't serializable.
    """
    result: Optional[dict[str, Any]] = None
    for event in response.get("stream", []) or []:
        if isinstance(event, dict) and "result" in event:
            result = event["result"]
            break
    if result is None:
        return {"status": "error", "content": [{"text": "The Code Interpreter returned no result."}]}

    content = result.get("content", [])
    text = content if isinstance(content, str) else json.dumps(content, default=str)
    blocks: list[dict[str, Any]] = [{"text": text}]
    if note:
        blocks.insert(0, {"text": note})
    is_error = bool(result.get("isError") or response.get("isError"))
    return {"status": "error" if is_error else "success", "content": blocks}


class AgentCoreCodeInterpreterTools:
    """Strands tools that run code and commands and manage files in an
    AgentCore Code Interpreter sandbox session."""

    def __init__(self, region: Optional[str] = None, identifier: Optional[str] = None) -> None:
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")
        self.identifier = identifier or DEFAULT_IDENTIFIER
        self.session_name = _PROCESS_SESSION_NAME

    @property
    def _cache_key(self) -> tuple[str, str, str]:
        return (self.region, self.identifier, self.session_name)

    def _client(self) -> _CodeInterpreterClient:
        """Return a client with a started session, starting one if needed."""
        cached = _session_cache.get(self._cache_key)
        if cached is not None:
            return cached
        with _session_lock:
            cached = _session_cache.get(self._cache_key)
            if cached is not None:
                return cached
            client = _CodeInterpreterClient(region=self.region)
            client.start(identifier=self.identifier, name=self.session_name)
            _session_cache[self._cache_key] = client
            logger.info("Started code interpreter session '%s' (id=%s)", self.session_name, client.session_id)
            return client

    def _session_is_ready(self, client: _CodeInterpreterClient) -> bool:
        try:
            return client.get_session().get("status") == "READY"
        except Exception as e:
            logger.info("Code interpreter session check failed: %s", e)
            return False

    def _discard(self, client: _CodeInterpreterClient) -> None:
        with _session_lock:
            if _session_cache.get(self._cache_key) is client:
                del _session_cache[self._cache_key]

    def _call(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        """Invoke one sandbox operation, replacing an ended session once."""
        client = self._client()
        try:
            return _tool_result(client.invoke(operation, params))
        except Exception:
            if self._session_is_ready(client):
                raise
        logger.warning(
            "Code interpreter session '%s' (id=%s) has ended; starting a new one",
            self.session_name, client.session_id,
        )
        self._discard(client)
        return _tool_result(self._client().invoke(operation, params), note=SESSION_RESET_NOTE)

    def prewarm(self) -> None:
        """Start the session ahead of the first tool call.

        Session creation takes 30-60s; doing it at container start keeps the
        first call inside the AgentCore Runtime streaming timeout. Failures are
        logged, and the session is then created on first use.
        """
        try:
            self._client()
        except Exception as e:
            logger.warning("Code interpreter pre-warm failed: %s. Session will be created on first use.", e)

    def build_tools(self) -> list[AgentTool]:
        """Build this instance's six Code Interpreter tools."""

        @tool
        def code_interpreter_execute_code(
            code: str, language: str = "python", clear_context: bool = False
        ) -> dict[str, Any]:
            """Execute code in a persistent, isolated sandbox session and return its output.

            Variables, imports and files persist between calls in the session.

            Args:
                code: The code to run.
                language: python, javascript or typescript.
                clear_context: Reset the session's variables before running.
            """
            return self._call("executeCode", {"code": code, "language": language, "clearContext": clear_context})

        @tool
        def code_interpreter_execute_command(command: str) -> dict[str, Any]:
            """Execute a shell command in the sandbox session and return its output.

            Args:
                command: The shell command to run.
            """
            return self._call("executeCommand", {"command": command})

        @tool
        def code_interpreter_write_files(files: list[dict[str, str]]) -> dict[str, Any]:
            """Write one or more text files into the sandbox.

            Args:
                files: Files to write, each an object with "path" and "content".
            """
            return self._call(
                "writeFiles", {"content": [{"path": f["path"], "text": f["content"]} for f in files]}
            )

        @tool
        def code_interpreter_read_files(paths: list[str]) -> dict[str, Any]:
            """Read one or more files from the sandbox.

            Args:
                paths: Paths of the files to read.
            """
            return self._call("readFiles", {"paths": paths})

        @tool
        def code_interpreter_list_files(path: str) -> dict[str, Any]:
            """List the files in a sandbox directory.

            Args:
                path: The directory to list.
            """
            # AgentCore reads the directory from directoryPath; given only
            # "path" it ignores it and lists the sandbox root.
            return self._call("listFiles", {"directoryPath": path})

        @tool
        def code_interpreter_remove_files(paths: list[str]) -> dict[str, Any]:
            """Remove one or more files from the sandbox.

            Args:
                paths: Paths of the files to remove.
            """
            return self._call("removeFiles", {"paths": paths})

        return [
            code_interpreter_execute_code,
            code_interpreter_execute_command,
            code_interpreter_write_files,
            code_interpreter_read_files,
            code_interpreter_list_files,
            code_interpreter_remove_files,
        ]


def build_code_interpreter_tools(
    config: CodeInterpreterConfig,
) -> tuple[list[AgentTool], AgentCoreCodeInterpreterTools]:
    """Build the Code Interpreter tools from configuration.

    Also returns the tools object, so the handler can pre-warm its session.
    """
    ci = AgentCoreCodeInterpreterTools(region=config.region or None, identifier=config.identifier or None)
    return ci.build_tools(), ci
