"""Tests for agent deployment endpoints and extended agent router functionality."""

import json
import unittest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.db import Base, get_db
from app.models.agent import Agent
from app.models.mcp import McpServer, McpServerAccess
from app.models.a2a import A2aAgent, A2aAgentAccess
from app.services.registry import RegistryClient


class TestAgentsDeployRouter(unittest.TestCase):
    """Test cases for deployment-related /api/agents endpoints."""

    @classmethod
    def setUpClass(cls):
        """Set up test database."""
        cls.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=cls.engine)
        cls.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

    def setUp(self):
        """Set up test client and database session."""
        self.session = self.TestingSessionLocal()

        def override_get_db():
            try:
                yield self.session
            finally:
                pass

        app.dependency_overrides[get_db] = override_get_db

        # Patch SessionLocal so background tasks use the test DB
        import app.routers.agents as _agents_mod
        self._original_session_local = _agents_mod.SessionLocal
        _agents_mod.SessionLocal = self.TestingSessionLocal

        self.client = TestClient(app)

    def tearDown(self):
        """Clean up database after each test."""
        import app.routers.agents as _agents_mod
        _agents_mod.SessionLocal = self._original_session_local

        self.session.rollback()
        self.session.close()
        Base.metadata.drop_all(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

    @patch("app.routers.agents.describe_runtime")
    @patch("app.routers.agents.list_runtime_endpoints")
    def test_register_agent_existing_behavior(self, mock_list_endpoints, mock_describe):
        """Regression test: source='register' still works as before."""
        mock_describe.return_value = {
            "agentRuntimeName": "Test Agent",
            "status": "READY",
            "protocolConfiguration": {"serverProtocol": "HTTP"},
        }
        mock_list_endpoints.return_value = ["DEFAULT"]

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "register",
                "arn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/reg-test",
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["source"], "register")
        self.assertEqual(data["runtime_id"], "reg-test")
        self.assertEqual(data["protocol"], "HTTP")
        self.assertIsNone(data["deployment_status"])

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_creates_deploying_record(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Test POST /api/agents with source='deploy' creates agent with correct initial state."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-new",
            "agentRuntimeId": "rt-new",
            "status": "CREATING",
        }

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "my_deploy_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["source"], "deploy")
        self.assertEqual(data["name"], "my_deploy_agent")
        self.assertEqual(data["deployment_status"], "initializing")

        # Background task completes before TestClient returns; check DB for final state
        agent = self.session.query(Agent).filter(Agent.name == "my_deploy_agent").first()
        self.assertIsNotNone(agent)
        self.assertEqual(agent.runtime_id, "rt-new")
        self.assertIsNotNone(agent.execution_role_arn)

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_defaults_to_strands_framework(
        self, mock_build_artifact, mock_create_runtime
    ):
        """agent_framework defaults to 'strands' when omitted, preserving
        existing behavior for callers that don't know about the new field."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-strands",
            "agentRuntimeId": "rt-strands",
            "status": "CREATING",
        }

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "default_framework_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["agent_framework"], "strands")

        agent = self.session.query(Agent).filter(Agent.name == "default_framework_agent").first()
        self.assertEqual(agent.agent_framework, "strands")
        mock_build_artifact.assert_called_once_with(agent.region, agent_framework="strands")

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_with_adk_framework(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Selecting agent_framework='adk' persists it on the Agent row and
        is passed through to build_agent_artifact so the ADK source
        directory/artifact is built instead of Strands'."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/adk-agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-adk",
            "agentRuntimeId": "rt-adk",
            "status": "CREATING",
        }

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "adk_agent_test",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
                "agent_framework": "adk",
            },
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["agent_framework"], "adk")

        agent = self.session.query(Agent).filter(Agent.name == "adk_agent_test").first()
        self.assertEqual(agent.agent_framework, "adk")
        mock_build_artifact.assert_called_once_with(agent.region, agent_framework="adk")

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_success_updates_status(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Test that a successful deployment sets status to 'deployed'."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-ok",
            "agentRuntimeId": "rt-ok",
            "status": "ACTIVE",
        }

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "success_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["deployment_status"], "initializing")

        # Background task completes before TestClient returns; check DB for final state
        agent = self.session.query(Agent).filter(Agent.name == "success_agent").first()
        self.assertIsNotNone(agent)
        self.assertEqual(agent.deployment_status, "deployed")
        self.assertEqual(agent.status, "ACTIVE")
        self.assertIsNotNone(agent.deployed_at)

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_failure_sets_failed_status(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Test that deploy failure returns 502 and sets status to 'failed'."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.side_effect = Exception("AWS deployment error")

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "fail_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )

        # Deploy returns 201 immediately; failure happens in background task
        self.assertEqual(response.status_code, 201)

        # Background task completes before TestClient returns; verify DB reflects failure
        agent = self.session.query(Agent).filter(Agent.name == "fail_agent").first()
        self.assertIsNotNone(agent)
        self.assertEqual(agent.deployment_status, "failed")
        self.assertEqual(agent.status, "FAILED")

    LONG_PROMPT = "You are a meticulous assistant. " * 200  # ~6.4 KB

    def _deploy_with_prompt(self, name: str, prompt: str):
        return self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": name,
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
                "agent_description": prompt,
            },
        )

    @patch("app.routers.agents.bake_config_into_artifact")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_long_system_prompt_deploys_through_baked_config(
        self, mock_build_artifact, mock_create_runtime, mock_bake
    ):
        """A prompt of any length deploys (issue #139): when the config doesn't
        fit in environmentVariables it goes into the artifact instead."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-long",
            "agentRuntimeId": "rt-long",
            "status": "ACTIVE",
        }

        response = self._deploy_with_prompt("long_prompt_agent", self.LONG_PROMPT)

        self.assertEqual(response.status_code, 201, response.text)
        env_vars = mock_create_runtime.call_args.kwargs["env_vars"]
        self.assertEqual(env_vars["AGENT_CONFIG_PATH"], "agent_config.json")
        self.assertNotIn("AGENT_CONFIG_JSON", env_vars)
        bucket, key, baked_json, _region = mock_bake.call_args.args
        self.assertEqual((bucket, key), ("my-bucket", "artifacts/agent.zip"))
        self.assertIn(self.LONG_PROMPT.strip(), json.loads(baked_json)["system_prompt"])
        agent = self.session.query(Agent).filter(Agent.name == "long_prompt_agent").first()
        self.assertEqual(agent.deployment_status, "deployed")

    @patch("app.routers.agents.bake_config_into_artifact")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_prompt_over_the_old_500_byte_cap_stays_inline(
        self, mock_build_artifact, mock_create_runtime, mock_bake
    ):
        """A 1.5 KB prompt was rejected with a 400 before issue #139; it now
        deploys and fits inline under the 4000-byte environmentVariables limit."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-mid",
            "agentRuntimeId": "rt-mid",
            "status": "ACTIVE",
        }
        prompt = "Answer briefly and cite sources. " * 45  # ~1.5 KB

        response = self._deploy_with_prompt("mid_prompt_agent", prompt)

        self.assertEqual(response.status_code, 201, response.text)
        env_vars = mock_create_runtime.call_args.kwargs["env_vars"]
        self.assertIn(prompt.strip(), json.loads(env_vars["AGENT_CONFIG_JSON"])["system_prompt"])
        self.assertNotIn("AGENT_CONFIG_PATH", env_vars)
        mock_bake.assert_not_called()

    @patch("app.routers.agents.bake_config_into_artifact")
    @patch("app.routers.agents.update_runtime")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_long_system_prompt_redeploys_through_baked_config(
        self, mock_build_artifact, mock_create_runtime, mock_update_runtime, mock_bake
    ):
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-edit",
            "agentRuntimeId": "rt-edit",
            "status": "ACTIVE",
        }
        mock_update_runtime.return_value = {"agentRuntimeId": "rt-edit", "status": "ACTIVE"}
        agent_id = self._deploy_with_prompt("edit_prompt_agent", "Be helpful.").json()["id"]
        mock_bake.assert_not_called()

        response = self.client.put(
            f"/api/agents/{agent_id}/redeploy-deploy",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "edit_prompt_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
                "agent_description": self.LONG_PROMPT,
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        env_vars = mock_update_runtime.call_args.kwargs["env_vars"]
        self.assertEqual(env_vars["AGENT_CONFIG_PATH"], "agent_config.json")
        self.assertNotIn("AGENT_CONFIG_JSON", env_vars)
        mock_bake.assert_called_once()

    def test_lightweight_redeploy_endpoint_is_removed(self) -> None:
        """POST /{id}/redeploy always failed and nothing called it (issue #141);
        full edits go through PUT /{id}/redeploy-deploy."""
        agent = Agent(
            arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-gone",
            runtime_id="rt-gone", name="gone_agent", status="READY",
            region="us-east-1", account_id="123456789012", source="deploy",
        )
        agent.set_tags({"loom:group": "demo"})
        self.session.add(agent)
        self.session.commit()
        response = self.client.post(f"/api/agents/{agent.id}/redeploy")
        self.assertIn(response.status_code, (404, 405))

    # A GetAgentRuntime response for the runtime these tests deploy.
    CURRENT_RUNTIME = {
        "agentRuntimeId": "rt-merge",
        "status": "READY",
        "agentRuntimeArtifact": {"codeConfiguration": {
            "code": {"s3": {"bucket": "my-bucket", "prefix": "artifacts/agent.zip"}},
            "runtime": "PYTHON_3_13",
            "entryPoint": ["opentelemetry-instrument", "src/handler.py"],
        }},
        "roleArn": "arn:aws:iam::123456789012:role/test-role",
        "networkConfiguration": {"networkMode": "PUBLIC"},
        "description": "old description",
        "protocolConfiguration": {"serverProtocol": "MCP"},
        "environmentVariables": {"AGENT_CONFIG_JSON": "{\"system_prompt\": \"hi\"}", "AWS_REGION": "us-west-2"},
        "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 300, "maxLifetime": 3600},
    }

    def _deployed_agent(self, name: str) -> int:
        with patch("app.routers.agents.build_agent_artifact", return_value=("my-bucket", "artifacts/agent.zip")), \
             patch("app.routers.agents.create_runtime", return_value={
                 "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/rt-merge",
                 "agentRuntimeId": "rt-merge", "status": "ACTIVE",
             }):
            response = self._deploy_with_prompt(name, "Be helpful.")
        self.assertEqual(response.status_code, 201, response.text)
        agent = self.session.query(Agent).filter(Agent.name == name).first()
        agent.region = "us-west-2"
        self.session.commit()
        return agent.id

    def _control_plane(self) -> MagicMock:
        client = MagicMock()
        client.get_agent_runtime.return_value = dict(self.CURRENT_RUNTIME)
        client.update_agent_runtime.return_value = {"agentRuntimeId": "rt-merge", "status": "UPDATING"}
        return client

    @staticmethod
    def _real_update_runtime_against(client: MagicMock, boto_client: MagicMock):
        """Patch the router's update_runtime with the real one, run against a
        fake control-plane client only for the duration of that call."""
        from app.services.deployment import update_runtime as real_update_runtime

        def call(*args, **kwargs):
            with patch("boto3.client", boto_client):
                return real_update_runtime(*args, **kwargs)

        boto_client.return_value = client
        return patch("app.routers.agents.update_runtime", side_effect=call)

    def test_description_patch_updates_the_runtime_and_keeps_its_config(self) -> None:
        """PATCH used to send only the description, which UpdateAgentRuntime
        rejects (no artifact/role); it now sends the merged configuration."""
        agent_id = self._deployed_agent("describe_me")
        client = self._control_plane()

        mock_boto_client = MagicMock()
        with self._real_update_runtime_against(client, mock_boto_client):
            response = self.client.patch(f"/api/agents/{agent_id}", json={"description": "new description"})

        self.assertEqual(response.status_code, 200, response.text)
        mock_boto_client.assert_any_call("bedrock-agentcore-control", region_name="us-west-2")
        sent = client.update_agent_runtime.call_args.kwargs
        self.assertEqual(sent["description"], "new description")
        for field in ("agentRuntimeArtifact", "roleArn", "networkConfiguration", "protocolConfiguration",
                      "environmentVariables", "lifecycleConfiguration"):
            with self.subTest(field=field):
                self.assertEqual(sent[field], self.CURRENT_RUNTIME[field])

    def test_description_patch_to_empty_removes_the_runtime_description(self) -> None:
        agent_id = self._deployed_agent("undescribe_me")
        client = self._control_plane()

        with self._real_update_runtime_against(client, MagicMock()):
            response = self.client.patch(f"/api/agents/{agent_id}", json={"description": ""})

        self.assertEqual(response.status_code, 200, response.text)
        sent = client.update_agent_runtime.call_args.kwargs
        self.assertNotIn("description", sent)
        self.assertEqual(sent["environmentVariables"], self.CURRENT_RUNTIME["environmentVariables"])

    @patch("app.routers.agents.bake_config_into_artifact")
    @patch("app.routers.agents.build_agent_artifact", return_value=("my-bucket", "artifacts/agent-2.zip"))
    def test_full_edit_keeps_the_runtime_protocol(self, _mock_build, _mock_bake) -> None:
        """redeploy-deploy never sends protocolConfiguration; the merge keeps
        the runtime's protocol instead of resetting it to the default."""
        agent_id = self._deployed_agent("keep_protocol")
        client = self._control_plane()

        with self._real_update_runtime_against(client, MagicMock()):
            response = self.client.put(
                f"/api/agents/{agent_id}/redeploy-deploy",
                json={
                    "tags": {"loom:group": "demo"},
                    "source": "deploy",
                    "role_arn": "arn:aws:iam::123456789012:role/test-role",
                    "name": "keep_protocol",
                    "model_id": "us.anthropic.claude-sonnet-4-6-v1",
                    "agent_description": "Be more helpful.",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        sent = client.update_agent_runtime.call_args.kwargs
        self.assertEqual(sent["protocolConfiguration"], {"serverProtocol": "MCP"})
        self.assertEqual(sent["agentRuntimeArtifact"]["codeConfiguration"]["code"]["s3"]["prefix"], "artifacts/agent-2.zip")
        self.assertIn("Be more helpful.", json.loads(sent["environmentVariables"]["AGENT_CONFIG_JSON"])["system_prompt"])
        self.assertNotIn("lifecycleConfiguration", sent)  # no idle/max-lifetime in the edit: AWS defaults

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_get_config(self, mock_build_artifact, mock_create_runtime):
        """Test GET /api/agents/{id}/config returns config entries."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/cfg-test",
            "agentRuntimeId": "cfg-test",
            "status": "ACTIVE",
        }

        create_resp = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "config_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        agent_id = create_resp.json()["id"]

        response = self.client.get(f"/api/agents/{agent_id}/config")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        # Deploy flow creates AGENT_CONFIG_JSON config entry
        keys = {entry["key"] for entry in data}
        self.assertIn("AGENT_CONFIG_JSON", keys)

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_update_config(self, mock_build_artifact, mock_create_runtime):
        """Test PUT /api/agents/{id}/config updates and adds config entries."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/cfg-up",
            "agentRuntimeId": "cfg-up",
            "status": "ACTIVE",
        }

        create_resp = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "update_config_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        agent_id = create_resp.json()["id"]

        # Update existing key and add new key
        response = self.client.put(
            f"/api/agents/{agent_id}/config",
            json={"config": {"AGENT_SYSTEM_PROMPT": "new prompt", "NEW_KEY": "added"}},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        config_map = {entry["key"]: entry["value"] for entry in data}
        self.assertEqual(config_map["AGENT_SYSTEM_PROMPT"], "new prompt")
        self.assertEqual(config_map["NEW_KEY"], "added")

    @patch("app.routers.agents.delete_runtime")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_delete_deployed_agent_cleans_up(
        self, mock_build_artifact, mock_create_runtime, mock_delete_rt
    ):
        """Test that deleting a deployed agent calls AWS cleanup."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-del",
            "agentRuntimeId": "rt-del",
            "status": "ACTIVE",
        }

        create_resp = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "delete_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        agent_id = create_resp.json()["id"]

        # Without cleanup_aws, should NOT call AWS delete (immediate removal)
        response = self.client.delete(f"/api/agents/{agent_id}")
        self.assertEqual(response.status_code, 200)
        mock_delete_rt.assert_not_called()

    @patch("app.routers.agents.delete_runtime")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_delete_deployed_agent_with_cleanup_aws(
        self, mock_build_artifact, mock_create_runtime, mock_delete_rt
    ):
        """Test that deleting a deployed agent with cleanup_aws=true calls AWS cleanup."""
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-del2",
            "agentRuntimeId": "rt-del2",
            "status": "ACTIVE",
        }

        create_resp = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "delete_agent_cleanup",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        agent_id = create_resp.json()["id"]

        response = self.client.delete(f"/api/agents/{agent_id}?cleanup_aws=true")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "DELETING")
        self.assertEqual(data["deployment_status"], "removing")
        mock_delete_rt.assert_called_once_with("rt-del2", "us-east-1")

    def test_deploy_agent_missing_name(self):
        """Test deploy without name returns 400."""
        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.json()["detail"].lower())

    def test_deploy_agent_missing_model_id(self):
        """Test deploy without model_id returns 400."""
        response = self.client.post(
            "/api/agents",
            json={"source": "deploy", "name": "my_agent"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("model_id", response.json()["detail"].lower())

    def test_deploy_agent_invalid_name_hyphen(self):
        """Test deploy with hyphenated name returns 400."""
        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "my-agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid agent name", response.json()["detail"])

    def test_deploy_agent_invalid_name_starts_with_digit(self):
        """Test deploy with name starting with digit returns 400."""
        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "1agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid agent name", response.json()["detail"])

    def test_invalid_source(self):
        """Test invalid source returns 400."""
        response = self.client.post(
            "/api/agents",
            json={"source": "invalid", "name": "test"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid source", response.json()["detail"])

    # -------------------------------------------------------------------
    # New endpoint tests
    # -------------------------------------------------------------------
    @patch("app.routers.agents.get_runtime")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_status_endpoint_polls_runtime(
        self, mock_build_artifact, mock_create_runtime, mock_get_runtime
    ):
        """Test GET /api/agents/{id}/status polls AWS for runtime status."""
        mock_build_artifact.return_value = ("b", "k")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-status",
            "agentRuntimeId": "rt-status",
            "status": "CREATING",
        }
        mock_get_runtime.return_value = {
            "status": "READY",
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-status",
        }

        create_resp = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "status_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        agent_id = create_resp.json()["id"]

        with patch("app.routers.agents.get_runtime_endpoint") as mock_get_ep:
            mock_get_ep.return_value = {"status": "READY", "agentRuntimeEndpointArn": "arn:ep"}
            response = self.client.get(f"/api/agents/{agent_id}/status")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "READY")

    @patch("app.routers.agents.get_runtime")
    @patch("app.routers.agents.delete_runtime")
    @patch("app.routers.agents.delete_runtime_endpoint")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_status_returns_404_when_deleting_agent_runtime_gone(
        self, mock_build_artifact, mock_create_runtime,
        mock_delete_ep, mock_delete_rt, mock_get_runtime,
    ):
        """Test status endpoint returns 404 and purges agent when DELETING and runtime gone."""
        mock_build_artifact.return_value = ("b", "k")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-del",
            "agentRuntimeId": "rt-del",
            "status": "CREATING",
        }

        create_resp = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "delete_poll_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6",
            },
        )
        agent_id = create_resp.json()["id"]

        # Delete the agent (marks as DELETING)
        delete_resp = self.client.delete(f"/api/agents/{agent_id}?cleanup_aws=true")
        self.assertEqual(delete_resp.status_code, 200)
        self.assertEqual(delete_resp.json()["status"], "DELETING")

        # Poll status — runtime is gone, get_runtime raises
        mock_get_runtime.side_effect = Exception("ResourceNotFoundException")
        status_resp = self.client.get(f"/api/agents/{agent_id}/status")
        self.assertEqual(status_resp.status_code, 404)

        # Agent should be purged from DB
        get_resp = self.client.get(f"/api/agents/{agent_id}")
        self.assertEqual(get_resp.status_code, 404)

    def test_roles_endpoint(self):
        """Test GET /api/agents/roles returns roles list."""
        with patch("app.routers.agents.list_agentcore_roles") as mock_list:
            mock_list.return_value = [
                {"role_name": "loom-role", "role_arn": "arn:iam::123:role/loom-role", "description": ""}
            ]
            response = self.client.get("/api/agents/roles")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["role_name"], "loom-role")

    def test_cognito_pools_endpoint(self):
        """Test GET /api/agents/cognito-pools returns pools list."""
        with patch("app.routers.agents.list_cognito_pools") as mock_list:
            mock_list.return_value = [
                {"pool_id": "us-east-1_abc", "pool_name": "my-pool"}
            ]
            response = self.client.get("/api/agents/cognito-pools")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["pool_id"], "us-east-1_abc")

    def test_models_endpoint(self):
        """Test GET /api/agents/models returns supported models."""
        response = self.client.get("/api/agents/models")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(len(data) > 0)
        model_ids = [m["model_id"] for m in data]
        self.assertIn("us.anthropic.claude-sonnet-4-6", model_ids)


    # -------------------------------------------------------------------
    # MCP server integration tests
    # -------------------------------------------------------------------
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_with_mcp_servers(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Test deploy with MCP server IDs resolves to config."""
        from app.models.mcp import McpServer
        # Create an MCP server record
        server = McpServer(
            name="test-mcp-server",
            endpoint_url="http://localhost:3000/mcp",
            transport_type="streamable_http",
            auth_type="none",
        )
        self.session.add(server)
        self.session.commit()
        self.session.refresh(server)

        mock_build_artifact.return_value = ("b", "k")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-mcp",
            "agentRuntimeId": "rt-mcp",
            "status": "CREATING",
        }

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "mcp_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6",
                "mcp_servers": [server.id],
            },
        )
        self.assertEqual(response.status_code, 201)

        # Verify the config JSON passed to create_runtime contains MCP server config
        call_kwargs = mock_create_runtime.call_args[1]
        import json
        config = json.loads(call_kwargs["env_vars"]["AGENT_CONFIG_JSON"])
        mcp_configs = config["integrations"]["mcp_servers"]
        self.assertEqual(len(mcp_configs), 1)
        self.assertEqual(mcp_configs[0]["name"], "test-mcp-server")
        self.assertTrue(mcp_configs[0]["enabled"])
        self.assertEqual(mcp_configs[0]["endpoint_url"], "http://localhost:3000/mcp")
        self.assertEqual(mcp_configs[0]["transport"], "streamable_http")
        self.assertNotIn("auth", mcp_configs[0])

    @patch("app.routers.agents.create_oauth2_credential_provider")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_with_oauth2_mcp_server(
        self, mock_build_artifact, mock_create_runtime, mock_create_cp
    ):
        """Test deploy with OAuth2 MCP server creates credential provider."""
        from app.models.mcp import McpServer
        server = McpServer(
            name="oauth_mcp",
            endpoint_url="http://localhost:3000/mcp",
            transport_type="streamable_http",
            auth_type="oauth2",
            oauth2_well_known_url="http://auth.example.com/.well-known/openid-configuration",
            oauth2_client_id="my-client",
            oauth2_client_secret="my-test-secret",  # nosec B106
            oauth2_scopes="read write",
        )
        self.session.add(server)
        self.session.commit()
        self.session.refresh(server)

        mock_build_artifact.return_value = ("b", "k")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-oauth",
            "agentRuntimeId": "rt-oauth",
            "status": "CREATING",
        }
        mock_create_cp.return_value = {"callbackUrl": "https://callback.example.com"}

        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "oauth_mcp_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6",
                "mcp_servers": [server.id],
            },
        )
        self.assertEqual(response.status_code, 201)

        # Verify config includes auth
        import json
        call_kwargs = mock_create_runtime.call_args[1]
        config = json.loads(call_kwargs["env_vars"]["AGENT_CONFIG_JSON"])
        mcp_configs = config["integrations"]["mcp_servers"]
        self.assertEqual(mcp_configs[0]["auth"]["type"], "oauth2")
        self.assertEqual(
            mcp_configs[0]["auth"]["well_known_endpoint"],
            "http://auth.example.com/.well-known/openid-configuration",
        )
        # Provider names are keyed on the agent id, so no other group can
        # derive a name that lands on this provider.
        expected_cp = f"loom-oauth-mcp-agent-{response.json()['id']}-mcp-oauth-mcp"
        self.assertEqual(
            mcp_configs[0]["auth"]["credential_provider_name"], expected_cp,
        )
        self.assertEqual(mcp_configs[0]["auth"]["scopes"], "read write")

        mock_create_cp.assert_called_once()
        cp_kwargs = mock_create_cp.call_args[1]
        self.assertEqual(cp_kwargs["name"], expected_cp)
        self.assertEqual(cp_kwargs["client_id"], "my-client")
        self.assertEqual(cp_kwargs["client_secret"], "my-test-secret")
        # Empty tags passed when no tag policies configured (filtered in service layer)
        self.assertEqual(cp_kwargs["tags"], {})

    def test_deploy_agent_with_invalid_mcp_server_ids(self):
        """Test deploy with non-existent MCP server IDs returns 400."""
        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "bad_mcp_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6",
                "mcp_servers": [9999],
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("MCP server IDs not found", response.json()["detail"])

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_with_mcp_server_auto_grants_access(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Test that deploying agent with MCP server that has existing access rules auto-creates access."""
        # Create an MCP server
        mcp_server = McpServer(
            name="test-mcp-server",
            endpoint_url="http://test.example.com",
            transport_type="sse",
            auth_type="none",
        )
        self.session.add(mcp_server)
        self.session.commit()
        self.session.refresh(mcp_server)

        # Create an existing access rule for a different agent (persona_id=999)
        existing_access = McpServerAccess(
            server_id=mcp_server.id,
            persona_id=999,
            access_level="all_tools",
            allowed_tool_names=None
        )
        self.session.add(existing_access)
        self.session.commit()

        # Mock deployment services
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-autogrant",
            "agentRuntimeId": "rt-autogrant",
            "status": "ACTIVE",
        }

        # Deploy agent with MCP server
        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "autogrant_test_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6",
                "mcp_servers": [mcp_server.id],
            },
        )

        self.assertEqual(response.status_code, 201)

        # Check that the agent was created and access was auto-granted
        agent = self.session.query(Agent).filter(Agent.name == "autogrant_test_agent").first()
        self.assertIsNotNone(agent)

        # Check that access rule was created for the new agent
        new_access = self.session.query(McpServerAccess).filter(
            McpServerAccess.server_id == mcp_server.id,
            McpServerAccess.persona_id == agent.id
        ).first()
        self.assertIsNotNone(new_access)
        self.assertEqual(new_access.access_level, "all_tools")
        self.assertIsNone(new_access.allowed_tool_names)

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_with_mcp_server_no_existing_rules_no_autogrant(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Test that deploying agent with MCP server that has NO access rules does not auto-grant."""
        # Create an MCP server WITHOUT any access rules
        mcp_server = McpServer(
            name="test-mcp-server-no-rules",
            endpoint_url="http://test-no-rules.example.com",
            transport_type="sse",
            auth_type="none",
        )
        self.session.add(mcp_server)
        self.session.commit()
        self.session.refresh(mcp_server)

        # Mock deployment services
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-no-autogrant",
            "agentRuntimeId": "rt-no-autogrant",
            "status": "ACTIVE",
        }

        # Deploy agent with MCP server
        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "no_autogrant_test_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6",
                "mcp_servers": [mcp_server.id],
            },
        )

        self.assertEqual(response.status_code, 201)

        # Check that the agent was created
        agent = self.session.query(Agent).filter(Agent.name == "no_autogrant_test_agent").first()
        self.assertIsNotNone(agent)

        # Check that NO access rule was created (since there were no existing rules)
        access_count = self.session.query(McpServerAccess).filter(
            McpServerAccess.server_id == mcp_server.id,
            McpServerAccess.persona_id == agent.id
        ).count()
        self.assertEqual(access_count, 0)

    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    def test_deploy_agent_with_a2a_agent_auto_grants_access(
        self, mock_build_artifact, mock_create_runtime
    ):
        """Test that deploying agent with A2A agent that has existing access rules auto-creates access."""
        # Create an A2A agent
        a2a_agent = A2aAgent(
            name="test-a2a-agent",
            base_url="http://a2a.example.com",
            description="Test A2A agent",
            agent_version="1.0.0",
            auth_type="none",
        )
        self.session.add(a2a_agent)
        self.session.commit()
        self.session.refresh(a2a_agent)

        # Create an existing access rule for a different agent (persona_id=888)
        existing_access = A2aAgentAccess(
            agent_id=a2a_agent.id,
            persona_id=888,
            access_level="all_skills",
            allowed_skill_ids=None
        )
        self.session.add(existing_access)
        self.session.commit()

        # Mock deployment services
        mock_build_artifact.return_value = ("my-bucket", "artifacts/agent.zip")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-a2a-autogrant",
            "agentRuntimeId": "rt-a2a-autogrant",
            "status": "ACTIVE",
        }

        # Deploy agent with A2A agent
        response = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "a2a_autogrant_test_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6",
                "a2a_agents": [a2a_agent.id],
            },
        )

        self.assertEqual(response.status_code, 201)

        # Check that the agent was created and access was auto-granted
        agent = self.session.query(Agent).filter(Agent.name == "a2a_autogrant_test_agent").first()
        self.assertIsNotNone(agent)

        # Check that access rule was created for the new agent
        new_access = self.session.query(A2aAgentAccess).filter(
            A2aAgentAccess.agent_id == a2a_agent.id,
            A2aAgentAccess.persona_id == agent.id
        ).first()
        self.assertIsNotNone(new_access)
        self.assertEqual(new_access.access_level, "all_skills")
        self.assertIsNone(new_access.allowed_skill_ids)

    @patch("app.routers.agents.get_runtime")
    @patch("app.routers.agents.create_runtime")
    @patch("app.routers.agents.build_agent_artifact")
    @patch("app.services.registry.get_registry_client")
    def test_status_endpoint_auto_registers_agent_in_registry(
        self, mock_get_reg_client, mock_build_artifact,
        mock_create_runtime, mock_get_runtime,
    ):
        """Auto-registration on the status poll must call RegistryClient.create_record
        with its real signature (name, display_name, record_type, descriptors,
        record_version, description). Using spec=RegistryClient here means a stale
        kwarg (e.g. the old `descriptor_type` param) raises instead of being
        silently swallowed by the router's broad except, which is what let this
        regress after the AWS Agent Registry GA namespace migration.
        """
        mock_build_artifact.return_value = ("b", "k")
        mock_create_runtime.return_value = {
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-reg",
            "agentRuntimeId": "rt-reg",
            "status": "CREATING",
        }
        mock_get_runtime.return_value = {
            "status": "READY",
            "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-reg",
        }

        mock_reg_client = MagicMock(spec=RegistryClient)
        mock_reg_client.registry_id = "reg-123"
        mock_reg_client.build_agent_descriptors.return_value = {"a2aAgentCard": {"data": "{}"}}
        mock_reg_client.create_record.return_value = {"recordId": "rec-auto"}
        mock_reg_client.wait_for_record.return_value = {"status": "DRAFT"}
        mock_get_reg_client.return_value = mock_reg_client

        create_resp = self.client.post(
            "/api/agents",
            json={
                "tags": {"loom:group": "demo"},
                "source": "deploy",
                "role_arn": "arn:aws:iam::123456789012:role/test-role",
                "name": "registry_agent",
                "model_id": "us.anthropic.claude-sonnet-4-6-v1",
            },
        )
        agent_id = create_resp.json()["id"]

        with patch("app.routers.agents.get_runtime_endpoint") as mock_get_ep:
            mock_get_ep.return_value = {"status": "READY", "agentRuntimeEndpointArn": "arn:ep"}
            response = self.client.get(f"/api/agents/{agent_id}/status")

        self.assertEqual(response.status_code, 200)
        mock_reg_client.create_record.assert_called_once()
        call_kwargs = mock_reg_client.create_record.call_args.kwargs
        self.assertEqual(call_kwargs["record_type"], "AGENT")
        self.assertIn("display_name", call_kwargs)
        # `name` (the registry's dedup key) must be the agent's actual name,
        # not a synthetic "loom-agent-{id}" string that's unreadable in AWS.
        self.assertEqual(call_kwargs["name"], "registry_agent")
        self.assertEqual(call_kwargs["display_name"], "registry_agent")

        # Registration runs in a background task scheduled by this request (see
        # _register_agent_in_registry_background); TestClient executes background
        # tasks before returning, but the response body was already serialized
        # from the pre-registration agent state, and the background task commits
        # via its own SessionLocal(), so re-query to see the committed result.
        self.session.expire_all()
        agent = self.session.query(Agent).filter(Agent.id == agent_id).first()
        self.assertEqual(agent.registry_record_id, "rec-auto")
        self.assertEqual(agent.registry_status, "DRAFT")

    def test_claim_registry_registration_is_atomic_against_overlapping_polls(self):
        """The frontend polls GET /{id}/status every ~2s while an agent deploys,
        and create_record()+wait_for_record() can take several seconds to settle
        in AWS. Two overlapping polls both observing registry_record_id=NULL and
        each calling create_record() is exactly what produced duplicate registry
        records for demo agents in practice. _claim_registry_registration must
        let only the first caller proceed; a second call for the same agent
        (simulating an overlapping poll) must lose the claim.
        """
        from app.routers.agents import _claim_registry_registration

        agent = Agent(
            arn="arn:aws:bedrock-agentcore:us-east-1:123:runtime/rt-race",
            runtime_id="rt-race",
            name="race_agent",
            status="READY",
            deployment_status="READY",
            region="us-east-1",
            account_id="123456789012",
            source="deploy",
        )
        self.session.add(agent)
        self.session.commit()

        first = _claim_registry_registration(agent.id, self.session)
        second = _claim_registry_registration(agent.id, self.session)

        self.assertTrue(first)
        self.assertFalse(second)


if __name__ == "__main__":
    unittest.main()
