"""AgentCore Browser tools for the ADK agent.

The model drives a remote AgentCore Browser session, never a browser in the
agent's own process. Loom talks to it with ``bedrock_agentcore``'s
``BrowserClient`` (start, stop, signed WebSocket headers) and a small Chrome
DevTools Protocol (CDP) client over ``websockets``. Both are already
dependencies of ``bedrock-agentcore``, so this adds none. The Strands agent has
the same five tools with the same names and parameters
(``agents/strands_agent/src/integrations/browser.py``); the session handling
below is kept identical to it.

Session lifecycle:

- A session is started on the first browser tool call of an invocation.
- The handler stops it when the invocation ends (``release_browser_sessions``).
  A session the agent leaves open keeps billing until its timeout, and
  AgentCore's own ``close`` action doesn't stop it, so Loom always stops
  what it starts. Page state therefore doesn't carry over between invocations.
- ``session_timeout_seconds`` bounds a session Loom fails to stop, for
  example if the container is killed mid-invocation.
- A session or connection that drops is replaced once, with a note to the
  model that the page state is gone.

Only ``http`` and ``https`` URLs can be opened. Page text is capped at
``MAX_TEXT_CHARS`` so one page can't fill the model's context. Screenshots are
returned as an image part, which ADK passes to the model as an image.
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import os
import threading
import time
import uuid
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from bedrock_agentcore.tools.browser_client import BrowserClient
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from websockets.sync.client import ClientConnection, connect

from src.config import BrowserConfig

logger = logging.getLogger(__name__)

DEFAULT_IDENTIFIER = "aws.browser.v1"
DEFAULT_SESSION_TIMEOUT_SECONDS = 900
VIEWPORT = {"width": 1280, "height": 800}
MAX_TEXT_CHARS = 20_000
# Bounds on a single CDP command and on waiting for a page to load.
COMMAND_TIMEOUT_SECONDS = 30
LOAD_TIMEOUT_SECONDS = 30
# CDP messages carry screenshots as base64, so allow more than the default 1 MiB.
MAX_MESSAGE_BYTES = 32 * 1024 * 1024
ALLOWED_SCHEMES = ("http", "https")

SESSION_RESET_NOTE = (
    "Note: the previous browser session had ended, so a new one was started. "
    "The page you had open is gone; navigate to it again if you need it."
)
# Told to the model on the first call of a later invocation: sessions are
# stopped when an invocation ends, so pages from earlier turns aren't open.
NEW_SESSION_NOTE = (
    "Note: this is a new browser session. Pages opened in earlier turns are closed; "
    "navigate again if you need one."
)


# Tools objects with a running session. Held strongly, so a session can't
# outlive a tools object that was garbage-collected (an agent rebuilt
# mid-container) without being stopped.
_open_sessions: set["AgentCoreBrowserTools"] = set()
_open_sessions_lock = threading.Lock()


def release_browser_sessions(result: Any = None) -> int:
    """Stop the browser sessions this process started; call when an invocation ends.

    A run that stopped for a tool approval keeps its session, so the page is
    still open when the approved call resumes; the session timeout bounds it
    if the approval never comes. Returns the number of sessions stopped.
    """
    if getattr(result, "stop_reason", None) == "interrupt":
        return 0
    with _open_sessions_lock:
        browsers = list(_open_sessions)
    return sum(1 for browser in browsers if browser.close())


class BrowserToolError(Exception):
    """A browser operation failed in a way the model should be told about."""


def validate_url(url: str) -> str:
    """Return ``url`` stripped, or raise if it isn't an http(s) URL with a host."""
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES or not parsed.netloc:
        raise BrowserToolError("Only http:// and https:// URLs can be opened.")
    return url


