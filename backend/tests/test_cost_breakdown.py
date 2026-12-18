"""Tests for cost attribution by agent, user, group and day (issue #21)."""
import json
import unittest
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.dependencies.auth import UserInfo, derive_scopes, get_current_user
from app.main import app
from app.models.agent import Agent
from app.models.invocation import Invocation
from app.models.session import InvocationSession
from app.services.cost_breakdown import derive_costs, reported_groups


def _user(username: str, groups: list[str]) -> UserInfo:
    return UserInfo(sub=username, username=username, groups=groups, scopes=derive_scopes(groups))


SUPER = _user("root", ["t-admin", "g-admins-super"])
DEMO_ADMIN = _user("demo-admin", ["t-admin", "g-admins-demo"])
ALICE = _user("alice", ["t-user", "g-users-demo"])


class _BreakdownCase(unittest.TestCase):
    """Three agents, five sessions, a spread of users, groups and days."""

    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                                    poolclass=StaticPool)
        Base.metadata.create_all(bind=self.engine)
        self.db = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)()

        def override_db():
            yield self.db

        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app)
        self.caller = SUPER
        app.dependency_overrides[get_current_user] = lambda: self.caller

        self.demo = self._agent("demo-agent", "demo")
        self.test = self._agent("test-agent", "test")
        self.untagged = self._agent("untagged-agent", None)
        now = datetime.utcnow()
        self._session("s1", self.demo, "alice", ["t-user", "g-users-demo"])
        self._session("s2", self.test, "bob", ["t-user", "g-users-demo", "g-users-test"])
        self._session("s3", self.demo, None, None)
        self._session("s4", self.untagged, "carol", ["t-user", "g-users-strategics"])
        self._session("s5", self.demo, "alice", ["t-user", "g-users-demo"])
        self._invocation("s1", "i1", 0.10, now - timedelta(days=1), tokens=100)
        self._invocation("s1", "i2", 0.20, now - timedelta(days=2), tokens=200)
        self._invocation("s2", "i3", 0.40, now - timedelta(days=1), tokens=400)
        self._invocation("s3", "i4", 0.80, now - timedelta(days=3), tokens=800)
        self._invocation("s4", "i5", 1.60, now - timedelta(days=1), tokens=1600)
        self._invocation("s5", "i6", 3.20, now - timedelta(days=40), tokens=3200)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)

    def _agent(self, name: str, group: str | None) -> Agent:
        agent = Agent(arn=f"arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/{name}",
                      runtime_id=name, name=name, region="us-east-1", account_id="123456789012")
        agent.set_tags({"loom:group": group} if group else {})
        self.db.add(agent)
        self.db.commit()
        return agent

    def _session(self, sid: str, agent: Agent, user_id: str | None, groups: list[str] | None) -> None:
        self.db.add(InvocationSession(agent_id=agent.id, session_id=sid, qualifier="DEFAULT", status="complete",
                                      created_at=datetime.utcnow(), user_id=user_id,
                                      groups=json.dumps(groups) if groups is not None else None))
        self.db.commit()

    def _invocation(self, sid: str, iid: str, cost: float, when: datetime, tokens: int) -> None:
        self.db.add(Invocation(session_id=sid, invocation_id=iid, status="complete", created_at=when,
                               input_tokens=tokens, output_tokens=tokens // 2, cache_read_input_tokens=10,
                               estimated_cost=cost, client_duration_ms=60_000.0, stm_cost=0.001))
        self.db.commit()

    def _get(self, **params) -> dict:
        response = self.client.get("/api/dashboard/costs/breakdown", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _rows(self, data: dict) -> dict[str, dict]:
        return {row["label"]: row for row in data["rows"]}


class TestDimensions(_BreakdownCase):
    def test_agent_rows_match_the_cost_dashboard(self) -> None:
        breakdown = self._get(dimension="agent", days=30)
        dashboard = self.client.get("/api/dashboard/costs", params={"days": 30}).json()
        totals = breakdown["totals"]
        for key in ("total_invocations", "total_input_tokens", "total_output_tokens",
                    "total_cache_read_input_tokens", "total_estimated_cost", "total_compute_cpu_cost",
                    "total_compute_memory_cost", "total_stm_cost"):
            self.assertAlmostEqual(totals[key], dashboard[key], places=5, msg=key)
        by_agent = {a["agent_name"]: a for a in dashboard["agents"]}
        for row in breakdown["rows"]:
            self.assertAlmostEqual(row["total_estimated_cost"], by_agent[row["label"]]["total_estimated_cost"], places=6)

    def test_rows_add_up_to_the_totals(self) -> None:
        for dimension in ("agent", "user", "agent_group", "day"):
            data = self._get(dimension=dimension, days=30)
            self.assertFalse(data["rows_overlap"])
            self.assertEqual(sum(r["total_invocations"] for r in data["rows"]),
                             data["totals"]["total_invocations"], dimension)
            self.assertAlmostEqual(sum(r["total_cost"] for r in data["rows"]), data["totals"]["total_cost"],
                                   places=5, msg=dimension)

    def test_user_without_id_is_unattributed(self) -> None:
        rows = self._rows(self._get(dimension="user", days=30))
        self.assertEqual(set(rows), {"alice", "bob", "carol", "Unattributed"})
        self.assertEqual(rows["Unattributed"]["key"], "")
        self.assertAlmostEqual(rows["Unattributed"]["total_estimated_cost"], 0.80)
        self.assertAlmostEqual(rows["alice"]["total_estimated_cost"], 0.30)  # the 40-day-old one is outside

    def test_idp_groups_overlap_and_skip_type_groups(self) -> None:
        data = self._get(dimension="idp_group", days=30)
        rows = self._rows(data)
        self.assertTrue(data["rows_overlap"])
        self.assertEqual(set(rows), {"g-users-demo", "g-users-test", "g-users-strategics", "Unattributed"})
        # bob's session counts in both of his groups.
        self.assertAlmostEqual(rows["g-users-demo"]["total_estimated_cost"], 0.70)
        self.assertAlmostEqual(rows["g-users-test"]["total_estimated_cost"], 0.40)
        self.assertGreater(sum(r["total_cost"] for r in data["rows"]), data["totals"]["total_cost"])

    def test_agent_groups_label_untagged_agents(self) -> None:
        rows = self._rows(self._get(dimension="agent_group", days=30))
        self.assertEqual(set(rows), {"demo", "test", "Untagged"})
        self.assertAlmostEqual(rows["demo"]["total_estimated_cost"], 1.10)

    def test_days_are_in_order(self) -> None:
        keys = [r["key"] for r in self._get(dimension="day", days=0)["rows"]]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), 4)

    def test_cost_fields_use_the_dashboard_formula(self) -> None:
        pricing = {"default_vcpu": 1, "cpu_per_vcpu_hour": 0.1, "default_memory_gb": 0.5, "memory_per_gb_hour": 0.01}
        derived = derive_costs({"invocations": 2, "duration_ms": 3_600_000, "estimated_cost": 1.0,
                                "idle_memory_cost": 0.5, "stm_cost": 0.25}, cpu_factor=0.25, pricing=pricing)
        self.assertAlmostEqual(derived["total_compute_cpu_cost"], 0.025)
        self.assertAlmostEqual(derived["runtime_cost"], 0.025 + 0.005 + 0.5)
        self.assertAlmostEqual(derived["total_cost"], 1.0 + 0.53 + 0.25)
        self.assertAlmostEqual(derived["avg_cost_per_invocation"], 1.78 / 2)

    def test_unknown_dimension_is_rejected(self) -> None:
        response = self.client.get("/api/dashboard/costs/breakdown", params={"dimension": "model"})
        self.assertEqual(response.status_code, 422)


