"""Tag existing agent secrets with their agent's loom:group (1.10.6, f020).

`shared/iac/role.yaml` used to let an execution role read every
`loom/agents/<name>*` secret, so a role for agent "demo" could also read the
LLM provider key of another group's agent named "demo_x". From 1.10.6 the role
only reads secrets tagged with its own `loom:group`, and Loom tags each one it
writes. Secrets written before 1.10.6 are untagged, and an agent whose secret
is untagged loses access as soon as its role stack is redeployed with the new
template. Run this after upgrading the backend and before redeploying roles:

    python -m scripts.tag_agent_secrets          # report only
    python -m scripts.tag_agent_secrets --apply

The group comes from the agent row that references the secret, not from the
secret's name, which is the ambiguity this fixes. Only secrets under
`loom/agents/` are touched. Safe to re-run: tagging is idempotent.
"""
import argparse
import logging
import os
import sys
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

CONFIG_KEY = "LLM_PROVIDER_API_KEY_SECRET_ARN"
PREFIX = "loom/agents/"


def _secret_name(ref: str) -> str:
    return ref.split(":secret:", 1)[1] if ":secret:" in ref else ref


def plan(db: Any) -> tuple[list[tuple[int, str, str]], list[tuple[int, str]]]:
    """Return ([(agent_id, secret_ref, group)], [(agent_id, reason)]) for every agent secret."""
    from app.models.agent import Agent
    from app.models.config_entry import ConfigEntry

    todo: list[tuple[int, str, str]] = []
    skipped: list[tuple[int, str]] = []
    rows = db.query(ConfigEntry).filter(ConfigEntry.key == CONFIG_KEY).all()
    for entry in rows:
        if not entry.value:
            continue
        if not _secret_name(entry.value).startswith(PREFIX):
            skipped.append((entry.agent_id, "secret is not under loom/agents/"))
            continue
        agent = db.query(Agent).filter(Agent.id == entry.agent_id).first()
        group = agent.get_tags().get("loom:group") if agent else None
        if not group:
            skipped.append((entry.agent_id, "agent has no loom:group"))
            continue
        todo.append((entry.agent_id, entry.value, group))
    return todo, skipped


def apply(todo: list[tuple[int, str, str]], client: Any) -> int:
    failed = 0
    for agent_id, ref, group in todo:
        try:
            client.tag_resource(SecretId=ref, Tags=[{"Key": "loom:group", "Value": group}])
            logger.info("Tagged agent %s's provider key with loom:group=%s", agent_id, group)
        except Exception as e:
            failed += 1
            logger.error("Failed to tag agent %s's provider key: %s", agent_id, e)
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="tag the secrets (default: report only)")
    parser.add_argument("--region", default=None, help="AWS region (defaults to AWS_REGION)")
    args = parser.parse_args()

    from app.db import SessionLocal

    db = SessionLocal()
    try:
        todo, skipped = plan(db)
    finally:
        db.close()

    for agent_id, reason in skipped:
        logger.warning("Skipping agent %s: %s", agent_id, reason)
    if not args.apply:
        for agent_id, _, group in todo:
            logger.info("Would tag agent %s's provider key with loom:group=%s", agent_id, group)
        logger.info("%d to tag, %d skipped. Re-run with --apply.", len(todo), len(skipped))
        return 0

    import boto3

    client = boto3.client("secretsmanager", region_name=args.region or os.getenv("AWS_REGION", "us-east-1"))
    failed = apply(todo, client)
    logger.info("%d tagged, %d failed, %d skipped.", len(todo) - failed, failed, len(skipped))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
