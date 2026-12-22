"""The throttle tier of usage limits (issue #154): rate counting, Retry-After,
precedence and validation."""
import json
import unittest
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.dependencies.auth import UserInfo, get_current_user
from app.main import app
from app.models.agent import Agent
from app.models.invocation import Invocation
from app.models.session import InvocationSession
from app.models.usage_limit import UsageLimit
from app.services.model_catalog import get_model_family
from app.services.usage_limits import (
    MAX_THROTTLE_CALLS,
    check_usage_limits,
    recent_calls,
    throttle_error,
)

SONNET = "anthropic.claude-sonnet-4-6"
HAIKU = "anthropic.claude-haiku-4-5"


class _DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                                    poolclass=StaticPool)
        Base.metadata.create_all(bind=self.engine)
        self.db = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)()
        self.agent = Agent(arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/t", runtime_id="t",
                           name="t", status="READY", region="us-east-1", account_id="123456789012")
        self.db.add(self.agent)
        self.db.commit()
        self.now = datetime.utcnow()
        self._sessions: set[str] = set()
        self._count = 0

    def tearDown(self) -> None:
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)

    def _call(self, user: str = "alice", groups: list[str] | None = None, seconds_ago: float = 0,
              model_id: str = SONNET, tokens: int = 0, usage_source: str | None = "agent_reported",
              status: str = "complete") -> None:
        session_id = f"s-{user}-{json.dumps(groups or [])}"
        if session_id not in self._sessions:
            self.db.add(InvocationSession(agent_id=self.agent.id, session_id=session_id, qualifier="DEFAULT",
                                          status="complete", created_at=self.now, user_id=user,
                                          groups=json.dumps(groups or [])))
            self._sessions.add(session_id)
        self._count += 1
        self.db.add(Invocation(session_id=session_id, invocation_id=f"i{self._count}", status=status,
                               prompt_text="p", model_id=model_id, model_family=get_model_family(model_id),
                               input_tokens=tokens, usage_source=usage_source,
                               created_at=self.now - timedelta(seconds=seconds_ago)))
        self.db.commit()

    def _limit(self, name: str = "Rate", scope: dict | None = None, target: dict | None = None,
               threshold: float = 10, enforcement: str = "throttle", max_calls: int | None = 2,
               per: str | None = "minute") -> UsageLimit:
        limit = UsageLimit(name=name, scope=json.dumps(scope or {"type": "user", "username": "alice"}),
                           target=json.dumps(target or {"type": "all"}), measure="tokens", threshold=threshold,
                           window="daily", enforcement=enforcement,
                           max_calls=max_calls if enforcement == "throttle" else None,
                           per=per if enforcement == "throttle" else None)
        self.db.add(limit)
        self.db.commit()
        return limit


