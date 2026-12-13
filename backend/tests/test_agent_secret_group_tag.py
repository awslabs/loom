"""Agent secrets carry loom:group, and the execution role conditions on it (f020).

shared/iac/role.yaml granted `loom/agents/${pAgentName}*`, a name prefix. A
role for agent "demo" therefore also read the LLM provider key of another
group's agent named "demo_x". Loom now tags every agent secret it writes with
the agent's loom:group, and the role only reads secrets tagged with its own.
"""
import pathlib
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models.agent import Agent
from app.models.config_entry import ConfigEntry
from app.services import secrets as secrets_service
from tests.test_authorization_invariants import _load_cfn_template

DEMO_PATH = "loom/agents/demo-1/k"
ROLE_TEMPLATE = pathlib.Path(__file__).resolve().parents[2] / "shared" / "iac" / "role.yaml"


class _Exists(Exception):
    pass


def _client() -> MagicMock:
    client = MagicMock()
    client.exceptions.ResourceExistsException = _Exists
    client.exceptions.InvalidRequestException = type("_Invalid", (Exception,), {})
    client.create_secret.return_value = {"ARN": "arn:new"}
    client.put_secret_value.return_value = {"ARN": "arn:existing"}
    return client


class TestSecretWriterTags(unittest.TestCase):
    def test_create_carries_the_tags(self) -> None:
        client = _client()
        secrets_service._write_secret(client, DEMO_PATH, "v", "d", {"loom:group": "demo"})
        self.assertEqual(client.create_secret.call_args.kwargs["Tags"], [{"Key": "loom:group", "Value": "demo"}])

    def test_overwriting_an_existing_secret_tags_it(self) -> None:
        """A pre-1.10.6 secret picks the tag up on its next write."""
        client = _client()
        client.create_secret.side_effect = _Exists()
        secrets_service._write_secret(client, DEMO_PATH, "v", "d", {"loom:group": "demo"})
        client.tag_resource.assert_called_once_with(
            SecretId=DEMO_PATH, Tags=[{"Key": "loom:group", "Value": "demo"}],
        )

    def test_untagged_writes_are_unchanged(self) -> None:
        client = _client()
        secrets_service._write_secret(client, "loom/mcp/1/admin-api-key", "v", "d")
        self.assertNotIn("Tags", client.create_secret.call_args.kwargs)
        client.tag_resource.assert_not_called()

    def test_provider_api_key_is_tagged_with_the_agents_group(self) -> None:
        from app.routers.agents import _store_provider_api_key

        with patch("app.routers.agents.store_secret", return_value="arn") as store:
            _store_provider_api_key(7, "demo_x", "litellm", "sk-virtual", "us-east-1", "other-group")
        self.assertEqual(store.call_args.kwargs["tags"], {"loom:group": "other-group"})


class TestRoleTemplate(unittest.TestCase):
    def _statements(self) -> list[dict]:
        role = _load_cfn_template(ROLE_TEMPLATE)["Resources"]["AgentRole"]
        return [
            st for policy in role["Properties"]["Policies"]
            if isinstance(policy, dict) and "PolicyDocument" in policy
            for st in policy["PolicyDocument"]["Statement"]
        ]

    def test_every_loom_agents_grant_is_conditioned_on_the_roles_group(self) -> None:
        grants = [
            st for st in self._statements()
            if any(":secret:loom/agents/" in str(r) for r in st.get("Resource", []))
        ]
        self.assertTrue(grants, "no loom/agents secret grant found in role.yaml")
        for st in grants:
            self.assertEqual(
                st.get("Condition", {}).get("StringEquals", {}).get("aws:ResourceTag/loom:group"), "pTagGroup",
                f"loom/agents grant without the loom:group condition: {st}",
            )
            # Kept in its own statement, so the condition can't be dropped by
            # sharing a statement with resources Loom doesn't tag.
            self.assertTrue(all(":secret:loom/agents/" in str(r) for r in st["Resource"]), st)


class TestBackfillPlan(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=engine)
        self.db = sessionmaker(bind=engine)()

    def _agent(self, name: str, group: str | None, secret_ref: str) -> int:
        agent = Agent(
            arn=f"arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/{name}", runtime_id=name,
            name=name, status="READY", region="us-east-1", account_id="123456789012",
            source="deploy", registered_at=datetime.utcnow(),
        )
        agent.set_tags({"loom:group": group} if group else {})
        self.db.add(agent)
        self.db.commit()
        self.db.add(ConfigEntry(agent_id=agent.id, key="LLM_PROVIDER_API_KEY_SECRET_ARN",
                                value=secret_ref, is_secret=True, source="secrets_manager"))
        self.db.commit()
        return agent.id

    def test_group_comes_from_the_owning_agent(self) -> None:
        from scripts.tag_agent_secrets import apply, plan

        demo = self._agent("demo", "demo", "arn:aws:secretsmanager:us-east-1:1:secret:loom/agents/demo-1/k-AbC")
        other = self._agent("demo_x", "other", "arn:aws:secretsmanager:us-east-1:1:secret:loom/agents/demo_x-2/k-DeF")
        untagged = self._agent("orphan", None, "loom/agents/orphan-3/k")
        foreign = self._agent("odd", "demo", "arn:aws:secretsmanager:us-east-1:1:secret:loom/mcp/9/admin-api-key")

        todo, skipped = plan(self.db)
        self.assertEqual(sorted((a, g) for a, _, g in todo), [(demo, "demo"), (other, "other")])
        self.assertEqual(sorted(a for a, _ in skipped), sorted([untagged, foreign]))

        client = MagicMock()
        self.assertEqual(apply(todo, client), 0)
        self.assertEqual(client.tag_resource.call_count, 2)


if __name__ == "__main__":
    unittest.main()
