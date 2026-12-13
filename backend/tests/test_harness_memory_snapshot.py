"""Harness deploys must pass bound memory through whether or not a code
interpreter role is set.

The memory snapshot was built inside the `if request.code_interpreter_role_id:`
branch on both harness create and harness redeploy. So a harness with memory
and no code interpreter role was deployed without its memory, and one with a
code interpreter role but no memory failed with a NameError (500), because the
snapshot read a list that is only assigned when memory_ids is set.
"""
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.dependencies.auth import UserInfo, derive_scopes, get_current_user
from app.main import app
from app.models.agent import Agent
from app.models.managed_role import ManagedRole
from app.models.memory import Memory

EXEC_ROLE = "arn:aws:iam::123456789012:role/demo-exec"


class TestHarnessMemorySnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=cls.engine)
        cls.Session = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

    def setUp(self) -> None:
        self.db = self.Session()
        app.dependency_overrides[get_db] = lambda: self.db
        user = UserInfo(sub="s", username="u@example.com", groups=["t-admin", "g-admins-demo"],
                        scopes=derive_scopes(["t-admin", "g-admins-demo"]))
        app.dependency_overrides[get_current_user] = lambda: user
        self.client = TestClient(app)

        self.memory = Memory(
            name="demo-memory", memory_id="mem-demo",
            arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:memory/demo",
            status="ACTIVE", region="us-east-1", account_id="123456789012", event_expiry_duration=90,
        )
        exec_role = ManagedRole(role_name="demo-exec", role_type="agent", role_arn=EXEC_ROLE)
        self.ci_role = ManagedRole(role_name="demo-ci", role_type="code_interpreter",
                                   role_arn="arn:aws:iam::123456789012:role/demo-ci")
        for row in (self.memory, exec_role, self.ci_role):
            row.set_tags({"loom:group": "demo"})
            self.db.add(row)
        self.db.commit()
        for row in (self.memory, self.ci_role):
            self.db.refresh(row)

    def tearDown(self) -> None:
        self.db.rollback()
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        app.dependency_overrides.clear()

    def _create(self, **extra) -> tuple[int, dict]:
        payload = {
            "source": "harness", "name": "demo_harness", "model_id": "us.anthropic.claude-sonnet-4-6",
            "tags": {"loom:group": "demo"}, "role_arn": EXEC_ROLE,
        }
        payload.update(extra)
        with patch("app.routers.agents._deploy_harness_background") as bg:
            resp = self.client.post("/api/agents", json=payload)
        return resp.status_code, (bg.call_args.kwargs if bg.called else {})

    def _redeploy(self, **extra) -> tuple[int, dict]:
        agent = Agent(
            arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/h", runtime_id="h",
            name="demo_harness", status="READY", region="us-east-1", account_id="123456789012",
            source="harness", harness_id="h-1", execution_role_arn=EXEC_ROLE,
        )
        agent.set_tags({"loom:group": "demo"})
        self.db.add(agent)
        self.db.commit()
        payload = {
            "source": "harness", "name": "demo_harness", "model_id": "us.anthropic.claude-sonnet-4-6",
            "role_arn": EXEC_ROLE,
        }
        payload.update(extra)
        with patch("app.routers.agents._update_harness_background") as bg:
            resp = self.client.put(f"/api/agents/{agent.id}/redeploy-harness", json=payload)
        return resp.status_code, (bg.call_args.kwargs if bg.called else {})

    def test_create_passes_memory_without_a_code_interpreter_role(self) -> None:
        code, kwargs = self._create(memory_ids=[self.memory.id])
        self.assertEqual(code, 201)
        self.assertEqual([m["memory_id"] for m in kwargs["memory_snapshots"]], ["mem-demo"])

    def test_create_with_code_interpreter_role_and_no_memory_does_not_crash(self) -> None:
        code, kwargs = self._create(code_interpreter_role_id=self.ci_role.id)
        self.assertEqual(code, 201)
        self.assertEqual(kwargs["memory_snapshots"], [])

    def test_redeploy_passes_memory_without_a_code_interpreter_role(self) -> None:
        code, kwargs = self._redeploy(memory_ids=[self.memory.id])
        self.assertLess(code, 300)
        self.assertEqual([m["memory_id"] for m in kwargs["memory_snapshots"]], ["mem-demo"])

    def test_redeploy_with_code_interpreter_role_and_no_memory_does_not_crash(self) -> None:
        code, kwargs = self._redeploy(code_interpreter_role_id=self.ci_role.id)
        self.assertLess(code, 300)
        self.assertEqual(kwargs["memory_snapshots"], [])


if __name__ == "__main__":
    unittest.main()
