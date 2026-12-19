"""AgentCore Browser resources for agents (issue #97).

An agent with the browser tool gets its own browser resource, created at
deploy time and deleted with the agent. Owning the resource is what lets Loom
find and stop the sessions on it: AgentCore's ``close`` action doesn't stop a
session, and the harness doesn't report which session it opened.

- Custom Agents stop their own sessions at the end of each invocation
  (``agents/*/src/integrations/browser.py``).
- Managed Agents: the harness opens one session per runtime session, reuses
  it across turns, and starts it with a one-hour timeout. It doesn't recover
  if the session is stopped from outside: every later browser call in that
  runtime session fails (checked live, December 2026). So Loom doesn't stop
  harness sessions after an invocation; it stops them when the browser is
  deleted or replaced (agent delete, browser turned off, network mode
  changed), and the one-hour timeout bounds the rest.

Nothing polls.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any

logger = logging.getLogger(__name__)

BROWSER_TOOL_NAME = "browser"
NETWORK_MODES = ("PUBLIC", "VPC")
# DeleteBrowser fails while sessions are still stopping.
_DELETE_ATTEMPTS = 6
_DELETE_RETRY_SECONDS = 5


def new_browser_name(agent_name: str) -> str:
    """A fresh, unguessable name for the browser an agent creates.

    Like Code Interpreters, nothing is adopted by name: an agent only touches
    the browser whose id it recorded when it created it. Browser names allow
    [a-zA-Z][a-zA-Z0-9_]{0,47}.
    """
    base = re.sub(r"[^a-zA-Z0-9_]", "_", agent_name).strip("_")[:31]
    return f"loom_br_{base}_{secrets.token_hex(4)}"


def create_browser(
    agent_name: str,
    region: str,
    network_mode: str = "PUBLIC",
    subnet_ids: list[str] | None = None,
    security_group_ids: list[str] | None = None,
    tags: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Create the agent's browser and return ``(browser_id, browser_arn)``.

    In VPC mode the browser runs in the agent's own subnets and security
    groups, so it reaches what the agent can reach and nothing more.
    """
    import boto3

    if network_mode not in NETWORK_MODES:
        raise ValueError(f"Unsupported browser network mode: {network_mode}")
    network: dict[str, Any] = {"networkMode": network_mode}
    if network_mode == "VPC":
        if not subnet_ids or not security_group_ids:
            raise ValueError("A VPC browser needs the agent's subnets and security groups")
        network["vpcConfig"] = {"subnets": subnet_ids, "securityGroups": security_group_ids}
    params: dict[str, Any] = {"name": new_browser_name(agent_name), "networkConfiguration": network}
    if tags:
        params["tags"] = tags
    client = boto3.client("bedrock-agentcore-control", region_name=region)
    resp = client.create_browser(**params)
    logger.info("Created browser %s for agent '%s' (%s)", resp["browserId"], agent_name, network_mode)
    return resp["browserId"], resp["browserArn"]


def browser_arn(browser_id: str, region: str) -> str:
    """The ARN of an existing browser."""
    import boto3

    resp = boto3.client("bedrock-agentcore-control", region_name=region).get_browser(browserId=browser_id)
    return resp["browserArn"]


def harness_browser_tool(browser_arn: str) -> dict[str, Any]:
    """The harness tool entry for an agent's browser."""
    return {
        "type": "agentcore_browser",
        "name": BROWSER_TOOL_NAME,
        "config": {"agentCoreBrowser": {"browserArn": browser_arn}},
    }


def stop_open_sessions(browser_id: str, region: str) -> int:
    """Stop every READY session on the browser; return how many were stopped."""
    import boto3

    client = boto3.client("bedrock-agentcore", region_name=region)
    stopped = 0
    token: str | None = None
    while True:
        params: dict[str, Any] = {"browserIdentifier": browser_id, "status": "READY", "maxResults": 50}
        if token:
            params["nextToken"] = token
        resp = client.list_browser_sessions(**params)
        for item in resp.get("items", []):
            session_id = item.get("sessionId")
            if not session_id:
                continue
            try:
                client.stop_browser_session(browserIdentifier=browser_id, sessionId=session_id)
                stopped += 1
            except Exception as e:  # noqa: BLE001 - it may have just ended
                logger.warning("Failed to stop browser session %s on %s: %s", session_id, browser_id, e)
        token = resp.get("nextToken")
        if not token:
            break
    if stopped:
        logger.info("Stopped %d browser session(s) on %s", stopped, browser_id)
    return stopped


def delete_browser(browser_id: str, region: str) -> bool:
    """Best-effort deletion of an agent's browser, stopping its sessions first."""
    import boto3

    try:
        stop_open_sessions(browser_id, region)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to list sessions on browser %s before delete: %s", browser_id, e)
    client = boto3.client("bedrock-agentcore-control", region_name=region)
    for attempt in range(_DELETE_ATTEMPTS):
        try:
            client.delete_browser(browserId=browser_id)
            logger.info("Deleted browser %s", browser_id)
            return True
        except client.exceptions.ResourceNotFoundException:
            return True
        except Exception as e:  # noqa: BLE001
            if attempt == _DELETE_ATTEMPTS - 1:
                logger.warning("Failed to delete browser %s: %s", browser_id, e)
                return False
            time.sleep(_DELETE_RETRY_SECONDS)
    return False