class TestThrottleDecision(_DbCase):
    def test_under_the_threshold_nothing_applies(self) -> None:
        self._limit()
        self._call(tokens=5, seconds_ago=10)
        self._call(seconds_ago=5)
        decision = check_usage_limits(self.db, "alice", [], SONNET)
        self.assertIsNone(decision.enforcement)
        self.assertFalse(decision.throttle_active)
        self.assertEqual(decision.warnings, [])

    def test_over_the_threshold_and_under_the_rate_goes_ahead_with_a_warning(self) -> None:
        self._limit(max_calls=3)
        self._call(tokens=50, seconds_ago=10)
        decision = check_usage_limits(self.db, "alice", [], SONNET)
        self.assertIsNone(decision.enforcement)
        self.assertTrue(decision.throttle_active)
        self.assertTrue(decision.warnings[0].endswith("throttled to 3 calls per minute"))
        # No call count: for a group limit it would reveal the group's calls.
        self.assertNotIn("so far", decision.warnings[0])

    def test_at_the_rate_the_call_is_rejected_until_the_oldest_leaves(self) -> None:
        self._limit(max_calls=2)
        self._call(tokens=50, seconds_ago=50)
        self._call(seconds_ago=20)
        decision = check_usage_limits(self.db, "alice", [], SONNET)
        self.assertEqual(decision.enforcement, "throttle")
        self.assertIn(decision.retry_after, (10, 11))
        self.assertIn("throttled to 2 calls per minute", decision.block_message())
        self.assertIn(f"Retry in {decision.retry_after} seconds", decision.block_message())

    def test_retry_after_waits_for_enough_calls_to_leave(self) -> None:
        limit = self._limit(max_calls=2)
        for ago in (55, 40, 30, 5):
            self._call(tokens=50, seconds_ago=ago)
        # Four in the window: three must leave for a fifth to fit under 2,
        # so the wait is for the third oldest (30s ago -> 30s).
        count, retry_after = recent_calls(self.db, limit, self.now)
        self.assertEqual(count, 4)
        self.assertEqual(retry_after, 30)

    def test_calls_outside_the_window_are_not_counted(self) -> None:
        self._limit(max_calls=2)
        self._call(tokens=50, seconds_ago=3000)
        self._call(seconds_ago=61)
        self._call(seconds_ago=5)
        self.assertIsNone(check_usage_limits(self.db, "alice", [], SONNET).enforcement)

    def test_hour_window(self) -> None:
        limit = self._limit(max_calls=1, per="hour")
        self._call(tokens=50, seconds_ago=1800)
        self.assertEqual(recent_calls(self.db, limit, self.now), (1, 1800))

    def test_running_failed_and_unmeasured_calls_count(self) -> None:
        self._limit(max_calls=3)
        self._call(tokens=50, seconds_ago=30)
        self._call(usage_source=None, status="streaming", seconds_ago=2)
        self._call(usage_source="estimated", status="error", seconds_ago=1)
        self.assertEqual(check_usage_limits(self.db, "alice", [], SONNET).enforcement, "throttle")

    def test_other_users_calls_do_not_count(self) -> None:
        self._limit(max_calls=2)
        self._call(tokens=50, seconds_ago=30)
        self._call(user="bob", seconds_ago=5)
        self._call(user="bob", seconds_ago=4)
        self.assertIsNone(check_usage_limits(self.db, "alice", [], SONNET).enforcement)

    def test_group_scope_counts_the_whole_group(self) -> None:
        self._limit(scope={"type": "group", "group": "g-team"}, max_calls=2)
        self._call(user="bob", groups=["g-team"], tokens=50, seconds_ago=30)
        self._call(user="carol", groups=["g-team"], seconds_ago=5)
        self._call(user="dave", groups=["g-other"], tokens=500, seconds_ago=5)
        self.assertEqual(check_usage_limits(self.db, "alice", ["g-team"], SONNET).enforcement, "throttle")
        self.assertIsNone(check_usage_limits(self.db, "dave", ["g-other"], SONNET).enforcement)

    def test_model_target_counts_that_model_only(self) -> None:
        self._limit(target={"type": "model", "model_id": SONNET}, max_calls=2)
        self._call(tokens=50, seconds_ago=30)
        self._call(model_id=HAIKU, seconds_ago=5)
        self.assertIsNone(check_usage_limits(self.db, "alice", [], SONNET).enforcement)
        # A call to another model isn't checked against it at all.
        self._call(seconds_ago=4)
        self.assertIsNone(check_usage_limits(self.db, "alice", [], HAIKU).enforcement)
        self.assertEqual(check_usage_limits(self.db, "alice", [], SONNET).enforcement, "throttle")

    def test_block_wins_over_throttle_and_throttle_over_warn(self) -> None:
        self._limit(name="Warn", enforcement="warn")
        self._limit(name="Rate", max_calls=1)
        self._call(tokens=50, seconds_ago=30)
        decision = check_usage_limits(self.db, "alice", [], SONNET)
        self.assertEqual((decision.enforcement, decision.limit_name), ("throttle", "Rate"))
        self.assertEqual(len(decision.warnings), 1)
        self._limit(name="Stop", enforcement="block")
        decision = check_usage_limits(self.db, "alice", [], SONNET)
        self.assertEqual((decision.enforcement, decision.limit_name), ("block", "Stop"))
        self.assertNotIn("Retry", decision.block_message())

    def test_throttle_under_its_rate_does_not_soften_a_stricter_one(self) -> None:
        self._limit(name="Loose", max_calls=100)
        self._limit(name="Tight", max_calls=1)
        self._call(tokens=50, seconds_ago=30)
        decision = check_usage_limits(self.db, "alice", [], SONNET)
        self.assertEqual((decision.enforcement, decision.limit_name), ("throttle", "Tight"))

    def test_two_rejecting_throttles_report_the_longer_wait(self) -> None:
        self._limit(name="Minute", max_calls=1)
        self._limit(name="Hour", max_calls=1, per="hour")
        self._call(tokens=50, seconds_ago=30)
        decision = check_usage_limits(self.db, "alice", [], SONNET)
        self.assertGreater(decision.retry_after, 3500)
        # The message names the limit the wait comes from.
        self.assertEqual((decision.limit_name, decision.max_calls, decision.per), ("Hour", 1, "hour"))
        self.assertIn("1 calls per hour", decision.block_message())

    def test_untracked_agents_calls_count_toward_the_rate(self) -> None:
        # A rate is about calls; the untracked agent itself is never checked.
        self._limit(max_calls=2)
        self._call(tokens=50, seconds_ago=30)
        self._call(usage_source="estimated", seconds_ago=5)
        self.assertEqual(check_usage_limits(self.db, "alice", [], SONNET).enforcement, "throttle")

    def test_disabled_throttle_is_ignored(self) -> None:
        limit = self._limit(max_calls=1)
        limit.enabled = False
        self.db.commit()
        self._call(tokens=50, seconds_ago=30)
        self.assertIsNone(check_usage_limits(self.db, "alice", [], SONNET).enforcement)