class TestFilters(_BreakdownCase):
    def test_filters_combine(self) -> None:
        data = self._get(dimension="user", days=30, agent_id=[self.demo.id, self.test.id], user_id=["alice", "bob"])
        self.assertEqual(set(self._rows(data)), {"alice", "bob"})
        data = self._get(dimension="user", days=30, agent_id=[self.demo.id], user_id=["bob"])
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["totals"]["total_invocations"], 0)

    def test_empty_user_filter_selects_unattributed(self) -> None:
        data = self._get(dimension="agent", days=30, user_id=[""])
        self.assertEqual(data["totals"]["total_invocations"], 1)

    def test_idp_and_agent_group_filters(self) -> None:
        data = self._get(dimension="user", days=30, idp_group=["g-users-test"])
        self.assertEqual(set(self._rows(data)), {"bob"})
        data = self._get(dimension="user", days=30, agent_group=["demo"])
        self.assertEqual(set(self._rows(data)), {"alice", "Unattributed"})
        data = self._get(dimension="user", days=30, agent_group=["nope"])
        self.assertEqual(data["rows"], [])

    def test_deleted_agent_filter_returns_nothing(self) -> None:
        self.assertEqual(self._get(dimension="agent", agent_id=[99999])["rows"], [])

    def test_facets_list_the_unfiltered_choices(self) -> None:
        facets = self._get(dimension="agent", days=30, user_id=["alice"])["facets"]
        self.assertEqual({a["name"] for a in facets["agents"]}, {"demo-agent", "test-agent", "untagged-agent"})
        self.assertEqual(facets["users"], ["alice", "bob", "carol"])
        self.assertEqual(facets["idp_groups"], ["g-users-demo", "g-users-strategics", "g-users-test"])
        self.assertEqual(facets["agent_groups"], ["demo", "test"])

    def test_too_many_filter_values_are_rejected(self) -> None:
        response = self.client.get("/api/dashboard/costs/breakdown", params={"user_id": [f"u{i}" for i in range(101)]})
        self.assertEqual(response.status_code, 422)