def truncate_text(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    """Cap page text at ``limit`` characters, saying so when it was cut."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n[Truncated: showing {limit} of {len(text)} characters.]"


def _js_literal(value: str) -> str:
    """Encode a string as a JavaScript literal, so model input is data, not code."""
    return json.dumps(value)


def click_expression(selector: str) -> str:
    return (
        "(() => { const el = document.querySelector(" + _js_literal(selector) + ");"
        " if (!el) return 'not_found';"
        " el.scrollIntoView({block: 'center'}); el.click(); return 'ok'; })()"
    )


def focus_expression(selector: str) -> str:
    return (
        "(() => { const el = document.querySelector(" + _js_literal(selector) + ");"
        " if (!el) return 'not_found';"
        " el.scrollIntoView({block: 'center'}); el.focus();"
        " if ('value' in el) { el.value = ''; } return 'ok'; })()"
    )


def text_expression(selector: str) -> str:
    target = "document.body" if not selector else "document.querySelector(" + _js_literal(selector) + ")"
    return "(() => { const el = " + target + "; return el ? el.innerText : null; })()"


class _CdpConnection:
    """A CDP connection to the browser, attached to one page."""

    def __init__(self, ws: ClientConnection) -> None:
        self._ws = ws
        self._ids = itertools.count(1)
        self.page_session: Optional[str] = None

    def send(self, method: str, params: Optional[dict[str, Any]] = None, page: bool = True) -> dict[str, Any]:
        message_id = next(self._ids)
        message: dict[str, Any] = {"id": message_id, "method": method, "params": params or {}}
        if page and self.page_session:
            message["sessionId"] = self.page_session
        self._ws.send(json.dumps(message))
        deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP {method} timed out")
            data = json.loads(self._ws.recv(timeout=remaining))
            if data.get("id") != message_id:
                continue  # an event, or a reply to an earlier timed-out command
            if "error" in data:
                raise BrowserToolError(f"{method} failed: {data['error'].get('message', data['error'])}")
            return data.get("result", {})

    def attach(self) -> None:
        targets = self.send("Target.getTargets", page=False).get("targetInfos", [])
        page = next((t for t in targets if t.get("type") == "page"), None)
        target_id = page["targetId"] if page else self.send(
            "Target.createTarget", {"url": "about:blank"}, page=False
        )["targetId"]
        self.page_session = self.send(
            "Target.attachToTarget", {"targetId": target_id, "flatten": True}, page=False
        )["sessionId"]
        self.send("Page.enable")

    def evaluate(self, expression: str) -> Any:
        result = self.send("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            message = details.get("exception", {}).get("description") or details.get("text") or "script error"
            raise BrowserToolError(message.splitlines()[0])
        return result.get("result", {}).get("value")

    def wait_for_load(self) -> None:
        deadline = time.monotonic() + LOAD_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                if self.evaluate("document.readyState") == "complete":
                    return
            except BrowserToolError as e:
                logger.debug("Page not ready yet (mid-navigation): %s", e)
            time.sleep(0.25)

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception as e:  # noqa: BLE001 - closing a dead socket
            logger.debug("Closing the CDP socket failed: %s", e)


class AgentCoreBrowserTools:
    """ADK tools that drive an AgentCore Browser session."""

    def __init__(
        self,
        region: Optional[str] = None,
        identifier: Optional[str] = None,
        session_timeout_seconds: Optional[int] = None,
        client_factory: Callable[[str], BrowserClient] = lambda region: BrowserClient(region=region),
        connector: Callable[..., ClientConnection] = connect,
    ) -> None:
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")
        self.identifier = identifier or DEFAULT_IDENTIFIER
        self.session_timeout_seconds = session_timeout_seconds or DEFAULT_SESSION_TIMEOUT_SECONDS
        self._client_factory = client_factory
        self._connector = connector
        self._client: Optional[BrowserClient] = None
        self._cdp: Optional[_CdpConnection] = None
        # One operation at a time: tools may run concurrently, and a CDP
        # connection is a single ordered stream.
        self._lock = threading.RLock()
        self._sessions_started = 0

    @property
    def session_id(self) -> Optional[str]:
        return self._client.session_id if self._client is not None else None

    def _connect(self) -> _CdpConnection:
        if self._cdp is not None:
            return self._cdp
        client = self._client_factory(self.region)
        client.start(
            identifier=self.identifier,
            name=f"loom-{uuid.uuid4().hex[:12]}",
            session_timeout_seconds=self.session_timeout_seconds,
            viewport=VIEWPORT,
        )
        self._client = client
        self._sessions_started += 1
        with _open_sessions_lock:
            _open_sessions.add(self)
        logger.info("Started browser session %s on %s", client.session_id, self.identifier)
        try:
            url, headers = client.generate_ws_headers()
            cdp = _CdpConnection(self._connector(
                url, additional_headers=headers, max_size=MAX_MESSAGE_BYTES, open_timeout=COMMAND_TIMEOUT_SECONDS,
            ))
            cdp.attach()
        except Exception:
            self.close()
            raise
        self._cdp = cdp
        return cdp

    def close(self) -> bool:
        """Stop the session this object started, if any. Safe to call repeatedly."""
        with self._lock:
            cdp, client = self._cdp, self._client
            self._cdp = self._client = None
            with _open_sessions_lock:
                _open_sessions.discard(self)
            if cdp is not None:
                cdp.close()
            if client is None:
                return False
            try:
                client.stop()
                logger.info("Stopped browser session %s", client.session_id)
                return True
            except Exception as e:  # noqa: BLE001 - the timeout still bounds it
                logger.warning("Failed to stop browser session %s: %s", client.session_id, e)
                return False

    def _session_is_ready(self) -> bool:
        try:
            return self._client is not None and self._client.get_session().get("status") == "READY"
        except Exception as e:  # noqa: BLE001
            logger.info("Browser session check failed: %s", e)
            return False

    def _run(self, operation: Callable[[_CdpConnection], dict[str, Any]]) -> dict[str, Any]:
        """Run one operation, replacing a dropped session once."""
        with self._lock:
            had_session = self._cdp is not None
            started_before = self._sessions_started
            try:
                result = operation(self._connect())
                if not had_session and started_before > 0:
                    result["content"].insert(0, {"text": NEW_SESSION_NOTE})
                return result
            except BrowserToolError as e:
                return _error(str(e))
            except Exception as e:  # noqa: BLE001 - connection or session failure
                if not had_session:
                    logger.warning("Browser operation failed: %s", e)
                    return _error(f"The browser failed: {type(e).__name__}.")
                if isinstance(e, TimeoutError) and self._session_is_ready():
                    # A slow page, not a dead session: keep the page.
                    return _error("The browser didn't respond in time; the page may still be loading.")
                logger.warning("Browser session %s failed (%s); starting a new one", self.session_id, e)
            self.close()
            try:
                result = operation(self._connect())
            except BrowserToolError as e:
                return _error(str(e))
            except Exception as e:  # noqa: BLE001
                logger.warning("Browser operation failed after restart: %s", e)
                return _error(f"The browser failed: {type(e).__name__}.")
            result["content"].insert(0, {"text": SESSION_RESET_NOTE})
            return result

    # --- operations -----------------------------------------------------

    @staticmethod
    def _page_info(cdp: _CdpConnection) -> str:
        info = cdp.evaluate("JSON.stringify({url: location.href, title: document.title})") or "{}"
        page = json.loads(info)
        return f"URL: {page.get('url', '')}\nTitle: {page.get('title', '')}"

    def navigate(self, url: str) -> dict[str, Any]:
        try:
            target = validate_url(url)
        except BrowserToolError as e:
            return _error(str(e))

        def op(cdp: _CdpConnection) -> dict[str, Any]:
            result = cdp.send("Page.navigate", {"url": target})
            if result.get("errorText"):
                raise BrowserToolError(f"Could not open {target}: {result['errorText']}")
            cdp.wait_for_load()
            return _ok(self._page_info(cdp))

        return self._run(op)

    def get_text(self, selector: str = "") -> dict[str, Any]:
        def op(cdp: _CdpConnection) -> dict[str, Any]:
            text = cdp.evaluate(text_expression(selector))
            if text is None:
                raise BrowserToolError(f"No element matches {selector!r}.")
            return _ok(self._page_info(cdp) + "\n\n" + truncate_text(str(text)))

        return self._run(op)

    def click(self, selector: str) -> dict[str, Any]:
        def op(cdp: _CdpConnection) -> dict[str, Any]:
            if cdp.evaluate(click_expression(selector)) == "not_found":
                raise BrowserToolError(f"No element matches {selector!r}.")
            time.sleep(0.5)  # let a click-triggered navigation start
            cdp.wait_for_load()
            return _ok("Clicked.\n" + self._page_info(cdp))

        return self._run(op)

    def type_text(self, selector: str, text: str, submit: bool = False) -> dict[str, Any]:
        def op(cdp: _CdpConnection) -> dict[str, Any]:
            if cdp.evaluate(focus_expression(selector)) == "not_found":
                raise BrowserToolError(f"No element matches {selector!r}.")
            cdp.send("Input.insertText", {"text": text})
            if submit:
                for event_type in ("keyDown", "keyUp"):
                    cdp.send("Input.dispatchKeyEvent", {
                        "type": event_type, "key": "Enter", "code": "Enter",
                        "windowsVirtualKeyCode": 13, "text": "\r" if event_type == "keyDown" else "",
                    })
                time.sleep(0.5)
                cdp.wait_for_load()
            return _ok(("Typed and submitted.\n" if submit else "Typed.\n") + self._page_info(cdp))

        return self._run(op)

    def screenshot(self) -> dict[str, Any]:
        def op(cdp: _CdpConnection) -> dict[str, Any]:
            data = cdp.send("Page.captureScreenshot", {"format": "png"}).get("data", "")
            png = base64.b64decode(data)
            result = _ok(self._page_info(cdp))
            result["content"].append({"image": {"format": "png", "source": {"bytes": png}}})
            return result

        return self._run(op)

    # --- tools ----------------------------------------------------------

    def build_tools(self) -> list[FunctionTool]:
        """Build this instance's five browser tools."""

        def browser_navigate(url: str, tool_context: ToolContext) -> dict[str, Any]:
            """Open a web page in the browser and return its URL and title.

            Args:
                url: The http:// or https:// URL to open.
            """
            return to_adk_result(self.navigate(url))

        def browser_get_text(tool_context: ToolContext, selector: str = "") -> dict[str, Any]:
            """Return the visible text of the current page, or of one element.

            Args:
                selector: A CSS selector for the element to read; empty for the whole page.
            """
            return to_adk_result(self.get_text(selector))

        def browser_click(selector: str, tool_context: ToolContext) -> dict[str, Any]:
            """Click the first element matching a CSS selector.

            Args:
                selector: A CSS selector, such as "a[href='/pricing']" or "button[type=submit]".
            """
            return to_adk_result(self.click(selector))

        def browser_type(selector: str, text: str, tool_context: ToolContext, submit: bool = False) -> dict[str, Any]:
            """Replace the contents of an input with text, optionally pressing Enter.

            Args:
                selector: A CSS selector for the input or textarea.
                text: The text to type.
                submit: Press Enter after typing.
            """
            return to_adk_result(self.type_text(selector, text, submit))

        def browser_screenshot(tool_context: ToolContext) -> dict[str, Any]:
            """Take a screenshot of the current page and return it as an image."""
            return to_adk_result(self.screenshot())

        return [
            FunctionTool(browser_navigate),
            FunctionTool(browser_get_text),
            FunctionTool(browser_click),
            FunctionTool(browser_type),
            FunctionTool(browser_screenshot),
        ]


def _ok(text: str) -> dict[str, Any]:
    return {"status": "success", "content": [{"text": text}]}


def _error(text: str) -> dict[str, Any]:
    return {"status": "error", "content": [{"text": text}]}


def to_adk_result(result: dict[str, Any]) -> dict[str, Any]:
    """Convert a ``{"status", "content"}`` result into an ADK tool result.

    Text blocks are joined into ``text``. An image block becomes a
    ``types.Part`` under ``screenshot``; ADK moves it out of the JSON result
    and sends it to the model as an image.
    """
    out: dict[str, Any] = {"status": result["status"]}
    texts = [block["text"] for block in result["content"] if "text" in block]
    out["text"] = "\n\n".join(texts)
    for block in result["content"]:
        if "image" in block:
            out["screenshot"] = types.Part.from_bytes(
                data=block["image"]["source"]["bytes"], mime_type="image/png"
            )
    return out


def build_browser_tools(config: BrowserConfig) -> tuple[list[FunctionTool], AgentCoreBrowserTools]:
    """Build the browser tools from configuration.

    Also returns the tools object, so callers can inspect it.
    """
    browser = AgentCoreBrowserTools(
        region=config.region or None,
        identifier=config.identifier or None,
        session_timeout_seconds=config.session_timeout_seconds or None,
    )
    return browser.build_tools(), browser
