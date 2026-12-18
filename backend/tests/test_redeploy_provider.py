"""Redeploying a custom agent keeps its provider and Loom-managed config (issue #147)."""

import json
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models.agent import Agent
from app.models.config_entry import ConfigEntry

MODEL = "us.anthropic.claude-sonnet-4-6-v1"
ROLE = "arn:aws:iam::123456789012:role/test-role"
PROXY_URL = "https://litellm.example.internal"
OLD_KEY_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/agents/proxy_agent-1/llm-provider-api-key-old"
NEW_KEY_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/agents/proxy_agent-1/llm-provider-api-key-new"
COGNITO_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/agents/1/cognito-client-secret"


class _RedeployTestBase(unittest.TestCase):
    """PUT /api/agents/{id}/redeploy-deploy and the background task it starts."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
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

        self.update_runtime = MagicMock(return_value={"agentRuntimeId": "rt-1", "status": "UPDATING"})
        self.vend = MagicMock(return_value="sk-virtual-new")
        self.revoke = MagicMock()
        self.store_secret = MagicMock(return_value=NEW_KEY_ARN)
        for target, mock in (
            ("app.routers.agents.build_agent_artifact", MagicMock(return_value=("bucket", "artifacts/agent.zip"))),
            ("app.routers.agents.bake_config_into_artifact", MagicMock()),
            ("app.routers.agents.update_runtime", self.update_runtime),
            ("app.routers.agents.store_secret", self.store_secret),
            ("app.services.litellm.vend_virtual_key", self.vend),
            ("app.services.litellm.revoke_virtual_key", self.revoke),
            ("app.services.litellm.get_agent_base_url", MagicMock(return_value=PROXY_URL)),
        ):
            patcher = patch(target, mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        import app.routers.agents as agents_mod
        agents_mod.SessionLocal = self._original_session_local
        app.dependency_overrides.pop(get_db, None)
        self.session.rollback()
        self.session.close()
        Base.metadata.drop_all(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

    def _agent(self, config: dict[str, Any], extra_entries: dict[str, tuple[str, bool]] | None = None) -> int:
        agent = Agent(
            arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-1",
            runtime_id="rt-1", name="proxy_agent", status="READY", region="us-east-1",
            account_id="123456789012", source="deploy", execution_role_arn=ROLE,
        )
        agent.set_tags({"loom:group": "demo"})
        self.session.add(agent)
        self.session.commit()
        entries = {"AGENT_CONFIG_JSON": (json.dumps({"system_prompt": "hi", "model_id": MODEL, **config}), False)}
        entries.update(extra_entries or {})
        for key, (value, is_secret) in entries.items():
            self.session.add(ConfigEntry(agent_id=agent.id, key=key, value=value, is_secret=is_secret, source="env_var"))
        self.session.commit()
        return agent.id

    def _litellm_agent(self) -> int:
        return self._agent(
            {"provider": "litellm", "base_url": PROXY_URL, "api_key_secret_arn": OLD_KEY_ARN},
            {
                "LLM_PROVIDER_API_KEY_SECRET_ARN": (OLD_KEY_ARN, True),
                "LITELLM_VIRTUAL_KEY_ALIAS": ("loom-agent-1", False),
                "COGNITO_CLIENT_ID": ("client-abc", False),
                "COGNITO_CLIENT_SECRET_ARN": (COGNITO_ARN, True),
                "MY_SETTING": ("kept", False),
            },
        )

    def _redeploy(self, agent_id: int, **overrides: Any):
        body: dict[str, Any] = {
            "tags": {"loom:group": "demo"}, "source": "deploy", "role_arn": ROLE,
            "name": "proxy_agent", "model_id": MODEL, "agent_description": "Be more helpful.",
        }
        body.update(overrides)
        return self.client.put(f"/api/agents/{agent_id}/redeploy-deploy", json=body)

    def _entries(self, agent_id: int) -> dict[str, str]:
        self.session.expire_all()
        return {e.key: e.value for e in self.session.query(ConfigEntry).filter(ConfigEntry.agent_id == agent_id)}

    def _sent_config(self) -> dict[str, Any]:
        return json.loads(self.update_runtime.call_args.kwargs["env_vars"]["AGENT_CONFIG_JSON"])



class TestRedeployKeepsProvider(_RedeployTestBase):
    def test_litellm_agent_keeps_its_provider_when_the_request_omits_it(self) -> None:
        agent_id = self._litellm_agent()

        response = self._redeploy(agent_id, allowed_model_ids=[MODEL, "us.amazon.nova-pro-v1:0"])

        self.assertEqual(response.status_code, 200, response.text)
        sent = self._sent_config()
        self.assertEqual(sent["provider"], "litellm")
        self.assertEqual(sent["base_url"], PROXY_URL)
        self.assertEqual(sent["api_key_secret_arn"], NEW_KEY_ARN)
        # A fresh key scoped to the new allowed models, as on create.
        self.assertEqual(self.vend.call_args.args[2], [MODEL, "us.amazon.nova-pro-v1:0"])
        self.revoke.assert_not_called()
        self.assertEqual(json.loads(self._entries(agent_id)["AGENT_CONFIG_JSON"])["provider"], "litellm")

    def test_redeploy_keeps_the_entries_it_does_not_rewrite(self) -> None:
        agent_id = self._litellm_agent()

        self.assertEqual(self._redeploy(agent_id).status_code, 200)

        entries = self._entries(agent_id)
        self.assertEqual(entries["LLM_PROVIDER_API_KEY_SECRET_ARN"], NEW_KEY_ARN)
        self.assertEqual(entries["LITELLM_VIRTUAL_KEY_ALIAS"], "loom-agent-1")
        self.assertEqual(entries["COGNITO_CLIENT_ID"], "client-abc")
        self.assertEqual(entries["COGNITO_CLIENT_SECRET_ARN"], COGNITO_ARN)
        self.assertEqual(entries["MY_SETTING"], "kept")
        self.assertEqual(entries["OTEL_SERVICE_NAME"], "proxy_agent")

    def test_failed_key_vend_keeps_the_stored_key(self) -> None:
        agent_id = self._litellm_agent()
        self.vend.return_value = None

        self.assertEqual(self._redeploy(agent_id).status_code, 200)

        self.assertEqual(self._sent_config()["api_key_secret_arn"], OLD_KEY_ARN)
        self.assertEqual(self._entries(agent_id)["LLM_PROVIDER_API_KEY_SECRET_ARN"], OLD_KEY_ARN)

    def test_switching_to_bedrock_revokes_the_litellm_key(self) -> None:
        agent_id = self._litellm_agent()

        self.assertEqual(self._redeploy(agent_id, provider="bedrock").status_code, 200)

        sent = self._sent_config()
        self.assertEqual((sent["provider"], sent["base_url"], sent["api_key_secret_arn"]), ("bedrock", "", ""))
        self.revoke.assert_called_once()
        self.assertEqual(self.revoke.call_args.args[0], "loom-agent-1")
        self.assertNotIn("LITELLM_VIRTUAL_KEY_ALIAS", self._entries(agent_id))
        self.vend.assert_not_called()

    def test_validation_uses_the_stored_provider(self) -> None:
        """Prompt caching is Bedrock-only; leaving provider out of the request
        must not let a LiteLLM agent through as if it were Bedrock."""
        agent_id = self._litellm_agent()

        response = self._redeploy(agent_id, prompt_cache={"enabled": True, "ttl": "5m"})

        self.assertEqual(response.status_code, 422, response.text)
        self.update_runtime.assert_not_called()

    def test_bedrock_agent_stays_on_bedrock(self) -> None:
        agent_id = self._agent({})

        self.assertEqual(self._redeploy(agent_id).status_code, 200)

        sent = self._sent_config()
        self.assertEqual((sent["provider"], sent["base_url"], sent["api_key_secret_arn"]), ("bedrock", "", ""))
        self.vend.assert_not_called()
        self.revoke.assert_not_called()

    def test_redeploy_stores_a_newly_supplied_cognito_client(self) -> None:
        agent_id = self._agent({})
        self.store_secret.return_value = COGNITO_ARN

        response = self._redeploy(
            agent_id, authorizer_type="cognito", authorizer_pool_id="us-east-1_pool",
            authorizer_client_id="client-new", authorizer_client_secret="client-secret-value",  # nosec B106 - test fixture
        )

        self.assertEqual(response.status_code, 200, response.text)
        entries = self._entries(agent_id)
        self.assertEqual(entries["COGNITO_CLIENT_ID"], "client-new")
        self.assertEqual(entries["COGNITO_CLIENT_SECRET_ARN"], COGNITO_ARN)
        self.assertEqual(self.store_secret.call_args.kwargs["name"], f"loom/agents/{agent_id}/cognito-client-secret")


@patch("app.routers.agents.SUPPORTED_PROVIDER_IDS", {"bedrock", "litellm", "keyed"})
class TestRedeployKeyedProvider(_RedeployTestBase):
    """A provider that takes its own API key (none ships today; create supports one)."""

    def _keyed_agent(self) -> int:
        return self._agent(
            {"provider": "keyed", "base_url": "https://models.example.com", "api_key_secret_arn": OLD_KEY_ARN},
            {"LLM_PROVIDER_API_KEY_SECRET_ARN": (OLD_KEY_ARN, True)},
        )

    def test_keeps_the_stored_key_and_base_url(self) -> None:
        agent_id = self._keyed_agent()

        self.assertEqual(self._redeploy(agent_id).status_code, 200)

        sent = self._sent_config()
        self.assertEqual(sent["provider"], "keyed")
        self.assertEqual(sent["base_url"], "https://models.example.com")
        self.assertEqual(sent["api_key_secret_arn"], OLD_KEY_ARN)
        self.store_secret.assert_not_called()

    def test_stores_a_newly_supplied_key(self) -> None:
        agent_id = self._keyed_agent()

        response = self._redeploy(agent_id, api_key="sk-new-value")  # nosec B106 - test fixture

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._sent_config()["api_key_secret_arn"], NEW_KEY_ARN)
        self.assertEqual(self._entries(agent_id)["LLM_PROVIDER_API_KEY_SECRET_ARN"], NEW_KEY_ARN)

    def test_switching_to_it_requires_a_key(self) -> None:
        agent_id = self._agent({})

        response = self._redeploy(agent_id, provider="keyed")

        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("api_key", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