class TestVisibility(_BreakdownCase):
    def test_group_admin_sees_only_their_agents(self) -> None:
        self.caller = DEMO_ADMIN
        data = self._get(dimension="agent", days=30)
        self.assertEqual(data["scope"], "group")
        self.assertEqual(set(self._rows(data)), {"demo-agent"})

    def test_group_admin_sees_other_groups_folded(self) -> None:
        self.caller = DEMO_ADMIN
        self._session("s6", self.demo, "dave", ["t-user", "g-users-demo", "g-users-secret"])
        self._invocation("s6", "i7", 0.05, datetime.utcnow(), tokens=5)
        data = self._get(dimension="idp_group", days=30)
        self.assertEqual(set(self._rows(data)), {"g-users-demo", "Other groups", "Unattributed"})
        self.assertNotIn("g-users-secret", data["facets"]["idp_groups"])

    def test_group_admin_cannot_filter_by_a_hidden_group(self) -> None:
        self.caller = DEMO_ADMIN
        response = self.client.get("/api/dashboard/costs/breakdown", params={"idp_group": ["g-users-test"]})
        self.assertEqual(response.status_code, 403)

    def test_user_without_costs_read_sees_only_their_own_usage(self) -> None:
        self.caller = ALICE
        data = self._get(dimension="agent", days=30, user_id=["bob"], agent_group=["test"])
        self.assertEqual(data["scope"], "self")
        self.assertEqual(set(self._rows(data)), {"demo-agent"})
        self.assertAlmostEqual(data["totals"]["total_estimated_cost"], 0.30)
        self.assertEqual(set(data["facets"]), {"agents"})

    def test_user_without_costs_read_cannot_break_down_by_user_or_group(self) -> None:
        self.caller = ALICE
        for dimension in ("user", "idp_group", "agent_group"):
            response = self.client.get("/api/dashboard/costs/breakdown", params={"dimension": dimension})
            self.assertEqual(response.status_code, 403, dimension)


class TestHardening(_BreakdownCase):
    def test_caller_with_no_username_sees_nothing(self) -> None:
        # Two nameless callers must not see each other's usage.
        self._session("s_blank", self.demo, "", ["t-user", "g-users-demo"])
        self._invocation("s_blank", "i_blank", 9.0, datetime.utcnow(), tokens=1)
        self.caller = _user("", ["t-user", "g-users-demo"])
        data = self._get(dimension="agent", days=30)
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["totals"]["total_invocations"], 0)

    def test_own_usage_needs_the_invoke_scope(self) -> None:
        self.caller = _user("sec", ["t-admin", "g-admins-security"])
        response = self.client.get("/api/dashboard/costs/breakdown", params={"days": 30})
        self.assertEqual(response.status_code, 403)

    def test_own_usage_range_is_bounded(self) -> None:
        self.caller = ALICE
        for days in (0, 91):
            response = self.client.get("/api/dashboard/costs/breakdown", params={"days": days})
            self.assertEqual(response.status_code, 422, days)
        self.assertEqual(self._get(days=90)["scope"], "self")

    def test_admins_can_still_query_all_time(self) -> None:
        self.assertEqual(self._get(days=0)["scope"], "all")

    def test_filter_values_are_length_capped(self) -> None:
        response = self.client.get("/api/dashboard/costs/breakdown", params={"idp_group": ["g" * 257]})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self._get(idp_group=["g" * 256])["rows"], [])

    def test_like_wildcards_in_filters_match_literally(self) -> None:
        self.assertEqual(self._get(dimension="user", days=30, idp_group=["%"])["rows"], [])
        self.assertEqual(self._get(dimension="user", days=30, idp_group=["g-users-dem_"])["rows"], [])


class TestReportedGroups(unittest.TestCase):
    def test_parses_and_skips_type_groups(self) -> None:
        self.assertEqual(reported_groups('["t-user", "g-users-demo"]'), ["g-users-demo"])
        self.assertEqual(reported_groups(None), [])
        self.assertEqual(reported_groups("not json"), [])
        self.assertEqual(reported_groups('{"a": 1}'), [])


if __name__ == "__main__":
    unittest.main()