class TestThrottleError(unittest.TestCase):
    def test_valid(self) -> None:
        self.assertIsNone(throttle_error("throttle", 1, "minute"))
        self.assertIsNone(throttle_error("throttle", MAX_THROTTLE_CALLS, "hour"))
        self.assertIsNone(throttle_error("warn", None, None))

    def test_invalid(self) -> None:
        cases = [("throttle", None, "minute"), ("throttle", 2, None), ("throttle", 0, "minute"),
                 ("throttle", -1, "minute"), ("throttle", MAX_THROTTLE_CALLS + 1, "minute"),
                 ("throttle", True, "minute"), ("throttle", 2, "day"), ("warn", 2, None),
                 ("block", None, "minute")]
        for case in cases:
            with self.subTest(case):
                self.assertIsNotNone(throttle_error(*case))


def _admin() -> UserInfo:
    return UserInfo(sub="admin", username="admin", groups=["g-admins-super"],
                    scopes={"security:read", "security:write"})


class TestThrottleApi(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                                    poolclass=StaticPool)
        Base.metadata.create_all(bind=self.engine)
        self.session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)()

        def override_get_db():
            yield self.session

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = _admin
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        self.session.close()
        Base.metadata.drop_all(bind=self.engine)

    def _post(self, name: str, **fields: object):
        body = {"name": name, "scope": {"type": "user", "username": "hank"}, "measure": "tokens",
                "threshold": 10, **fields}
        return self.client.post("/api/settings/usage-limits", json=body)

    def _put(self, limit_id: int, **fields: object):
        return self.client.put(f"/api/settings/usage-limits/{limit_id}", json=fields)

    def test_create_throttle(self) -> None:
        response = self._post("Rate", enforcement="throttle", max_calls=5, per="minute")
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual((body["enforcement"], body["max_calls"], body["per"]), ("throttle", 5, "minute"))
        listed = self.client.get("/api/settings/usage-limits").json()
        self.assertEqual(listed[0]["max_calls"], 5)

    def test_create_validation(self) -> None:
        bad = [
            {"enforcement": "throttle"},
            {"enforcement": "throttle", "max_calls": 5},
            {"enforcement": "throttle", "per": "minute"},
            {"enforcement": "throttle", "max_calls": 0, "per": "minute"},
            {"enforcement": "throttle", "max_calls": MAX_THROTTLE_CALLS + 1, "per": "minute"},
            {"enforcement": "throttle", "max_calls": 5, "per": "day"},
            {"enforcement": "throttle", "max_calls": 2.5, "per": "minute"},
            {"enforcement": "warn", "max_calls": 5},
            {"enforcement": "block", "per": "hour"},
            {"enforcement": "slow"},
        ]
        for index, fields in enumerate(bad):
            with self.subTest(fields):
                response = self._post(f"Bad {index}", **fields)
                self.assertIn(response.status_code, (400, 422), response.text)
        self.assertEqual(self.client.get("/api/settings/usage-limits").json(), [])

    def test_warn_and_block_store_no_rate(self) -> None:
        body = self._post("Warn").json()
        self.assertEqual((body["max_calls"], body["per"]), (None, None))

    def test_update_into_and_out_of_throttle(self) -> None:
        limit_id = self._post("Changing").json()["id"]
        self.assertEqual(self._put(limit_id, enforcement="throttle").status_code, 400)
        response = self._put(limit_id, enforcement="throttle", max_calls=3, per="hour")
        self.assertEqual(response.status_code, 200, response.text)
        # One field at a time keeps the other.
        response = self._put(limit_id, per="minute")
        self.assertEqual((response.json()["max_calls"], response.json()["per"]), (3, "minute"))
        self.assertEqual(self._put(limit_id, max_calls=0).status_code, 400)
        # Moving to warn or block drops the rate; sending one with it is refused.
        self.assertEqual(self._put(limit_id, enforcement="block", max_calls=3).status_code, 400)
        response = self._put(limit_id, enforcement="block")
        self.assertEqual((response.json()["max_calls"], response.json()["per"]), (None, None))
        self.assertEqual(self._put(limit_id, per="minute").status_code, 400)

    def test_refused_update_changes_nothing(self) -> None:
        limit_id = self._post("Steady", enforcement="throttle", max_calls=3, per="hour").json()["id"]
        self.assertEqual(self._put(limit_id, threshold=99, per="day").status_code, 400)
        # End the request's transaction as get_db does: nothing may have been committed.
        self.session.rollback()
        body = self.client.get(f"/api/settings/usage-limits/{limit_id}").json()
        self.assertEqual((body["threshold"], body["per"]), (10, "hour"))


if __name__ == "__main__":
    unittest.main()
